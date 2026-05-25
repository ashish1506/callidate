"""Repository ``Protocol``s — one per BIBLE §D table.

Why ``Protocol`` and not an ABC: services depend on the *shape* of a
repo (which methods it exposes), not on a particular asyncpg-backed
implementation. Phase 3+ tests will pass in-memory fakes that match the
same protocol without inheriting from anything. Mypy still type-checks
the call sites because protocols are structurally typed.

Method surface (kept tight on purpose). Each protocol enumerates *only*
the methods the agent actually uses today — soft-delete on the three
soft-deletable tables, cursor pagination on conversations, append-only
on telemetry tables. New methods are added when a real call site needs
them; speculative breadth here would mean fakes have to mock more than
they exercise.

Return-shape conventions:

  * ``create(...) -> T`` returns the freshly persisted dataclass with
    server-generated columns filled (UUID, ``created_at``).
  * ``get_by_id(...) -> T | None`` returns ``None`` for "not found";
    repositories never raise on the empty path so callers can opt
    between 404-style and "create if missing" behaviour at the API
    boundary.
  * ``list_cursor(cursor, limit, filters) -> tuple[list[T], str | None]``
    returns a page plus the opaque next-cursor (``None`` on the last
    page). BIBLE §C.9 — base64 of ``(timestamp, id)``; the concrete
    repo owns the encoding.
  * ``soft_delete(id) -> bool`` returns ``True`` if a live row was
    flipped to deleted, ``False`` if nothing changed (id missing or
    already deleted). The boolean is what an HTTP handler turns into
    a 204 vs 404.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

import asyncpg

from app.domain.models import (
    AuditLogEntry,
    Conversation,
    Event,
    FailedTurn,
    Feedback,
    ModelRun,
    PromptVersion,
    Scenario,
    Turn,
)

__all__ = [
    "AuditLogRepo",
    "ConversationsRepo",
    "EventsRepo",
    "FailedTurnsRepo",
    "FeedbackRepo",
    "ModelRunsRepo",
    "PromptsRepo",
    "ScenariosRepo",
    "TurnsRepo",
]


class ScenariosRepo(Protocol):
    """Seed-catalogue reads + admin metadata edits.

    Scenarios are inserted by ``db/seed.sql`` (BIBLE §F); the repo only
    exposes read/update paths. ``soft_delete`` exists for the admin
    "retire scenario" flow in Phase 6.
    """

    async def get_by_id(self, scenario_id: str) -> Scenario | None: ...

    async def list_active(self) -> list[Scenario]: ...

    async def update(
        self,
        scenario_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        prompt_path: str | None = None,
        default_speaker: str | None = None,
    ) -> Scenario | None: ...

    async def soft_delete(self, scenario_id: str) -> bool: ...


class PromptsRepo(Protocol):
    """Content-addressed prompt store.

    The hash is computed by the caller (see ``app.services.prompt_registry``
    in Phase 3). ``upsert`` is the standard insert path — the natural
    duplicate (same content → same hash) just no-ops on conflict.
    """

    async def upsert(self, prompt: PromptVersion) -> PromptVersion: ...

    async def get_by_hash(self, prompt_hash: str) -> PromptVersion | None: ...

    async def list_for_scenario(
        self,
        scenario_id: str,
        *,
        limit: int = 50,
    ) -> list[PromptVersion]: ...


class ConversationsRepo(Protocol):
    """One row per voice session.

    Cursor pagination per BIBLE §C.9: opaque base64 of ``(started_at, id)``.
    Filters supported in v1-local: ``scenario_id``, ``tester_name``,
    ``include_in_training``. Adding a filter requires both an index entry
    in the migration (BIBLE §C.6 index discipline) and a new column in
    ``ConversationFilters`` below.
    """

    async def create(self, conversation: Conversation) -> Conversation: ...

    async def get_by_id(self, conversation_id: UUID) -> Conversation | None: ...

    async def update(
        self,
        conversation_id: UUID,
        *,
        ended_at: datetime | None = None,
        overall_rating: int | None = None,
        notes: str | None = None,
        include_in_training: bool | None = None,
        excluded_reason: str | None = None,
    ) -> Conversation | None: ...

    async def soft_delete(self, conversation_id: UUID) -> bool: ...

    async def list_cursor(
        self,
        cursor: str | None,
        limit: int,
        filters: dict[str, Any] | None = None,
    ) -> tuple[list[Conversation], str | None]: ...


class TurnsRepo(Protocol):
    """One row per request/response pair.

    ``create`` rejects duplicate ``(conversation_id, turn_index)`` via the
    §D unique constraint (asyncpg raises ``UniqueViolationError``). The
    repo passes that through as-is — the service layer maps it onto a
    domain-level retry-or-skip decision.

    ``create(..., conn=...)`` lets the caller (Stage 4.4 persister)
    thread a shared asyncpg connection so the ``turns`` + ``model_runs``
    INSERT pair sits inside one transaction (BIBLE §C.6).
    """

    async def create(
        self,
        turn: Turn,
        *,
        conn: asyncpg.Connection | None = ...,
    ) -> Turn: ...

    async def get_by_id(self, turn_id: UUID) -> Turn | None: ...

    async def list_for_conversation(
        self,
        conversation_id: UUID,
    ) -> list[Turn]: ...

    async def soft_delete(self, turn_id: UUID) -> bool: ...


class FeedbackRepo(Protocol):
    """Per-turn rating store (tester + admin).

    ``upsert_for_source`` is the only write path — the partial unique
    index ``uq_feedback_turn_source`` (§D) guarantees one live row per
    ``(turn_id, source)``; the repository UPSERTs onto that and updates
    ``updated_at`` so the audit trail survives.
    """

    async def upsert_for_source(self, feedback: Feedback) -> Feedback: ...

    async def get_for_turn(
        self,
        turn_id: UUID,
        *,
        source: str | None = None,
    ) -> list[Feedback]: ...

    async def soft_delete(self, feedback_id: UUID) -> bool: ...


class EventsRepo(Protocol):
    """Append-only telemetry stream — no updates, no deletes."""

    async def append(self, event: Event) -> Event: ...

    async def list_for_conversation(
        self,
        conversation_id: UUID,
        *,
        limit: int = 500,
    ) -> list[Event]: ...


class ModelRunsRepo(Protocol):
    """One row per LLM invocation (A/B + cost tracking, append-only).

    ``create(..., conn=...)`` mirrors :class:`TurnsRepo.create` — Stage
    4.4's persister threads its open transaction through both repos so
    a single FK-rooted ``BEGIN/COMMIT`` covers the turn + the model_run
    row that references it.
    """

    async def create(
        self,
        run: ModelRun,
        *,
        conn: asyncpg.Connection | None = ...,
    ) -> ModelRun: ...

    async def list_for_turn(self, turn_id: UUID) -> list[ModelRun]: ...


class FailedTurnsRepo(Protocol):
    """Dead-letter queue — Phase 4 wires the producer; admin reads in Phase 6."""

    async def append(self, failed: FailedTurn) -> FailedTurn: ...

    async def list_recent(self, *, limit: int = 50) -> list[FailedTurn]: ...


class AuditLogRepo(Protocol):
    """PII access trail — append-only, never edited or soft-deleted."""

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry: ...

    async def list_for_actor(
        self,
        actor: str,
        *,
        limit: int = 100,
    ) -> list[AuditLogEntry]: ...
