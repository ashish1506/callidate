"""Concrete ``EventsRepo`` over the ``events`` table (BIBLE §D.6).

Append-only — no updates, no soft-delete. The table is the §C.5 replay
surface, so deleting rows would destroy debugging context. Retention is
managed at the table level (Phase 9 ``DATA_RETENTION.md``).

``payload`` is JSONB; the pool's connection-init callback registers the
``jsonb ↔ dict`` codec so we pass / receive plain Python dicts here.
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import Event
from app.repositories.pg import PgPool

__all__ = ["PgEventsRepo"]


_COLS = "id, tenant_id, conversation_id, turn_id, type, payload, created_at"

_SQL_INSERT = (
    "INSERT INTO events (id, tenant_id, conversation_id, turn_id, type, payload) "
    "VALUES (COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6) "
    "RETURNING " + _COLS
)
_SQL_LIST_FOR_CONVERSATION = (
    "SELECT " + _COLS + " FROM events " "WHERE conversation_id = $1 " "ORDER BY created_at LIMIT $2"
)


def _row_to_event(row: asyncpg.Record) -> Event:
    return Event(
        id=row["id"],
        tenant_id=row["tenant_id"],
        conversation_id=row["conversation_id"],
        turn_id=row["turn_id"],
        type=row["type"],
        payload=row["payload"],
        created_at=row["created_at"],
    )


class PgEventsRepo:
    """asyncpg-backed ``EventsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def append(self, event: Event) -> Event:
        explicit_id: UUID | None = event.id if event.id != UUID(int=0) else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_INSERT,
                explicit_id,
                event.tenant_id,
                event.conversation_id,
                event.turn_id,
                event.type,
                event.payload,
            )
        assert row is not None
        return _row_to_event(row)

    async def list_for_conversation(
        self,
        conversation_id: UUID,
        *,
        limit: int = 500,
    ) -> list[Event]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                _SQL_LIST_FOR_CONVERSATION,
                conversation_id,
                limit,
            )
        return [_row_to_event(r) for r in rows]
