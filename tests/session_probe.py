#!/usr/bin/env python3
"""Capriole phase-2 probe #1: mint JWT from stored session, read limits,
one chat round-trip from your own machine, read limits again. Prints shapes only."""
import json, os, sys, uuid
import requests

S = json.load(open(os.environ.get('CAPRIOLE_SESSION_FILE', './session.json')))
SID = S['session_id']
CLIENT = S['cookies']['__client']
UA = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'}


def mint_jwt():
    r = requests.post(f'https://clerk.capriole.com/v1/client/sessions/{SID}/tokens',
                      cookies={'__client': CLIENT}, headers=UA, timeout=30)
    print('MINT status', r.status_code)
    if r.status_code != 200:
        print('MINT body:', r.text[:600])
        return None
    j = r.json()
    jwt = j.get('jwt')
    print('MINT ok, jwt len', len(jwt) if jwt else None, 'keys', list(j.keys()))
    return jwt


def limits(jwt):
    r = requests.get('https://www.capriole.ai/api/ai/chat/limits',
                     headers={**UA, 'Authorization': f'Bearer {jwt}'}, timeout=30)
    print('LIMITS status', r.status_code)
    if r.status_code == 200:
        j = r.json()
        print('LIMITS messages', j.get('messages'), 'images', j.get('images'), 'resets_at', j.get('resets_at'))
        return j
    print('LIMITS body:', r.text[:400])
    return None


def main():
    jwt = mint_jwt()
    if not jwt:
        print('RESULT: JWT mint failed - cookie may not be portable to VPS IP')
        sys.exit(2)
    before = limits(jwt)
    body = {
        'message': 'Reply with exactly: OK',
        'model_key': 'openai/gpt-6.2-astra',
        'stream': True,
        'chat_surface': 'ai_page',
        'thread_id': str(uuid.uuid4()),
        'mentions': [],
        'attachment_ids': [],
        'auto_title': False,
    }
    r = requests.post('https://www.capriole.ai/api/ai/chat/stream', json=body,
                      headers={**UA, 'Authorization': f'Bearer {jwt}', 'Accept': 'text/event-stream'},
                      stream=True, timeout=180)
    print('CHAT status', r.status_code, 'run_id', r.headers.get('X-Chat-Run-Id'),
          'ctype', r.headers.get('Content-Type'))
    if r.status_code != 200:
        print('CHAT body:', r.text[:800])
        print('RESULT: chat failed')
        sys.exit(3)
    text = ''
    end_meta = None
    for raw in r.iter_lines(decode_unicode=True):
        if raw is None:
            continue
        line = raw.strip()
        if not line or line.startswith(':'):
            if line:
                print('SSE comment:', line[:80])
            continue
        if line.startswith('data:'):
            payload = line[5:].strip()
            try:
                ev = json.loads(payload)
            except Exception:
                print('SSE unparsed:', payload[:200])
                continue
            t = ev.get('type')
            if t == 'text':
                text += ev.get('content', '')
                print('SSE text delta len', len(ev.get('content', '')))
            elif t == 'end':
                end_meta = ev.get('metadata')
                print('SSE end metadata:', json.dumps(end_meta))
            else:
                print('SSE event:', t, json.dumps(ev)[:220])
    print('FULL TEXT:', repr(text))
    after = limits(jwt)
    if before and after:
        print('MESSAGE DELTA:', after['messages']['used'] - before['messages']['used'])
    print('RESULT: OK' if text.strip() else 'RESULT: empty text')


if __name__ == '__main__':
    main()
