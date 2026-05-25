# =============================================================================
# Callidate — Alembic environment (Stage 1.2)
#
# Async migrations against Postgres 16 via SQLAlchemy 2.0's native asyncio
# helpers (BIBLE §C.6). DATABASE_URL is read from the process env so the
# committed `alembic.ini` carries no secrets (BIBLE §C.3 / §C.4).
#
# Modes:
#   - online  — connects via `create_async_engine`, runs DDL through
#               `run_sync` so Alembic's sync-ish `op.create_table` API stays
#               usable inside an async context.
#   - offline — `alembic upgrade head --sql` renders SQL to stdout without
#               touching the database (handy for review / drift checks).
#
# DATABASE_URL contract:
#   postgresql+asyncpg://<user>:<pass>@<host>:<port>/<db>
# Driver suffix `+asyncpg` is mandatory; without it SQLAlchemy hands the URL
# to a sync driver and the async engine raises at connect time.
# =============================================================================

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Alembic Config object — gives access to values in alembic.ini.
config = context.config

# Configure Python logging from alembic.ini's [logger_*] sections if any.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# No declarative metadata yet — the baseline `0001_initial.py` is hand-written
# SQL via `op.create_table` / `op.create_index`. When Stage 2.x introduces
# SQLAlchemy ORM models under `agent/app/`, set
#   from app.db.base import Base
#   target_metadata = Base.metadata
# so `alembic revision --autogenerate` can diff against model state.
target_metadata = None


def _database_url() -> str:
    """Return the DATABASE_URL from env or raise a typed error.

    Alembic's CLI surfaces the raised string verbatim; keep it
    actionable (BIBLE §C.2 — typed, helpful errors).
    """
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Set it in .env or run alembic inside the "
            "agent container which inherits the compose env. "
            "Expected: postgresql+asyncpg://user:pass@host:port/db"
        )
    return url


def run_migrations_offline() -> None:
    """Emit SQL to stdout without opening a DB connection.

    Used by `alembic upgrade head --sql` for review / drift detection.
    `literal_binds=True` materializes parameter values into the SQL so the
    output is a runnable script rather than a parameterized statement.
    """
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: Connection) -> None:
    """Configure Alembic against a sync-style connection and run upgrades.

    Called via `connection.run_sync(...)` so the surrounding async engine
    can host Alembic's synchronous migration API.
    """
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    """Open an async engine, run sync DDL via `run_sync`, dispose."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _database_url()

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        # NullPool — migrations are a one-shot process; reusing connections
        # provides no benefit and would block clean disposal.
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Entry point for `alembic upgrade head` (no --sql)."""
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
