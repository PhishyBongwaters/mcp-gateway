# MCP Gateway — LEGACY (superseded)

> **Archived, not working.** This is the first attempt: Authentik + Traefik + two
> Postgres instances + per-user FastMCP instances. It has never run end to end.
> Known defects, recorded so they are not repeated:
>
> - `apps.py` built a separate `FastMCP` app per user and `server.py` cached ASGI
>  apps keyed by `(sub, tier, id(uapp))`, invoked outside the MCP session
>  manager's lifespan — the likely source of the `Mcp-Session-Id` errors below.
> - `upstream.py` opened a fresh upstream MCP session for every `list_tools` and
>  every `call_tool`.
> - `tests/test_tiers.py` could not import (`No module named 'gateway.aggregate'`);
>  the suite has never been executed.
> - `.env` was tracked in git with no `.gitignore` (values were empty; fixed).
> - `docker-compose.yml` builds `github-mcp` from
>  `github.com/PhishyBongwaters/easy-mcp.git#main`. That repo is **private**, so a
>  plain build fails unless the builder has access, and `#main` is an unpinned
>  moving target either way — not a reproducible build.
>
> The current implementation lives one directory up: `../README.md`.
> Worth salvaging from here: `gateway/gateway/auth.py` (JWKS validation),
> the Fernet credential vault in `gateway/gateway/db.py`, and the
> allow-by-declaration idea in `gateway/registry.yaml`.

---

An OAuth 2.1 gateway that fronts one or more real MCP servers. Authentik is the
identity provider; the gateway is a pure **resource server** (validates JWTs,
never mints them) plus a **tool aggregator** (presents upstream MCP tools
namespaced and per-user tier-filtered).

First upstream service: `github-mcp` — an unmodified `easy-mcp` container driven
by a `mcp.yml` of twelve read-only GitHub API tools.

---

## What it does

```
 MCP client (ChatGPT)          your server
┌────────────────────┐      ┌───────────────────────────────────────────┐
│                      │      │  Traefik  ──▶  gateway  ──▶  github-mcp   │
│  1. GET /mcp  ───────┼─────▶│    :443           :8000        :8000       │
│     no token         │      │      │              │                       │
│  2. 401 + PRM doc ───┼◀─────│      │        ┌─────┴─────┐                 │
│  3. OAuth code+PKCE ─┼──────┼──────┼──────▶ │ Authentik │                 │
│     against Authentik│      │      │        └───────────┘                 │
│  4. GET /mcp         │      │      │              │                       │
│     + Bearer JWT ────┼─────▶│  validate JWT ◀────┘ JWKS                  │
│                      │      │      │                                      │
│  5. tools/list ──────┼◀─────│  per-user FastMCP (tier-filtered)           │
│  6. tools/call ──────┼─────▶│      │  inject X-GitHub-Token (from DB)     │
│                      │      │      ▼                                      │
└────────────────────┘      │  github-mcp ──▶ api.github.com             │
                             └───────────────────────────────────────────┘
```

The gateway sits between the client and N upstream MCP servers. It:

1. **Validates** the Authentik-issued JWT (signature via JWKS, `iss`, `aud`, `exp`, `scope`).
2. **Filters** which upstream tools each user sees, by tier and by whether they've connected the upstream's credential.
3. **Injects** per-user upstream credentials (a GitHub PAT, in this first service) that the client never sees.
4. **Forwards** `tools/call` to the real upstream and returns the result.

The client talks to one endpoint. It never learns there are multiple upstreams,
never holds an upstream secret, and gets a tool list trimmed to what that user
is allowed to use.

---

## Why it exists

MCP servers fall into two camps: ones you can expose directly, and ones that
need a per-user secret the client can't safely hold. `github-mcp` is the second
kind — it needs each user's GitHub PAT to read *their* private repos, and you
don't want to bake a token into a container or route a PAT through a chat
transcript.

The gateway solves both: users register their PAT once, in the browser, and it
lives encrypted in the gateway's database, keyed by their Authentik identity.
Every tool call is authenticated as that user and injected with that user's
credential.

Secondary benefit: **one MCP client configuration for many services.** Add a
service to `registry.yaml`, and its tools appear in the existing connection
without the client reconfiguring anything.

---

## Components

| Service | Role |
| --- | --- |
| **Traefik** | TLS termination (ACME), routing `auth.` and `mcp.` hosts |
| **authentik-server** | OIDC provider, login UI, JWKS |
| **authentik-worker** | Authentik background tasks |
| **authentik-postgres** | Authentik's database |
| **gateway-postgres** | The gateway's own database (credentials, tiers, revisions) |
| **gateway** | This project — JWT validation, tool aggregation, credential injection |
| **github-mcp** | Upstream: `easy-mcp` + `mcp.yml` (optional profile) |

The gateway's database is deliberately **separate** from Authentik's. A
credential table shouldn't share a lifecycle with IdP upgrades, and dropping a
gateway volume should never touch login data.

---

## Quickstart

### 1. Prerequisites

- Docker and Docker Compose v2
- Two DNS records pointing at this host: `mcp.example.com` and `auth.example.com`
- Ports 80 and 443 reachable from the internet (for ACME TLS)
- A ChatGPT **Business, Enterprise, or Edu** workspace (custom MCP connectors are not available on Plus)

### 2. Configure

```bash
cp .env.example .env
```

Generate each secret (`openssl rand -hex 32`), and the one Fernet key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Fill in `.env`:

| Variable | What it is |
| --- | --- |
| `MCP_HOST` | Public hostname for the gateway, e.g. `mcp.example.com` |
| `AUTHENTIK_HOST` | Public hostname for Authentik, e.g. `auth.example.com` |
| `ACME_EMAIL` | Let's Encrypt contact address |
| `AUTHENTIK_DB_PASSWORD` | Any strong random string |
| `AUTHENTIK_SECRET_KEY` | Any strong random string (Authentik's own signing key) |
| `AUTHENTIK_BOOTSTRAP_PASSWORD` | Initial admin password, used once |
| `GATEWAY_DB_PASSWORD` | Any strong random string |
| `GATEWAY_OIDC_CLIENT_ID` | An identifier you choose, e.g. `mcp-gateway` |
| `GATEWAY_OIDC_CLIENT_SECRET` | Any strong random string |
| `GITHUB_MCP_TOKEN` | Shared secret between gateway and `github-mcp`; never a GitHub token |
| `CREDENTIAL_ENCRYPTION_KEY` | The Fernet key from above — **back this up, losing it invalidates every stored PAT** |
| `CHATGPT_REDIRECT_URI` | Filled in at step 5, from the ChatGPT connector UI |

### 3. Boot

```bash
docker compose --profile github up -d --build
docker compose ps
```

Check the gateway came up cleanly:

```bash
curl -s https://mcp.example.com/health | jq
# { "ok": true, "services": ["github"], "tools": 12 }
```

`tools: 12` means the gateway reached `github-mcp` and merged its catalogue.
Anything less means the upstream didn't answer — `docker compose logs github-mcp`.

### 4. Create the Authentik admin

Visit `https://auth.example.com/if/flow/initial-setup/` and set the admin
password (bootstrapped from `AUTHENTIK_BOOTSTRAP_PASSWORD`).

Then create three groups under **Directory → Groups**, which the tier claim
mapping reads:

| Group | Grants |
| --- | --- |
| *(none)* | tier 0 — read |
| `mcp-write` | tier 1 — read + write |
| `mcp-execute` | tier 2 — read + write + execute |

Membership is additive: a user in `mcp-execute` gets tier 2 without also
needing `mcp-write`.

### 5. Create the ChatGPT connector

In ChatGPT (web, Business/Enterprise/Edu): **Plugins → + → Add custom MCP
server**.

- **Name:** anything, e.g. `Internal MCP`
- **URL:** `https://mcp.example.com/mcp`
- **Authentication:** OAuth
- **Client ID:** `GATEWAY_OIDC_CLIENT_ID`
- **Client Secret:** `GATEWAY_OIDC_CLIENT_SECRET`

ChatGPT will display **its own redirect URI**. Copy it into
`.env` as `CHATGPT_REDIRECT_URI`, then:

```bash
docker compose up -d gateway
```

Authentik applies the blueprint on worker startup, which registers the
redirect URI on the provider.

> **Also add the gateway's own callback.** The `/connect` page uses a separate
> OAuth code flow, so `https://mcp.example.com/connect/callback` must be in the
> provider's `redirect_uris` too. Add it in the Authentik admin under
> **Applications → Providers → mcp-gateway → Redirect URIs** (the blueprint
> only sets the ChatGPT one).

### 6. Connect a GitHub token

Open `https://mcp.example.com/connect` in a browser. You'll be redirected to
Authentik, then back, and offered a form:

1. Signed in as *your identity*.
2. Paste a GitHub PAT.
3. Click **Save token**.

The gateway validates the PAT against `api.github.com/user` before storing it.
A rejected token shows an inline error; a valid one flips the card to
"GitHub connected."

Create the PAT as a **fine-grained** token at
`https://github.com/settings/tokens?type=beta` with **Contents: Read-only** and
access to the repos you want readable. A classic token with no scopes also
works, but fine-grained is least-privilege.

### 7. Verify

Try a tool in ChatGPT:

> Read the README of `PhishyBongwaters/NBCC-librechat`

If it returns content, the full path works: ChatGPT → Traefik → JWT
validation → tier filter → credential injection → `github-mcp` → GitHub.

---

## How tiers work

Tiers are ordinal: **0 read < 1 write < 2 execute.** A user with tier N sees and
may call tools of tier ≤ N.

The effective tier is `min(token_tier, db_tier)`:

- **`token_tier`** comes from the `mcp_tier` claim, which Authentik derives from
  group membership (see `authentik/blueprints/10-mcp-gateway.yaml`).
- **`db_tier`** is an optional row in `user_tiers`. It exists to let an admin
  *lower* a single user's access without touching Authentik. No row means
  Authentik is authoritative.

Tier is enforced twice:

- **At `tools/list`** — the per-user FastMCP instance only registers tools at or
  below the user's tier, so the client never sees what it can't call.
- **At `tools/call`** — re-checked in `Aggregator.call()`, because the list is
  a hint and the call is the boundary.

Every tool must declare a tier in `gateway/registry.yaml`. An undeclared tool
is **excluded and logged** — deny by default, not deny by accident. If an
upstream starts advertising a tool you haven't declared, you'll see it in the
logs the next time the catalogue refreshes.

Today all twelve `github-mcp` tools are tier 0 because they are all read-only
GETs. That's accurate, not a placeholder. When you add a write tool, set
`tier: 1` in `registry.yaml` and nothing else changes.

---

## How credentials work

A service in `registry.yaml` can declare a per-user credential:

```yaml
credential:
  kind: header
  header: X-GitHub-Token
```

When a user calls a tool from that service, `Aggregator.call()` looks up their
stored secret and injects it as that header on the upstream request. The client
never sends it, never sees it, and can't override it.

- **Storage:** encrypted with Fernet (`CREDENTIAL_ENCRYPTION_KEY`), keyed by
  `(Authentik sub, service name)`. The database holds ciphertext only.
- **Validation on save:** the gateway checks the secret against the upstream's
  identity endpoint before storing it, so a typo never becomes a stored
  credential.
- **Invalidation:** when an upstream call returns 401, the credential is marked
  `invalid` and hidden, and the user is prompted to reconnect. `easy-mcp`
  returns 401s *inside* a successful tool result rather than raising, so the
  gateway inspects the result body — that's the `_looks_like_401` heuristic.
- **Removal:** the `/connect` page has a remove button; it deletes the row and
  bumps the cache revision.

Per-user, never shared. There is no path by which one user's tool call uses
another user's token.

---

## Adding a second service

This is the part the gateway exists for. To add, say, a `linear` MCP server:

1. **Run the upstream** — add a service to `docker-compose.yml`. If it's
   `easy-mcp`, point `build.context` at its repo and mount its `mcp.yml`.
2. **Declare it** in `gateway/registry.yaml`:

   ```yaml
   services:
     linear:
       url: http://linear-mcp:8000/mcp
       bearer_token: ${UPSTREAM_LINEAR_MCP_TOKEN}
       credential:
         kind: header
         header: X-Linear-Token
       description: Read and file Linear issues.
       tools:
         linear_list_issues: { tier: 0 }
         linear_create_issue: { tier: 1 }
   ```

3. **Pass the env vars** through the `gateway` service in compose.
4. **Restart the gateway** — `docker compose restart gateway`. The catalogue
   refreshes on boot.

Its tools appear as `linear__linear_list_issues` etc. in the existing client
connection. No client reconfiguration, no new OAuth client, no new connector.

The one non-obvious requirement: **declare every tool.** The registry is the
allowlist. A tool that exists upstream but isn't declared is invisible — that's
deliberate, because an upstream you don't fully trust shouldn't be able to add
a tool to your users' surface by changing its own config.

---

## ChatGPT-specific notes

Custom MCP connectors in ChatGPT have constraints that shaped this design:

- **Business/Enterprise/Edu only, web only.** Not Plus, not mobile.
- **Refresh tokens required.** ChatGPT needs `offline_access` advertised in
  the provider's discovery metadata or it loses access when the access token
  expires. The blueprint attaches the `offline_access` scope mapping for this
  reason; verify with
  `curl -s https://auth.example.com/application/o/mcp-gateway/.well-known/openid-configuration | jq .scopes_supported`
  and confirm `offline_access` is listed.
- **Tool snapshots.** ChatGPT caches a snapshot of discovered tools.
  After changing `registry.yaml` or the upstream, refresh the tool list from
  the workspace app settings (or recreate the connector). With *Use dynamic
  tools* on, each connection discovers its own tools and admins can review
  changes.
- **ChatGPT has its own per-tool controls.** Admins can enable or disable
  specific app actions after publishing. That's defense in depth alongside the
  gateway's tier system, not a replacement for it — ChatGPT's control is
  per-app, the gateway's is per-user.
- **Static client, not DCR.** ChatGPT's connector uses a pre-registered OAuth
  client (you supply client ID and secret), not dynamic client registration.
  That's why Authentik can serve as the IdP without a facade in front.
- **Write confirmations.** ChatGPT prompts before write actions based on app
  permissions and context. Because tools are materialized (not funnelled through
  a single dispatcher), those prompts can distinguish a read from a write.

---

## Deployment notes

### Traefik and streamable HTTP

MCP's streamable HTTP transport can hold a response open. `traefik/dynamic.yml`
sets `responseHeaderTimeout: 0` on the gateway route so streaming isn't cut.
Don't add a buffering or compression middleware to that router.

**Known issue:** Traefik's file provider may not expand `${VAR}` in
`dynamic.yml`. If it doesn't, replace the two `Host()` rules with literal
hostnames and keep them in sync with `.env` by hand. Check this first — routing
is upstream of everything else.

### Session continuity

`server.py` caches each per-user ASGI app in `_mcp_apps` keyed by
`(sub, tier, id(uapp))`. The `id()` component is defensive but ugly; the cache
holds a reference so the address can't be recycled, but it should be
`(sub, tier, revision)` when next touched.

If ChatGPT reports `Mcp-Session-Id` errors, that cache is where to look. The
correct fix is to build the ASGI app once per key and enter its MCP session
manager's lifespan once, rather than relying on FastMCP's implicit handling.

### Backups

Two volumes matter:

- **`gateway-pg`** — credentials (encrypted), tiers, revisions
- **`authentik-pg`** — users, groups, provider config

Back up `CREDENTIAL_ENCRYPTION_KEY` **separately from the database**, or the
encrypted PATs are unrecoverable. A backup of the volume without the key is a
backup of ciphertext.

### Upgrading Authentik

`AUTHENTIK_TAG` pins the image. Authentik occasionally changes blueprint
syntax (`!Find`, `!Env`, `!KeyOf` are all current). After upgrading, check the
worker logs for blueprint errors before assuming the provider survived.

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `/health` shows `tools: 0` | `github-mcp` unreachable or `UPSTREAM_GITHUB_MCP_TOKEN` mismatched. `docker compose logs github-mcp`. |
| `/health` shows `tools: 12` but ChatGPT shows none | Connector tool snapshot is stale. Refresh tools in workspace app settings. |
| ChatGPT loses access after ~1 hour | `offline_access` not advertised. Check the discovery endpoint; verify the scope mapping is attached to the provider. |
| 401 from `/mcp` with a valid-looking token | `aud` mismatch. The provider's `audience` and `GATEWAY_AUDIENCE` must match exactly (hostname, no scheme). |
| `KeyError: 'REQUEST_HEADER'` in upstream logs | `easy-mcp` is older than `88c50e6` (the commit that added request-header forwarding). Rebuild `github-mcp`. |
| Tool call returns `{"ok": false, "status": 401}` | GitHub rejected the stored PAT. The gateway should mark it invalid and the `/connect` page should prompt for a new one. If it doesn't, check `mark_invalid` is firing. |
| `/connect` redirects to Authentik and loops | `https://mcp.example.com/connect/callback` isn't registered on the provider. Add it in the Authentik admin. |
| 400 `state mismatch` on `/connect/callback` | Cookie blocked (SameSite/Secure requires HTTPS) or the tab was open too long (10-minute state TTL). Retry. |
| Traefik 404 on both hosts | File-provider `${VAR}` expansion failed silently. Use literal hostnames in `dynamic.yml`. |

---

## Project layout

```
.
├── docker-compose.yml
├── .env.example
├── traefik/
│   └── dynamic.yml
├── authentik/
│   └── blueprints/
│       └── 10-mcp-gateway.yaml      # OIDC provider, scopes, tier claim
├── gateway/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── registry.yaml                # services + per-tool tiers
│   └── gateway/
│       ├── config.py                # env → Settings
│       ├── auth.py                  # JWT validation, tier extraction
│       ├── db.py                    # credentials, tiers, revisions
│       ├── session.py               # signed cookie for /connect
│       ├── registry.py              # parse registry.yaml
│       ├── upstream.py              # streamable-HTTP MCP client
│       ├── aggregate.py             # namespacing, tier filter, injection
│       ├── apps.py                  # per-user FastMCP factory + cache
│       ├── connect.py               # /connect OAuth flow and PAT form
│       ├── server.py                # FastAPI app, /mcp dispatch
│       └── templates/connect.html
├── github-mcp/
│   └── mcp.yml                      # unmodified easy-mcp config
└── tests/
    └── test_tiers.py
```

---

## Security model

- **Fail-closed auth.** Every `/mcp` request needs a valid JWT; `/health` and
  `/.well-known/oauth-protected-resource` are the only open routes.
- **Audience pinning.** Tokens are only accepted if `aud` equals this gateway.
  Tokens issued for other Authentik applications are rejected.
- **Deny by default.** Undeclared tools are excluded. Undeclared services are
  unreachable.
- **Secrets at rest are ciphertext.** The encryption key lives in the
  environment, not the database.
- **The client never holds an upstream secret.** Upstream credentials are
  injected server-side.
- **Streamable HTTP sessions are per-user.** The gateway never shares an
  upstream session across identities.

What this does **not** protect against: a compromised gateway container holds
the decryption key and the database password, so it can read every stored PAT.
Encrypting at rest protects against database dumps and volume theft, not
against full host compromise. If that's in your threat model, put the key in a
secret manager and don't keep it in `.env`.

---

## License

Not yet chosen. Add one before publishing.
