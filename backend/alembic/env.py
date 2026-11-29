from logging.config import fileConfig

from sqlalchemy import create_engine, pool, text

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging without disabling app/Uvicorn loggers.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

from core.config import settings
from db.models import *
from db.session import Base

# Application-wide 32-bit PostgreSQL advisory lock key to serialize concurrent Alembic runs
_PG_ADVISORY_LOCK_ID = 839204712


def _resolve_database_url() -> str:
    """Resolve migration database URL without ConfigParser '%' interpolation issues."""
    attr_url = config.attributes.get("database_url")
    if attr_url:
        return str(attr_url)
    current_url = config.get_main_option("sqlalchemy.url")
    if not current_url or current_url.startswith("driver://") or current_url == "%(sqlalchemy.url)s":
        return settings.SQLALCHEMY_DATABASE_URI
    return current_url


target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = _resolve_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode with a PostgreSQL advisory lock when targeting Postgres."""
    connectable = create_engine(_resolve_database_url(), poolclass=pool.NullPool)

    def _run(conn) -> None:
        context.configure(connection=conn, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()

    if connectable.dialect.name == "postgresql":
        # Hold the session-level advisory lock on a dedicated autocommit connection so any
        # rollback inside migration transactions cannot prevent unlocking.
        with connectable.connect().execution_options(isolation_level="AUTOCOMMIT") as lock_conn:
            lock_conn.execute(text("SELECT pg_advisory_lock(:lock_id)"), {"lock_id": _PG_ADVISORY_LOCK_ID})
            try:
                with connectable.connect() as connection:
                    _run(connection)
            finally:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": _PG_ADVISORY_LOCK_ID})
    else:
        with connectable.connect() as connection:
            _run(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
