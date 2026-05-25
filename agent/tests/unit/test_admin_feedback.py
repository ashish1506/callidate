"""Unit tests for ``POST /api/v1/admin/feedback`` (PROMPTS Phase 5.7).

Two layers are covered here:

  * ``_validate`` — pure function, no DB needed. Pins every 400 path
    the route promises: invalid ``source``, invalid ``tag``, ``admin``
    source without ``reviewer_id``, empty body (none of rating /
    corrected_text / tag).
  * Route surface via ``TestClient`` with a fake repo wired in via
    ``app.dependency_overrides`` — pins the happy path, the rollback on
    ``source='admin'`` without reviewer_id (the §D CHECK surfaces as a
    typed 400 envelope rather than a 500), and the success path that
    actually calls ``upsert_feedback`` with the right kwargs.

The integration test that exercises the *real* DB ON CONFLICT lives in
``tests/integration/test_repositories.py``; this file deliberately stops
at the HTTP boundary so it stays fast and hermetic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.admin_feedback import (
    FeedbackUpsertRequest,
    _get_audit_log_repo,
    _get_feedback_repo,
    _validate,
)
from app.domain.models import DEFAULT_TENANT_ID, AuditLogEntry, Feedback
from app.errors import ValidationError
from app.http_app import create_app

# =============================================================================
# _validate — pure function tests
# =============================================================================


def _req(**overrides: Any) -> FeedbackUpsertRequest:
    """Build a request body with defaults; overrides flow through."""
    base: dict[str, Any] = {
        "turn_id": uuid4(),
        "source": "tester",
        "rating": 1,
    }
    base.update(overrides)
    return FeedbackUpsertRequest(**base)


def test_validate_accepts_tester_rating() -> None:
    _validate(_req())  # no raise


def test_validate_accepts_admin_with_reviewer_id() -> None:
    _validate(_req(source="admin", reviewer_id="user-42"))


def test_validate_rejects_unknown_source() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _validate(_req(source="bogus"))
    assert excinfo.value.context.get("field") == "source"


def test_validate_rejects_admin_without_reviewer_id() -> None:
    """§D CHECK: ``source <> 'admin' OR reviewer_id IS NOT NULL``."""
    with pytest.raises(ValidationError) as excinfo:
        _validate(_req(source="admin", reviewer_id=None))
    assert excinfo.value.context.get("field") == "reviewer_id"


def test_validate_rejects_admin_with_empty_reviewer_id() -> None:
    """Empty-string reviewer_id is no different from NULL for §D's CHECK
    purposes. Catch it here so the 400 carries the same explanation."""
    with pytest.raises(ValidationError):
        _validate(_req(source="admin", reviewer_id=""))


def test_validate_rejects_unknown_tag() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _validate(_req(tag="not_a_real_tag"))
    assert excinfo.value.context.get("field") == "tag"


def test_validate_accepts_each_canonical_tag() -> None:
    for tag in (
        "good",
        "tone",
        "factual",
        "language_mix",
        "hallucination",
        "off_policy",
        "guardrail_violation",
        "truncated",
        "other",
    ):
        _validate(_req(tag=tag))


def test_validate_rejects_empty_payload() -> None:
    """At-least-one-of rating/corrected_text/tag — mirror of §D CHECK."""
    with pytest.raises(ValidationError) as excinfo:
        _validate(_req(rating=None, corrected_text=None, tag=None))
    assert "rating" in excinfo.value.message


def test_validate_accepts_correction_only() -> None:
    _validate(_req(rating=None, corrected_text="fixed", tag=None))


def test_validate_accepts_tag_only() -> None:
    _validate(_req(rating=None, tag="factual"))


# =============================================================================
# HTTP surface — TestClient + fake repo
# =============================================================================


class _FakeFeedbackRepo:
    """In-memory ``FeedbackRepo`` — captures the kwargs that landed.

    Lets the tests assert ``source='tester'`` was injected by the web BFF
    and forwarded verbatim, without needing a live Postgres.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "turn_id": turn_id,
                "source": source,
                "reviewer_id": reviewer_id,
                "rating": rating,
                "corrected_text": corrected_text,
                "tag": tag,
                "note": note,
            }
        )
        return Feedback(
            id=uuid4(),
            turn_id=turn_id,
            source=source,
            reviewer_id=reviewer_id,
            rating=rating,
            corrected_text=corrected_text,
            tag=tag,
            note=note,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            tenant_id=tenant_id,
        )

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
        # Mirror the production helper — pin source='admin' at the boundary
        # so we exercise the same call shape the route uses.
        if not reviewer_id:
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


class _FakeAuditLogRepo:
    """In-memory ``AuditLogRepo`` — captures every appended row.

    The route is expected to write one row on every admin-source POST and
    zero on tester-source POSTs (BIBLE §C.6 — tester ratings are high-
    volume and not part of the PII trail). Tests assert on both arms.
    """

    def __init__(self) -> None:
        self.entries: list[AuditLogEntry] = []

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry:
        # Mimic the DB by stamping an id + timestamp on the returned row so
        # call-sites that read them back don't trip on the UUID(int=0)
        # sentinel.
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
def fake_repo(valid_env: None) -> _FakeFeedbackRepo:
    return _FakeFeedbackRepo()


@pytest.fixture
def fake_audit(valid_env: None) -> _FakeAuditLogRepo:
    return _FakeAuditLogRepo()


@pytest.fixture
def client(
    fake_repo: _FakeFeedbackRepo,
    fake_audit: _FakeAuditLogRepo,
) -> TestClient:
    """FastAPI app with feedback + audit repos overridden in-memory.

    ``with_db=False`` skips the asyncpg pool bootstrap — the fake repos
    replace it entirely. Both deps are overridden because the route
    declares them as required parameters; without the audit override,
    FastAPI's dependency resolution would still try to construct the
    real ``PgAuditLogRepo`` and trip on the un-bootstrapped pool.
    """
    app = create_app(with_db=False)
    app.dependency_overrides[_get_feedback_repo] = lambda: fake_repo
    app.dependency_overrides[_get_audit_log_repo] = lambda: fake_audit
    return TestClient(app)


def test_post_tester_feedback_returns_200_with_upserted_row(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    turn_id = uuid4()
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(turn_id),
            "source": "tester",
            "rating": -1,
            "corrected_text": "fixed",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "tester"
    assert body["rating"] == -1
    assert body["corrected_text"] == "fixed"

    # The handler must forward the §D enum verbatim — including reviewer_id=None.
    assert len(fake_repo.calls) == 1
    call = fake_repo.calls[0]
    assert call["source"] == "tester"
    assert call["reviewer_id"] is None
    assert call["rating"] == -1

    # Tester ratings must NOT land in audit_log — only admin reviews do.
    assert fake_audit.entries == []


def test_post_admin_feedback_with_reviewer_id_succeeds(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    turn_id = uuid4()
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(turn_id),
            "source": "admin",
            "reviewer_id": "user-42",
            "rating": 1,
            "tag": "factual",
        },
    )
    assert response.status_code == 200
    assert fake_repo.calls[0]["reviewer_id"] == "user-42"
    assert fake_repo.calls[0]["tag"] == "factual"
    # Source must be pinned to 'admin' by the upsert_admin_feedback path even
    # if a future bug let the body slip through with a different value.
    assert fake_repo.calls[0]["source"] == "admin"

    # Exactly one audit row landed — action=rate_turn, resource=turn,
    # actor mirrors the reviewer_id.
    assert len(fake_audit.entries) == 1
    entry = fake_audit.entries[0]
    assert entry.action == "rate_turn"
    assert entry.resource_type == "turn"
    assert entry.resource_id == turn_id
    assert entry.actor == "user-42"
    # Metadata captures the categorical signals but NOT the corrected text /
    # note (PII trail rules — see ``_audit_metadata`` in the route module).
    assert entry.metadata is not None
    assert entry.metadata["rating"] == 1
    assert entry.metadata["tag"] == "factual"
    assert entry.metadata["has_correction"] is False
    assert "corrected_text" not in entry.metadata
    assert "note" not in entry.metadata


def test_post_admin_feedback_with_correction_records_has_correction(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
    fake_audit: _FakeAuditLogRepo,
) -> None:
    """``has_correction`` is the only signal the audit_log carries about the
    free-text field — the actual corrected text lives only in turn_feedback."""
    turn_id = uuid4()
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(turn_id),
            "source": "admin",
            "reviewer_id": "user-7",
            "rating": -1,
            "corrected_text": "Better Hinglish reply here",
            "tag": "factual",
        },
    )
    assert response.status_code == 200
    assert len(fake_audit.entries) == 1
    entry = fake_audit.entries[0]
    assert entry.metadata is not None
    assert entry.metadata["has_correction"] is True
    assert "Better Hinglish" not in str(entry.metadata)


def test_post_admin_feedback_without_reviewer_id_returns_400(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
) -> None:
    """DoD: browser cannot inject ``source='admin'`` — agent rejects with 400.

    The Pydantic schema accepts ``source='admin'`` (we want to surface a
    *typed* 400, not a generic 422); ``_validate`` then refuses because
    ``reviewer_id`` is missing. The §D CHECK would have caught it at the
    DB but the typed error gives the browser a useful message.
    """
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(uuid4()),
            "source": "admin",
            "rating": -1,
        },
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert "reviewer_id" in body["error"]["message"]
    # The §C.2 envelope's details carries the field name for the UI to render.
    assert body["error"]["details"]["field"] == "reviewer_id"

    # And no DB call leaked through.
    assert fake_repo.calls == []


def test_post_unknown_source_returns_400(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
) -> None:
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(uuid4()),
            "source": "spoofed",
            "rating": 1,
        },
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["details"]["field"] == "source"
    assert fake_repo.calls == []


def test_post_unknown_tag_returns_400(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
) -> None:
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(uuid4()),
            "source": "tester",
            "rating": -1,
            "tag": "not_a_real_tag",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["details"]["field"] == "tag"
    assert fake_repo.calls == []


def test_post_unknown_field_returns_422(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
) -> None:
    """Pydantic ``extra='forbid'`` — unknown keys are rejected with 422.

    The web Zod schema's ``.strict()`` would normally catch this at the
    BFF, but the agent admin port still must refuse a direct call.
    """
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(uuid4()),
            "source": "tester",
            "rating": 1,
            "bogus_key": "x",
        },
    )
    assert response.status_code == 422
    assert fake_repo.calls == []


def test_post_empty_body_returns_400(
    client: TestClient,
    fake_repo: _FakeFeedbackRepo,
) -> None:
    response = client.post(
        "/api/v1/admin/feedback",
        json={
            "turn_id": str(uuid4()),
            "source": "tester",
        },
    )
    assert response.status_code == 400
    assert "rating" in response.json()["error"]["message"]
    assert fake_repo.calls == []
