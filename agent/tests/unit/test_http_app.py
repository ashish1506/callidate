"""Unit tests for ``agent/app/http_app.py`` + middleware (BIBLE §C.5).

Three layers:

  * **Factory composition** — ``create_app()`` returns a FastAPI app with
    the documented middleware stack and exception handlers attached. The
    middleware *registration* order (which is the reverse of the runtime
    execution order; see ``http_app.create_app``) is asserted explicitly
    so a future refactor that flips the inversion is loud.
  * **Status-code mapping** — ``_status_for`` is the single source of
    truth for the §C.2 → HTTP-status translation. Every concrete error
    subclass in ``app.errors`` has a parametrized assertion.
  * **Token bucket** — ``TokenBucket.take`` is exercised in isolation so
    the rate-limit semantics (warm-start full, refill at rate_per_s, cap
    at capacity, surface ``retry_after_s`` when empty) are pinned outside
    of any middleware ceremony.

Integration tests in ``tests/integration/test_middleware.py`` drive the
fully composed app through ``TestClient`` and cover the §C.5 DoD bullets
(``x-request-id`` echo, forced-error envelope, rate-limit behaviour by
profile).
"""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware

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
)
from app.http_app import _status_for, create_app
from app.middleware import (
    CorrelationIdMiddleware,
    RateLimitMiddleware,
    RequestLogMiddleware,
)
from app.middleware.rate_limit import TokenBucket

# -----------------------------------------------------------------------------
# Factory composition — middleware + handlers + routes.
# -----------------------------------------------------------------------------


def test_create_app_returns_fastapi_instance(valid_env: None) -> None:
    """Smoke check — the factory at least returns a FastAPI."""
    app = create_app()
    assert isinstance(app, FastAPI)


def test_create_app_mounts_healthz_route(valid_env: None) -> None:
    """``/healthz`` is the §C.5 liveness path and must live at the root."""
    app = create_app()
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/healthz" in paths


def test_create_app_registers_middleware_in_reverse_execution_order(
    valid_env: None,
) -> None:
    """Registration order is the reverse of execution order (Starlette wraps
    inside-out). We register RateLimit → RequestLog → Correlation, so when
    we look at ``app.user_middleware`` the first entry should be the
    outermost-executing one (CorrelationIdMiddleware).
    """
    app = create_app()
    classes = [mw.cls for mw in app.user_middleware]
    # ``user_middleware`` is the registration list in reverse — FastAPI
    # builds the actual stack from it inside-out. The first element here
    # is the outermost runtime middleware. See ``http_app.create_app``.
    assert classes[0] is CorrelationIdMiddleware
    assert classes[1] is RequestLogMiddleware
    assert classes[2] is RateLimitMiddleware


def test_create_app_registers_callidate_error_handler(valid_env: None) -> None:
    """``CallidateError`` is registered so route-raised typed errors land
    on the envelope renderer instead of FastAPI's default 500 page."""
    app = create_app()
    assert CallidateError in app.exception_handlers


def test_create_app_registers_unhandled_exception_handler(valid_env: None) -> None:
    """``Exception`` catch-all is registered so a raw Python error still
    produces a §C.2-shaped envelope rather than a stack trace."""
    app = create_app()
    assert Exception in app.exception_handlers


def test_each_middleware_is_a_base_http_middleware_subclass() -> None:
    """All three middlewares share the BaseHTTPMiddleware contract —
    refactoring to pure-ASGI later would break ``dispatch(request, call_next)``
    consumers, so the class identity is worth pinning."""
    for cls in (CorrelationIdMiddleware, RequestLogMiddleware, RateLimitMiddleware):
        assert issubclass(cls, BaseHTTPMiddleware), f"{cls.__name__} must be BaseHTTPMiddleware"


# -----------------------------------------------------------------------------
# _status_for — §C.2 → HTTP status mapping.
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "expected_status"),
    [
        # 400 — client-side input failure.
        (ValidationError, 400),
        # 502 — upstream failure. Every ExternalServiceError subclass routes
        # to this status so the LB and alerting can dispatch on it.
        (ExternalServiceError, 502),
        (SarvamSTTError, 502),
        (SarvamTTSError, 502),
        (OllamaError, 502),
        (MinIOError, 502),
        (LiveKitError, 502),
        # 500 — internal failure (config / data / dead-letter / root).
        (CallidateError, 500),
        (ConfigError, 500),
        (DataError, 500),
        (RepositoryError, 500),
        (MigrationError, 500),
        (DeadLetterError, 500),
    ],
)
def test_status_for_maps_error_class_to_http_status(
    cls: type[CallidateError],
    expected_status: int,
) -> None:
    """Every concrete BIBLE §C.2 subclass has a documented status."""
    assert _status_for(cls("oops")) == expected_status


# -----------------------------------------------------------------------------
# TokenBucket — rate-limit primitive, exercised without the middleware.
# -----------------------------------------------------------------------------


def test_token_bucket_take_allows_when_tokens_available() -> None:
    """A bucket with full capacity hands out tokens until it's empty."""
    bucket = TokenBucket(capacity=3.0, rate_per_s=1.0, tokens=3.0, last_refill=0.0)

    for _ in range(3):
        allowed, _ = bucket.take(now=0.0)
        assert allowed

    # The 4th request finds zero tokens and zero elapsed time — denied.
    allowed, retry_after = bucket.take(now=0.0)
    assert not allowed
    assert retry_after == pytest.approx(1.0)  # 1/rate_per_s


def test_token_bucket_refills_at_rate_per_s() -> None:
    """One second later, ``rate_per_s`` tokens are back in the bucket."""
    bucket = TokenBucket(capacity=10.0, rate_per_s=5.0, tokens=0.0, last_refill=0.0)

    # 0.2s elapsed → 1 token refilled — exactly enough for one request.
    allowed, _ = bucket.take(now=0.2)
    assert allowed


def test_token_bucket_caps_refill_at_capacity() -> None:
    """A long idle period cannot push tokens above the capacity cap."""
    bucket = TokenBucket(capacity=5.0, rate_per_s=10.0, tokens=0.0, last_refill=0.0)

    # 100s elapsed would refill 1000 tokens absent the cap. We assert that
    # the cap holds by draining capacity+1 then noticing the +1 is denied.
    for _ in range(5):
        allowed, _ = bucket.take(now=100.0)
        assert allowed

    allowed, _ = bucket.take(now=100.0)
    assert not allowed


def test_token_bucket_uses_monotonic_clock_safely() -> None:
    """Using ``time.monotonic()`` directly produces a positive elapsed value.

    Pinned because a regression to ``time.time()`` would expose us to
    wall-clock jumps producing negative elapsed → effectively unbounded
    refill. The assertion here is qualitative — we just verify the
    primitive does not crash when fed real monotonic timestamps.
    """
    now = time.monotonic()
    bucket = TokenBucket(capacity=2.0, rate_per_s=1.0, tokens=2.0, last_refill=now)

    allowed, _ = bucket.take(now=time.monotonic())
    assert allowed
