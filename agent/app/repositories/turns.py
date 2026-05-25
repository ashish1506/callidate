"""Concrete ``TurnsRepo`` over the ``turns`` table (BIBLE §D.4).

Turns are append-once-per-(conversation, index): the §D
``UNIQUE(conversation_id, turn_index)`` constraint rejects duplicates so a
retry of the same logical turn collides as ``UniqueViolationError`` instead
of silently double-writing. The repository passes that exception through
unchanged — the service layer (Phase 3) maps it onto a domain decision
(retry vs skip vs dead-letter).
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import Turn
from app.repositories.pg import PgPool

__all__ = ["PgTurnsRepo"]


_COLS = (
    "id, tenant_id, conversation_id, turn_index, user_audio_url, "
    "user_transcript, llm_response, tts_audio_url, stt_latency_ms, "
    "llm_latency_ms, tts_latency_ms, total_latency_ms, "
    "sarvam_stt_request_id, sarvam_tts_request_id, "
    "stt_audio_sec, tts_char_count, sarvam_stt_cost_inr, sarvam_tts_cost_inr, "
    "include_in_training, created_at, updated_at, deleted_at"
)

_SQL_INSERT = (
    "INSERT INTO turns (id, tenant_id, conversation_id, turn_index, "
    "user_audio_url, user_transcript, llm_response, tts_audio_url, "
    "stt_latency_ms, llm_latency_ms, tts_latency_ms, total_latency_ms, "
    "sarvam_stt_request_id, sarvam_tts_request_id, "
    "stt_audio_sec, tts_char_count, sarvam_stt_cost_inr, sarvam_tts_cost_inr, "
    "include_in_training) "
    "VALUES (COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, "
    "$8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19) "
    "RETURNING " + _COLS
)
_SQL_GET_BY_ID = "SELECT " + _COLS + " FROM turns " "WHERE id = $1 AND deleted_at IS NULL"
_SQL_LIST_FOR_CONVERSATION = (
    "SELECT " + _COLS + " FROM turns "
    "WHERE conversation_id = $1 AND deleted_at IS NULL "
    "ORDER BY turn_index"
)
_SQL_SOFT_DELETE = (
    "UPDATE turns SET deleted_at = NOW(), updated_at = NOW() "
    "WHERE id = $1 AND deleted_at IS NULL"
)
# Phase 6.3 admin curation — flip ``include_in_training`` for a single turn.
# Returns the post-update row so the route handler can echo the new state
# back to the BFF without a second SELECT. ``deleted_at IS NULL`` keeps the
# update inert on soft-deleted turns — a turn the tester has withdrawn
# consent on cannot be re-curated.
_SQL_UPDATE_INCLUDE_IN_TRAINING = (
    "UPDATE turns SET "
    "include_in_training = $2, "
    "updated_at = NOW() "
    "WHERE id = $1 AND deleted_at IS NULL "
    "RETURNING " + _COLS
)


def _row_to_turn(row: asyncpg.Record) -> Turn:
    return Turn(
        id=row["id"],
        tenant_id=row["tenant_id"],
        conversation_id=row["conversation_id"],
        turn_index=row["turn_index"],
        user_audio_url=row["user_audio_url"],
        user_transcript=row["user_transcript"],
        llm_response=row["llm_response"],
        tts_audio_url=row["tts_audio_url"],
        stt_latency_ms=row["stt_latency_ms"],
        llm_latency_ms=row["llm_latency_ms"],
        tts_latency_ms=row["tts_latency_ms"],
        total_latency_ms=row["total_latency_ms"],
        sarvam_stt_request_id=row["sarvam_stt_request_id"],
        sarvam_tts_request_id=row["sarvam_tts_request_id"],
        stt_audio_sec=row["stt_audio_sec"],
        tts_char_count=row["tts_char_count"],
        sarvam_stt_cost_inr=row["sarvam_stt_cost_inr"],
        sarvam_tts_cost_inr=row["sarvam_tts_cost_inr"],
        include_in_training=row["include_in_training"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
    )


class PgTurnsRepo:
    """asyncpg-backed ``TurnsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def create(
        self,
        turn: Turn,
        *,
        conn: asyncpg.Connection | None = None,
    ) -> Turn:
        """INSERT a turn row; reuse ``conn`` to participate in an outer transaction.

        Without ``conn`` the repo acquires its own connection from the
        pool (the historical Stage 2.6 path). Stage 4.4 threads a shared
        connection through so the ``turns`` + ``model_runs`` INSERT pair
        can sit inside one ``BEGIN/COMMIT`` envelope (BIBLE §C.6 / §D.7
        — model_runs.turn_id is FK to turns(id)).
        """
        explicit_id: UUID | None = turn.id if turn.id != UUID(int=0) else None
        if conn is not None:
            row = await self._insert(conn, turn, explicit_id)
        else:
            async with self._pool.acquire() as own_conn:
                row = await self._insert(own_conn, turn, explicit_id)
        assert row is not None
        return _row_to_turn(row)

    @staticmethod
    async def _insert(
        conn: asyncpg.Connection,
        turn: Turn,
        explicit_id: UUID | None,
    ) -> asyncpg.Record | None:
        """One INSERT … RETURNING; factored so both ``create`` paths share it."""
        return await conn.fetchrow(
            _SQL_INSERT,
            explicit_id,
            turn.tenant_id,
            turn.conversation_id,
            turn.turn_index,
            turn.user_audio_url,
            turn.user_transcript,
            turn.llm_response,
            turn.tts_audio_url,
            turn.stt_latency_ms,
            turn.llm_latency_ms,
            turn.tts_latency_ms,
            turn.total_latency_ms,
            turn.sarvam_stt_request_id,
            turn.sarvam_tts_request_id,
            turn.stt_audio_sec,
            turn.tts_char_count,
            turn.sarvam_stt_cost_inr,
            turn.sarvam_tts_cost_inr,
            turn.include_in_training,
        )

    async def get_by_id(self, turn_id: UUID) -> Turn | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(_SQL_GET_BY_ID, turn_id)
        return _row_to_turn(row) if row else None

    async def list_for_conversation(self, conversation_id: UUID) -> list[Turn]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_SQL_LIST_FOR_CONVERSATION, conversation_id)
        return [_row_to_turn(r) for r in rows]

    async def soft_delete(self, turn_id: UUID) -> bool:
        async with self._pool.acquire() as conn:
            result: str = await conn.execute(_SQL_SOFT_DELETE, turn_id)
        return bool(result.split()[-1] != "0")

    async def update_include_in_training(
        self,
        turn_id: UUID,
        include_in_training: bool,
    ) -> Turn | None:
        """Flip ``include_in_training`` on a single turn (Phase 6.3).

        Returns the post-update row (so the admin route can echo the new
        state back to the BFF in one round-trip) or ``None`` when the id
        does not match a live row. The route handler maps ``None`` onto a
        404 via :class:`NotFoundError`.

        ``excluded_reason`` is intentionally NOT persisted here — the
        ``turns`` table has no such column (BIBLE §D.4 — only
        ``conversations`` carries it because the §D CHECK constraint only
        applies there). The reason still flows into the
        ``audit_log.metadata`` payload so the curation rationale lives
        somewhere queryable.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_UPDATE_INCLUDE_IN_TRAINING,
                turn_id,
                include_in_training,
            )
        return _row_to_turn(row) if row else None
