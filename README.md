# mcp-gateway

One MCP endpoint in front of many MCP servers. You register upstreams in a YAML
file; the gateway merges their tools into one list and routes each call to the
backend that owns it.

```
MCP client  ──▶  http://127.0.0.1:8000/mcp  ──▶  calc   (stdio subprocess)
                                          └──▶  echo   (streamable HTTP)
```

Status: **Slice 0 works** — aggregation, namespacing, routing over both
transports, and policy filtering, with tests. No auth yet, on purpose.

## Run it

```powershell
uv venv --python 3.13
uv pip install -e ".[dev]"

.venv\Scripts\python.exe examples/echo_server.py        # terminal 1: an upstream
.venv\Scripts\python.exe -m gateway run                 # terminal 2: the gateway
.venv\Scripts\python.exe examples/client_probe.py       # terminal 3: a client
```

`mcp-gateway tools` prints what the gateway would expose *and* what each
upstream advertises, so the gap between them is exactly what your policy hides:

```
2 tools exposed by mcp-gateway
  calc_add
  echo_say
per upstream:
  calc: 2 advertised, 1 exposed
    hidden by policy: secret_internal
```

Point a real client at it with `npx @modelcontextprotocol/inspector http://127.0.0.1:8000/mcp`.

## Config

`gateway.yaml` — `${VAR}` and `${VAR:-default}` expand from the environment at
load time, so secrets stay out of the file.

```yaml
upstreams:
  calc:
    transport: stdio
    command: python
    args: ["examples/calc_server.py"]
    policy: {default: deny, allow: ["add"]}

  echo:
    transport: http
    url: "${ECHO_URL:-http://127.0.0.1:8001/mcp}"
    policy: {default: allow, deny: ["rev*"]}
```

Policy rules, matched against the upstream's own tool names before the
`<upstream>_` prefix is applied:

- `default: allow` exposes everything unless `deny` matches; `default: deny`
  exposes only what `allow` matches.
- `deny` always wins.
- Hiding happens in two places on purpose: the tool is absent from `tools/list`
  **and** refused by name at `tools/call`, because a client can call a tool it
  was never shown.
- A tool with no explicit `description`/annotations is passed through as-is.
  ChatGPT treats anything not marked `readOnlyHint` as a write and prompts to
  confirm, so annotations are UX, not decoration.

## Layout

```
gateway.yaml              upstreams + policy
src/gateway/
  config.py               load + validate; env expansion; specific errors
  policy.py               PolicyTransform: fnmatch allow/deny on list AND get
  upstreams.py            one ProxyProvider per upstream, namespaced by name
  __main__.py             run | tools
tests/                    22 tests, incl. a live HTTP + live stdio upstream
examples/                 calc (stdio), echo (http), client_probe
legacy/                   the first attempt, archived; see legacy/README.md
```

Everything routes through FastMCP 4's `ProxyProvider` + `Namespace` transform.
There is no hand-rolled MCP transport here and no per-user server instances:
the gateway is one process with one tool table.

## Deliberately not built yet

| Slice | What | Note |
| --- | --- | --- |
| 1 | register/deregister upstreams at runtime | config-load is static today; `register_upstream` is already the seam |
| 2 | per-user tool visibility + per-user upstream credentials | needs identity from the request context, not per-user apps |
| 3 | OAuth 2.1 for ChatGPT and other hosted clients | the IdP choice lives here, not earlier |
| — | TLS / domain | deferrable: ChatGPT's Secure MCP Tunnel reaches localhost without one |

Decisions already made and why:

- **The gateway is a resource server, not an authorization server.** The
  validator in `legacy/gateway/gateway/auth.py` is the pattern to port: JWKS,
  pinned audience, fail-closed claims. Which IdP issues the tokens is a Slice 3
  question, and MCP's `2026-07-28` spec now prefers Client ID Metadata Documents
  over Dynamic Client Registration — Authentik supports neither CIMD nor anything
  lighter, which is why that choice is not free.
- **Upstream credentials are the gateway's to inject**, never relayed from the
  caller: `ProxyClient(..., forward_incoming_headers=False)`.
- **SQLite before Postgres.** Nothing here needs a database yet.

## Test

```powershell
.venv\Scripts\python.exe -m pytest -q
```

The suite spins up a real uvicorn-backed upstream and a real stdio subprocess,
so transport and routing are exercised rather than mocked.
