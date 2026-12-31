"""context_blobs.brain_id — brain namespacing for handoffs

context_blobs shipped (v2.4.20) before brain namespacing reached it, so a
handoff written under one brain was visible under another (a brain can be a
different tenant on a shared DB). Adds a nullable ``brain_id`` — a NULL reads as
the default brain via ``context_store._brain_clause``, so legacy rows stay
visible there. Symmetric with the init_db bootstrap
``storage.database._bootstrap_context_brain`` so alembic-only and init_db-only
deployments converge.

Revision ID: d1e2f3a4b5c6
Revises: f1a2b3c4d5e6
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "d1e2f3a4b5c6"
down_revision: Union[str, Sequence[str], None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(bind, table: str, column: str) -> bool:
    insp = sa.inspect(bind)
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, "context_blobs", "brain_id"):
        op.add_column(
            "context_blobs",
            sa.Column("brain_id", sa.String(length=36), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, "context_blobs", "brain_id"):
        op.drop_column("context_blobs", "brain_id")
