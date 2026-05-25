"""Admin port: ``PATCH /api/v1/admin/turns/{id}`` (BIBLE §F Phase 6.3,
ADR-0010, §D.4 + §D.9).

Curation flow for a single turn. The admin UI calls this from
``web/app/api/v1/admin/turns/[id]/route.ts`` to flip
``turns.include_in_training`` — typically OFF, with a free-text
``excluded_reason`` explaining why. The route does three things in order:

  1. **Validate.** ``include_in_training=False`` requires a non-empty
     ``excluded_reason`` (the §D ``CHECK`` constraint only applies on the
     ``conversations`` table, but PROMPTS 6.3 DoD requires the same
     guardrail on turns — we enforce it at the API boundary because there
     is no ``turns.excluded_reason`` column to lean on).
  2. **Update.** :meth:`PgTurnsRepo.update_include_in_training` flips the
     flag and returns the post-update row. A miss (deleted or unknown
     turn id) raises :class:`NotFoundError` → 404.
  3. **Audit.** One row in ``audit_log`` with ``action='toggle_turn_include'``
     and metadata ``{old, new, reason}``. The reason lives only in the
     audit metadata — the turns table itself has no column for it.

The actor flows in through the ``X-Admin-Subject`` header set by the web
BFF after it verifies the HMAC cookie (ADR-0008). Defaulting to ``"admin"``
keeps a direct ``curl`` against the agent admin port (inside the compose
network — BIBLE §B.1) usable for ad-hoc curation without breaking the
audit trail entirely.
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
from app.repositories.pg import get_pool
from app.repositories.turns import PgTurnsRepo

__all__ = [
    "TurnIncludePatchRequest",
    "TurnIncludePatchResponse",
    "router",
]


_log = structlog.get_logger("app.api.v1.admin.turns")


class TurnIncludePatchRequest(BaseModel):
    """Wire body for ``PATCH /api/v1/admin/turns/{id}``.

    ``extra='forbid'`` rejects unknown keys with a 422 so a typo on the
    BFF (``include`` instead of ``include_in_training``) fails loud
    rather than silently no-op'ing the update. ``excluded_reason`` caps
    at 2 KB — long enough for a real explanation, short enough to keep
    the audit_log payload bounded.
    """

    model_config = ConfigDict(extra="forbid")

    include_in_training: bool
    excluded_reason: str | None = Field(default=None, max_length=2048)


class TurnIncludePatchResponse(BaseModel):
    """Subset of the §D ``turns`` row the BFF actually echoes back.

    We omit the audio URLs / transcripts / latencies — they were not
    touched by this PATCH and re-shipping them would just bloat the
    response. ``updated_at`` is included so the UI can render the
    "last touched" stamp without a follow-up GET.
    """

    id: UUID
    conversation_id: UUID
    turn_index: int
    include_in_training: bool
    updated_at: Any  # ``datetime`` — pydantic v2 serialises to ISO string


def _get_turns_repo() -> PgTurnsRepo:
    """FastAPI dependency that resolves the asyncpg-backed turns repo."""
    return PgTurnsRepo(get_pool())


def _get_audit_log_repo() -> PgAuditLogRepo:
    """FastAPI dependency that resolves the asyncpg-backed audit-log repo."""
    return PgAuditLogRepo(get_pool())


TurnsRepoDep = Annotated[PgTurnsRepo, Depends(_get_turns_repo)]
AuditLogRepoDep = Annotated[PgAuditLogRepo, Depends(_get_audit_log_repo)]


def _resolve_actor(x_admin_subject: str | None) -> str:
    """Pick the audit-log actor from the BFF-supplied header.

    The web BFF sets ``X-Admin-Subject`` after verifying the HMAC cookie
    (Phase 6.1) — ADR-0008 lays out the Phase 8 swap to the OAuth ``sub``.
    A missing header collapses onto the literal ``"admin"`` so an
    inside-the-network ``curl`` doesn't strand the audit row with an
    empty actor (the §D column is NOT NULL).
    """
    candidate = (x_admin_subject or "").strip()
    return candidate if candidate else "admin"


router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.patch(
    "/turns/{turn_id}",
    response_model=TurnIncludePatchResponse,
    summary="Flip include_in_training on a single turn (audit-logged)",
)
async def patch_turn(
    body: TurnIncludePatchRequest,
    turns: TurnsRepoDep,
    audit: AuditLogRepoDep,
    request: Request,
    turn_id: Annotated[UUID, Path(description="Turn UUID")],
    x_admin_subject: Annotated[str | None, Header(alias="X-Admin-Subject")] = None,
) -> TurnIncludePatchResponse:
    # -- 1. Validate. ``include=False`` requires a non-empty reason.
    reason = (body.excluded_reason or "").strip()
    if body.include_in_training is False and not reason:
        raise ValidationError(
            "excluded_reason is required when include_in_training is FALSE",
            code="validation_error",
            context={"field": "excluded_reason"},
        )

    # -- 2. Read-before-write so the audit row carries the prior state.
    existing = await turns.get_by_id(turn_id)
    if existing is None:
        raise NotFoundError(
            f"turn {turn_id} not found",
            code="not_found",
            context={"resource_type": "turn", "resource_id": str(turn_id)},
        )

    updated = await turns.update_include_in_training(
        turn_id,
        body.include_in_training,
    )
    # ``update_include_in_training`` only returns ``None`` for missing rows;
    # we already checked existence above, but the race window means a
    # concurrent soft-delete could in principle land between the SELECT and
    # the UPDATE. Treat that as a 404 too rather than a 500.
    if updated is None:
        raise NotFoundError(
            f"turn {turn_id} disappeared mid-update",
            code="not_found",
            context={"resource_type": "turn", "resource_id": str(turn_id)},
        )

    # -- 3. Append the §D.9 audit row. ``metadata`` carries the {old, new,
    # reason} tuple so a future reader can reconstruct the trajectory of
    # the include flag across multiple toggles.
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
            action="toggle_turn_include",
            resource_type="turn",
            resource_id=turn_id,
            metadata=metadata,
            request_id=request_id or None,
            tenant_id=DEFAULT_TENANT_ID,
        ),
    )

    _log.info(
        "admin.turn.include_toggled",
        turn_id=str(turn_id),
        old=metadata["old"],
        new=metadata["new"],
        actor=actor,
        has_reason=reason != "",
    )
    return TurnIncludePatchResponse(
        id=updated.id,
        conversation_id=updated.conversation_id,
        turn_index=updated.turn_index,
        include_in_training=updated.include_in_training,
        updated_at=updated.updated_at,
    )
