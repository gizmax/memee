"""search_events.session_id + outcome_learned_at — implicit outcome learning

A briefing is a READ of the memory. When the task that followed it went well,
that is evidence the memories it showed helped — but only if we can tell which
conversation was shown which briefing, and only if we can prove we have not
already learned from it. Two nullable columns carry exactly that:

* ``session_id`` — the conversation that was shown the briefing
  (``provenance.current_session``); NULL when the harness exports no session id,
  in which case ``engine/outcome.py`` falls back to a time window.
* ``outcome_learned_at`` — the once-only marker. Set when implicit outcome
  learning has consumed the event; a re-fired Stop hook then learns nothing.

Symmetric with the init_db bootstrap in
``storage.database._bootstrap_search_event_ranker_columns`` so alembic-only and
init_db-only deployments converge on the same schema.

Revision ID: c7e4b1a29d53
Revises: b8d4f2a91c63
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7e4b1a29d53"
down_revision: Union[str, Sequence[str], None] = "b8d4f2a91c63"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(bind, table: str, column: str) -> bool:
    insp = sa.inspect(bind)
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, "search_events", "session_id"):
        op.add_column(
            "search_events",
            sa.Column("session_id", sa.String(length=255), nullable=True),
        )
    if not _has_column(bind, "search_events", "outcome_learned_at"):
        op.add_column(
            "search_events",
            sa.Column("outcome_learned_at", sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, "search_events", "outcome_learned_at"):
        op.drop_column("search_events", "outcome_learned_at")
    if _has_column(bind, "search_events", "session_id"):
        op.drop_column("search_events", "session_id")
