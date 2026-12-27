"""Studio-only management listener for ChatGPT subscription gateway accounts."""
import asyncio
import hmac
import json
import os
import re
import uuid
from pathlib import Path
from contextlib import contextmanager

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

from . import __version__
from .accounts import Accounts
from .profile import origin
from .store import Store, Conflict
from .calls import Calls
from .capabilities import load_catalog, project_catalog
from .execution import Execution
from .dashboard import DashboardAssets
from .ownership import execution_owner
from .discovery_lifecycle import configured_publisher, PublicationLifetime, serve_owned_servers
from .proxy import NetworkProxies, ProxyUnavailable, proxy_reference

IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')


class APIError(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status


def response(data, status=200):
    if status >= 400:
        code = str(data.get('error', '')).upper()
        data = {**data, 'code': code if re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', code) else 'REQUEST_FAILED'}
    return JSONResponse(data, status_code=status, headers={'Cache-Control': 'no-store'})


def requested_proxy(value):
    """Malformed management input is 400; unavailable Network references are 503."""
    try:
        return proxy_reference(value)
    except ProxyUnavailable:
        raise ValueError('invalid_proxy_reference') from None


async def body(request, limit=32768):
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > limit:
            raise APIError('request_too_large', 413)
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate_key')
            result[key] = value
        return result
    value = json.loads(chunks, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError('invalid_request')
    return value


class ChatGPT:
    def __init__(self, store, client=None, *, network=None):
        self.accepting = True
        self.accounts = Accounts(store)
        self.calls = Calls(store)
        self.client = client or httpx.Client(follow_redirects=False, timeout=15, trust_env=False)
        self.network = network
        self.execution = Execution(self.calls, self.client, transport=self.transport)

    def validate_proxy(self, organization, value):
        value = proxy_reference(value)
        if value['mode'] == 'proxy':
            if self.network is None:
                raise ProxyUnavailable()
            return self.network.resolve_url(organization, value)
        return None

    @contextmanager
    def transport(self, organization, value):
        url = self.validate_proxy(organization, value)
        if url is None:
            yield self.client
            return
        try:
            client = httpx.Client(proxy=url, trust_env=False, follow_redirects=False, timeout=15)
        except (ValueError, ImportError):
            raise ProxyUnavailable() from None
        with client:
            yield client

    def check(self, account, key, organization=None):
        return self.observe(account, key, organization)[0]

    def observe(self, account, key, organization=None):
        base = origin(account['api_url'])
        try:
            with self.transport(organization, account['proxy']) as client:
                with client.stream('GET', base + '/usage',
                        headers={'Authorization': 'Bearer ' + key}, timeout=15, follow_redirects=False) as result:
                    if result.status_code in {401, 403}:
                        return 'invalid', None
                    if result.status_code != 200:
                        return 'unavailable', None
                    data = bytearray()
                    for chunk in result.iter_bytes():
                        data.extend(chunk)
                        if len(data) > 1024 * 1024:
                            return 'unavailable', None
            from .profile import usage
            return 'active', usage(json.loads(data))
        except ProxyUnavailable:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            return 'unavailable', None


def create_app(service=None, token=None):
    service = service or ChatGPT(Store(os.environ.get('CHATGPT_STATE_DB', '/data/chatgpt/state.sqlite3'),
                                     os.environ['CHATGPT_ENCRYPTION_KEY']))
    accounts = service.accounts
    token = token if token is not None else os.environ.get('CHATGPT_MANAGEMENT_TOKEN', '')
    refreshes = {}
    dashboard = Path(os.environ.get('CHATGPT_DASHBOARD_DIR', '/app/dashboard'))
    assets = DashboardAssets(dashboard) if dashboard.is_dir() else None

    async def refresh(org, actor, account_id):
        account = accounts.get(org, account_id)
        revision, key = accounts.credential(org, account_id)
        if account['revision'] != revision:
            raise Conflict('revision_conflict')
        state, observation = await run_in_threadpool(service.observe, account, key, org)
        return {'schema_version': 1, 'account': accounts.checked(org, actor, account_id, revision, state, observation=observation),
                'authorization_state': state, 'balance_status': 'observed' if observation else 'unavailable'}

    def finished(identity, task):
        if refreshes.get(identity) is task:
            refreshes.pop(identity)
        if not task.cancelled():
            task.exception()

    async def manage(request):
        try:
            authorization = request.headers.getlist('authorization')
            if len(token) < 32 or len(authorization) != 1 or not hmac.compare_digest(authorization[0], 'Bearer ' + token):
                raise APIError('unauthorized', 401)
            path = request.url.path
            if path == '/v1/activity':
                with accounts.store.connect() as db:
                    rows = db.execute('SELECT state,COUNT(*) FROM channel_calls GROUP BY state').fetchall()
                terminal = {'completed', 'failed', 'rejected'}
                active = {'acceptance_unknown', 'queued', 'in_queue', 'in_progress'}
                if any(state not in terminal | active for state, _ in rows):
                    raise APIError('activity_unavailable', 503)
                return response({'schema_version': 1, 'scope': 'installation',
                    'submitted_count': sum(count for _, count in rows),
                    'active_count': sum(count for state, count in rows if state in active)})
            if path.startswith('/internal/'):
                if assets is None:
                    raise APIError('dashboard_unavailable', 503)
                if path == '/internal/dashboard-declaration':
                    data, mime = assets.declaration, 'application/json'
                elif path == '/internal/dashboard-index':
                    data, mime = assets.index, 'application/json'
                else:
                    try:
                        data, mime = assets.asset(request.path_params['asset'])
                    except (KeyError, ValueError, OSError):
                        raise APIError('dashboard_asset_unavailable', 404) from None
                return Response(data, headers={'Content-Type': mime, 'Cache-Control': 'no-store',
                                               'X-Content-Type-Options': 'nosniff'})
            org, actor = request.headers.get('x-organization-id', ''), request.headers.get('x-user-id', '')
            if not IDENTITY.fullmatch(org) or not IDENTITY.fullmatch(actor):
                raise APIError('forbidden', 403)
            if path == '/v1/proxies':
                return response(await run_in_threadpool(service.network.list, org) if service.network else
                                {'schema_version': 1, 'items': []})
            if path in {'/v1/calls', '/v1/calls/search'}:
                query = await body(request) if request.method == 'POST' else dict(request.query_params)
                if set(query) - {'account_id', 'state', 'search', 'limit', 'offset', 'media', 'created_from', 'created_before'}:
                    raise ValueError('invalid_filter')
                for key, value in query.items():
                    if key in {'limit', 'offset'}:
                        if request.method == 'GET' and isinstance(value, str) and value.isascii() and value.isdigit():
                            query[key] = int(value)
                        if type(query[key]) is not int:
                            raise ValueError('invalid_pagination')
                    elif not isinstance(value, str) or len(value) > 200:
                        raise ValueError('invalid_filter')
                if 'account_id' in query:
                    query['account'] = query.pop('account_id')
                return response(service.calls.list(org, **query))
            if path == '/v1/accounts/search' or (path == '/v1/accounts' and request.method == 'GET'):
                query = await body(request) if request.method == 'POST' else dict(request.query_params)
                if set(query) - {'search', 'status', 'limit', 'offset'}:
                    raise ValueError('invalid_filter')
                for key, value in query.items():
                    if key in {'limit', 'offset'}:
                        if request.method == 'GET' and isinstance(value, str) and value.isascii() and value.isdigit():
                            query[key] = int(value)
                        if type(query[key]) is not int:
                            raise ValueError('invalid_pagination')
                    elif not isinstance(value, str) or len(value) > 200:
                        raise ValueError('invalid_filter')
                return response(accounts.list(org, **query))
            if path == '/v1/accounts':
                value = await body(request)
                value['proxy'] = requested_proxy(value.get('proxy'))
                operation = value.pop('operation_id', request.headers.get('idempotency-key', ''))
                if request.headers.get('idempotency-key', operation) != operation:
                    raise ValueError('idempotency_key_mismatch')
                return response(await run_in_threadpool(accounts.create, org, actor, operation, value,
                    validate_proxy=lambda proxy: service.validate_proxy(org, proxy)), 201)
            account_id = str(request.path_params['account_id'])
            if path.endswith('/refresh'):
                identity = (org, account_id)
                task = refreshes.get(identity)
                if task is None:
                    task = asyncio.create_task(refresh(org, actor, account_id))
                    refreshes[identity] = task
                    task.add_done_callback(lambda task, identity=identity: finished(identity, task))
                return response(await asyncio.shield(task))
            if path.endswith('/credential'):
                value = await body(request)
                if set(value) - {'api_key', 'expected_revision', 'api_url', 'proxy'} or 'expected_revision' not in value:
                    raise ValueError('invalid_credential_request')
                key, revision = value.get('api_key'), value['expected_revision']
                if key is not None and (not isinstance(key, str) or not 16 <= len(key) <= 4096 or any(c.isspace() for c in key)):
                    raise ValueError('invalid_key')
                if type(revision) is not int or revision < 1:
                    raise ValueError('invalid_revision')
                account = accounts.get(org, account_id)
                if account['revision'] != revision:
                    raise Conflict('revision_conflict')
                if account['status'] == 'archived':
                    raise Conflict('account_archived')
                if key is None:
                    current_revision, key = accounts.credential(org, account_id)
                    if current_revision != revision:
                        raise Conflict('revision_conflict')
                connection = {'api_url': origin(value.get('api_url', account['api_url'])),
                              'proxy': requested_proxy(value.get('proxy', account['proxy']))}
                candidate = {**account, **connection}
                state = await run_in_threadpool(service.check, candidate, key, org)
                updated = accounts.checked(org, actor, account_id, revision, state, key, connection)
                return response({'schema_version': 1, 'account': updated, 'authorization_state': state},
                                200 if state == 'active' else 422 if state == 'invalid' else 503)
            if request.method == 'GET':
                return response(accounts.get(org, account_id))
            value = await body(request)
            revision = value.pop('expected_revision', None)
            return response(accounts.patch(org, actor, account_id, revision, value, archive=request.method == 'DELETE'))
        except ProxyUnavailable:
            return response({'error': 'proxy_unavailable'}, 503)
        except APIError as error:
            return response({'error': error.code}, error.status)
        except Conflict as error:
            return response({'error': str(error)}, 409)
        except KeyError:
            return response({'error': 'account_not_found'}, 404)
        except (ValueError, TypeError):
            return response({'error': 'invalid_account_request'}, 400)

    async def health(request):
        return response({'service': 'chatgpt-channel', 'version': __version__, 'status': 'ok',
                         'management': True, 'execution_capabilities': ['image']})

    return Starlette(routes=[Route('/health', health), Route('/v1/proxies', manage), Route('/v1/activity', manage),
        Route('/internal/dashboard-declaration', manage), Route('/internal/dashboard-index', manage),
        Route('/internal/dashboard/{asset:path}', manage),
        Route('/v1/calls', manage), Route('/v1/calls/search', manage, methods=['POST']),
        Route('/v1/accounts', manage, methods=['GET', 'POST']),
        Route('/v1/accounts/search', manage, methods=['POST']),
        Route('/v1/accounts/{account_id:uuid}', manage, methods=['GET', 'PATCH', 'DELETE']),
        Route('/v1/accounts/{account_id:uuid}/refresh', manage, methods=['POST']),
        Route('/v1/accounts/{account_id:uuid}/credential', manage, methods=['PUT'])])


def create_execution(service, token):
    catalog = load_catalog(os.getenv('CHANNEL_METADATA_FILE'))

    async def execute(request):
        try:
            authorization = request.headers.getlist('authorization')
            if len(token) < 32 or len(authorization) != 1 or not hmac.compare_digest(authorization[0], 'Bearer ' + token):
                raise APIError('unauthorized', 401)
            if request.url.query or len(request.headers.getlist('x-caller-id')) != 1:
                raise APIError('invalid_identity', 403)
            caller = request.headers.get('x-caller-id', '')
            if request.url.path == '/v1/capabilities':
                if caller != 'image-mcp':
                    raise APIError('forbidden', 403)
                if catalog is None:
                    raise APIError('capability_catalog_unavailable', 503)
                return response(project_catalog(catalog, service.execution.models, service.accepting))
            if len(request.headers.getlist('x-organization-id')) != 1:
                raise APIError('invalid_identity', 403)
            org = request.headers.get('x-organization-id', '')
            if not IDENTITY.fullmatch(org) or caller != 'image-mcp':
                raise APIError('forbidden', 403)
            if request.method == 'POST':
                if request.url.path == '/v1/budget':
                    value = await body(request, limit=4096)
                    if value.get('action') not in ('generate', 'edit', 'inpaint') or 'operation' in value:
                        from .budget import inquiry
                        data, status = inquiry(value, catalog, service.execution.models, service.accepting)
                        return JSONResponse(data, status_code=status, headers={'Cache-Control': 'no-store'})
                    # Old Image releases use the operation name as action.
                    if set(value) - {'model_id', 'action', 'count'}:
                        raise APIError('unsupported_parameter', 422)
                    count = value.get('count', 1)
                    if (type(count) is not int or not 1 <= count <= 12
                            or value.get('model_id') not in service.execution.models
                            or value.get('action') not in ('generate', 'edit', 'inpaint')):
                        raise APIError('invalid_request', 400)
                    # A quota percentage is not a conversion rate to requests or USD.
                    return response({'count': count, 'unit': None, 'amount': None,
                                     'reason': 'membership_rate_unknown'})
                if request.url.path == '/v1/calls/cleanup-unknown':
                    value = await body(request)
                    if set(value) - {'operation_ids'}:
                        raise ValueError('invalid_request')
                    op_ids = value.get('operation_ids')
                    if op_ids is not None:
                        if not isinstance(op_ids, list) or len(op_ids) > 1000 or any(not isinstance(item, str) or not IDENTITY.fullmatch(item) for item in op_ids):
                            raise ValueError('invalid_identity')
                    return response(await run_in_threadpool(service.calls.cleanup_unknown, org, caller, op_ids))
                if not service.accepting:
                    return response({'error': 'channel_unavailable', 'schema_version': 1,
                                     'accepted': False, 'state': 'rejected'}, 503)
                value = await body(request, 64 * 1024 * 1024)
                for part in (value, value.get('payload')):
                    if not isinstance(part, dict):
                        continue
                    for key in ('budget_limit', 'budget_unit', 'price_ceiling', 'budget_per_call',
                                'total_budget', 'points', 'platform_points',
                                'budget', 'quote_id', 'approval', 'approved', 'approval_id', 'budget_approved'):
                        if key in part:
                            return response({'error': 'unsupported_parameter', 'field': key, 'accepted': False,
                                             'message': 'Update the client before submitting.',
                                             'state': 'rejected', 'schema_version': 1}, 422)
                if set(value) - {'idempotency_key', 'task_id', 'model_id', 'capability', 'payload', 'account_id'}:
                    raise ValueError('invalid_request')
                if value.get('capability') != 'image':
                    raise APIError('capability_not_supported')
                for field in ('idempotency_key', 'task_id'):
                    if not isinstance(value.get(field), str) or not IDENTITY.fullmatch(value[field]):
                        raise ValueError('invalid_identity')
                account = value.get('account_id')
                if account is not None:
                    account = str(uuid.UUID(account))
                return response(await run_in_threadpool(service.execution.submit, org, caller,
                    value['idempotency_key'], value['task_id'], value.get('model_id'), value.get('payload'),
                    account))
            if 'operation_id' in request.path_params:
                return response(service.calls.by_operation(org, caller, request.path_params['operation_id']))
            call_id = str(request.path_params['call_id'])
            if request.url.path.endswith('/result'):
                return response(service.execution.result(org, caller, call_id))
            return response(service.calls.project(service.calls.get(org, call_id, caller)))
        except APIError as error:
            return response({'error': error.code}, error.status)
        except Conflict as error:
            return response({'error': str(error)}, 409)
        except KeyError:
            return response({'error': 'call_not_found'}, 404)
        except (ValueError, TypeError, AttributeError):
            return response({'error': 'invalid_request'}, 400)
    return Starlette(routes=[Route('/v1/budget', execute, methods=['POST']),
                             Route('/v1/capabilities', execute), Route('/v1/calls', execute, methods=['POST']),
        Route('/v1/calls/cleanup-unknown', execute, methods=['POST']),
        Route('/v1/calls/by-idempotency/{operation_id}', execute),
        Route('/v1/calls/{call_id:uuid}', execute), Route('/v1/calls/{call_id:uuid}/result', execute)])


async def main():
    path = os.environ.get('CHATGPT_STATE_DB', '/data/chatgpt/state.sqlite3')
    with execution_owner(path):
        network = NetworkProxies(os.environ['CHATGPT_NETWORK_URL'], os.environ.get('CHATGPT_NETWORK_TOKEN', '')) if os.environ.get('CHATGPT_NETWORK_URL') else None
        service = ChatGPT(Store(path, os.environ['CHATGPT_ENCRYPTION_KEY']), network=network)
        management_token = os.environ.get('CHATGPT_MANAGEMENT_TOKEN', '')
        execution_token = os.environ.get('CHATGPT_EXECUTION_TOKEN', '')
        if min(len(management_token), len(execution_token)) < 32 or hmac.compare_digest(management_token, execution_token):
            raise ValueError('independent_listener_tokens_required')
        apps = [(create_app(service, management_token), 8000), (create_execution(service, execution_token), 8001)]
        publisher = configured_publisher(os.environ, service.accounts.store, __version__)
        lifetime = None

        class ChannelServer(uvicorn.Server):
            def handle_exit(self, sig, frame):
                service.accepting = False
                if lifetime:
                    lifetime.begin_draining()
                super().handle_exit(sig, frame)
                for server in servers:
                    server.should_exit = True
                    server.force_exit = self.force_exit

        servers = [ChannelServer(uvicorn.Config(app, host='0.0.0.0', port=port, access_log=False)) for app, port in apps]
        publication_task = None
        if publisher:
            lifetime = PublicationLifetime(publisher, servers, lambda value: setattr(service, 'accepting', value))
            publication_task = asyncio.create_task(lifetime.run())
        try:
            def begin_draining():
                service.accepting = False
                if lifetime:
                    lifetime.begin_draining()
            await serve_owned_servers(servers, begin_draining)
        finally:
            try:
                if lifetime:
                    await lifetime.finish(publication_task)
            finally:
                service.client.close()
                if network:
                    network.close()


if __name__ == '__main__':
    asyncio.run(main())
