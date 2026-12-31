"""audit trail: audit_events

Revision ID: d4e90a2b16f5
Revises: b7f31c05ad48
Create Date: 2026-08-28 10:05:00.000000

docs/one-memory-plan.md item 2.3. Append-only "who changed what": one
row per write that matters — a memory recorded, validated, invalidated,
promoted, deprecated, purged; a context blob written.

``memory_id`` carries no foreign key on purpose. A purge tombstone has
to outlive the row it describes — that is the entire point of writing
it — and an FK would either cascade the tombstone away or block the
delete.

``before_hash`` / ``after_hash`` are sha256 of the memory content, so
"was this body edited?" stays answerable without the audit log becoming
a second copy of the knowledge base. After a purge the hash is all that
survives, which is the intended behaviour.

Additive and idempotent.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e90a2b16f5"
down_revision: Union[str, Sequence[str], None] = "b7f31c05ad48"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(inspector: sa.Inspector, name: str) -> bool:
    return name in set(inspector.get_table_names())


def _index_exists(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in inspector.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _table_exists(inspector, "audit_events"):
        op.create_table(
            "audit_events",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("ts", sa.DateTime(), nullable=False),
            sa.Column("actor_agent", sa.String(length=255)),
            sa.Column("actor_session", sa.String(length=255)),
            sa.Column("client", sa.String(length=255)),
            # No ForeignKey — see the module docstring.
            sa.Column("memory_id", sa.String(length=36)),
            sa.Column("action", sa.String(length=40), nullable=False),
            sa.Column("before_hash", sa.String(length=64)),
            sa.Column("after_hash", sa.String(length=64)),
        )
        op.create_index("ix_audit_events_ts", "audit_events", ["ts"])
        op.create_index("ix_audit_events_memory", "audit_events", ["memory_id"])
        op.create_index("ix_audit_events_action", "audit_events", ["action"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if _table_exists(inspector, "audit_events"):
        for name in (
            "ix_audit_events_action",
            "ix_audit_events_memory",
            "ix_audit_events_ts",
        ):
            if _index_exists(inspector, "audit_events", name):
                op.drop_index(name, table_name="audit_events")
        op.drop_table("audit_events")
