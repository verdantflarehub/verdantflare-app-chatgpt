"""Account-bound sub2api image execution; unknown acceptance never causes a re-POST."""
import base64
import io
import json
import math
import os
import re
import time
import uuid
from contextlib import nullcontext

import httpx
from PIL import Image

from .image import image, MAX_BYTES
from .profile import origin
from .proxy import ProxyUnavailable
from .store import Conflict, now

# Compatibility identifiers from Image's existing CodexProvider, upgraded for OpenAI Images 2.6.
MODEL = 'gpt-image-2.6-sunburst'
QUALITIES = frozenset({'auto', 'low', 'medium', 'high', 'xhigh', 'max', 'hd', 'standard'})
DEFAULT_MODELS = 'gpt-image-2.6-sunburst,gpt-image-2.6-flare,gpt-image-2.5-sunburst,gpt-image-2.5-flare'
MODELS = {MODEL, 'gpt-image-2.6-flare', 'gpt-image-2.5-sunburst', 'gpt-image-2.5-flare', 'gpt-image-2'}
INSTRUCTIONS = (
    "When invoking the image_generation tool, use the user's image prompt verbatim. "
    "Do not rewrite, expand, summarize, embellish, translate, normalize punctuation, "
    "or add or remove visual details or constraints. Preserve the original language, "
    "wording, capitalization, quotes, and punctuation exactly."
)
NEGATIVE_BLOCK = re.compile(
    r'(?:^|\r?\n)\s*(?:负面提示词|负向提示词|反向提示词|negative\s*prompts?)[\s:：].*?(?=(?:\r?\n\s*\r?\n)|\Z)',
    re.IGNORECASE | re.DOTALL,
)
SIZES_4K = {'2048x1152': '3840x2160', '1152x2048': '2160x3840', '1024x1024': '2048x2048',
            '2048x2048': '2048x2048', '1792x1344': '2880x2160', '1344x1792': '2160x2880',
            '1536x1024': '3072x2048', '1024x1536': '2048x3072'}
SESSION_ID_RE = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')
SESSION_MODES = {'auto', 'ws_native', 'history_replay'}
SESSION_MAX_REPLAY_IMAGES = 3


def _aspect_ratio_tag(size: str) -> str | None:
    try:
        width, height = map(int, size.split('x'))
    except (ValueError, AttributeError):
        return None
    if width <= 0 or height <= 0:
        return None
    divisor = math.gcd(width, height)
    ratio = f'{width // divisor}:{height // divisor}'
    return ratio if ratio in {'16:9', '9:16', '4:3', '3:4', '3:2', '2:3', '1:1'} else None


def payload(value):
    if not isinstance(value, dict) or set(value) - {
            'prompt', 'action', 'size', 'prefer_4k', 'quality', 'complexity', 'background', 'images', 'mask', 'instructions',
            'session_id', 'previous_call_id', 'session_mode', 'allow_multi_image'}:
        raise ValueError('invalid_payload')
    if not isinstance(value.get('prompt'), str) or not value['prompt'].strip() or len(value['prompt']) > 32000:
        raise ValueError('invalid_prompt')
    action, size = value.get('action', 'generate'), value.get('size', '2048x1152')
    if action not in {'generate', 'edit'} or not isinstance(size, str) or not re.fullmatch(r'[1-9][0-9]{0,3}x[1-9][0-9]{0,3}', size):
        raise ValueError('unsupported_parameter')
    width, height = map(int, size.split('x'))
    if max(width, height) > 4096 or width * height > 16 * 1024 * 1024:
        raise ValueError('unsupported_size')
    prefer = value.get('prefer_4k', False)
    if type(prefer) is not bool:
        raise ValueError('invalid_prefer_4k')
    quality, background = value.get('quality', 'high'), value.get('background', 'auto')
    if quality not in QUALITIES or background not in {'auto', 'opaque', 'transparent'}:
        raise ValueError('unsupported_parameter')
    complexity = value.get('complexity')
    if complexity is not None and complexity not in {'low', 'medium', 'high'}:
        raise ValueError('unsupported_parameter')
    instructions = value.get('instructions')
    if instructions is not None and (not isinstance(instructions, str) or len(instructions) > 32000):
        raise ValueError('invalid_instructions')
    session_id = value.get('session_id')
    if session_id is not None:
        if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
            raise ValueError('invalid_session_id')
    previous_call_id = value.get('previous_call_id')
    if previous_call_id is not None:
        if not isinstance(previous_call_id, str):
            raise ValueError('invalid_previous_call_id')
        previous_call_id = str(uuid.UUID(previous_call_id))
    session_mode = value.get('session_mode', 'auto')
    if not isinstance(session_mode, str) or session_mode not in SESSION_MODES:
        raise ValueError('unsupported_parameter')
    allow_multi_image = value.get('allow_multi_image', False)
    if type(allow_multi_image) is not bool:
        raise ValueError('unsupported_parameter')
    images = value.get('images', [])
    if not isinstance(images, list) or len(images) > 12 or (action == 'generate' and (images or value.get('mask'))) or (action == 'edit' and not images):
        raise ValueError('invalid_references')
    def checked(item):
        result = image(item, source=True)
        return {key: result[key] for key in ('mime_type', 'data')}
    normalized = {'prompt': value['prompt'], 'action': action, 'size': size, 'prefer_4k': prefer,
                  'quality': {'hd': 'high', 'standard': 'medium'}.get(quality, quality), 'background': background,
                  'images': [checked(item) for item in images],
                  'mask': checked(value['mask']) if value.get('mask') is not None else None,
                  'instructions': instructions}
    if complexity is not None:
        normalized['complexity'] = complexity
    if session_id is not None:
        normalized['session_id'] = session_id
    if previous_call_id is not None:
        normalized['previous_call_id'] = previous_call_id
    if session_id is not None or previous_call_id is not None:
        normalized['session_mode'] = session_mode
    if allow_multi_image:
        normalized['allow_multi_image'] = True
    return normalized


class UpstreamGenerationFailed(Exception):
    def __init__(self, reason_code: str, provider_id: str | None = None, detail: str | None = None):
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.provider_id = provider_id
        self.detail = detail


def _classify_sse_failure(events) -> tuple[str | None, str | None, str | None]:
    refusal_texts: list[str] = []
    tool_errors: list[str] = []
    response_errors: list[str] = []
    has_tool_failure = False
    has_response_failure = False
    has_response_completed = False
    provider_id = None

    def _add_unique(target: list[str], text: str):
        cleaned = text.strip()
        if cleaned and cleaned not in target:
            target.append(cleaned)

    for event in events:
        if not isinstance(event, dict):
            continue
        ev_type = event.get('type')
        resp = event.get('response') if isinstance(event.get('response'), dict) else {}
        rid = resp.get('id') or event.get('response_id')
        if isinstance(rid, str) and rid.strip() and len(rid) <= 256:
            provider_id = rid.strip()
        if ev_type in {'response.failed', 'error'}:
            has_response_failure = True
            err_obj = event.get('error') or resp.get('error') or resp.get('incomplete_details')
            if isinstance(err_obj, dict):
                msg = str(err_obj.get('message') or err_obj.get('reason') or err_obj.get('code') or '').strip()
                if msg:
                    _add_unique(response_errors, msg)
            elif isinstance(err_obj, str) and err_obj.strip():
                _add_unique(response_errors, err_obj)
        if ev_type == 'response.completed':
            has_response_completed = True
            if resp.get('status') in {'failed', 'incomplete', 'cancelled'}:
                has_response_failure = True
                err_obj = resp.get('error') or resp.get('incomplete_details')
                if isinstance(err_obj, dict):
                    msg = str(err_obj.get('message') or err_obj.get('reason') or err_obj.get('code') or '').strip()
                    if msg:
                        _add_unique(response_errors, msg)
            for out_item in resp.get('output', []):
                if not isinstance(out_item, dict):
                    continue
                if out_item.get('type') == 'image_generation_call' and out_item.get('status') in {'failed', 'incomplete', 'cancelled'}:
                    has_tool_failure = True
                    _add_unique(tool_errors, f"image_generation_call status={out_item.get('status')}")
                elif out_item.get('type') == 'message':
                    for part in out_item.get('content', []):
                        if isinstance(part, dict) and part.get('type') in {'output_text', 'refusal'}:
                            _add_unique(refusal_texts, str(part.get('text') or part.get('refusal') or ''))
        item = event.get('item')
        if isinstance(item, dict):
            if item.get('type') == 'image_generation_call' and item.get('status') in {'failed', 'incomplete', 'cancelled'}:
                has_tool_failure = True
                _add_unique(tool_errors, f"image_generation_call status={item.get('status')}")
            elif item.get('type') == 'message':
                for part in item.get('content', []):
                    if isinstance(part, dict) and part.get('type') in {'output_text', 'refusal'}:
                        _add_unique(refusal_texts, str(part.get('text') or part.get('refusal') or ''))
    detail = ' '.join(refusal_texts) or '; '.join(response_errors) or '; '.join(tool_errors) or None
    if detail and len(detail) > 2000:
        detail = detail[:2000]
    if has_tool_failure or ( bool(refusal_texts) and (has_response_completed or has_response_failure)):
        return 'image_safety', provider_id, detail
    if has_response_failure:
        return 'upstream_failed', provider_id, detail
    if has_response_completed:
        return 'no_image_returned', provider_id, detail
    return None, provider_id, None


def final_images(data, *, sse=False):
    """Collect all complete image results in order and extract upstream response_id; partial frames never count."""
    encoded_list: list[str] = []
    seen_keys: set[str] = set()
    provider_response_id: str | None = None

    def _append_image(item_id, encoded):
        if not isinstance(encoded, str) or not encoded:
            return
        dedupe_key = f'id:{item_id}' if isinstance(item_id, str) and item_id.strip() else f'b64:{encoded[:64]}:{len(encoded)}'
        if dedupe_key in seen_keys:
            return
        seen_keys.add(dedupe_key)
        encoded_list.append(encoded)

    if sse:
        for event in data:
            if not isinstance(event, dict):
                continue
            resp = event.get('response') if isinstance(event.get('response'), dict) else {}
            rid = resp.get('id') or event.get('response_id')
            if isinstance(rid, str) and rid.strip() and len(rid) <= 256:
                provider_response_id = rid.strip()
            item = event.get('item', {})
            if event.get('type') in {'response.output_item.done', 'output_item.done'}:
                if isinstance(item, dict) and item.get('type') == 'image_generation_call' and item.get('status') == 'completed':
                    _append_image(item.get('id'), item.get('result'))
            if event.get('type') == 'response.completed':
                for out_item in resp.get('output', []):
                    if isinstance(out_item, dict) and out_item.get('type') == 'image_generation_call' and out_item.get('status') == 'completed':
                        _append_image(out_item.get('id'), out_item.get('result'))
        if not encoded_list:
            reason_code, provider_id, detail = _classify_sse_failure(data)
            if reason_code is not None:
                raise UpstreamGenerationFailed(reason_code, provider_id, detail)
    else:
        if isinstance(data, dict) and data.get('error'):
            err = data.get('error')
            code = str(err.get('code') or err.get('type') or '').lower() if isinstance(err, dict) else ''
            raw_msg = str(err.get('message') or err).strip() if isinstance(err, dict) else str(err).strip()
            msg = raw_msg.lower()
            reason = 'image_safety' if any(k in code or k in msg for k in ('safety', 'policy', 'moderation', 'content_filter')) else 'upstream_failed'
            raise UpstreamGenerationFailed(reason, detail=raw_msg[:2000] if raw_msg else None)
        items = data.get('data') if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            for idx, entry in enumerate(items):
                if isinstance(entry, dict) and isinstance(entry.get('b64_json'), str):
                    _append_image(f'idx:{idx}', entry.get('b64_json'))
    if not encoded_list:
        raise ValueError('missing_final_image')
    validated = []
    for encoded in encoded_list:
        if not isinstance(encoded, str) or len(encoded) > MAX_BYTES * 4 // 3 + 4:
            raise ValueError('missing_final_image')
        decoded = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(decoded)) as output:
            mime = Image.MIME.get(output.format)
        validated.append(image({'mime_type': mime, 'data': encoded}))
    return validated, provider_response_id


def final_image(data, *, sse=False):
    images_list, _ = final_images(data, sse=sse)
    return images_list[-1]


def read_result(response, streaming, *, deadline=None):
    raw = bytearray()
    for part in response.iter_bytes():
        if deadline is not None and time.monotonic() > deadline:
            raise httpx.ReadTimeout('stream_total_timeout')
        raw.extend(part)
        if len(raw) > 128 * 1024 * 1024:
            raise ValueError('response_too_large')
    if not streaming:
        return final_images(json.loads(raw))
    events, lines, event_type = [], [], ''
    def flush():
        if not lines:
            return
        text = '\n'.join(lines)
        if text != '[DONE]':
            value = json.loads(text)
            if not isinstance(value, dict):
                raise ValueError('invalid_event')
            if event_type:
                value.setdefault('type', event_type)
            events.append(value)
    for line in raw.decode('utf-8').splitlines() + ['']:
        if not line:
            flush()
            lines, event_type = [], ''
        elif line.startswith('event:'):
            event_type = line[6:].strip()
        elif line.startswith('data:'):
            lines.append(line[5:].strip())
    return final_images(events, sse=True)


class Execution:
    def __init__(self, calls, client, *, transport=None):
        self.calls, self.client, self.transport = calls, client, transport
        self.models = {m.strip() for m in os.environ.get('CHATGPT_IMAGE_MODELS', DEFAULT_MODELS).split(',') if m.strip()}
        if not self.models or not self.models <= MODELS:
            raise ValueError('invalid_image_models')
        self.prefer_responses = os.environ.get('CHATGPT_PREFER_RESPONSES', 'false').lower() in {'true', '1', 'yes'}
        self.sanitize = os.environ.get('CHATGPT_AUTO_SANITIZE_NEGATIVE_PROMPTS', 'true').lower() in {'true', '1', 'yes'}
        self.session_model = os.environ.get('CHATGPT_SESSION_MODEL', 'gpt-5.6-luna')
        self.actor_auth = os.environ.get('CHATGPT_ACTOR_AUTH', 'local-image-extension')
        try:
            configured_timeout = float(os.environ.get('CHATGPT_STREAM_TOTAL_TIMEOUT', '300'))
        except ValueError:
            configured_timeout = 300.0
        self.stream_total_timeout = configured_timeout if configured_timeout > 0 else 300.0
        with calls.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS channel_results ('
                       'call_id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, created_at TEXT NOT NULL)')

    def _load_stored_images(self, call_id):
        with self.calls.store.connect() as db:
            row = db.execute('SELECT ciphertext FROM channel_results WHERE call_id=?', (call_id,)).fetchone()
        if row is None:
            return []
        decoded = json.loads(self.calls.store.cipher.decrypt(row['ciphertext']))
        if isinstance(decoded, dict) and isinstance(decoded.get('images'), list):
            return [item for item in decoded['images'] if isinstance(item, dict) and item.get('data')]
        if isinstance(decoded, dict) and decoded.get('data'):
            return [decoded]
        return []

    def _build_session_context(self, organization, caller, value):
        session_id = value.get('session_id')
        previous_call_id = value.get('previous_call_id')
        if not session_id and not previous_call_id:
            return None, None
        prev_call = None
        if previous_call_id:
            prev_call = self.calls.get(organization, previous_call_id, caller)
            if prev_call.get('session_id'):
                if session_id and session_id != prev_call['session_id']:
                    raise Conflict('session_mismatch')
                session_id = prev_call['session_id']
            elif not session_id:
                session_id = f'call-{previous_call_id}'
        session = self.calls.get_session(organization, session_id)
        turns = list(session['turns']) if session else []
        last_response_id = session.get('last_response_id') if session else None
        if prev_call is not None:
            if prev_call.get('provider_response_id'):
                last_response_id = prev_call['provider_response_id']
            if not any(isinstance(t, dict) and t.get('call_id') == prev_call['id'] for t in turns):
                turns.append({'call_id': prev_call['id'], 'prompt': '', 'response_id': prev_call.get('provider_response_id')})
        session_mode = value.get('session_mode', 'auto')
        replay_turns = []
        if session_mode in {'auto', 'history_replay'} and turns:
            # Sliding window: anchor first turn + latest turns up to SESSION_MAX_REPLAY_IMAGES
            if len(turns) <= SESSION_MAX_REPLAY_IMAGES:
                selected = turns
            else:
                selected = [turns[0], *turns[-(SESSION_MAX_REPLAY_IMAGES - 1):]]
            max_replay_budget = max(0, 12 - len(value['images']))
            for turn in selected:
                if len(replay_turns) >= max_replay_budget:
                    break
                turn_images = self._load_stored_images(turn.get('call_id'))
                if turn_images:
                    replay_turns.append({
                        'call_id': turn.get('call_id'),
                        'prompt': turn.get('prompt') or '',
                        'image': turn_images[0],
                    })
        context = {
            'session_id': session_id,
            'session_mode': session_mode,
            'prompt_cache_key': (session or {}).get('prompt_cache_key') or f'vf-img-sess-{session_id}',
            'last_response_id': last_response_id,
            'replay_turns': replay_turns,
            'pinned_account_id': (session or {}).get('account_id') or (prev_call.get('account_id') if prev_call else None),
        }
        return session_id, context

    def request(self, value, model, *, session_context=None):
        size = value['size']
        if value['prefer_4k']:
            width, height = map(int, size.split('x'))
            size = SIZES_4K.get(size, '2160x3840' if width < height else '2048x2048' if width == height else '3840x2160')
        prompt = re.sub(r'\n{3,}', '\n\n', NEGATIVE_BLOCK.sub('\n', value['prompt'])).strip() if self.sanitize else value['prompt']
        use_responses = (self.prefer_responses or session_context is not None or value.get('allow_multi_image')) and value['mask'] is None
        if use_responses:
            ratio = _aspect_ratio_tag(size)
            resp_prompt = f'[Aspect Ratio {ratio}] {prompt}' if (ratio and ratio not in prompt) else prompt
            input_messages = []
            if session_context and session_context.get('replay_turns'):
                for idx, turn in enumerate(session_context['replay_turns'], start=1):
                    prior_prompt = turn.get('prompt') or f'Previous image {idx} in this series'
                    input_messages.append({
                        'type': 'message',
                        'role': 'user',
                        'content': [{'type': 'input_text', 'text': prior_prompt}],
                    })
                    img = turn['image']
                    input_messages.append({
                        'type': 'message',
                        'role': 'user',
                        'content': [
                            {'type': 'input_image', 'image_url': 'data:' + img['mime_type'] + ';base64,' + img['data']},
                            {'type': 'input_text', 'text': f'Reference output from previous turn #{idx} in this same visual series. Preserve consistent art direction, lighting, palette, and subject identity.'},
                        ],
                    })
            content = [{'type': 'input_image', 'image_url': 'data:' + item['mime_type'] + ';base64,' + item['data']} for item in value['images']]
            content.append({'type': 'input_text', 'text': resp_prompt})
            input_messages.append({'type': 'message', 'role': 'user', 'content': content})
            effective_action = 'edit' if (value['action'] == 'edit' or (session_context and session_context.get('replay_turns'))) else value['action']
            tool = {'type': 'image_generation', 'action': effective_action, 'model': model, 'size': size,
                    'quality': 'high' if value['quality'] == 'auto' else value['quality'],
                    'background': value['background'], 'output_format': 'png', 'partial_images': 3}
            if value.get('complexity') is not None:
                tool['complexity'] = value['complexity']
            body = {
                'model': self.session_model,
                'instructions': value['instructions'] or INSTRUCTIONS,
                'input': input_messages,
                'tools': [tool],
                'tool_choice': 'auto' if value.get('allow_multi_image') else {'type': 'image_generation'},
                'stream': True,
            }
            if session_context:
                body['prompt_cache_key'] = session_context['prompt_cache_key']
                if session_context.get('last_response_id') and session_context.get('session_mode') != 'history_replay':
                    body['previous_response_id'] = session_context['last_response_id']
            return '/responses', {'json': body}, True
        fields = {'model': model, 'prompt': prompt, 'size': size}
        if value['background'] != 'auto':
            fields['background'] = value['background']
        if value.get('complexity') is not None:
            fields['complexity'] = value['complexity']
        if value['action'] == 'generate':
            fields.update(quality=value['quality'], response_format='b64_json')
            return '/images/generations', {'json': fields}, False
        fields.update(output_format='png', n='1')
        if value['quality'] != 'auto':
            fields['quality'] = value['quality']
        # The gateway accepts image / image[]; image_1 is silently ignored.
        image_field = 'image[]' if len(value['images']) > 1 else 'image'
        files = [(image_field,
                  ('source.png' if index == 0 else 'source_' + str(index) + '.png', base64.b64decode(item['data']), item['mime_type']))
                 for index, item in enumerate(value['images'])]
        if value['mask']:
            files.append(('mask', ('mask.png', base64.b64decode(value['mask']['data']), value['mask']['mime_type'])))
        return '/images/edits', {'data': fields, 'files': files}, False

    def submit(self, organization, caller, operation, task, model, value, account):
        if model not in self.models:
            raise ValueError('capability_not_supported')
        value = payload(value)
        session_id, session_context = self._build_session_context(organization, caller, value)
        effective_account = account
        if session_context and session_context.get('pinned_account_id'):
            if effective_account and effective_account != session_context['pinned_account_id']:
                raise Conflict('session_account_mismatch')
            effective_account = session_context['pinned_account_id']
        row, fresh = self.calls.reserve(
            organization, caller, operation, task, model, value, effective_account,
            action=value['action'], session_id=session_id,
        )
        if not fresh:
            return self.calls.project(row)
        try:
            base, key = origin(row['api_url']), self.calls.credential(row)
            endpoint, arguments, streaming = self.request(value, model, session_context=session_context)
        except (ValueError, Conflict):
            self.calls.diagnosed(row['id'], 'prepare', 'request_preparation_failed')
            self.calls.rejected(row['id'])
            raise
        headers = {'Authorization': 'Bearer ' + key, 'Accept': 'text/event-stream, application/json' if streaming else 'application/json'}
        if streaming and self.actor_auth:
            headers['x-openai-actor-authorization'] = self.actor_auth
        stage, status, request_id = 'transport', None, None
        try:
            if self.transport is None and json.loads(row['proxy_json']) != {'mode': 'direct'}:
                raise ProxyUnavailable()
            with self.transport(organization, json.loads(row['proxy_json'])) if self.transport else nullcontext(self.client) as client:
                session_mode = session_context.get('session_mode') if session_context else None
                deadline = time.monotonic() + self.stream_total_timeout
                for attempt in range(2):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise httpx.ReadTimeout('stream_total_timeout')
                    self.calls.record_upstream_attempt(row['id'])
                    with client.stream('POST', base + endpoint, headers=headers, timeout=remaining,
                                       follow_redirects=False, **arguments) as response:
                        stage, status = 'response', response.status_code
                        request_id = response.headers.get('x-request-id')
                        if request_id and key in request_id:
                            request_id = None
                        if response.status_code in {400, 401, 403, 422}:
                            err_text = ''
                            try:
                                err_text = response.read().decode('utf-8', errors='replace')[:2000]
                            except Exception:
                                err_text = ''
                            if (
                                attempt == 0
                                and response.status_code == 400
                                and streaming
                                and session_mode == 'auto'
                                and isinstance(arguments.get('json'), dict)
                                and 'previous_response_id' in arguments['json']
                                and 'previous_response_id' in err_text
                            ):
                                arguments = {'json': {k: v for k, v in arguments['json'].items() if k != 'previous_response_id'}}
                                continue
                            self.calls.diagnosed(row['id'], stage, 'upstream_http_error', status, request_id)
                            self.calls.rejected(row['id'])
                            break
                        elif response.is_success:
                            stage = 'decode'
                            images_out, provider_response_id = read_result(response, streaming, deadline=deadline)
                            self.finish(
                                row['id'],
                                images_out,
                                provider_id=request_id,
                                provider_response_id=provider_response_id,
                                session_id=session_id,
                                organization=organization,
                                account_id=row['account_id'],
                                prompt_text=value['prompt'],
                            )
                            break
                        else:
                            self.calls.diagnosed(row['id'], stage, 'upstream_http_error', status, request_id)
                            break
        except ProxyUnavailable:
            self.calls.diagnosed(row['id'], 'prepare', 'proxy_unavailable')
            self.calls.rejected(row['id'])
            raise Conflict('proxy_unavailable') from None
        except UpstreamGenerationFailed as exc:
            self.finish(row['id'], None, reason_code=exc.reason_code, provider_id=exc.provider_id, error_detail=exc.detail)
        except httpx.TimeoutException:
            self.calls.diagnosed(row['id'], stage, 'upstream_timeout', status, request_id)
        except httpx.HTTPError:
            self.calls.diagnosed(row['id'], stage, 'upstream_transport_error', status, request_id)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, Image.DecompressionBombError):
            self.calls.diagnosed(row['id'], stage, 'invalid_image_response', status, request_id)
        return self.calls.project(self.calls.get(organization, row['id'], caller))

    def finish(
        self,
        call_id,
        output,
        *,
        reason_code=None,
        provider_id=None,
        provider_response_id=None,
        error_detail=None,
        session_id=None,
        organization=None,
        account_id=None,
        prompt_text=None,
    ):
        timestamp = now()
        error_json = json.dumps({'code': reason_code, 'message': error_detail}, ensure_ascii=False) if error_detail else None
        with self.calls.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state FROM channel_calls WHERE id=?', (call_id,)).fetchone()
            if row is None or row['state'] != 'acceptance_unknown':
                return
            if output is not None:
                stored_payload = {'images': output} if isinstance(output, list) else output
                encrypted = self.calls.store.cipher.encrypt(json.dumps(stored_payload).encode())
                db.execute('INSERT INTO channel_results VALUES (?,?,?)', (call_id, encrypted, timestamp))
                db.execute(
                    "UPDATE channel_calls SET state='completed',accepted=1,"
                    "provider_request_id=COALESCE(?,provider_request_id),"
                    "provider_response_id=COALESCE(?,provider_response_id),"
                    "updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                    (provider_id, provider_response_id, timestamp, timestamp, call_id),
                )
                if session_id and organization and account_id:
                    self.calls.upsert_session(
                        db,
                        organization,
                        session_id,
                        account_id,
                        call_id,
                        provider_response_id,
                        {'call_id': call_id, 'prompt': (prompt_text or '')[:4000], 'response_id': provider_response_id},
                    )
            else:
                db.execute("UPDATE channel_calls SET state='failed',accepted=1,provider_request_id=COALESCE(?,provider_request_id),"
                           "reason_code=?,error_json=?,updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                           (provider_id, reason_code, error_json, timestamp, timestamp, call_id))

    def result(self, organization, caller, call_id):
        row = self.calls.get(organization, call_id, caller)
        with self.calls.store.connect() as db:
            result = db.execute('SELECT ciphertext FROM channel_results WHERE call_id=?', (call_id,)).fetchone()
        if result is None:
            raise Conflict('result_not_available')
        decoded = json.loads(self.calls.store.cipher.decrypt(result['ciphertext']))
        if isinstance(decoded, dict) and isinstance(decoded.get('images'), list) and decoded['images']:
            images_out = decoded['images']
            primary = images_out[0]
        else:
            primary = decoded
            images_out = [decoded]
        return {**self.calls.project(row), 'image': primary, 'images': images_out}
