"""Admin port: ``POST /api/v1/admin/feedback`` — UPSERT turn feedback (BIBLE §D.5).

This is the agent-side terminus of the Phase 5.7 feedback flow. Both the
tester-source and admin-source paths land here:

  * Stage 5.7 — the web BFF at ``/api/v1/feedback`` parses the
    tester body, injects ``source='tester'`` server-side, and forwards
    here. The browser cannot reach this admin port directly (it sits on
    the agent's internal :8080 — BIBLE §B.1 ASCII diagram). A malicious
    client that *did* reach it would still have to inject ``source='admin'``,
    which we reject with 400 because ``reviewer_id`` will be NULL — the
    §D ``CHECK (source <> 'admin' OR reviewer_id IS NOT NULL)`` would
    refuse the row, but answering with a typed 400 here gives a useful
    error message instead of falling through to a 500.
  * Stage 6.3 — the admin UI's BFF route at ``/api/v1/admin/feedback``
    forwards ``source='admin'`` + the HMAC cookie subject as
    ``reviewer_id``. The same handler covers it but dispatches through
    :meth:`PgFeedbackRepo.upsert_admin_feedback` (which pins
    ``source='admin'`` at the SQL site) and appends one
    ``audit_log(action='rate_turn')`` row per write so the §C.6 PII
    trail captures every admin override.

UPSERT semantics. The §D partial unique index ``uq_feedback_turn_source``
guarantees at most one *live* (``deleted_at IS NULL``) row per
``(turn_id, source)`` pair. Re-rating the same turn from the same source
updates the row in place and bumps ``updated_at`` — so a tester who
flips 👍→👎ev mid-conversation leaves exactly one row behind, and the
admin's later override (different source) sits in its own row alongside.

Idempotency. ``Idempotency-Key`` is *not* honoured here for two reasons:
(1) the upsert is already idempotent on ``(turn_id, source)``, so a
caller retry that lands twice produces one row regardless; (2) Stage 5.3
left the LRU implementation in ``web/lib/idempotency.ts``, which means
the agent admin port doesn't ship the corresponding code path. BIBLE §C.9
calls out idempotency-key on ``POST`` mutating endpoints; for the feedback
upsert it would be redundant.
"""

from __future__ import annotations

from typing import Annotated, Any, Final, Protocol
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import DEFAULT_TENANT_ID, AuditLogEntry, Feedback
from app.errors import ValidationError
from app.repositories.audit_log import PgAuditLogRepo
from app.repositories.feedback import PgFeedbackRepo
from app.repositories.pg import get_pool

__all__ = ["FeedbackUpsertRequest", "FeedbackUpsertResponse", "router"]


_log = structlog.get_logger("app.api.admin_feedback")


# §D ``CHECK (source IN ('tester', 'admin'))`` — pinned here so we surface a
# clean 400 instead of letting the DB raise ``CheckViolationError`` (which
# the catch-all renders as 500).
_VALID_SOURCES: Final[frozenset[str]] = frozenset({"tester", "admin"})

# §D ``CHECK (tag IN (...))`` — same closed set the web Zod schema uses
# (see ``web/lib/validators.ts::FEEDBACK_TAGS``). Both sides must move
# together if the enum ever grows.
_VALID_TAGS: Final[frozenset[str]] = frozenset(
    {
        "good",
        "tone",
        "factual",
        "language_mix",
        "hallucination",
        "off_policy",
        "guardrail_violation",
        "truncated",
        "other",
    }
)


class FeedbackUpsertRequest(BaseModel):
    """Wire body for ``POST /api/v1/admin/feedback`` (PROMPTS 5.7, BIBLE §D.5).

    ``model_config = ConfigDict(extra='forbid')`` rejects unknown keys with
    a 422 (FastAPI default) — the mirror of ``.strict()`` on the web Zod
    schema. Keeping the two sides closed prevents a casual ``source`` or
    ``reviewer_id`` injection from sliding through a typo on the BFF.

    ``source`` and ``reviewer_id`` are *required* to be valid as a pair:
    the §D CHECK requires ``reviewer_id IS NOT NULL`` whenever
    ``source = 'admin'``. We validate that here so the response is a
    typed 400 rather than a raw 500 from the DB CHECK violation.
    """

    model_config = ConfigDict(extra="forbid")

    turn_id: UUID
    source: str
    reviewer_id: str | None = None
    rating: int | None = Field(default=None, ge=-1, le=1)
    corrected_text: str | None = Field(default=None, min_length=1, max_length=8192)
    tag: str | None = None
    note: str | None = Field(default=None, max_length=2048)


class FeedbackUpsertResponse(BaseModel):
    """Wire body returned on a successful upsert."""

    id: UUID
    turn_id: UUID
    source: str
    reviewer_id: str | None
    rating: int | None
    corrected_text: str | None
    tag: str | None
    note: str | None


def _validate(body: FeedbackUpsertRequest) -> None:
    """Boundary checks that pydantic alone can't express cleanly.

    Raises :class:`ValidationError` (BIBLE §C.2 → 400 envelope) on:

      * ``source`` not in the §D enum.
      * ``tag`` not in the §D enum.
      * ``source='admin'`` without ``reviewer_id`` (matches the §D CHECK).
      * none of ``rating`` / ``corrected_text`` / ``tag`` present (matches
        the §D CHECK).
    """
    if body.source not in _VALID_SOURCES:
        raise ValidationError(
            "source must be one of 'tester' or 'admin'",
            code="validation_error",
            context={"field": "source", "received": body.source},
        )
    if body.tag is not None and body.tag not in _VALID_TAGS:
        raise ValidationError(
            "tag must be one of the §D enum values",
            code="validation_error",
            context={"field": "tag", "received": body.tag},
        )
    if body.source == "admin" and not body.reviewer_id:
        raise ValidationError(
            "reviewer_id is required when source='admin'",
            code="validation_error",
            context={"field": "reviewer_id"},
        )
    if body.rating is None and body.corrected_text is None and body.tag is None:
        raise ValidationError(
            "feedback requires at least one of rating, corrected_text, tag",
            code="validation_error",
            context={"fields": ["rating", "corrected_text", "tag"]},
        )


class _FeedbackRepoLike(Protocol):
    """Minimal protocol the route depends on.

    Concrete production type is :class:`PgFeedbackRepo`; tests inject an
    in-memory fake. Stating the surface explicitly lets the test fakes
    keep their ``self`` signature without inheriting from the real repo
    (which would otherwise drag the asyncpg pool import into the test
    module).
    """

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
    ) -> Feedback: ...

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
    ) -> Feedback: ...


class _AuditLogRepoLike(Protocol):
    """Minimal protocol the route uses to write the §D.9 audit row."""

    async def append(self, entry: AuditLogEntry) -> AuditLogEntry: ...


def _get_feedback_repo() -> PgFeedbackRepo:
    """FastAPI dependency that resolves the asyncpg-backed feedback repo.

    Pulled out as a dependency so unit tests can override it with an
    in-memory fake via ``app.dependency_overrides``.
    """
    return PgFeedbackRepo(get_pool())


def _get_audit_log_repo() -> PgAuditLogRepo:
    """FastAPI dependency that resolves the asyncpg-backed audit-log repo.

    Same override pattern as :func:`_get_feedback_repo` — tests pin a fake
    that records every ``append`` call so we can assert one row landed
    per admin-source POST.
    """
    return PgAuditLogRepo(get_pool())


# Annotated aliases — FastAPI's recommended dependency syntax (PEP 593).
# Lets the handler signature read clean and keeps ruff's B008 happy (no
# function call in argument defaults).
FeedbackRepoDep = Annotated[_FeedbackRepoLike, Depends(_get_feedback_repo)]
AuditLogRepoDep = Annotated[_AuditLogRepoLike, Depends(_get_audit_log_repo)]


def _audit_metadata(row: Feedback) -> dict[str, Any]:
    """Render the audit-log ``metadata`` payload from the upserted row.

    PII-free: the corrected text and the free-text note are kept *out* of
    the audit_log per BIBLE §C.6 (the audit trail must not duplicate
    sensitive content already living in ``turn_feedback``). We capture
    only the categorical signals — rating, tag, and the presence-bits
    for the free-text fields — so a future "who rated what when" query
    against ``audit_log`` returns useful counts without re-exposing
    the corrections.
    """
    return {
        "source": row.source,
        "rating": row.rating,
        "tag": row.tag,
        "has_correction": row.corrected_text is not None,
        "has_note": row.note is not None,
    }


router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post(
    "/feedback",
    response_model=FeedbackUpsertResponse,
    summary="UPSERT turn feedback (tester or admin source)",
)
async def upsert_feedback(
    body: FeedbackUpsertRequest,
    repo: FeedbackRepoDep,
    audit: AuditLogRepoDep,
    request: Request,
) -> FeedbackUpsertResponse:
    _validate(body)
    # Stage 6.3 — dispatch to the source-pinned admin variant so the
    # ``source='admin'`` invariant lives at the SQL site, not in the
    # ``source`` kwarg the route picks up from the body. Tester writes
    # still go through the generic ``upsert_feedback`` path. The
    # ``_validate`` call above guarantees ``reviewer_id`` is set whenever
    # ``source='admin'`` so the cast below is safe.
    if body.source == "admin":
        assert body.reviewer_id is not None  # validated above
        row = await repo.upsert_admin_feedback(
            turn_id=body.turn_id,
            reviewer_id=body.reviewer_id,
            rating=body.rating,
            corrected_text=body.corrected_text,
            tag=body.tag,
            note=body.note,
        )
    else:
        row = await repo.upsert_feedback(
            turn_id=body.turn_id,
            source=body.source,
            reviewer_id=body.reviewer_id,
            rating=body.rating,
            corrected_text=body.corrected_text,
            tag=body.tag,
            note=body.note,
        )

    # Stage 6.3 — only admin writes land in ``audit_log``. Tester ratings
    # are a high-volume signal collected mid-call; audit-logging each one
    # would 3-4x the table's row count without any compliance gain. The
    # §C.6 PII trail only needs to capture the *reviewer* decisions that
    # shape the export.
    if row.source == "admin":
        request_id: str = getattr(request.state, "request_id", "") or ""
        # ``reviewer_id`` doubles as the actor — same identifier the §D
        # column persists for the row itself, so the join "what did admin
        # X rate this week" is a single ``audit_log`` SELECT keyed on
        # ``actor``.
        actor = row.reviewer_id or "admin"
        await audit.append(
            AuditLogEntry(
                id=UUID(int=0),
                actor=actor,
                action="rate_turn",
                resource_type="turn",
                resource_id=row.turn_id,
                metadata=_audit_metadata(row),
                request_id=request_id or None,
                tenant_id=DEFAULT_TENANT_ID,
            ),
        )

    _log.info(
        "feedback.upserted",
        turn_id=str(row.turn_id),
        source=row.source,
        rating=row.rating,
        has_correction=row.corrected_text is not None,
        tag=row.tag,
    )
    return FeedbackUpsertResponse(
        id=row.id,
        turn_id=row.turn_id,
        source=row.source,
        reviewer_id=row.reviewer_id,
        rating=row.rating,
        corrected_text=row.corrected_text,
        tag=row.tag,
        note=row.note,
    )
