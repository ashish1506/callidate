"""Unit tests for ``PATCH /api/v1/admin/turns/{id}`` (PROMPTS Phase 6.3).

Three layers covered:

  * Pure validation — the route refuses ``include_in_training=False`` with
    no ``excluded_reason`` and lets either direction through when the
    reason is present.
  * 404 surface — a missing turn id surfaces as :class:`NotFoundError` →
    404, not a 500.
  * Happy path — the post-update row echoes back AND one
    ``audit_log(action='toggle_turn_include')`` row lands with
    ``metadata = {old, new, reason}``.

The integration test that hits a real Postgres lives in
``tests/integration/test_repositories.py``; the unit suite stops at the
HTTP boundary so it stays hermetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.admin.turns import _get_audit_log_repo, _get_turns_repo
from app.domain.models import DEFAULT_TENANT_ID, AuditLogEntry, Turn
from app.http_app import create_app


def _make_turn(
    *,
    include_in_training: bool = True,
    turn_id: UUID | None = None,
    conversation_id: UUID | None = None,
) -> Turn:
    """Build a synthetic Turn dataclass with sensible defaults."""
    return Turn(
        id=turn_id or uuid4(),
        tenant_id=DEFAULT_TENANT_ID,
        conversation_id=conversation_id or uuid4(),
        turn_index=0,
        user_audio_url="audio/u.wav",
        user_transcript="Hi",
        llm_response="Hello",
        tts_audio_url="audio/a.wav",
        stt_latency_ms=100,
        llm_latency_ms=200,
        tts_latency_ms=150,
        total_latency_ms=600,
        sarvam_stt_request_id="stt-1",
        sarvam_tts_request_id="tts-1",
        include_in_training=include_in_training,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        deleted_at=None,
    )


class _FakeTurnsRepo:
    """In-memory ``TurnsRepo`` capturing the calls each test issues.

    ``get_by_id`` returns the seeded turn or ``None``;
    ``update_include_in_training`` flips the flag in place and returns
    the new state (mirrors the production SQL semantics).
    """

    def __init__(self, seed: Turn | None = None) -> None:
        self._turn: Turn | None = seed
        self.update_calls: list[dict[str, Any]] = []

    async def get_by_id(self, turn_id: UUID) -> Turn | None:
        if self._turn is not None and self._turn.id == turn_id:
            return self._turn
        return None

    async def update_include_in_training(
        self,
        turn_id: UUID,
        include_in_training: bool,
    ) -> Turn | None:
        self.update_calls.append(
            {"turn_id": turn_id, "include_in_training": include_in_training},
        )
        if self._turn is None or self._turn.id != turn_id:
            return None
        # ``Turn`` is frozen + slots — use ``dataclasses.replace`` instead
        # of mutating __dict__ (which doesn't exist on slots dataclasses).
        self._turn = replace(
            self._turn,
            include_in_training=include_in_training,
            updated_at=datetime.now(UTC),
        )
        return self._turn


class _FakeAuditLogRepo:
    """In-memory audit-log repo capturing every ``append`` call."""

    def __init__(self) -> None:
        self.entries: list[AuditLogEntry] = []

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry:
        stamped = AuditLogEntry(
            id=uuid4(),
            tenant_id=entry.tenant_id,
            actor=entry.actor,
            action=entry.action,
            resource_type=entry.resource_type,
            resource_id=entry.resource_id,
            metadata=entry.metadata,
            request_id=entry.request_id,
            created_at=datetime.now(UTC),
        )
        self.entries.append(stamped)
        return stamped


@pytest.fixture
def seeded_turn() -> Turn:
    return _make_turn(include_in_training=True)


@pytest.fixture
def fake_turns(valid_env: None, seeded_turn: Turn) -> _FakeTurnsRepo:
    return _FakeTurnsRepo(seed=seeded_turn)


@pytest.fixture
def fake_audit(valid_env: None) -> _FakeAuditLogRepo:
    return _FakeAuditLogRepo()


@pytest.fixture
def client(
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> TestClient:
    app = create_app(with_db=False)
    app.dependency_overrides[_get_turns_repo] = lambda: fake_turns
    app.dependency_overrides[_get_audit_log_repo] = lambda: fake_audit
    return TestClient(app)


# =============================================================================
# Validation — 400 with structured envelope.
# =============================================================================


def test_patch_turn_off_without_reason_returns_400(
    client: TestClient,
    seeded_turn: Turn,
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """DoD: include=false without excluded_reason → 400, no update, no audit row."""
    response = client.patch(
        f"/api/v1/admin/turns/{seeded_turn.id}",
        json={"include_in_training": False},
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"]["field"] == "excluded_reason"
    assert fake_turns.update_calls == []
    assert fake_audit.entries == []


def test_patch_turn_off_with_whitespace_only_reason_returns_400(
    client: TestClient,
    seeded_turn: Turn,
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """Whitespace-only reason is no reason at all for validation purposes."""
    response = client.patch(
        f"/api/v1/admin/turns/{seeded_turn.id}",
        json={"include_in_training": False, "excluded_reason": "   "},
    )
    assert response.status_code == 400
    assert fake_turns.update_calls == []
    assert fake_audit.entries == []


def test_patch_turn_rejects_unknown_fields(
    client: TestClient,
    seeded_turn: Turn,
) -> None:
    """Pydantic ``extra='forbid'`` — a typo (``include``) is a 422."""
    response = client.patch(
        f"/api/v1/admin/turns/{seeded_turn.id}",
        json={"include": False, "excluded_reason": "off-script"},
    )
    # Pydantic ``extra='forbid'`` surfaces as FastAPI's RequestValidationError
    # (422) — not a 400 from ValidationError. Both pin the same intent.
    assert response.status_code == 422


# =============================================================================
# 404 surface.
# =============================================================================


def test_patch_turn_returns_404_when_not_found(
    client: TestClient,
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    missing_id = uuid4()
    response = client.patch(
        f"/api/v1/admin/turns/{missing_id}",
        json={"include_in_training": True},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["details"]["resource_type"] == "turn"
    assert body["error"]["details"]["resource_id"] == str(missing_id)
    assert fake_turns.update_calls == []
    assert fake_audit.entries == []


# =============================================================================
# Happy path — update + audit row.
# =============================================================================


def test_patch_turn_off_with_reason_updates_and_audits(
    client: TestClient,
    seeded_turn: Turn,
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    response = client.patch(
        f"/api/v1/admin/turns/{seeded_turn.id}",
        json={
            "include_in_training": False,
            "excluded_reason": "off-script Hinglish drift",
        },
        headers={"X-Admin-Subject": "user-42"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(seeded_turn.id)
    assert body["include_in_training"] is False

    # The repository was called with the new flag.
    assert fake_turns.update_calls == [
        {"turn_id": seeded_turn.id, "include_in_training": False},
    ]

    # One audit row landed with the expected shape.
    assert len(fake_audit.entries) == 1
    entry = fake_audit.entries[0]
    assert entry.action == "toggle_turn_include"
    assert entry.resource_type == "turn"
    assert entry.resource_id == seeded_turn.id
    assert entry.actor == "user-42"
    assert entry.metadata == {
        "old": True,
        "new": False,
        "reason": "off-script Hinglish drift",
    }


def test_patch_turn_back_on_does_not_require_reason(
    client: TestClient,
    fake_turns: _FakeTurnsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """include=true accepts an empty reason — only the OFF direction is gated."""
    # Re-seed with an OFF turn so the round-trip is "OFF → ON".
    fake_turns._turn = _make_turn(include_in_training=False)
    turn_id = fake_turns._turn.id

    response = client.patch(
        f"/api/v1/admin/turns/{turn_id}",
        json={"include_in_training": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["include_in_training"] is True

    assert len(fake_audit.entries) == 1
    entry = fake_audit.entries[0]
    assert entry.metadata == {"old": False, "new": True, "reason": None}


def test_patch_turn_defaults_actor_to_admin_when_header_missing(
    client: TestClient,
    seeded_turn: Turn,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """No X-Admin-Subject header → actor='admin' (audit_log.actor is NOT NULL)."""
    response = client.patch(
        f"/api/v1/admin/turns/{seeded_turn.id}",
        json={"include_in_training": False, "excluded_reason": "PII concern"},
    )
    assert response.status_code == 200
    assert fake_audit.entries[0].actor == "admin"
