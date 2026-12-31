"""staging: memories.status

Revision ID: f3c082a5be14
Revises: e1a4b95c7d20
Create Date: 2026-08-29 09:05:00.000000

docs/one-memory-plan.md item 4.4. One additive column with two values:
``active`` (normal) and ``staged`` (quality-gated but deliberately
withheld from every read surface until a human commits it).

``server_default='active'`` is the important part. Every pre-existing row
must come out of this migration visible; a staging feature that hid the
knowledge base on upgrade would be the worst possible failure mode, so
the default fails open and every read predicate is written as "not
staged" rather than "equals active" (see memee/storage/staging.py).

The index is partial — ``WHERE status = 'staged'`` — because the pen
holds tens of rows, not thousands. It makes ``memee stage list`` a seek
without touching the plans of the hot active-read path.

Additive and idempotent. SQLite cannot drop a column before 3.35, so the
downgrade drops the index and leaves the column in place when the
in-place DROP COLUMN is unavailable; a stale ``status`` column is inert
for any code that predates it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3c082a5be14"
down_revision: Union[str, Sequence[str], None] = "e1a4b95c7d20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "status" not in _columns(inspector, "memories"):
        op.add_column(
            "memories",
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="active",
            ),
        )

    if not _index_exists(inspector, "memories", "ix_memories_staged"):
        op.create_index(
            "ix_memories_staged",
            "memories",
            ["status"],
            sqlite_where=sa.text("status = 'staged'"),
            postgresql_where=sa.text("status = 'staged'"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _index_exists(inspector, "memories", "ix_memories_staged"):
        op.drop_index("ix_memories_staged", table_name="memories")

    if "status" in _columns(inspector, "memories"):
        try:
            op.drop_column("memories", "status")
        except Exception:
            # SQLite < 3.35 has no DROP COLUMN. Leaving the column behind
            # is harmless — nothing older than this migration reads it —
            # and beats rebuilding the table (and its FTS triggers) just
            # to undo an additive change.
            pass
