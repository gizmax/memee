"""context_blobs.resolved_reason — why a handoff left the open list

2026-09-24 hygiene audit: all 272 existing context_blobs were ``open``, none
ever ``resolved`` — the router's Layer 0.6 was showing a growing pile of
stale/duplicate handoffs (e.g. five same-day "Harbor Forge: …" blobs on one
thread). Write-time auto-supersede (engine/context_store.write_context) and
the new bulk ``memee context prune`` both close blobs out programmatically
now, and need somewhere to record *why*: "superseded by [ctx:abcd1234]" or
"aged out (open >14d)". Nullable text column — NULL for every row that
predates this migration and for a plain ``memee context resolve`` with no
reason. Symmetric with the init_db bootstrap
``storage.database._bootstrap_context_resolved_reason``.

Revision ID: fcf587c9cf1f
Revises: c7e4b1a29d53
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "fcf587c9cf1f"
down_revision: Union[str, Sequence[str], None] = "c7e4b1a29d53"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(bind, table: str, column: str) -> bool:
    insp = sa.inspect(bind)
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, "context_blobs", "resolved_reason"):
        op.add_column(
            "context_blobs",
            sa.Column("resolved_reason", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, "context_blobs", "resolved_reason"):
        op.drop_column("context_blobs", "resolved_reason")
