#!/usr/bin/env python3
"""Capriole bridge acceptance probes (a)-(d) + history + fast-model + stream-tools.
Runs against a locally running bridge. Prints full response shapes."""
import json
import os
import requests

B = os.environ.get('CAPRIOLE_BRIDGE_URL', 'http://127.0.0.1:8787')
WEATHER_TOOL = [{
    'type': 'function',
    'function': {
        'name': 'get_weather',
        'description': 'Get the current weather for a city',
        'parameters': {
            'type': 'object',
            'properties': {'city': {'type': 'string', 'description': 'City name'}},
            'required': ['city'],
        },
    },
}]


def show(label, obj):
    print(f'\n===== {label} =====')
    print(json.dumps(obj, indent=1, ensure_ascii=False)[:2600])


def post(payload, stream=False):
    r = requests.post(B + '/v1/chat/completions', json=payload, stream=stream, timeout=600)
    return r


# (a) plain chat, non-stream
r = post({'model': 'openai/gpt-6.2-astra',
          'messages': [{'role': 'user', 'content': 'Reply with exactly: PONG'}]})
show('(a) plain non-stream status %s' % r.status_code, r.json())

# (b) streaming
r = post({'model': 'openai/gpt-6.2-astra', 'stream': True,
          'messages': [{'role': 'user', 'content': 'Count from 1 to 5, comma-separated, nothing else.'}]},
         stream=True)
print('\n===== (b) streaming status %s =====' % r.status_code)
text = ''
n = 0
finish = None
for line in r.iter_lines(decode_unicode=True):
    if not line or not line.startswith('data:'):
        continue
    payload = line[5:].strip()
    if payload == '[DONE]':
        print('  [DONE]')
        break
    ev = json.loads(payload)
    n += 1
    if n <= 3 or ev['choices'] and ev['choices'][0].get('finish_reason'):
        print('  chunk:', json.dumps(ev, ensure_ascii=False)[:300])
    if ev.get('choices'):
        d = ev['choices'][0].get('delta') or {}
        text += d.get('content') or ''
        if ev['choices'][0].get('finish_reason'):
            finish = ev['choices'][0]['finish_reason']
print('  total chunks:', n, 'finish:', finish, 'assembled:', repr(text))

# (e) history-mode multi-turn context
r = post({'model': 'openai/gpt-6.2-astra',
          'messages': [
              {'role': 'user', 'content': 'My codename is ORANGE-42. Remember it.'},
              {'role': 'assistant', 'content': 'Got it, your codename is ORANGE-42.'},
              {'role': 'user', 'content': 'What is my codename? Reply with exactly the codename.'}]})
show('(e) history context status %s' % r.status_code, r.json())

# (c) tool call — Thinking model (account default flagship)
r = post({'model': 'anthropic/claude-fable-5-2-thinking', 'tools': WEATHER_TOOL,
          'messages': [{'role': 'user', 'content': "What's the weather in Jakarta right now? Use the get_weather tool."}]})
jc = r.json()
show('(c) tool-call Thinking status %s' % r.status_code, jc)
assistant_msg = jc['choices'][0]['message'] if jc.get('choices') else {}

# (d) tool-result follow-up (same conversation, serialized by the shim)
tool_id = None
if assistant_msg.get('tool_calls'):
    tool_id = assistant_msg['tool_calls'][0]['id']
msgs = [
    {'role': 'user', 'content': "What's the weather in Jakarta right now? Use the get_weather tool."},
    assistant_msg,
    {'role': 'tool', 'tool_call_id': tool_id,
     'content': json.dumps({'city': 'Jakarta', 'temp_c': 31, 'condition': 'sunny', 'humidity_pct': 78})},
]
r = post({'model': 'anthropic/claude-fable-5-2-thinking', 'tools': WEATHER_TOOL, 'messages': msgs})
show('(d) tool-result follow-up status %s' % r.status_code, r.json())

# (f) tool call — Fast model compliance
r = post({'model': 'zai/glm-5.3-flash', 'tools': WEATHER_TOOL,
          'messages': [{'role': 'user', 'content': "What's the weather in Springfield right now? Use the get_weather tool."}]})
show('(f) tool-call Fast (glm-5.3-flash) status %s' % r.status_code, r.json())

# (g) tool call — streaming shape
r = post({'model': 'anthropic/claude-fable-5-2-thinking', 'tools': WEATHER_TOOL, 'stream': True,
          'messages': [{'role': 'user', 'content': "What's the weather in Riverton right now? Use the get_weather tool."}]},
         stream=True)
print('\n===== (g) streaming tool-call status %s =====' % r.status_code)
for line in r.iter_lines(decode_unicode=True):
    if not line or not line.startswith('data:'):
        continue
    payload = line[5:].strip()
    if payload == '[DONE]':
        print('  [DONE]')
        break
    print('  chunk:', payload[:420])

print('\nALL PROBES DONE')
