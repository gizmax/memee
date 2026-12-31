"""Body history for memories — captured centrally, not at the callsites.

A memory's text changes through half a dozen doors: ``memee record``
merging a near-duplicate, the dream loop's semantic merge, the Memory
Tool adapter's ``str_replace`` / ``insert`` / ``rename`` (which assign
``Memory.content`` directly), ``memee stage commit``, and whatever the
next write path turns out to be. Instrumenting each of them was the
obvious design and the wrong one: the guarantee "every edit is
recoverable" is only worth something if it holds for the door nobody
remembered to instrument.

So the snapshot lives on ``Session.before_flush``. Anything that puts a
``Memory`` in ``session.new`` gets ``rev 0`` (``change_kind="create"``)
with the values it was created with; anything that leaves a ``Memory``
in ``session.dirty`` with a changed ``title`` / ``content`` / ``summary``
gets a row holding the values it is *replacing*. No callsite imports
this module to make that happen.

Coexisting with ``storage.concurrency``
---------------------------------------

``concurrency`` already owns a class-level ``before_flush`` listener: it
issues ``BEGIN IMMEDIATE`` so a flushing session takes SQLite's write
lock up front instead of trying to upgrade a read snapshot into one
(``SQLITE_BUSY_SNAPSHOT`` is unretryable — see that module's docstring).
That hook bails out the moment the raw connection is already inside a
transaction, because it cannot tell a read snapshot it must not break
from a write lock it already took.

This module's hook *reads* (a ``MAX(rev)`` lookup) and sometimes
*deletes* (retention). Both emit SQL, which starts a transaction. If our
listener ran first, ``concurrency``'s would find ``in_transaction`` set,
skip the upgrade, and every concurrent write would be back to relying on
snapshot upgrades — a real regression in a system whose whole premise is
many clients on one SQLite file, and one that no test of *this* feature
would ever catch.

Ordering is therefore load-bearing, and it is enforced rather than
assumed: :func:`install` calls ``concurrency._install_session_hooks()``
before registering ours, so ``concurrency``'s listener is always first in
the dispatch chain no matter which module is imported first. SQLAlchemy
fires ``before_flush`` listeners in registration order, so after that
call the sequence is fixed: BEGIN IMMEDIATE → snapshot → the flush
itself. The two hooks are otherwise independent — ``concurrency`` never
inspects the session's contents beyond "is there pending work", and this
one never touches the connection state.

Ids for pending rows
--------------------

``Memory.id`` is a Python-side column default, evaluated during the
INSERT — so at ``before_flush`` time a brand-new memory has ``id is
None`` and there is nothing for the revision's foreign key to point at.
Rather than deferring creates to ``after_flush`` (where new ORM objects
are no longer picked up and we would have to hand-write Core inserts),
we assign the uuid ourselves. The value is identical to what the default
would have produced; it just exists a few microseconds earlier.

Retention
---------

``MEMEE_MAX_REVISIONS`` (default 20) rows per memory. The oldest are
dropped first, so ``rev`` numbers stay monotonic but not dense — order
by ``rev``, never assume ``rev == index``. Set to 0 to keep everything.

Kill switch: ``MEMEE_REVISIONS=0`` disables the listener entirely for a
process (bulk imports, benchmarks) without uninstalling anything.
"""

from __future__ import annotations

import difflib
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from sqlalchemy import delete as sa_delete, event, func, inspect as sa_inspect, select
from sqlalchemy.orm import Session

logger = logging.getLogger("memee.storage.revisions")

# Columns whose change is worth a revision. Everything else about a
# memory (confidence, maturity, counters, tags) is either derived,
# already versioned elsewhere, or churns on every retrieval — snapshotting
# the body on a confidence bump would turn the table into a write-amplifier.
TRACKED_FIELDS = ("title", "content", "summary")

CHANGE_CREATE = "create"
CHANGE_EDIT = "edit"
CHANGE_MERGE = "merge"
CHANGE_SPLIT = "split"
CHANGE_STAGE_COMMIT = "stage_commit"

DEFAULT_MAX_REVISIONS = 20

# Set by ``revision_context`` so a write path can label *why* the body
# changed without threading an argument through the ORM. A ContextVar
# (not a module global) so concurrent async MCP handlers don't steal each
# other's label.
_KIND: ContextVar[str] = ContextVar("memee_revision_kind", default="")
_ACTOR: ContextVar[str] = ContextVar("memee_revision_actor", default="")


# ── configuration ───────────────────────────────────────────────────────

def max_revisions() -> int:
    """Retention cap per memory. 0 (or negative) means "keep everything"."""
    try:
        return int(os.environ.get("MEMEE_MAX_REVISIONS", DEFAULT_MAX_REVISIONS))
    except ValueError:
        return DEFAULT_MAX_REVISIONS


def _enabled() -> bool:
    return os.environ.get("MEMEE_REVISIONS", "1") not in ("0", "off", "false")


@contextmanager
def revision_context(kind: str = "", actor: str = "") -> Iterator[None]:
    """Label the revisions written inside this block.

    ``with revision_context("merge"):`` around a dedup merge makes the
    resulting row say ``merge`` instead of the default ``edit``. Nested
    contexts stack the way ContextVars do — the innermost wins, and the
    previous value is restored on exit even if the block raises.
    """
    kind_token = _KIND.set(kind) if kind else None
    actor_token = _ACTOR.set(actor) if actor else None
    try:
        yield
    finally:
        if kind_token is not None:
            _KIND.reset(kind_token)
        if actor_token is not None:
            _ACTOR.reset(actor_token)


# ── snapshot internals ──────────────────────────────────────────────────

def _actor_for(memory) -> str:
    """explicit context → ``MEMEE_AGENT`` → the row's source_agent → unknown.

    Same ladder ``storage.audit`` walks, deliberately: "who edited this"
    and "who is in the audit row for this edit" must never disagree.
    """
    from memee.provenance import current_agent

    for candidate in (
        _ACTOR.get(""),
        current_agent(""),
        getattr(memory, "source_agent", "") or "",
    ):
        cleaned = str(candidate or "").strip()
        if cleaned:
            return cleaned[:255]
    return "unknown"


_MISSING = object()


def _previous_values(session: Session, memory) -> tuple[bool, dict[str, Any]]:
    """``(body_changed, values_being_replaced)`` for a dirty Memory.

    Two steps, and the order is the whole design:

    1. ``state.committed_state`` names the attributes this unit of work
       has touched. Checking it first means a confidence bump — by far
       the most common Memory update, one per retrieval — costs zero
       extra SQL and returns immediately.

    2. Only then do we read the persisted row. Attribute *history* would
       be cheaper still, but it is unreliable here: SQLAlchemy does not
       load an old value before overwriting a column unless the attribute
       is configured with ``active_history``, so assigning to an expired
       instance (``commit()`` expires everything; ``merge_duplicate`` and
       the dream loop both write to freshly-committed rows) leaves
       ``history.deleted`` empty and the snapshot would silently store
       ``None``. The pre-flush SELECT always sees exactly what is about
       to be overwritten.

    Unchanged fields are carried through from that same row, so a
    revision is a complete state rather than a sparse diff — which is
    what makes ``memee diff <hash> 0`` meaningful.
    """
    state = sa_inspect(memory)
    touched = [key for key in TRACKED_FIELDS if key in state.committed_state]
    if not touched:
        return False, {}

    from memee.storage.models import Memory

    row = session.execute(
        select(Memory.title, Memory.content, Memory.summary).where(
            Memory.id == memory.id
        )
    ).first()
    if row is None:
        # Not persisted yet (a create that some other listener moved out
        # of session.new). Nothing to preserve.
        return False, {}

    persisted: dict[str, Any] = {
        "title": row[0],
        "content": row[1],
        "summary": row[2],
    }
    changed = False
    for key in touched:
        current = state.dict.get(key, _MISSING)
        if current is not _MISSING and current != persisted[key]:
            changed = True
            break
    return changed, persisted


def _next_rev(session: Session, memory_id: str) -> int:
    row = session.execute(
        select(func.max(_model().rev)).where(_model().memory_id == memory_id)
    ).scalar()
    return 0 if row is None else int(row) + 1


def _model():
    from memee.storage.models import MemoryRevision

    return MemoryRevision


def _prune(session: Session, memory_id: str) -> None:
    """Drop the oldest revisions so ``max_revisions`` survives this insert."""
    cap = max_revisions()
    if cap <= 0:
        return
    MemoryRevision = _model()
    ids = (
        session.execute(
            select(MemoryRevision.id)
            .where(MemoryRevision.memory_id == memory_id)
            .order_by(MemoryRevision.rev.asc())
        )
        .scalars()
        .all()
    )
    # +1 for the row we are about to add.
    overflow = len(ids) + 1 - cap
    if overflow > 0:
        session.execute(
            sa_delete(MemoryRevision).where(MemoryRevision.id.in_(ids[:overflow]))
        )


def _add_revision(
    session: Session,
    memory,
    values: dict[str, Any],
    kind: str,
    rev: int | None = None,
) -> None:
    MemoryRevision = _model()
    memory_id = memory.id
    if rev is None:
        rev = _next_rev(session, memory_id)
    if rev > 0:
        _prune(session, memory_id)
    title = values.get("title")
    session.add(
        MemoryRevision(
            memory_id=memory_id,
            rev=rev,
            title=(title or "")[:500] or None,
            content=values.get("content"),
            summary=values.get("summary"),
            changed_by=_actor_for(memory),
            change_kind=(kind or CHANGE_EDIT)[:40],
        )
    )


def _before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    """Snapshot every Memory body this flush is about to write or replace."""
    if not _enabled():
        return
    from memee.storage.models import Memory, new_id

    kind_override = _KIND.get("")

    try:
        created = [o for o in session.new if isinstance(o, Memory)]
        edited = [o for o in session.dirty if isinstance(o, Memory)]
    except Exception:  # pragma: no cover — defensive
        return
    if not created and not edited:
        return

    for memory in created:
        try:
            # See the module docstring: the uuid default has not fired
            # yet, so there is no FK target unless we mint one now.
            if not getattr(memory, "id", None):
                memory.id = new_id()
            _add_revision(
                session,
                memory,
                {
                    "title": memory.title,
                    "content": memory.content,
                    "summary": memory.summary,
                },
                kind_override or CHANGE_CREATE,
                rev=0,
            )
        except Exception as exc:  # noqa: BLE001 — history must not fail a write
            logger.debug("revision snapshot (create) skipped: %s", exc)

    for memory in edited:
        try:
            changed, values = _previous_values(session, memory)
            if not changed:
                continue
            _add_revision(session, memory, values, kind_override or CHANGE_EDIT)
        except Exception as exc:  # noqa: BLE001
            logger.debug("revision snapshot (edit) skipped: %s", exc)


def record_revision(session: Session, memory, kind: str) -> None:
    """Snapshot a memory's *current* body under an explicit ``change_kind``.

    The listener covers changes to the body itself. Some state transitions
    matter to the history without touching a single character of text —
    ``memee stage commit`` is the motivating one: the memory becomes
    visible to the whole organisation and nothing about its wording
    changes. Those get an explicit row here so ``memee history`` shows
    *when it went live*, not just when it was last reworded.
    """
    if not _enabled():
        return
    try:
        _add_revision(
            session,
            memory,
            {
                "title": memory.title,
                "content": memory.content,
                "summary": memory.summary,
            },
            kind,
        )
    except Exception as exc:  # noqa: BLE001 — history must not fail a write
        logger.debug("explicit revision skipped: %s", exc)


_installed = False


def install() -> None:
    """Register the class-level snapshot listener exactly once.

    Ordering matters — see the module docstring. ``concurrency``'s
    ``BEGIN IMMEDIATE`` hook is installed first so it stays ahead of ours
    in the dispatch chain regardless of import order.
    """
    global _installed
    if _installed:
        return
    from memee.storage import concurrency

    concurrency._install_session_hooks()
    event.listen(Session, "before_flush", _before_flush)
    _installed = True


# ── read helpers (CLI surface) ──────────────────────────────────────────

def history(session: Session, memory_id: str) -> list:
    """Revisions for one memory, oldest first."""
    MemoryRevision = _model()
    return (
        session.query(MemoryRevision)
        .filter(MemoryRevision.memory_id == memory_id)
        .order_by(MemoryRevision.rev.asc())
        .all()
    )


def get_revision(session: Session, memory_id: str, rev: int | None = None):
    """One revision by number, or the newest when ``rev`` is None."""
    MemoryRevision = _model()
    q = session.query(MemoryRevision).filter(
        MemoryRevision.memory_id == memory_id
    )
    if rev is None:
        return q.order_by(MemoryRevision.rev.desc()).first()
    return q.filter(MemoryRevision.rev == rev).first()


def diff_stat(old: str | None, new: str | None) -> tuple[int, int]:
    """``(added_lines, removed_lines)`` between two bodies."""
    old_lines = (old or "").splitlines()
    new_lines = (new or "").splitlines()
    added = removed = 0
    for line in difflib.ndiff(old_lines, new_lines):
        if line.startswith("+ "):
            added += 1
        elif line.startswith("- "):
            removed += 1
    return added, removed


def unified_diff(
    old: str | None,
    new: str | None,
    from_label: str = "rev",
    to_label: str = "current",
) -> str:
    """Unified diff between two memory bodies. Empty string when equal."""
    old_lines = (old or "").splitlines(keepends=True)
    new_lines = (new or "").splitlines(keepends=True)
    if old_lines and not old_lines[-1].endswith("\n"):
        old_lines[-1] += "\n"
    if new_lines and not new_lines[-1].endswith("\n"):
        new_lines[-1] += "\n"
    return "".join(
        difflib.unified_diff(
            old_lines, new_lines, fromfile=from_label, tofile=to_label
        )
    )
