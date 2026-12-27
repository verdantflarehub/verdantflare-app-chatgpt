import base64
import io
import json
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
import httpx
from PIL import Image
from starlette.testclient import TestClient

from chatgpt_channel.execution import MODEL
from chatgpt_channel.server import ChatGPT, create_app, create_execution
from chatgpt_channel.store import Store

buffer = io.BytesIO()
Image.new('RGB', (2, 3), (20, 40, 60)).save(buffer, format='PNG')
IMAGE = base64.b64encode(buffer.getvalue()).decode()
REFERENCE = {'mime_type': 'image/png', 'data': IMAGE}


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.db'
        self.key = Fernet.generate_key().decode()
        env = patch.dict('os.environ', {'CHATGPT_ALLOWED_API_ORIGINS': 'https://gateway.example.invalid'})
        env.start()
        self.addCleanup(env.stop)
        self.requests, self.mode = [], 'success'
        self.upstream_request_id = 'req_safe_test_identifier'
        def upstream(request):
            self.requests.append(request)
            if self.mode == 'timeout':
                raise httpx.ReadTimeout('synthetic-test-key must never be persisted')
            if self.mode == 'transport':
                raise httpx.ConnectError('synthetic-test-key must never be persisted')
            if self.mode in {'400', '404', '429', '500'}:
                return httpx.Response(int(self.mode), content='synthetic-test-key private upstream body',
                    headers={'x-request-id': self.upstream_request_id})
            if self.mode == 'partial':
                data = {'type': 'response.image_generation_call.partial_image', 'partial_image_b64': IMAGE}
                return httpx.Response(200, content='data: ' + json.dumps(data) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'slow_trickle':
                class _SlowStream(httpx.SyncByteStream):
                    def __iter__(self_inner):
                        for _ in range(10):
                            time.sleep(0.03)
                            yield b'data: {"type":"response.in_progress"}\n\n'
                return httpx.Response(200, stream=_SlowStream())
            if self.mode == 'sse':
                partial = {'type': 'response.image_generation_call.partial_image', 'partial_image_b64': 'not-final'}
                final = {'item': {'id': 'ig_single', 'type': 'image_generation_call', 'status': 'completed', 'result': IMAGE}}
                done = {'type': 'response.completed', 'response': {'id': f'resp_turn_{len(self.requests)}', 'status': 'completed', 'output': [final['item']]}}
                return httpx.Response(200, content='data: ' + json.dumps(partial) + '\n\n'
                    + 'event: response.output_item.done\ndata: ' + json.dumps(final) + '\n\n'
                    + 'event: response.completed\ndata: ' + json.dumps(done) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'sse_multi':
                buf2 = io.BytesIO()
                Image.new('RGB', (4, 4), (90, 120, 150)).save(buf2, format='PNG')
                img2 = base64.b64encode(buf2.getvalue()).decode()
                item1 = {'id': 'ig_1', 'type': 'image_generation_call', 'status': 'completed', 'result': IMAGE}
                item2 = {'id': 'ig_2', 'type': 'image_generation_call', 'status': 'completed', 'result': img2}
                done = {'type': 'response.completed', 'response': {'id': f'resp_multi_{len(self.requests)}', 'status': 'completed', 'output': [item1, item2]}}
                return httpx.Response(200, content='event: response.output_item.done\ndata: ' + json.dumps({'item': item1}) + '\n\n'
                    + 'event: response.output_item.done\ndata: ' + json.dumps({'item': item2}) + '\n\n'
                    + 'event: response.completed\ndata: ' + json.dumps(done) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'sse_safety_refusal':
                tool_fail = {'item': {'type': 'image_generation_call', 'status': 'failed'}}
                msg = {'item': {'type': 'message', 'content': [{'type': 'output_text', 'text': '抱歉，我无法按原描述生成该图像。'}]}}
                done = {'type': 'response.completed', 'response': {'id': 'resp_safety_1', 'status': 'completed', 'output': [tool_fail['item'], msg['item']]}}
                return httpx.Response(200, content='event: response.output_item.done\ndata: ' + json.dumps(tool_fail) + '\n\n'
                    + 'event: response.output_item.done\ndata: ' + json.dumps(msg) + '\n\n'
                    + 'event: response.completed\ndata: ' + json.dumps(done) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'sse_text_only_refusal':
                msg = {'item': {'type': 'message', 'content': [{'type': 'output_text', 'text': 'I cannot generate this image due to content policy.'}]}}
                done = {'type': 'response.completed', 'response': {'id': 'resp_refusal_2', 'status': 'completed', 'output': [msg['item']]}}
                return httpx.Response(200, content='event: response.output_item.done\ndata: ' + json.dumps(msg) + '\n\n'
                    + 'event: response.completed\ndata: ' + json.dumps(done) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'sse_response_failed':
                failed_ev = {'type': 'response.failed', 'response': {'id': 'resp_fail_3', 'status': 'failed'}}
                return httpx.Response(200, content='event: response.failed\ndata: ' + json.dumps(failed_ev) + '\n\ndata: [DONE]\n\n')
            if self.mode == 'sse_empty_completed':
                done = {'type': 'response.completed', 'response': {'id': 'resp_empty_4', 'status': 'completed', 'output': []}}
                return httpx.Response(200, content='event: response.completed\ndata: ' + json.dumps(done) + '\n\ndata: [DONE]\n\n')
            return httpx.Response(200, json={'data': [{'b64_json': IMAGE if self.mode == 'success' else 'malformed'}]})
        self.http = httpx.Client(transport=httpx.MockTransport(upstream))
        self.addCleanup(self.http.close)
        self.service = ChatGPT(Store(str(self.path), self.key), self.http)
        account = self.service.accounts.create('org', 'admin', 'create', {
            'api_url': 'https://gateway.example.invalid/v1', 'api_key': 'synthetic-test-key',
            'proxy': {'mode': 'direct'}, 'default': True, 'registration': {}})
        self.account = self.service.accounts.checked('org', 'admin', account['account_id'], 1, 'active')
        self.api = TestClient(create_execution(self.service, 'e' * 40))
        self.addCleanup(self.api.close)
        self.headers = {'Authorization': 'Bearer ' + 'e' * 40, 'X-Organization-Id': 'org', 'X-Caller-Id': 'image-mcp'}

    def submit(self, operation='task', **changes):
        return self.api.post('/v1/calls', headers=self.headers, json={
            'idempotency_key': operation, 'task_id': operation, 'model_id': MODEL, 'capability': 'image',
            'payload': {'prompt': 'synthetic test'}, **changes})

    def test_member_estimate_is_read_only(self):
        spec = dict(model_id=MODEL, action="edit", count=3)
        reply = self.api.post("/v1/budget", headers=self.headers, json=spec)
        self.assertEqual(reply.json(), dict(count=3, amount=None, unit=None, reason="membership_rate_unknown"))
        self.assertEqual(self.api.post("/v1/budget", json=spec).status_code, 401)
        for key in ("budget_limit", "budget_unit", "price_ceiling"):
            rejected = self.submit(**{key: None})
            self.assertEqual(rejected.status_code, 422)
            self.assertEqual(rejected.json()["field"], key)
        with self.service.calls.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM channel_calls").fetchone()[0], 0)
        self.assertEqual(len(self.requests), 0)

    def test_budget_uses_installed_models_without_account_or_submission(self):
        row = dict(operation='image.edit', model_id=MODEL, execution_state='enabled')
        catalog = dict(capabilities=[row, row, dict(row, model_id='absent'),
                                    dict(row, operation='image.generate', execution_state='disabled')])
        with patch('chatgpt_channel.server.load_catalog', return_value=catalog):
            api = TestClient(create_execution(self.service, 'e'*40))
        self.addCleanup(api.close)

        def post(data):
            return api.post('/v1/budget', headers=self.headers, json=data)

        query = dict(action='list', operation='image.edit')
        rows = post(query).json()['models']
        self.assertEqual([item['model_id'] for item in rows], [MODEL])
        self.assertIn('high', rows[0]['quality'])
        self.assertEqual(post(dict(query, operation='image.generate')).json()['models'], [])
        quote = dict(query, action='quote', model_id=MODEL, count=12, spec=dict(quality='auto', reference_count=2))
        self.assertEqual(post(quote).json(), dict(source='chatgpt', model_id=MODEL, operation='image.edit',
                         count=12, unit=None, amount=None, status='unknown', reason='membership_rate_unknown'))
        for change in [dict(count=True), dict(count=13), dict(spec=dict(reference_count=False)),
                       dict(spec=dict(quality='invalid')), dict(spec=dict(prompt='secret')), dict(points=None)]:
            self.assertEqual(post(quote | change).status_code, 422)
        self.service.accepting = False
        self.assertEqual(post(query).json()['models'], [])
        self.assertEqual(post(quote).status_code, 400)
        with self.service.calls.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM channel_calls').fetchone()[0], 0)
        self.assertFalse(self.requests)

    def test_image_catalog_is_declared_and_execution_only(self):
        from hashlib import sha256

        schema = {'type': 'object', 'properties': {'prompt': {'type': 'string'}}}
        entry = {'capability_id': 'image.generate', 'type': 'image', 'model_id': MODEL,
                 'operation': 'image.generate', 'parameter_schema': schema, 'execution_state': 'enabled'}
        path = self.path.with_name('channel.yaml')
        path.write_text(json.dumps({'schema_version': 1, 'channel_id': 'chatgpt', 'capabilities': [
            {**entry, 'private_metadata': 'must not be included'},
            {**entry, 'capability_id': 'unsupported', 'model_id': 'unknown'},
            {**entry, 'capability_id': 'wrong-media', 'type': 'video'},
        ]}))
        with patch.dict('os.environ', {'CHANNEL_METADATA_FILE': str(path)}):
            api = TestClient(create_execution(self.service, 'e' * 40))
        self.addCleanup(api.close)
        url = '/v1/capabilities'
        headers = {'Authorization': self.headers['Authorization'], 'X-Caller-Id': 'image-mcp'}
        self.assertEqual(api.get(url).status_code, 401)
        self.assertEqual(api.get(url, headers={**headers, 'X-Caller-Id': 'video-mcp'}).status_code, 403)
        self.assertEqual(api.get(url, headers=[*headers.items(), ('X-Caller-Id', 'image-mcp')]).status_code, 403)
        self.assertEqual(api.get(url + '?org=other', headers=headers).status_code, 403)
        self.assertEqual(api.post(url, headers=headers).status_code, 405)
        self.assertEqual(api.get(url, headers=headers).json(), {
            'schema_version': 1, 'channel_id': 'chatgpt', 'version': sha256(path.read_bytes()).hexdigest(),
            'capabilities': [entry],
        })
        self.service.execution.models = {'gpt-image-2.6-flare'}
        self.assertEqual(api.get(url, headers=headers).json()['capabilities'][0]['execution_state'], 'disabled')
        self.service.execution.models = {MODEL}
        self.service.accepting = False
        self.assertEqual(api.get(url, headers=headers).json()['capabilities'][0]['execution_state'], 'disabled')
        with TestClient(create_app(self.service, 'm' * 40)) as management:
            self.assertEqual(management.get(url, headers={'Authorization': 'Bearer ' + 'm' * 40}).status_code, 404)
        self.assertEqual(self.requests, [])

    def test_unavailable_catalog_preserves_existing_call_lookup(self):
        path = self.path.with_name('channel.yaml')
        path.write_text('capabilities: [')
        with patch.dict('os.environ', {'CHANNEL_METADATA_FILE': str(path)}):
            api = TestClient(create_execution(self.service, 'e' * 40))
        self.addCleanup(api.close)
        self.assertEqual(api.get('/v1/capabilities', headers=self.headers).status_code, 503)
        self.assertEqual(api.get('/v1/calls/by-idempotency/unknown', headers=self.headers).status_code, 404)
        self.assertEqual(self.requests, [])

    def test_generation_4k_parameters_and_encrypted_result_after_archival(self):
        response = self.submit(payload={'prompt': 'synthetic test', 'prefer_4k': True, 'size': '1152x2048',
                                        'quality': 'hd', 'background': 'transparent'})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['concurrent_limit'], 4)
        self.assertIsNone(result['budget']['amount'])
        self.assertIsNone(result['settlement']['amount'])
        self.assertEqual(self.requests[0].url.path, '/v1/images/generations')
        self.assertEqual(json.loads(self.requests[0].content), {'model': MODEL, 'prompt': 'synthetic test',
            'size': '2160x3840', 'quality': 'high', 'background': 'transparent', 'response_format': 'b64_json'})
        self.service.accounts.patch('org', 'admin', self.account['account_id'], self.account['revision'], {}, archive=True)
        output = self.api.get('/v1/calls/' + result['call_id'] + '/result', headers=self.headers).json()
        self.assertEqual(output['image']['data'], IMAGE)
        self.assertNotIn(IMAGE.encode(), self.path.read_bytes())

    def test_multipart_multiple_references_and_mask_preserve_edit_route(self):
        self.service.execution.prefer_responses = True
        sources = []
        for color in [(10, 20, 30), (40, 50, 60), (70, 80, 90)]:
            encoded = io.BytesIO()
            Image.new('RGB', (2, 3), color).save(encoded, format='PNG')
            sources.append({'mime_type': 'image/png', 'data': base64.b64encode(encoded.getvalue()).decode()})
        encoded_mask = io.BytesIO()
        Image.new('RGBA', (2, 3), (0, 0, 0, 0)).save(encoded_mask, format='PNG')
        mask = {'mime_type': 'image/png', 'data': base64.b64encode(encoded_mask.getvalue()).decode()}
        result = self.submit(payload={'prompt': 'edit', 'action': 'edit', 'images': sources,
            'mask': mask, 'quality': 'auto', 'prefer_4k': True}).json()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['operation'], 'edit')
        request = self.requests[0]
        self.assertEqual(request.url.path, '/v1/images/edits')
        self.assertIn('multipart/form-data', request.headers['content-type'])
        message = BytesParser(policy=default).parsebytes(
            ('Content-Type: ' + request.headers['content-type'] + '\r\n\r\n').encode() + request.content)
        accepted, masks = [], []
        for part in message.iter_parts():
            name = part.get_param('name', header='content-disposition')
            if part.get_filename() and (name == 'image' or name.startswith('image[')):
                accepted.append(part.get_payload(decode=True))
            if name == 'mask':
                masks.append(part.get_payload(decode=True))
        self.assertEqual(accepted, [base64.b64decode(item['data']) for item in sources])
        self.assertEqual(masks, [encoded_mask.getvalue()])
        self.assertIn(b'3840x2160', request.content)
        self.assertNotIn(b'name="quality"', request.content)

    def test_single_image_edit_preserves_single_field(self):
        self.service.execution.prefer_responses = False
        self.submit(payload={'prompt': 'edit', 'action': 'edit', 'images': [REFERENCE]})
        request = self.requests[0]
        message = BytesParser(policy=default).parsebytes(
            ('Content-Type: ' + request.headers['content-type'] + '\r\n\r\n').encode() + request.content)
        files = [p for p in message.iter_parts() if p.get_filename()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].get_param('name', header='content-disposition'), 'image')
        self.assertEqual(files[0].get_payload(decode=True), base64.b64decode(IMAGE))

    def test_responses_preserves_instructions_and_uses_only_final_image(self):
        self.service.execution.prefer_responses = True
        self.mode = 'sse'
        result = self.submit(payload={'prompt': 'edit', 'action': 'edit', 'images': [REFERENCE],
                                     'quality': 'auto', 'instructions': 'Synthetic explicit instructions'}).json()
        self.assertEqual(result['state'], 'completed')
        request = self.requests[0]
        body = json.loads(request.content)
        self.assertEqual(request.url.path, '/v1/responses')
        self.assertTrue(body['stream'])
        self.assertEqual(body['instructions'], 'Synthetic explicit instructions')
        self.assertEqual(body['tools'][0]['action'], 'edit')
        self.assertEqual(body['tools'][0]['quality'], 'high')
        self.assertEqual(body['input'][0]['content'][0]['image_url'], 'data:image/png;base64,' + IMAGE)
        self.assertEqual(body['input'][0]['content'][1]['text'], '[Aspect Ratio 16:9] edit')

        res_916 = self.submit('op-916', payload={'prompt': 'vertical stone bridge', 'size': '1152x2048'}).json()
        self.assertEqual(res_916['state'], 'completed')
        body_916 = json.loads(self.requests[-1].content)
        self.assertEqual(body_916['input'][0]['content'][0]['text'], '[Aspect Ratio 9:16] vertical stone bridge')

    def test_partial_stream_timeout_and_http_errors_never_fallback_or_resubmit(self):
        self.service.execution.prefer_responses = True
        for mode in ('partial', 'timeout', '429', '500', 'bad'):
            self.mode = mode
            result = self.submit(mode, payload={'prompt': 'test', 'prefer_4k': True}).json()
            self.assertEqual(result['state'], 'acceptance_unknown')
            self.assertIsNone(result['accepted'])
            self.assertEqual(self.submit(mode, payload={'prompt': 'test', 'prefer_4k': True}).json(), result)
            reopened = ChatGPT(Store(str(self.path), self.key), self.http)
            self.assertEqual(reopened.execution.submit('org', 'image-mcp', mode, mode, MODEL,
                {'prompt': 'test', 'prefer_4k': True}, None), result)
        self.assertEqual(len(self.requests), 5)
        self.assertTrue(all(request.url.path == '/v1/responses' for request in self.requests))

    def test_explicit_rejection_releases_reservation_without_retry(self):
        self.mode = '400'
        result = self.submit().json()
        self.assertEqual(result['state'], 'rejected')
        self.assertFalse(result['accepted'])
        self.assertEqual(self.service.calls.get('org', result['call_id'])['reservation_amount'], '0')
        self.assertEqual(self.submit().json(), result)
        self.assertEqual(len(self.requests), 1)

    def test_failure_diagnostics_survive_recovery_without_reposting_or_releasing_budget(self):
        cases = [('404', 'upstream_http_error', 'response', 404),
                 ('429', 'upstream_http_error', 'response', 429),
                 ('500', 'upstream_http_error', 'response', 500),
                 ('timeout', 'upstream_timeout', 'transport', None),
                 ('transport', 'upstream_transport_error', 'transport', None),
                 ('bad', 'invalid_image_response', 'decode', 200)]
        for mode, reason, stage, status in cases:
            with self.subTest(mode=mode):
                self.mode = mode
                result = self.submit(mode).json()
                self.assertEqual(result['state'], 'acceptance_unknown')
                self.assertIsNone(result['accepted'])
                self.assertEqual(result['reason_code'], reason)
                row = self.service.calls.get('org', result['call_id'])
                self.assertEqual(row['diagnostic_stage'], stage)
                self.assertEqual(row['upstream_status'], status)
                self.assertEqual(row['reservation_unknown'], 1)
                self.assertEqual(row['provider_request_id'], self.upstream_request_id if mode.isdigit() else None)
                reopened = ChatGPT(Store(str(self.path), self.key), self.http)
                self.assertEqual(reopened.execution.submit('org', 'image-mcp', mode, mode, MODEL,
                    {'prompt': 'synthetic test'}, None), result)
        self.assertEqual(len(self.requests), len(cases))
        self.assertNotIn(b'synthetic-test-key', self.path.read_bytes())
        self.assertNotIn(b'private upstream body', self.path.read_bytes())

    def test_untrusted_request_ids_are_not_saved_and_rejection_semantics_remain(self):
        self.mode = '400'
        for index, identifier in enumerate(['https://secret.invalid/token', 'req_synthetic-test-key', 'Bearer private-token']):
            self.upstream_request_id = identifier
            result = self.submit('unsafe-' + str(index)).json()
            self.assertEqual(result['state'], 'rejected')
            self.assertFalse(result['accepted'])
            self.assertEqual(result['reason_code'], 'upstream_http_error')
            row = self.service.calls.get('org', result['call_id'])
            self.assertIsNone(row['provider_request_id'])
            self.assertEqual(row['reservation_amount'], '0')
            self.assertNotIn(identifier.encode(), self.path.read_bytes())

    def test_quote_controls_rejected_before_submission(self):
        for field in ('budget', 'quote_id', 'approval', 'approved', 'approval_id', 'budget_approved'):
            for extra in ({field: None}, {'payload': {field: None}}):
                reply = self.submit(**extra)
                self.assertEqual(reply.status_code, 422)
                self.assertEqual(reply.json()['error'], 'unsupported_parameter')
                self.assertEqual(reply.json()['field'], field)
                self.assertFalse(reply.json()['accepted'])

    def test_invalid_inputs_and_unauthorized_callers_never_reach_gateway(self):
        self.assertEqual(self.api.post('/v1/calls').status_code, 401)
        for changes in ({'model_id': 'unapproved'}, {'budget_limit': None}, {'capability': 'video'},
                {'payload': {'prompt': 'test', 'action': 'edit', 'images': [{'url': 'https://unapproved.invalid'}]}},
                {'payload': {'prompt': 'test', 'size': '99999x99999'}},
                {'payload': {'prompt': 'test', 'api_url': 'https://unapproved.invalid'}}):
            self.assertGreaterEqual(self.submit(**changes).status_code, 400)
        self.assertEqual(self.requests, [])
        result = self.submit().json()
        foreign = {**self.headers, 'X-Organization-Id': 'other'}
        self.assertEqual(self.api.get('/v1/calls/' + result['call_id'] + '/result', headers=foreign).status_code, 404)
        wrong = {**self.headers, 'X-Caller-Id': 'video-mcp'}
        self.assertEqual(self.api.get('/v1/calls/' + result['call_id'], headers=wrong).status_code, 403)

    def test_flare_model_supported_by_default(self):
        res = self.submit('flare-task', model_id='gpt-image-2.6-flare', payload={'prompt': 'concept sketch', 'complexity': 'medium'})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['state'], 'completed')
        self.assertTrue(res.json()['accepted'])
        self.assertEqual(json.loads(self.requests[0].content)['complexity'], 'medium')
        legacy = self.submit('legacy-2-5-task', model_id='gpt-image-2.5-sunburst', payload={'prompt': 'legacy test'})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()['state'], 'completed')

    def test_cleanup_unknown_releases_reservations_and_transitions_to_rejected(self):
        self.service.execution.prefer_responses = True
        self.mode = 'timeout'
        res = self.submit('zombie-1', payload={'prompt': 'test'}).json()
        self.assertEqual(res['state'], 'acceptance_unknown')
        self.assertEqual(self.service.calls.get('org', res['call_id'])['reservation_unknown'], 1)
        cleanup = self.api.post('/v1/calls/cleanup-unknown', headers=self.headers, json={'operation_ids': ['zombie-1']})
        self.assertEqual(cleanup.status_code, 200, cleanup.text)
        data = cleanup.json()
        self.assertEqual(data['cleaned_count'], 1)
        self.assertEqual(data['rejected_operations'], ['zombie-1'])
        after = self.service.calls.get('org', res['call_id'])
        self.assertEqual(after['state'], 'rejected')
        self.assertEqual(after['accepted'], 0)
        self.assertEqual(after['reservation_amount'], '0')

    def test_sse_policy_refusal_and_terminal_failures_transition_to_failed_with_reason_code(self):
        self.service.execution.prefer_responses = True
        cases = [
            ('sse_safety_refusal', 'image_safety', 'resp_safety_1', '抱歉，我无法按原描述生成该图像。'),
            ('sse_text_only_refusal', 'image_safety', 'resp_refusal_2', 'I cannot generate this image due to content policy.'),
            ('sse_response_failed', 'upstream_failed', 'resp_fail_3', None),
            ('sse_empty_completed', 'no_image_returned', 'resp_empty_4', None),
        ]
        for mode, expected_reason, expected_pid, expected_msg in cases:
            with self.subTest(mode=mode):
                self.mode = mode
                res = self.submit(f'op-{mode}', payload={'prompt': 'edit', 'action': 'edit', 'images': [REFERENCE]}).json()
                self.assertEqual(res['state'], 'failed')
                self.assertTrue(res['accepted'])
                self.assertEqual(res['reason_code'], expected_reason)
                if expected_msg:
                    self.assertEqual(res['error'], {'code': expected_reason, 'message': expected_msg})
                row = self.service.calls.get('org', res['call_id'])
                self.assertEqual(row['state'], 'failed')
                self.assertEqual(row['accepted'], 1)
                self.assertEqual(row['reason_code'], expected_reason)
                self.assertEqual(row['provider_request_id'], expected_pid)
                # Idempotent re-read via POST /v1/calls or GET returns the same failed state without re-POSTing
                again = self.submit(f'op-{mode}', payload={'prompt': 'edit', 'action': 'edit', 'images': [REFERENCE]}).json()
                self.assertEqual(again['state'], 'failed')
                self.assertEqual(again['reason_code'], expected_reason)

    def test_session_chaining_auto_ws_native_and_history_replay(self):
        self.service.execution.prefer_responses = False
        self.mode = 'sse'
        first = self.submit('sess-turn-1', payload={'prompt': 'frame 1 wide shot', 'session_id': 'mv-set-01'}).json()
        self.assertEqual(first['state'], 'completed')
        self.assertEqual(first['session_id'], 'mv-set-01')
        self.assertEqual(first['provider_response_id'], 'resp_turn_1')
        req1 = json.loads(self.requests[0].content)
        self.assertEqual(self.requests[0].url.path, '/v1/responses')
        self.assertEqual(req1['prompt_cache_key'], 'vf-img-sess-mv-set-01')
        self.assertNotIn('previous_response_id', req1)

        # Turn 2 in default auto mode: sends previous_response_id AND replays turn 1 image anchor
        second = self.submit('sess-turn-2', payload={'prompt': 'frame 2 closeup', 'session_id': 'mv-set-01'}).json()
        self.assertEqual(second['state'], 'completed')
        self.assertEqual(second['provider_response_id'], 'resp_turn_2')
        req2 = json.loads(self.requests[1].content)
        self.assertEqual(req2['previous_response_id'], 'resp_turn_1')
        self.assertEqual(req2['prompt_cache_key'], 'vf-img-sess-mv-set-01')
        self.assertEqual(req2['tools'][0]['action'], 'edit')
        self.assertGreater(len(req2['input']), 1)
        self.assertTrue(any(
            part.get('type') == 'input_image'
            for msg in req2['input']
            for part in msg.get('content', [])
        ))

        # Turn 3 in ws_native mode: sends previous_response_id ONLY, no replayed prior images
        third = self.submit('sess-turn-3', payload={
            'prompt': 'frame 3 reverse angle', 'session_id': 'mv-set-01', 'session_mode': 'ws_native'}).json()
        self.assertEqual(third['state'], 'completed')
        req3 = json.loads(self.requests[2].content)
        self.assertEqual(req3['previous_response_id'], 'resp_turn_2')
        self.assertEqual(len(req3['input']), 1)
        self.assertEqual(req3['tools'][0]['action'], 'generate')

        # Turn 4 in history_replay mode: omits previous_response_id, keeps replayed anchors
        fourth = self.submit('sess-turn-4', payload={
            'prompt': 'frame 4 ending', 'session_id': 'mv-set-01', 'session_mode': 'history_replay'}).json()
        self.assertEqual(fourth['state'], 'completed')
        req4 = json.loads(self.requests[3].content)
        self.assertNotIn('previous_response_id', req4)
        self.assertGreater(len(req4['input']), 1)

    def test_session_pins_account_and_rejects_mismatch(self):
        self.mode = 'sse'
        other = self.service.accounts.create('org', 'admin', 'create-2', {
            'api_url': 'https://gateway.example.invalid/v1', 'api_key': 'synthetic-test-key-2',
            'proxy': {'mode': 'direct'}, 'default': False, 'registration': {}})
        other = self.service.accounts.checked('org', 'admin', other['account_id'], 1, 'active')
        first = self.submit('pin-1', payload={'prompt': 'shot 1', 'session_id': 'pin-sess'}).json()
        self.assertEqual(first['account_id'], self.account['account_id'])
        mismatch = self.submit('pin-2', account_id=other['account_id'],
                               payload={'prompt': 'shot 2', 'session_id': 'pin-sess'})
        self.assertEqual(mismatch.status_code, 409)
        self.assertEqual(mismatch.json()['error'], 'session_account_mismatch')

    def test_previous_call_id_and_multi_image_result(self):
        self.mode = 'sse_multi'
        first = self.submit('multi-1', payload={'prompt': 'draw 2 panels', 'allow_multi_image': True}).json()
        self.assertEqual(first['state'], 'completed')
        req1 = json.loads(self.requests[0].content)
        self.assertEqual(req1['tool_choice'], 'auto')
        res1 = self.api.get('/v1/calls/' + first['call_id'] + '/result', headers=self.headers).json()
        self.assertEqual(res1['upstream_request_count'], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(res1['image']['data'], IMAGE)
        self.assertEqual(len(res1['images']), 2)
        self.assertEqual(res1['images'][0]['data'], IMAGE)
        self.assertNotEqual(res1['images'][1]['data'], IMAGE)

        # Continue directly via previous_call_id without specifying session_id
        self.mode = 'sse'
        cont = self.submit('multi-2', payload={'prompt': 'panel 3', 'previous_call_id': first['call_id']}).json()
        self.assertEqual(cont['state'], 'completed')
        self.assertEqual(cont['session_id'], f"call-{first['call_id']}")
        req2 = json.loads(self.requests[1].content)
        self.assertEqual(req2['previous_response_id'], 'resp_multi_1')

    def test_stream_total_timeout_aborts_slow_trickle_stream(self):
        self.service.execution.prefer_responses = True
        self.service.execution.stream_total_timeout = 0.08
        self.mode = 'slow_trickle'
        res = self.submit('slow-trickle-1', payload={'prompt': 'slow stream test'}).json()
        self.assertEqual(res['state'], 'acceptance_unknown')
        self.assertIsNone(res['accepted'])
        self.assertEqual(res['reason_code'], 'upstream_timeout')
        row = self.service.calls.get('org', res['call_id'])
        self.assertEqual(row['diagnostic_code'], 'upstream_timeout')
        self.assertEqual(row['diagnostic_stage'], 'decode')
