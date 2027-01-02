"""Provenance capture — who wrote a memory, and from which session.

``Memory.source_agent`` / ``source_session`` existed since v0.1 but only
the demo generator ever filled them, so `memee why`, the citation
footer, and the REST provenance endpoints all reported "unknown agent"
for every real row. This module is the single place that answers "who is
writing right now", used by the CLI, the MCP tools, and pack install.

Resolution order for the agent label:

1. an explicit value passed by the caller (never overwritten),
2. ``MEMEE_AGENT`` — set it in a harness wrapper to label a fleet,
3. the MCP client's own ``clientInfo.name`` (``claude-code``,
   ``claude-ai``, ``osaurus`` …) when a request context is active,
4. the surface default (``cli``, ``mcp``, ``pack:<name>``).

Session ids: what the client says about its conversation in the request
(Codex sends ``threadId``), then the environment (Claude Code starts its
servers with ``CLAUDE_CODE_SESSION_ID``), then the connection. Both are the
ids the transcripts carry, so a write can be traced to its conversation.
"""

from __future__ import annotations

import contextvars
import os
import uuid

AGENT_ENV = "MEMEE_AGENT"
SESSION_ENVS = ("MEMEE_SESSION", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")

#: One stdio server process is one connection; the id only has to be unique.
_PROCESS_SESSION = f"stdio-{uuid.uuid4()}"

# Column widths in storage/models.py — truncate rather than let SQLite
# accept an oversized value that Postgres (memee-team) would reject.
_AGENT_MAX = 255
_SESSION_MAX = 255


def _clean(value, limit: int) -> str:
    return str(value).strip()[:limit] if value else ""


def current_agent(default: str = "cli") -> str:
    """Agent label for the current process."""
    return _clean(os.environ.get(AGENT_ENV), _AGENT_MAX) or default


def current_session() -> str:
    """Session id from the environment, or empty when unknown."""
    for env in SESSION_ENVS:
        value = _clean(os.environ.get(env), _SESSION_MAX)
        if value:
            return value
    return ""


# Which app spawned this stdio server? Claude Desktop's ``initialize``
# carries no usable ``clientInfo.name`` (its reads landed in ``memee
# adoption`` as "unknown"), so the process tree is the next best witness:
# ``Claude.app → Helpers/disclaimer → memee serve``. Ordered — app bundles
# are matched on their path before the bare CLI basenames, so the Claude
# Desktop chain never reads as ``claude-code``.
_PARENT_APP_LABELS = (
    ("/Claude.app/", "claude-desktop"),
    ("/Cursor.app/", "cursor"),
    ("/Windsurf.app/", "windsurf"),
    ("/Zed.app/", "zed"),
    ("/Visual Studio Code.app/", "vscode"),
    ("Code Helper", "vscode"),
)
_PARENT_CLI_LABELS = {
    "claude": "claude-code",
    "codex": "codex",
    "gemini": "gemini-cli",
    "continue": "continue",
}
_PROCESS_CHAIN_HOPS = 4


def _process_chain(pid: int | None = None, hops: int = _PROCESS_CHAIN_HOPS) -> list[str]:
    """Command paths of this process's ancestors, nearest first (best effort)."""
    import subprocess

    chain: list[str] = []
    cur = os.getppid() if pid is None else pid
    for _ in range(hops):
        if cur <= 1:
            break
        try:
            out = subprocess.run(
                ["ps", "-o", "ppid=,comm=", "-p", str(cur)],
                capture_output=True, text=True, timeout=1.0, check=False,
            ).stdout.strip()
        except Exception:
            break
        if not out:
            break
        ppid_s, _, comm = out.partition(" ")
        chain.append(comm.strip())
        try:
            cur = int(ppid_s)
        except ValueError:
            break
    return chain


def label_from_process_chain(chain: list[str]) -> str:
    """Map an ancestor chain to an agent label, or ``""`` when unrecognised."""
    for comm in chain:
        for needle, label in _PARENT_APP_LABELS:
            if needle in comm:
                return label
    for comm in chain:
        base = os.path.basename(comm.rstrip("/")).lower()
        if base in _PARENT_CLI_LABELS:
            return _PARENT_CLI_LABELS[base]
    return ""


_parent_label_cache: str | None = None


def client_from_parent_process() -> str:
    """Agent label inferred from the spawning app — cached per process.

    Only meaningful for the stdio transport (one process per client). Over
    HTTP the parent is launchd or a shell and this returns ``""``.
    """
    global _parent_label_cache
    if _parent_label_cache is None:
        try:
            _parent_label_cache = label_from_process_chain(_process_chain())
        except Exception:
            _parent_label_cache = ""
    return _parent_label_cache


def bridge_header(server, name: str) -> str:
    """What a relayed stdio client said about itself (``memee.mcp_bridge``).

    Read only from the token-guarded local route: a remote client must not be
    able to label its writes as another agent's.
    """
    from urllib.parse import unquote

    try:
        ctx = server.get_context()
        request = getattr(getattr(ctx, "request_context", None), "request", None)
        if request is None or request.url.path != "/_local/mcp":
            return ""
        return unquote(request.headers.get(name, ""))
    except Exception:
        return ""


def _meta_conversation(server) -> str:
    """The conversation id a client puts in the request's ``_meta`` (Codex)."""
    try:
        meta = server.get_context().request_context.meta
        data = meta.model_dump() if meta is not None else {}
        turn = data.get("x-codex-turn-metadata")
        turn = turn if isinstance(turn, dict) else {}
        for value in (data.get("threadId"), turn.get("thread_id"), turn.get("session_id")):
            if isinstance(value, str) and len(value.strip()) >= 8:
                return _clean(value, _SESSION_MAX)
    except Exception:
        pass
    return ""


def mcp_session(server) -> str:
    """The conversation behind the in-flight MCP request.

    The client's own id, then the environment of the process the client
    started (through the relay too), then the connection.
    """
    return (
        _meta_conversation(server)
        or _clean(bridge_header(server, "x-memee-session"), _SESSION_MAX)
        or current_session()
        or _mcp_http_session(server)
        or _PROCESS_SESSION
    )


def forget_inherited_session() -> None:
    """A shared server must not stamp its starter's conversation on everybody."""
    for env in SESSION_ENVS[1:]:
        os.environ.pop(env, None)


def mcp_client_info(server) -> tuple[str, str]:
    """``(client_name, session_id)`` for the in-flight MCP request.

    Returns empty strings outside a request context — the FastMCP
    accessors raise when no request is active, and older/newer library
    versions disagree on where ``clientInfo`` hangs, so every lookup is
    defensive. Provenance is metadata: it must never fail a write.
    """
    name = session_id = ""
    try:
        ctx = server.get_context()
        session = getattr(ctx, "session", None)
        params = getattr(session, "client_params", None)
        client_info = getattr(params, "clientInfo", None) or getattr(
            params, "client_info", None
        )
        name = _clean(getattr(client_info, "name", ""), _AGENT_MAX)
        if not name:
            # No self-report (Claude Desktop) — ask the process tree.
            name = (
                _clean(bridge_header(server, "x-memee-parent"), _AGENT_MAX)
                or client_from_parent_process()
            )
        # Never the request id: it counts 1, 2, 3 in every connection, so
        # unrelated conversations shared "session 4".
        if getattr(ctx, "request_context", None) is not None:
            session_id = mcp_session(server)
    except Exception:
        return "", ""
    return name, session_id


def stamp(
    memory,
    *,
    agent: str = "",
    session: str = "",
    default_agent: str = "cli",
) -> None:
    """Fill ``source_agent`` / ``source_session`` on a fresh Memory row.

    Values already set on the row (an explicit caller-supplied agent, a
    pack's own label) are left alone — this only fills blanks.
    """
    if not getattr(memory, "source_agent", None):
        memory.source_agent = (
            _clean(agent, _AGENT_MAX) or current_agent(default_agent)
        )
    if not getattr(memory, "source_session", None):
        resolved = _clean(session, _SESSION_MAX) or current_session()
        if resolved:
            memory.source_session = resolved


def stamp_from_mcp(memory, server, *, default_agent: str = "mcp") -> None:
    """``stamp`` for an MCP tool call, preferring the client's own name.

    ``MEMEE_AGENT`` still wins when set (an operator labelling a fleet
    beats the client's self-report), then the MCP ``clientInfo.name``,
    then ``mcp``.
    """
    client_name, client_session = mcp_client_info(server)
    agent = (
        bridge_header(server, "x-memee-agent") or current_agent("")
        or client_name or default_agent
    )
    stamp(memory, agent=agent, session=client_session or current_session())


# ── Read-side actor (search / briefing telemetry) ─────────────────────
#
# ``current_agent()`` only knows the environment, so every read done through
# the MCP server (Claude Code, Codex, the claude.ai connector, local agents)
# was filed as ``cli`` in ``search_events`` and ``memee adoption`` could not
# say who reads what. ``resolve_actor`` is the single resolver the telemetry
# writers use.
#
# Order: ``MEMEE_AGENT`` (operator label, as in ``stamp_from_mcp``) →
# an ambient label set by the surface (hooks) → the MCP client's own
# ``clientInfo.name`` when a request is in flight → the default (``cli``).

HOOK_AGENT = "claude-code-hook"

_ambient_actor = contextvars.ContextVar("memee_ambient_actor", default=None)


def set_ambient_actor(agent: str, session: str = ""):
    """Label every read in this context as ``agent`` (e.g. a hook process).

    Returns the ContextVar token so a caller can ``reset`` it.
    """
    return _ambient_actor.set((_clean(agent, _AGENT_MAX), _clean(session, _SESSION_MAX)))


def clear_ambient_actor(token=None) -> None:
    try:
        if token is not None:
            _ambient_actor.reset(token)
        else:
            _ambient_actor.set(None)
    except Exception:
        pass


def is_hook_payload(payload) -> bool:
    """True when a stdin payload looks like a harness hook event.

    Claude Code hands every hook ``{"session_id", "transcript_path", "cwd",
    "hook_event_name", ...}``; a human at a terminal has no such payload.
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("hook_event_name"):
        return True
    return bool(payload.get("session_id") and payload.get("transcript_path"))


def _mcp_http_session(server) -> str:
    """The streamable-HTTP ``mcp-session-id`` of the in-flight request, or ``""``.

    stdio has no transport session id (one process is one session), and a
    per-request id is useless as a conversation key, so this stays empty there.
    """
    try:
        ctx = server.get_context()
        request = getattr(getattr(ctx, "request_context", None), "request", None)
        headers = getattr(request, "headers", None)
        if headers is None:
            return ""
        return _clean(headers.get("mcp-session-id", ""), _SESSION_MAX)
    except Exception:
        return ""


def _mcp_server_if_loaded():
    import sys

    mod = sys.modules.get("memee.mcp_server")
    return getattr(mod, "mcp", None) if mod is not None else None


#: Actor of one request a long-lived server runs *on behalf of* another
#: process (the local hook endpoint): it wins over the server's own
#: environment, which describes the server, not the hook that called it.
_request_actor = contextvars.ContextVar("memee_request_actor", default=None)


def set_request_actor(agent: str, session: str = ""):
    """Label reads in this context as ``agent``/``session``, over env vars.

    Returns the ContextVar token for :func:`clear_request_actor`.
    """
    return _request_actor.set((_clean(agent, _AGENT_MAX), _clean(session, _SESSION_MAX)))


def clear_request_actor(token=None) -> None:
    try:
        if token is not None:
            _request_actor.reset(token)
        else:
            _request_actor.set(None)
    except Exception:
        pass


def resolve_actor(default: str = "cli") -> tuple[str, str]:
    """``(agent, session_id)`` for a read happening right now. Never raises."""
    try:
        req = _request_actor.get()
    except Exception:
        req = None
    if req and req[0]:
        return req[0], req[1]
    env_agent = current_agent("")
    env_session = current_session()
    try:
        ambient = _ambient_actor.get()
    except Exception:
        ambient = None
    amb_agent, amb_session = ambient if ambient else ("", "")

    mcp_agent = mcp_conversation = ""
    if not (env_agent or amb_agent):
        server = _mcp_server_if_loaded()
        if server is not None:
            try:
                mcp_agent = (
                    bridge_header(server, "x-memee-agent")
                    or mcp_client_info(server)[0]
                )
                if mcp_agent:
                    mcp_conversation = mcp_session(server)
            except Exception:
                mcp_agent = mcp_conversation = ""

    agent = env_agent or amb_agent or mcp_agent or default
    session = mcp_conversation or env_session or amb_session
    return agent, session
