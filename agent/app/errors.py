"""Typed exception hierarchy for the Callidate agent (BIBLE §C.2).

Every error raised inside ``agent/app/`` lands in this hierarchy. The root
``CallidateError`` carries the four kwargs every call site uses — ``message``
(human-readable), ``code`` (machine-readable; defaults to the class name in
snake_case), ``cause`` (the original third-party exception, when wrapping),
and ``context`` (an open dict for structured detail). Subclasses inherit
the constructor verbatim and only customize the class name → that name is
what feeds the default ``code`` and what the §C.2 envelope echoes back to
the client.

Two helpers complete the surface:

  * ``to_envelope(exc, request_id)`` renders the wire shape from §C.2 — a
    single nested ``{"error": {...}}`` object that web routes and the agent
    admin port return identically.
  * ``from_exception(exc)`` maps known third-party exceptions onto the
    matching subclass (httpx → ExternalServiceError, asyncpg/SQLAlchemy →
    RepositoryError, botocore → MinIOError, pydantic → ValidationError) so
    a service-layer call site can wrap an upstream blast at a single
    `try`/`except Exception` boundary without losing the cause chain.

Stage 2.4 only lands the types and helpers; raise sites (Sarvam plugin,
asyncpg repository, MinIO uploader, …) plumb these through in their own
stages. Tests in ``tests/unit/test_errors.py`` are the only consumers
today and they double as executable documentation of the contract.
"""

from __future__ import annotations

import re
from typing import Any

import asyncpg
import botocore.exceptions
import httpx
import sqlalchemy.exc
from pydantic import ValidationError as _PydanticValidationError

__all__ = [
    "CallidateError",
    "ConfigError",
    "DataError",
    "DeadLetterError",
    "ExternalServiceError",
    "LiveKitError",
    "MigrationError",
    "MinIOError",
    "NotFoundError",
    "OllamaError",
    "RepositoryError",
    "SarvamSTTError",
    "SarvamTTSError",
    "ValidationError",
    "from_exception",
    "to_envelope",
]


# Two-pass CamelCase → snake_case converter. A single ``(?=[A-Z])`` pass
# would split ``SarvamSTTError`` into ``sarvam_s_t_t_error``; the two-pass
# form preserves acronym runs like ``STT`` and ``IO``:
#   SarvamSTTError → sarvam_stt_error
#   MinIOError     → min_io_error
_CAMEL_BOUNDARY = re.compile(r"(.)([A-Z][a-z]+)")
_LOWER_UPPER = re.compile(r"([a-z0-9])([A-Z])")


def _class_to_code(cls_name: str) -> str:
    """Convert ``SarvamSTTError`` → ``sarvam_stt_error`` (and friends)."""
    intermediate = _CAMEL_BOUNDARY.sub(r"\1_\2", cls_name)
    return _LOWER_UPPER.sub(r"\1_\2", intermediate).lower()


# =============================================================================
# Hierarchy — mirrors BIBLE §C.2 verbatim.
# =============================================================================


class CallidateError(Exception):
    """Root of the typed exception hierarchy (BIBLE §C.2).

    Subclasses never override ``__init__``; every customisation point is a
    constructor kwarg here so the §C.2 envelope helper can rely on a fixed
    attribute surface (``message``, ``code``, ``cause``, ``context``).

    ``code`` defaults to the class name in snake_case
    (``SarvamSTTError`` → ``sarvam_stt_error``). Call sites that need a
    finer-grained code (e.g. distinguishing timeout from 5xx) pass it
    explicitly — the §C.2 example envelope uses ``SARVAM_STT_TIMEOUT``
    upper-cased, which is just a caller convention.

    ``cause`` is wired into ``__cause__`` so the standard traceback machinery
    renders the ``"The above exception was the direct cause of …"`` chain
    even when the wrapper was constructed without a ``raise … from`` at the
    call site (e.g. inside ``from_exception``).
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        cause: Exception | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code if code is not None else _class_to_code(type(self).__name__)
        self.cause = cause
        # Defensive copy — a caller that mutates its own dict after raising
        # must not be able to alter the envelope rendered seconds later.
        self.context: dict[str, Any] = dict(context) if context is not None else {}
        if cause is not None:
            # PEP 3134 — surface the underlying exception in tracebacks even
            # when this object was built by ``from_exception`` (no `from`).
            self.__cause__ = cause


class ConfigError(CallidateError):
    """Boot-time configuration failure (BIBLE §C.3 — exits 78)."""


class ExternalServiceError(CallidateError):
    """Any out-of-process dependency call failed (network/HTTP/protocol)."""


class SarvamSTTError(ExternalServiceError):
    """Sarvam ``saaras:v3`` STT failed (timeout, non-2xx, schema, …)."""


class SarvamTTSError(ExternalServiceError):
    """Sarvam ``bulbul:v3`` TTS failed."""


class OllamaError(ExternalServiceError):
    """Ollama / ``gemma4:e4b`` LLM failed (timeout, model missing, …)."""


class MinIOError(ExternalServiceError):
    """MinIO/S3 failure (network, IAM, missing bucket, body too large, …)."""


class LiveKitError(ExternalServiceError):
    """LiveKit server-side or agent-runtime failure."""


class DataError(CallidateError):
    """Persistence-layer failure (DB query or migration)."""


class RepositoryError(DataError):
    """Repository-layer query/write failure (asyncpg / SQLAlchemy upstream)."""


class MigrationError(DataError):
    """Alembic migration failure (boot-time or admin-triggered)."""


class ValidationError(CallidateError):
    """Input failed boundary validation (Pydantic / Zod / hand-rolled)."""


class NotFoundError(CallidateError):
    """Resource lookup miss at an API boundary → 404 in the §C.2 envelope.

    Raised by route handlers that did a SELECT-then-act sequence and the
    SELECT came back empty (admin PATCH against a missing turn or
    conversation id). The HTTP layer in ``http_app._status_for`` maps it to
    a 404 so the web BFF can surface a clean "no such row" path instead of
    masquerading as an INTERNAL_ERROR.
    """


class DeadLetterError(CallidateError):
    """Terminal failure — the caller must drop the turn (BIBLE §C.2)."""


# =============================================================================
# Envelope rendering — single source of truth for the §C.2 wire shape.
# =============================================================================


def to_envelope(exc: CallidateError, request_id: str) -> dict[str, Any]:
    """Render the §C.2 ``{"error": {…}}`` HTTP envelope.

    The envelope is the same shape on the agent admin port and on the web
    BFF, so the rendering lives here once instead of being copy-pasted in
    every route handler. ``request_id`` is taken verbatim from the
    correlation-id middleware (Stage 2.5) so traces and the envelope share
    the same identifier.

    The ``details`` dict is a *copy* of ``exc.context`` — a route handler
    that augments the envelope (e.g. adds ``"retry_after_s"``) does not
    leak the addition back onto the in-flight exception.
    """
    return {
        "error": {
            "code": exc.code,
            "message": exc.message,
            "request_id": request_id,
            "details": dict(exc.context),
        },
    }


# =============================================================================
# Third-party → Callidate mapping. Idempotent on CallidateError.
# =============================================================================


def from_exception(exc: Exception) -> CallidateError:
    """Map a known third-party exception onto the typed hierarchy.

    The contract is intentionally tight: this helper is for the ``except
    Exception as exc: raise from_exception(exc)`` pattern at service
    boundaries (Sarvam plugin, repository, MinIO uploader, …). Call sites
    that already know the dependency wrap with the specific subclass
    directly — e.g. ``raise SarvamSTTError(…, cause=exc)`` — instead of
    routing through this helper.

    Mapping table (each entry is a ``CallidateError`` subclass; ``cause``
    is always set to ``exc`` so the traceback chain stays intact):

      * ``httpx.TimeoutException``        → ``ExternalServiceError`` (timeout code)
      * ``httpx.HTTPError``               → ``ExternalServiceError``
      * ``asyncpg.PostgresError``         → ``RepositoryError``
      * ``sqlalchemy.exc.SQLAlchemyError``→ ``RepositoryError``
      * ``botocore.exceptions.BotoCoreError`` / ``ClientError`` → ``MinIOError``
      * ``pydantic.ValidationError``      → ``ValidationError``
      * anything else                     → ``CallidateError`` (root)

    The fallback to ``CallidateError`` for unknown types preserves the
    return-type contract — a bare ``raise from_exception(exc)`` will never
    smuggle a non-Callidate exception past the boundary — at the cost of
    losing the specific subclass. Call sites should still log the
    ``unknown_error`` code so we notice the gap and tighten the mapping.
    """
    if isinstance(exc, CallidateError):
        return exc

    message = str(exc) or type(exc).__name__

    # httpx — timeouts get their own code so retries can dispatch on it.
    # The ``TimeoutException`` check must run before ``HTTPError`` because
    # ``TimeoutException`` is a subclass of ``HTTPError`` (httpx 0.28).
    if isinstance(exc, httpx.TimeoutException):
        return ExternalServiceError(
            message,
            code="external_service_timeout",
            cause=exc,
        )
    if isinstance(exc, httpx.HTTPError):
        return ExternalServiceError(
            message,
            code="external_service_http_error",
            cause=exc,
        )

    # asyncpg surfaces server-side errors as PostgresError; SQLAlchemy wraps
    # both DBAPI and async-engine failures under SQLAlchemyError.
    if isinstance(exc, asyncpg.PostgresError):
        return RepositoryError(
            message,
            code="postgres_error",
            cause=exc,
        )
    if isinstance(exc, sqlalchemy.exc.SQLAlchemyError):
        return RepositoryError(
            message,
            code="sqlalchemy_error",
            cause=exc,
        )

    # botocore raises BotoCoreError for client-side issues (config, network)
    # and ClientError for AWS/MinIO-side responses (4xx/5xx with an error
    # code in the body). Both route to the same Callidate class — the
    # caller has the context to distinguish if it matters.
    if isinstance(exc, botocore.exceptions.BotoCoreError | botocore.exceptions.ClientError):
        return MinIOError(
            message,
            code="minio_error",
            cause=exc,
        )

    # pydantic.ValidationError carries a rich per-field error list; keep
    # the structured form under ``details`` so the envelope downstream can
    # render it for the caller. ``include_url=False`` matches the
    # ``config.invalid`` boot log in ``app/config.py`` (no pydantic.dev URLs
    # in ops logs).
    if isinstance(exc, _PydanticValidationError):
        return ValidationError(
            message,
            code="validation_error",
            cause=exc,
            context={"errors": exc.errors(include_url=False)},
        )

    return CallidateError(
        message,
        code="unknown_error",
        cause=exc,
    )
