"""Concrete ``ModelRunsRepo`` over the ``model_runs`` table (BIBLE §D.7).

Append-only — one row per LLM invocation. Used for A/B comparisons
(``idx_model_runs_model`` covers the ``model_name, model_revision`` filter)
and per-prompt analytics (``idx_model_runs_prompt_hash``).
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.domain.models import ModelRun
from app.repositories.pg import PgPool

__all__ = ["PgModelRunsRepo"]


_COLS = (
    "id, tenant_id, turn_id, model_name, model_revision, prompt_hash, "
    "temperature, top_p, seed, input_tokens, output_tokens, "
    "cost_estimate_inr, created_at"
)

_SQL_INSERT = (
    "INSERT INTO model_runs (id, tenant_id, turn_id, model_name, "
    "model_revision, prompt_hash, temperature, top_p, seed, input_tokens, "
    "output_tokens, cost_estimate_inr) VALUES ("
    "COALESCE($1, uuid_generate_v4()), $2, $3, $4, $5, $6, $7, $8, $9, "
    "$10, $11, $12) "
    "RETURNING " + _COLS
)
_SQL_LIST_FOR_TURN = (
    "SELECT " + _COLS + " FROM model_runs " "WHERE turn_id = $1 ORDER BY created_at"
)


def _row_to_model_run(row: asyncpg.Record) -> ModelRun:
    return ModelRun(
        id=row["id"],
        tenant_id=row["tenant_id"],
        turn_id=row["turn_id"],
        model_name=row["model_name"],
        model_revision=row["model_revision"],
        prompt_hash=row["prompt_hash"],
        temperature=row["temperature"],
        top_p=row["top_p"],
        seed=row["seed"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cost_estimate_inr=row["cost_estimate_inr"],
        created_at=row["created_at"],
    )


class PgModelRunsRepo:
    """asyncpg-backed ``ModelRunsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def create(
        self,
        run: ModelRun,
        *,
        conn: asyncpg.Connection | None = None,
    ) -> ModelRun:
        """INSERT a model_runs row; reuse ``conn`` to share an outer transaction.

        Mirrors :meth:`app.repositories.turns.PgTurnsRepo.create` — Stage
        4.4 threads a shared connection through so the persister can
        write ``turns`` + ``model_runs`` atomically. Without ``conn``
        the repo falls back to its own pool checkout (BIBLE §C.6).
        """
        explicit_id: UUID | None = run.id if run.id != UUID(int=0) else None
        if conn is not None:
            row = await self._insert(conn, run, explicit_id)
        else:
            async with self._pool.acquire() as own_conn:
                row = await self._insert(own_conn, run, explicit_id)
        assert row is not None
        return _row_to_model_run(row)

    @staticmethod
    async def _insert(
        conn: asyncpg.Connection,
        run: ModelRun,
        explicit_id: UUID | None,
    ) -> asyncpg.Record | None:
        """One INSERT … RETURNING; factored so both ``create`` paths share it."""
        return await conn.fetchrow(
            _SQL_INSERT,
            explicit_id,
            run.tenant_id,
            run.turn_id,
            run.model_name,
            run.model_revision,
            run.prompt_hash,
            run.temperature,
            run.top_p,
            run.seed,
            run.input_tokens,
            run.output_tokens,
            run.cost_estimate_inr,
        )

    async def list_for_turn(self, turn_id: UUID) -> list[ModelRun]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_SQL_LIST_FOR_TURN, turn_id)
        return [_row_to_model_run(r) for r in rows]
