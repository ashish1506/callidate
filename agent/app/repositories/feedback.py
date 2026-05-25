"""Concrete ``FeedbackRepo`` over ``turn_feedback`` (BIBLE §D.5).

UPSERT on ``(turn_id, source)`` via the partial unique index
``uq_feedback_turn_source``. Re-rating a turn from the same source
overwrites the previous live row and bumps ``updated_at`` (the audit
trail lives in ``audit_log`` separately — BIBLE §C.6 PII handling).

Two surfaces share the same SQL:

* ``upsert_for_source`` — Phase 2.6 path, takes a fully built ``Feedback``
  dataclass. Used by the integration tests and any service-layer caller
  that already has the domain object in hand.
* ``upsert_feedback`` — Phase 5.7 path, takes loose kwargs that match the
  PROMPTS 5.7 brief verbatim. The HTTP admin route is the only caller in
  Stage 5.7; Stage 6.3 swaps in ``reviewer_id`` for the admin source. Both
  paths funnel into the same private executor so a future schema change
  touches one query string.
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import DEFAULT_TENANT_ID, Feedback
from app.repositories.pg import PgPool

__all__ = ["PgFeedbackRepo"]


_COLS = (
    "id, tenant_id, turn_id, source, reviewer_id, rating, corrected_text, "
    "tag, note, created_at, updated_at, deleted_at"
)

# Conflict target is the partial unique index, so ``ON CONFLICT`` names
# the predicate explicitly (``WHERE deleted_at IS NULL``). Without the
# predicate Postgres can't match the partial index and the statement
# raises ``InvalidColumnReferenceError``.
_SQL_UPSERT = (
    "INSERT INTO turn_feedback (id, tenant_id, turn_id, source, reviewer_id, "
    "rating, corrected_text, tag, note) VALUES ("
    "COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, $8, $9) "
    "ON CONFLICT (turn_id, source) WHERE deleted_at IS NULL DO UPDATE SET "
    "reviewer_id = EXCLUDED.reviewer_id, "
    "rating = EXCLUDED.rating, "
    "corrected_text = EXCLUDED.corrected_text, "
    "tag = EXCLUDED.tag, "
    "note = EXCLUDED.note, "
    "updated_at = NOW() "
    "RETURNING " + _COLS
)

_SQL_GET_FOR_TURN_ALL = (
    "SELECT " + _COLS + " FROM turn_feedback "
    "WHERE turn_id = $1 AND deleted_at IS NULL "
    "ORDER BY source"
)
_SQL_GET_FOR_TURN_BY_SOURCE = (
    "SELECT " + _COLS + " FROM turn_feedback "
    "WHERE turn_id = $1 AND source = $2 AND deleted_at IS NULL"
)
_SQL_SOFT_DELETE = (
    "UPDATE turn_feedback SET deleted_at = NOW(), updated_at = NOW() "
    "WHERE id = $1 AND deleted_at IS NULL"
)


def _row_to_feedback(row: asyncpg.Record) -> Feedback:
    return Feedback(
        id=row["id"],
        tenant_id=row["tenant_id"],
        turn_id=row["turn_id"],
        source=row["source"],
        reviewer_id=row["reviewer_id"],
        rating=row["rating"],
        corrected_text=row["corrected_text"],
        tag=row["tag"],
        note=row["note"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
    )


class PgFeedbackRepo:
    """asyncpg-backed ``FeedbackRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def upsert_for_source(self, feedback: Feedback) -> Feedback:
        explicit_id: UUID | None = feedback.id if feedback.id != UUID(int=0) else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_UPSERT,
                explicit_id,
                feedback.tenant_id,
                feedback.turn_id,
                feedback.source,
                feedback.reviewer_id,
                feedback.rating,
                feedback.corrected_text,
                feedback.tag,
                feedback.note,
            )
        assert row is not None
        return _row_to_feedback(row)

    async def upsert_feedback(
        self,
        *,
        turn_id: UUID,
        source: str,
        reviewer_id: str | None = None,
        rating: int | None = None,
        corrected_text: str | None = None,
        tag: str | None = None,
        note: str | None = None,
        tenant_id: UUID = DEFAULT_TENANT_ID,
    ) -> Feedback:
        """Loose-kwarg variant of :meth:`upsert_for_source` — PROMPTS 5.7 brief.

        The HTTP admin route owns its own request schema (FastAPI/Pydantic
        in Stage 5.7) and doesn't want to build a ``Feedback`` dataclass at
        the call site just to satisfy the repository signature. Same SQL,
        same partial unique index — see the §D index ``uq_feedback_turn_source``
        notes in the module docstring.

        ``source`` is *not* validated here — the §D ``CHECK (source IN
        ('tester','admin'))`` constraint surfaces an invalid value as an
        asyncpg ``CheckViolationError``. Route handlers MUST validate the
        source upstream so the 400 envelope shows a useful message instead
        of the bare DB error.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _SQL_UPSERT,
                None,
                tenant_id,
                turn_id,
                source,
                reviewer_id,
                rating,
                corrected_text,
                tag,
                note,
            )
        assert row is not None
        return _row_to_feedback(row)

    async def upsert_admin_feedback(
        self,
        *,
        turn_id: UUID,
        reviewer_id: str,
        rating: int | None = None,
        corrected_text: str | None = None,
        tag: str | None = None,
        note: str | None = None,
        tenant_id: UUID = DEFAULT_TENANT_ID,
    ) -> Feedback:
        """Admin-source variant — pins ``source='admin'`` and requires
        ``reviewer_id`` (PROMPTS 6.3 brief).

        Same SQL as :meth:`upsert_feedback`, but the source is hard-pinned
        and the ``reviewer_id`` is positional-required so the route layer
        cannot accidentally call this with a ``None`` actor and rely on
        the §D ``CHECK (source <> 'admin' OR reviewer_id IS NOT NULL)``
        to catch the mistake at SQL execution time.

        The partial unique index ``uq_feedback_turn_source`` keeps the
        cardinality at one *live* row per ``(turn_id, source='admin')`` so
        a reviewer re-rating the same turn UPDATEs in place; the previous
        state is reconstructible from the ``audit_log`` row the admin
        route writes alongside.
        """
        if not reviewer_id:
            # Defensive — the §D CHECK would refuse this row anyway, but
            # raising a clear error before the SQL trip keeps the
            # CheckViolationError out of the dashboards.
            raise ValueError("reviewer_id is required for source='admin'")
        return await self.upsert_feedback(
            turn_id=turn_id,
            source="admin",
            reviewer_id=reviewer_id,
            rating=rating,
            corrected_text=corrected_text,
            tag=tag,
            note=note,
            tenant_id=tenant_id,
        )

    async def get_for_turn(
        self,
        turn_id: UUID,
        *,
        source: str | None = None,
    ) -> list[Feedback]:
        async with self._pool.acquire() as conn:
            if source is None:
                rows = await conn.fetch(_SQL_GET_FOR_TURN_ALL, turn_id)
            else:
                rows = await conn.fetch(
                    _SQL_GET_FOR_TURN_BY_SOURCE,
                    turn_id,
                    source,
                )
        return [_row_to_feedback(r) for r in rows]

    async def soft_delete(self, feedback_id: UUID) -> bool:
        async with self._pool.acquire() as conn:
            result: str = await conn.execute(_SQL_SOFT_DELETE, feedback_id)
        return bool(result.split()[-1] != "0")
