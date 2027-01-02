"""Local hook-brief endpoint on the running ``memee serve --transport http``.

The UserPromptSubmit hook used to start a fresh Python per prompt, import the
CLI, pydantic-settings and SQLAlchemy, and route lexically only, because no
per-prompt process can afford the embedding model. A long-lived server
already keeps that model warm; this module lets the thin hook client
(:mod:`memee.hook_client`) ask *it* for the brief instead.

The route returns memory content, so it is for this machine's user only.
Every one of these must hold, or the request is refused before the body is
read (``check_request``):

* the TCP peer is a loopback address;
* the ``Host`` header names a loopback host (``127.0.0.1``, ``localhost``,
  ``[::1]``) — never the bind allowlist, which carries the public Funnel
  hostname when OAuth is on. A request relayed by a tunnel or reverse proxy
  arrives from 127.0.0.1 too, but with the public Host;
* no proxy/forwarding header (``Forwarded``, ``X-Forwarded-*``,
  ``X-Real-IP``, ``Via``, ``Tailscale-*``) — defence in depth for a proxy
  that rewrites Host;
* no ``Origin``, ``Referer`` or ``Sec-Fetch-*`` header: those are browser
  traffic (a page cannot omit them on a POST), so DNS rebinding and CSRF
  from a local browser are refused outright;
* ``Content-Type: application/json`` (a cross-site "simple" form POST cannot
  send it);
* ``X-Memee-Hook-Token`` equals the token in ``~/.memee/hook-token`` (0600,
  regenerated on every server start), compared in constant time.

The path (``/_local/hook/brief``) lives outside the MCP endpoint, so neither
``MEMEE_TOKEN``, an OAuth access token nor a path secret ever reaches it,
and its own token reaches nothing else. It is mounted only on a loopback
bind and can be switched off with ``MEMEE_HOOK_ENDPOINT=0``. Tunnel-shaped
rejections answer 404 (the same "nothing here" a wrong path gets).

Discovery: the server writes ``~/.memee/hook-server.json`` (0600) with its
loopback port, pid and a fingerprint of the DB and brain it serves; the
client posts to it only when that fingerprint matches its own environment.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
from pathlib import Path

from memee import hook_client as _proto

HOOK_PATH = _proto.HOOK_PATH
TOKEN_HEADER = _proto.TOKEN_HEADER
ENABLE_ENV = "MEMEE_HOOK_ENDPOINT"
#: Largest request body accepted. A routed prompt is capped long before this.
MAX_BODY_BYTES = 256 * 1024

_LOOPBACK_PEERS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_PROXY_HEADERS = {
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-forwarded-port", "x-forwarded-server", "x-real-ip", "via",
    "x-original-host", "true-client-ip", "cf-connecting-ip",
}
_BROWSER_HEADERS = {"origin", "referer"}


def endpoint_enabled() -> bool:
    return os.environ.get(ENABLE_ENV, "1").strip().lower() not in ("0", "false", "no", "off")


# ── Token + state files ──


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, 0600 from the first byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def ensure_token() -> str:
    """A fresh hook token, written to ``~/.memee/hook-token`` (0600)."""
    token = secrets.token_urlsafe(32)
    _write_private(_proto.token_path(), token + "\n")
    return token


def server_db_identity() -> str:
    """Fingerprint of the DB this process serves (see ``hook_client``)."""
    try:
        from memee.storage.database import _configured_url

        url = _configured_url()
    except Exception:
        url = None
    if url:
        return _proto.identity_for(url=url)
    from memee import config

    return _proto.identity_for(path=str(config.settings.db_path))


def write_state(host: str, port: int) -> Path:
    """Announce this server's loopback port to hook clients."""
    state = {
        "v": _proto.PROTOCOL_VERSION,
        "host": "127.0.0.1" if host in ("localhost", "127.0.0.1") else host,
        "port": int(port),
        "pid": os.getpid(),
        "db": server_db_identity(),
        "brain": _proto.brain_identity(),
    }
    path = _proto.state_path()
    _write_private(path, json.dumps(state) + "\n")
    return path


def remove_state() -> None:
    """Remove the state file if it still names this process."""
    path = _proto.state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if int(data.get("pid", -1)) == os.getpid():
            path.unlink()
    except Exception:
        pass


# ── Request guard ──


def _host_is_loopback(raw_host: str) -> bool:
    host = (raw_host or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        name, rest = host[1:end], host[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
    else:
        name, _, port = host.partition(":")
        if port and not port.isdigit():
            return False
    return name in _LOOPBACK_HOSTS


def check_request(
    scope, token: str, *, methods: tuple[str, ...] = ("POST",),
) -> tuple[int, str] | None:
    """``None`` when the request may proceed, else ``(status, reason)``.

    Operates on the raw ASGI scope so nothing (no body, no JSON) is touched
    before every guard has passed.
    """
    if scope.get("type") != "http":
        return 404, "not found"
    client = scope.get("client") or ("", 0)
    peer = str(client[0] if client else "").lower()
    if peer not in _LOOPBACK_PEERS:
        return 404, "not found"
    headers: dict[str, str] = {}
    host_count = 0
    for key, value in scope.get("headers") or []:
        name = key.decode("latin-1").lower()
        host_count += name == "host"
        headers.setdefault(name, value.decode("latin-1"))
    if host_count != 1 or not _host_is_loopback(headers.get("host", "")):
        return 404, "not found"
    if any(h in _PROXY_HEADERS or h.startswith("tailscale-") for h in headers):
        return 404, "not found"
    if any(h in _BROWSER_HEADERS or h.startswith("sec-fetch-") for h in headers):
        return 403, "forbidden"
    method = scope.get("method", "").upper()
    if method not in methods:
        return 405, "method not allowed"
    ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if method == "POST" and ctype != "application/json":
        return 415, "unsupported media type"
    presented = headers.get(TOKEN_HEADER, "").strip()
    if not token or not presented or not hmac.compare_digest(
        presented.encode("utf-8"), token.encode("utf-8")
    ):
        return 401, "unauthorized"
    try:
        length = int(headers.get("content-length", "0") or 0)
    except ValueError:
        return 400, "bad request"
    if length > MAX_BODY_BYTES:
        return 413, "payload too large"
    return None


# ── The brief itself ──

_compute_lock = threading.Lock()
_engine = None
_engine_lock = threading.Lock()


def _get_engine():
    """One engine per process: the vector-search matrix cache is keyed on it."""
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                try:
                    from memee import mcp_server

                    mcp_server._get_session().close()
                    _engine = mcp_server._cached_engine
                except Exception:
                    _engine = None
                if _engine is None:
                    from memee.storage.database import init_db_fast

                    _engine = init_db_fast()
    return _engine


def compute_brief(body: dict) -> str:
    """Render the brief the hook would have printed, with the same bookkeeping.

    Mirrors ``memee brief --format compact`` run from a hook: the chit-chat
    exit, harness-block cleaning, prepends, router, session trims, then the
    briefing event / archive / menubar state under the hook's actor and
    session id. Differences, by design: Layer 1 may use vectors (the model is
    warm here) when the brief carries a prompt; a SessionStart brief (no
    prompt) stays lexical, exactly as before.
    """
    from memee import cli as _cli
    from memee.engine.brief_terms import hook_prompt_is_silent
    from memee.engine.brief_trim import prompt_for_routing
    from memee.engine.router import default_token_budget
    from memee.provenance import (
        HOOK_AGENT,
        clear_ambient_actor,
        clear_request_actor,
        set_ambient_actor,
        set_request_actor,
    )
    from memee.storage.database import get_session

    prompt = body.get("prompt")
    prompt = prompt if isinstance(prompt, str) else ""
    fmt = body.get("format") if body.get("format") in ("compact", "default") else "compact"
    try:
        budget = int(body.get("budget")) if body.get("budget") is not None else None
    except (TypeError, ValueError):
        budget = None
    if budget is None or budget <= 0:
        budget = default_token_budget()
    project = body.get("project") if isinstance(body.get("project"), str) else ""
    hook_event = str(body.get("hook_event_name") or "")[:64]
    session_id = str(body.get("session_id") or "").strip()[:255]
    agent = str(body.get("agent") or "").strip()[:120] or HOOK_AGENT

    task = ""
    if prompt.strip():
        routed = prompt_for_routing(prompt)
        if hook_prompt_is_silent(routed):
            return ""
        task = _cli._clean_hook_prompt(routed)
    if hook_event == "UserPromptSubmit" and not task.strip():
        # A background notification, not the user: it got the whole
        # session-start text again, up to 300 times in one conversation.
        return ""
    abs_path = _cli._brief_abs_path(project or ".")
    fast = not task.strip()

    from memee.team import sync_soon

    sync_soon()
    engine = _get_engine()
    req_tok = set_request_actor(agent, session_id)
    amb_tok = set_ambient_actor(agent, session_id)
    try:
        with _compute_lock:
            session = get_session(engine)
            try:
                try:
                    result = _cli._render_brief(
                        session, engine, abs_path, task, budget, fmt, fast,
                        is_hook=True, hook_session=session_id,
                        hook_event=hook_event,
                        quiet_percent=body.get("quiet_percent"),
                    )
                except Exception as exc:
                    # Same contract as the CLI: a failed brief prints nothing
                    # and records nothing.
                    sys.stderr.write(f"[memee] hook brief failed: {exc}\n")
                    return ""
                _cli._record_brief(
                    session, task, result, abs_path, session_id=session_id or None
                )
                return result or ""
            finally:
                session.close()
    finally:
        clear_ambient_actor(amb_tok)
        clear_request_actor(req_tok)


def _json(status: int, payload: dict):
    from starlette.responses import JSONResponse

    return JSONResponse(payload, status_code=status, headers={"cache-control": "no-store"})


def build_route(token: str):
    """The Starlette route for ``HOOK_PATH``, guarded by ``token``."""
    from starlette.concurrency import run_in_threadpool
    from starlette.routing import Route

    async def hook_brief(request):
        refused = check_request(request.scope, token)
        if refused is not None:
            status, reason = refused
            return _json(status, {"error": reason})
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                return _json(413, {"error": "payload too large"})
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks) or b"{}")
        except ValueError:
            return _json(400, {"error": "bad request"})
        if not isinstance(body, dict):
            return _json(400, {"error": "bad request"})
        # The client's DB / brain must be the one this process serves, or
        # the brief (and its bookkeeping) would land in the wrong brain.
        if body.get("db") != server_db_identity() or (
            body.get("brain") or "default"
        ) != _proto.brain_identity():
            return _json(409, {"error": "different brain"})
        text = await run_in_threadpool(compute_brief, body)
        return _json(200, {"ok": True, "text": text})

    return Route(HOOK_PATH, endpoint=hook_brief, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])


class LocalMcp:
    """The MCP endpoint for :mod:`memee.mcp_bridge`, behind the hook guards.

    ``OPTIONS`` with a valid token answers 204: "this server can relay".
    """

    def __init__(self, endpoint, token: str) -> None:
        self._endpoint, self._token = endpoint, token

    async def __call__(self, scope, receive, send) -> None:
        from starlette.responses import Response

        refused = check_request(
            scope, self._token, methods=("POST", "GET", "DELETE", "OPTIONS")
        )
        if refused is not None:
            await _json(refused[0], {"error": refused[1]})(scope, receive, send)
        elif scope["method"] == "OPTIONS":
            await Response(status_code=204)(scope, receive, send)
        else:
            await self._endpoint(scope, receive, send)
