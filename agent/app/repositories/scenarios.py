"""Concrete ``ScenariosRepo`` over the ``scenarios`` table (BIBLE §D.1).

Scenarios are written by ``db/seed.sql`` (BIBLE §F) on volume init; this
repo is read-mostly + admin-edit. All queries filter ``deleted_at IS NULL``
unless explicitly listed as "all rows" (none today).
"""

from __future__ import annotations

import asyncpg

from app.domain.models import Scenario
from app.repositories.pg import PgPool

__all__ = ["PgScenariosRepo"]


def _row_to_scenario(row: asyncpg.Record) -> Scenario:
    """Hydrate one ``scenarios`` row into the frozen dataclass."""
    return Scenario(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        prompt_path=row["prompt_path"],
        default_speaker=row["default_speaker"],
        default_pace=row["default_pace"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
    )


class PgScenariosRepo:
    """asyncpg-backed ``ScenariosRepo`` implementation."""

    def __init__(self, pool: PgPool) -> None:
        self._pool = pool

    async def get_by_id(self, scenario_id: str) -> Scenario | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, name, description, prompt_path, default_speaker, "
                "default_pace, created_at, updated_at, deleted_at "
                "FROM scenarios WHERE id = $1 AND deleted_at IS NULL",
                scenario_id,
            )
        return _row_to_scenario(row) if row else None

    async def list_active(self) -> list[Scenario]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, name, description, prompt_path, default_speaker, "
                "default_pace, created_at, updated_at, deleted_at "
                "FROM scenarios WHERE deleted_at IS NULL ORDER BY id"
            )
        return [_row_to_scenario(r) for r in rows]

    async def update(
        self,
        scenario_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        prompt_path: str | None = None,
        default_speaker: str | None = None,
    ) -> Scenario | None:
        # COALESCE($N, col) → "leave column untouched if caller passed None".
        # Reaches every nullable field in a single round trip; the alternative
        # (build a dynamic SET clause) would need string concatenation.
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE scenarios SET "
                "name = COALESCE($2, name), "
                "description = COALESCE($3, description), "
                "prompt_path = COALESCE($4, prompt_path), "
                "default_speaker = COALESCE($5, default_speaker), "
                "updated_at = NOW() "
                "WHERE id = $1 AND deleted_at IS NULL "
                "RETURNING id, name, description, prompt_path, default_speaker, "
                "default_pace, created_at, updated_at, deleted_at",
                scenario_id,
                name,
                description,
                prompt_path,
                default_speaker,
            )
        return _row_to_scenario(row) if row else None

    async def soft_delete(self, scenario_id: str) -> bool:
        async with self._pool.acquire() as conn:
            result: str = await conn.execute(
                "UPDATE scenarios SET deleted_at = NOW(), updated_at = NOW() "
                "WHERE id = $1 AND deleted_at IS NULL",
                scenario_id,
            )
        # asyncpg's ``execute`` returns the command tag (e.g. "UPDATE 1").
        # Splitting on whitespace and reading the last token is the
        # documented way to get the row count.
        return bool(result.split()[-1] != "0")
