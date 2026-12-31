# Remote serve — Memee as a connector for Claude and ChatGPT

`memee serve` defaults to stdio: one process per client, no network, perfect
for Claude Code, Claude Desktop and Cursor. Phones have no such thing. The
only way a Claude iOS/Android app talks to your memory is a **remote MCP
connector** — a public HTTPS URL it can reach. This document is the whole
path from "runs on my Mac" to "answers on my phone".

```
Claude.ai / Claude iOS+Android      ChatGPT (developer mode)
            │                                 │
            │  https://<host>.ts.net/mcp  (OAuth 2.1 bearer)
            ▼                                 ▼
    ┌───────────────────────────────────────────────┐
    │   tailscale funnel  (public HTTPS + cert)     │
    └───────────────────┬───────────────────────────┘
                        │ 127.0.0.1:7877
    ┌───────────────────▼───────────────────────────┐
    │  memee serve --transport http --public-url …  │
    │  MCP  /mcp  · OAuth  /authorize /token …      │
    └───────────────────────────────────────────────┘
```

## Quickest path — `memee connector up`

If you're on a Mac with [Tailscale](https://tailscale.com) installed, skip the
manual steps below entirely. One command does all of it — starts the server as
a LaunchAgent (survives reboots), fills in `MEMEE_PUBLIC_URL` and
`MEMEE_ALLOWED_HOSTS` from your tailnet name, opens the Funnel, and prints what
to paste into the app:

```bash
memee connector up
```

It prints:

```
Connector live at https://your-mac.tailnet.ts.net/mcp
When Claude asks to authorize, paste this owner code: <owner-code>

In the Claude app (phone or desktop):
  1. Settings → Connectors → Add custom connector
  2. Paste this URL:  https://your-mac.tailnet.ts.net/mcp
  3. Tap Connect, then approve with the owner code below.
```

Companion commands:

| Command | Does |
|---|---|
| `memee connector status` | Is the server loaded? Funnel open? Anyone authorized? Plus the URL. |
| `memee connector code` | Print the owner code (`--rotate` to change it). |
| `memee connector down` | Close the Funnel and remove the LaunchAgent. |

If Tailscale isn't installed, `memee connector up` tells you: `brew install
--cask tailscale`, sign in via the menu-bar app, then re-run. The rest of this
document is the manual version of what that one command automates — read on if
you want to run the server under your own service manager, use `MEMEE_TOKEN`
instead of OAuth, or set it up on Linux.

## The three guards

A request to an MCP endpoint is authorized if **any one** of these holds.
They coexist on purpose — that is what makes migration possible without a
window where the phone stops working.

| Guard | Turned on by | Endpoint | Who it's for |
|---|---|---|---|
| **OAuth 2.1 bearer** | `--public-url` / `MEMEE_PUBLIC_URL` | `/mcp` | Claude.ai (web + mobile), ChatGPT developer mode |
| **`MEMEE_TOKEN` bearer** | `MEMEE_TOKEN` env | `/mcp` (or `/<secret>/mcp` when OAuth is off) | scripts, Sandcastle, Osaurus, anything that can set a header |
| **Path secret** | `--path-secret` / `MEMEE_PATH_SECRET` | `/<secret>/mcp` | connectors that cannot send headers — the interim pre-OAuth trick |

With OAuth on, `/mcp` returns `401` plus a `WWW-Authenticate` header naming
`resource_metadata`, which is how a fresh client discovers the authorization
server. With OAuth off, nothing about the wave 1.4 behaviour changes.

Binding to a non-loopback address with **none** of the three is refused
outright: an unauthenticated, write-capable memory store on a network is not
a configuration Memee will start in.

## 1. Run the server

```bash
export MEMEE_PUBLIC_URL=https://myhost.example.ts.net
memee serve --transport http                 # 127.0.0.1:7877
```

Startup prints one line, and it tells you everything except the secrets:

```
[memee] transport=http bind=127.0.0.1:7877 path=/mcp token=no path-secret=no \
        oauth=yes issuer=https://myhost.example.ts.net
```

Flags and their env equivalents:

| Flag | Env | Meaning |
|---|---|---|
| `--host` / `--port` | — | bind address (default `127.0.0.1:7877`) |
| `--public-url` | `MEMEE_PUBLIC_URL` | externally reachable base URL = the OAuth issuer. Bare `scheme://host[:port]`, no path. https required (http allowed on localhost for development). Empty ⇒ OAuth off. |
| `--path-secret` | `MEMEE_PATH_SECRET` | mount at `/<secret>/mcp`, 8–128 chars of `[A-Za-z0-9._~-]` |
| — | `MEMEE_TOKEN` | static bearer token |
| — | `MEMEE_ALLOWED_HOSTS` | extra `Host:` values for the DNS-rebinding guard, comma separated; `*` disables it |
| — | `MEMEE_OWNER_CODE` | override the generated owner code (headless / launchd setups) |

### Keep it running

The engine has to be up whenever the phone asks. On a Mac, a LaunchAgent with
`KeepAlive` is the usual answer; put `MEMEE_PUBLIC_URL` (and `MEMEE_OWNER_CODE`,
if you'd rather not read a file) in its `EnvironmentVariables`.

## 2. Expose it with Tailscale Funnel

Funnel gives you public HTTPS with a real certificate and no port forwarding,
no reverse proxy, no DNS. Behind a tailnet-only audience use `tailscale serve`
instead — same command, no public exposure.

```bash
tailscale funnel --bg --https=443 http://127.0.0.1:7877
tailscale funnel status          # confirm the URL
tailscale funnel --https=443 off # tear down
```

The hostname it prints is what goes into `MEMEE_PUBLIC_URL`. They must match
exactly: it is the OAuth issuer, and every metadata document is derived from it.

**`MEMEE_ALLOWED_HOSTS` and the 421.** The MCP library ships DNS-rebinding
protection with a loopback-only `Host` allowlist, so a proxied request arriving
as `Host: myhost.example.ts.net` answers `421 Misdirected Request` unless
that name is allowed. Setting `MEMEE_PUBLIC_URL` adds its host automatically —
this trap is already sprung for you. You still need `MEMEE_ALLOWED_HOSTS` when
the Host header is something *other* than the public URL: a second hostname, a
reverse proxy, a CNAME.

## 3. Authorize a client

The first OAuth start generates an **owner code** into
`~/.memee/oauth-owner-code` (mode 0600):

```bash
cat ~/.memee/oauth-owner-code
```

That code is the whole single-user security model. Anyone can find the Funnel
URL and register a client — that is what Dynamic Client Registration means —
but only someone holding the owner code can complete an authorization. Treat it
like an SSH key: keep it in your password manager, don't paste it into chats.

### Claude.ai (web → syncs to iOS and Android)

1. claude.ai → **Settings → Connectors → Add custom connector**
2. URL: `https://myhost.example.ts.net/mcp`
3. Claude discovers the metadata, registers itself, and opens Memee's consent
   page: it names the client, the redirect URI and the scope, and asks for the
   owner code.
4. Paste the owner code → **Approve**. Claude receives the code, exchanges it,
   and the connector goes green.
5. The connector appears in the mobile apps on its own — connectors sync per
   account, there is nothing to do on the phone.

### ChatGPT (developer mode)

1. ChatGPT → **Settings → Connectors → Advanced → Developer mode**
2. **Create** a connector, MCP server URL
   `https://myhost.example.ts.net/mcp`, authentication **OAuth**
3. Same consent page, same owner code.
4. Web only for now — OpenAI has not brought custom connectors to the ChatGPT
   mobile apps yet.

### MCP Inspector (for debugging)

`npx @modelcontextprotocol/inspector` accepts the same URL and runs the same
flow; its `http://localhost:6274/oauth/callback` redirect is accepted, since
loopback http is allowed for development.

## 4. Migrating off the path secret

If the phone is already connected via `https://…/<secret>/mcp` (the wave 1.4
interim), migrate without downtime:

1. **Add** `MEMEE_PUBLIC_URL` and restart, keeping `--path-secret`. Both
   endpoints now exist: `/<secret>/mcp` (unchanged, the old connector keeps
   working) and `/mcp` (OAuth). The banner shows
   `path=/mcp + /<path-secret>/mcp`.
2. **Add a second connector** in Claude.ai pointing at `/mcp`, run the OAuth
   flow, confirm it lists tools and answers.
3. **Delete** the old connector.
4. **Drop** `--path-secret` / `MEMEE_PATH_SECRET` and restart. `/<secret>/mcp`
   is gone; only bearer-authenticated `/mcp` remains. Rotating the secret is
   pointless at that stage — deleting it is the point.

While a path secret exists, that URL is *self-authorizing*: knowing it is the
credential. That is why step 4 is not optional once you no longer need it.

## What's on the wire

| Endpoint | Spec | Provided by |
|---|---|---|
| `/.well-known/oauth-authorization-server` (+ `/mcp` alias) | RFC 8414 | MCP SDK |
| `/.well-known/oauth-protected-resource/mcp` | RFC 9728 | MCP SDK |
| `/register` | RFC 7591 (DCR) | MCP SDK; redirect-URI policy is Memee's |
| `/authorize` | OAuth 2.1 + PKCE S256 (mandatory) | MCP SDK |
| `/consent` | — | Memee (owner-code approval) |
| `/token` | authorization_code + refresh_token | MCP SDK |
| `/revoke` | RFC 7009 | MCP SDK |
| `/mcp` | MCP streamable HTTP | MCP SDK |

Properties worth knowing:

- Access tokens live **1 hour**, refresh tokens **30 days** and **rotate** on
  every use — a replayed refresh token is rejected.
- Authorization codes are **single-use**, expire in **5 minutes**, and are bound
  to client, redirect URI and PKCE challenge. Replaying one revokes every token
  it produced.
- Only **SHA-256 hashes** of tokens are stored. A stolen state file cannot be
  replayed.
- Revoking either half of a grant revokes the other.
- Redirect URIs must be **https**, or **http on localhost** for development.
- State lives in its own file, `~/.memee/oauth-state.sqlite` (0600) — never in
  `memee.db`, whose schema is under Alembic parity tests.

## The REST API — when MCP is not an option

Everything above is MCP. Memee also ships a plain JSON API on a second port,
for callers that cannot speak MCP at all.

```bash
memee api                                    # 127.0.0.1:7878
MEMEE_TOKEN=$(openssl rand -hex 24) memee api --port 7878
python -m memee.api --port 8000              # same thing, no console script
```

It needs the `api` extra: `pip install "memee[api]"`.

### REST or MCP?

| | MCP (`memee serve`) | REST (`memee api`) |
|---|---|---|
| Caller | An LLM harness — Claude Code/Desktop, Claude.ai, ChatGPT, Cursor, Osaurus | Anything that speaks HTTP: a browser extension, a CI job, a shell script, a dashboard |
| Who decides to call | The **model**, from tool descriptions | **Your code**, from an explicit line you wrote |
| Surface | 19 tools incl. briefing, routing, dream, review — the whole engine | Read: 9 GET endpoints. Write: record, validate, invalidate, retire, context |
| Discovery | Tool schemas + prompts + resources | OpenAPI at `/docs`, `/openapi.json` |
| Auth | OAuth 2.1, `MEMEE_TOKEN`, or path secret | `MEMEE_TOKEN` bearer on writes; reads open on loopback |
| Phone | Yes, via Funnel + a connector | No — nothing on a phone calls a REST API by itself |

The short rule: **if a model is the caller, use MCP.** The engine's value is
routing and briefing, and the model needs tool descriptions to know when to
reach for them. REST is for the cases where no model is in the loop — a script
that seeds memories from an incident tracker, a CI job that records what a
failed build taught, a browser extension pushing a snippet from a chat that has
no connector support.

### Auth model

Reads and writes are deliberately asymmetric:

| Surface | `MEMEE_TOKEN` unset | `MEMEE_TOKEN` set |
|---|---|---|
| `GET /api/v1/*` | 200 — open, bind loopback only | 200 — still open |
| `POST` / `DELETE /api/v1/*` | **403** with the reason | Bearer required; wrong or missing → **401** |

A memory store that accepts anonymous writes because nobody configured a token
is worse than one that refuses to — the silence would look like it worked. So
the write layer is off, loudly, until a token exists. Comparison is
`hmac.compare_digest`, the same constant-time path the MCP transport uses.

`memee api` refuses to bind off-loopback without `MEMEE_TOKEN` (the GET layer
is unauthenticated, so that bind would publish the whole knowledge base to the
LAN). Pass `--allow-insecure` only when the interface is already private.

### Write endpoints

| Method | Path | Does |
|---|---|---|
| `POST` | `/api/v1/memories` | Record through the quality gate. `201 recorded`, `200 merged`/`flagged`, `422 rejected` with the failed checks |
| `POST` | `/api/v1/memories/{id}/validate` | Confirm it held — raises confidence, may promote maturity |
| `POST` | `/api/v1/memories/{id}/invalidate` | Report it did not hold — `reason` required |
| `DELETE` | `/api/v1/memories/{id}` | Deprecate. `?purge=true` hard-deletes the body, leaving only an audit tombstone |
| `POST` | `/api/v1/contexts` | Park unfinished work (no gate, no scoring) |

`{id}` accepts the 8-char citation hash as well as the full UUID.

Writes are stamped `source_agent = "rest"` unless the caller sends
`X-Memee-Agent`; `X-Memee-Session` fills `source_session`. Every write appends
an `AuditEvent` with `client = "rest"` in the same transaction as the change,
so `memee audit` shows exactly which HTTP caller did what.

```bash
curl -sX POST localhost:7878/api/v1/memories \
  -H "Authorization: Bearer $MEMEE_TOKEN" \
  -H "X-Memee-Agent: ci-pipeline" \
  -H 'Content-Type: application/json' \
  -d '{"type":"lesson","title":"Retry storms need jitter",
       "content":"WHY: synchronized retries re-create the outage. WHEN: any backoff loop.",
       "tags":["reliability"]}'
```

## Troubleshooting

**`421 Misdirected Request`** — the `Host` header is not on the allowlist. Add
it to `MEMEE_ALLOWED_HOSTS` (comma separated). `MEMEE_ALLOWED_HOSTS='*'`
disables the check entirely; only reasonable behind a proxy you control.

**`401` with `WWW-Authenticate: … resource_metadata="…"`** — working as
intended: the client has no valid token and is being told where to get one. If
a client loops on it, check that `MEMEE_PUBLIC_URL` matches the URL the client
actually calls, character for character. A mismatched issuer means the client
fetches metadata from one origin and sends tokens to another.

**Consent page says "Request expired"** — authorization requests live 10
minutes. Start again from the client.

**"Incorrect owner code"** — `cat ~/.memee/oauth-owner-code`, mind the trailing
newline (it is stripped) and any leading spaces from a copy-paste. If
`MEMEE_OWNER_CODE` is set in the server's environment, *that* is the code and
the file is ignored.

**Connector worked, then stopped after a restart** — clients, codes and tokens
persist in `~/.memee/oauth-state.sqlite`; if that file was deleted, every
connector must re-authorize. Registration also breaks if `MEMEE_PUBLIC_URL`
changed, since the client cached endpoints under the old issuer.

**`refusing to bind …: HTTP transport on a non-loopback address requires
authentication`** — set one of the three guards, or bind `127.0.0.1` and let
Funnel do the exposing (recommended: Funnel talks to loopback anyway).

**Nothing reaches the server at all** — `tailscale funnel status` first, then
`curl -s https://<host>.ts.net/.well-known/oauth-protected-resource/mcp`. That
endpoint is public and unauthenticated by design, so a clean JSON document
there proves the whole path from the internet to the process.

## Related

- `docs/one-memory-plan.md` — waves 1.4 (transport) and 3.1/3.2 (this document)
- `docs/cmam.md` — pushing canon into Claude's managed agent memory
- `src/memee/oauth.py` — the authorization server; module docstring covers what
  the MCP SDK provides and what is Memee's
- `src/memee/api/server.py` — the REST entrypoint (`memee api`, `python -m memee.api`)
- `src/memee/api/routes/api_v1_write.py` — the write surface and its auth rules
