"""Brains — the one place that knows how ``brain_id`` scopes a read.

A *brain* is a namespace above Project (Wave 5.3). ``MEMEE_BRAIN`` selects
the active one; the default brain (id ``"default"``) is where a single-user
DB lives, unchanged. This module owns the predicate that scopes a query to
the active brain, mirroring ``storage.staging`` for ``status``.

Why a helper and not a global filter
------------------------------------

Same three reasons ``staging`` gives: half of Memee's hot reads are raw SQL
(BM25 / probe / embedding-corpus loaders), relationship loads would inherit
the filter, and the write/administration paths (``memee stage commit``,
purge, dedup, audit) must be able to see across brains. So: an explicit,
greppable one-liner at each read surface (``active_brain(q)`` for ORM,
``brain_sql`` for raw SQL) and no filter at all on the write side.

Default-brain transparency
--------------------------

The predicate treats a NULL ``brain_id`` as belonging to the default brain,
so a legacy row written before this column existed stays visible in the
default brain without a backfill having to run first. When the active brain
IS the default, the clause is ``brain_id = 'default' OR brain_id IS NULL``;
for any other brain it is a strict equality (a non-default brain never
inherits the un-namespaced legacy rows). Failing *open* into the default
brain is the safe direction — the worst outcome is a legacy row showing in
the default namespace, never the knowledge base vanishing.
"""

from __future__ import annotations

from sqlalchemy import or_

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    Brain,
    Memory,
    brain_slug,
    current_brain_id,
)

__all__ = [
    "DEFAULT_BRAIN_ID",
    "current_brain_id",
    "brain_clause",
    "brain_sql",
    "active_brain",
    "ensure_brain",
]


def brain_clause(brain_id: str | None = None):
    """SQLAlchemy boolean expression: this memory belongs to ``brain_id``.

    ``brain_id`` defaults to the active brain. For the default brain a NULL
    ``brain_id`` also matches (legacy rows); for any other brain the match is
    strict.
    """
    bid = brain_id or current_brain_id()
    if bid == DEFAULT_BRAIN_ID:
        return or_(Memory.brain_id == bid, Memory.brain_id.is_(None))
    return Memory.brain_id == bid


def brain_sql(brain_id: str | None = None, alias: str = "m") -> tuple[str, dict]:
    """Raw-SQL ``AND``-able predicate + bind params for the ``memories`` table.

    Returns ``(sql_fragment, params)`` where the fragment references a
    ``:brain_id`` bind. For the default brain the fragment also admits NULL.
    """
    bid = brain_id or current_brain_id()
    params = {"brain_id": bid}
    if bid == DEFAULT_BRAIN_ID:
        return (
            f"({alias}.brain_id = :brain_id OR {alias}.brain_id IS NULL)",
            params,
        )
    return (f"{alias}.brain_id = :brain_id", params)


def active_brain(query, brain_id: str | None = None):
    """Filter an ORM ``Query`` (or ``select``) to the active brain's rows."""
    return query.filter(brain_clause(brain_id))


def ensure_brain(session, name: str) -> str:
    """Idempotently create the brain named ``name`` and return its id.

    Used by ``init_db`` (to guarantee the active brain's FK target exists
    before any write) and by ``memee brain create``. Deterministic id, so a
    concurrent creator lands on the same row.
    """
    bid = brain_slug(name)
    existing = session.get(Brain, bid)
    if existing is None:
        session.add(Brain(id=bid, name=name, slug=bid))
        session.flush()
    return bid
