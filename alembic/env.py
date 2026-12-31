from logging.config import fileConfig

from sqlalchemy import pool

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
#
# ``disable_existing_loggers=False`` is not cosmetic: ``init_db()`` runs
# Alembic *in-process*, and fileConfig's default (True) disables every logger
# that already exists — i.e. every ``memee.*`` logger created at import time.
# Any ``logger.warning`` after the first migration check then vanished
# silently, which is how a refused auto-episode left no trace at all.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Memee models for autogenerate
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from memee.storage.models import Base
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def _get_url():
    """Get database URL from Memee config.

    Honours ``MEMEE_DATABASE_URL`` (a ``postgresql://`` URL) when set, so
    ``alembic upgrade head`` targets the same backend the app uses (Wave 5.2);
    otherwise the local SQLite file at ``settings.db_path``. Migrations
    themselves branch on ``op.get_bind().dialect.name`` for anything
    dialect-specific (tsvector, FTS).
    """
    from memee.config import get_settings

    settings = get_settings()
    if settings.database_url and settings.database_url.startswith("postgresql"):
        return settings.database_url
    return f"sqlite:///{settings.db_path}"


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    from sqlalchemy import create_engine

    connectable = create_engine(_get_url(), poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
