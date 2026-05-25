"""asyncpg connection pool + transaction helper (BIBLE §C.2, §C.4, §C.6).

The pool is a **process-wide singleton**: every repository instance reads
from the same pool so connection accounting is observable in one place and
the §C.2 "Pool exhausted → backpressure" play has exactly one knob to turn
(``DB_POOL_MAX``). Lifecycle bookends are explicit:

  * ``bootstrap_pool(settings)`` runs once per process — from
    ``http_app.create_app()``'s ``lifespan`` for the admin port, and from
    ``app.main`` for the LiveKit worker (Phase 3). Idempotent w.r.t.
    repeated calls inside the same process so test fixtures can drive it
    directly.
  * ``shutdown_pool()`` runs at lifespan exit — closes the asyncpg pool
    so unit tests that boot+tear the app per fixture don't leak sockets.
  * ``get_pool()`` is the read accessor — repos call it once during
    request handling; calling it before bootstrap is a programmer error
    that raises ``RepositoryError`` with a clear message.

asyncpg connect kwargs pinned by the task spec:

  * ``statement_cache_size=0`` — disable asyncpg's per-connection prepared
    statement cache. The cache is only safe under **session pooling**;
    PgBouncer's transaction-pool mode (Phase 8) re-binds connections
    between statements and a stale prepared statement raises an opaque
    ``UndefinedColumnError``. We pay the prepare-on-each-call cost up
    front so we never have to debug that failure mode on stage.
  * ``server_settings={'statement_timeout': '5000'}`` — postgres-side
    5-second statement cap. Combined with the §C.2 turn-budget
    (``TOTAL_TURN_BUDGET_MS = 1800``), no single SQL query can dominate
    a turn; a runaway query gets cancelled by the server before our
    per-call retry/backoff has a chance to fire.

DSN handling. ``Settings.database_url`` is a ``SecretStr`` holding the
SQLAlchemy-style URL ``postgresql+asyncpg://user:pass@host:port/db`` —
that shape is what Alembic's async engine needs (``migrations/env.py``).
asyncpg itself rejects the ``+asyncpg`` driver tag, so the ``_to_asyncpg``
helper strips it. Keeping the SQLAlchemy form as the canonical config and
strpping per-call here means the env layer (``app.config``) has exactly
one DSN string to validate.

Error wrapping. Bootstrap failures wrap the original ``OSError`` /
``asyncpg.PostgresError`` as ``RepositoryError`` with ``code='db_bootstrap_failed'``
so the FastAPI lifespan exception renders the §C.2 envelope shape (and
the boot log line carries a structured ``cause``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import structlog

from app.config import Settings
from app.errors import RepositoryError

__all__ = [
    "PgPool",
    "bootstrap_pool",
    "get_pool",
    "shutdown_pool",
]


_log = structlog.get_logger("app.repositories.pg")

# Server-side statement cap (ms). Locked at 5s so a runaway query is killed
# by Postgres well before the §C.2 total-turn budget elapses.
_STATEMENT_TIMEOUT_MS = "5000"

# Sentinel for asyncpg's prepared-statement cache. ``0`` disables it (see
# the module docstring for why) — kept as a named constant so a future
# bump (e.g. session-pool mode) is a one-line edit.
_STATEMENT_CACHE_SIZE = 0


def _to_asyncpg(url: str) -> str:
    """Convert ``postgresql+asyncpg://…`` → ``postgresql://…`` for asyncpg.

    Alembic / SQLAlchemy *require* the ``+asyncpg`` driver tag in the URL;
    asyncpg's ``connect()`` does not understand it and raises an
    ``InvalidArgumentError``. We strip the tag here so the env layer can
    keep one canonical DSN format.
    """
    # ``replace`` with ``count=1`` so a password that happens to contain
    # ``+asyncpg`` (extremely unlikely but cheap to defend) is left alone.
    return url.replace("+asyncpg", "", 1)


async def _register_codecs(conn: asyncpg.Connection) -> None:
    """Register ``json`` / ``jsonb`` ↔ ``dict`` codec on a fresh connection.

    asyncpg's default for ``jsonb`` is to hand the caller a raw string and
    expect a raw string on the way in. That forces every repo that touches
    ``payload`` / ``metadata`` / ``raw_payload`` to ``json.dumps`` /
    ``json.loads`` at every read and write site. Registering the codec
    here once means the §D ``JSONB`` columns round-trip as native dicts
    everywhere downstream.

    Wired as the ``init`` callback on ``asyncpg.create_pool`` so it fires
    automatically on every new connection in the pool.
    """
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )
    await conn.set_type_codec(
        "json",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )


class PgPool:
    """Thin wrapper over ``asyncpg.Pool`` that hides bootstrap + transaction.

    Repos never see ``asyncpg.Pool`` directly — they receive a ``PgPool``
    instance via dependency injection and call ``acquire()`` (one-off
    connection) or ``transaction()`` (atomic multi-statement block).
    Keeping the surface this narrow means a future swap (e.g. read replica
    routing) is a change to *this* class, not nine repo files.
    """

    def __init__(self, pool: asyncpg.Pool) -> None:
        # The pool is created+returned by ``bootstrap_pool``; the constructor
        # is private-by-convention so the singleton lifecycle stays linear.
        self._pool = pool

    @property
    def raw(self) -> asyncpg.Pool:
        """Escape hatch: the underlying asyncpg pool.

        Used only by the integration test (``test_repositories.py``) to
        truncate tables between cases. Production code uses ``acquire``
        or ``transaction``.
        """
        return self._pool

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Yield a single pooled connection; release on exit.

        Use this for one-shot reads/writes where transactional grouping
        is not needed. Multi-statement atomic blocks use ``transaction``.
        """
        async with self._pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a connection and open a transaction; commit/rollback on exit.

        Pattern:

            async with pool.transaction() as conn:
                await conn.execute(...)
                await conn.execute(...)
                # commits at exit; rolls back if the body raises.

        Repos that take a ``conn`` argument expect to be called inside
        this context — that's how Phase 3 will compose ``turns.create`` +
        ``model_runs.create`` + ``events.append`` in one atomic write.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            yield conn

    async def close(self) -> None:
        """Drain in-flight queries and tear down the underlying pool.

        Called by ``shutdown_pool`` at lifespan exit. asyncpg waits for
        active checkouts to return before closing — a hanging connection
        would block process shutdown, so the LiveKit worker (Phase 3)
        will also gate this behind a 5s timeout in ``app.main``.
        """
        await self._pool.close()


# =============================================================================
# Module-level singleton — owned by the FastAPI lifespan + ``app.main``.
# =============================================================================


_INSTANCE: PgPool | None = None


async def bootstrap_pool(settings: Settings) -> PgPool:
    """Create the process-wide ``PgPool`` and stash it module-level.

    Idempotent: a second call returns the existing instance untouched, so
    test fixtures that boot the app twice (or boot it and then call
    ``bootstrap_pool`` directly) don't end up with two asyncpg pools
    fighting over the same DB.
    """
    global _INSTANCE
    if _INSTANCE is not None:
        return _INSTANCE

    dsn = _to_asyncpg(settings.database_url.get_secret_value())
    try:
        pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
            statement_cache_size=_STATEMENT_CACHE_SIZE,
            server_settings={"statement_timeout": _STATEMENT_TIMEOUT_MS},
            init=_register_codecs,
        )
    except (asyncpg.PostgresError, OSError) as exc:
        # ``OSError`` covers ECONNREFUSED / DNS failures from the asyncpg
        # underlying socket; ``PostgresError`` covers server-side errors
        # (auth, missing DB). Both bubble up as RepositoryError so the
        # lifespan hook can emit the §C.2 envelope shape.
        raise RepositoryError(
            "failed to bootstrap asyncpg pool",
            code="db_bootstrap_failed",
            cause=exc,
        ) from exc

    assert pool is not None  # asyncpg.create_pool returns Pool on success
    _INSTANCE = PgPool(pool)
    _log.info(
        "db.pool.ready",
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
    )
    return _INSTANCE


async def shutdown_pool() -> None:
    """Drain the asyncpg pool and clear the singleton slot.

    Safe to call when no pool was ever bootstrapped (unit tests that
    don't exercise the DB) — the no-op path keeps the lifespan exit
    handler simple.
    """
    global _INSTANCE
    if _INSTANCE is None:
        return
    await _INSTANCE.close()
    _INSTANCE = None
    _log.info("db.pool.closed")


def get_pool() -> PgPool:
    """Return the singleton ``PgPool``; raise if bootstrap never ran.

    Callers are repository instances during request handling; missing
    bootstrap means the FastAPI lifespan didn't fire (programmer error,
    not a runtime condition), so we raise a typed error rather than
    None-fall-through into AttributeError noise downstream.
    """
    if _INSTANCE is None:
        raise RepositoryError(
            "asyncpg pool is not bootstrapped — call bootstrap_pool() "
            "from the FastAPI lifespan before serving requests",
            code="db_pool_not_initialised",
        )
    return _INSTANCE
