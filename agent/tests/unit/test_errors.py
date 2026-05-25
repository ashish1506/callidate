"""Unit tests for ``agent/app/errors.py`` (BIBLE §C.2).

Four concern groups, mapped onto the Stage 2.4 DoD:

  * **Serialization** — every subclass round-trips through the
    ``message`` / ``code`` / ``cause`` / ``context`` surface that
    ``to_envelope`` and structlog both depend on. The default ``code`` is
    derived from the class name in snake_case, so the conversion itself is
    pinned (``SarvamSTTError`` → ``sarvam_stt_error``, ``MinIOError`` →
    ``min_io_error``) — a refactor that flips the algorithm would silently
    rename every error code on the wire.
  * **Hierarchy** — the §C.2 tree is reproduced as ``isinstance``
    assertions so a regression that re-parents (say) ``SarvamSTTError``
    away from ``ExternalServiceError`` trips a test instead of leaking
    out through a downstream ``except ExternalServiceError`` that no
    longer catches it.
  * **Envelope shape** — ``to_envelope`` is the single source of truth for
    the §C.2 wire format. The test asserts the literal dict-of-dict
    structure (``code``/``message``/``request_id``/``details``) and that
    ``details`` is a *copy* of the context — a route handler that mutates
    the envelope must not retroactively change the raised exception.
  * **``from_exception`` mapping** — five third-party exception types
    (well over the DoD floor of four) plus the ``CallidateError``
    idempotency case and the unknown-type fallback. ``cause`` is asserted
    on every mapping so the traceback chain survives the wrap.
"""

from __future__ import annotations

import asyncpg
import botocore.exceptions
import httpx
import pytest
import sqlalchemy.exc
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from app.errors import (
    CallidateError,
    ConfigError,
    DataError,
    DeadLetterError,
    ExternalServiceError,
    LiveKitError,
    MigrationError,
    MinIOError,
    OllamaError,
    RepositoryError,
    SarvamSTTError,
    SarvamTTSError,
    ValidationError,
    from_exception,
    to_envelope,
)

# -----------------------------------------------------------------------------
# Serialization — constructor + default code derivation.
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "expected_code"),
    [
        (CallidateError, "callidate_error"),
        (ConfigError, "config_error"),
        (ExternalServiceError, "external_service_error"),
        # Consecutive uppercase runs (acronyms) must survive intact —
        # SarvamSTTError → sarvam_stt_error, *not* sarvam_s_t_t_error.
        (SarvamSTTError, "sarvam_stt_error"),
        (SarvamTTSError, "sarvam_tts_error"),
        (OllamaError, "ollama_error"),
        (MinIOError, "min_io_error"),
        (LiveKitError, "live_kit_error"),
        (DataError, "data_error"),
        (RepositoryError, "repository_error"),
        (MigrationError, "migration_error"),
        (ValidationError, "validation_error"),
        (DeadLetterError, "dead_letter_error"),
    ],
)
def test_default_code_is_class_name_in_snake_case(
    cls: type[CallidateError], expected_code: str
) -> None:
    """Every subclass derives its default ``code`` from the class name."""
    err = cls("oops")
    assert err.code == expected_code


def test_explicit_code_overrides_default() -> None:
    """The BIBLE §C.2 envelope example uses ``SARVAM_STT_TIMEOUT`` — explicit
    codes flow through verbatim so callers control the wire string."""
    err = SarvamSTTError("timed out", code="SARVAM_STT_TIMEOUT")
    assert err.code == "SARVAM_STT_TIMEOUT"


def test_constructor_populates_full_attribute_surface() -> None:
    """``message`` / ``cause`` / ``context`` round-trip through the kwargs."""
    cause = RuntimeError("upstream blast")
    context = {"attempt": 3, "endpoint": "https://api.sarvam.ai/stt"}

    err = SarvamSTTError("sarvam STT failed", cause=cause, context=context)

    assert err.message == "sarvam STT failed"
    assert str(err) == "sarvam STT failed"  # Exception.__str__ behaviour.
    assert err.cause is cause
    assert err.context == context
    # PEP 3134 chaining — traceback formatter will surface ``cause``.
    assert err.__cause__ is cause


def test_context_defaults_to_empty_dict() -> None:
    """Missing ``context`` kwarg → empty dict (never ``None``).

    Downstream call sites read ``err.context["…"]`` defensively; the
    empty-dict default keeps them from having to ``or {}`` everywhere.
    """
    err = ConfigError("missing SARVAM_API_KEY")
    assert err.context == {}


def test_context_is_isolated_from_caller_dict() -> None:
    """Mutating the caller's dict after raising must not mutate the error.

    The §C.2 envelope is rendered later (potentially by a different
    coroutine); a shared reference would let a caller silently re-shape
    the envelope after the fact.
    """
    payload = {"attempt": 1}
    err = SarvamSTTError("transient", context=payload)

    payload["attempt"] = 99

    assert err.context == {"attempt": 1}


# -----------------------------------------------------------------------------
# Hierarchy — the §C.2 tree, asserted via isinstance.
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "ancestors"),
    [
        (ConfigError, (CallidateError, Exception)),
        (ExternalServiceError, (CallidateError, Exception)),
        (SarvamSTTError, (ExternalServiceError, CallidateError, Exception)),
        (SarvamTTSError, (ExternalServiceError, CallidateError, Exception)),
        (OllamaError, (ExternalServiceError, CallidateError, Exception)),
        (MinIOError, (ExternalServiceError, CallidateError, Exception)),
        (LiveKitError, (ExternalServiceError, CallidateError, Exception)),
        (DataError, (CallidateError, Exception)),
        (RepositoryError, (DataError, CallidateError, Exception)),
        (MigrationError, (DataError, CallidateError, Exception)),
        (ValidationError, (CallidateError, Exception)),
        (DeadLetterError, (CallidateError, Exception)),
    ],
)
def test_hierarchy_isinstance_relationships(
    cls: type[CallidateError], ancestors: tuple[type, ...]
) -> None:
    """Every BIBLE §C.2 subclass is an instance of its documented ancestors."""
    err = cls("oops")
    for ancestor in ancestors:
        assert isinstance(err, ancestor), f"{cls.__name__} should be a {ancestor.__name__}"


def test_data_error_and_external_service_error_are_disjoint() -> None:
    """A ``RepositoryError`` is not catchable as an ``ExternalServiceError``.

    BIBLE §C.2 splits these for a reason — DB failures get the dead-letter
    treatment, external services get retry/CB. A misrouted parent would
    let the wrong recovery policy fire.
    """
    repo_err = RepositoryError("query failed")
    assert not isinstance(repo_err, ExternalServiceError)

    sarvam_err = SarvamSTTError("transcribe failed")
    assert not isinstance(sarvam_err, DataError)


# -----------------------------------------------------------------------------
# to_envelope — single source of truth for the §C.2 wire shape.
# -----------------------------------------------------------------------------


def test_to_envelope_returns_full_section_c2_shape() -> None:
    """Returns the literal ``{"error": {code, message, request_id, details}}``
    shape from BIBLE §C.2."""
    err = SarvamSTTError(
        "Sarvam STT timed out after 8s",
        code="SARVAM_STT_TIMEOUT",
        context={"endpoint": "https://api.sarvam.ai/speech-to-text"},
    )

    envelope = to_envelope(err, request_id="req_7e2c")

    assert envelope == {
        "error": {
            "code": "SARVAM_STT_TIMEOUT",
            "message": "Sarvam STT timed out after 8s",
            "request_id": "req_7e2c",
            "details": {"endpoint": "https://api.sarvam.ai/speech-to-text"},
        },
    }


def test_to_envelope_uses_default_code_when_unset() -> None:
    """Callers that don't override ``code`` get the snake_case default."""
    err = OllamaError("model not loaded")

    envelope = to_envelope(err, request_id="req_xyz")

    assert envelope["error"]["code"] == "ollama_error"


def test_to_envelope_emits_empty_details_when_context_unset() -> None:
    """Missing ``context`` → ``"details": {}`` (never missing/None).

    The §C.2 example always shows a ``details`` key; clients can rely on
    its presence even when the agent has nothing structured to add.
    """
    err = ConfigError("boot failed")

    envelope = to_envelope(err, request_id="req_boot")

    assert envelope["error"]["details"] == {}


def test_to_envelope_details_is_a_copy_not_a_reference() -> None:
    """Mutating the envelope must not mutate the raised exception.

    A handler may augment ``details`` (add ``"retry_after_s"`` etc.)
    before serialising; that augmentation must not leak back to ``err``.
    """
    err = SarvamTTSError("upstream slow", context={"attempt": 1})

    envelope = to_envelope(err, request_id="req_abc")
    envelope["error"]["details"]["retry_after_s"] = 5

    assert err.context == {"attempt": 1}


# -----------------------------------------------------------------------------
# from_exception — third-party mapping (≥ 4 types per DoD; this asserts 5).
# -----------------------------------------------------------------------------


def test_from_exception_is_idempotent_on_callidate_error() -> None:
    """A ``CallidateError`` round-trips unchanged so wrappers can stack."""
    original = SarvamSTTError("already wrapped")

    result = from_exception(original)

    assert result is original


def test_from_exception_maps_httpx_timeout_to_external_service_error() -> None:
    """``httpx.TimeoutException`` is the canonical Sarvam/Ollama timeout."""
    cause = httpx.ConnectTimeout("connect timeout after 8s")

    result = from_exception(cause)

    assert isinstance(result, ExternalServiceError)
    assert result.code == "external_service_timeout"
    assert result.cause is cause
    assert result.__cause__ is cause


def test_from_exception_maps_other_httpx_errors_to_external_service_error() -> None:
    """Non-timeout httpx failures still route to ExternalServiceError.

    The ``TimeoutException`` check must precede the generic ``HTTPError``
    branch (TimeoutException ⊂ HTTPError in httpx). This test pins the
    fallback by raising a non-timeout HTTPError.
    """
    cause = httpx.ProtocolError("malformed response")

    result = from_exception(cause)

    assert isinstance(result, ExternalServiceError)
    assert result.code == "external_service_http_error"
    assert result.cause is cause


def test_from_exception_maps_asyncpg_postgres_error_to_repository_error() -> None:
    """asyncpg server-side errors land in the repository bucket."""
    cause = asyncpg.PostgresError("relation does not exist")

    result = from_exception(cause)

    assert isinstance(result, RepositoryError)
    assert result.code == "postgres_error"
    assert result.cause is cause


def test_from_exception_maps_sqlalchemy_error_to_repository_error() -> None:
    """SQLAlchemy wraps both sync and async DBAPI failures."""
    cause = sqlalchemy.exc.OperationalError("statement", {}, Exception("boom"))

    result = from_exception(cause)

    assert isinstance(result, RepositoryError)
    assert result.code == "sqlalchemy_error"
    assert result.cause is cause


def test_from_exception_maps_botocore_client_error_to_minio_error() -> None:
    """botocore.ClientError is what MinIO surfaces for 4xx/5xx responses."""
    cause = botocore.exceptions.ClientError(
        error_response={"Error": {"Code": "NoSuchKey", "Message": "Not found"}},
        operation_name="GetObject",
    )

    result = from_exception(cause)

    assert isinstance(result, MinIOError)
    assert result.code == "minio_error"
    assert result.cause is cause


def test_from_exception_maps_botocore_core_error_to_minio_error() -> None:
    """BotoCoreError covers client-side (config/network) failures too."""
    cause = botocore.exceptions.EndpointConnectionError(
        endpoint_url="http://minio:9000",
    )

    result = from_exception(cause)

    assert isinstance(result, MinIOError)
    assert result.code == "minio_error"
    assert result.cause is cause


def test_from_exception_maps_pydantic_validation_error() -> None:
    """Pydantic boundary failures route to our ``ValidationError`` with the
    structured per-field error list preserved under ``context['errors']``."""

    class _Probe(BaseModel):
        port: int

    with pytest.raises(PydanticValidationError) as exc_info:
        _Probe(port="not-an-int")  # type: ignore[arg-type]
    cause = exc_info.value

    result = from_exception(cause)

    assert isinstance(result, ValidationError)
    assert result.code == "validation_error"
    assert result.cause is cause
    assert "errors" in result.context
    assert len(result.context["errors"]) >= 1
    # ``include_url=False`` keeps pydantic.dev URLs out of the envelope.
    assert all("url" not in entry for entry in result.context["errors"])


def test_from_exception_falls_back_to_root_for_unknown_types() -> None:
    """An unknown exception type maps onto ``CallidateError`` itself so the
    return-type contract holds — but the specific subclass is lost. The
    ``unknown_error`` code makes the gap auditable in logs."""
    cause = RuntimeError("something we have not mapped yet")

    result = from_exception(cause)

    assert type(result) is CallidateError
    assert result.code == "unknown_error"
    assert result.cause is cause
    assert result.message == "something we have not mapped yet"
