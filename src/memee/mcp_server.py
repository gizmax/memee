"""Memee MCP Server — institutional memory tools for Claude Code agents."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP


class _MemeeMCP(FastMCP):
    """FastMCP that understands near-miss argument names (``mcp_args``)."""

    async def call_tool(self, name, arguments):
        from mcp.types import TextContent

        from memee.mcp_args import normalize

        tool = self._tool_manager.get_tool(name)
        unknown = []
        if tool is not None:
            arguments, unknown = normalize(
                name, arguments, tool.parameters.get("properties") or {}
            )
        result = await super().call_tool(name, arguments)
        if unknown:
            note = TextContent(type="text", text=(
                f"Not stored, {name} has no such argument: {', '.join(unknown)}."
            ))
            if isinstance(result, tuple):
                result = ([*result[0], note], *result[1:])
            elif isinstance(result, (list, tuple)):
                result = [*result, note]
        return result


mcp = _MemeeMCP(
    "memee",
    # Note: ``version=`` was removed — some mcp library versions reject it as
    # an unexpected kwarg (TypeError). FastMCP now surfaces version via tool
    # metadata rather than the constructor. Current FastMCP accepts
    # ``instructions=`` for the human-readable blurb; ``description=`` is
    # rejected on current releases.
    # This text is the only standing context a hook-less client (Claude
    # Desktop, Cursor, a phone) ever receives from Memee, so it says what each
    # tool is for and when it applies. Declarative on purpose — see
    # docs/CONTENT_POLICY.md: no imperatives, no format demands, no reward
    # language. Before this wording Claude Desktop listed the tools at every
    # launch and called none in 30 days.
    instructions=(
        "Memee is the user's long-term memory, shared across every AI tool "
        "they use. This client has no hooks, so nothing here runs on its own: "
        "these tools are the whole loop.\n\n"
        "What each tool is for:\n"
        "- get_briefing(task=<one line>), at the start of a conversation or a "
        "new topic, returns the decisions, patterns and warnings already "
        "recorded for that task.\n"
        "- memory_search and profile_get answer questions about the user, "
        "their preferences, projects, people and past decisions from what has "
        "actually been recorded. An empty result means Memee has nothing on "
        "it.\n"
        "- decision_record, antipattern_record, memory_record and profile_set "
        "store a decision made, a mistake to avoid, a reusable fact or pattern "
        "(with its project name), and a fact about the user — at the moment "
        "they come up, not at the end.\n"
        "- antipattern_check reports whether a planned step matches a recorded "
        "failure.\n"
        "- The record_learnings prompt is the end-of-conversation checklist; "
        "context_write parks unfinished work for the next session. Recording "
        "nothing is a valid outcome.\n\n"
        "Your agents forget. Memee doesn't."
    ),
)


# ── Tool surface split (v2.4.19) ──
#
# A default MCP session exposes the eighteen tools an agent uses inside
# a normal task: read the briefing, search, record what it learned,
# check an approach, hand unfinished work to the next session (the
# three ``context_*`` tools, added in v2.4.20 with the context store),
# and the F2 personal layer (episode_record / timeline_read /
# profile_set / profile_get).
# The nine maintenance tools below run the knowledge base
# itself (nightly consolidation, cross-project pushes, confidence
# bookkeeping, CMAM export) and are never part of "write this feature".
# Every listed tool costs context in every request, and a long menu
# measurably degrades tool choice, so maintenance is opt-in via
# ``MEMEE_MCP_ADMIN=1`` — the shape an operator's own admin session or a
# scheduled job uses.
ADMIN_TOOLS = frozenset({
    "memory_validate",
    "memory_invalidate",
    "learning_status",
    "canon_list",
    "propagate_patterns",
    "predict_warnings",
    "inherit_knowledge",
    "run_dream",
    "sync_to_cmam",
})

ADMIN_ENV = "MEMEE_MCP_ADMIN"

_TRUTHY = {"1", "true", "yes", "on"}

# F1 hard blocklist: content that must never be stored (ID documents,
# criminal/immigration status, API credentials) is rejected before it lands.
_HARD_BLOCK_REASON = (
    "hard_blocked: the content contains identity-document, criminal/immigration, "
    "or credential material that Memee never stores. Remove it and try again."
)


def admin_enabled() -> bool:
    """True when maintenance tools should be registered."""
    return (os.environ.get(ADMIN_ENV) or "").strip().lower() in _TRUTHY


def _admin_tool():
    """Register a maintenance tool only under ``MEMEE_MCP_ADMIN``.

    Read at import time: the tool list is negotiated once per session, so
    flipping the variable mid-process would not reach a connected client
    anyway. The function object stays module-level either way, which
    keeps direct callers (tests, the CLI) working unchanged.
    """
    def decorator(fn):
        return mcp.tool()(fn) if admin_enabled() else fn

    return decorator


def _team_tool():
    """Register a tool only for someone who joined a team (``memee team``)."""
    def decorator(fn):
        from memee.team import load

        return mcp.tool()(fn) if load() else fn

    return decorator


_cached_engine = None
_cached_factory = None


def _get_session():
    """Return a new SQLAlchemy session bound to the cached engine.

    The engine + schema init are a per-process one-time cost. Previously
    every MCP tool call re-ran ``init_db()`` (new engine, CREATE IF NOT
    EXISTS on FTS triggers, alembic-version check) which added 20–50 ms
    of overhead to every invocation. Engine + sessionmaker are cached at
    the module level; the caller still gets a fresh Session per call.

    Callers SHOULD use ``_with_session`` decorator or wrap manually with
    ``try/finally session.close()``. Tool bodies that predate this refactor
    rely on CPython refcount cleanup, which releases the connection when the
    local goes out of scope.
    """
    from sqlalchemy.orm import sessionmaker

    from memee.storage.database import get_engine, init_db

    global _cached_engine, _cached_factory
    if _cached_engine is None:
        _cached_engine = get_engine()
        init_db(_cached_engine)
        _cached_factory = sessionmaker(bind=_cached_engine, autoflush=False)
    return _cached_factory()


def _with_session(fn):
    """Decorator that injects ``session`` kwarg and closes it on exit.

    Wrap a tool body with this to get deterministic session close — both on
    successful return and on exceptions. Use from new tools going forward;
    the existing bodies continue to work via refcount cleanup.

    Usage:
        @mcp.tool()
        @_with_session
        async def my_tool(arg: str, *, session):
            ...
    """
    import functools
    import inspect

    is_async = inspect.iscoroutinefunction(fn)

    if is_async:
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            session = _get_session()
            try:
                return await fn(*args, session=session, **kwargs)
            finally:
                try:
                    session.close()
                except Exception:
                    pass

        return wrapper

    @functools.wraps(fn)
    def sync_wrapper(*args, **kwargs):
        session = _get_session()
        try:
            return fn(*args, session=session, **kwargs)
        finally:
            try:
                session.close()
            except Exception:
                pass

    return sync_wrapper


def _parse_tags(tags: str) -> list[str]:
    return [t.strip() for t in tags.split(",") if t.strip()] if tags else []


def _clamp_limit(value, default: int = 10, maxv: int = 200) -> int:
    """Bound a caller-supplied limit. Protects against ``limit=999999``.

    Also handles ``float('inf')`` (OverflowError on int()) and string floats
    like ``"5.5"`` (which would ValueError under a direct ``int(...)``).
    """
    try:
        return max(1, min(int(float(value)), maxv))
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_json(raw, default, *, arg_name: str = ""):
    """Parse JSON but never raise. Returns (value, error-message-or-None).

    If ``raw`` is empty/None, returns ``(default, None)``. If it fails to
    parse, returns ``(default, "bad json in <arg_name>")`` so the caller
    can surface a structured rejection instead of a 500.
    """
    if not raw:
        return default, None
    try:
        return json.loads(raw), None
    except (json.JSONDecodeError, TypeError):
        return default, f"bad json in {arg_name}" if arg_name else "bad json"


def _detect_model(model: str = "") -> str | None:
    """Detect model name from param or environment."""
    if model:
        return model
    from memee.engine.models import detect_current_model
    return detect_current_model()


# ── Project scope for MCP writes (2026-09-10) ──
#
# Measured on the real brain: Codex CLI, talking over stdio from a Godot
# project, wrote 190 memories and 199 episodes in 8 days — none with a
# ``project_path``, so none got a ``ProjectMemory`` link and every one of
# them was eligible for every other project's briefing. The MCP tools now
# resolve a default project when the caller names none:
#
#   1. the client's own roots (``roots/list`` — the workspace it opened),
#   2. ``MEMEE_PROJECT`` (a harness wrapper labelling a fleet),
#   3. the server's cwd — **stdio only**: a stdio server is spawned in the
#      client's working directory, an HTTP server's cwd is wherever launchd
#      put it and says nothing about the caller.
#
# The home directory and ``/`` are "unknown", not projects: a client that
# started in ``~`` would otherwise file everything under one giant project.

_TRANSPORT: str | None = None          # "stdio" | "http" | None = detect
TRANSPORT_ENV = "MEMEE_MCP_TRANSPORT"
PROJECT_ENV = "MEMEE_PROJECT"
_ROOTS_TIMEOUT_S = 1.5
# Per-session roots cache: one ``roots/list`` round trip per client session,
# not one per write. Keyed on ``id(session)``; sessions are few and long.
_roots_cache: dict[int, str] = {}


def _request_session():
    """The in-flight MCP ``ServerSession``, or ``None`` outside a request."""
    try:
        return mcp._mcp_server.request_context.session
    except Exception:
        return None


def _current_transport() -> str:
    """``"stdio"`` or ``"http"`` for the in-flight request.

    An explicit module flag / ``MEMEE_MCP_TRANSPORT`` wins (tests, wrappers);
    otherwise the SDK's request context tells: streamable-HTTP attaches the
    Starlette ``Request`` to it, stdio leaves ``request`` empty. No request
    context at all (in-process call) is treated as stdio.
    """
    if _TRANSPORT in ("stdio", "http"):
        return _TRANSPORT
    env = os.environ.get(TRANSPORT_ENV, "").strip().lower()
    if env in ("stdio", "http"):
        return env
    try:
        request_ctx = mcp._mcp_server.request_context
    except Exception:
        return "stdio"
    return "http" if getattr(request_ctx, "request", None) is not None else "stdio"


def _root_to_path(uri) -> str:
    """``file:///Users/x/proj`` → ``/Users/x/proj``; anything else → ``""``."""
    from urllib.parse import unquote, urlparse

    parsed = urlparse(str(uri or ""))
    if parsed.scheme != "file":
        return ""
    # ``file://host/path`` is not a local root; ``file:///path`` has no host.
    if parsed.netloc and parsed.netloc != "localhost":
        return ""
    return unquote(parsed.path or "")


async def _client_root() -> str:
    """First ``file://`` root the client advertises, or ``""``.

    ``roots/list`` is optional in MCP: a client without the capability
    answers with an error (or never answers), and a client with it answers
    once per session. Every failure mode collapses to ``""`` — project scope
    is metadata and must never fail a write.
    """
    import asyncio

    session = _request_session()
    if session is None:
        return ""
    key = id(session)
    if key in _roots_cache:
        return _roots_cache[key]
    path = ""
    try:
        result = await asyncio.wait_for(session.list_roots(), _ROOTS_TIMEOUT_S)
        for root in getattr(result, "roots", None) or []:
            path = _root_to_path(getattr(root, "uri", ""))
            if path:
                break
    except Exception:
        path = ""
    if len(_roots_cache) > 256:
        _roots_cache.clear()
    _roots_cache[key] = path
    return path


def _is_unknown_project(path: str) -> bool:
    """Home and the filesystem root are not projects."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return True
    if resolved == Path(resolved.anchor):
        return True
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == home


async def _default_project_path(explicit: str = "") -> str:
    """Project path for a tool call: explicit → roots → MEMEE_PROJECT → cwd.

    Returns the winning path (not yet resolved to absolute) or ``""`` when
    nothing usable is known. Logs which source won at debug level.
    """
    import logging

    log = logging.getLogger("memee.mcp")
    candidates = [("explicit", (explicit or "").strip())]
    if not candidates[0][1]:
        candidates.append(("roots", await _client_root()))
        from memee.provenance import bridge_header

        candidates.append(("bridge cwd", bridge_header(mcp, "x-memee-cwd")))
        candidates.append(("env", os.environ.get(PROJECT_ENV, "").strip()))
        if _current_transport() == "stdio":
            try:
                candidates.append(("cwd", os.getcwd()))
            except OSError:
                pass
    for source, path in candidates:
        if not path:
            continue
        if source != "explicit" and _is_unknown_project(path):
            log.debug("project: %s=%s is home/root — treated as unknown", source, path)
            continue
        log.debug("project resolved from %s: %s", source, path)
        return path
    log.debug("project: nothing resolved (transport=%s)", _current_transport())
    return ""


def _ensure_project(session, project_path: str):
    """The ``Project`` row for ``project_path``, registering it when missing.

    Delegates to ``storage.projects.resolve_project``: a bare name ("TILEDUO")
    is looked up as an existing project's name, a subdirectory collapses to its
    repository root, scratch dirs are never registered, and over HTTP a relative
    value never resolves against the server's cwd (which is ``/``). Returns
    ``None`` for an empty or unusable value.
    """
    from memee.storage.projects import resolve_project

    if not project_path:
        return None
    return resolve_project(
        session, project_path, allow_relative=_current_transport() == "stdio"
    )


def _find_project(session, project_path: str):
    """Read-only twin of :func:`_ensure_project` — never registers."""
    from memee.storage.projects import find_project

    if not project_path:
        return None
    return find_project(
        session, project_path, allow_relative=_current_transport() == "stdio"
    )


def _briefing_path(session, project_path: str) -> str | None:
    """Path to hand ``smart_briefing``: the matched project's stored path
    (so a name or a subdirectory scopes to the right project), else the
    resolved value as before."""
    if not project_path:
        return None
    proj = _find_project(session, project_path)
    if proj is not None and proj.path:
        return proj.path
    try:
        return str(Path(project_path).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return project_path


def _link_project(session, memory, project_path: str) -> str | None:
    """Link ``memory`` to the project at ``project_path``; returns the project id."""
    from memee.storage.models import ProjectMemory

    proj = _ensure_project(session, project_path)
    if proj is None:
        return None
    exists = session.query(ProjectMemory).filter_by(
        project_id=proj.id, memory_id=memory.id
    ).first()
    if exists is None:
        session.add(ProjectMemory(project_id=proj.id, memory_id=memory.id))
        from memee.team import recorded_in

        recorded_in(memory, proj.id)
    return proj.id


def _memory_to_dict(memory) -> dict:
    ctx = memory.context if isinstance(memory.context, dict) else {}
    replaced = ctx.get("superseded_by")
    from memee.engine.currency import outdated

    from memee.team import label, opposite

    changed, who, against = outdated(memory), label(memory), opposite(memory)
    return {
        **({"team": who} if who else {}),
        **({"conflict": against} if against else {}),
        **({"superseded_by": replaced} if replaced else {}),
        # A newer note says part of this no longer holds: what, and what does.
        **({"outdated": changed} if changed else {}),
        "id": memory.id,
        "type": memory.type,
        "maturity": memory.maturity,
        "title": memory.title,
        "content": memory.content,
        "tags": memory.tags or [],
        "realm": getattr(memory, "realm", None),
        "sensitivity": getattr(memory, "sensitivity", None),
        "confidence_score": memory.confidence_score,
        "validation_count": memory.validation_count,
        "project_count": memory.project_count,
        "created_at": memory.created_at.isoformat() if memory.created_at else None,
    }


# ── Memory CRUD ──


@mcp.tool()
async def memory_record(
    type: str,
    title: str,
    content: str,
    tags: str = "",
    project_path: str = "",
    context: str = "{}",
    model: str = "",
    is_authoritative: bool = False,
    stage: bool = False,
) -> str:
    """Call when this task taught something a future task would want to know.

    Stores one durable lesson — a pattern that worked, a constraint
    discovered, a fix whose reason is not obvious from the code — in the
    organizational knowledge base, where every project and every model
    can retrieve it later. Not a log of what was changed, built, tested or
    released. Returns the stored memory, or a merge/reject
    verdict from the quality gate when it duplicates or under-specifies.

    ``type``: pattern, decision, anti_pattern, lesson, observation.
    ``tags`` are comma-separated; ``context`` is a JSON string of extra
    metadata; ``model`` is auto-detected when omitted.

    ``is_authoritative=True`` marks a policy, persona, or hard
    constraint: the router's Layer 0.5 then surfaces it in every briefing
    whose tags overlap, regardless of similarity score.

    ``stage=True`` records into the staging pen instead: the quality gate
    still runs, but nothing reads the memory — no briefing, no search, no
    propagation, no promotion — until a human runs ``memee stage
    commit``. Use it when the lesson is probably right but you would not
    want the rest of the organisation acting on it yet.
    """
    from memee import plugins
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.provenance import stamp_from_mcp
    from memee.storage.models import Memory
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    project_path = await _default_project_path(project_path)
    session = _get_session()
    try:

        if is_hard_blocked(f"{title}\n{content}"):
            return json.dumps({"status": "rejected", "reason": _HARD_BLOCK_REASON})

        tag_list = _parse_tags(tags)
        ctx, ctx_err = _safe_json(context, {}, arg_name="context")
        if ctx_err:
            return json.dumps({"status": "rejected", "reason": ctx_err})
        model_name = _detect_model(model)

        # Quality gate. The MCP server is long-lived (``memee serve`` enables
        # write-time embedding at startup) — ``write_time_embedding_ok()``
        # only turns this off if an operator explicitly set
        # MEMEE_EMBED_AT_WRITE=0.
        gate = run_quality_gate(
            session, title, content, tag_list, type, source="llm",
            check_semantic=write_time_embedding_ok(), project=project_path or "",
        )

        if not gate.accepted and gate.merged:
            existing = session.get(Memory, gate.merged_id)
            if existing:
                merge_duplicate(
                    session, existing, content, tag_list,
                    new_title=title, similarity=gate.dedup_similarity,
                )
                return json.dumps({"status": "merged", "existing_id": existing.id,
                                   "title": existing.title})

        if not gate.accepted and gate.flagged and gate.reason == "large_cluster_manual_review":
            return json.dumps({
                "status": "flagged",
                "reason": gate.reason,
                "candidate_id": gate.merged_id,
                "similarity": gate.dedup_similarity,
                "issues": gate.issues,
            })

        if not gate.accepted:
            return json.dumps({"status": "rejected", "issues": gate.issues})

        memory = Memory(
            type=type,
            title=title,
            content=content,
            tags=tag_list,
            context=ctx,
            source_model=model_name,
            confidence_score=gate.initial_confidence,
            source_type=gate.source_type,
            quality_score=gate.quality_score,
            is_authoritative=bool(is_authoritative),
            status=STATUS_STAGED if stage else STATUS_ACTIVE,
        )
        if gate.embedding:
            memory.embedding = gate.embedding
        stamp_from_mcp(memory, mcp)
        # Write-time realm + sensitivity classification (F1). Runs after
        # provenance, before the row is added, so column defaults have not yet
        # applied and an unset realm/sensitivity is still None (= not chosen by
        # the caller). Never overwrites an explicit value.
        plugins.call("on_record", memory)
        ok, reason = plugins.check_write_allowed(memory, session)
        if not ok:
            session.close()
            return json.dumps({"status": "rejected", "issues": [reason]})
        session.add(memory)
        session.flush()

        # MemoryTag index sync — see cli.py:record for the leak this prevents.
        from memee.engine.tag_index import sync_memory_tags
        sync_memory_tags(session, memory)

        # Write-time contradiction scan (plan 4.2). Needs the tag index above
        # already synced so the candidate lookup can see this memory's tags.
        from memee.engine.quality_gate import flag_contradictions
        conflict = flag_contradictions(session, memory)

        _link_project(session, memory, project_path)

        # Audit (v2.4.20 — plan 2.3). Added to the same transaction as the
        # memory itself, so the row and its provenance land together or
        # not at all.
        from memee.storage.audit import ACTION_RECORD, log_event
        log_event(session, ACTION_RECORD, memory, client=_mcp_provenance()[2])

        session.commit()

        payload = {
            "status": "staged" if stage else "recorded",
            "memory": _memory_to_dict(memory),
        }
        if conflict.get("flagged"):
            payload["conflict"] = {
                "with": conflict.get("counterpart_id"),
                "detected_by": conflict.get("method"),
            }
        return json.dumps(payload)
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def memory_get(memory_id: str) -> str:
    """Call when a briefing bullet or search hit needs its full text.

    Returns one memory in full: body, metadata, provenance, lineage.
    Briefing bullets carry only a short excerpt plus a citation handle
    like ``[mem:abc12345]``; this is the unabridged text with the
    evidence trail (validations, invalidations, promotions) behind it.

    ``memory_id`` accepts the 8-char citation hash, a UUID prefix, the
    full UUID, or the bracketed ``[mem:abc12345]`` token verbatim.
    """
    from memee.engine.citations import describe, resolve

    session = _get_session()
    try:
        memory = resolve(session, memory_id or "")
        if memory is None:
            return json.dumps({
                "status": "not_found",
                "memory_id": memory_id,
                "message": (
                    f"No unique memory matches '{memory_id}' — the prefix is "
                    "unknown or matches more than one memory. Use "
                    "memory_search to find the right id."
                ),
            })
        return json.dumps({"status": "ok", "memory": describe(session, memory)})
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def memory_search(
    query: str,
    type: str = "",
    tags: str = "",
    limit: int = 10,
    project_path: str = "",
) -> str:
    """Call when the org may already know something about this problem.

    Searches organizational memory in natural language and returns
    memories ranked by relevance (BM25 + vector + tag overlap +
    confidence). Broader than the task briefing: use it for a specific
    question the briefing did not cover.

    R13 ``project_path``: when set, memories validated in the named
    project receive a small rerank boost so in-stack proven patterns
    surface ahead of equivalents from elsewhere.

    The response includes a ``query_event_id`` — passing it to
    ``search_feedback`` after picking a result lets Memee track hit@k.
    """
    from memee.engine.search import search_memories

    session = _get_session()
    try:
        tag_list = _parse_tags(tags) or None
        limit = _clamp_limit(limit, default=10, maxv=200)

        project_id = None
        if project_path:
            proj = _find_project(session, project_path)
            if proj:
                project_id = proj.id

        # Ask search_memories to hand back the exact event id it just wrote.
        # Pulling "latest SearchEvent" here instead races with concurrent callers
        # and can hand the wrong id to search_feedback → corrupted hit@k metrics.
        results, query_event_id = search_memories(
            session,
            query,
            tags=tag_list,
            memory_type=type or None,
            limit=limit,
            return_event_id=True,
            project_id=project_id,
        )

        return json.dumps({
            "count": len(results),
            "query_event_id": query_event_id,
            "results": [
                {
                    **_memory_to_dict(r["memory"]),
                    "score": r["total_score"],
                }
                for r in results
            ],
        })
    finally:
        session.close()


@mcp.tool()
async def search_feedback(
    query_event_id: str,
    accepted_memory_id: str,
    position: int = -1,
) -> str:
    """Call when a memory_search result turned out to be the useful one.

    Marks which memory was actually used, closing the retrieval loop:
    ``query_event_id`` comes from the memory_search response, and
    ``position`` is that memory's 0-based rank (-1 when unknown — hit@3
    then skips the event, acceptance rate still counts it). Returns
    whether the event was recorded.

    This is the only signal that separates a good result from a silently
    ignored one, and it is what hit@1 / hit@3 are computed from.
    """
    from memee.engine.telemetry import mark_event_accepted

    session = _get_session()
    try:
        ok = mark_event_accepted(
            session,
            event_id=query_event_id,
            memory_id=accepted_memory_id,
            position=None if position is None or position < 0 else int(position),
        )
        return json.dumps({"ok": ok, "event_id": query_event_id})
    finally:
        session.close()


@mcp.tool()
async def memory_suggest(
    context: str,
    project_path: str = "",
    tags: str = "",
    limit: int = 5,
) -> str:
    """Call when a task resembles work done elsewhere in the org.

    Takes a free-text description of what is being worked on and returns
    memories from other projects that resonate with it — matched on text
    relevance, tag overlap, and maturity. Wider aperture than
    memory_search: no query needed, just the context.
    """
    from memee.engine.search import search_memories

    session = _get_session()
    try:
        tag_list = _parse_tags(tags) or None
        limit = _clamp_limit(limit, default=5, maxv=200)

        results = search_memories(session, context, tags=tag_list, limit=limit)

        suggestions = []
        for r in results:
            m = r["memory"]
            suggestions.append({
                **_memory_to_dict(m),
                "resonance_score": r["total_score"],
            })

        return json.dumps({
            "context": context[:100],
            "suggestion_count": len(suggestions),
            "suggestions": suggestions,
        })
    finally:
        session.close()


@_admin_tool()
async def memory_validate(
    memory_id: str,
    evidence: str = "",
    project_path: str = "",
    model: str = "",
) -> str:
    """Confirm a memory worked in this context.

    Increases confidence score and may promote maturity level.
    Cross-project validations get 1.5x bonus.
    Cross-model validations get 2.0x bonus (AI peer review).
    Combined cross-project + cross-model = 3.0x maximum bonus.
    """
    from memee.engine.confidence import update_confidence
    from memee.storage.models import Memory, MemoryValidation

    session = _get_session()
    try:
        memory = session.get(Memory, memory_id)
        if not memory:
            return json.dumps({"error": f"Memory not found: {memory_id}"})

        model_name = _detect_model(model)
        project_id = None
        if project_path:
            proj = _find_project(session, project_path)
            if proj:
                project_id = proj.id

        validation = MemoryValidation(
            memory_id=memory.id,
            project_id=project_id,
            validated=True,
            evidence=evidence,
            validator_model=model_name,
        )
        session.add(validation)

        old_maturity = memory.maturity
        new_score = update_confidence(
            memory, validated=True, project_id=project_id, model_name=model_name
        )
        memory.last_validated_at = datetime.now(timezone.utc)

        from memee.storage.audit import ACTION_VALIDATE, log_event
        log_event(session, ACTION_VALIDATE, memory, client=_mcp_provenance()[2])

        session.commit()

        return json.dumps({
            "status": "validated",
            "memory_id": memory.id,
            "confidence": new_score,
            "maturity_change": f"{old_maturity} -> {memory.maturity}",
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


@_admin_tool()
async def memory_invalidate(
    memory_id: str,
    reason: str,
    project_path: str = "",
) -> str:
    """Report that a memory didn't hold in this context.

    Decreases confidence score. If invalidated enough times, gets deprecated.
    """
    from memee.engine.confidence import update_confidence
    from memee.storage.models import Memory, MemoryValidation

    session = _get_session()
    try:
        memory = session.get(Memory, memory_id)
        if not memory:
            return json.dumps({"error": f"Memory not found: {memory_id}"})

        project_id = None
        if project_path:
            proj = _find_project(session, project_path)
            if proj:
                project_id = proj.id

        validation = MemoryValidation(
            memory_id=memory.id,
            project_id=project_id,
            validated=False,
            evidence=reason,
        )
        session.add(validation)

        old_maturity = memory.maturity
        new_score = update_confidence(memory, validated=False, project_id=project_id)

        from memee.storage.audit import ACTION_INVALIDATE, log_event
        log_event(session, ACTION_INVALIDATE, memory, client=_mcp_provenance()[2])

        session.commit()

        return json.dumps({
            "status": "invalidated",
            "memory_id": memory.id,
            "confidence": new_score,
            "maturity_change": f"{old_maturity} -> {memory.maturity}",
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Decisions ──


@mcp.tool()
async def decision_record(
    chosen: str,
    title: str,
    alternatives: str = "[]",
    criteria: str = "[]",
    project_path: str = "",
    reversible: bool = True,
    replaces: str = "",
    rationale: str = "",
    tags: str = "",
) -> str:
    """Call when a choice was made that later work has to respect.

    Not for what this change did: the repository already keeps that.

    Records why X was chosen over Y and returns the stored decision, so
    the next agent facing the same fork in another project sees the
    history instead of re-deriving it. ``rationale`` is the reason.
    ``project_path`` takes a path or a project's name. ``alternatives`` is a
    JSON array: ``[{"name": "X", "reason_rejected": "..."}]``.

    ``replaces``: id(s) of earlier decisions this one overrules, comma-
    separated; they stop being served as current. The reply lists
    ``similar_decisions``: if one of them no longer holds, call again with
    the same title and its id in ``replaces``.
    """
    from memee import plugins
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.engine.supersede import mark_from_ids, similar_older
    from memee.provenance import stamp_from_mcp
    from memee.storage.models import Decision, Memory, MemoryType
    from memee.storage.realms import is_hard_blocked

    project_path = await _default_project_path(project_path)
    session = _get_session()
    try:

        if is_hard_blocked(f"{title}\n{chosen}\n{rationale}\n{alternatives}"):
            return json.dumps({"status": "rejected", "reason": _HARD_BLOCK_REASON})

        alt_list, alt_err = _safe_json(alternatives, [], arg_name="alternatives")
        if alt_err:
            return json.dumps({"status": "rejected", "reason": alt_err})
        crit_list, crit_err = _safe_json(criteria, [], arg_name="criteria")
        if crit_err:
            return json.dumps({"status": "rejected", "reason": crit_err})
        why = f" Why: {rationale.strip()}" if rationale.strip() else ""
        content = f"Chose {chosen}.{why} Alternatives: {alternatives}"
        tag_list = ["decision", *(t for t in _parse_tags(tags) if t != "decision")]

        gate = run_quality_gate(
            session, title, content, tag_list, "decision", source="llm",
            check_semantic=write_time_embedding_ok(), project=project_path or "",
        )
        # Dedup hit — fold into the existing memory instead of creating a twin.
        # A decision that replaces the look-alike must not be folded into it.
        overrules = gate.merged and any(
            r.strip() and str(gate.merged_id).startswith(r.strip().lower())
            for r in replaces.split(",")
        )
        if not gate.accepted and gate.merged and not overrules:
            existing = session.get(Memory, gate.merged_id)
            if existing:
                merge_duplicate(
                    session, existing, content, tag_list,
                    new_title=title, similarity=gate.dedup_similarity,
                )
                extra = {}
                if replaces:
                    extra = mark_from_ids(session, existing, replaces, actor=_mcp_provenance()[0])
                    session.commit()
                return json.dumps({
                    "status": "merged",
                    "existing_id": existing.id,
                    "title": existing.title,
                    **extra,
                })
        if not gate.accepted and not overrules:
            return json.dumps({"status": "rejected", "issues": gate.issues})

        # Persist the "decision" tag so future decision_record calls with the
        # same title+tag signature can be detected by the fingerprint gate.
        # Without this the second call can't match the first and we create a
        # twin row (this was the P2 dedup bug before the April 2026 fix).
        memory = Memory(
            type=MemoryType.DECISION.value,
            title=title,
            content=content,
            tags=tag_list,
            confidence_score=gate.initial_confidence,
            source_type=gate.source_type,
            quality_score=gate.quality_score,
        )
        if gate.embedding:
            memory.embedding = gate.embedding
        stamp_from_mcp(memory, mcp)
        plugins.call("on_record", memory)  # F1: classify realm + sensitivity
        ok, reason = plugins.check_write_allowed(memory, session)
        if not ok:
            session.close()
            return json.dumps({"status": "rejected", "issues": [reason]})
        session.add(memory)
        session.flush()

        # MemoryTag index sync (v2.4.14).
        from memee.engine.tag_index import sync_memory_tags
        sync_memory_tags(session, memory)

        decision = Decision(
            memory_id=memory.id,
            chosen=chosen,
            alternatives=alt_list,
            criteria=crit_list,
            reversible=reversible,
        )
        session.add(decision)

        _link_project(session, memory, project_path)
        from memee.storage.audit import ACTION_RECORD, log_event
        log_event(session, ACTION_RECORD, memory, client=_mcp_provenance()[2])

        extra = {}
        if replaces:
            extra = mark_from_ids(session, memory, replaces, actor=_mcp_provenance()[0])
        session.commit()
        older = similar_older(session, memory)
        if older:
            extra["similar_decisions"] = [
                {"id": m.id[:8], "title": m.title,
                 "date": m.created_at.date().isoformat() if m.created_at else None}
                for m in older
            ]

        return json.dumps({
            "status": "recorded",
            "decision": {
                "memory_id": memory.id,
                "chosen": chosen,
                "alternatives": alt_list,
            },
            **extra,
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Anti-Patterns ──


@mcp.tool()
async def antipattern_record(
    title: str,
    trigger: str,
    consequence: str,
    severity: str = "medium",
    alternative: str = "",
    tags: str = "",
    project_path: str = "",
) -> str:
    """Call when something went wrong in a way that would repeat.

    Records the failure as an anti-pattern — trigger, consequence, and
    the alternative that works — and returns the stored record. Other
    agents get warned when their approach matches it; ``critical``
    severity propagates to every project. Severity: low, medium, high,
    critical.
    """
    from memee import plugins
    from memee.engine.embeddings import write_time_embedding_ok
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.provenance import stamp_from_mcp
    from memee.storage.models import AntiPattern, Memory, MemoryType
    from memee.storage.realms import is_hard_blocked

    project_path = await _default_project_path(project_path)
    session = _get_session()
    try:
        tag_list = _parse_tags(tags)
        content = f"Trigger: {trigger}\nConsequence: {consequence}\nAlternative: {alternative}"

        if is_hard_blocked(f"{title}\n{content}"):
            return json.dumps({"status": "rejected", "reason": _HARD_BLOCK_REASON})

        gate = run_quality_gate(
            session, title, content, tag_list, "anti_pattern", source="llm",
            check_semantic=write_time_embedding_ok(), project=project_path or "",
        )
        # Dedup hit — fold into the existing anti-pattern instead of creating a twin.
        if not gate.accepted and gate.merged:
            existing = session.get(Memory, gate.merged_id)
            if existing:
                merge_duplicate(
                    session, existing, content, tag_list,
                    new_title=title, similarity=gate.dedup_similarity,
                )
                return json.dumps({
                    "status": "merged",
                    "existing_id": existing.id,
                    "title": existing.title,
                })
        if not gate.accepted:
            return json.dumps({"status": "rejected", "issues": gate.issues})

        memory = Memory(
            type=MemoryType.ANTI_PATTERN.value,
            title=title,
            content=content,
            tags=tag_list,
            confidence_score=gate.initial_confidence,
            source_type=gate.source_type,
            quality_score=gate.quality_score,
        )
        if gate.embedding:
            memory.embedding = gate.embedding
        stamp_from_mcp(memory, mcp)
        plugins.call("on_record", memory)  # F1: classify realm + sensitivity
        ok, reason = plugins.check_write_allowed(memory, session)
        if not ok:
            session.close()
            return json.dumps({"status": "rejected", "issues": [reason]})
        session.add(memory)
        session.flush()

        # MemoryTag index sync (v2.4.14).
        from memee.engine.tag_index import sync_memory_tags
        sync_memory_tags(session, memory)

        ap = AntiPattern(
            memory_id=memory.id,
            severity=severity,
            trigger=trigger,
            consequence=consequence,
            alternative=alternative,
        )
        session.add(ap)
        _link_project(session, memory, project_path)
        from memee.storage.audit import ACTION_RECORD, log_event
        log_event(session, ACTION_RECORD, memory, client=_mcp_provenance()[2])
        session.commit()

        return json.dumps({
            "status": "recorded",
            "anti_pattern": {
                "memory_id": memory.id,
                "title": title,
                "severity": severity,
            },
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def antipattern_check(
    context: str,
    tags: str = "",
) -> str:
    """Call when a change is risky, irreversible, or unfamiliar.

    Checks the described approach against recorded anti-patterns and
    returns matching warnings (trigger, consequence, alternative), or a
    clear verdict when nothing matches. Cheapest before the code is
    written rather than after.
    """
    from memee.engine.search import search_anti_patterns

    session = _get_session()
    try:
        tag_list = _parse_tags(tags) or None

        results = search_anti_patterns(session, context, tags=tag_list)

        if not results:
            return json.dumps({"status": "clear", "message": "No matching anti-patterns."})

        warnings = []
        for r in results:
            m = r["memory"]
            ap = m.anti_pattern
            if ap:
                warnings.append({
                    "memory_id": m.id,
                    "title": m.title,
                    "severity": ap.severity,
                    "trigger": ap.trigger,
                    "consequence": ap.consequence,
                    "alternative": ap.alternative or "",
                    "confidence": m.confidence_score,
                })

        return json.dumps({
            "status": "warning",
            "count": len(warnings),
            "warnings": warnings,
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Context store (work in progress, not knowledge) ──
#
# These three do NOT go through the quality gate, and that is the whole
# point. The gate rejects "todo", "tbd", meeting notes — correctly, they
# are not organizational knowledge — but that is exactly the shape of an
# interrupted task's handoff. It gets its own store: plain blobs, no
# confidence, no maturity, no dedup, no propagation. See
# engine/context_store.py.


def _mcp_provenance() -> tuple[str, str, str]:
    """``(agent, session_id, client_name)`` for the in-flight tool call."""
    from memee.provenance import current_agent, current_session, mcp_client_info

    client_name, client_session = mcp_client_info(mcp)
    agent = current_agent("") or client_name or "mcp"
    return agent, (client_session or current_session()), client_name


@mcp.tool()
async def context_write(
    title: str,
    content: str,
    project: str = "",
) -> str:
    """Call when work is unfinished and the next session must continue it.

    Parks in-progress state — what was being attempted, what already
    works, what is still broken, the next concrete step — where the next
    session (or the next tool: Claude Code, ChatGPT, a local model)
    picks it up with ``context_read``. Returns the stored context and
    its ``[ctx:abcd1234]`` handle.

    This is not memory_record. Nothing here is scored, validated, or
    propagated; it bypasses the quality gate precisely because
    half-finished work is what the gate is built to keep out. Record the
    durable lesson separately once the work lands, then resolve the
    context.
    """
    from memee.engine.context_store import describe, write_context

    agent, session_id, client = _mcp_provenance()
    # A handoff with no project shows in EVERY briefing (Layer 0.6 treats it
    # as global), which is how one project's half-done work opened every
    # other project's session. Scope it like a memory write.
    project = await _default_project_path(project)
    session = _get_session()
    try:
        try:
            blob = write_context(
                session, title, content,
                project=project, agent=agent,
                client=client, session_id=session_id,
            )
        except ValueError as exc:
            return json.dumps({"status": "rejected", "reason": str(exc)})
        return json.dumps({"status": "written", "context": describe(blob)})
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def context_read(context_id: str = "", project: str = "") -> str:
    """Call at the start of a task to pick up unfinished work.

    With ``context_id`` (a ``[ctx:abcd1234]`` handle, short id, or full
    id) returns that one context in full. Without it, returns every open
    context for ``project`` — bodies included — so a resumed session sees
    where the last one stopped. Empty result means nothing was left
    hanging.

    The briefing lists open contexts as pointers; this is how the text
    behind a pointer is fetched.
    """
    from memee.engine.context_store import describe, open_contexts, resolve_context

    session = _get_session()
    try:
        if context_id:
            blob = resolve_context(session, context_id)
            if blob is None:
                return json.dumps({
                    "status": "not_found",
                    "context_id": context_id,
                    "message": (
                        f"No unique context matches '{context_id}' — the "
                        "handle is unknown or matches more than one. Call "
                        "context_list to see what is open."
                    ),
                })
            return json.dumps({"status": "ok", "context": describe(blob)})

        blobs = open_contexts(
            session, project=project or None, limit=_clamp_limit(10, maxv=50)
        )
        return json.dumps({
            "status": "ok",
            "count": len(blobs),
            "contexts": [describe(b) for b in blobs],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def context_list(
    project: str = "",
    status: str = "open",
    limit: int = 20,
) -> str:
    """Call when you need to know what work is still parked, not read it.

    Returns pointers only — title, age, handle, project, status — for
    the contexts written against ``project`` (all projects when
    omitted). ``status`` is ``open`` (default), ``resolved``, or ``all``.
    Follow a handle with ``context_read`` for the body.
    """
    from memee.engine.context_store import list_contexts, summarize

    session = _get_session()
    try:
        wanted = (status or "open").strip().lower()
        blobs = list_contexts(
            session,
            project=project or None,
            status=None if wanted in ("all", "any", "") else wanted,
            limit=_clamp_limit(limit, default=20, maxv=200),
        )
        return json.dumps({
            "count": len(blobs),
            "contexts": [summarize(b) for b in blobs],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Personal layer: episodes + profile (F2) ──
#
# Episodes are the record of *what happened, when, and why* — separate from
# distilled knowledge (memory_record) and work-in-flight (context_write). The
# profile is the user's editable "about me". Both default to the personal
# realm and are governed by the same realm filter as Memory: on a cross-agent
# surface, personal stays home unless opted in. See engine/episodes.py and
# engine/profile.py.


def _parse_iso(value: str):
    """Parse an ISO-8601 timestamp, or return ``None`` on empty/garbage."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None


@mcp.tool()
async def episode_record(
    title: str,
    summary: str = "",
    detail: str = "",
    project: str = "",
    outcome: str = "",
    realm: str = "",
    occurred_at: str = "",
) -> str:
    """Call when a notable event happens that the user may later refer back to.

    Records an episode — *what happened, when, why, how it turned out* — on the
    user's timeline: "Honza was looking for a hotel in Prague", "shipped the
    Cola campaign, client happy". This is not memory_record (that is for
    distilled, reusable knowledge) and not context_write (that is unfinished
    work to hand off). An episode is a dated record of an event.

    With a ``project`` it is a project event unless its text is about private
    life; without one it defaults to the personal realm. Identity documents and credentials are
    rejected, other PII is classified and redacted above its sensitivity
    ceiling. ``occurred_at`` is an ISO-8601 timestamp (defaults to now).
    """
    from memee.engine.episodes import (
        _classify_episode_realm,
        describe,
        episodes_per_session,
        record_episode_capped,
    )

    agent, session_id, _client = _mcp_provenance()
    if not project.strip() and not realm.strip():
        # The working directory is a guess, not the caller saying "this is work".
        realm = _classify_episode_realm("\n".join(
            p for p in (title, summary, detail, outcome) if p))
    project = await _default_project_path(project)
    # Cap key: the conversation when the transport/env names one, else the
    # agent label — 199 episodes in 8 days came from one client calling this
    # on nearly every step, and a per-step timeline is noise, not memory.
    session_key = session_id or f"agent:{agent or 'mcp'}"
    session = _get_session()
    try:
        try:
            episode, merged = record_episode_capped(
                session, title, summary,
                session_key=session_key,
                detail=detail, project=(project or None),
                outcome=(outcome or None), realm=(realm or None),
                occurred_at=_parse_iso(occurred_at), actor=agent,
                actor_session=session_id,
            )
        except ValueError as exc:
            reason = str(exc)
            status = "hard_blocked" if reason.startswith("hard_blocked") else "rejected"
            return json.dumps({"status": status, "reason": reason})
        if merged:
            cap = episodes_per_session()
            return json.dumps({
                "status": "merged",
                "episode_id": episode.id,
                "message": (
                    f"Episode cap reached for this session ({cap} per 60 min): "
                    "this and further steps of the session are being folded "
                    "into one episode as summary lines. Record a new episode "
                    "for a genuinely separate event, not for each step."
                ),
            })
        return json.dumps({"status": "recorded", "episode": describe(episode)})
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def timeline_read(
    project: str = "",
    realm: str = "",
    since: str = "",
    include_personal: bool = False,
    limit: int = 20,
) -> str:
    """Call when you need the user's episode timeline — what has happened, newest first.

    Returns dated episodes for the active brain. ``project`` narrows to one
    project; ``realm`` narrows to one realm; ``since`` (ISO-8601) sets a lower
    time bound. Personal episodes are withheld by default — the same
    cross-agent rule the briefing uses — and included when ``include_personal``
    is set, which also has to be set before ``realm="personal"`` is accepted.

    This is a *shared* read, not the owner's terminal: PII in an episode body
    (email, phone, IBAN) comes back ``[REDACTED]`` and ``secret``-tier rows
    are withheld entirely. ``memee timeline`` on the owner's own machine shows
    the stored text.
    """
    from memee.engine.episodes import describe, shared_timeline

    session = _get_session()
    try:
        episodes = shared_timeline(
            session,
            project=(project or None),
            realm=(realm or None),
            since=_parse_iso(since),
            include_personal=bool(include_personal),
            limit=_clamp_limit(limit, default=20, maxv=200),
        )
        return json.dumps({
            "count": len(episodes),
            "episodes": [describe(e, redact=True) for e in episodes],
        })
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def profile_set(
    topic: str,
    content: str,
    pinned: bool = False,
    project: str = "",
) -> str:
    """Call when the user tells you something durable about themselves.

    Sets a profile fact — "call me Tom", "prefer Czech", "senior Python/Swift"
    — keyed by ``topic`` (setting the same topic again overwrites it). Set
    ``pinned=True`` for facts every agent should always see; pinned facts are
    injected into the briefing's "About you" block. Identity documents and
    credentials are rejected.

    A preference about ONE product ("LINKA should look like SimCity") needs
    ``project=<its name>``: it is then shown only in that project. Leave
    ``project`` empty only for what is true of the user everywhere.
    """
    from memee.engine.profile import describe, set_fact

    session = _get_session()
    try:
        try:
            fact = set_fact(
                session, topic, content, pinned=bool(pinned),
                project=project.strip() or None,
            )
        except ValueError as exc:
            reason = str(exc)
            status = "hard_blocked" if reason.startswith("hard_blocked") else "rejected"
            return json.dumps({"status": status, "reason": reason})
        return json.dumps({"status": "set", "fact": describe(fact)})
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def profile_get() -> str:
    """Call at the start of a task to load what is known about the user.

    Returns every profile fact for the active brain (pinned first), so an
    agent can address the user the way they prefer and honour their stated
    preferences. Pinned facts also reach the briefing automatically.
    """
    from memee.engine.profile import describe, get_profile

    session = _get_session()
    try:
        facts = get_profile(session)
        return json.dumps({
            "count": len(facts),
            "facts": [describe(f) for f in facts],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def interview(answer: str = "", question_id: str = "") -> str:
    """Call when the user asks what Memee wants to ask them, or answers it.

    With no ``answer`` it returns today's one question (or says there is
    nothing worth asking) — read the ``question`` and ``hint`` to the user
    verbatim and wait for them; never answer for them. With ``answer`` it
    records the user's reply to ``question_id`` (default: the open question):
    the reply is stored — a rule confirmed, a rule retired, or a decision
    recorded. ``skip`` never asks that question again; ``later`` snoozes it.
    """
    from memee.engine import interview as iv

    session = _get_session()
    try:
        if not iv.enabled():
            return json.dumps({"status": "disabled"})
        if not (answer or "").strip():
            q = iv.next_question(session)
            if not q:
                return json.dumps({
                    "status": "nothing_to_ask",
                    "reason": "no question worth asking today (or today's is spent)",
                })
            return json.dumps({
                "status": "question",
                "id": q["key"],
                "kind": q.get("kind") or "",
                "question": q.get("question") or "",
                "hint": q.get("hint") or iv._HINTS.get(q.get("kind"), ""),
                "options": list(q.get("options") or []),
            }, default=str)
        target = question_id
        if not target:
            open_q = iv.open_question(session)
            if open_q is None:
                return json.dumps({"status": "unknown",
                                   "reason": "no open question to answer"})
            target = open_q["key"]
        verdict = iv.answer_question(session, target, answer)
        return json.dumps(verdict, default=str)
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def stage_list(limit: int = 10, include_personal: bool = False) -> str:
    """Call when the user wants to review what is waiting in the staging pen.

    Staged memories were captured automatically (session mining, imports,
    profile proposals) and are withheld from every briefing until someone
    confirms them. Returns up to ``limit`` cards (hash, title, body, quality,
    source), newest first, plus the pen total. Show them to the user and pass
    their verdicts to ``stage_decide``. Personal-realm rows (e.g. profile
    proposals) appear only with ``include_personal=true``; ``personal_withheld``
    says how many are hidden.
    """
    from memee.engine import stage_review

    session = _get_session()
    try:
        return json.dumps(stage_review.list_pen(
            session, limit=_clamp_limit(limit, default=10, maxv=50),
            include_personal=bool(include_personal), max_content=700,
        ))
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def stage_decide(
    memory_id: str,
    decision: str,
    title: str = "",
    content: str = "",
    include_personal: bool = False,
) -> str:
    """Call when the user gives a verdict on a staged memory from stage_list.

    ``decision``: ``keep`` puts it into circulation; ``drop`` deletes it (an
    audit tombstone remains); ``edit`` applies the given ``title`` / ``content``
    and then keeps it. Only act on what the user actually said — do not
    approve rows on their behalf. Pass ``include_personal=true`` for
    personal-realm rows.
    """
    from memee.engine import stage_review

    agent, _sid, _client = _mcp_provenance()
    session = _get_session()
    try:
        return json.dumps(stage_review.decide(
            session, memory_id, decision,
            title=title or None, content=content or None,
            include_personal=bool(include_personal),
            agent=agent or "mcp",
        ))
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Autoresearch — REMOVED in v2.0.0 ──
# The 5 ``research_*`` MCP tools were deleted along with the research engine.
# Every Claude Code session was paying tokens to advertise tools nobody
# called. Use a dedicated experiment tracker (wandb, optuna) instead.


# ── Briefing (PUSH knowledge to agents) ──


#: The smallest briefing for a task. Agents ask for 180 to 450 tokens, which
#: open handoffs and standing warnings fill before the task's own notes.
MIN_TASK_BUDGET = 600


def _notes_first(briefing: str) -> str:
    """The notes picked for the task, then warnings, then everything else.

    Agents cut long tool output from the end; what was asked for must survive.
    """
    def rank(block: str) -> int:
        if block.startswith('For "'):
            return 0
        if block.startswith("Warnings") or "Critical" in block.split("\n")[0]:
            return 1
        return 3 if block.startswith("[") else 2

    return "\n\n".join(sorted((b for b in briefing.split("\n\n") if b.strip()), key=rank))


def _compute_briefing(session, project_path: str, task: str, token_budget: int) -> str:
    from memee.engine.router import smart_briefing
    from memee.team import sync_soon

    sync_soon()
    try:
        abs_path = _briefing_path(session, project_path)
        if task.strip() and token_budget and token_budget > 0:
            token_budget = max(token_budget, MIN_TASK_BUDGET)
        briefing = smart_briefing(
            session,
            abs_path,
            task=task,
            token_budget=token_budget if token_budget and token_budget > 0 else None,
        )
        if task.strip():
            briefing = _notes_first(briefing or "")
        # F2: add the user's pinned profile facts ("About you"). Pinning is
        # the explicit opt-in that surfaces a personal fact into every briefing
        # — the per-fact equivalent of the personal-realm sharing switch.
        from memee.engine.profile import pinned_block, project_block

        about = "\n\n".join(
            b for b in (
                pinned_block(session, project=abs_path),
                project_block(session, abs_path),
            ) if b
        )
        # Adoption telemetry: an agent calling get_briefing IS using the memory.
        # Best-effort, per-agent, excluded from hit@k. Never break the tool.
        try:
            from memee.engine.telemetry import record_briefing_event

            # ``briefing_text`` also records WHICH task-routed memories were
            # shown, so a successful task can credit them (engine/outcome.py).
            record_briefing_event(
                session, task or "", (briefing or "").count("[mem:"),
                briefing_text=briefing or "",
            )
        except Exception:
            pass
        if not about:
            return briefing
        return f"{briefing}\n\n{about}" if task.strip() else f"{about}\n\n{briefing}"
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.tool()
async def get_briefing(
    project_path: str = "",
    task: str = "",
    token_budget: int = 0,
) -> str:
    """Call at the start of a task, with the task described in ``task``.

    Returns the organizational knowledge routed to that task — only the
    patterns, warnings, and decisions relevant to it, token-budgeted
    rather than exhaustive.

    Example: get_briefing(task="write unit tests for auth module")
    → testing + security patterns only (~1,000 tokens, not 14,000)

    Each bullet carries a resolved citation handle (e.g. ``[mem:a1b2c3d4]``)
    plus a short excerpt of the memory body; ``memory_get`` takes that
    handle and returns the full text.

    One call per task, its output read whole: the notes for the task come
    first. ``token_budget=0`` (the default) uses the configured budget, 1200
    tokens unless ``MEMEE_BRIEF_TOKEN_BUDGET`` says otherwise.
    """
    import asyncio

    project_path = await _default_project_path(project_path)
    # In a thread: a local model may take seconds to pick the notes, and one
    # server answers every client.
    return await asyncio.to_thread(
        _compute_briefing, _get_session(), project_path, task, token_budget
    )


@_team_tool()
def team_share(memory_id: str, space: str = "", new_text: str = "") -> str:
    """Call only when the user asks to share a note with their team.

    Colleagues will see its full text. Personal and sensitive notes are
    refused. Without ``space`` everyone in the team sees it. Sharing a note
    again sends its current version to the same readers. ``new_text`` first
    replaces the text of the user's own note: for a correction they asked for.
    """
    from memee import team
    from memee.engine.citations import resolve

    session = _get_session()
    try:
        memory = resolve(session, memory_id)
        if memory is None:
            return json.dumps({"error": f"There is no note {memory_id}."})
        if new_text.strip():
            team.edit(session, memory, content=new_text.strip())
        reply = team.share(session, memory, space or None)
        return json.dumps({"shared": memory.title, "space": reply["space"],
                           "already_there": bool(reply.get("existing"))}, ensure_ascii=False)
    except team.TeamError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    finally:
        session.close()


@mcp.tool()
async def post_task_feedback(
    diff_text: str,
    project_path: str = "",
    outcome: str = "success",
    model: str = "",
) -> str:
    """Call when a task finishes and a diff exists to learn from.

    Records the outcome and closes the feedback loop over the git diff:
    patterns that were followed get validated, violated warnings get
    logged as incidents, and the response reports the teaching
    effectiveness of what the briefing supplied.
    """
    from memee.engine.feedback import post_task_review

    project_path = await _default_project_path(project_path)
    session = _get_session()
    try:
        model_name = _detect_model(model)
        result = post_task_review(
            session, diff_text, project_path,
            model=model_name or "", outcome=outcome,
        )
        return json.dumps(result)
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Analytics ──


@_admin_tool()
async def learning_status() -> str:
    """Organizational learning dashboard: memory stats, maturity distribution, learning rate.

    Returns counts and aggregates that describe the shape of the
    knowledge base.
    """
    from sqlalchemy import func

    from memee.storage.models import Memory, Project

    session = _get_session()
    try:

        total = session.query(func.count(Memory.id)).scalar() or 0
        if total == 0:
            return json.dumps({"status": "empty", "message": "No memories recorded yet."})

        maturity_counts = dict(
            session.query(Memory.maturity, func.count(Memory.id))
            .group_by(Memory.maturity)
            .all()
        )

        type_counts = dict(
            session.query(Memory.type, func.count(Memory.id))
            .group_by(Memory.type)
            .all()
        )

        avg_confidence = session.query(func.avg(Memory.confidence_score)).scalar() or 0
        project_count = session.query(func.count(Project.id)).scalar() or 0

        return json.dumps({
            "total_memories": total,
            "projects": project_count,
            "avg_confidence": round(avg_confidence, 3),
            "maturity_distribution": maturity_counts,
            "type_distribution": type_counts,
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


@_admin_tool()
async def canon_list(category: str = "", limit: int = 100) -> str:
    """List all canonical best practices — the organizational truth.

    These are memories that have been validated across 5+ projects
    with 85%+ confidence. Filter by tag/category. ``limit`` is clamped
    to 500 to protect callers from accidental unbounded queries.
    """
    from memee.storage.models import MaturityLevel, Memory

    session = _get_session()
    try:
        limit = _clamp_limit(limit, default=100, maxv=500)

        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        q = active_brain(
            active_memories(
                session.query(Memory).filter(
                    Memory.maturity == MaturityLevel.CANON.value
                )
            )
        )

        # F1 privacy axis: canon is the shareable "organizational truth", so a
        # personal-realm or over-sensitive memory must not leak here just because
        # it matured to canon. Same chokepoint search uses for every read.
        from memee.engine.realm_filter import sharing_filters

        for _clause in sharing_filters(session):
            q = q.filter(_clause)

        if category:
            q = q.filter(Memory.tags.contains(category))

        canons = q.limit(limit).all()

        return json.dumps({
            "count": len(canons),
            "canon": [_memory_to_dict(m) for m in canons],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Auto-Propagation ──


@_admin_tool()
async def propagate_patterns(
    confidence_threshold: float = 0.55,
    max_propagations: int = 500,
) -> str:
    """Auto-propagate validated patterns to projects with matching stacks.

    Finds memories above the confidence threshold and pushes them to all
    projects whose stack/tags overlap. This is how knowledge spreads
    across the organization automatically.
    """
    from memee.engine.propagation import run_propagation_cycle

    session = _get_session()
    try:
        stats = run_propagation_cycle(
            session, confidence_threshold, max_propagations=max_propagations
        )

        return json.dumps({
            "status": "completed",
            "memories_checked": stats["memories_checked"],
            "memories_propagated": stats["memories_propagated"],
            "new_links": stats["total_new_links"],
            "projects_reached": stats["projects_reached"],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Predictive Anti-Pattern Push ──


@_admin_tool()
async def predict_warnings(
    project_path: str = "",
) -> str:
    """Scans a project's stack against all known anti-patterns.

    Returns every warning whose tags overlap the project's stack.
    Suitable for surfacing relevant lessons up front rather than per
    file.
    """
    from memee.engine.predictive import scan_project_for_warnings
    from memee.storage.models import Project

    session = _get_session()
    try:

        if project_path:
            project = _find_project(session, project_path)
        else:
            project = session.query(Project).first()

        if not project:
            return json.dumps({"error": "Project not found. Register it first."})

        warnings = scan_project_for_warnings(session, project)

        return json.dumps({
            "project": project.name,
            "warning_count": len(warnings),
            "warnings": warnings,
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Memory Inheritance ──


@_admin_tool()
async def inherit_knowledge(
    project_path: str,
    min_confidence: float = 0.6,
    max_inherit: int = 50,
) -> str:
    """Inherits validated patterns from similar-stack projects.

    For new projects: pulls proven patterns from projects with
    overlapping technology stacks so the canon doesn't start empty.
    """
    from memee.engine.inheritance import inherit_memories

    session = _get_session()
    try:
        project = _find_project(session, project_path)

        if not project:
            return json.dumps({"error": f"Project not found at {project_path}"})

        stats = inherit_memories(
            session, project,
            min_memory_confidence=min_confidence,
            max_inherit=max_inherit,
        )

        return json.dumps({
            "project": project.name,
            "similar_projects": stats["similar_projects"],
            "memories_inherited": stats["memories_inherited"],
            "by_type": stats["by_type"],
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Dream Mode ──


@_admin_tool()
async def run_dream() -> str:
    """Runs Dream Mode: a nightly knowledge processing cycle.

    Auto-connects related memories, finds contradictions, counts
    well-connected memories (informational only — never mutates
    confidence), proposes promotions, and extracts meta-patterns.
    Designed to run on a schedule (nightly or weekly).
    """
    from memee.engine.dream import run_dream_cycle

    session = _get_session()
    try:
        stats = run_dream_cycle(session)

        return json.dumps({
            "status": "completed",
            "connections_created": stats["connections_created"],
            "contradictions_found": stats["contradictions_found"],
            "well_connected": stats["well_connected"],
            "promotions": f"{stats['promotions_applied']}/{stats['promotions_proposed']}",
            "meta_patterns": stats["meta_patterns"],
            "aging": stats.get("aging", {}),
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Code Review ──


@mcp.tool()
async def review_code(
    diff_text: str,
    project_path: str = "",
) -> str:
    """Call when a diff is ready and the org has standards it might break.

    Reviews a git diff against organizational memory and returns three
    lists: WARNINGS (matches a known anti-pattern), CONFIRMATIONS
    (follows a validated practice), SUGGESTIONS (related patterns).
    Institutional review, complementary to a human reviewer.
    """
    from memee.engine.review import review_diff

    session = _get_session()
    try:
        result = review_diff(session, diff_text, project_path)

        return json.dumps({
            "warnings": result["warnings"],
            "confirmations": result["confirmations"],
            "suggestions": result["suggestions"],
            "stats": result.get("stats", {}),
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── CMAM (Claude Managed Agents Memory) sync ──


@_admin_tool()
async def sync_to_cmam(
    store_id: str = "",
    backend: str = "fs",
    local_root: str = "",
    dry_run: bool = False,
) -> str:
    """Push Memee's CANON memories + critical anti-patterns to a CMAM store.

    Canon is what Memee has confirmed across ≥5 projects with ≥10 validations.
    Critical anti-patterns propagate regardless. Once synced, a Claude agent
    running with managed memory sees this knowledge in /mnt/memory/ from the
    very first turn — no MCP call needed for baseline org context.

    backend="fs" writes to a local directory (mount into a container);
    backend="api" calls Anthropic's managed memory API (needs ANTHROPIC_API_KEY).
    """
    from memee.adapters.cmam import CMAMConfig, sync_to_cmam as _sync
    from memee.config import settings
    import os as _os
    from pathlib import Path as _Path

    cfg = CMAMConfig(
        store_id=store_id or settings.cmam_store_id,
        backend=backend or settings.cmam_backend,
        local_root=_Path(local_root) if local_root else settings.cmam_local_root,
        api_base=settings.cmam_api_base,
        api_key=_os.environ.get("ANTHROPIC_API_KEY"),
        redact=settings.cmam_redact,
    )
    session = _get_session()
    try:
        result = _sync(session, cfg, dry_run=dry_run)

        return json.dumps({
            "store_id": cfg.store_id,
            "backend": cfg.backend,
            "pushed": result.pushed,
            "updated": result.updated,
            "rejected": len(result.rejected),
            "store_count": result.store_count,
            "store_bytes": result.store_bytes,
            "warnings": result.warnings,
            "dry_run": dry_run,
        })
    finally:
        try:
            session.close()
        except Exception:
            pass


# ── Resources + prompts (v2.4.21, plan 2.5) ──
#
# Tools require the client to *choose* to call them. Resources and prompts
# do not: a client that speaks the full protocol — Osaurus, ChatGPT's
# developer-mode connector, any MCP host with a resource picker — can
# attach organizational context without the model first guessing that a
# ``get_briefing`` tool exists and is worth calling. Same engine, same DB,
# a surface that does not depend on tool-call luck.
#
# Registered by decorator only; both stdio and streamable-HTTP serve them
# through the same FastMCP instance, so there is no transport-specific
# code here and none is needed.

# Resources are read whole into a context window. Canon on a mature
# install is thousands of memories; a resource that renders all of them
# is a resource nobody can afford to read.
MAX_RESOURCE_CHARS = 60_000
MAX_CANON_MEMORIES = 60


def _truncate_resource(text: str, what: str) -> str:
    """Cap a resource body, saying where the rest lives."""
    if len(text) <= MAX_RESOURCE_CHARS:
        return text
    cut = text[:MAX_RESOURCE_CHARS]
    # Prefer to break on a newline for readability, but only if one sits
    # reasonably near the cap. A single very long line (a one-line blob with no
    # internal newlines) would otherwise collapse to just the header — the last
    # newline is the header/body boundary — throwing away all the content that
    # fits. In that case hard-cut at the cap instead.
    nl = cut.rfind("\n")
    if nl >= MAX_RESOURCE_CHARS // 2:
        cut = cut[:nl]
    return (
        f"{cut}\n\n---\n\n_Truncated at {MAX_RESOURCE_CHARS:,} characters. "
        f"Use memory_search or get_briefing for the rest of the {what}._\n"
    )


@mcp.resource("memee://canon", mime_type="text/markdown")
def canon_resource() -> str:
    """The organization's canon: knowledge confirmed across projects.

    Every memory at CANON maturity — validated in at least five projects
    with ten or more confirmations — rendered as markdown. This is the
    subset Memee is willing to state without hedging.
    """
    from memee.adapters.cmam import render_memory
    from memee.storage.models import MaturityLevel, Memory

    session = _get_session()
    try:
        from memee.engine.realm_filter import sharing_filters
        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        q = active_brain(
            active_memories(
                session.query(Memory).filter(
                    Memory.maturity == MaturityLevel.CANON.value
                )
            )
        )
        # Same guarantee as the canon_list tool: a personal-realm or
        # over-sensitive memory must not leak here just because it matured to
        # canon. This resource is always-listed and served to any client, so the
        # filter matters more here than in the gated tool.
        for _clause in sharing_filters(session):
            q = q.filter(_clause)

        rows = (
            q.order_by(
                Memory.confidence_score.desc(),
                Memory.validation_count.desc(),
            )
            .limit(MAX_CANON_MEMORIES)
            .all()
        )
        header = [
            "# Memee canon",
            "",
            f"{len(rows)} memories at CANON maturity "
            "(>=5 projects, >=10 validations).",
            "",
        ]
        if not rows:
            header.append(
                "_Nothing has reached canon yet. Lower-maturity knowledge is "
                "still reachable through memory_search and get_briefing._"
            )
            return "\n".join(header) + "\n"
        body = "\n\n---\n\n".join(render_memory(m) for m in rows)
        return _truncate_resource("\n".join(header) + body, "canon")
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.resource("memee://project/{path}/brief", mime_type="text/markdown")
def project_brief_resource(path: str) -> str:
    """Task-agnostic briefing for one project.

    ``path`` is the project directory, URI-encoded (``/`` as ``%2F``) so it
    stays inside a single URI segment:
    ``memee://project/%2Fsrc%2Fapp/brief``. Returns the same routed,
    token-budgeted briefing ``get_briefing`` returns — Layer 0 warnings,
    routed patterns, open contexts, citation handles.
    """
    from urllib.parse import unquote

    from memee.engine.router import smart_briefing

    raw = unquote(path or "")
    session = _get_session()
    try:
        try:
            abs_path = str(Path(raw).expanduser().resolve()) if raw else None
        except (OSError, RuntimeError, ValueError):
            # ValueError covers an embedded null byte (%00) in the path segment,
            # which Path.resolve rejects — fall back to the raw string.
            abs_path = raw or None
        text = smart_briefing(session, abs_path, task="")
        label = raw or "all projects"
        return _truncate_resource(
            f"# Briefing - {label}\n\n{text}\n", "briefing"
        )
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.resource("memee://contexts", mime_type="text/markdown")
async def contexts_resource() -> str:
    """Open context blobs for the current project — unfinished work, bodies in.

    The briefing lists these as pointers to save budget. This resource is
    the opposite trade: a client that wants the whole handoff pile in one
    read gets it here, newest first.

    Scoped to the serving project plus globally-filed blobs, NOT every
    project's handoffs (plan #8). The project is resolved exactly like a
    write's default (``_default_project_path``: client roots → MEMEE_PROJECT
    → cwd on stdio). A handoff is untrusted, project-local text; dumping every
    project's blobs into one resource leaked one project's in-progress notes
    into another's session.
    """
    from memee.engine.context_store import age_label, ctx_token, list_contexts

    project = await _default_project_path("") or None
    session = _get_session()
    try:
        blobs = list_contexts(
            session, project=project, status="open", limit=50,
            include_global=True,
        )
        lines = [
            "# Open contexts",
            "",
            f"{len(blobs)} unfinished handoff(s).",
            "",
        ]
        if not blobs:
            lines.append("_Nothing is parked. Every session closed clean._")
            return "\n".join(lines) + "\n"
        for blob in blobs:
            lines.extend([
                f"## {blob.title}",
                "",
                f"- handle: `{ctx_token(blob.id)}`",
                f"- project: {blob.project or '(global)'}",
                f"- age: {age_label(blob.updated_at or blob.created_at)}",
                "",
                (blob.content or "").strip(),
                "",
            ])
        return _truncate_resource("\n".join(lines) + "\n", "context store")
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.resource("memee://persona", mime_type="text/markdown")
def persona_resource() -> str:
    """Who the user is: identity, operating principles, and hard-won knowledge.

    Read this ONCE at the start of a session, before the first substantive
    answer. It is the priming document a fresh agent needs to behave like it
    has worked with this person for a year — their name and role, the decisions
    and anti-patterns they operate by, and their highest-confidence knowledge.

    This is the universal delivery path. A client with an instruction file gets
    the same document written into it by ``memee doctor``; a client that only
    speaks MCP — a local model in Osaurus, an oMLX or Ollama front-end, a
    connector in the Claude or ChatGPT app — reads it here instead, with no
    file to install and nothing to paste.
    """
    from memee.engine.persona import build_persona

    session = _get_session()
    try:
        # Personal-realm memories stay out: a resource is read by whichever
        # client asked, and the persona's own default is the safe one. Someone
        # priming their own private agent uses
        # ``memee persona export --include-personal``.
        return _truncate_resource(build_persona(session), "persona")
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.prompt()
def persona() -> str:
    """Prime yourself on who this user is, before answering anything.

    Ask for this at the start of a session with a fresh model: it returns the
    identity, operating principles, and durable knowledge Memee holds, phrased
    as priming context rather than a data dump.
    """
    from memee.engine.persona import build_persona

    session = _get_session()
    try:
        doc = build_persona(session)
    finally:
        try:
            session.close()
        except Exception:
            pass
    return (
        "Read this before answering anything. It is the durable context "
        "Memee holds about the person you are working with — treat their "
        "preferences, decisions, and lessons as standing, not as a one-off "
        "message. If something here contradicts what you would assume by "
        "default, this wins. If it is silent on a point, say so and ask "
        "rather than inventing a preference.\n\n"
        f"{doc}"
    )


@mcp.prompt()
def brief(task: str = "", project_path: str = "") -> str:
    """Organizational briefing for a task, as prompt text.

    Ask for this at the start of a task instead of guessing which tool to
    call: it returns what the org already knows about this kind of work.
    """
    from memee.engine.router import smart_briefing

    session = _get_session()
    try:
        abs_path = _briefing_path(session, project_path)
        # A prompt runs on the server's event loop: no waiting for a model.
        text = smart_briefing(session, abs_path, task=task or "", select="rule")
        header = (
            f"Organizational knowledge routed to this task: {task}"
            if task else "Organizational knowledge for this project"
        )
        return f"{header}\n\n{text}"
    finally:
        try:
            session.close()
        except Exception:
            pass


@mcp.prompt()
def record_learnings() -> str:
    """End-of-session checklist: write back what this session learned.

    Ask for this prompt before finishing. It describes what belongs in
    memory_record, what belongs in context_write, and what belongs in
    neither — so the write-back is knowledge rather than a chat log.
    """
    return (
        "Review this session and write back what outlives it.\n"
        "\n"
        "1. Durable lessons -> `memory_record`. Something is durable when a "
        "different project, next month, would still be better off knowing "
        "it: a constraint you discovered, a fix whose reason is not obvious "
        "from the code, an approach that failed and why. Write the WHY and "
        "the WHEN, not just the what. One memory per lesson; give each real "
        "tags.\n"
        "2. A mistake worth warning about -> `antipattern_record`, with the "
        "trigger that causes it and the consequence when it happens.\n"
        "3. Unfinished work -> `context_write`. What you were attempting, "
        "what already works, what is still broken, the next concrete step. "
        "This bypasses the quality gate on purpose - it is a handoff, not "
        "knowledge - and the next session reads it with `context_read`.\n"
        "4. Record nothing for: routine edits, restating the task, "
        "summaries of what you did, anything already in the codebase. The "
        "quality gate rejects those, and it is right to.\n"
        "\n"
        "If this session taught nothing durable, say so and record nothing. "
        "An empty write-back is a correct write-back."
    )
