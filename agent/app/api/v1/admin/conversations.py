"""Admin port: ``PATCH /api/v1/admin/conversations/{id}`` (BIBLE §F Phase 6.3,
ADR-0010, §D.3 + §D.9).

Curation flow for an entire conversation. The admin UI calls this from
``web/app/api/v1/admin/conversations/[id]/route.ts`` to flip
``conversations.include_in_training`` for the whole session — typically
OFF when the conversation went off the rails (tester gaming, off-policy
content, data-quality issues). The route does three things in order:

  1. **Validate.** ``include_in_training=False`` requires a non-empty
     ``excluded_reason``. This is the same enforcement as the §D
     ``CHECK (include_in_training = TRUE OR excluded_reason IS NOT NULL)``
     but we surface a clean 400 envelope rather than letting the DB raise
     ``CheckViolationError`` on commit.
  2. **Update.** :meth:`PgConversationsRepo.update` writes both columns
     atomically and returns the post-update row. A miss (deleted or
     unknown id) raises :class:`NotFoundError` → 404.
  3. **Audit.** One row in ``audit_log`` with
     ``action='toggle_conversation_include'`` and metadata
     ``{old, new, reason}``.

The actor flows in through ``X-Admin-Subject`` — same convention as the
sibling turn route. The export script (Phase 6.4) keys on
``include_in_training`` *and* ``excluded_reason`` so reviewers can see
why a conversation dropped out of the dataset without re-running joins.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Header, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import DEFAULT_TENANT_ID, AuditLogEntry
from app.errors import NotFoundError, ValidationError
from app.repositories.audit_log import PgAuditLogRepo
from app.repositories.conversations import PgConversationsRepo
from app.repositories.pg import get_pool

__all__ = [
    "ConversationIncludePatchRequest",
    "ConversationIncludePatchResponse",
    "router",
]


_log = structlog.get_logger("app.api.v1.admin.conversations")


class ConversationIncludePatchRequest(BaseModel):
    """Wire body for ``PATCH /api/v1/admin/conversations/{id}``.

    ``extra='forbid'`` — same reasoning as the sibling turn route. The
    ``excluded_reason`` cap mirrors the turn body so the audit_log
    payloads stay homogeneous between the two actions.
    """

    model_config = ConfigDict(extra="forbid")

    include_in_training: bool
    excluded_reason: str | None = Field(default=None, max_length=2048)


class ConversationIncludePatchResponse(BaseModel):
    """Subset of the §D ``conversations`` row echoed back after the PATCH.

    Tester name and notes are deliberately omitted — they were not touched
    by this PATCH and re-shipping ``tester_name`` would needlessly expose
    PII outside the BFF boundary. ``excluded_reason`` *is* echoed so the
    UI can render the new state without a follow-up GET.
    """

    id: UUID
    include_in_training: bool
    excluded_reason: str | None
    updated_at: Any  # ``datetime`` — pydantic v2 serialises to ISO string


def _get_conversations_repo() -> PgConversationsRepo:
    """FastAPI dependency that resolves the asyncpg-backed conversations repo."""
    return PgConversationsRepo(get_pool())


def _get_audit_log_repo() -> PgAuditLogRepo:
    """FastAPI dependency that resolves the asyncpg-backed audit-log repo."""
    return PgAuditLogRepo(get_pool())


ConversationsRepoDep = Annotated[PgConversationsRepo, Depends(_get_conversations_repo)]
AuditLogRepoDep = Annotated[PgAuditLogRepo, Depends(_get_audit_log_repo)]


def _resolve_actor(x_admin_subject: str | None) -> str:
    """Pick the audit-log actor (same convention as the turns route)."""
    candidate = (x_admin_subject or "").strip()
    return candidate if candidate else "admin"


router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.patch(
    "/conversations/{conversation_id}",
    response_model=ConversationIncludePatchResponse,
    summary="Flip include_in_training on a conversation (audit-logged)",
)
async def patch_conversation(
    body: ConversationIncludePatchRequest,
    conversations: ConversationsRepoDep,
    audit: AuditLogRepoDep,
    request: Request,
    conversation_id: Annotated[UUID, Path(description="Conversation UUID")],
    x_admin_subject: Annotated[str | None, Header(alias="X-Admin-Subject")] = None,
) -> ConversationIncludePatchResponse:
    # -- 1. Validate. The §D CHECK (include_in_training=TRUE OR
    # excluded_reason IS NOT NULL) is enforced server-side too; raising
    # here means the envelope carries a helpful ``field`` hint instead of
    # the bare ``CheckViolationError`` text.
    reason_raw = body.excluded_reason
    reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
    if body.include_in_training is False and not reason:
        raise ValidationError(
            "excluded_reason is required when include_in_training is FALSE",
            code="validation_error",
            context={"field": "excluded_reason"},
        )

    # -- 2. Read-before-write so the audit row carries the prior state.
    existing = await conversations.get_by_id(conversation_id)
    if existing is None:
        raise NotFoundError(
            f"conversation {conversation_id} not found",
            code="not_found",
            context={
                "resource_type": "conversation",
                "resource_id": str(conversation_id),
            },
        )

    # ``PgConversationsRepo.update`` uses COALESCE-on-the-parameter for
    # ``include_in_training``: a literal ``None`` leaves the column
    # untouched. Since we always want the include flag to flip in this
    # PATCH (the body field is non-optional), we always pass the value
    # through; the reason column flips along with it.
    new_reason: str | None = reason if body.include_in_training is False else None
    updated = await conversations.update(
        conversation_id,
        include_in_training=body.include_in_training,
        excluded_reason=new_reason,
    )
    if updated is None:
        # Concurrent soft-delete between SELECT and UPDATE — treat as 404
        # rather than 500 (same reasoning as the sibling turn route).
        raise NotFoundError(
            f"conversation {conversation_id} disappeared mid-update",
            code="not_found",
            context={
                "resource_type": "conversation",
                "resource_id": str(conversation_id),
            },
        )

    # -- 3. Append the §D.9 audit row. ``reason`` is captured even when
    # the toggle goes back ON (it's then ``None``), so the audit_log shape
    # stays stable across toggle directions.
    actor = _resolve_actor(x_admin_subject)
    request_id: str = getattr(request.state, "request_id", "") or ""
    metadata: dict[str, Any] = {
        "old": bool(existing.include_in_training),
        "new": bool(updated.include_in_training),
        "reason": reason or None,
    }
    await audit.append(
        AuditLogEntry(
            id=UUID(int=0),
            actor=actor,
            action="toggle_conversation_include",
            resource_type="conversation",
            resource_id=conversation_id,
            metadata=metadata,
            request_id=request_id or None,
            tenant_id=DEFAULT_TENANT_ID,
        ),
    )

    _log.info(
        "admin.conversation.include_toggled",
        conversation_id=str(conversation_id),
        old=metadata["old"],
        new=metadata["new"],
        actor=actor,
        has_reason=reason != "",
    )
    return ConversationIncludePatchResponse(
        id=updated.id,
        include_in_training=updated.include_in_training,
        excluded_reason=updated.excluded_reason,
        updated_at=updated.updated_at,
    )
