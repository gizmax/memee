"""multi-brain namespacing: brains table + memories.brain_id

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-08-29 13:00:00.000000

docs/one-memory-plan.md Wave 5.3. A ``Brain`` is a namespace above Project;
every read/write is scoped to the active brain (``MEMEE_BRAIN``). This
migration is additive and dialect-aware:

  * both dialects — create ``brains``, add ``memories.brain_id`` (nullable FK),
    seed the ``default`` brain, backfill legacy rows to it, index the column.
  * Postgres only — set up the ``tsvector`` full-text column + GIN index +
    maintenance trigger (Wave 5.2), the analogue of SQLite's FTS5 table, so an
    alembic-only Postgres deployment also gets full-text search. On SQLite this
    branch is skipped (FTS5 lives in ``init_db``), so the schema-parity check
    on SQLite is unaffected.

Nullable ``brain_id`` with a NULL-reads-as-default predicate
(``storage.brains.brain_clause``) means single-user DBs need no destructive
change and legacy rows stay visible in the default brain.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, Sequence[str], None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_BRAIN_ID = "default"

# Shared weight expression for the Postgres tsvector (title A > content B >
# summary C > tags D), used by both the trigger and the backfill.
_PG_FUNCTION = (
    "CREATE OR REPLACE FUNCTION memories_search_vector_update() "
    "RETURNS trigger AS $$ begin "
    "  new.search_vector := "
    "    setweight(to_tsvector('english', coalesce(new.title, '')), 'A') || "
    "    setweight(to_tsvector('english', coalesce(new.content, '')), 'B') || "
    "    setweight(to_tsvector('english', coalesce(new.summary, '')), 'C') || "
    "    setweight(to_tsvector('english', coalesce(new.tags::text, '')), 'D'); "
    "  return new; end $$ LANGUAGE plpgsql"
)


def _tables(inspector: sa.Inspector) -> set[str]:
    return set(inspector.get_table_names())


def _columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name

    if "brains" not in _tables(inspector):
        op.create_table(
            "brains",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("name", sa.String(length=255), nullable=False, unique=True),
            sa.Column("slug", sa.String(length=36), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime()),
        )

    # Seed the default brain (idempotent).
    op.execute(
        sa.text(
            "INSERT INTO brains (id, name, slug, created_at) "
            "SELECT :id, :name, :slug, CURRENT_TIMESTAMP "
            "WHERE NOT EXISTS (SELECT 1 FROM brains WHERE id = :id)"
        ).bindparams(id=DEFAULT_BRAIN_ID, name="default", slug=DEFAULT_BRAIN_ID)
    )

    if "brain_id" not in _columns(inspector, "memories"):
        # Plain column, no inline FK: SQLite's ``ALTER TABLE ADD COLUMN``
        # rejects a column carrying a foreign-key constraint. On a fresh DB
        # the FK is present (``create_all`` emits it inline in CREATE TABLE);
        # here we add it out-of-line on Postgres, where SQLite's limitation
        # doesn't apply.
        op.add_column(
            "memories",
            sa.Column("brain_id", sa.String(length=36), nullable=True),
        )
        op.execute(
            sa.text(
                "UPDATE memories SET brain_id = :id WHERE brain_id IS NULL"
            ).bindparams(id=DEFAULT_BRAIN_ID)
        )
        if dialect == "postgresql":
            op.create_foreign_key(
                "fk_memories_brain_id", "memories", "brains",
                ["brain_id"], ["id"],
            )

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_memories_brain ON memories (brain_id)"
    )

    if dialect == "postgresql":
        op.execute(
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS search_vector tsvector"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_memories_search_vector "
            "ON memories USING GIN (search_vector)"
        )
        op.execute(_PG_FUNCTION)
        op.execute(
            "DROP TRIGGER IF EXISTS memories_search_vector_trg ON memories"
        )
        op.execute(
            "CREATE TRIGGER memories_search_vector_trg "
            "BEFORE INSERT OR UPDATE OF title, content, summary, tags ON memories "
            "FOR EACH ROW EXECUTE FUNCTION memories_search_vector_update()"
        )
        op.execute(
            "UPDATE memories SET search_vector = "
            "  setweight(to_tsvector('english', coalesce(title, '')), 'A') || "
            "  setweight(to_tsvector('english', coalesce(content, '')), 'B') || "
            "  setweight(to_tsvector('english', coalesce(summary, '')), 'C') || "
            "  setweight(to_tsvector('english', coalesce(tags::text, '')), 'D') "
            "WHERE search_vector IS NULL"
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name

    if dialect == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS memories_search_vector_trg ON memories"
        )
        op.execute("DROP FUNCTION IF EXISTS memories_search_vector_update()")
        op.execute("DROP INDEX IF EXISTS ix_memories_search_vector")
        op.execute("ALTER TABLE memories DROP COLUMN IF EXISTS search_vector")

    op.execute("DROP INDEX IF EXISTS ix_memories_brain")

    if "brain_id" in _columns(inspector, "memories"):
        try:
            op.drop_column("memories", "brain_id")
        except Exception:
            # SQLite < 3.35 has no DROP COLUMN. Leaving the column behind is
            # harmless — nothing older than this migration reads it.
            pass

    if "brains" in _tables(inspector):
        op.drop_table("brains")
