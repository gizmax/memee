"""REST API v1 — the Inbox: review what Memee captured, then today's question.

Memee now captures conversations without the model's help (``memee sync
claude-ai``, the historical importers, the transcript miner). Everything
those paths write lands in the STAGING pen — quality-gated, but invisible
to every read surface until a human commits it. The Inbox is that human
step, and the reason to open the desktop app every morning:

* ``GET  /inbox``                 what is waiting (this brain, newest first)
* ``POST /inbox/{id}/keep``       optional edits, then into circulation
* ``POST /inbox/{id}/drop``       hard delete, revisions included
* ``POST /inbox/keep-all``        the whole visible pen, this brain only
* ``POST /inbox/drop-all``        likewise
* ``GET  /inbox/sources``         per-source status: configured / last run / staged
* ``GET  /interview/next``        today's one question (or ``null``)
* ``POST /interview/answer``      answer it (or skip / snooze)

Keep and drop deliberately mirror ``memee stage commit`` / ``memee stage
drop`` step for step — same status flip, same ``stage_commit`` revision,
same ``promote_staged`` / ``delete`` audit events — so "how did this get
into circulation" has one answer whichever door was used.

Auth follows the rest of the write surface: GET open on loopback, every
POST behind ``Authorization: Bearer <MEMEE_TOKEN>`` (see ``api_v1_write``).
The realm rule is the same as ``/memories``: personal rows are withheld
unless ``include_personal=true`` — and the bulk verbs honour the same flag,
so "Keep all" never promotes a row the list did not show.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from memee.api.routes.api_v1 import _clamp_read_limit, _iso, get_db
from memee.api.routes.api_v1_write import (
    AUDIT_CLIENT,
    _provenance,
    require_write_auth,
)
from memee.storage.models import Memory

logger = logging.getLogger("memee.api.inbox")

router = APIRouter(tags=["inbox"])

#: The capture sources the Inbox reports on, in display order. ``claude-ai``
#: is the live sync (a sibling command keeps a cursor file next to the DB);
#: the other two are the historical importers.
SOURCES: tuple[str, ...] = ("claude-ai", "claude-code", "claude-export")

#: Cursor file ``memee sync claude-ai`` maintains: ``{last_run, last_error, cursor}``.
CLAUDE_AI_CURSOR_FILE = "sync-claude-ai.json"

_VALID_REALMS = frozenset({"professional", "personal", "project"})


# ── request bodies ──


class KeepIn(BaseModel):
    """Optional edits applied before a staged memory goes live."""

    title: str | None = Field(default=None, description="new title (≥10 chars)")
    content: str | None = Field(default=None, description="new body (≥15 chars)")
    realm: str | None = Field(default=None, description="professional|personal|project")
    tags: list[str] | None = Field(default=None, description="replaces the tag list")


class AnswerIn(BaseModel):
    """An answer to today's question. ``action`` defaults to answering;
    ``skip`` never asks this again, ``snooze`` asks again in a week."""

    id: str = Field(description="the question id from GET /interview/next")
    answer: str = Field(default="", description="free text, or one of the options")
    action: str = Field(default="answer", description="answer|skip|snooze")


# ── helpers ──


def _staged_query(session: Session):
    """Staged rows in the active brain — the write-side view of the pen."""
    from memee.storage.brains import active_brain
    from memee.storage.staging import staged_memories

    return active_brain(staged_memories(session.query(Memory)))


def _visible_staged(session: Session, include_personal: bool):
    """The pen as the Inbox shows it: brain-scoped, realm-filtered."""
    from memee.engine.realm_filter import sharing_filters

    q = _staged_query(session)
    for clause in sharing_filters(
        session, include_personal=include_personal, max_sensitivity=None
    ):
        q = q.filter(clause)
    return q


def source_of(memory: Memory) -> str:
    """Which capture path wrote this row, as one of :data:`SOURCES`.

    Reads ``source_agent`` (``import:claude`` → ``claude-export``,
    ``import:claude-code`` → ``claude-code``, ``sync:claude-ai`` /
    ``claude-ai`` → ``claude-ai``) and falls back to a ``source:*`` tag.
    Anything else is returned as-is (an agent name, or ``""``) so the app can
    still label it.
    """
    candidates: list[str] = []
    agent = (memory.source_agent or "").strip().lower()
    if agent:
        candidates.append(agent)
    for tag in memory.tags or []:
        t = str(tag).strip().lower()
        if t.startswith("source:") or t.startswith("import:"):
            candidates.append(t)
    for raw in candidates:
        name = raw
        for prefix in ("source:", "import:", "sync:"):
            if name.startswith(prefix):
                name = name[len(prefix):]
        if name in ("claude", "claude-export"):
            return "claude-export"
        if name in ("claude-code", "claude_code"):
            return "claude-code"
        if name in ("claude-ai", "claude.ai", "claude_ai"):
            return "claude-ai"
        if name in SOURCES:
            return name
    return agent


def _item(m: Memory) -> dict:
    return {
        "id": m.id,
        "title": m.title,
        "content": m.content,
        "type": m.type,
        "realm": m.realm or "professional",
        "sensitivity": m.sensitivity or "internal",
        "tags": m.tags or [],
        "source_agent": m.source_agent,
        "source": source_of(m),
        "created_at": _iso(m.created_at),
    }


def _resolve_staged(session: Session, memory_id: str, verb: str) -> Memory:
    """A staged memory in the active brain by hash/prefix/UUID, or 404/409."""
    from memee.engine.citations import resolve
    from memee.storage.staging import is_staged

    memory = resolve(session, memory_id or "", include_staged=True)
    if memory is None:
        raise HTTPException(
            status_code=404, detail=f"No unique memory matches '{memory_id}'."
        )
    if not is_staged(memory):
        raise HTTPException(
            status_code=409,
            detail=(
                f"'{memory_id}' is already in circulation — nothing to {verb}. "
                "Use /memories/{id} for live memories."
            ),
        )
    return memory


def _apply_edits(session: Session, memory: Memory, body: KeepIn) -> bool:
    """Apply the optional edits in place. Returns True if the body changed.

    Title/content assignments are picked up by the revision listener on
    flush (``change_kind=edit``); a realm change must pass the brain's write
    policy exactly as a fresh record would.
    """
    from memee import plugins
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.revisions import CHANGE_EDIT, revision_context

    changed = False
    if body.title is not None:
        title = body.title.strip()
        if len(title) < 10:
            raise HTTPException(status_code=422, detail="Title needs at least 10 characters.")
        if title != memory.title:
            memory.title = title
            changed = True
    if body.content is not None:
        content = body.content.strip()
        if len(content) < 15:
            raise HTTPException(status_code=422, detail="Content needs at least 15 characters.")
        if content != memory.content:
            memory.content = content
            changed = True
    if body.realm is not None:
        realm = body.realm.strip().lower()
        if realm not in _VALID_REALMS:
            raise HTTPException(
                status_code=422,
                detail=f"realm must be one of {sorted(_VALID_REALMS)}.",
            )
        if realm != (memory.realm or "professional"):
            memory.realm = realm
            allowed, reason = plugins.check_write_allowed(memory, session)
            if not allowed:
                session.rollback()
                raise HTTPException(status_code=422, detail=reason or "realm not allowed")
    if body.tags is not None:
        tags = [str(t).strip() for t in body.tags if str(t).strip()]
        if tags != list(memory.tags or []):
            memory.tags = tags
            sync_memory_tags(session, memory)

    if changed:
        with revision_context(CHANGE_EDIT):
            session.flush()
    return changed


def _promote(session: Session, targets: list[Memory], *, agent: str, actor_session: str) -> None:
    """The ``memee stage commit`` sequence: status flip, ``stage_commit``
    revision, ``promote_staged`` audit — per memory, one transaction."""
    from memee.storage.audit import ACTION_PROMOTE_STAGED, log_event
    from memee.storage.revisions import (
        CHANGE_STAGE_COMMIT,
        record_revision,
        revision_context,
    )
    from memee.storage.staging import STATUS_ACTIVE

    with revision_context(CHANGE_STAGE_COMMIT):
        for memory in targets:
            memory.status = STATUS_ACTIVE
            record_revision(session, memory, CHANGE_STAGE_COMMIT)
            log_event(
                session,
                ACTION_PROMOTE_STAGED,
                memory,
                actor_agent=agent,
                actor_session=actor_session,
                client=AUDIT_CLIENT,
            )
        session.commit()


def _drop(session: Session, memory: Memory, *, agent: str, actor_session: str) -> dict:
    """The ``memee stage drop`` sequence: tombstone first (the hash can only
    be taken while the body exists), then the hard delete."""
    from memee.engine.lifecycle import purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event

    log_event(
        session,
        ACTION_DELETE,
        memory_id=memory.id,
        before_hash=content_hash(memory.content),
        actor_agent=agent or memory.source_agent or "",
        actor_session=actor_session,
        client=AUDIT_CLIENT,
        commit=True,
    )
    return purge_memory(session, memory)


# ── routes: the pen ──


@router.get("/inbox")
def list_inbox(
    include_personal: bool = False,
    limit: int = 200,
    session: Session = Depends(get_db),
):
    """Everything waiting in the pen for this brain, newest first.

    ``count`` is the full visible total; ``items`` is capped by ``limit``.
    Personal rows are withheld unless ``include_personal=true`` — the same
    F1 default every other read surface applies.
    """
    q = _visible_staged(session, include_personal)
    count = q.count()
    rows = (
        q.order_by(Memory.created_at.desc())
        .limit(_clamp_read_limit(limit, default=200, maxv=500))
        .all()
    )
    return {"items": [_item(m) for m in rows], "count": int(count or 0)}


@router.get("/inbox/sources")
def inbox_sources(
    include_personal: bool = False,
    session: Session = Depends(get_db),
):
    """Per-source status for the Inbox's footer.

    * ``claude-ai`` — read from the sync cursor next to the DB (missing file →
      not configured; unreadable file → configured, with the error).
    * ``claude-code`` — configured when the transcript folder exists.
    * ``claude-export`` — configured once an export has been imported.

    ``last_run`` for the importers is the newest row they wrote to this brain;
    ``staged`` counts what each source has waiting (visible rows only).
    """
    staged: dict[str, int] = {name: 0 for name in SOURCES}
    for m in _visible_staged(session, include_personal).all():
        src = source_of(m)
        if src in staged:
            staged[src] += 1

    out = []
    for name in SOURCES:
        row: dict[str, Any] = {
            "name": name,
            "configured": False,
            "last_run": None,
            "last_error": None,
            "staged": staged[name],
        }
        try:
            if name == "claude-ai":
                row.update(_claude_ai_status())
            elif name == "claude-code":
                row["configured"] = (Path.home() / ".claude" / "projects").is_dir()
                row["last_run"] = _last_import(session, "import:claude-code")
            else:
                last = _last_import(session, "import:claude")
                row["configured"] = last is not None
                row["last_run"] = last
        except Exception as exc:  # noqa: BLE001 — a status probe never fails the page
            logger.debug("inbox source probe %s failed: %s", name, exc)
        out.append(row)
    return {"sources": out}


def _db_dir() -> Path:
    from memee.config import get_settings

    raw = (os.environ.get("MEMEE_DB_PATH") or "").strip()
    return Path(raw).expanduser().parent if raw else Path(get_settings().db_path).parent


def _claude_ai_status() -> dict:
    path = _db_dir() / CLAUDE_AI_CURSOR_FILE
    if not path.is_file():
        return {"configured": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("cursor file is not a JSON object")
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "last_error": f"cursor file unreadable: {exc}"}
    last_run = data.get("last_run")
    if isinstance(last_run, datetime):
        last_run = last_run.isoformat()
    last_error = data.get("last_error")
    return {
        "configured": True,
        "last_run": str(last_run) if last_run else None,
        "last_error": str(last_error) if last_error else None,
    }


def _last_import(session: Session, agent: str) -> str | None:
    """Newest ``created_at`` of anything ``agent`` wrote into this brain
    (staged or live) — the importer's last run, as the DB remembers it."""
    from sqlalchemy import func

    from memee.storage.brains import active_brain

    value = (
        active_brain(session.query(func.max(Memory.created_at)))
        .filter(Memory.source_agent == agent)
        .scalar()
    )
    return _iso(value)


@router.post("/inbox/keep-all")
def keep_all(
    include_personal: bool = Query(default=False),
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Promote every visible staged row in the active brain."""
    agent_label, session_label = _provenance(agent, x_memee_session)
    targets = _visible_staged(session, include_personal).all()
    if targets:
        _promote(session, targets, agent=agent_label, actor_session=session_label)
    return {"status": "kept", "count": len(targets), "ids": [m.id for m in targets]}


@router.post("/inbox/drop-all")
def drop_all(
    include_personal: bool = Query(default=False),
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Hard-delete every visible staged row in the active brain."""
    agent_label, session_label = _provenance(agent, x_memee_session)
    targets = _visible_staged(session, include_personal).all()
    ids = [m.id for m in targets]
    for memory in targets:
        _drop(session, memory, agent=agent_label, actor_session=session_label)
    return {"status": "dropped", "count": len(ids), "ids": ids}


@router.post("/inbox/{memory_id}/keep")
def keep_one(
    memory_id: str,
    body: KeepIn | None = None,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Apply the optional edits, then move the memory into circulation."""
    from memee.storage.audit import ACTION_EDIT, content_hash, log_event

    agent_label, session_label = _provenance(agent, x_memee_session)
    memory = _resolve_staged(session, memory_id, "keep")
    before = content_hash(memory.content)

    edited = _apply_edits(session, memory, body or KeepIn())
    if edited:
        log_event(
            session,
            ACTION_EDIT,
            memory,
            before_hash=before,
            actor_agent=agent_label,
            actor_session=session_label,
            client=AUDIT_CLIENT,
        )
    _promote(session, [memory], agent=agent_label, actor_session=session_label)
    return {"status": "kept", "edited": edited, "memory": _item(memory)}


@router.post("/inbox/{memory_id}/drop")
def drop_one(
    memory_id: str,
    agent: str = Depends(require_write_auth),
    x_memee_session: str | None = Header(default=None),
    session: Session = Depends(get_db),
):
    """Delete a staged memory outright — body, history and all."""
    agent_label, session_label = _provenance(agent, x_memee_session)
    memory = _resolve_staged(session, memory_id, "drop")
    resolved_id = memory.id
    removed = _drop(session, memory, agent=agent_label, actor_session=session_label)
    return {"status": "dropped", "memory_id": resolved_id, "removed": removed}


# ── routes: today's question ──


def _question_payload(session: Session, q: dict | None) -> dict | None:
    """``engine.interview``'s dict → the app's stable shape. New question
    kinds plug in here without an app change: ``options`` carries whatever
    the kind offers, ``memory`` the row it is about (if this brain may see it)."""
    if not q:
        return None
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    memory = None
    ref = q.get("memory_ref")
    if ref:
        row = (
            active_brain(active_memories(session.query(Memory)))
            .filter(Memory.id == ref)
            .first()
        )
        if row is not None:
            memory = {"id": row.id, "title": row.title}

    options = list(q.get("options") or [])
    if q.get("kind") == "still_true":
        # Human labels for the app's buttons; the engine's yes/no parser
        # understands both phrases verbatim (it reports ["yes", "no"] itself).
        options = ["Still true", "No longer"]

    return {
        "id": q["key"],
        "key": q["key"],
        "kind": q.get("kind") or "",
        "text": q.get("question") or "",
        "hint": q.get("hint") or "",
        "memory": memory,
        "options": options,
    }


@router.get("/interview/next")
def interview_next(session: Session = Depends(get_db)):
    """Today's one question, or ``{"question": null}``.

    Same contract as ``memee interview``: at most one a day, an open question
    is shown again at no cost, nothing is invented to fill the slot.
    """
    from memee.engine import interview

    try:
        q = interview.next_question(session)
    except Exception as exc:  # noqa: BLE001 — a question is never worth a 500
        logger.debug("interview next failed: %s", exc)
        q = None
    return {"question": _question_payload(session, q)}


@router.post("/interview/answer")
def interview_answer(
    body: AnswerIn,
    agent: str = Depends(require_write_auth),
    session: Session = Depends(get_db),
):
    """Answer (or skip / snooze) today's question. The engine's verdict is
    the ``status``: recorded / merged / settled / confirmed / invalidated /
    skipped / snoozed, or rejected / ambiguous when the question stays open."""
    from memee.engine import interview

    action = (body.action or "answer").strip().lower()
    if action == "skip":
        verdict = interview.skip(session, body.id)
    elif action in ("snooze", "later"):
        verdict = interview.snooze(session, body.id)
    elif action == "answer":
        verdict = interview.answer(session, body.id, body.answer)
    else:
        raise HTTPException(status_code=422, detail="action must be answer, skip or snooze.")

    if verdict.get("status") == "unknown":
        raise HTTPException(status_code=404, detail=f"No open question matches '{body.id}'.")

    out: dict[str, Any] = {"status": verdict.get("status", "")}
    for key in ("key", "issues", "state", "memory_id"):
        if key in verdict:
            out[key] = verdict[key]
    until = verdict.get("until")
    if until is not None:
        out["until"] = until.isoformat() if hasattr(until, "isoformat") else str(until)
    return out
