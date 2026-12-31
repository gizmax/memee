"""interview state: interview_questions

Revision ID: b8d4f2a91c63
Revises: a3c81f2e9d47
Create Date: 2026-09-02 09:00:00.000000

"Memee interviews you" asks at most one short question a day, and the whole
feature stands or falls on being non-intrusive. That contract is enforced by
state, not by good intentions: ``asked_at`` caps the rate to one question per
day, ``skipped`` means never again, ``snoozed`` + ``until`` means later, and
``answered`` closes the loop with the memory the answer became.

Keyed by the question's stable identity (``theme:<tag>``,
``contradiction:<a>:<b>``, ``still_true:<id>``) so a skip survives the signal
being recomputed tomorrow. Brain-scoped like ``insight_events``.
``memory_ref`` / ``answered_memory_id`` carry no foreign key (mirroring
``audit_events``): purging a memory Memee once asked about must not fail.

Additive and idempotent — the CREATE guards on inspector state, so a DB that
already went through ``init_db``'s ``create_all`` converges without errors.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8d4f2a91c63"
down_revision: Union[str, Sequence[str], None] = "a3c81f2e9d47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "interview_questions"):
        return

    op.create_table(
        "interview_questions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "brain_id",
            sa.String(length=36),
            sa.ForeignKey("brains.id"),
            nullable=True,
        ),
        sa.Column("key", sa.String(length=500), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        # No FK: the question outlives the memory it was about (audit_events).
        sa.Column("memory_ref", sa.String(length=36)),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="asked",
        ),
        sa.Column("until", sa.DateTime()),
        sa.Column("asked_at", sa.DateTime()),
        sa.Column("answered_at", sa.DateTime()),
        sa.Column("answered_memory_id", sa.String(length=36)),
    )
    op.create_index(
        "ix_interview_questions_key", "interview_questions", ["key"]
    )
    op.create_index(
        "ix_interview_questions_status", "interview_questions", ["status"]
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "interview_questions"):
        return
    if _index_exists(inspector, "interview_questions",
                     "ix_interview_questions_status"):
        op.drop_index(
            "ix_interview_questions_status", table_name="interview_questions"
        )
    if _index_exists(inspector, "interview_questions",
                     "ix_interview_questions_key"):
        op.drop_index(
            "ix_interview_questions_key", table_name="interview_questions"
        )
    op.drop_table("interview_questions")
