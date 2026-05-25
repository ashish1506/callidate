"""Integration tests for the agent's HTTP middleware stack (BIBLE §C.5).

These tests drive the **fully composed** app through ``TestClient`` and
cover the Stage 2.5 DoD bullets verbatim:

  * ``GET /healthz`` returns ``200 {"status":"ok"}``.
  * Every response — success or error — carries an ``x-request-id`` header.
  * A caller-supplied ``x-request-id`` is echoed back unchanged.
  * A route that raises ``CallidateError`` returns the §C.2 envelope and
    a status code derived from the error subclass.
  * A route that raises a non-Callidate exception returns the generic
    ``internal_error`` envelope.
  * ``RateLimitMiddleware`` is a no-op in dev and enforces token-bucket
    behaviour in prod.

The rate-limit prod test builds its own tiny app rather than reusing the
factory because the production rate (10 rps / burst 30) is impractical
to exercise in a sub-second test. The middleware logic itself is the
same — see ``app/middleware/rate_limit.py``.
"""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import (
    CallidateError,
    OllamaError,
    SarvamSTTError,
    ValidationError,
)
from app.http_app import create_app
from app.middleware import (
    CorrelationIdMiddleware,
    RateLimitMiddleware,
    RequestLogMiddleware,
)

_UUID_HEX_RE = re.compile(r"^[0-9a-f-]{36}$")


# -----------------------------------------------------------------------------
# Test app — wires the real factory and adds two raise-on-purpose routes.
#
# Adding the routes here (instead of in production code) keeps the
# error-handler tests authentic — they go through the same middleware,
# the same exception dispatcher, and the same envelope renderer that a
# real route would — without leaking test scaffolding into shipped code.
# -----------------------------------------------------------------------------


@pytest.fixture
def test_app(valid_env: None) -> FastAPI:
    """Fully composed FastAPI app + two failure routes for the envelope tests.

    ``with_db=False`` skips the Stage 2.6 lifespan hook that bootstraps the
    asyncpg pool. These tests probe the HTTP middleware surface only — the
    repository roundtrip lives in ``tests/integration/test_repositories.py``
    behind its own testcontainers Postgres.
    """
    app = create_app(with_db=False)

    @app.get("/_test/raise/{kind}")
    async def _raise(kind: str) -> dict[str, str]:  # pragma: no cover — raises
        if kind == "validation":
            raise ValidationError("payload rejected", context={"field": "tester_name"})
        if kind == "sarvam":
            raise SarvamSTTError("upstream timeout", code="SARVAM_STT_TIMEOUT")
        if kind == "ollama":
            raise OllamaError("model not loaded")
        if kind == "root":
            raise CallidateError("generic typed error")
        if kind == "unhandled":
            raise RuntimeError("oops — uncaught bug")
        return {"kind": kind}

    return app


@pytest.fixture
def client(test_app: FastAPI) -> TestClient:
    """Reusable HTTP client over the test app."""
    return TestClient(test_app)


# -----------------------------------------------------------------------------
# /healthz — the §C.5 liveness contract.
# -----------------------------------------------------------------------------


def test_healthz_returns_status_ok(client: TestClient) -> None:
    """DoD: ``curl :8080/healthz`` returns 200 JSON ``{"status":"ok", "version": ...}``.

    Stage 2.7 extended the body with the §C.5 ``version`` field so dashboards
    can confirm the running image rev without scraping ``/metrics``.
    """
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"]  # any non-empty string is acceptable


def test_healthz_response_carries_x_request_id_header(client: TestClient) -> None:
    """DoD: every response carries ``x-request-id``."""
    response = client.get("/healthz")
    assert "x-request-id" in response.headers
    assert _UUID_HEX_RE.match(response.headers["x-request-id"])


def test_healthz_generates_a_unique_request_id_per_request(client: TestClient) -> None:
    """Two requests without a caller-supplied header get two distinct UUIDs."""
    first = client.get("/healthz").headers["x-request-id"]
    second = client.get("/healthz").headers["x-request-id"]
    assert first != second


def test_caller_supplied_request_id_is_echoed_unchanged(client: TestClient) -> None:
    """A trusted upstream (the web BFF) sets the header; we propagate it.

    Per BIBLE §C.5, both runtimes accept an incoming ``x-request-id`` so
    cross-service traces share one identifier.
    """
    incoming = "req_" + uuid.uuid4().hex
    response = client.get("/healthz", headers={"x-request-id": incoming})
    assert response.headers["x-request-id"] == incoming


# -----------------------------------------------------------------------------
# Exception envelope — every CallidateError subclass and the generic catch-all.
# -----------------------------------------------------------------------------


def test_callidate_validation_error_returns_400_envelope(client: TestClient) -> None:
    """ValidationError → 400 with §C.2 envelope; ``details`` carries context."""
    response = client.get("/_test/raise/validation")

    assert response.status_code == 400
    body = response.json()
    assert body == {
        "error": {
            "code": "validation_error",
            "message": "payload rejected",
            "request_id": response.headers["x-request-id"],
            "details": {"field": "tester_name"},
        },
    }


def test_callidate_sarvam_error_returns_502_envelope(client: TestClient) -> None:
    """Upstream-failure subclasses route to 502 with an explicit caller code."""
    response = client.get("/_test/raise/sarvam")

    assert response.status_code == 502
    body = response.json()
    assert body["error"]["code"] == "SARVAM_STT_TIMEOUT"
    assert body["error"]["message"] == "upstream timeout"
    assert body["error"]["request_id"] == response.headers["x-request-id"]


def test_callidate_ollama_error_returns_502_envelope(client: TestClient) -> None:
    """A second upstream subclass — pins the 502 default for the whole family."""
    response = client.get("/_test/raise/ollama")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "ollama_error"


def test_callidate_root_error_returns_500_envelope(client: TestClient) -> None:
    """The bare ``CallidateError`` falls into the catch-all 500 bucket."""
    response = client.get("/_test/raise/root")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "callidate_error"
    assert body["error"]["message"] == "generic typed error"


def test_unhandled_exception_returns_generic_500_envelope(client: TestClient) -> None:
    """A non-Callidate exception still produces a §C.2-shaped envelope.

    DoD: forced error returns a shaped envelope. The ``code`` is the literal
    ``internal_error`` so dashboards can alert distinctly on "a bug leaked
    through" vs "a typed failure mode fired".
    """
    # TestClient's default raises server exceptions out of the request
    # cycle for visibility. We disable that so the registered Exception
    # handler runs and renders the envelope — which is what happens under
    # uvicorn in any real deployment.
    response = TestClient(client.app, raise_server_exceptions=False).get(
        "/_test/raise/unhandled",
    )

    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert body["error"]["message"] == "Internal Server Error"
    assert body["error"]["request_id"] == response.headers["x-request-id"]
    assert body["error"]["details"] == {}


def test_error_responses_also_carry_request_id_header(client: TestClient) -> None:
    """The correlation header is set even on failure paths (the middleware
    wraps both success and error responses)."""
    response = client.get("/_test/raise/validation")
    assert "x-request-id" in response.headers
    # And it's a UUID since no caller header was supplied.
    assert _UUID_HEX_RE.match(response.headers["x-request-id"])


# -----------------------------------------------------------------------------
# RateLimitMiddleware — no-op in dev; token-bucket in prod.
# -----------------------------------------------------------------------------


def test_rate_limit_is_no_op_in_dev_profile(client: TestClient) -> None:
    """Default valid_env is CALLIDATE_ENV=dev → no 429 even under burst."""
    for _ in range(50):  # comfortably above the prod burst (30)
        assert client.get("/healthz").status_code == 200


def _make_prod_rate_limit_app(burst: int, rate_per_s: float) -> FastAPI:
    """Standalone Starlette/FastAPI app with only the rate limiter mounted.

    Bypasses the full factory so we can crank ``burst`` and ``rate_per_s``
    down to test-friendly values without changing production defaults.
    """
    app = FastAPI()

    @app.get("/ping")
    async def _ping() -> dict[str, str]:
        return {"pong": "ok"}

    # We still want the correlation header on 429s — register the same
    # middleware stack the real factory uses.
    app.add_middleware(
        RateLimitMiddleware,
        env="prod",
        rate_per_s=rate_per_s,
        burst=burst,
    )
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(CorrelationIdMiddleware)
    return app


def test_rate_limit_returns_429_after_burst_in_prod() -> None:
    """Burst=2 → first two requests pass, third gets 429 with retry-after."""
    app = _make_prod_rate_limit_app(burst=2, rate_per_s=0.001)
    client = TestClient(app)

    assert client.get("/ping").status_code == 200
    assert client.get("/ping").status_code == 200

    blocked = client.get("/ping")
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After") is not None
    # 429 still ships the §C.2 envelope.
    body = blocked.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["details"]["retry_after_s"] >= 1


def test_rate_limit_429_carries_correlation_header() -> None:
    """A rate-limited response still propagates ``x-request-id`` so a
    caller can find the matching log line.
    """
    app = _make_prod_rate_limit_app(burst=1, rate_per_s=0.001)
    client = TestClient(app)

    client.get("/ping")  # consume the only token
    blocked = client.get("/ping")

    assert blocked.status_code == 429
    assert "x-request-id" in blocked.headers
    assert _UUID_HEX_RE.match(blocked.headers["x-request-id"])
