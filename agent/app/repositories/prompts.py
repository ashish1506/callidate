"""Concrete ``PromptsRepo`` over the ``prompt_versions`` table (BIBLE §D.2).

Content-addressed — the ``hash`` PK is the sha256 of ``content``. Two
inserts of the same prompt collide harmlessly on the PK; ``upsert`` uses
``ON CONFLICT DO NOTHING`` and then refetches so the caller still gets
the persisted row back.
"""

from __future__ import annotations

import asyncpg

from app.domain.models import PromptVersion
from app.repositories.pg import PgPool

__all__ = ["PgPromptsRepo"]


def _row_to_prompt(row: asyncpg.Record) -> PromptVersion:
    return PromptVersion(
        hash=row["hash"],
        scenario_id=row["scenario_id"],
        content=row["content"],
        created_at=row["created_at"],
    )


class PgPromptsRepo:
    """asyncpg-backed ``PromptsRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def upsert(self, prompt: PromptVersion) -> PromptVersion:
        # ``DO NOTHING`` + ``RETURNING`` skips the RETURNING row on conflict,
        # so we follow up with a SELECT on the no-row path. Net cost is one
        # round trip in the common (new-content) case and two on duplicate.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO prompt_versions (hash, scenario_id, content) "
                "VALUES ($1, $2, $3) ON CONFLICT (hash) DO NOTHING "
                "RETURNING hash, scenario_id, content, created_at",
                prompt.hash,
                prompt.scenario_id,
                prompt.content,
            )
            if row is None:
                row = await conn.fetchrow(
                    "SELECT hash, scenario_id, content, created_at "
                    "FROM prompt_versions WHERE hash = $1",
                    prompt.hash,
                )
        assert row is not None  # at least one of the two paths returns a row
        return _row_to_prompt(row)

    async def get_by_hash(self, prompt_hash: str) -> PromptVersion | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT hash, scenario_id, content, created_at "
                "FROM prompt_versions WHERE hash = $1",
                prompt_hash,
            )
        return _row_to_prompt(row) if row else None

    async def list_for_scenario(
        self,
        scenario_id: str,
        *,
        limit: int = 50,
    ) -> list[PromptVersion]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT hash, scenario_id, content, created_at "
                "FROM prompt_versions WHERE scenario_id = $1 "
                "ORDER BY created_at DESC LIMIT $2",
                scenario_id,
                limit,
            )
        return [_row_to_prompt(r) for r in rows]
