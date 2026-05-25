"""Admin port: ``POST /api/v1/admin/storage/signed-urls`` (BIBLE §C.4, ADR-0010).

Batch signer for MinIO object keys. The web admin BFF
(``/api/v1/admin/conversations/[id]/route.ts``) calls this once per
detail-page render with the full list of audio keys for the conversation,
gets back a ``{key: signed_url}`` map, and merges it into the turn rows
before responding to the browser. Two reasons this is the single source of
truth for signing:

  * The §C.4 contract says playback always goes through a short-lived
    signed URL (15 min by default — see :data:`_DEFAULT_SIGNED_URL_EXPIRY_S`
    in ``app.services.storage``). Centralising the signing here means the
    TTL, the bucket name, and the access keys live in *one* runtime, even
    though the web tier also has DB access.
  * Phase 8 ADR-0008 swaps the HMAC cookie for OAuth — when that lands,
    the agent admin port grows a ``sub``-aware grant model and signing
    becomes a per-actor decision. Keeping signing on the agent now means
    that future work touches one module, not two.

The endpoint accepts up to 200 keys per call (a deliberately generous
ceiling — a normal conversation has 10-40 audio keys). Empty strings in
the list are silently dropped so the caller doesn't have to filter
``None``-valued ``user_audio_url`` columns out before the request.
"""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from app.services.storage import StorageService, get_storage

__all__ = ["SignedUrlsRequest", "SignedUrlsResponse", "router"]


_log = structlog.get_logger("app.api.v1.admin.storage")


# Generous per-call cap — a normal conversation has 10-40 keys (one user +
# one TTS per turn, ~20 turns). Going higher than 200 would let a buggy
# caller exhaust the §C.2 per-call budget on signing alone.
_MAX_KEYS_PER_CALL = 200


class SignedUrlsRequest(BaseModel):
    """Wire body for the batch signer.

    ``extra='forbid'`` — typos in the BFF (``key`` instead of ``keys``)
    surface as a 422 rather than a silent empty response.
    """

    model_config = ConfigDict(extra="forbid")

    keys: list[str] = Field(min_length=0, max_length=_MAX_KEYS_PER_CALL)


class SignedUrlsResponse(BaseModel):
    """``{key: signed_url}`` map for every non-empty key the caller sent.

    The response shape mirrors the request order semantics: callers that
    pass duplicate keys get one entry in the map (the later signing call
    overwrites the earlier — both produce equivalent URLs because the
    signing input is deterministic for a given key + TTL window).
    """

    urls: dict[str, str]


def _get_storage() -> StorageService:
    """FastAPI dependency that resolves the process-wide ``StorageService``.

    Tests override this with an in-memory fake via
    ``app.dependency_overrides`` so the suite stays hermetic — the fake
    doesn't need MinIO running, just a deterministic ``get_signed_url``
    implementation.
    """
    return get_storage()


StorageDep = Annotated[StorageService, Depends(_get_storage)]


router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.post(
    "/storage/signed-urls",
    response_model=SignedUrlsResponse,
    summary="Batch-sign MinIO object keys (15-minute TTL, §C.4)",
)
async def post_signed_urls(
    body: SignedUrlsRequest,
    storage: StorageDep,
) -> SignedUrlsResponse:
    out: dict[str, str] = {}
    for key in body.keys:
        # Drop empty / whitespace-only keys upfront — the boto3 signer
        # would otherwise sign the literal empty string, producing a URL
        # that 403s on read. The BFF passes ``user_audio_url`` /
        # ``tts_audio_url`` straight from the DB row; nullable columns
        # arrive as Python ``None`` (filtered before serialisation) or
        # empty strings, depending on how the caller marshals them.
        if not key or not key.strip():
            continue
        if key in out:
            continue
        out[key] = await storage.get_signed_url(key)

    _log.debug(
        "admin.storage.signed_urls.batch",
        requested=len(body.keys),
        returned=len(out),
    )
    return SignedUrlsResponse(urls=out)
