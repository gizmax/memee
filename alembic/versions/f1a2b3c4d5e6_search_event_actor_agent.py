"""search_events.actor_agent — per-agent adoption telemetry

Adds a nullable ``actor_agent`` column so retrieval can be attributed to the
agent that issued it ("does Codex actually use the memory?"). Symmetric with the
init_db bootstrap in ``storage.database._bootstrap_search_event_ranker_columns``
so alembic-only and init_db-only deployments converge.

Revision ID: f1a2b3c4d5e6
Revises: e5f6a7b8c9d0
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(bind, table: str, column: str) -> bool:
    insp = sa.inspect(bind)
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, "search_events", "actor_agent"):
        op.add_column(
            "search_events",
            sa.Column("actor_agent", sa.String(length=120), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, "search_events", "actor_agent"):
        op.drop_column("search_events", "actor_agent")
