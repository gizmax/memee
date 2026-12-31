"""search_events (session_id, created_at) index

Revision ID: d4e5f6a7b8c9
Revises: c9d8e7f6a5b4
Create Date: 2026-11-14 00:00:00.000000

The per-prompt hook asks "which bullets did this session already see in the
last 30 minutes?" (``engine.brief_trim.seen_refs``) on every prompt. Without
an index on ``session_id`` SQLite walked ``ix_search_events_ranker`` — every
briefing row ever written — to answer it.

Additive and idempotent: ``init_db``'s bootstrap (``_bootstrap_r10_indexes``)
creates the same index with ``IF NOT EXISTS`` on legacy DBs, so the guard
below lets a DB that went through either path converge.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, Sequence[str], None] = "c9d8e7f6a5b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_search_events_session_created"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = {ix["name"] for ix in inspector.get_indexes("search_events")}
    if _INDEX not in existing:
        op.create_index(_INDEX, "search_events", ["session_id", "created_at"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = {ix["name"] for ix in inspector.get_indexes("search_events")}
    if _INDEX in existing:
        op.drop_index(_INDEX, table_name="search_events")
