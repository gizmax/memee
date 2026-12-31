"""memory realms + sensitivity + per-brain policy (F1)

Revision ID: c4d5e6f7a8b9
Revises: b2c3d4e5f6a7
Create Date: 2026-08-29 15:00:00.000000

docs/product-spec.md F1. The three realms of memory (professional / personal /
project) plus the sensitivity axis (public → secret) become first-class
columns on ``memories``, and ``brains`` gains a ``policy`` JSON blob carrying
the brain's edition and privacy switches.

Additive, idempotent and dialect-aware:

  * ``memories.realm``       — NOT NULL DEFAULT 'professional' (legacy rows and
    raw inserts converge on the work realm = exact pre-F1 behaviour).
  * ``memories.sensitivity`` — NOT NULL DEFAULT 'internal' (safe default;
    never auto-public).
  * ``brains.policy``        — nullable JSON; NULL reads as the default policy
    (all realms allowed, personal sharing OFF) via ``storage.realms``.
  * two indexes: ``ix_memories_realm`` and ``ix_memories_realm_sensitivity``.

Symmetric with the ``_bootstrap_*`` helpers in ``storage/database.py`` so the
init_db-only and alembic-only upgrade paths converge on the same schema.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c4d5e6f7a8b9"
down_revision: Union[str, Sequence[str], None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    mem_cols = _columns(inspector, "memories")
    if "realm" not in mem_cols:
        op.add_column(
            "memories",
            sa.Column(
                "realm",
                sa.String(length=20),
                nullable=False,
                server_default="professional",
            ),
        )
    if "sensitivity" not in mem_cols:
        op.add_column(
            "memories",
            sa.Column(
                "sensitivity",
                sa.String(length=20),
                nullable=False,
                server_default="internal",
            ),
        )

    if "policy" not in _columns(inspector, "brains"):
        # JSON is stored as TEXT on SQLite; nullable so legacy brains upgrade
        # without a backfill (NULL reads as the default policy).
        op.add_column(
            "brains",
            sa.Column("policy", sa.JSON(), nullable=True),
        )

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_memories_realm ON memories (realm)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_memories_realm_sensitivity "
        "ON memories (realm, sensitivity)"
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    op.execute("DROP INDEX IF EXISTS ix_memories_realm_sensitivity")
    op.execute("DROP INDEX IF EXISTS ix_memories_realm")

    if "policy" in _columns(inspector, "brains"):
        try:
            op.drop_column("brains", "policy")
        except Exception:
            # SQLite < 3.35 has no DROP COLUMN; leaving it is harmless.
            pass

    for col in ("sensitivity", "realm"):
        if col in _columns(inspector, "memories"):
            try:
                op.drop_column("memories", col)
            except Exception:
                pass
