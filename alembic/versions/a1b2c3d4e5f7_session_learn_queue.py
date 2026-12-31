"""session_learn_queue — SessionEnd enqueues, `memee learn --drain` mines

The regex heuristics in ``engine/transcript.py`` run synchronously inside
the SessionEnd hook (15s timeout) and catch corrections/markers well, but
miss the substance of a session — a decision made, a gotcha discovered, a
fact about the user's setup. Extracting that needs a local LLM, which has
no business running inside a hook's timeout (a GPU job queue can hold the
model down for minutes). So the hook only enqueues a row here; a separate
worker (``memee learn --drain``) drains it later, condenses the transcript,
calls the LLM, and stages what survives the quality gate.

Revision ID: a1b2c3d4e5f7
Revises: fcf587c9cf1f
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, Sequence[str], None] = "fcf587c9cf1f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, table: str) -> bool:
    return table in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "session_learn_queue"):
        return
    op.create_table(
        "session_learn_queue",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("brain_id", sa.String(36), sa.ForeignKey("brains.id")),
        sa.Column("session_id", sa.String(255), nullable=False),
        sa.Column("transcript_path", sa.Text(), nullable=False),
        sa.Column("cwd", sa.Text()),
        sa.Column("project", sa.Text()),
        sa.Column("agent", sa.String(255)),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime()),
        sa.Column("last_error", sa.Text()),
        sa.Column("items_recorded", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )
    op.create_index(
        "ix_session_learn_queue_status_next",
        "session_learn_queue", ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_session_learn_queue_session",
        "session_learn_queue", ["session_id"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "session_learn_queue"):
        op.drop_index("ix_session_learn_queue_session", table_name="session_learn_queue")
        op.drop_index("ix_session_learn_queue_status_next", table_name="session_learn_queue")
        op.drop_table("session_learn_queue")
