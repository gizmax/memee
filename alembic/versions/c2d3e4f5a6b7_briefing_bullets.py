"""briefing_bullets: per-layer ledger of what each briefing rendered

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
Create Date: 2026-10-22 00:00:00.000000

``memee adoption --layers`` needs shown-vs-used per briefing layer, and
``search_ranking_snapshots`` stores neither the layer nor the always-on
layers at all (only task-routed bullets, on purpose). This table records
every rendered bullet with its layer and token cost; the session-dedupe in
``memee brief`` also reads it.

Additive and idempotent — the CREATE guards on inspector state, so a DB that
already went through ``init_db``'s ``create_all`` converges without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "briefing_bullets" in set(inspector.get_table_names()):
        return

    op.create_table(
        "briefing_bullets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "event_id",
            sa.String(length=36),
            sa.ForeignKey("search_events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("memory_id", sa.String(length=36)),
        sa.Column("ref", sa.String(length=40)),
        sa.Column("layer", sa.String(length=12), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_briefing_bullets_event", "briefing_bullets", ["event_id"]
    )
    op.create_index(
        "ix_briefing_bullets_memory", "briefing_bullets", ["memory_id"]
    )
    op.create_index(
        "ix_briefing_bullets_layer", "briefing_bullets", ["layer"]
    )


def downgrade() -> None:
    op.drop_index("ix_briefing_bullets_layer", table_name="briefing_bullets")
    op.drop_index("ix_briefing_bullets_memory", table_name="briefing_bullets")
    op.drop_index("ix_briefing_bullets_event", table_name="briefing_bullets")
    op.drop_table("briefing_bullets")
