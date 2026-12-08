# capriole-bridge

An OpenAI-compatible bridge over the **Capriole AI web chat**. The official
Capriole API meters tokens, but a Premium chat subscription is unmetered by
tokens — so this bridge speaks to the same streaming endpoint the web app
itself uses and re-exposes it as a standard `/v1/chat/completions` API,
including **tool calls** (which the web chat does not offer natively, and
whose "thinking" model variants are not exposed on the public API at all).

## How it works

```
OpenAI client ──► capriole-bridge ──► Capriole web chat (SSE)
                  │  ├─ Clerk session cookie ──► mint 60 s JWT (on demand)
                  │  ├─ POST /api/ai/chat/stream  (fresh thread, no_storage)
                  │  └─ SSE events ──► OpenAI chunks / completions
                  └─ budget guard ◄── GET /api/ai/chat/limits
```

- **Auth.** The bridge holds a Clerk *client session* for one Capriole
  account in a JSON session file. It mints short-lived (60 s) JWTs from the
  `__client` cookie on demand and caches them until just before expiry. The
  session file is only ever read, never written. Capriole accounts run in
  Clerk *single-session mode*: signing in anywhere else revokes the session
  the bridge is using, and a fresh sign-in requires an email-code step — so
  treat the session file as the one credential that matters and keep it
  mode `600`.
- **Stateless runs.** Every request runs on a fresh upstream thread with
  `local_only` + `no_storage`: no conversation state persists server-side,
  so context can never leak between callers. Multi-turn context is carried
  by the request itself, mapped into the upstream `history` array.
- **Tool calls via prompt shim.** When a request carries `tools`, the whole
  conversation (system / user / assistant / tool calls / tool results) is
  serialized into a single prompt with a strict output contract: the model
  either answers in plain text or emits one fenced JSON block
  (`{"tool_calls": [{"name": ..., "arguments": {...}}]}`). The bridge parses
  the reply and re-emits proper OpenAI `tool_calls` (buffered in streaming
  mode, so a tool JSON block never leaks as content deltas).
- **Budget guard.** Chat on Premium is token-unmetered but capped at
  **500 messages/day per account** (plus 100 images/day), resetting at
  00:00 UTC. The bridge syncs the counter from `/api/ai/chat/limits`,
  reserves one message per run, and returns `429` when the day is spent.
  Upstream runs are capped at 3 concurrent.

## Endpoints

| Route | Behaviour |
|---|---|
| `GET /v1/models` | The 50 chat model keys, OpenAI list shape |
| `GET /healthz` | `{ok, used_today, daily_limit}` from the limits endpoint (60 s cache) |
| `POST /v1/chat/completions` | stream + non-stream; `tools` / `tool_choice` (`auto` / `none` / `required` / named) via the shim; unknown model → `400`; budget exhausted → `429` |

Model keys look like `anthropic/claude-fable-5-2-thinking`,
`openai/gpt-6.2-astra`, `google/gemini-4-carbon-thinking`, `xai/grok-4.6`,
`zai/glm-5.3-flash`, `moonshot/kimi-k3.1-pro`, `qwen/qwen4-max`, …
Every `-thinking` variant is chat-only (`supportsPublicApi: false` upstream).

## Setup

You need a Capriole account with a Premium chat plan and a Clerk session
file for it. The session file is a JSON document shaped like:

```json
{ "session_id": "<clerk session id>", "cookies": { "__client": "<clerk client cookie>" } }
```

Capture it from your own signed-in browser session (Clerk client cookie +
active session id), store it outside the repo, and `chmod 600` it.

```bash
pip install requests
cp .env.example .env        # adjust paths/ports if needed
CAPRIOLE_SESSION_FILE=/path/to/session.json python3 bridge.py
```

Configuration is via environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `CAPRIOLE_SESSION_FILE` | `./session.json` | Path to the Clerk session file |
| `CAPRIOLE_HOST` | `127.0.0.1` | Bind host (keep it on localhost) |
| `CAPRIOLE_PORT` | `8787` | Bind port |
| `CAPRIOLE_TIME_ZONE` | `UTC` | Time zone label sent with chat runs |

Run it under your service manager of choice (systemd example in
`capriole-bridge.service.example`).

## Known limitations

- **Native-search override.** Capriole chat models can web-search. For a
  question the model can answer by searching, a thinking model may ignore
  the tool contract and answer directly — even with
  `tool_choice: "required"`. When the tool is the *only* possible source
  (internal lookups, order status, …), compliance is exact.
- **Tool-mode streaming is buffered**: the first visible token arrives after
  the upstream run completes (a tool JSON block must never leak).
- **Usage numbers include Capriole's injected system prompt** (~5–6k tokens
  per run), so `prompt_tokens` overstates your real input. The daily
  *message* counter is the real budget.
- **One account = 500 runs/day**, and the bridge is single-account by
  design. Scale-out means one bridge instance + session file per account.
- Non-text content parts (images/files in messages) are dropped by the
  serializer.

## Tests

`tests/` holds the live probe scripts used during development:

- `session_probe.py` — mints a JWT from the session file, reads the limits
  counters, runs one chat round-trip and re-reads the counters (the
  cookie-portability check).
- `acceptance_probes.py` — plain chat, streaming, multi-turn history
  context, tool calls, and a tool-result follow-up against a running bridge.
- `acceptance_probes2.py` — `tool_choice: "required"` and a non-searchable
  tool on a thinking model.
- `acceptance_probes3.py` — the streaming `delta.tool_calls` shape.

They print response shapes for eyeball verification and each chat run costs
one message of the daily budget — run sparingly.

## Layout

```
bridge.py                          the bridge (stdlib HTTP server + requests)
tests/                             live probe scripts
capriole-bridge.service.example    systemd unit template
.env.example                       configuration template
```

## License

MIT
