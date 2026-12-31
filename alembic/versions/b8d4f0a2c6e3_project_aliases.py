"""project_aliases: former paths and names of merged projects

Revision ID: b8d4f0a2c6e3
Revises: a7c3e9d1f5b2
Create Date: 2026-12-24 00:00:00.000000

``memee project merge`` deletes the source row. Without its old path on
record, the next session in that directory registered the project again.
Additive; ``init_db``'s create_all makes the same table on legacy DBs.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8d4f0a2c6e3"
down_revision: Union[str, Sequence[str], None] = "a7c3e9d1f5b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "project_aliases" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "project_aliases",
            sa.Column("alias", sa.String(512), primary_key=True),
            sa.Column(
                "project_id", sa.String(36),
                sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
            ),
        )


def downgrade() -> None:
    if "project_aliases" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("project_aliases")
