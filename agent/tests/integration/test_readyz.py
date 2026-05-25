"""End-to-end ``/readyz`` integration coverage (BIBLE §C.5).

This module drives the *fully composed* FastAPI app against real
``testcontainers`` Postgres + MinIO instances, with ``respx`` stubbing
the host-Ollama HTTP surface. The §C.5 DoD bullets translate into the
shape-tests below:

* All three deps healthy → ``200`` + every per-dep status ``"ok"`` +
  ``version`` echoed back.
* Postgres broken → ``503`` + ``postgres: "fail"`` + ``minio: "ok"`` +
  ``ollama: "ok"``.
* MinIO broken → symmetric for the storage probe.
* Ollama ``/api/tags`` missing ``gemma4:e4b`` → ``ollama: "fail"``.
* Ollama unreachable (transport error) → ``ollama: "fail"``.
* ``/healthz`` returns the §C.5 ``status`` + ``version`` shape.
* ``/metrics`` exposes the four §C.5 metric families.

Failure injection strategy. We avoid stopping the testcontainers mid-test
(brittle: re-bootstrapping the dep needs the whole module fixture to
re-run). Instead we *break the singleton accessor* for the duration of one
test by ``monkeypatch.setattr`` on the ``app.api.health`` import sites —
the readyz handler's ``check_*`` functions then see a broken pool /
storage / unreachable URL and surface a ``ReadyResult(status="fail")`` row
the same way they would in production.

Loop discipline. ``TestClient`` spawns a fresh ``anyio`` portal — and
therefore a fresh ``asyncio`` event loop — per construction. asyncpg pools
are bound to the loop that created them, so a module-scoped ``bootstrap_pool``
fixture would leave us with a pool that talks to a loop the request
handler no longer runs on. We sidestep that by NOT pre-bootstrapping:
each test enters the FastAPI lifespan via ``with TestClient(app) as
client:`` and the pool / storage singletons get re-created inside the
TestClient's own loop. The lifespan tears both down at the end of the
``with`` block so the next test starts clean.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import boto3
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ConnectError
from httpx import Response as HttpxResponse
from testcontainers.minio import MinioContainer
from testcontainers.postgres import PostgresContainer

from app.config import get_settings
from app.http_app import create_app
from app.services.storage import StorageService
from tests.conftest import REQUIRED_SECRETS

# Image pins — postgres major mirrors BIBLE §B.1; minio:edge mirrors
# ``tests/integration/test_storage.py`` so both integration paths exercise
# the same MinIO contract.
_PG_IMAGE = "postgres:16"
_MINIO_IMAGE = "minio/minio:edge"

# Bucket name matches the compose default so the StorageService treats this
# fixture identically to the real stack.
_BUCKET = "hr-voice-recordings"

# Ollama base URL the test app should query. We point it at a deterministic
# host name so respx can register a stub against the exact URL the readyz
# handler will request. The respx ``base_url`` MUST line up with the
# ``OLLAMA_BASE_URL`` env value below.
_OLLAMA_BASE_URL = "http://ollama-stub.callidate-test.invalid:11434"


# =============================================================================
# Module-scoped env + container fixtures. Sync — TestClient drives the async
# stack via anyio so the tests themselves stay sync.
# =============================================================================


@pytest.fixture(scope="module")
def monkeypatch_module() -> Iterator[pytest.MonkeyPatch]:
    """Module-scoped ``MonkeyPatch`` — the pytest built-in is function-scoped.

    We need module scope so the env-var setup survives across every test
    in the file; ``MonkeyPatch.undo()`` runs at teardown to restore the
    pre-test environment.
    """
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def valid_env_module(monkeypatch_module: pytest.MonkeyPatch) -> None:
    """Populate required secrets + lock Ollama base URL to the respx stub.

    ``OLLAMA_BASE_URL`` is overridden to the unreachable host above so a
    test that forgets to register a respx stub fails loudly (httpx will
    raise ``ConnectError`` instead of silently hitting an unrelated
    service on the developer's machine).
    """
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch_module.setenv(key, value)
    monkeypatch_module.setenv("OLLAMA_BASE_URL", _OLLAMA_BASE_URL)
    monkeypatch_module.setenv("OLLAMA_MODEL", "gemma4:e4b")
    get_settings.cache_clear()


def _run_alembic_upgrade(dsn_sa: str) -> None:
    """Run ``alembic upgrade head`` against the testcontainer. See
    ``tests/integration/test_repositories.py`` for the rationale around
    resolving ``alembic.ini`` from the agent root."""
    from alembic import command
    from alembic.config import Config

    agent_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(agent_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(agent_root / "migrations"))
    os.environ["DATABASE_URL"] = dsn_sa
    command.upgrade(cfg, "head")


@pytest.fixture(scope="module")
def postgres_container(valid_env_module: None) -> Iterator[str]:
    """Boot Postgres 16, run Alembic upgrade, expose the SQLAlchemy DSN.

    Alembic is run from a *fresh* sync event loop (``command.upgrade``
    internally drives the async engine via ``asyncio.run``), which is
    deliberately decoupled from any test's TestClient loop — the
    migration runs once at module setup and never touches the request
    path again.
    """
    with PostgresContainer(_PG_IMAGE, driver="asyncpg") as pg:
        dsn_sa = pg.get_connection_url()
        os.environ["DATABASE_URL"] = dsn_sa
        get_settings.cache_clear()
        _run_alembic_upgrade(dsn_sa)
        yield dsn_sa


@pytest.fixture(scope="module")
def minio_container(valid_env_module: None) -> Iterator[dict[str, str]]:
    """Boot MinIO, create the audio bucket, expose endpoint + credentials.

    Mirrors the compose ``minio-init`` job by creating the bucket up
    front so the StorageService can assume it exists. Endpoint/credentials
    are written into ``os.environ`` so ``get_settings()`` picks them up
    when the settings cache is cleared below.
    """
    with MinioContainer(image=_MINIO_IMAGE) as minio:
        cfg = minio.get_config()
        endpoint = f"http://{cfg['endpoint']}"

        admin = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=cfg["access_key"],
            aws_secret_access_key=cfg["secret_key"],
            region_name="us-east-1",
        )
        admin.create_bucket(Bucket=_BUCKET)

        os.environ["MINIO_ENDPOINT"] = endpoint
        os.environ["MINIO_ACCESS_KEY"] = cfg["access_key"]
        os.environ["MINIO_SECRET_KEY"] = cfg["secret_key"]
        os.environ["MINIO_BUCKET"] = _BUCKET
        get_settings.cache_clear()

        yield {
            "endpoint": endpoint,
            "access_key": cfg["access_key"],
            "secret_key": cfg["secret_key"],
        }


@pytest.fixture
def app(
    postgres_container: str,
    minio_container: dict[str, str],
) -> FastAPI:
    """Construct a fresh FastAPI app for the test.

    Returning the *uncomposed* app (no TestClient yet) lets each test
    monkeypatch ``app.api.health`` *before* the lifespan fires; once
    ``with TestClient(app)`` enters, the lifespan bootstraps the pool +
    storage on the TestClient's own event loop.
    """
    return create_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Enter the TestClient context — fires the FastAPI lifespan.

    The lifespan bootstraps the asyncpg pool and the MinIO storage
    singleton *inside the TestClient's anyio loop*, which is the same
    loop the request handler runs on. Exiting the ``with`` block tears
    both down so the next test starts with empty singleton slots.
    """
    with TestClient(app) as test_client:
        yield test_client


# =============================================================================
# Helpers.
# =============================================================================


def _ollama_tags_payload(include_model: str | None = "gemma4:e4b") -> dict[str, object]:
    """Build the ``/api/tags`` payload Ollama would return.

    Including ``gemma4:e4b`` simulates the canonical "model pulled" state
    (BIBLE §H.2 ✅); passing ``None`` simulates the failure mode where
    Ollama is up but the model is missing (BIBLE §H.2 — UI shows "service
    starting…").
    """
    models: list[dict[str, str]] = []
    if include_model is not None:
        models.append({"name": include_model, "model": include_model})
    return {"models": models}


# =============================================================================
# Tests — each wraps its httpx call site in ``respx.mock`` so the Ollama
# probe resolves against the stub instead of leaving the test sandbox.
# =============================================================================


def test_readyz_returns_200_when_all_deps_up(client: TestClient) -> None:
    """DoD: ``curl :8080/readyz`` returns 200 with every per-dep status ok."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{_OLLAMA_BASE_URL}/api/tags").mock(
            return_value=HttpxResponse(200, json=_ollama_tags_payload()),
        )

        response = client.get("/readyz")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["postgres"] == "ok"
    assert body["minio"] == "ok"
    assert body["ollama"] == "ok"
    assert body["version"]  # echoed back from app.__version__
    assert "latency_ms" in body["details"]["postgres"]
    assert "latency_ms" in body["details"]["minio"]
    assert "latency_ms" in body["details"]["ollama"]


def test_readyz_returns_503_when_postgres_unreachable(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DoD: killing Postgres → 503 with ``{"postgres": "fail", ...}``.

    We simulate "killed" by swapping the ``get_pool`` accessor for a
    stub that returns a pool whose ``acquire`` immediately raises a
    ``ConnectionError``. The check function lands on the ``except`` arm
    and surfaces a ``ReadyResult(status="fail")`` row.

    Note: we monkeypatch *before* entering the TestClient lifespan
    (otherwise the bootstrap call inside the lifespan would create a
    real pool the patch hides). We still enter the lifespan so the
    storage singleton bootstraps for the MinIO check.
    """
    broken_pool = _BrokenPool()
    monkeypatch.setattr("app.api.health.get_pool", lambda: broken_pool)

    with TestClient(app) as client, respx.mock(assert_all_called=False) as router:
        router.get(f"{_OLLAMA_BASE_URL}/api/tags").mock(
            return_value=HttpxResponse(200, json=_ollama_tags_payload()),
        )

        response = client.get("/readyz")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "fail"
    assert body["postgres"] == "fail"
    assert body["minio"] == "ok"
    assert body["ollama"] == "ok"
    assert "error" in body["details"]["postgres"]


def test_readyz_returns_503_when_minio_unreachable(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop MinIO → 503 with ``{"minio": "fail", ...}``.

    Same swap pattern as postgres: replace the storage accessor with a
    service pointed at a closed loopback port. ``head_bucket`` then
    raises a botocore connection error which the check function maps to
    a ``"fail"`` row.
    """
    broken_storage = StorageService(
        endpoint="http://127.0.0.1:1",  # port 1 is reserved and closed
        access_key="x",
        secret_key="x",
        bucket=_BUCKET,
    )
    monkeypatch.setattr("app.api.health.get_storage", lambda: broken_storage)

    with TestClient(app) as client, respx.mock(assert_all_called=False) as router:
        router.get(f"{_OLLAMA_BASE_URL}/api/tags").mock(
            return_value=HttpxResponse(200, json=_ollama_tags_payload()),
        )

        response = client.get("/readyz")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "fail"
    assert body["minio"] == "fail"
    assert body["postgres"] == "ok"
    assert body["ollama"] == "ok"
    assert "error" in body["details"]["minio"]


def test_readyz_returns_503_when_ollama_lacks_required_model(client: TestClient) -> None:
    """Ollama responding but without ``gemma4:e4b`` → 503 + ``ollama: fail``.

    Mirrors BIBLE §H.2 "Model missing": Ollama process is up, ``/api/tags``
    returns 200, but the canonical tag is absent. The §C.5 ``/readyz``
    contract requires this to flip to 503 so an orchestrator does not
    route traffic to an agent that cannot run a turn.
    """
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{_OLLAMA_BASE_URL}/api/tags").mock(
            return_value=HttpxResponse(200, json=_ollama_tags_payload(include_model=None)),
        )

        response = client.get("/readyz")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "fail"
    assert body["ollama"] == "fail"
    assert body["postgres"] == "ok"
    assert body["minio"] == "ok"
    assert "gemma4:e4b" in body["details"]["ollama"]["error"]


def test_readyz_returns_503_when_ollama_unreachable(client: TestClient) -> None:
    """Ollama daemon completely unreachable → 503 + ``ollama: fail``.

    The respx stub injects a ``ConnectError`` so the call fails at the
    transport level. The check function should map this onto a
    ``"fail"`` row instead of letting it bubble up as an unhandled
    exception (BIBLE §C.5 — ``/readyz`` must never 500).
    """
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{_OLLAMA_BASE_URL}/api/tags").mock(side_effect=ConnectError("nope"))

        response = client.get("/readyz")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "fail"
    assert body["ollama"] == "fail"


def test_healthz_returns_status_ok_and_version(client: TestClient) -> None:
    """``/healthz`` must include the §C.5 ``version`` field so dashboards can
    confirm the image rev without hitting ``/metrics``.
    """
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"]  # any non-empty string is acceptable


def test_metrics_exposes_the_four_metric_families(client: TestClient) -> None:
    """DoD: ``/metrics`` exposes the 4 metric families.

    The HELP+TYPE lines are emitted by ``generate_latest()`` even when no
    samples have been recorded yet (Phase 4 will populate the histograms);
    that's the §C.5 "zero-count histograms" state.
    """
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]

    text = response.text
    assert "callidate_turn_latency_ms" in text
    assert "callidate_turn_errors_total" in text
    assert "callidate_active_conversations" in text
    assert "callidate_failed_turns_total" in text


# =============================================================================
# Helpers — broken pool stub used by the postgres-failure test.
# =============================================================================


class _BrokenPool:
    """``PgPool``-shaped stub whose ``acquire`` raises immediately.

    Matches the surface ``check_postgres`` exercises (``async with
    pool.acquire() as conn``) so the check function lands on the
    ``except`` arm and returns a ``ReadyResult(status="fail")``. We
    avoid subclassing ``PgPool`` so the test doesn't need a real
    ``asyncpg.Pool`` for construction.
    """

    def acquire(self) -> _BrokenAcquire:
        return _BrokenAcquire()


class _BrokenAcquire:
    """Async context manager that raises ``ConnectionError`` on ``__aenter__``."""

    async def __aenter__(self) -> None:
        raise ConnectionError("simulated postgres outage")

    async def __aexit__(self, *args: object) -> None:  # pragma: no cover — never enters
        return None
