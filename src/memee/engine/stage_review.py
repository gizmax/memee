"""Staging review — the fast loop that empties the pen.

The staging pen fills on its own (session-LLM drain, transcript miner, profile
synthesis, imports) and only a human can honestly say "yes, that is true".
``memee stage list`` + ``stage commit <hash>`` is one command per row, so in
practice nobody reviews and the pen grows. This module is the engine for a
review *loop* that costs one keystroke per row, shared by three doors:

* ``memee stage review`` — interactive terminal (``k`` keep, ``d`` drop,
  ``e`` edit, ``s`` skip, ``q`` quit);
* the MCP tools ``stage_list`` / ``stage_decide`` — so the claude.ai / mobile
  connector can review from a phone;
* the REST inbox (``api/routes/inbox.py``) already offers the same verbs over
  HTTP; it keeps its own thin route helpers and is deliberately not rewritten.

Every verb mirrors ``memee stage commit`` / ``memee stage drop`` step for step
(same status flip, same ``stage_commit`` revision, same ``promote_staged`` /
``delete`` audit events), so "how did this get into circulation" has one
answer whichever door was used. Nothing here raises for a bad id or a thin
edit: callers get a verdict dict.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from memee.storage.models import Memory

logger = logging.getLogger(__name__)

VERB_KEEP = "keep"
VERB_DROP = "drop"
VERB_EDIT = "edit"          # edit, then keep
VERBS = (VERB_KEEP, VERB_DROP, VERB_EDIT)

_MIN_TITLE = 10
_MIN_CONTENT = 15


def _pen(session: Session, include_personal: bool):
    """Staged rows of the active brain, realm-filtered like every shared read."""
    from memee.engine.realm_filter import sharing_filters
    from memee.storage.brains import active_brain
    from memee.storage.staging import staged_memories

    q = active_brain(staged_memories(session.query(Memory)))
    for clause in sharing_filters(
        session, include_personal=include_personal, max_sensitivity=None
    ):
        q = q.filter(clause)
    return q


def source_label(memory: Memory) -> str:
    """Where a staged row came from, as short human text."""
    for tag in memory.tags or []:
        t = str(tag).strip().lower()
        if t.startswith(("source:", "import:")):
            return t
    return (memory.source_agent or "").strip() or "unknown"


def describe(memory: Memory, *, max_content: int | None = None) -> dict:
    """JSON-serialisable review card for one staged memory."""
    from memee.engine.citations import short_hash

    content = memory.content or ""
    if max_content is not None and len(content) > max_content:
        content = content[: max_content - 1].rstrip() + "…"
    created: datetime | None = memory.created_at
    return {
        "id": memory.id,
        "hash": short_hash(memory.id),
        "title": memory.title,
        "content": content,
        "type": memory.type,
        "realm": memory.realm or "professional",
        "sensitivity": memory.sensitivity or "internal",
        "quality": (
            round(float(memory.quality_score), 2)
            if memory.quality_score is not None else None
        ),
        "source": source_label(memory),
        "tags": list(memory.tags or []),
        "created_at": created.isoformat() if created else None,
    }


def pending_count(session: Session, *, include_personal: bool = True) -> int:
    return int(_pen(session, include_personal).count() or 0)


def list_pen(
    session: Session,
    *,
    limit: int = 10,
    include_personal: bool = False,
    max_content: int | None = None,
) -> dict:
    """The next ``limit`` rows to review (newest first) plus pen totals.

    ``total`` counts what the caller may see; ``personal_withheld`` says how
    many more rows exist only behind ``include_personal`` — so a client that
    leaves the flag off still learns something is waiting.
    """
    q = _pen(session, include_personal)
    rows = (
        q.order_by(Memory.created_at.desc())
        .limit(max(1, min(int(limit or 10), 100)))
        .all()
    )
    total = int(q.count() or 0)
    withheld = 0
    if not include_personal:
        withheld = max(0, pending_count(session, include_personal=True) - total)
    return {
        "total": total,
        "personal_withheld": withheld,
        "items": [describe(m, max_content=max_content) for m in rows],
    }


def _resolve_staged(session: Session, memory_id: str, include_personal: bool):
    from memee.engine.citations import resolve
    from memee.storage.staging import is_staged

    memory = resolve(session, memory_id or "", include_staged=True)
    if memory is None:
        return None, {"status": "unknown", "id": memory_id,
                      "reason": "no unique memory matches"}
    if not is_staged(memory):
        return None, {"status": "not_staged", "id": memory.id,
                      "reason": "already in circulation — nothing to decide"}
    if not include_personal and (memory.realm or "") == "personal":
        return None, {"status": "unknown", "id": memory_id,
                      "reason": "personal rows need include_personal=true"}
    return memory, None


def _apply_edits(session, memory, title, content, tags) -> tuple[bool, str | None]:
    """Edit in place. Returns ``(changed, error)``; nothing is applied on error."""
    new_title = (title or "").strip() if title is not None else None
    new_content = (content or "").strip() if content is not None else None
    if new_title is not None and len(new_title) < _MIN_TITLE:
        return False, f"title needs at least {_MIN_TITLE} characters"
    if new_content is not None and len(new_content) < _MIN_CONTENT:
        return False, f"content needs at least {_MIN_CONTENT} characters"

    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.revisions import CHANGE_EDIT, revision_context

    changed = False
    if new_title is not None and new_title != memory.title:
        memory.title = new_title
        changed = True
    if new_content is not None and new_content != memory.content:
        memory.content = new_content
        changed = True
    if tags is not None:
        cleaned = [str(t).strip() for t in tags if str(t).strip()]
        if cleaned != list(memory.tags or []):
            memory.tags = cleaned
            sync_memory_tags(session, memory)
    if changed:
        with revision_context(CHANGE_EDIT):
            session.flush()
    return changed, None


def _promote(session: Session, memory: Memory, *, agent: str) -> None:
    from memee.storage.audit import ACTION_PROMOTE_STAGED, log_event
    from memee.storage.revisions import (
        CHANGE_STAGE_COMMIT,
        record_revision,
        revision_context,
    )
    from memee.storage.staging import STATUS_ACTIVE

    with revision_context(CHANGE_STAGE_COMMIT):
        memory.status = STATUS_ACTIVE
        record_revision(session, memory, CHANGE_STAGE_COMMIT)
        log_event(session, ACTION_PROMOTE_STAGED, memory, actor_agent=agent)
        session.commit()


def decide(
    session: Session,
    memory_id: str,
    verb: str,
    *,
    title: str | None = None,
    content: str | None = None,
    tags: list[str] | None = None,
    include_personal: bool = True,
    agent: str = "stage-review",
) -> dict:
    """Apply one review decision to one staged memory.

    ``keep`` promotes it; ``drop`` hard-deletes it (tombstoned in the audit
    trail); ``edit`` applies ``title`` / ``content`` / ``tags`` first and then
    keeps it. A thin edit is refused and the row stays in the pen. Returns
    ``{"status": kept|dropped|rejected|unknown|not_staged|invalid, ...}``.
    """
    verb = (verb or "").strip().lower()
    if verb in ("k", "promote", "commit", "accept", "yes"):
        verb = VERB_KEEP
    elif verb in ("d", "delete", "reject", "no"):
        verb = VERB_DROP
    elif verb == "e":
        verb = VERB_EDIT
    if verb not in VERBS:
        return {"status": "invalid", "reason": f"verb must be one of {list(VERBS)}"}

    memory, err = _resolve_staged(session, memory_id, include_personal)
    if err:
        return err
    mid = memory.id
    label = memory.title

    if verb == VERB_DROP:
        from memee.engine.lifecycle import purge_memory
        from memee.storage.audit import ACTION_DELETE, content_hash, log_event

        log_event(
            session, ACTION_DELETE,
            memory_id=mid,
            before_hash=content_hash(memory.content),
            actor_agent=agent,
            commit=True,
        )
        purge_memory(session, memory)
        return {"status": "dropped", "id": mid, "title": label}

    edited = False
    if verb == VERB_EDIT or any(v is not None for v in (title, content, tags)):
        from memee.storage.audit import ACTION_EDIT, content_hash, log_event

        before = content_hash(memory.content)
        edited, error = _apply_edits(session, memory, title, content, tags)
        if error:
            session.rollback()
            return {"status": "rejected", "id": mid, "reason": error}
        if edited:
            log_event(
                session, ACTION_EDIT, memory,
                before_hash=before, actor_agent=agent,
            )
    _promote(session, memory, agent=agent)
    return {"status": "kept", "id": mid, "title": memory.title, "edited": edited}


def format_card(item: dict, *, index: int, total: int, width: int = 100) -> str:
    """The terminal card the interactive loop prints for one row."""
    import textwrap

    q = item.get("quality")
    meta = " · ".join(
        str(p) for p in (
            item["type"], item["realm"],
            f"quality {q}" if q is not None else None,
            item["source"], (item.get("created_at") or "")[:16].replace("T", " "),
        ) if p
    )
    body = "\n".join(
        textwrap.fill(par, width=width - 4, initial_indent="    ",
                      subsequent_indent="    ")
        for par in (item.get("content") or "").splitlines() if par.strip()
    )
    tags = f"\n    tags: {', '.join(item['tags'])}" if item.get("tags") else ""
    return (
        f"\n[{index}/{total}] [mem:{item['hash']}] {item['title']}\n"
        f"    {meta}\n{body}{tags}"
    )
