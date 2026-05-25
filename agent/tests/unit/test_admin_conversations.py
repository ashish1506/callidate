"""Unit tests for ``PATCH /api/v1/admin/conversations/{id}`` (PROMPTS 6.3).

Mirror of ``test_admin_turns.py`` for the conversation-level toggle. The
key difference is the §D ``CHECK (include_in_training = TRUE OR
excluded_reason IS NOT NULL)`` constraint — the DB itself would refuse a
row that violates it, but the API layer still enforces the same
guardrail so the envelope carries a clean ``field`` hint.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.admin.conversations import (
    _get_audit_log_repo,
    _get_conversations_repo,
)
from app.domain.models import DEFAULT_TENANT_ID, AuditLogEntry, Conversation
from app.http_app import create_app


def _make_conversation(
    *,
    include_in_training: bool = True,
    excluded_reason: str | None = None,
    conversation_id: UUID | None = None,
) -> Conversation:
    return Conversation(
        id=conversation_id or uuid4(),
        tenant_id=DEFAULT_TENANT_ID,
        scenario_id="exit_interview",
        tester_name="Tejas",
        model_version="gemma4:e4b",
        prompt_version="hash-1",
        livekit_room="room_x",
        started_at=datetime.now(UTC),
        ended_at=None,
        overall_rating=4,
        notes=None,
        include_in_training=include_in_training,
        excluded_reason=excluded_reason,
        created_by=None,
        updated_at=datetime.now(UTC),
        deleted_at=None,
    )


class _FakeConversationsRepo:
    def __init__(self, seed: Conversation | None = None) -> None:
        self._row: Conversation | None = seed
        self.update_calls: list[dict[str, Any]] = []

    async def get_by_id(self, conversation_id: UUID) -> Conversation | None:
        if self._row is not None and self._row.id == conversation_id:
            return self._row
        return None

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
        self.update_calls.append(
            {
                "conversation_id": conversation_id,
                "ended_at": ended_at,
                "overall_rating": overall_rating,
                "notes": notes,
                "include_in_training": include_in_training,
                "excluded_reason": excluded_reason,
            }
        )
        if self._row is None or self._row.id != conversation_id:
            return None
        # Mirror the production SQL's COALESCE-on-parameter semantics: a
        # literal ``None`` leaves the column unchanged. ``dataclasses.replace``
        # is the slots-friendly way to clone a frozen dataclass with a
        # field swap.
        new_include = (
            self._row.include_in_training if include_in_training is None else include_in_training
        )
        new_reason = self._row.excluded_reason if excluded_reason is None else excluded_reason
        self._row = replace(
            self._row,
            include_in_training=new_include,
            excluded_reason=new_reason,
            updated_at=datetime.now(UTC),
        )
        return self._row


class _FakeAuditLogRepo:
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
def seeded_conversation() -> Conversation:
    return _make_conversation(include_in_training=True)


@pytest.fixture
def fake_repo(
    valid_env: None,
    seeded_conversation: Conversation,
) -> _FakeConversationsRepo:
    return _FakeConversationsRepo(seed=seeded_conversation)


@pytest.fixture
def fake_audit(valid_env: None) -> _FakeAuditLogRepo:
    return _FakeAuditLogRepo()


@pytest.fixture
def client(
    fake_repo: _FakeConversationsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> TestClient:
    app = create_app(with_db=False)
    app.dependency_overrides[_get_conversations_repo] = lambda: fake_repo
    app.dependency_overrides[_get_audit_log_repo] = lambda: fake_audit
    return TestClient(app)


# =============================================================================
# Validation — mirrors the §D CHECK at the API layer.
# =============================================================================


def test_patch_conversation_off_without_reason_returns_400(
    client: TestClient,
    seeded_conversation: Conversation,
    fake_repo: _FakeConversationsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    response = client.patch(
        f"/api/v1/admin/conversations/{seeded_conversation.id}",
        json={"include_in_training": False},
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"]["field"] == "excluded_reason"
    assert fake_repo.update_calls == []
    assert fake_audit.entries == []


def test_patch_conversation_rejects_unknown_fields(
    client: TestClient,
    seeded_conversation: Conversation,
) -> None:
    response = client.patch(
        f"/api/v1/admin/conversations/{seeded_conversation.id}",
        json={"include": False, "excluded_reason": "off-script"},
    )
    assert response.status_code == 422


# =============================================================================
# 404 surface.
# =============================================================================


def test_patch_conversation_returns_404_when_missing(
    client: TestClient,
    fake_repo: _FakeConversationsRepo,
) -> None:
    missing = uuid4()
    response = client.patch(
        f"/api/v1/admin/conversations/{missing}",
        json={"include_in_training": True},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["details"]["resource_id"] == str(missing)
    assert fake_repo.update_calls == []


# =============================================================================
# Happy path.
# =============================================================================


def test_patch_conversation_off_with_reason_updates_and_audits(
    client: TestClient,
    seeded_conversation: Conversation,
    fake_repo: _FakeConversationsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    response = client.patch(
        f"/api/v1/admin/conversations/{seeded_conversation.id}",
        json={
            "include_in_training": False,
            "excluded_reason": "tester gaming the rating",
        },
        headers={"X-Admin-Subject": "user-9"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(seeded_conversation.id)
    assert body["include_in_training"] is False
    assert body["excluded_reason"] == "tester gaming the rating"

    assert len(fake_repo.update_calls) == 1
    call = fake_repo.update_calls[0]
    assert call["include_in_training"] is False
    assert call["excluded_reason"] == "tester gaming the rating"

    assert len(fake_audit.entries) == 1
    entry = fake_audit.entries[0]
    assert entry.action == "toggle_conversation_include"
    assert entry.resource_type == "conversation"
    assert entry.resource_id == seeded_conversation.id
    assert entry.actor == "user-9"
    assert entry.metadata == {
        "old": True,
        "new": False,
        "reason": "tester gaming the rating",
    }


def test_patch_conversation_on_passes_none_reason(
    client: TestClient,
    fake_repo: _FakeConversationsRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """Going OFF → ON passes ``None`` for ``excluded_reason``.

    The production SQL uses COALESCE on the parameter side, so a ``None``
    leaves the column unchanged — the prior reason stays in the DB. The
    §D CHECK is satisfied because ``include_in_training=true``. The audit
    row records ``reason=None`` so the trail shows "toggled back on
    without a new reason".
    """
    # Seed with an OFF conversation so the round-trip is OFF → ON.
    fake_repo._row = _make_conversation(
        include_in_training=False,
        excluded_reason="prior reason",
    )
    cid = fake_repo._row.id

    response = client.patch(
        f"/api/v1/admin/conversations/{cid}",
        json={"include_in_training": True},
    )
    assert response.status_code == 200
    assert fake_repo.update_calls[-1]["include_in_training"] is True
    assert fake_repo.update_calls[-1]["excluded_reason"] is None
    assert fake_audit.entries[-1].metadata == {
        "old": False,
        "new": True,
        "reason": None,
    }
