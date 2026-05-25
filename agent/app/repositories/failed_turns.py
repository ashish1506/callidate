"""Concrete ``FailedTurnsRepo`` over the ``failed_turns`` table (BIBLE §D.8).

Dead-letter queue. ``conversation_id`` is intentionally nullable in §D —
when the conversation itself failed to persist, the dead-letter row is the
only record we have, and we never want a NOT NULL constraint to *also* fail.
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import FailedTurn
from app.repositories.pg import PgPool

__all__ = ["PgFailedTurnsRepo"]


_COLS = (
    "id, tenant_id, conversation_id, turn_index, stage, raw_payload, "
    "error_code, error_message, request_id, retry_count, last_retry_at, "
    "created_at"
)

_SQL_INSERT = (
    "INSERT INTO failed_turns (id, tenant_id, conversation_id, turn_index, "
    "stage, raw_payload, error_code, error_message, request_id, retry_count, "
    "last_retry_at) VALUES ("
    "COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, $8, $9, "
    "$10, $11) "
    "RETURNING " + _COLS
)
_SQL_LIST_RECENT = "SELECT " + _COLS + " FROM failed_turns " "ORDER BY created_at DESC LIMIT $1"


def _row_to_failed_turn(row: asyncpg.Record) -> FailedTurn:
    return FailedTurn(
        id=row["id"],
        tenant_id=row["tenant_id"],
        conversation_id=row["conversation_id"],
        turn_index=row["turn_index"],
        stage=row["stage"],
        raw_payload=row["raw_payload"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        request_id=row["request_id"],
        retry_count=row["retry_count"],
        last_retry_at=row["last_retry_at"],
        created_at=row["created_at"],
    )


class PgFailedTurnsRepo:
    """asyncpg-backed ``FailedTurnsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def append(self, failed: FailedTurn) -> FailedTurn:
        explicit_id: UUID | None = failed.id if failed.id != UUID(int=0) else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_INSERT,
                explicit_id,
                failed.tenant_id,
                failed.conversation_id,
                failed.turn_index,
                failed.stage,
                failed.raw_payload,
                failed.error_code,
                failed.error_message,
                failed.request_id,
                failed.retry_count,
                failed.last_retry_at,
            )
        assert row is not None
        return _row_to_failed_turn(row)

    async def list_recent(self, *, limit: int = 50) -> list[FailedTurn]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_SQL_LIST_RECENT, limit)
        return [_row_to_failed_turn(r) for r in rows]
