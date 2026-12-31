"""Staging — the one place that knows what ``status`` means.

``Memory.status`` has two values: ``active`` (the normal state) and
``staged`` (recorded, quality-gated, but deliberately withheld from every
read surface until a human commits it). This module owns the predicate
that separates them.

Why a helper and not a global filter
------------------------------------

SQLAlchemy can install a process-wide ``do_orm_execute`` hook that
appends ``with_loader_criteria(Memory, status == 'active')`` to every
ORM SELECT, and that was the first design. It was rejected for three
reasons:

1. **Half of Memee's hot reads are raw SQL.** BM25 goes through
   ``memories_fts`` joined to ``memories``; the router's canon probe and
   the embedding-corpus loader issue their own SELECTs. A global ORM
   hook silently misses exactly those paths, so we would still be
   hand-writing the predicate — but now in two dialects, with no single
   place to read it from.
2. **Relationship loads would inherit the filter.** ``AntiPattern.memory``
   on a staged row would resolve to ``None`` and the caller would get an
   ``AttributeError`` far away from anything mentioning staging.
3. **The opt-outs outnumber the opt-ins on the write side.** Hash
   resolution, dedup, ``memee stage commit``, purge and the audit trail
   all need to *see* staged rows; a default-deny hook turns each of those
   into an easily-forgotten ``execution_options`` incantation.

So: an explicit, greppable one-liner at each read surface
(``active_memories(q)`` for ORM, ``ACTIVE_SQL`` for raw SQL), and no
filter at all on the write/administration paths. ``grep -rn
active_memories src/`` is the complete list of places staging is
enforced, which is the property that matters when the next read surface
gets added.

NULL handling: the predicate is written as "not staged", never as
"equals active". A row whose ``status`` is NULL (raw INSERT against a
pre-migration schema, a hand-edited DB) is treated as visible. Failing
open is correct here — a bug that hides the knowledge base is far worse
than one that shows a draft.
"""

from __future__ import annotations

from sqlalchemy import or_

from memee.storage.models import Memory

STATUS_ACTIVE = "active"
STATUS_STAGED = "staged"

#: Raw-SQL predicate, for the FTS/probe queries that never build an ORM
#: query. ``m`` is the conventional alias for ``memories`` in those
#: statements; pass a different one to :func:`active_sql`.
ACTIVE_SQL = "COALESCE(m.status, 'active') <> 'staged'"


def active_sql(alias: str = "m") -> str:
    """Raw-SQL ``AND``-able predicate for the ``memories`` table."""
    return f"COALESCE({alias}.status, 'active') <> '{STATUS_STAGED}'"


def active_clause():
    """SQLAlchemy boolean expression: this memory is not staged."""
    return or_(Memory.status.is_(None), Memory.status != STATUS_STAGED)


def active_memories(query):
    """Filter an ORM ``Query`` (or ``select``) down to non-staged rows."""
    return query.filter(active_clause())


def staged_memories(query):
    """The inverse — used by ``memee stage list`` and nothing else."""
    return query.filter(Memory.status == STATUS_STAGED)


def is_staged(memory) -> bool:
    """True iff ``memory`` is currently in the staging pen."""
    return getattr(memory, "status", STATUS_ACTIVE) == STATUS_STAGED
