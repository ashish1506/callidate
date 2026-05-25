"""Disk-backed prompt registry (BIBLE §D.2, §F Phase 7.1).

On boot the registry walks ``prompts_dir/*.md``, sha256-hashes each file's
content, and UPSERTs ``(hash, scenario_id, content)`` into the §D.2
``prompt_versions`` table via :class:`PgPromptsRepo`. The filename stem
(``candidate_screening.md`` → ``candidate_screening``) is the
``scenario_id`` — that mirrors ``db/seed.sql``'s ``scenarios.prompt_path``
column, so a typo'd filename trips the §D foreign key at boot rather than
silently shipping the wrong prompt.

``bootstrap`` caches the per-scenario :class:`PromptVersion` it pinned so
``load(scenario_id)`` is an in-memory lookup on the per-job hot path —
no DB round-trip per session start. The cache is replaced atomically
(walk all files → upsert all rows → swap), so a partial walk does not
leave a half-populated map visible to ``load``.

Content addressing keeps history intact. Two boots with the same prompt
content collide harmlessly on the ``hash`` PK (the repo's ``ON CONFLICT
DO NOTHING`` path); editing a prompt then restarting writes a *new* row
with the new hash while the old row stays addressable through
``PgPromptsRepo.get_by_hash``. That property is what lets old
``conversations`` rows resolve their pinned prompt content even after the
on-disk file moved on.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import structlog

from app.domain.models import PromptVersion
from app.repositories.prompts import PgPromptsRepo

__all__ = ["DEFAULT_PROMPTS_DIR", "PromptRegistry", "PromptRegistryError"]

_log = structlog.get_logger("app.services.prompt_registry")

# ``agent/app/services/prompt_registry.py`` → ``parents[2]`` = ``agent/``.
# Inside the runtime image the same resolution lands on ``/app/prompts``
# because the Dockerfile builds from the ``agent/`` context.
DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


class PromptRegistryError(RuntimeError):
    """Raised when the registry cannot bootstrap or resolve a prompt."""


class PromptRegistry:
    """Resolve a ``scenario_id`` → :class:`PromptVersion` against disk + DB."""

    __slots__ = ("_prompts_dir", "_repo", "_latest")

    def __init__(self, *, prompts_dir: Path, prompts: PgPromptsRepo) -> None:
        self._prompts_dir = prompts_dir
        self._repo = prompts
        self._latest: dict[str, PromptVersion] = {}

    async def bootstrap(self) -> None:
        """Walk ``prompts_dir/*.md``, hash + upsert each, cache latest per scenario.

        Idempotent across reboots whose on-disk content is unchanged: the
        repo's ``ON CONFLICT (hash) DO NOTHING`` path makes a re-run a no-op
        as far as ``prompt_versions`` row count is concerned. After a prompt
        edit, the new ``hash`` collides with no existing row so a fresh row
        is INSERTed — bumping the row count for that ``scenario_id`` is what
        the §F Phase 7.1 DoD assertion in the task brief observes.
        """
        if not self._prompts_dir.is_dir():
            raise PromptRegistryError(f"prompts directory not found: {self._prompts_dir}")

        # ``sorted`` so the boot log is deterministic across machines —
        # otherwise glob order varies with the underlying filesystem.
        files = sorted(self._prompts_dir.glob("*.md"))
        if not files:
            raise PromptRegistryError(f"no *.md prompts found in {self._prompts_dir}")

        latest: dict[str, PromptVersion] = {}
        for path in files:
            scenario_id = path.stem
            content = path.read_text(encoding="utf-8")
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()

            row = await self._repo.upsert(
                PromptVersion(
                    hash=digest,
                    scenario_id=scenario_id,
                    content=content,
                ),
            )
            latest[scenario_id] = row
            _log.info(
                "prompts.registered",
                scenario_id=scenario_id,
                prompt_hash=digest,
                prompt_chars=len(content),
                path=str(path),
            )

        # Atomic swap: a partial walk that raised mid-loop leaves the
        # previous cache untouched. Tests rely on this when they
        # re-bootstrap against an edited file and expect the new hash
        # to replace the old one in a single assignment.
        self._latest = latest

    async def load(self, scenario_id: str) -> PromptVersion:
        """Return the bootstrap-pinned :class:`PromptVersion` for ``scenario_id``.

        Look-up is in-memory — the registry caches the upserted row during
        ``bootstrap`` so the per-job entrypoint pays no DB cost at session
        start. An unknown ``scenario_id`` raises :class:`PromptRegistryError`
        rather than returning ``None`` so a missing prompt file surfaces as
        a loud boot-time failure (the agent cannot serve a session whose
        scenario has no prompt).
        """
        try:
            return self._latest[scenario_id]
        except KeyError as exc:
            raise PromptRegistryError(
                f"no prompt registered for scenario_id={scenario_id!r}; "
                "did bootstrap() find this scenario's .md file?"
            ) from exc
