"""Streamable-HTTP transport for the Memee MCP server.

``memee serve`` defaults to stdio (Claude Code, Claude Desktop, Cursor —
one process per client, no network). This module adds the second
transport: MCP streamable-HTTP, so one long-lived Memee engine can serve
many clients over a tailnet (scripts, Osaurus, other machines) or — behind
``tailscale funnel`` — the Claude mobile apps, which can only talk to a
remote connector.

Two independent guards protect the endpoint:

``MEMEE_TOKEN``
    Bearer token. Requests to the MCP endpoint without a matching
    ``Authorization: Bearer <token>`` header get 401. This is the real
    auth mechanism; every programmatic client can set a header.

``--path-secret`` / ``MEMEE_PATH_SECRET``
    Mounts the endpoint at ``/<secret>/mcp`` instead of ``/mcp``.
    Interim measure for Claude's custom connectors, which cannot send
    custom headers — the secret rides in the URL instead. Everything
    outside the prefix 404s.

Either guard alone is enough to bind off-localhost; binding to a
non-loopback address with neither is refused outright, because that
would put a write-capable memory store on the network unauthenticated.

``MEMEE_PUBLIC_URL`` / ``--public-url`` (wave 3.1)
    Turns on the third guard: a full OAuth 2.1 authorization server
    (:mod:`memee.oauth`) whose issuer is that public URL — the Funnel
    hostname clients actually type. With it set, ``/mcp`` is always
    mounted and requires a bearer token; a path secret, if still
    configured, keeps its own endpoint alive alongside so a live mobile
    connector does not break the day OAuth is switched on. Without it,
    nothing about this module's behaviour changes.

Authorization matrix for a request to an MCP endpoint, once OAuth is on:

===========================  ==================================================
``/mcp``                     valid OAuth access token **or** ``MEMEE_TOKEN``
                             bearer; otherwise 401 + ``WWW-Authenticate`` with
                             ``resource_metadata=…``
``/<path-secret>/mcp``       reaching it *is* the credential (the URL is the
                             secret) — unchanged from wave 1.4
===========================  ==================================================
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7877
DEFAULT_MCP_PATH = "/mcp"

TOKEN_ENV = "MEMEE_TOKEN"
PATH_SECRET_ENV = "MEMEE_PATH_SECRET"
ALLOWED_HOSTS_ENV = "MEMEE_ALLOWED_HOSTS"
PUBLIC_URL_ENV = "MEMEE_PUBLIC_URL"

# The MCP library ships DNS-rebinding protection on by default with a
# loopback-only Host allowlist, so a tailnet bind or a `tailscale serve`
# proxy (Host: <machine>.<tailnet>.ts.net) answers 421 until the name is
# allowed. The bind address is added automatically; anything else — the
# Funnel hostname above all — comes from MEMEE_ALLOWED_HOSTS.
_DEFAULT_ALLOWED_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")

# Loopback literals. Anything else is "on the network" as far as the
# bind guard is concerned — including a tailnet address, which is
# private but still reachable by every node in the tailnet.
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"}

_MIN_SECRET_LEN = 8
_SECRET_RE = re.compile(r"^[A-Za-z0-9._~-]{%d,128}$" % _MIN_SECRET_LEN)


class TransportConfigError(ValueError):
    """Raised for an unusable or unsafe transport configuration."""


class PortInUseError(TransportConfigError):
    """Raised when the bind port is already held by another process.

    A subclass of :class:`TransportConfigError` on purpose: the CLI's
    existing ``except TransportConfigError`` around ``serve_http`` already
    turns this into a clean ``click.ClickException`` (exit 1, no
    traceback) with no further wiring needed.
    """


# ── Configuration resolution ──


def is_local_bind(host: str | None) -> bool:
    """True when ``host`` is a loopback address (no network exposure)."""
    return (host or "").strip().strip("[]").lower() in _LOCAL_HOSTS


def resolve_token(explicit: str | None = None) -> str:
    """Bearer token from the flag, else ``MEMEE_TOKEN``, else empty."""
    if explicit:
        return explicit.strip()
    return (os.environ.get(TOKEN_ENV) or "").strip()


def resolve_path_secret(explicit: str | None = None) -> str:
    """Path secret from the flag, else ``MEMEE_PATH_SECRET``, else empty.

    Validated here rather than at request time: a secret with a slash or
    a query character would silently mount the endpoint somewhere the
    operator did not intend, and a 3-character secret is not a secret.
    """
    raw = (explicit or os.environ.get(PATH_SECRET_ENV) or "").strip().strip("/")
    if not raw:
        return ""
    if not _SECRET_RE.match(raw):
        raise TransportConfigError(
            f"invalid path secret: must be {_MIN_SECRET_LEN}-128 characters "
            "from [A-Za-z0-9._~-] (no slashes, no spaces). Generate one with "
            "`python -c 'import secrets; print(secrets.token_urlsafe(24))'`."
        )
    return raw


def mcp_path(path_secret: str = "") -> str:
    """Endpoint path — ``/mcp``, or ``/<secret>/mcp`` when a secret is set."""
    return f"/{path_secret}{DEFAULT_MCP_PATH}" if path_secret else DEFAULT_MCP_PATH


def resolve_public_url(explicit: str | None = None) -> str:
    """Public issuer URL from the flag, else ``MEMEE_PUBLIC_URL``, else empty.

    Empty means OAuth stays off. Validation lives in :mod:`memee.oauth`;
    its error is re-raised as a :class:`TransportConfigError` so the CLI
    reports every unusable transport setting the same way.
    """
    from memee.oauth import OAuthConfigError, resolve_public_url as _resolve

    try:
        return _resolve(explicit)
    except OAuthConfigError as exc:
        raise TransportConfigError(str(exc)) from exc


def resolve_allowed_hosts(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra: str | None = None,
    public_url: str = "",
) -> list[str] | None:
    """Host allowlist for DNS-rebinding protection.

    Returns ``None`` when protection should be switched off entirely
    (``MEMEE_ALLOWED_HOSTS=*``) — the escape hatch for a reverse proxy
    whose Host header is not known up front.

    The public URL's host is folded in automatically: setting
    ``MEMEE_PUBLIC_URL`` and then debugging a 421 because the Funnel
    hostname was not *also* listed in ``MEMEE_ALLOWED_HOSTS`` is a trap
    with no upside.
    """
    raw = extra if extra is not None else (os.environ.get(ALLOWED_HOSTS_ENV) or "")
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    if "*" in entries:
        return None

    if public_url:
        from memee.oauth import public_url_host

        netloc = public_url_host(public_url)
        if netloc:
            entries.append(netloc)
            # Behind a Funnel the Host header carries no port, but a
            # public URL may well name one; allow the bare hostname too.
            entries.append(netloc.rsplit(":", 1)[0] if ":" in netloc else netloc)

    allowed = list(_DEFAULT_ALLOWED_HOSTS)
    for candidate in [host, *entries]:
        candidate = (candidate or "").strip()
        if not candidate or candidate in ("0.0.0.0", "::"):
            continue
        for form in (candidate, f"{candidate}:*", f"{candidate}:{port}"):
            if form not in allowed:
                allowed.append(form)
    return allowed


def check_bind(
    host: str, token: str = "", path_secret: str = "", public_url: str = ""
) -> None:
    """Refuse an unauthenticated bind to a non-loopback address.

    Raises :class:`TransportConfigError` with remediation text. Loopback
    binds are always allowed — reaching them already requires local
    access (or an explicit ``tailscale serve`` proxy, which is a
    deliberate act). An OAuth issuer counts as a guard: ``/mcp`` is then
    bearer-only.
    """
    if is_local_bind(host) or token or path_secret or public_url:
        return
    raise TransportConfigError(
        f"refusing to bind {host}: HTTP transport on a non-loopback address "
        "requires authentication. Easiest path — let Memee wire the whole "
        "remote setup for you:\n"
        "  memee connector up        # tailnet + OAuth + LaunchAgent, one command\n"
        "Or configure it by hand:\n"
        f"  --public-url https://<name>.ts.net   (env {PUBLIC_URL_ENV}) — turns on "
        "OAuth 2.1 for the Claude / ChatGPT apps\n"
        f"  {TOKEN_ENV}=<token>                    — bearer auth for clients that "
        "send headers\n"
        f"  --path-secret <secret>               (env {PATH_SECRET_ENV}) — for "
        "connectors that cannot send a header\n"
        f"Or keep it local: --host {DEFAULT_HOST}."
    )


def _port_in_use(host: str, port: int) -> bool:
    """True when something is already listening on ``host:port``.

    A pre-flight probe run before uvicorn's own bind, so a duplicate
    ``memee serve`` (the 2026-09 incident: two LaunchAgents both binding
    7877, crash-looping every ~10s for weeks) gets a clear diagnosis
    instead of uvicorn's bare ``[Errno 48] address already in use`` log
    line followed by a silent ``sys.exit(1)``.

    Binds with ``SO_REUSEADDR`` set — the same flag uvicorn itself uses —
    so this mirrors uvicorn's own bind semantics exactly: it tells apart
    "someone is actively listening here" (still fails even with
    ``SO_REUSEADDR``) from "the previous process just exited and the
    socket is in TIME_WAIT" (succeeds with it, same as a real restart
    would). Best-effort: any probe failure reads as "not in use" so a
    broken probe never blocks a legitimate start.
    """
    import socket as _socket

    probe_host = (host or DEFAULT_HOST).strip("[]") or DEFAULT_HOST
    family = _socket.AF_INET6 if ":" in probe_host else _socket.AF_INET
    try:
        with _socket.socket(family, _socket.SOCK_STREAM) as sock:
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            sock.bind((probe_host, int(port)))
    except OSError:
        return True
    except Exception:  # pragma: no cover - defensive, e.g. bad address family
        return False
    return False


def describe_startup(
    *,
    transport: str,
    host: str,
    port: int,
    token: str,
    path_secret: str,
    public_url: str = "",
) -> str:
    """One-line startup banner. Reports whether each guard is on, never
    the values themselves — the banner ends up in logs and terminals.

    The issuer is the exception: it is a public URL by definition (every
    client is about to fetch metadata from it), and seeing it echoed is
    how an operator catches a typo before the connector fails."""
    if transport == "stdio":
        return "[memee] transport=stdio"
    # The secret is redacted: this line lands in terminals, logs, and
    # launchd stderr, and the secret is the only credential a connector
    # URL carries.
    path = "/<path-secret>/mcp" if path_secret else DEFAULT_MCP_PATH
    if public_url:
        path = f"{DEFAULT_MCP_PATH}{' + /<path-secret>/mcp' if path_secret else ''}"
    oauth = f"oauth=yes issuer={public_url}" if public_url else "oauth=no"
    return (
        f"[memee] transport=http bind={host}:{port} path={path} "
        f"token={'yes' if token else 'no'} "
        f"path-secret={'yes' if path_secret else 'no'} "
        f"{oauth}"
    )


# ── ASGI middleware ──


class BearerAuthMiddleware:
    """Reject requests to the MCP endpoint without a valid bearer token.

    Wraps the Starlette app as raw ASGI so lifespan and websocket scopes
    pass straight through. Only ``protected_path`` is guarded: any other
    path falls through to the router and 404s, so a wrong path secret
    reads as "nothing here" rather than "wrong credentials" — and the
    OAuth endpoints, which must stay public, are never touched.

    Two credentials are accepted, either one sufficient:

    ``token``
        The static ``MEMEE_TOKEN``, compared in constant time.
    ``token_verifier``
        An async ``(str) -> bool`` — :meth:`memee.oauth.MemeeOAuthProvider.verify_bearer`
        in practice — consulted when the static token does not match (or
        is not configured at all).

    ``resource_metadata_url`` is echoed in ``WWW-Authenticate`` per RFC
    9728 §5.1 so a 401 tells the client exactly where to start the OAuth
    dance instead of leaving it to guess.
    """

    def __init__(
        self,
        app,
        token: str,
        protected_path: str = DEFAULT_MCP_PATH,
        *,
        token_verifier=None,
        resource_metadata_url: str = "",
    ):
        self.app = app
        self.token = token or ""
        self.protected_path = protected_path
        self.token_verifier = token_verifier
        self.resource_metadata_url = resource_metadata_url or ""

    def _is_protected(self, path: str) -> bool:
        return path == self.protected_path or path.startswith(
            self.protected_path.rstrip("/") + "/"
        )

    @staticmethod
    def _header(scope, name: bytes) -> str:
        for key, value in scope.get("headers") or []:
            if key.lower() == name:
                return value.decode("latin-1")
        return ""

    async def _authorized(self, scope) -> bool:
        raw = self._header(scope, b"authorization").strip()
        scheme, _, presented = raw.partition(" ")
        if scheme.lower() != "bearer":
            return False
        presented = presented.strip()
        # Compare as bytes: hmac.compare_digest refuses two str with non-ASCII
        # characters (raises TypeError), and a client can put any latin-1 byte
        # 0x80–0xFF in the credential. Encoding both sides keeps the check
        # constant-time and lets a garbage token fall through to a clean 401
        # instead of an unhandled 500.
        if self.token and hmac.compare_digest(
            presented.encode("utf-8"), self.token.encode("utf-8")
        ):
            return True
        if self.token_verifier is not None and presented:
            return bool(await self.token_verifier(presented))
        return False

    def _www_authenticate(self) -> bytes:
        parts = ['Bearer realm="memee"']
        if self.token_verifier is not None:
            parts.append('error="invalid_token"')
            parts.append('error_description="Authentication required"')
            if self.resource_metadata_url:
                parts.append(f'resource_metadata="{self.resource_metadata_url}"')
        return ", ".join(parts).encode("latin-1")

    async def __call__(self, scope, receive, send):
        if (
            (not self.token and self.token_verifier is None)
            or scope.get("type") != "http"
            or not self._is_protected(scope.get("path", ""))
            or await self._authorized(scope)
        ):
            return await self.app(scope, receive, send)

        hint = (
            "Memee's HTTP transport requires a bearer token: an OAuth access "
            "token (see the resource_metadata link in WWW-Authenticate) or "
            "Authorization: Bearer <MEMEE_TOKEN>."
            if self.token_verifier is not None
            else "Memee's HTTP transport requires a bearer token. Send "
            "Authorization: Bearer <MEMEE_TOKEN>."
        )
        body = json.dumps({"error": "unauthorized", "message": hint}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", self._www_authenticate()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


# ── App construction ──


_UNSET = object()


def apply_host_allowlist(server, allowed_hosts: list[str] | None) -> None:
    """Point the library's DNS-rebinding guard at ``allowed_hosts``.

    ``None`` disables the guard (operator opted out via
    ``MEMEE_ALLOWED_HOSTS=*``). Mutated in place because the session
    manager, once built, holds a reference to this settings object.
    """
    security = getattr(server.settings, "transport_security", None)
    if security is None:
        return
    if allowed_hosts is None:
        security.enable_dns_rebinding_protection = False
        return
    security.enable_dns_rebinding_protection = True
    security.allowed_hosts = list(allowed_hosts)
    security.allowed_origins = [
        f"{scheme}://{h}" for h in allowed_hosts for scheme in ("http", "https")
    ]


def build_http_app(
    server=None,
    *,
    token: str = "",
    path_secret: str = "",
    allowed_hosts=_UNSET,
    public_url: str = "",
    oauth_provider=None,
    hook_token: str = "",
):
    """Build the streamable-HTTP ASGI app for ``server`` (default: Memee's).

    ``hook_token`` mounts the local hook-brief route
    (:mod:`memee.hook_endpoint`, ``/_local/hook/brief``) guarded by that
    token. It sits outside the MCP endpoint, so the bearer middleware below
    never sees it and none of the MCP credentials open it.

    Mounting is done through FastMCP's own ``streamable_http_path``
    setting rather than a Starlette ``Mount``: the session manager builds
    its route from that setting, so changing it moves the endpoint
    without shadowing the manager's own path handling.

    ``allowed_hosts`` defaults to the resolved allowlist (loopback + the
    bind address + ``MEMEE_ALLOWED_HOSTS``); pass ``None`` to switch
    DNS-rebinding protection off.

    ``public_url`` turns OAuth on. The MCP endpoint then lives at
    ``/mcp`` (the resource identifier clients see in the metadata) and a
    path secret, if configured, gets a *second* mount at
    ``/<secret>/mcp`` — the old connector keeps working while the OAuth
    one is being set up, which is the whole point of running both.

    FastMCP can wire OAuth itself (``FastMCP(auth=…)``), but its
    ``RequireAuthMiddleware`` demands a valid token on the MCP route
    unconditionally, which would kill the path-secret endpoint the moment
    OAuth is switched on. So the SDK's *routes* are used and its route
    guard is not: :class:`BearerAuthMiddleware` implements the matrix
    documented at the top of this module instead.
    """
    if server is None:
        from memee.mcp_server import mcp as server

    apply_host_allowlist(
        server,
        resolve_allowed_hosts() if allowed_hosts is _UNSET else allowed_hosts,
    )

    oauth_enabled = bool(public_url) or oauth_provider is not None
    path = DEFAULT_MCP_PATH if oauth_enabled else mcp_path(path_secret)
    server.settings.streamable_http_path = path
    # Each built app owns its session manager: the library refuses to run
    # one manager's lifespan twice, so a rebuilt app (a restart in-process,
    # a second test) would otherwise fail at startup with a confusing
    # "can only be called once per instance".
    server._session_manager = None
    app = server.streamable_http_app()

    verifier = None
    resource_metadata_url = ""
    if oauth_enabled:
        from starlette.routing import Route

        from memee.oauth import build_oauth_routes, MemeeOAuthProvider

        # An injected provider (tests, embedders) carries its own issuer.
        issuer = (
            public_url or getattr(oauth_provider, "issuer_url", "") or ""
        ).rstrip("/")
        if not issuer:
            raise TransportConfigError(
                f"OAuth needs an issuer: pass public_url or set {PUBLIC_URL_ENV}."
            )
        resource_url = f"{issuer}{DEFAULT_MCP_PATH}"
        provider = oauth_provider or MemeeOAuthProvider(issuer_url=issuer)
        app.router.routes.extend(
            build_oauth_routes(provider, issuer_url=issuer, resource_url=resource_url)
        )
        verifier = provider.verify_bearer
        resource_metadata_url = (
            f"{issuer}/.well-known/oauth-protected-resource{DEFAULT_MCP_PATH}"
        )

        if path_secret:
            # Same ASGI endpoint, second URL. Not guarded by the bearer
            # middleware: knowing the URL is the credential there.
            mcp_endpoint = next(
                r for r in app.router.routes if getattr(r, "path", None) == path
            )
            app.router.routes.append(
                Route(mcp_path(path_secret), endpoint=mcp_endpoint.app)
            )

    if hook_token:
        from memee.hook_endpoint import build_route

        app.router.routes.append(build_route(hook_token))
        from starlette.routing import Route as _Route

        from memee.hook_endpoint import LocalMcp
        from memee.mcp_bridge import LOCAL_MCP_PATH

        endpoint = next(
            r for r in app.router.routes if getattr(r, "path", None) == path
        ).app
        app.router.routes.append(
            _Route(LOCAL_MCP_PATH, endpoint=LocalMcp(endpoint, hook_token))
        )

    if token or verifier is not None:
        app = BearerAuthMiddleware(
            app,
            token,
            protected_path=path,
            token_verifier=verifier,
            resource_metadata_url=resource_metadata_url,
        )
    return app


def serve_http(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str | None = None,
    path_secret: str | None = None,
    public_url: str | None = None,
    server=None,
    banner: bool = True,
) -> None:
    """Validate config, build the app, and run it under uvicorn (blocking)."""
    import uvicorn

    from memee.provenance import forget_inherited_session

    forget_inherited_session()

    # Best-effort connector.log hygiene: cap it before this process's own
    # stderr starts growing it further. Truncation-based, so it's safe to
    # run at the top of every start — see connector.rotate_log_if_needed's
    # docstring for why truncate (not rename) is the only safe rotation
    # strategy for a launchd-redirected stdout/stderr.
    try:
        from memee.connector import ensure_log_permissions, rotate_log_if_needed

        ensure_log_permissions()
        rotate_log_if_needed()
    except Exception:
        pass

    resolved_token = resolve_token(token)
    resolved_secret = resolve_path_secret(path_secret)
    resolved_public = resolve_public_url(public_url)
    check_bind(host, resolved_token, resolved_secret, resolved_public)

    if _port_in_use(host, port):
        raise PortInUseError(
            f"port {port} on {host} is already in use — another `memee "
            "serve` is probably already running. Check:\n"
            "  memee connector status          # LaunchAgents + duplicates\n"
            f"  lsof -nP -iTCP:{port} -sTCP:LISTEN\n"
            "Not starting a second instance."
        )

    # Local hook-brief endpoint: loopback binds only (a hook client on this
    # machine connects to 127.0.0.1; on a tailnet bind it could not, and the
    # route would only be one more thing reachable from the network).
    hook_token = ""
    try:
        from memee import hook_endpoint

        if is_local_bind(host) and hook_endpoint.endpoint_enabled():
            hook_token = hook_endpoint.ensure_token()
    except Exception as exc:  # never let the hook endpoint stop the server
        sys.stderr.write(f"[memee] hook endpoint disabled: {exc}\n")
        hook_token = ""

    app = build_http_app(
        server,
        token=resolved_token,
        path_secret=resolved_secret,
        allowed_hosts=resolve_allowed_hosts(host, port, public_url=resolved_public),
        public_url=resolved_public,
        hook_token=hook_token,
    )

    if banner:
        sys.stderr.write(
            describe_startup(
                transport="http",
                host=host,
                port=port,
                token=resolved_token,
                path_secret=resolved_secret,
                public_url=resolved_public,
            )
            + "\n"
        )
        # When OAuth is on, the operator (or the human at the phone) needs the
        # owner code to approve the very first authorization. Surfacing it in
        # the startup line saves a `cat ~/.memee/oauth-owner-code` hunt — the
        # exact friction the connector audit flagged. Best-effort: a missing
        # code must not stop the server.
        #
        # Only when stdout is a real TTY, though. A launchd-run instance has
        # its stdout/stderr redirected to connector.log; a crash loop
        # restarts every few seconds and would reprint the code into that
        # file every single time (the 2026-09 incident: 165k restarts, the
        # owner code printed 165k times into a log file that was 0644). A
        # non-interactive run gets a pointer to `memee connector code`
        # instead — the code itself never touches a file it doesn't have
        # to.
        if resolved_public:
            try:
                interactive = sys.stdout.isatty()
            except Exception:  # pragma: no cover - defensive, exotic stdout
                interactive = False
            if interactive:
                try:
                    from memee.oauth import ensure_owner_code

                    code = ensure_owner_code()
                    sys.stderr.write(
                        "[memee] When Claude asks to authorize, paste this "
                        f"owner code: {code}  (full: memee connector code)\n"
                    )
                except Exception:
                    pass
            else:
                sys.stderr.write(
                    "[memee] OAuth is on. Run `memee connector code` for the "
                    "owner code when Claude asks to authorize.\n"
                )
        sys.stderr.flush()

    if hook_token:
        try:
            from memee import hook_endpoint

            hook_endpoint.write_state(host, port)
        except Exception as exc:
            sys.stderr.write(f"[memee] hook endpoint not announced: {exc}\n")
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        if hook_token:
            from memee import hook_endpoint

            hook_endpoint.remove_state()
