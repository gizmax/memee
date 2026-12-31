"""behavioural evidence ledger: behavioral_evidence

Revision ID: c9d8e7f6a5b4
Revises: c2d3e4f5a6b7
Create Date: 2026-10-22 00:00:00.000000

Fractional, behaviour-derived evidence (a memory used in a corroborated
session; a memory shown in a session that ended in a fix commit or a user
correction). One row per piece, so the guards (once per memory per project per
day, daily weight cap, implicit-vs-explicit cap, promotion breadth) are
queryable instead of re-derived.

Additive and idempotent — the CREATE guards on inspector state, so a DB that
already went through ``init_db``'s ``create_all`` converges without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9d8e7f6a5b4"
down_revision: Union[str, Sequence[str], None] = "c2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "behavioral_evidence"):
        return

    op.create_table(
        "behavioral_evidence",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "memory_id",
            sa.String(length=36),
            sa.ForeignKey("memories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("polarity", sa.String(length=10), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("weight", sa.Float(), nullable=False),
        sa.Column("project_key", sa.String(length=512), nullable=False),
        sa.Column("session_key", sa.String(length=255), nullable=False),
        sa.Column("model_family", sa.String(length=40), nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index(
        "ix_behavioral_evidence_memory", "behavioral_evidence", ["memory_id"]
    )
    op.create_index("ix_behavioral_evidence_day", "behavioral_evidence", ["day"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _table_exists(inspector, "behavioral_evidence"):
        op.drop_table("behavioral_evidence")
