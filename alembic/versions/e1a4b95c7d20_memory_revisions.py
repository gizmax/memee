"""memory body history: memory_revisions

Revision ID: e1a4b95c7d20
Revises: d4e90a2b16f5
Create Date: 2026-08-29 09:00:00.000000

docs/one-memory-plan.md item 4.1. The audit log proves *that* a memory's
body changed (sha256 before / after); this table is *what it said*.

``rev = 0`` is the memory as first recorded; ``rev = N`` is the state
that change N replaced. Rows are written by a class-level
``Session.before_flush`` listener (``memee.storage.revisions``), so every
write path — dedup merge, the Memory Tool adapter's direct
``Memory.content`` assignment, staging commits, whatever lands next —
is covered without touching a single callsite.

``memory_id`` is ``ON DELETE CASCADE``: ``memee forget --purge`` must
take the history with the body, or the purge is a lie. The audit
tombstone survives independently — ``audit_events.memory_id`` carries no
FK, by design.

Additive and idempotent.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1a4b95c7d20"
down_revision: Union[str, Sequence[str], None] = "d4e90a2b16f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "memory_revisions"):
        op.create_table(
            "memory_revisions",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "memory_id",
                sa.String(length=36),
                sa.ForeignKey("memories.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("rev", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=500)),
            sa.Column("content", sa.Text()),
            sa.Column("summary", sa.Text()),
            sa.Column("changed_at", sa.DateTime(), nullable=False),
            sa.Column("changed_by", sa.String(length=255)),
            sa.Column("change_kind", sa.String(length=40), nullable=False),
            sa.UniqueConstraint("memory_id", "rev", name="uq_memory_revision_rev"),
        )
        op.create_index(
            "ix_memory_revisions_memory", "memory_revisions", ["memory_id", "rev"]
        )
        op.create_index(
            "ix_memory_revisions_changed_at", "memory_revisions", ["changed_at"]
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "memory_revisions"):
        for name in (
            "ix_memory_revisions_changed_at",
            "ix_memory_revisions_memory",
        ):
            if _index_exists(inspector, "memory_revisions", name):
                op.drop_index(name, table_name="memory_revisions")
        op.drop_table("memory_revisions")
