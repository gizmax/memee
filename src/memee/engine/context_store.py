"""Context store — the work that is still in progress.

The quality gate is right to reject "todo: finish the migration", "tbd",
and meeting notes: none of that is organizational knowledge, and letting
it in is how a knowledge base turns into a scratchpad. But an
interrupted task has to hand something to the session that picks it up,
and what it has to hand over is exactly the shape the gate refuses.

So it goes somewhere else. A ``ContextBlob`` is a plain blob keyed to a
project and (optionally) an ``AgentSession``: no confidence, no
maturity, no dedup, no propagation, no gate. It is either ``open`` —
somebody should still act on this — or ``resolved``. The router surfaces
open blobs as *pointers* (title + age + id), never as content, so a
forgotten handoff costs one briefing line rather than a paragraph, and
``context_read`` / ``memee context show`` fetch the body on demand.

Nothing in here ever becomes a Memory. When work described by a blob
turns into a durable lesson, that lesson is recorded through the normal
path — through the gate — and the blob is resolved.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    AgentSession,
    ContextBlob,
    current_brain_id,
    utcnow,
)


def _brain_clause(brain_id: str | None = None):
    """This blob belongs to ``brain_id`` (the default brain also admits NULL, so
    a legacy pre-brain_id row stays visible there). Mirrors episodes/profile —
    a handoff written under one brain must not surface under another."""
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(ContextBlob.brain_id == bid, ContextBlob.brain_id.is_(None))
    return ContextBlob.brain_id == bid


# Length of the short handle in ``[ctx:abcd1234]`` pointers. Mirrors the
# 8-char citation hash in engine/citations.py so both surfaces read the
# same way; the resolver refuses an ambiguous prefix rather than guessing.
SHORT_ID_LEN = 8

STATUS_OPEN = "open"
STATUS_RESOLVED = "resolved"

# Bounded by the column widths in storage/models.py.
_MAX_TITLE = 500
_MAX_AGENT = 255

# Default age (days) after which an open blob stops being *shown* in a
# briefing (Layer 0.6) — the blob itself stays ``open`` and fully readable
# via context_read/context show. Env-tunable so a heavy-handoff workflow can
# widen or narrow the window without a code change. Also the default window
# ``memee context prune`` uses to actually resolve stale blobs.
DEFAULT_MAX_AGE_DAYS = 14
MAX_AGE_ENV = "MEMEE_CONTEXT_MAX_AGE_DAYS"

# Generic title prefixes ("TODO: …", "WIP: …") say nothing about *which*
# thread a handoff belongs to — two unrelated TODOs would otherwise look
# like the same thread and wrongly supersede each other. A prefix has to
# clear this stoplist (and a minimum length) to count as a thread key.
_GENERIC_THREAD_PREFIXES = frozenset({
    "todo", "note", "notes", "wip", "fix", "bug", "tbd", "fyi",
    "reminder", "misc", "status", "update", "next", "next steps",
})
_MIN_THREAD_PREFIX_LEN = 6


def short_id(blob_id: str) -> str:
    """Canonical short handle for a context blob id."""
    if not blob_id:
        return ""
    return blob_id.replace("-", "")[:SHORT_ID_LEN]


def ctx_token(blob_id: str) -> str:
    """Render a briefing pointer for a blob id."""
    return f"[ctx:{short_id(blob_id)}]"


def normalize_project(project: str | None) -> str:
    """Resolve a project argument to a stable key.

    Paths become absolute so ``.``, ``~/src/app`` and ``/Users/…/app``
    all land on one key; anything that is plainly a name ("PaymentsAPI")
    is kept verbatim. Empty input means "global" — a blob with no project
    shows up in every briefing.
    """
    raw = (project or "").strip()
    if not raw:
        return ""
    looks_like_path = raw.startswith(("/", "~", ".")) or "/" in raw
    try:
        candidate = Path(raw).expanduser()
        if looks_like_path or candidate.exists():
            return str(candidate.resolve())
    except (OSError, RuntimeError):
        pass
    return raw


def project_aliases(project: str | None, project_row=None) -> set[str]:
    """Every key a blob might have been filed under for this project.

    An MCP client passes a path; a human on the CLI may pass the project
    name. Both should find the same blobs, so lookups match on the union
    of the normalized path, the raw string, and the registered project's
    name and path.
    """
    aliases: set[str] = set()
    raw = (project or "").strip()
    if raw:
        aliases.add(raw)
        aliases.add(normalize_project(raw))
    if project_row is not None:
        for attr in ("path", "name"):
            value = (getattr(project_row, attr, "") or "").strip()
            if value:
                aliases.add(value)
                aliases.add(normalize_project(value))
    return {a for a in aliases if a}


def age_label(moment: datetime | None, now: datetime | None = None) -> str:
    """Compact age for a briefing pointer: ``3d``, ``4h``, ``just now``."""
    if moment is None:
        return "unknown age"
    now = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = max(0.0, (now - moment).total_seconds())
    if seconds < 90:
        return "just now"
    minutes = seconds / 60
    if minutes < 90:
        return f"{int(round(minutes))}m ago"
    hours = minutes / 60
    if hours < 36:
        return f"{int(round(hours))}h ago"
    return f"{int(round(hours / 24))}d ago"


def touch_session(
    session: Session,
    *,
    session_id: str = "",
    agent: str = "",
    client: str = "",
    project: str = "",
) -> AgentSession | None:
    """Upsert the ``AgentSession`` row for the conversation writing now.

    Returns ``None`` when no session id is known — a blob without a
    session is still a perfectly good blob, and inventing a uuid per
    write would fill the table with singletons.
    """
    sid = (session_id or "").strip()[:_MAX_AGENT]
    if not sid:
        return None

    row = session.get(AgentSession, sid)
    if row is None:
        row = AgentSession(
            id=sid,
            source_agent=(agent or "")[:_MAX_AGENT] or None,
            source_client=(client or "")[:_MAX_AGENT] or None,
            project=project or "",
            status=STATUS_OPEN,
        )
        session.add(row)
    else:
        row.last_seen_at = utcnow()
        # A session that writes again is open again — a Stop hook may
        # have closed it early while the conversation continued.
        row.status = STATUS_OPEN
        if project and not row.project:
            row.project = project
        if agent and not row.source_agent:
            row.source_agent = agent[:_MAX_AGENT]
        if client and not row.source_client:
            row.source_client = client[:_MAX_AGENT]
    return row


def _thread_prefix(title: str) -> str | None:
    """The part of a title before its first ``:``, if that's specific
    enough to identify a thread ("Harbor Forge: …", "SilentUboat beta
    visuals: …"). ``None`` when there is no colon, or the prefix is too
    short/generic to mean anything on its own.
    """
    t = (title or "").strip()
    if ":" not in t:
        return None
    prefix = t.split(":", 1)[0].strip().lower()
    if len(prefix) < _MIN_THREAD_PREFIX_LEN or prefix in _GENERIC_THREAD_PREFIXES:
        return None
    return prefix


def _same_thread(
    title_a: str, session_a: str | None, title_b: str, session_b: str | None
) -> bool:
    """Two handoffs are "the same thread" when they share a live session,
    or a specific title prefix before the first colon. Deliberately
    conservative — no fuzzy text-similarity fallback — because a false
    positive here silently resolves someone else's unrelated to-do.
    """
    if session_a and session_b and session_a == session_b:
        return True
    pa, pb = _thread_prefix(title_a), _thread_prefix(title_b)
    return bool(pa) and pa == pb


def _supersede_thread(session: Session, blob: ContextBlob) -> list[str]:
    """Resolve older open blobs that are clearly the same thread as ``blob``.

    Scoped to the same project (a thread never crosses projects) and the
    same brain. Global blobs (no project) are left alone — matching there
    would risk superseding an unrelated project's handoff. Returns the ids
    it resolved, for callers that want to report the count.
    """
    if not blob.project:
        return []

    candidates = (
        session.query(ContextBlob)
        .filter(
            _brain_clause(),
            ContextBlob.status == STATUS_OPEN,
            ContextBlob.project == blob.project,
            ContextBlob.id != blob.id,
        )
        .all()
    )

    from memee.storage.audit import ACTION_CONTEXT_SUPERSEDE, log_event

    superseded: list[str] = []
    for old in candidates:
        if not _same_thread(blob.title, blob.session_id, old.title, old.session_id):
            continue
        old.status = STATUS_RESOLVED
        old.resolved_reason = f"superseded by {ctx_token(blob.id)}"
        old.updated_at = utcnow()
        log_event(session, ACTION_CONTEXT_SUPERSEDE, memory_id=old.id)
        superseded.append(old.id)
    return superseded


def write_context(
    session: Session,
    title: str,
    content: str,
    *,
    project: str = "",
    agent: str = "",
    client: str = "",
    session_id: str = "",
    commit: bool = True,
) -> ContextBlob:
    """Park in-progress work. No gate, no dedup, no scoring.

    The only validation is that a title and a body exist — a blob with
    neither is a briefing line pointing at nothing.
    """
    from memee.redaction import redact_secrets

    # Untrusted handoff text (mined from a transcript) is redacted at write
    # time — a leaked key must never land in a blob that memee://contexts and
    # the CMAM bridge later re-export (plan #8).
    clean_title = redact_secrets((title or "").strip())
    clean_content = redact_secrets((content or "").strip())
    if not clean_title:
        raise ValueError("context needs a title")
    if not clean_content:
        raise ValueError("context needs content")

    project_key = normalize_project(project)
    agent_session = touch_session(
        session,
        session_id=session_id,
        agent=agent,
        client=client,
        project=project_key,
    )

    blob = ContextBlob(
        brain_id=current_brain_id(),
        session_id=agent_session.id if agent_session is not None else None,
        project=project_key,
        title=clean_title[:_MAX_TITLE],
        content=clean_content,
        status=STATUS_OPEN,
        source_agent=(agent or "")[:_MAX_AGENT] or None,
    )
    session.add(blob)
    session.flush()

    from memee.storage.audit import ACTION_CONTEXT_WRITE, log_event

    log_event(
        session,
        ACTION_CONTEXT_WRITE,
        actor_agent=agent,
        actor_session=session_id,
        client=client,
    )

    # Auto-supersede (plan: context store hygiene, 2026-09-24 audit): a new
    # blob for the same project/thread means the older one(s) are stale —
    # close them out now instead of letting every handoff in a thread pile
    # up as its own open pointer forever.
    _supersede_thread(session, blob)

    if commit:
        session.commit()
    return blob


def resolve_context(session: Session, id_or_prefix: str) -> ContextBlob | None:
    """Look up a blob by full id, prefix, or ``[ctx:abcd1234]`` token.

    Returns ``None`` for an unknown *or* ambiguous prefix — same contract
    as ``engine.citations.resolve``: guessing would let a handle drift to
    a different blob after the next insert.
    """
    raw = (id_or_prefix or "").strip()
    if not raw:
        return None
    if raw.startswith("[ctx:") and raw.endswith("]"):
        raw = raw[len("[ctx:") : -1]

    # Brain-scoped resolve: a handle must not resolve another brain's blob.
    direct = (
        session.query(ContextBlob)
        .filter(_brain_clause(), ContextBlob.id == raw)
        .first()
    )
    if direct is not None:
        return direct

    candidates = (
        session.query(ContextBlob)
        .filter(_brain_clause(), ContextBlob.id.like(f"{raw}%"))
        .limit(2)
        .all()
    )
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        return None

    # A short handle can cross a dash boundary in the underlying UUID —
    # compare on the dash-stripped hex, sharded on the first character.
    if len(raw) <= SHORT_ID_LEN:
        scan = (
            session.query(ContextBlob)
            .filter(_brain_clause(), ContextBlob.id.like(f"{raw[:1]}%"))
            .all()
        )
        matches = [b for b in scan if short_id(b.id).startswith(raw)]
        if len(matches) == 1:
            return matches[0]
    return None


def list_contexts(
    session: Session,
    *,
    project: str | None = None,
    project_row=None,
    status: str | None = STATUS_OPEN,
    limit: int = 50,
    include_global: bool = True,
) -> list[ContextBlob]:
    """Newest-first blobs for a project.

    ``project=None`` lists across every project. With a project, blobs
    filed globally (no project) are included by default — the same rule
    Layer 0.5 uses for a pinned policy with no tags: no scope declared
    means it applies everywhere.
    """
    q = session.query(ContextBlob).filter(_brain_clause())
    if status:
        q = q.filter(ContextBlob.status == status)

    if project is not None:
        aliases = project_aliases(project, project_row)
        if aliases:
            scope = ContextBlob.project.in_(sorted(aliases))
            if include_global:
                scope = or_(
                    scope,
                    ContextBlob.project.is_(None),
                    ContextBlob.project == "",
                )
            q = q.filter(scope)
        elif not include_global:
            return []

    return (
        q.order_by(ContextBlob.updated_at.desc(), ContextBlob.created_at.desc())
        .limit(max(1, limit))
        .all()
    )


def open_contexts(
    session: Session,
    *,
    project: str | None = None,
    project_row=None,
    limit: int = 5,
) -> list[ContextBlob]:
    """The blobs the router renders under "Open contexts"."""
    return list_contexts(
        session,
        project=project,
        project_row=project_row,
        status=STATUS_OPEN,
        limit=limit,
    )


def _age_days(moment: datetime | None, now: datetime | None = None) -> float:
    """Age of ``moment`` in days. ``inf`` for an unknown moment, so a blob
    with no timestamp is never treated as fresh by an age filter."""
    if moment is None:
        return float("inf")
    now = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (now - moment).total_seconds()) / 86400.0


def _default_max_age_days() -> float:
    try:
        return float(os.environ.get(MAX_AGE_ENV, str(DEFAULT_MAX_AGE_DAYS)))
    except ValueError:
        return float(DEFAULT_MAX_AGE_DAYS)


def dedupe_threads(blobs: list[ContextBlob]) -> list[ContextBlob]:
    """Keep only the newest blob per thread.

    ``blobs`` must already be newest-first (as ``list_contexts`` /
    ``open_contexts`` return them) — the first blob seen for a thread is
    the one kept. A thread never crosses projects (see ``_same_thread``);
    two blobs with different ``project`` never collapse into one.
    """
    kept: list[ContextBlob] = []
    for blob in blobs:
        if any(
            rep.project == blob.project
            and _same_thread(rep.title, rep.session_id, blob.title, blob.session_id)
            for rep in kept
        ):
            continue
        kept.append(blob)
    return kept


def briefing_contexts(
    session: Session,
    *,
    project: str | None = None,
    project_row=None,
    limit: int = 5,
    max_age_days: float | None = None,
) -> list[ContextBlob]:
    """Open contexts a briefing should actually show: newest per thread,
    within ``max_age_days`` (env ``MEMEE_CONTEXT_MAX_AGE_DAYS``, default
    ``DEFAULT_MAX_AGE_DAYS``).

    Purely a display filter — a blob that ages out here is still ``open``
    and fully readable via ``context_read`` / ``memee context show``;
    ``memee context prune`` is what actually resolves it. Used by the
    router's Layer 0.6; ``open_contexts`` itself is unchanged (MCP
    ``context_read``/``context_list`` still see every open blob).
    """
    if max_age_days is None:
        max_age_days = _default_max_age_days()

    # Pull a wider pool than `limit` so age/thread filtering has room to
    # work before trimming to what the briefing actually shows.
    pool = open_contexts(
        session, project=project, project_row=project_row,
        limit=max(limit * 4, 20),
    )
    if max_age_days and max_age_days > 0:
        now = datetime.now(timezone.utc)
        pool = [
            b for b in pool
            if _age_days(b.updated_at or b.created_at, now) <= max_age_days
        ]
    return dedupe_threads(pool)[:limit]


def _max_per_project() -> int:
    """``MEMEE_CONTEXT_MAX_PER_PROJECT`` (8; 0 = no limit)."""
    try:
        return max(0, int(os.environ.get("MEMEE_CONTEXT_MAX_PER_PROJECT", "8")))
    except ValueError:
        return 8


def prune_contexts(
    session: Session,
    *,
    older_than_days: float = DEFAULT_MAX_AGE_DAYS,
    project: str | None = None,
    dry_run: bool = True,
) -> dict:
    """Bulk-resolve stale and superseded open contexts.

    Two passes, in this order, over every open blob (optionally scoped to
    ``project``):

    1. **Thread consolidation** — groups blobs by project, then by thread
       (shared session or specific title prefix, see ``_same_thread``);
       every blob but the newest per thread is resolved as "superseded by
       [ctx:…]". This is the backlog case: existing data predates
       ``write_context``'s write-time auto-supersede, so this is how it
       converges.
       A project then keeps its newest ``MEMEE_CONTEXT_MAX_PER_PROJECT``
       handoffs; older ones (2+ days) are resolved the same way.
    2. **Age-out** — any open blob still standing (including a thread's
       survivor) older than ``older_than_days`` is resolved as "aged out".

    ``dry_run=True`` (the default) computes and returns the counts without
    committing — the session is rolled back, so this is safe to run
    repeatedly against a live copy. ``dry_run=False`` commits.
    """
    cutoff_days = max(0.0, older_than_days)

    q = session.query(ContextBlob).filter(
        _brain_clause(), ContextBlob.status == STATUS_OPEN
    )
    if project is not None:
        aliases = project_aliases(project)
        if not aliases:
            return {
                "scanned": 0, "superseded": 0, "aged_out": 0, "dry_run": dry_run,
            }
        q = q.filter(ContextBlob.project.in_(sorted(aliases)))

    blobs = (
        q.order_by(ContextBlob.updated_at.desc(), ContextBlob.created_at.desc())
        .all()
    )

    from memee.storage.audit import (
        ACTION_CONTEXT_AGE_OUT,
        ACTION_CONTEXT_SUPERSEDE,
        log_event,
    )

    # Pass 1: thread consolidation, grouped by project — a thread never
    # crosses projects, and blobs already arrived newest-first.
    by_project: dict[str, list[ContextBlob]] = {}
    for b in blobs:
        by_project.setdefault(b.project or "", []).append(b)

    superseded_ids: set[str] = set()
    for group in by_project.values():
        representatives: list[ContextBlob] = []
        for blob in group:
            match = next(
                (
                    rep for rep in representatives
                    if _same_thread(
                        rep.title, rep.session_id, blob.title, blob.session_id
                    )
                ),
                None,
            )
            if match is None:
                representatives.append(blob)
                continue
            blob.status = STATUS_RESOLVED
            blob.resolved_reason = f"superseded by {ctx_token(match.id)}"
            blob.updated_at = utcnow()
            log_event(session, ACTION_CONTEXT_SUPERSEDE, memory_id=blob.id)
            superseded_ids.add(blob.id)

    # Pass 1b: a project keeps its newest few handoffs. A long-running agent
    # leaves one after every step ("after build 77", "after build 85"), each
    # with its own title, and nobody goes back to the twentieth.
    keep = _max_per_project()
    if keep:
        from memee.storage.projects import normalize_name

        by_name: dict[str, list[ContextBlob]] = {}
        for b in blobs:
            if b.id not in superseded_ids and b.project:
                by_name.setdefault(
                    normalize_name(os.path.basename(b.project.rstrip("/"))), []
                ).append(b)
        for group in by_name.values():
            for blob in group[keep:]:
                if _age_days(blob.updated_at or blob.created_at) < 2:
                    continue
                blob.status = STATUS_RESOLVED
                blob.resolved_reason = f"superseded by {ctx_token(group[0].id)}"
                blob.updated_at = utcnow()
                log_event(session, ACTION_CONTEXT_SUPERSEDE, memory_id=blob.id)
                superseded_ids.add(blob.id)

    # Pass 2: age-out among survivors (blobs already resolved above are
    # skipped — no double-stamping a reason).
    aged_out_ids: set[str] = set()
    for blob in blobs:
        if blob.id in superseded_ids:
            continue
        age = _age_days(blob.updated_at or blob.created_at)
        if age > cutoff_days:
            blob.status = STATUS_RESOLVED
            blob.resolved_reason = f"aged out (open >{cutoff_days:g}d)"
            blob.updated_at = utcnow()
            log_event(session, ACTION_CONTEXT_AGE_OUT, memory_id=blob.id)
            aged_out_ids.add(blob.id)

    result = {
        "scanned": len(blobs),
        "superseded": len(superseded_ids),
        "aged_out": len(aged_out_ids),
        "dry_run": dry_run,
    }
    if dry_run:
        session.rollback()
    else:
        session.commit()
    return result


def mark_resolved(
    session: Session,
    blob: ContextBlob,
    *,
    reason: str | None = None,
    commit: bool = True,
) -> ContextBlob:
    """Close a blob out. The body is kept; only the status changes.

    Resolved blobs stay readable — a handoff that turned out to be wrong
    is worth reading later — they just stop consuming briefing budget.
    ``reason`` records *why* (e.g. "superseded by [ctx:…]", "aged out");
    left as-is (not cleared) when omitted, so a caller that only wants to
    flip the status doesn't have to know about an existing reason.
    """
    blob.status = STATUS_RESOLVED
    blob.updated_at = utcnow()
    if reason:
        blob.resolved_reason = reason

    from memee.storage.audit import ACTION_CONTEXT_RESOLVE, log_event

    log_event(session, ACTION_CONTEXT_RESOLVE)

    if commit:
        session.commit()
    return blob


def describe(blob: ContextBlob) -> dict:
    """JSON-serializable view of one blob, for MCP and ``--format json``."""
    return {
        "id": blob.id,
        "handle": ctx_token(blob.id),
        "title": blob.title,
        "content": blob.content,
        "project": blob.project or "",
        "status": blob.status,
        "resolved_reason": blob.resolved_reason or "",
        "session_id": blob.session_id or "",
        "source_agent": blob.source_agent or "",
        "age": age_label(blob.updated_at or blob.created_at),
        "created_at": blob.created_at.isoformat() if blob.created_at else None,
        "updated_at": blob.updated_at.isoformat() if blob.updated_at else None,
    }


def summarize(blob: ContextBlob) -> dict:
    """Pointer-only view: everything except the body."""
    payload = describe(blob)
    payload.pop("content", None)
    return payload
