"""context store: agent_sessions + context_blobs

Revision ID: b7f31c05ad48
Revises: a7d2f415c8e6
Create Date: 2026-08-28 10:00:00.000000

docs/one-memory-plan.md item 2.2. Work in progress needs somewhere to
live that is not the knowledge base: the quality gate rejects "todo",
"tbd" and meeting notes on purpose, and an interrupted task's handoff is
exactly that shape. These two tables are that somewhere — plain blobs,
no confidence, no maturity, no dedup.

``agent_sessions.id`` is String(255), not the String(36) the uuid tables
use, because it holds the *external* session id when one is known
(``MEMEE_SESSION``, ``CLAUDE_SESSION_ID``, an MCP transport id) so a
second write from the same conversation lands on the same row.

``context_blobs.session_id`` is ``ON DELETE SET NULL``: closing out a
session must not shred the notes it parked.

Additive and idempotent — every CREATE guards on inspector state, so a
DB that already went through ``init_db``'s ``create_all`` converges
without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7f31c05ad48"
down_revision: Union[str, Sequence[str], None] = "a7d2f415c8e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # ── agent_sessions ───────────────────────────────────────────────
    if not _table_exists(inspector, "agent_sessions"):
        op.create_table(
            "agent_sessions",
            sa.Column("id", sa.String(length=255), primary_key=True),
            sa.Column("source_agent", sa.String(length=255)),
            sa.Column("source_client", sa.String(length=255)),
            sa.Column("project", sa.Text()),
            sa.Column("started_at", sa.DateTime()),
            sa.Column("last_seen_at", sa.DateTime()),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="open",
            ),
        )
        op.create_index(
            "ix_agent_sessions_status", "agent_sessions", ["status"]
        )
        op.create_index(
            "ix_agent_sessions_last_seen", "agent_sessions", ["last_seen_at"]
        )

    # ── context_blobs ────────────────────────────────────────────────
    if not _table_exists(inspector, "context_blobs"):
        op.create_table(
            "context_blobs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "session_id",
                sa.String(length=255),
                sa.ForeignKey("agent_sessions.id", ondelete="SET NULL"),
            ),
            sa.Column("project", sa.Text()),
            sa.Column("title", sa.String(length=500), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="open",
            ),
            sa.Column("source_agent", sa.String(length=255)),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("updated_at", sa.DateTime()),
        )
        op.create_index(
            "ix_context_blobs_status_project",
            "context_blobs",
            ["status", "project"],
        )
        op.create_index(
            "ix_context_blobs_updated", "context_blobs", ["updated_at"]
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # Blobs reference sessions — drop the child table first.
    if _table_exists(inspector, "context_blobs"):
        if _index_exists(inspector, "context_blobs", "ix_context_blobs_updated"):
            op.drop_index("ix_context_blobs_updated", table_name="context_blobs")
        if _index_exists(
            inspector, "context_blobs", "ix_context_blobs_status_project"
        ):
            op.drop_index(
                "ix_context_blobs_status_project", table_name="context_blobs"
            )
        op.drop_table("context_blobs")

    if _table_exists(inspector, "agent_sessions"):
        if _index_exists(inspector, "agent_sessions", "ix_agent_sessions_last_seen"):
            op.drop_index(
                "ix_agent_sessions_last_seen", table_name="agent_sessions"
            )
        if _index_exists(inspector, "agent_sessions", "ix_agent_sessions_status"):
            op.drop_index("ix_agent_sessions_status", table_name="agent_sessions")
        op.drop_table("agent_sessions")
