"""Frozen dataclasses mirroring the BIBLE §D schema 1:1.

Every record the repository layer (``app.repositories.*``) reads from
Postgres hydrates into one of these dataclasses; every write takes one as
input. The classes are intentionally **frozen** so a row that has been
read once cannot mutate accidentally between handlers — any change goes
back through the repository as an explicit ``update(...)`` call.

Mapping to §D tables (Stage 2.6 names the seven the task spec enumerates,
plus the two operational tables — ``failed_turns`` and ``audit_log`` —
whose repos in Stage 2.6 also need a typed return shape):

  * ``Scenario``         ↔ ``scenarios``        (seed catalogue)
  * ``PromptVersion``    ↔ ``prompt_versions``  (content-addressed)
  * ``Conversation``     ↔ ``conversations``    (one row per voice session)
  * ``Turn``             ↔ ``turns``            (one row per request/response)
  * ``Feedback``         ↔ ``turn_feedback``    (tester + admin ratings)
  * ``Event``            ↔ ``events``           (per-turn structured telemetry)
  * ``ModelRun``         ↔ ``model_runs``       (A/B + cost tracking)
  * ``FailedTurn``       ↔ ``failed_turns``     (dead-letter queue)
  * ``AuditLogEntry``    ↔ ``audit_log``        (PII access trail)

Type choices follow the §D column types: ``UUID`` for ``UUID`` columns,
``Decimal`` for ``NUMERIC`` (lossless), ``int`` for ``SMALLINT``/``INT``/
``BIGINT``, ``datetime`` for ``TIMESTAMPTZ``, ``str`` for ``VARCHAR``/
``TEXT``, and ``dict[str, Any]`` for ``JSONB``. Nullable §D columns use
``X | None`` with a default of ``None`` so insert sites can omit them.

Default-factory pattern. ``tenant_id`` defaults to the §D default tenant
UUID via a module-level constant so every dataclass that carries it picks
up the same value and a future multi-tenant migration is a single-line
edit. ``id`` deliberately has **no default** on the seven UUID-keyed
tables — the DB generates it via ``uuid_generate_v4()``; a repository
``create()`` call reads it back from the ``RETURNING`` clause.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

# §D closing paragraph: every v1-local row sits under the default tenant.
# Multi-tenant migration is additive — the column already exists and is
# NOT NULL, so it can never carry NULL while we onboard real tenants.
DEFAULT_TENANT_ID = UUID("00000000-0000-0000-0000-000000000000")


@dataclass(frozen=True, slots=True)
class Scenario:
    """One of the four seed scenarios (``candidate_screening``, …)."""

    id: str
    name: str
    prompt_path: str
    description: str | None = None
    default_speaker: str | None = None
    default_pace: Decimal = Decimal("1.00")
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PromptVersion:
    """Content-addressed prompt snapshot (``hash`` = sha256 of ``content``).

    The hash is computed by the caller (``app.services.prompt_registry`` in
    Phase 3); the repository stores it as-is so the table read is the same
    bytes the caller hashed.
    """

    hash: str
    scenario_id: str
    content: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Conversation:
    """One voice session — tester + scenario + LiveKit room.

    ``id`` is server-generated; new conversations are passed to
    ``ConversationsRepo.create`` with ``id=None`` (sentinel — see
    ``app.repositories.conversations``) and read back with the UUID set.
    """

    id: UUID
    scenario_id: str
    tester_name: str
    model_version: str
    prompt_version: str
    tenant_id: UUID = DEFAULT_TENANT_ID
    livekit_room: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    overall_rating: int | None = None
    notes: str | None = None
    include_in_training: bool = True
    excluded_reason: str | None = None
    created_by: str | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Turn:
    """A request/response pair inside one ``Conversation``.

    ``turn_index`` is monotonic per conversation; the §D unique constraint
    ``(conversation_id, turn_index)`` rejects duplicates so two retries of
    the same logical turn collide loudly rather than silently double-write.
    """

    id: UUID
    conversation_id: UUID
    turn_index: int
    tenant_id: UUID = DEFAULT_TENANT_ID
    user_audio_url: str | None = None
    user_transcript: str | None = None
    llm_response: str | None = None
    tts_audio_url: str | None = None
    stt_latency_ms: int | None = None
    llm_latency_ms: int | None = None
    tts_latency_ms: int | None = None
    total_latency_ms: int | None = None
    sarvam_stt_request_id: str | None = None
    sarvam_tts_request_id: str | None = None
    # Sarvam cost-tracking columns added by migration 0002_sarvam_cost.
    # All four are nullable — turns predating Phase 4.4 cost wiring (or
    # turns whose STT/TTS leg never ran) simply stay NULL. See
    # :mod:`app.services.sarvam_cost` for the formula.
    stt_audio_sec: Decimal | None = None
    tts_char_count: int | None = None
    sarvam_stt_cost_inr: Decimal | None = None
    sarvam_tts_cost_inr: Decimal | None = None
    include_in_training: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Feedback:
    """A single rating row on ``turn_feedback`` — tester or admin source."""

    id: UUID
    turn_id: UUID
    source: str
    tenant_id: UUID = DEFAULT_TENANT_ID
    reviewer_id: str | None = None
    rating: int | None = None
    corrected_text: str | None = None
    tag: str | None = None
    note: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Event:
    """One row on the ``events`` telemetry table.

    ``payload`` is the §D ``JSONB`` column — kept as a plain ``dict`` here
    so the repository can pass it straight to ``asyncpg.Connection.execute``
    via the registered JSONB codec.
    """

    id: UUID
    type: str
    tenant_id: UUID = DEFAULT_TENANT_ID
    conversation_id: UUID | None = None
    turn_id: UUID | None = None
    payload: dict[str, Any] | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ModelRun:
    """One LLM invocation tied to a ``Turn`` (used for A/B + cost tracking)."""

    id: UUID
    turn_id: UUID
    model_name: str
    prompt_hash: str
    tenant_id: UUID = DEFAULT_TENANT_ID
    model_revision: str | None = None
    temperature: Decimal | None = None
    top_p: Decimal | None = None
    seed: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_estimate_inr: Decimal | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FailedTurn:
    """Dead-letter row for a turn that blew up at any stage."""

    id: UUID
    stage: str
    raw_payload: dict[str, Any]
    tenant_id: UUID = DEFAULT_TENANT_ID
    conversation_id: UUID | None = None
    turn_index: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    request_id: str | None = None
    retry_count: int = 0
    last_retry_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AuditLogEntry:
    """One row on ``audit_log`` — the PII access trail (Phase 6+)."""

    id: UUID
    actor: str
    action: str
    tenant_id: UUID = DEFAULT_TENANT_ID
    resource_type: str | None = None
    resource_id: UUID | None = None
    metadata: dict[str, Any] | None = None
    request_id: str | None = None
    created_at: datetime | None = None
