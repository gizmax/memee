"""profile_facts.project

Revision ID: a7c3e9d1f5b2
Revises: d4e5f6a7b8c9
Create Date: 2026-12-23 00:00:00.000000

Additive and idempotent: ``init_db``'s ``_bootstrap_profile_project`` adds the
same nullable column on legacy DBs.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7c3e9d1f5b2"
down_revision: Union[str, Sequence[str], None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column() -> bool:
    inspector = sa.inspect(op.get_bind())
    return "project" in {c["name"] for c in inspector.get_columns("profile_facts")}


def upgrade() -> None:
    if not _has_column():
        op.add_column("profile_facts", sa.Column("project", sa.String(200)))


def downgrade() -> None:
    if _has_column():
        op.drop_column("profile_facts", "project")
