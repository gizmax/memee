"""LLM dedup judge cache: dedup_judgements

Revision ID: b1c2d3e4f5a6
Revises: a1b2c3d4e5f7
Create Date: 2026-09-24 00:00:00.000000

The write-time and nightly fixed-threshold semantic dedup passes are precise
at the extremes of the cosine range but leave an ambiguous grey band (roughly
0.70-0.92) where real cross-language/paraphrase duplicates and unrelated
facts that merely embedded near each other both live. ``engine.dedup_judge``
asks a local LLM to resolve pairs in that band, for both memories and profile
facts, and caches a "different" (and "same") verdict here so the same pair
isn't re-asked every time the judge runs — the local endpoint (a model server
on a shared GPU, stopped now and then for other jobs) is not always up,
and asking is not free even when it is.

Additive and idempotent — the CREATE guards on inspector state, so a DB that
already went through ``init_db``'s ``create_all`` converges without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "dedup_judgements"):
        return

    op.create_table(
        "dedup_judgements",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "brain_id",
            sa.String(length=36),
            sa.ForeignKey("brains.id"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("id_a", sa.String(length=36), nullable=False),
        sa.Column("id_b", sa.String(length=36), nullable=False),
        sa.Column("verdict", sa.String(length=20), nullable=False),
        sa.Column("score", sa.Float()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index(
        "ix_dedup_judgements_pair", "dedup_judgements", ["kind", "id_a", "id_b"]
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "dedup_judgements"):
        return
    if _index_exists(inspector, "dedup_judgements", "ix_dedup_judgements_pair"):
        op.drop_index("ix_dedup_judgements_pair", table_name="dedup_judgements")
    op.drop_table("dedup_judgements")
