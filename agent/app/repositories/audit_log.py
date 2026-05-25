"""Concrete ``AuditLogRepo`` over the ``audit_log`` table (BIBLE §D.9).

Append-only — never updated, never deleted. Phase 6 wires the producer
(every PII-touching admin action), Phase 6+ wires the readers (admin UI
"who viewed X" and "what did user Y do").
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import AuditLogEntry
from app.repositories.pg import PgPool

__all__ = ["PgAuditLogRepo"]


_COLS = (
    "id, tenant_id, actor, action, resource_type, resource_id, " "metadata, request_id, created_at"
)

_SQL_INSERT = (
    "INSERT INTO audit_log (id, tenant_id, actor, action, resource_type, "
    "resource_id, metadata, request_id) VALUES ("
    "COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, $8) "
    "RETURNING " + _COLS
)
_SQL_LIST_FOR_ACTOR = (
    "SELECT " + _COLS + " FROM audit_log " "WHERE actor = $1 ORDER BY created_at DESC LIMIT $2"
)


def _row_to_audit_entry(row: asyncpg.Record) -> AuditLogEntry:
    return AuditLogEntry(
        id=row["id"],
        tenant_id=row["tenant_id"],
        actor=row["actor"],
        action=row["action"],
        resource_type=row["resource_type"],
        resource_id=row["resource_id"],
        metadata=row["metadata"],
        request_id=row["request_id"],
        created_at=row["created_at"],
    )


class PgAuditLogRepo:
    """asyncpg-backed ``AuditLogRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry:
        explicit_id: UUID | None = entry.id if entry.id != UUID(int=0) else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_INSERT,
                explicit_id,
                entry.tenant_id,
                entry.actor,
                entry.action,
                entry.resource_type,
                entry.resource_id,
                entry.metadata,
                entry.request_id,
            )
        assert row is not None
        return _row_to_audit_entry(row)

    async def list_for_actor(
        self,
        actor: str,
        *,
        limit: int = 100,
    ) -> list[AuditLogEntry]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_SQL_LIST_FOR_ACTOR, actor, limit)
        return [_row_to_audit_entry(r) for r in rows]
