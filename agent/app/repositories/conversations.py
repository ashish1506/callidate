"""Concrete ``ConversationsRepo`` over the ``conversations`` table (BIBLE §D.3).

Cursor pagination follows BIBLE §C.9: an opaque base64-encoded JSON tuple
``(started_at, id)`` is used as a keyset cursor. Two design points worth
noting:

  * **Keyset, not offset.** OFFSET is forbidden by §C.9 because rows shift
    under it (a new conversation inserted between page requests slides
    everyone down by one). A keyset over ``(started_at DESC, id DESC)``
    is stable under inserts and supported by ``idx_conversations_tenant_started``.
  * **Opaque shape.** Callers receive the cursor as a base64 string and
    pass it back unchanged. The encoding can evolve (e.g. add a tenant
    discriminator in Phase 9) without an API version bump.

The §D table has no ``created_at`` — the natural ordering timestamp is
``started_at``. §C.9 names ``created_at`` generically; we substitute the
actual column with the same intent (record creation time).

f-string SQL is forbidden by BIBLE §C.4 — every query string in this
module is a plain literal so the grep gate stays green. Sharing column
lists across statements is done with concatenation, not interpolation.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg

from app.domain.models import Conversation
from app.repositories.pg import PgPool

__all__ = ["PgConversationsRepo"]


# Column list reused by every read so the row → dataclass mapping is keyed
# off the same order in every method. Single source of truth for the SELECT
# projection (BIBLE §C.4 — keep SQL strings auditable).
_COLS = (
    "id, tenant_id, scenario_id, tester_name, model_version, prompt_version, "
    "livekit_room, started_at, ended_at, overall_rating, notes, "
    "include_in_training, excluded_reason, created_by, updated_at, deleted_at"
)

# Fully assembled statements — kept at module scope as literals (concat with
# ``+`` not f-strings) so the §C.4 grep gate doesn't trip and a code review
# can audit each query in one place.
_SQL_INSERT = (
    "INSERT INTO conversations (id, tenant_id, scenario_id, tester_name, "
    "model_version, prompt_version, livekit_room, started_at, ended_at, "
    "overall_rating, notes, include_in_training, excluded_reason, created_by) "
    "VALUES (COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, "
    "COALESCE($8, NOW()), $9, $10, $11, $12, $13, $14) "
    "RETURNING " + _COLS
)
_SQL_GET_BY_ID = "SELECT " + _COLS + " FROM conversations " "WHERE id = $1 AND deleted_at IS NULL"
_SQL_UPDATE = (
    "UPDATE conversations SET "
    "ended_at = COALESCE($2, ended_at), "
    "overall_rating = COALESCE($3, overall_rating), "
    "notes = COALESCE($4, notes), "
    "include_in_training = COALESCE($5, include_in_training), "
    "excluded_reason = COALESCE($6, excluded_reason), "
    "updated_at = NOW() "
    "WHERE id = $1 AND deleted_at IS NULL "
    "RETURNING " + _COLS
)
_SQL_SOFT_DELETE = (
    "UPDATE conversations SET deleted_at = NOW(), updated_at = NOW() "
    "WHERE id = $1 AND deleted_at IS NULL"
)
_SQL_LIST_CURSOR = (
    "SELECT " + _COLS + " FROM conversations "
    "WHERE deleted_at IS NULL "
    "AND ($1::varchar IS NULL OR scenario_id = $1) "
    "AND ($2::varchar IS NULL OR tester_name = $2) "
    "AND ($3::boolean IS NULL OR include_in_training = $3) "
    "AND ($4::timestamptz IS NULL "
    "     OR (started_at, id) < ($4::timestamptz, $5::uuid)) "
    "ORDER BY started_at DESC, id DESC LIMIT $6"
)


def _row_to_conversation(row: asyncpg.Record) -> Conversation:
    return Conversation(
        id=row["id"],
        tenant_id=row["tenant_id"],
        scenario_id=row["scenario_id"],
        tester_name=row["tester_name"],
        model_version=row["model_version"],
        prompt_version=row["prompt_version"],
        livekit_room=row["livekit_room"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        overall_rating=row["overall_rating"],
        notes=row["notes"],
        include_in_training=row["include_in_training"],
        excluded_reason=row["excluded_reason"],
        created_by=row["created_by"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
    )


def _encode_cursor(started_at: datetime, conversation_id: UUID) -> str:
    """Base64-encode a ``(started_at, id)`` tuple as the opaque next-cursor.

    JSON is used over a struct format so a future evolution (extra fields,
    tenant scoping) is additive — old clients that decoded the previous
    shape simply ignore the new keys.
    """
    payload = json.dumps(
        {"started_at": started_at.isoformat(), "id": str(conversation_id)},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    """Reverse of ``_encode_cursor``; raises ``ValueError`` on malformed input.

    The repository does not catch — the API boundary (Phase 6 admin route)
    will translate to a ``ValidationError`` so a tampered cursor surfaces
    as a 400, not a 500.
    """
    payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    return datetime.fromisoformat(payload["started_at"]), UUID(payload["id"])


class PgConversationsRepo:
    """asyncpg-backed ``ConversationsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def create(self, conversation: Conversation) -> Conversation:
        # ``id`` is typed as required on the dataclass, but the canonical
        # insert path lets the DB pick the UUID via ``uuid_generate_v4()``.
        # We treat the all-zeros UUID as "use DB default"; an explicit
        # non-zero ``id`` (idempotency-key path, Phase 5) is forwarded and
        # the §D PK uniqueness surfaces accidental reuse.
        explicit_id: UUID | None = conversation.id if conversation.id != UUID(int=0) else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_INSERT,
                explicit_id,
                conversation.tenant_id,
                conversation.scenario_id,
                conversation.tester_name,
                conversation.model_version,
                conversation.prompt_version,
                conversation.livekit_room,
                conversation.started_at,
                conversation.ended_at,
                conversation.overall_rating,
                conversation.notes,
                conversation.include_in_training,
                conversation.excluded_reason,
                conversation.created_by,
            )
        assert row is not None  # INSERT … RETURNING always produces one row
        return _row_to_conversation(row)

    async def get_by_id(self, conversation_id: UUID) -> Conversation | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(_SQL_GET_BY_ID, conversation_id)
        return _row_to_conversation(row) if row else None

    async def update(
        self,
        conversation_id: UUID,
        *,
        ended_at: datetime | None = None,
        overall_rating: int | None = None,
        notes: str | None = None,
        include_in_training: bool | None = None,
        excluded_reason: str | None = None,
    ) -> Conversation | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_UPDATE,
                conversation_id,
                ended_at,
                overall_rating,
                notes,
                include_in_training,
                excluded_reason,
            )
        return _row_to_conversation(row) if row else None

    async def soft_delete(self, conversation_id: UUID) -> bool:
        async with self._pool.acquire() as conn:
            result: str = await conn.execute(_SQL_SOFT_DELETE, conversation_id)
        # asyncpg's ``execute`` returns the command tag (e.g. "UPDATE 1").
        # Splitting on whitespace and reading the last token is the
        # documented way to get the row count.
        return bool(result.split()[-1] != "0")

    async def list_cursor(
        self,
        cursor: str | None,
        limit: int,
        filters: dict[str, Any] | None = None,
    ) -> tuple[list[Conversation], str | None]:
        # Cursor → (started_at, id) keyset anchor. NULL = first page; the
        # query treats it as ``(+infinity, +infinity)`` so the ``<`` test
        # is satisfied for every row, returning the head of the table.
        anchor_started_at: datetime | None = None
        anchor_id: UUID | None = None
        if cursor is not None:
            anchor_started_at, anchor_id = _decode_cursor(cursor)

        filters = filters or {}
        scenario_id: str | None = filters.get("scenario_id")
        tester_name: str | None = filters.get("tester_name")
        include_in_training: bool | None = filters.get("include_in_training")

        # Fetch ``limit + 1`` rows so we can tell whether a next page exists
        # without an extra count round-trip. If we got the spare row, slice
        # it off before returning and emit its predecessor as the cursor.
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                _SQL_LIST_CURSOR,
                scenario_id,
                tester_name,
                include_in_training,
                anchor_started_at,
                anchor_id,
                limit + 1,
            )

        has_more = len(rows) > limit
        page = [_row_to_conversation(r) for r in rows[:limit]]
        next_cursor: str | None = None
        if has_more and page:
            tail = page[-1]
            # mypy: ``started_at`` is Optional on the dataclass but every
            # read comes back with a non-NULL value (DB default ``NOW()``).
            assert tail.started_at is not None
            next_cursor = _encode_cursor(tail.started_at, tail.id)
        return page, next_cursor
