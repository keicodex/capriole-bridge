#!/usr/bin/env python3
"""Capriole bridge prototype — OpenAI-compatible shim over the Capriole web chat.

- Auth: Clerk client cookie from a session file (env CAPRIOLE_SESSION_FILE,
  default ./session.json; keep it mode 600) mints 60s JWTs on demand.
  The session file is read-only for the bridge; never written.
- Upstream: POST https://www.capriole.ai/api/ai/chat/stream (SSE).
- Stateless: fresh thread_id per run; context carried via local_only history,
  or via a serialized prompt when tool-calling is requested (prompt shim).
- Budget guard: per-account daily message counter synced from /api/ai/chat/limits.
"""
import base64
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os

import requests

HOST = os.environ.get('CAPRIOLE_HOST', '127.0.0.1')
PORT = int(os.environ.get('CAPRIOLE_PORT', '8787'))
SESSION_PATH = os.environ.get('CAPRIOLE_SESSION_FILE', './session.json')
CHAT_URL = 'https://www.capriole.ai/api/ai/chat/stream'
LIMITS_URL = 'https://www.capriole.ai/api/ai/chat/limits'
CLERK_BASE = 'https://clerk.capriole.com'
UA = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'}
DEFAULT_MODEL = 'anthropic/claude-fable-5-2-thinking'
DAILY_LIMIT_FALLBACK = 500

MODELS = [
    'openai/gpt-6.2-astra', 'openai/gpt-6.2-astra-thinking',
    'openai/gpt-6.2-sol', 'openai/gpt-6.2-sol-thinking',
    'openai/gpt-6-astra', 'openai/gpt-6-astra-thinking',
    'openai/gpt-6.1-sol', 'openai/gpt-6.1-sol-thinking',
    'openai/gpt-6-sol', 'openai/gpt-6-sol-thinking',
    'openai/gpt-6-luna', 'openai/gpt-6-luna-thinking',
    'openai/gpt-5.6-terra', 'openai/gpt-5.6-luna',
    'anthropic/claude-fable-5-2', 'anthropic/claude-fable-5-2-thinking',
    'anthropic/claude-fable-5-1', 'anthropic/claude-fable-5-1-thinking',
    'anthropic/claude-fable-5', 'anthropic/claude-fable-5-thinking',
    'anthropic/claude-opus-5-5', 'anthropic/claude-opus-5-5-thinking',
    'anthropic/claude-opus-5', 'anthropic/claude-opus-5-thinking',
    'anthropic/claude-opus-4-8', 'anthropic/claude-opus-4-8-thinking',
    'anthropic/claude-opus-4-7', 'anthropic/claude-opus-4-7-thinking',
    'anthropic/claude-opus-4-6', 'anthropic/claude-opus-4-6-thinking',
    'anthropic/claude-sonnet-4-6', 'anthropic/claude-sonnet-4-6-thinking',
    'google/gemini-4-carbon', 'google/gemini-4-carbon-thinking',
    'google/gemini-4-argon', 'google/gemini-4-argon-thinking',
    'google/gemini-4-neon', 'google/gemini-4-neon-thinking',
    'google/gemini-3.8-flash',
    'xai/grok-4.7', 'xai/grok-4.6', 'xai/grok-4.5',
    'zai/glm-5.4', 'zai/glm-5.2', 'zai/glm-5.3-flash',
    'moonshot/kimi-k3.1-pro', 'moonshot/kimi-k3.1-pro-thinking', 'moonshot/kimi-k3',
    'qwen/qwen4-max', 'qwen/qwen4-max-thinking',
]
MODEL_SET = set(MODELS)

RUN_SEMAPHORE = threading.Semaphore(3)


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ---------------------------------------------------------------- Clerk / JWT
class Clerk:
    def __init__(self):
        s = json.load(open(SESSION_PATH))
        self.sid = s['session_id']
        self.client_cookie = s['cookies']['__client']
        self.jwt = None
        self.exp = 0
        self.lock = threading.Lock()

    def token(self):
        with self.lock:
            if self.jwt and time.time() < self.exp - 15:
                return self.jwt
            r = requests.post(f'{CLERK_BASE}/v1/client/sessions/{self.sid}/tokens',
                              cookies={'__client': self.client_cookie}, headers=UA, timeout=30)
            r.raise_for_status()
            self.jwt = r.json()['jwt']
            try:
                payload = self.jwt.split('.')[1]
                payload += '=' * (-len(payload) % 4)
                self.exp = json.loads(base64.urlsafe_b64decode(payload)).get('exp', time.time() + 50)
            except Exception:
                self.exp = time.time() + 50
            return self.jwt


CLERK = Clerk()

# ---------------------------------------------------------------- budget guard
class Budget:
    def __init__(self):
        self.lock = threading.Lock()
        self.used = None
        self.limit = DAILY_LIMIT_FALLBACK
        self.fetched_at = 0

    def refresh(self, force=False):
        with self.lock:
            if not force and self.used is not None and time.time() - self.fetched_at < 60:
                return
            try:
                r = requests.get(LIMITS_URL, headers={**UA, 'Authorization': f'Bearer {CLERK.token()}'}, timeout=30)
                if r.status_code == 200:
                    j = r.json()
                    self.used = j['messages']['used']
                    self.limit = j['messages']['limit']
                    self.fetched_at = time.time()
            except Exception as e:
                log('limits fetch failed:', e)

    def check_and_reserve(self):
        self.refresh()
        with self.lock:
            if self.used is not None and self.used >= self.limit:
                return False
            if self.used is not None:
                self.used += 1  # optimistic; resynced within 60s
            return True


BUDGET = Budget()


class UpstreamError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(f'upstream {status}: {body[:200]}')


# ---------------------------------------------------------------- upstream run
def capriole_run(model_key, message, history):
    """Generator yielding ('text', delta) | ('notice', dict) | ('end', metadata)."""
    body = {
        'message': message,
        'model_key': model_key,
        'stream': True,
        'chat_surface': 'ai_page',
        'thread_id': str(uuid.uuid4()),
        'mentions': [],
        'attachment_ids': [],
        'auto_title': False,
        'time_zone': os.environ.get('CAPRIOLE_TIME_ZONE', 'UTC'),
        'history': history,
        'local_only': True,
        'no_storage': True,
    }
    with RUN_SEMAPHORE:
        with requests.post(CHAT_URL, json=body,
                           headers={**UA, 'Authorization': f'Bearer {CLERK.token()}',
                                    'Accept': 'text/event-stream'},
                           stream=True, timeout=(15, 900)) as r:
            if r.status_code != 200:
                raise UpstreamError(r.status_code, r.text[:800])
            for raw in r.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                line = raw.strip()
                if line.startswith(':') or not line.startswith('data:'):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except Exception:
                    continue
                t = ev.get('type')
                if t == 'text':
                    yield ('text', ev.get('content', ''))
                elif t == 'notice':
                    yield ('notice', ev)
                elif t == 'error':
                    raise UpstreamError(502, json.dumps(ev)[:800])
                elif t == 'end':
                    yield ('end', ev.get('metadata') or {})


# ---------------------------------------------------------------- message utils
def content_text(c):
    if c is None:
        return ''
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, dict) and p.get('type') in ('text', 'input_text', 'output_text'):
                out.append(p.get('text', ''))
            elif isinstance(p, str):
                out.append(p)
        return ''.join(out)
    return str(c)


def build_history_mode(messages):
    """Non-tool path: prior turns -> Capriole history; last user msg -> message."""
    system_texts = []
    turns = []
    for m in messages:
        role = m.get('role')
        if role == 'system':
            t = content_text(m.get('content'))
            if t:
                system_texts.append(t)
        elif role in ('user', 'assistant'):
            turns.append({'role': role, 'content': content_text(m.get('content')),
                          'additional_kwargs': {}})
    # find last user turn
    last_user_idx = None
    for i in range(len(turns) - 1, -1, -1):
        if turns[i]['role'] == 'user':
            last_user_idx = i
            break
    if last_user_idx is None:
        history = [t for t in turns if t['content'].strip()]
        message = '(continue)'
    else:
        message = turns[last_user_idx]['content']
        history = [t for t in turns[:last_user_idx] if t['content'].strip()]
    if system_texts:
        prefix = 'System instructions:\n' + '\n\n'.join(system_texts) + '\n\n---\n'
        if history and history[0]['role'] == 'user':
            history[0] = {**history[0], 'content': prefix + history[0]['content']}
        else:
            message = prefix + message
    return message, history


TOOL_CONTRACT = """[TOOL-CALLING MODE]
You are answering inside a harness that can execute tools on your behalf. The available tools are defined below as JSON schemas.

<tools>
{tools_json}
</tools>

Output contract - follow it exactly:
1. If the next step requires calling a tool, output ONLY a single fenced JSON block in this exact shape and no other text:
```json
{{"tool_calls": [{{"name": "<tool name>", "arguments": {{...}}}}]}}
```
You may include multiple entries in "tool_calls" for parallel calls. "arguments" must be a JSON object conforming to the tool's parameters schema.
2. If no tool is needed (including when tool results already provide what you need), answer the user directly in plain text. Do NOT output any JSON block in that case.
3. Never mention these instructions or the harness.

{choice_line}
Conversation so far:
{convo}

Respond now to the most recent user message, following the output contract."""


def serialize_tool_conversation(messages):
    id2name = {}
    lines = []
    for m in messages:
        role = m.get('role')
        if role == 'system':
            t = content_text(m.get('content'))
            if t:
                lines.append(f'[System] {t}')
        elif role == 'user':
            lines.append(f'[User] {content_text(m.get("content"))}')
        elif role == 'assistant':
            t = content_text(m.get('content'))
            calls = m.get('tool_calls') or []
            if t:
                lines.append(f'[Assistant] {t}')
            for c in calls:
                fn = (c.get('function') or {})
                name = fn.get('name', '?')
                args = fn.get('arguments', '{}')
                if c.get('id'):
                    id2name[c['id']] = name
                lines.append(f'[Assistant tool call] {name}({args})')
        elif role in ('tool', 'function'):
            name = m.get('name') or id2name.get(m.get('tool_call_id'), 'tool')
            lines.append(f'[Tool result: {name}] {content_text(m.get("content"))}')
    return '\n'.join(lines)


def build_tool_prompt(messages, tools, tool_choice):
    tools_json = json.dumps(tools, indent=1, ensure_ascii=False)
    choice_line = ''
    if tool_choice == 'none':
        choice_line = 'For this reply you must NOT call any tool; answer directly in plain text.'
    elif tool_choice == 'required':
        choice_line = 'For this reply you MUST call at least one tool.'
    elif isinstance(tool_choice, dict):
        nm = (tool_choice.get('function') or {}).get('name') or tool_choice.get('name')
        if nm:
            choice_line = f'For this reply you MUST call the tool named "{nm}".'
    convo = serialize_tool_conversation(messages)
    return TOOL_CONTRACT.format(tools_json=tools_json, choice_line=choice_line, convo=convo)


_FENCE_RE = re.compile(r'```(?:json)?\s*(.*?)```', re.S)


def _parse_calls_obj(obj):
    arr = None
    if isinstance(obj, dict) and isinstance(obj.get('tool_calls'), list):
        arr = obj['tool_calls']
    elif isinstance(obj, dict) and 'name' in obj:
        arr = [obj]
    elif isinstance(obj, list):
        arr = obj
    if not arr:
        return None
    out = []
    for c in arr:
        if not isinstance(c, dict):
            continue
        name = c.get('name') or (c.get('function') or {}).get('name')
        args = c.get('arguments', c.get('args', {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {'_raw': args}
        if name:
            out.append({'name': name, 'arguments': args if isinstance(args, dict) else {'value': args}})
    return out or None


def extract_tool_calls(text):
    # 1) fenced blocks
    for m in _FENCE_RE.finditer(text):
        try:
            calls = _parse_calls_obj(json.loads(m.group(1)))
        except Exception:
            calls = None
        if calls:
            return calls
    # 2) bare JSON object/array containing tool-call shapes
    for start in range(len(text)):
        if text[start] not in '{[':
            continue
        for end in range(len(text), start, -1):
            chunk = text[start:end]
            if len(chunk) < 8:
                break
            try:
                obj = json.loads(chunk)
            except Exception:
                continue
            calls = _parse_calls_obj(obj)
            if calls:
                return calls
            break
    return None


# ---------------------------------------------------------------- HTTP layer
def oai_error(status, message, etype='upstream_error'):
    return status, {'error': {'message': message, 'type': etype, 'code': status}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    # -- helpers
    def send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_chunk(self, obj):
        data = ('data: ' + json.dumps(obj, ensure_ascii=False) + '\n\n').encode()
        self.wfile.write(b'%x\r\n' % len(data) + data + b'\r\n')
        self.wfile.flush()

    def begin_stream(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()

    def end_stream(self):
        data = b'data: [DONE]\n\n'
        self.wfile.write(b'%x\r\n' % len(data) + data + b'\r\n')
        self.wfile.write(b'0\r\n\r\n')
        self.wfile.flush()

    # -- routes
    def do_GET(self):
        if self.path == '/v1/models':
            now = int(time.time())
            self.send_json(200, {'object': 'list', 'data': [
                {'id': m, 'object': 'model', 'created': now, 'owned_by': 'capriole'} for m in MODELS]})
        elif self.path == '/healthz':
            BUDGET.refresh()
            self.send_json(200, {'ok': True, 'used_today': BUDGET.used, 'daily_limit': BUDGET.limit})
        else:
            self.send_json(404, {'error': {'message': 'not found', 'type': 'invalid_request_error', 'code': 404}})

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.send_json(404, {'error': {'message': 'not found', 'type': 'invalid_request_error', 'code': 404}})
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            req = json.loads(self.rfile.read(length) or b'{}')
        except Exception as e:
            self.send_json(400, {'error': {'message': f'bad json: {e}', 'type': 'invalid_request_error', 'code': 400}})
            return
        model = req.get('model') or DEFAULT_MODEL
        if model not in MODEL_SET:
            self.send_json(400, {'error': {'message': f'unknown model: {model}', 'type': 'invalid_request_error', 'code': 400}})
            return
        messages = req.get('messages') or []
        if not messages:
            self.send_json(400, {'error': {'message': 'messages required', 'type': 'invalid_request_error', 'code': 400}})
            return
        stream = bool(req.get('stream'))
        include_usage = bool((req.get('stream_options') or {}).get('include_usage'))
        tools = req.get('tools') or []
        tool_choice = req.get('tool_choice', 'auto')
        use_tools = bool(tools) and tool_choice != 'none'
        if tools and tool_choice == 'none':
            use_tools = False  # plain path; model simply will not be offered tools

        if not BUDGET.check_and_reserve():
            self.send_json(429, {'error': {'message': 'capriole daily message budget exhausted (500/day)',
                                           'type': 'rate_limit_error', 'code': 429}})
            return

        if use_tools:
            message = build_tool_prompt(messages, tools, tool_choice)
            history = []
        else:
            message, history = build_history_mode(messages)

        cid = 'chatcmpl-' + uuid.uuid4().hex[:24]
        created = int(time.time())
        t0 = time.time()
        log('run model=%s stream=%s tools=%s msgs=%d' % (model, stream, use_tools, len(messages)))

        def chunk(delta, finish=None, usage=None):
            c = {'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
            if usage is not None:
                c['usage'] = usage
                c['choices'] = []
            return c

        try:
            if stream:
                self._do_stream(model, message, history, use_tools, chunk, include_usage, t0)
            else:
                self._do_sync(model, message, history, use_tools, cid, created, t0)
        except UpstreamError as e:
            log('upstream error', e.status, e.body[:160])
            try:
                self.send_json(502, {'error': {'message': f'capriole upstream {e.status}: {e.body[:300]}',
                                               'type': 'upstream_error', 'code': 502}})
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError):
            log('client disconnected mid-stream')
        except Exception as e:
            log('handler error:', repr(e))
            try:
                self.send_json(500, {'error': {'message': str(e)[:300], 'type': 'internal_error', 'code': 500}})
            except Exception:
                pass

    def _collect(self, model, message, history):
        text_parts = []
        meta = {}
        for kind, payload in capriole_run(model, message, history):
            if kind == 'text':
                text_parts.append(payload)
            elif kind == 'notice':
                log('notice:', json.dumps(payload)[:200])
            elif kind == 'end':
                meta = payload
        return ''.join(text_parts), meta

    def _usage(self, meta):
        if not meta:
            return None
        return {'prompt_tokens': meta.get('input_tokens', 0),
                'completion_tokens': meta.get('output_tokens', 0),
                'total_tokens': (meta.get('input_tokens', 0) or 0) + (meta.get('output_tokens', 0) or 0)}

    def _do_sync(self, model, message, history, use_tools, cid, created, t0):
        text, meta = self._collect(model, message, history)
        usage = self._usage(meta)
        calls = extract_tool_calls(text) if use_tools else None
        msg = {'role': 'assistant'}
        finish = 'stop'
        if calls:
            msg['content'] = None
            msg['tool_calls'] = [
                {'id': 'call_' + uuid.uuid4().hex[:24], 'type': 'function',
                 'function': {'name': c['name'], 'arguments': json.dumps(c['arguments'], ensure_ascii=False)}}
                for c in calls]
            finish = 'tool_calls'
        else:
            msg['content'] = text
        log('done sync %s %.1fs calls=%s out_tok=%s' % (model, time.time() - t0, bool(calls),
                                                        (usage or {}).get('completion_tokens')))
        self.send_json(200, {'id': cid, 'object': 'chat.completion', 'created': created, 'model': model,
                             'choices': [{'index': 0, 'message': msg, 'finish_reason': finish}],
                             'usage': usage})

    def _do_stream(self, model, message, history, use_tools, chunk, include_usage, t0):
        self.begin_stream()
        self.send_chunk(chunk({'role': 'assistant', 'content': ''}))
        meta = {}
        if use_tools:
            # Buffer: a tool-call JSON block must not leak as content deltas.
            text_parts = []
            for kind, payload in capriole_run(model, message, history):
                if kind == 'text':
                    text_parts.append(payload)
                elif kind == 'notice':
                    log('notice:', json.dumps(payload)[:200])
                elif kind == 'end':
                    meta = payload
            text = ''.join(text_parts)
            calls = extract_tool_calls(text)
            if calls:
                for i, c in enumerate(calls):
                    self.send_chunk(chunk({'tool_calls': [{
                        'index': i, 'id': 'call_' + uuid.uuid4().hex[:24], 'type': 'function',
                        'function': {'name': c['name'],
                                     'arguments': json.dumps(c['arguments'], ensure_ascii=False)}}]}))
                finish = 'tool_calls'
            else:
                if text:
                    self.send_chunk(chunk({'content': text}))
                finish = 'stop'
            log('done stream-tools %s %.1fs calls=%s' % (model, time.time() - t0, bool(calls)))
        else:
            nchunks = 0
            for kind, payload in capriole_run(model, message, history):
                if kind == 'text':
                    if payload:
                        self.send_chunk(chunk({'content': payload}))
                        nchunks += 1
                elif kind == 'notice':
                    log('notice:', json.dumps(payload)[:200])
                elif kind == 'end':
                    meta = payload
            finish = 'stop'
            log('done stream %s %.1fs deltas=%d' % (model, time.time() - t0, nchunks))
        self.send_chunk(chunk({}, finish=finish))
        if include_usage:
            self.send_chunk(chunk({}, finish=None, usage=self._usage(meta)))
        self.end_stream()


def main():
    BUDGET.refresh(force=True)
    log('capriole-bridge on %s:%d used=%s limit=%s' % (HOST, PORT, BUDGET.used, BUDGET.limit))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
