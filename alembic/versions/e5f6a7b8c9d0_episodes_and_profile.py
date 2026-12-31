"""episodes + profile_facts (F2 — personal layer)

Revision ID: e5f6a7b8c9d0
Revises: c4d5e6f7a8b9
Create Date: 2026-08-29 18:00:00.000000

docs/product-spec.md F2, the personal layer. Two new stores, neither a
``Memory``:

  * ``episodes``       — episodic memory: *what happened, when, why*. A
    time-ordered record separate from distilled knowledge (Memory) and
    work-in-flight (ContextBlob). Realm defaults to ``personal``.
  * ``profile_facts``  — the editable user profile: named ``topic`` facts
    the user owns and edits directly (Claude-Memory style). Unique per
    ``(brain_id, topic)``; ``pinned`` facts are injected into the briefing.

Additive and idempotent — every CREATE guards on inspector state, so a DB
that already went through ``init_db``'s ``create_all`` converges without
errors. Mirrors the context-store migration (``b7f31c05ad48``): whole new
tables are materialised by ``create_all`` on the init_db path and by this
migration on the alembic path, and the two converge.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, Sequence[str], None] = "c4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # ── episodes ─────────────────────────────────────────────────────
    if not _table_exists(inspector, "episodes"):
        op.create_table(
            "episodes",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "brain_id",
                sa.String(length=36),
                sa.ForeignKey("brains.id"),
            ),
            sa.Column(
                "realm",
                sa.String(length=20),
                nullable=False,
                server_default="personal",
            ),
            sa.Column(
                "sensitivity",
                sa.String(length=20),
                nullable=False,
                server_default="internal",
            ),
            sa.Column("title", sa.String(length=500), nullable=False),
            sa.Column("summary", sa.Text()),
            sa.Column("detail", sa.Text()),
            sa.Column("project", sa.Text()),
            sa.Column("actor", sa.String(length=255)),
            sa.Column("outcome", sa.Text()),
            sa.Column("refs", sa.JSON()),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="active",
            ),
            sa.Column("occurred_at", sa.DateTime()),
            sa.Column("created_at", sa.DateTime()),
        )
        op.create_index(
            "ix_episodes_brain_occurred",
            "episodes",
            ["brain_id", "occurred_at"],
        )
        op.create_index(
            "ix_episodes_brain_realm", "episodes", ["brain_id", "realm"]
        )

    # ── profile_facts ────────────────────────────────────────────────
    if not _table_exists(inspector, "profile_facts"):
        op.create_table(
            "profile_facts",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "brain_id",
                sa.String(length=36),
                sa.ForeignKey("brains.id"),
            ),
            sa.Column("topic", sa.String(length=200), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column(
                "pinned",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("source", sa.String(length=255)),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
            sa.UniqueConstraint(
                "brain_id", "topic", name="uq_profile_brain_topic"
            ),
        )
        op.create_index(
            "ix_profile_facts_brain", "profile_facts", ["brain_id"]
        )
        op.create_index(
            "ix_profile_facts_pinned",
            "profile_facts",
            ["brain_id", "pinned"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "profile_facts"):
        if _index_exists(inspector, "profile_facts", "ix_profile_facts_pinned"):
            op.drop_index("ix_profile_facts_pinned", table_name="profile_facts")
        if _index_exists(inspector, "profile_facts", "ix_profile_facts_brain"):
            op.drop_index("ix_profile_facts_brain", table_name="profile_facts")
        op.drop_table("profile_facts")

    if _table_exists(inspector, "episodes"):
        if _index_exists(inspector, "episodes", "ix_episodes_brain_realm"):
            op.drop_index("ix_episodes_brain_realm", table_name="episodes")
        if _index_exists(inspector, "episodes", "ix_episodes_brain_occurred"):
            op.drop_index("ix_episodes_brain_occurred", table_name="episodes")
        op.drop_table("episodes")
