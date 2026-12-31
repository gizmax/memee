"""insight ack/snooze state: insight_events

Revision ID: a3c81f2e9d47
Revises: d1e2f3a4b5c6
Create Date: 2026-09-01 21:00:00.000000

``memee insight`` is derived state — recomputed from the memories on every
run — so an item vanishes by itself once its condition is gone. What it had
no way to express was "I know, stop telling me": the same contradiction was
read out every morning until somebody acted on it.

``insight_events`` is that channel. One row per ack or snooze, keyed by the
item's stable ``section:ref`` key, brain-scoped like ``context_blobs``.
``memory_id`` carries no foreign key (mirroring ``audit_events``): acking an
item and later purging the memory behind it must not fail.

Additive and idempotent — the CREATE guards on inspector state, so a DB that
already went through ``init_db``'s ``create_all`` converges without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a3c81f2e9d47"
down_revision: Union[str, Sequence[str], None] = "d1e2f3a4b5c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "insight_events"):
        return

    op.create_table(
        "insight_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "brain_id",
            sa.String(length=36),
            sa.ForeignKey("brains.id"),
            nullable=True,
        ),
        sa.Column("key", sa.String(length=500), nullable=False),
        # No FK: an ack outlives the memory it referred to (see audit_events).
        sa.Column("memory_id", sa.String(length=36)),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="shown",
        ),
        sa.Column("until", sa.DateTime()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index("ix_insight_events_key", "insight_events", ["key"])
    op.create_index("ix_insight_events_status", "insight_events", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "insight_events"):
        return
    if _index_exists(inspector, "insight_events", "ix_insight_events_status"):
        op.drop_index("ix_insight_events_status", table_name="insight_events")
    if _index_exists(inspector, "insight_events", "ix_insight_events_key"):
        op.drop_index("ix_insight_events_key", table_name="insight_events")
    op.drop_table("insight_events")
