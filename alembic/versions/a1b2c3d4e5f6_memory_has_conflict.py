"""memory write-time contradiction flag: memories.has_conflict

Revision ID: a1b2c3d4e5f6
Revises: f3c082a5be14
Create Date: 2026-08-29 12:00:00.000000

docs/one-memory-plan.md item 4.2 (write-time contradiction). One additive
boolean column. When the quality gate finds a new memory contradicts an
existing one at record time, it stores the memory flagged (``has_conflict =
1``) and records the counterparty as a ``contradicts`` MemoryConnection. The
denormalized flag lets the router mention the clash on the briefing bullet
without joining the edge table on the hot path.

``server_default='0'`` fails open: every pre-existing row comes out of this
migration conflict-free, and only the write path ever flips it on a real
clash.

Additive and idempotent. SQLite cannot drop a column before 3.35, so the
downgrade leaves the column in place when the in-place DROP COLUMN is
unavailable; a stale ``has_conflict`` column is inert for any code that
predates it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, Sequence[str], None] = "f3c082a5be14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "has_conflict" not in _columns(inspector, "memories"):
        op.add_column(
            "memories",
            sa.Column(
                "has_conflict",
                sa.Boolean(),
                nullable=False,
                server_default="0",
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "has_conflict" in _columns(inspector, "memories"):
        try:
            op.drop_column("memories", "has_conflict")
        except Exception:
            # SQLite < 3.35 has no DROP COLUMN. Leaving the column behind is
            # harmless — nothing older than this migration reads it — and
            # beats rebuilding the table (and its FTS triggers) just to undo
            # an additive change.
            pass
