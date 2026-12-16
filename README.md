# mcp-gateway

One MCP endpoint in front of many MCP servers. You register upstreams in a YAML
file; the gateway merges their tools into one list and routes each call to the
backend that owns it.

```
MCP client  ──▶  http://127.0.0.1:8000/mcp  ──▶  calc      (stdio subprocess)
                                           ├──▶  echo      (streamable HTTP)
                                           └──▶  watchers  (three watcher-mcp
                                                           instances, one tool
                                                           row each, picked by
                                                           name)
```

Status: **aggregation, tool policy, argument policy, the fleet surface and the
HTTP Host/Origin guard work**, with tests. No auth in front of the gateway yet,
on purpose.

## Run it

```powershell
uv venv --python 3.13
uv pip install -e ".[dev]"

.venv\Scripts\python.exe examples/echo_server.py        # terminal 1: an upstream
.venv\Scripts\python.exe -m gateway run                 # terminal 2: the gateway
.venv\Scripts\python.exe examples/client_probe.py       # terminal 3: a client
```

`-c path/to/config.yaml` and `--env path/to/keys.env` go **before** the
subcommand; `--env` names the `KEY=value` file that fills `${VAR}` references the
process environment does not, and the default is `.env` beside the config. A
variable that is set wins over any `${VAR:-fallback}` written next to it, and a
reference the environment and the file both fail to fill stops the gateway at
startup instead of sending a truncated token upstream. Point a real client at it
with `npx @modelcontextprotocol/inspector http://127.0.0.1:8000/mcp` — the default
`gateway.yaml` listens on 8000, which is watcher-mcp's port on every box in this
fleet, so move it before starting a gateway on a watcher box.

`mcp-gateway tools` connects to everything and prints the two lists that matter
— what the endpoint publishes, and what each backend actually offers. The gap
between them is your policy, and it exits nonzero when an upstream is
unreachable, so it doubles as a pre-flight check:

```
1 tools exposed by mcp-gateway

  calc_add

per upstream:
  calc: 2 advertised, 1 past policy
    hidden by policy: secret_internal
  echo: UNREACHABLE (http) MCPError: Server returned an error response
    probe says: HTTP 401 from 127.0.0.1:8001 - it wants credentials the
    gateway did not present, or rejected the ones it did
```

The MCP client has one message for every transport failure — a wrong API key, a
sleeping machine and a tunnel that routes to nothing all arrive as `Server
returned an error response`. So an unreachable upstream gets a second line from a
direct probe of the transport: the status code and what usually causes it, the
name that did not resolve, the port that refused, or the fact that it answered
the MCP handshake and the problem is above the transport. That probe runs only in
`tools`; the serving path never pays for it.

## Config

`gateway.yaml`, a flat document, with `${VAR}` and `${VAR:-fallback}` expanded
from the environment at load time so secrets stay out of the file:

```yaml
name: mcp-gateway
listen:
  host: 127.0.0.1
  port: 8000
  allowed_hosts: [1070-d.tailnet.example]   # names a front end presents; see "Running it as a service"

upstreams:
  calc:
    transport: stdio
    command: python
    args: ["examples/calc_server.py"]
    ttl: 60                        # cache this upstream's tool list; 0 refetches every call
    policy: {default: deny, allow: ["add"]}

  echo:
    transport: http
    url: "${ECHO_URL:-http://127.0.0.1:8001/mcp}"
    headers: {Authorization: "Bearer ${ECHO_TOKEN}"}
    policy: {default: allow, deny: ["rev*"]}

  watchers:
    transport: alias               # one fleet of identical servers: see "A fleet of the same server"
    ttl: 0                         # fleets default to 30s; 0 re-reads them per call

arg_rules:                         # the gateway checks these, so use published names
  - tool: echo_say
    arg: text
    contains: ["<|"]
```

Unknown keys are errors, not suggestions: a misspelled `alow` fails at load with
the key it did not recognise and what it expected.

A bare `${VAR}` is a variable that **must** be set, and the gateway says so at
startup rather than expanding it to nothing:

```
config error: gateway.yaml: upstream 'echo': headers.Authorization: ${ECHO_TOKEN} is
not set. Set it, or give it a default as ${ECHO_TOKEN:-value} (${ECHO_TOKEN:-} for empty).
```

Expanding a forgotten key to the empty string is the one config mistake that
comes back later looking like a different bug: an `Authorization: Bearer ` header
fails with a 401 that reads like an auth problem, not like a missing file. `${VAR:-}`
is how you say empty was intended. Expansion covers `url`, `command`, `args`,
`cwd`, `headers`, `env`, `verify`, `default_target` and the arg-rule matchers; the
error names the file, the upstream and the field.

The values come from the process environment first and a `KEY=value` file second:
`.env` in the config's own directory, or the file named by `--env` — one file, and
`--env` replaces the default rather than adding to it. Usually no new secrets file is
needed — on a box that already runs a watcher, put the gateway's config next to that
watcher's `.env` and write `Bearer ${WATCHER_MCP_API_KEY}` for the member that lives
there; keys for members on other boxes are not there and have to be written. The
environment beats the file, so an explicit `WATCHER_GOD_KEY=…` still wins. The file is
read plainly on purpose: everything after the first `=` is the value, one layer of
matching quotes is removed, lines that are not `NAME=value` are skipped (the upstream's
own `.env` is full of keys this gateway never asks for), and a value is never expanded
again, so a token containing `${…}` stays itself.

A reference the environment *and* the file both fail to fill is refused at load,
and the check looks at the text as written in the file, so a typo that only looks
like a reference is caught in the same place:

```
config error: gateway.yaml: upstream 'echo': headers.Authorization: ${TOKEN-} is not a
complete ${VAR} or ${VAR:-default} reference (did you mean ${TOKEN:-}?). In gateway.yaml:
headers.Authorization: "Bearer ${TOKEN-}"
```

That case matters because YAML's plain-scalar rules drop a trailing `-`: the file
above would have sent `Bearer ${TOKEN` as the bearer token and the upstream would
have answered 401.

## Policy

`policy` is matched against each upstream's **own** names, before the
`<upstream>_` prefix is applied, and it covers all four MCP surfaces — tools,
prompts, resources and resource templates:

- `default: allow` exposes everything unless `deny` matches; `default: deny`
  exposes only what `allow` matches. Writing `allow` while `default: allow` is
  rejected, because a written-out allow list that hides nothing is a config that
  reads like a lockdown and isn't one.
- `deny` always wins.
- Hiding happens in two places deliberately: the item is absent from the list
  call **and** refused by name on the read (`tools/call`, `prompts/get`,
  `resources/read`), because a client can ask for something it was never shown.
  A `default: deny` with `allow: [run]` therefore hides an upstream's prompts and
  files too — which is what a lockdown means, and the gateway logs what each
  policy hid so the effect is never silent.
- Patterns are matched case-sensitively, so `deny: ["run"]` does not also hide a
  `RUN` tool.
- Resources and templates are matched on their **bare** upstream URI
  (`notes://one`, `files://{path}`); what clients see has the namespace folded
  into the path, which is the shape described under "What the endpoint actually
  publishes".
- Upstream credentials are the gateway's to inject, never relayed from the
  caller (`forward_incoming_headers=False`).
- `verify` takes `false` or a CA file for https upstreams whose certificate
  your trust store doesn't already hold — a Tailscale Serve address, usually.
- A tool with no explicit `description`/annotations is passed through as-is.
  ChatGPT treats anything not marked `readOnlyHint` as a write and prompts to
  confirm, so annotations are UX, not decoration.

## A fleet of the same server

Three instances of one server advertise the same tool list. Namespacing them
gives you those tools three times over, the names differing only by hostname, and
the model has to read all of them to decide where a call goes. `transport: alias`
publishes each tool **once** and adds one required argument, `target`, whose enum
is the fleet. The gateway strips that argument before forwarding, so the upstream
sees exactly the call it would have seen directly.

Each watcher listens on `:8000` on its own box, so the `url` is whatever gives
that port a reachable address — `tailscale serve` maps
`https://<host>.<tailnet>.ts.net` to `localhost:8000`, which is one HTTPS
endpoint per box with a real certificate and no plaintext key crossing the wire.
The API key rides in `headers`; a `401` with no key is what a healthy watcher
looks like from the outside. If the watcher sets `WATCHER_MCP_ALLOWED_HOSTS`, the
name in the `url` has to appear in that list or the watcher answers 421 before
any MCP message is read; unset, its own API key is the only gate. And since the
watchers own `:8000` on every box including the one the gateway runs on, put the
gateway's own `listen.port` somewhere else.

```yaml
upstreams:
  watcher_god:  {transport: http, url: "https://god.tailnet.example/mcp",
                 headers: {Authorization: "Bearer ${WATCHER_GOD_KEY}"}}
  watcher_lab:  {transport: http, url: "https://lab.tailnet.example/mcp",
                 headers: {Authorization: "Bearer ${WATCHER_LAB_KEY}"}}

  watchers:
    transport: alias
    alias_of: {watcher_god: god, watcher_lab: lab}   # member upstream: client label
    expose: {lab: ["read_*"]}                        # per target, matched on bare names
    own_namespace: [watcher_god]                     # also reachable as watcher_god_run
```

Members stay hidden behind the alias unless listed in `own_namespace`, so the
surface stays one row per tool. `default_target` makes `target` optional and
says so in the schema. Members need not offer the same tools — the surface is
the union, and each tool's `target` enum lists only the members that offer it
*and* are allowed to run it, so a check only one box can perform has exactly one
target. An unreachable member drops out of the enum instead of turning the
endpoint into an error. Where members advertise different schemas for one tool,
one of them is published (the first by target name) and the disagreement is
logged, because a silent average of two schemas is a bug nobody can find.

Members are read at the same time, and `timeout` is the budget for one member's
`tools/list` — connecting included. That matters more here than elsewhere: a call
resolves through the merged view, so a machine whose tailnet address accepts a TCP
connection and then says nothing would otherwise stall every listing and every
call. `timeout: 1.5` cuts such a member off; `ttl` decides how often the fleet is
re-read and defaults to 30s, and `ttl: 0` re-reads it for every call, which is what
you want while the fleet is being rolled out.

`enabled: false` takes a member out of the fleet entirely — not just off the
`target` enum but out of the tool's existence, out of the fleet's arg rules and
out of the `target` enum, so a machine taken for maintenance cannot be named by a
model that read an older listing. A member that merely declares an argument named
`target` is dropped from any tool whose published schema would collide with the
fleet's own routing argument, and the gateway says which member and which tool.

`mcp-gateway -c examples/gateway.fleet.yaml tools` reports both layers of
hiding — what each member's own `policy` hides, and what the alias's `expose`
hides per target:

```
  watchers: alias over god (watcher_god), lab (watcher_lab)
    2 tools published, each with a required target argument
    god: 2 advertised, 2 past policy, 2 reachable on target
    lab: 2 advertised, 1 past policy, 1 reachable on target
      hidden by policy: write_file
      hidden by expose: read_text
```

The two layers answer different questions, and both apply to an aliased call.
`policy` is what a box may do: a member denied a tool is dropped from that tool's
`target` enum, so a read-only member cannot be aimed at through the fleet — it is
not merely hidden, and passing its label anyway is refused. `expose` is what the
surface advertises, so `watchers_run` can exist while one machine is excluded
from it. A member must clear both for a tool to appear for that target.

An alias can also publish **aggregate** tools: one call that runs an
upstream tool on every member at once. `aggregate: {fleet_snapshot:
system_snapshot}` publishes `watchers_fleet_snapshot`, which fans out
concurrently, bounds each member, and returns one entry per target —
`{targets: {god: {ok, result}, debian: {ok, error}}}`. An offline member
is an error entry, not a failed call, because a sleeping machine is an
answer. Member `policy` and per-target `expose` still apply (aggregation
is a wider call, not a wider permission), and results are cached for
`aggregate_ttl` seconds (default 30, `0` disables) so asking twice in a
minute costs one fan-out. The aggregate tool stays published even when
every member is down, so the health question never vanishes exactly when
it matters.

## Argument policy

Hiding tools cannot protect a machine you deliberately allowed through.
`arg_rules` are checked by the gateway **before any backend is touched**, and
they name **published** tools, because the gateway is the thing that sees the
call:

```yaml
arg_rules:
  - tool: watchers_run
    arg: command
    contains: ["rm -rf /", "mkfs"]     # deny is the default direction
    reason: destructive to the point of no return

  - tool: watchers_read_file
    arg: path
    match: "/var/log/*"
    deny: false                        # a requirement, not a refusal
```

- `match` is fnmatch, `equals` compares text (values are stringified: `0`,
  `true`), `contains` is a substring list. `arg` is a dotted path — `filter.host`,
  or `$` for the whole argument object. Note fnmatch's `*` crosses `/`, so
  `/var/log/*` also matches `/var/log/../../etc/passwd`; for path arguments,
  `contains` or a canonical-path check upstream is the sharper tool.
- One `deny: false` rule makes that shape the only accepted one for the tool;
  several of them are alternatives.
- A refusal is an MCP tool error, so the model reads it and can retry within
  bounds: `watchers_run refused by gateway policy: ... contains 'rm -rf /',
  destructive to the point of no return`.
- `upstreams.<name>.policy.args` takes the same rules written with **bare** tool
  names and gains the right prefix at build time, which is how a rule reaches
  `watchers_run` when the upstream is named `watcher_god`. Since fleet members
  share a published name, such a rule guards every target — restricting one
  machine is the job of `expose`.
- An alias's own `policy` block is only for `policy.args`: it has no tool list of
  its own to filter, so `allow`/`deny`/`default` there is a config error rather
  than a no-op.

`examples/gateway.fleet.yaml` is the full worked version: three watchers, one
box that is only ever read from, and the deny list that keeps `watchers_run` out
of disaster territory.

`examples/gateway.mixed.yaml` is the same endpoint with two different servers on
it: that fleet (two of the watchers) plus an easy-mcp instance, whose tools take
no `target` because there is only one of it. An HTTP upstream is a process the
gateway dials, never one it starts, so easy-mcp runs first —
`python -m easy_mcp --config mcp.yml` — and the arg rules in that file show one
policy layer guarding both classes at once, by published name.

## What the endpoint actually publishes

`mcp-gateway tools` is the way to see this, because the namespaced names are not
the names written in the config. For one upstream called `wide`:

```
tools              wide_run                    <upstream>_ prefix
prompts            wide_triage                 <upstream>_ prefix
resources          notes://wide/one            namespace folded into the path
resource templates files://wide/{path}         namespace folded into the path
```

The namespace goes in the **path**, not the scheme, so a URI allow-list written as
`watcher_god_files://…` matches nothing — it is `files://watcher_god/{path}`. And
policy still matches the bare upstream form (`notes://one`, `files://{path}`),
because policy runs before the namespace is applied.

A fleet (`transport: alias`) publishes one tool row per base name, each with a
required `target` enum. It publishes no prompts, resources or templates of its
own: a member's files stay reachable under the member's own upstream name, which
`own_namespace: false` hides along with the member's tools.

Two free defences worth knowing about, both inherited from FastMCP rather than
written here:

- A tool argument named `path`, `file_path`, `filePath`, `filepath`, `path_param`
  or `targetPath` is validated by FastMCP's `resource_security` before your server
  code runs: `..`, absolute paths and null bytes are rejected. Arg rules still
  carry the policy you care about; this only means "does fnmatch's `*` crossing
  `/`" is not the whole story.
- `ttl: 0` on an upstream or a fleet means no caching at all, so a backend that
  gains or loses tools shows up on the next call.

## Running it as a service

The gateway is one process on one machine, and that machine has to reach every
upstream and be reachable by the clients. Pick the always-on box rather than the one
you are typing on: on this fleet that is 1070-d, which dials its own watcher over
loopback and the other two over the tailnet.

Keep the listener on loopback. Optional bearer auth: set
`listen.auth_token: "${GATEWAY_AUTH_TOKEN}"` and clients must send
`Authorization: Bearer <token>` (401 otherwise). Without it the gateway has
no authentication of its own (OAuth is Slice 3), so `0.0.0.0` is not "exposed, will add auth later", it is every watcher's
`run` handed to whatever can route to the port. Reach other machines with tailscale's
TLS instead, the same way watcher-mcp is already reached:

```yaml
listen:
  host: 127.0.0.1
  port: 9000
  allowed_hosts: [1070-d.tailnet.example]   # or ["*.tailnet.example"] for the whole tailnet
```

```bash
tailscale serve --https=9443 http://127.0.0.1:9000
# clients: https://<machine>.<your-tailnet>.ts.net:9443/mcp   (from `tailscale status`)
```

Loopback plus a TLS terminator is exactly the shape a DNS-rebinding attack aims
at: a page in the user's browser resolves a name the attacker owns to
`127.0.0.1`, and the browser then talks to the gateway as if it were any other
site. The gateway therefore checks `Host` and `Origin` before a request reaches a
session, which is what watcher-mcp's `WATCHER_MCP_ALLOWED_HOSTS` is for and what
`tailscale serve`'s own 421 page is. A request whose `Host` the gateway was not
configured to answer gets `421 Misdirected Request`; a browser from another origin
gets `403`.

The check runs by default (`listen.host_origin_protection: auto`), and the address
the socket is bound to is always allowed, so `127.0.0.1` clients keep working with
nothing configured. Behind `tailscale serve`, the MagicDNS name arrives as the
`Host`, so list it in `allowed_hosts` — the startup line prints exactly what is
accepted:

```
Host/Origin protection on (auto); Host must be one of: 127.0.0.1, localhost, ::1, 1070-d.tailnet.example
```

`auto` is the conservative half of the rule: it validates a loopback bind, and a
bind to `0.0.0.0` only once `allowed_hosts` names the public names — which is why
the line says so when it isn't configured. A front end that rewrites `Host` before
forwarding is the one case that needs `host_origin_protection: off`, and turning it
off should be a decision you made, not a default you inherited.

Check what the box already answers before picking either number: `tailscale serve
status` shows 443 and 17493 taken on 1070-d, watcher-mcp owns 8000 on every box, and
8080 is the local model server on god. Nothing here should face the public internet
before Slice 3 exists; who may connect over the tailnet is a Tailscale ACL question,
which is the only access control in place today.

As a systemd user unit, mirroring how watcher-mcp already runs on that box. Install
first, so the paths in the unit exist:

```bash
cd ~/mcp-gateway && uv venv --python 3.13 && uv pip install -e .
```

```ini
# ~/.config/systemd/user/mcp-gateway.service
[Unit]
Description=mcp-gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/phishy/mcp-gateway
ExecStart=/home/phishy/mcp-gateway/.venv/bin/python -m gateway -c gateway.yaml run
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
loginctl enable-linger $USER            # keep user units up with nobody logged in
systemctl --user daemon-reload
systemctl --user enable --now mcp-gateway
journalctl --user -u mcp-gateway -f
```

`-c` goes before `run`. Secrets come from `.env` beside `gateway.yaml`, so the unit
needs no `EnvironmentFile`; a stdio upstream launched by the gateway inherits the
unit's environment, not the keys from that file, because they are only in scope while
the config is being read.

Before starting it, run `mcp-gateway -c gateway.yaml tools` by hand: it names which
member answered, which one 401'd, and which one is asleep, and it exits nonzero when
one is unreachable, so it works as a pre-flight check.

## Layout

```
gateway.yaml                  upstreams + policy
examples/gateway.fleet.yaml   three watcher-mcp instances behind one alias
examples/gateway.mixed.yaml   the fleet plus an easy-mcp server on one endpoint
src/gateway/
  config.py                   load + validate; env expansion; specific errors
  policy.py                   ToolPolicy allow/deny, ArgPolicy argument rules
  middleware.py               ArgumentPolicy: refuses calls at tools/call
  aliasing.py                 AliasProvider/AliasTool: one surface, target-routed
  upstreams.py                ProxyProvider per upstream, alias per fleet
  diagnostics.py              why an upstream is unreachable, in words
  __main__.py                 run | tools
tests/                        87 tests, incl. live HTTP and live stdio upstreams
examples/                     calc (stdio), echo (http), client_probe
legacy/                       the first attempt, archived; see legacy/README.md
```

Plain upstreams route through FastMCP 4's `ProxyProvider`. A fleet routes
through `AliasTool`, a `ProxyTool` subclass: the proxy semantics (upstream
errors as MCP errors, structured content, the pinned backend name) come from
FastMCP, and the only thing added here is popping `target` and pointing the
client factory at one member. No hand-rolled MCP transport, no per-user server
instances: one process, one tool table.

## Deliberately not built yet

| Slice | What | Note |
| --- | --- | --- |
| 1 | register/deregister upstreams at runtime | config-load is static today; `register_upstream` is already the seam |
| 2 | per-user tool visibility + per-user upstream credentials | needs identity from the request context; the client factory is already per-operation |
| 3 | OAuth 2.1 for ChatGPT and other hosted clients | the IdP choice lives here, not earlier |
| — | TLS / domain | deferrable: ChatGPT's Secure MCP Tunnel reaches localhost without one |

Decisions already made and why:

- **The gateway is a resource server, not an authorization server.** The
  validator in `legacy/gateway/gateway/auth.py` is the pattern to port: JWKS,
  pinned audience, fail-closed claims. Which IdP issues the tokens is a Slice 3
  question, and MCP's `2026-07-28` spec now prefers Client ID Metadata Documents
  over Dynamic Client Registration — Authentik supports neither CIMD nor
  anything lighter, which is why that choice is not free.
- **Routing to a machine is an argument, not a tool-name prefix.** Prefixes
  multiply the tool table with every machine you add; `target` costs one enum
  and keeps the model's reading load flat.
- **SQLite before Postgres.** Nothing here needs a database yet.

## Test

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check src tests
```

The suite spins up a real uvicorn-backed upstream and a real stdio subprocess,
and builds watcher-shaped servers in-process as fleet members, so transport,
routing and policy are exercised rather than mocked.
