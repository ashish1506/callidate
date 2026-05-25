"""Liveness + readiness probes (BIBLE §C.5).

Two endpoints with deliberately different semantics:

* ``/healthz`` — *liveness*. Answers ``200 {"status":"ok", "version": ...}``
  the moment the FastAPI process is past startup. Per §C.5 it must not
  touch the DB, MinIO, or Ollama; if any of those flap, an orchestrator
  watching ``/healthz`` would needlessly restart a fundamentally healthy
  agent and amplify the outage. The Dockerfile ``HEALTHCHECK`` and the
  compose stack-status probe both target this route, so the response shape
  is part of the operational contract — the ``version`` field is read by
  rollout dashboards to confirm the image they expect is actually running.

* ``/readyz`` — *readiness*. Probes the three external dependencies in
  parallel with a 1 s per-dep timeout: Postgres (``SELECT 1`` through the
  pool), MinIO (``head_bucket``), Ollama (``GET /api/tags`` + ``gemma4:e4b``
  present). Returns ``200`` only when all three are OK; otherwise ``503``
  with per-dep status so the operator can see at a glance which dep is
  out. The parallel fan-out keeps the 99th-percentile readyz latency at
  roughly ``max(deps) ≈ 1 s`` instead of the ``sum(deps) ≈ 3 s`` a serial
  loop would produce.

Each check is a free-standing async function so the integration test can
exercise it in isolation. The handler composes them via ``asyncio.gather``
and renders the §C.5 envelope; the gather always completes because each
check function catches its own exceptions and surfaces them as a
``ReadyResult`` row (a raise inside one check would cancel the others
mid-flight, which is exactly the behaviour we don't want).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import Any

import httpx
import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app import __version__
from app.config import get_settings
from app.repositories.pg import PgPool, get_pool
from app.services.storage import StorageService, get_storage

__all__ = ["HealthResponse", "ReadyResult", "router"]


_log = structlog.get_logger("app.api.health")

# §C.5: every per-dep probe must answer within 1 s; the handler fans out in
# parallel so the worst-case wall-clock for /readyz is one timeout slot.
_PROBE_TIMEOUT_S = 1.0


class HealthResponse(BaseModel):
    """Liveness probe body. The ``version`` field is part of the §C.5 contract
    and lets dashboards confirm the running image without hitting ``/metrics``.
    """

    status: str = "ok"
    version: str


@dataclass(frozen=True, slots=True)
class ReadyResult:
    """One row in the ``/readyz`` envelope.

    ``status`` is the literal ``"ok"`` or ``"fail"`` string the §C.5 example
    payload prescribes (``{"postgres": "fail", ...}``). ``latency_ms`` is set
    on success and ``error`` on failure — keeping the two fields disjoint
    means the rendered envelope never carries a misleading ``error: null``
    next to a successful probe.
    """

    status: str
    latency_ms: int | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


router = APIRouter(tags=["health"])


# -----------------------------------------------------------------------------
# /healthz — process is up; no external deps consulted.
# -----------------------------------------------------------------------------


@router.get("/healthz", response_model=HealthResponse, summary="Liveness probe")
async def healthz() -> HealthResponse:
    """Return ``{"status":"ok", "version": ...}`` if the process is up."""
    return HealthResponse(status="ok", version=__version__)


# -----------------------------------------------------------------------------
# Per-dep readiness checks — each catches its own exceptions and turns them
# into a ``ReadyResult`` row so the outer ``asyncio.gather`` never sees a raise.
# -----------------------------------------------------------------------------


def _err_label(exc: BaseException) -> str:
    """Render an exception as ``ClassName: message`` for the readyz envelope.

    A bare ``str(exc)`` loses the type and an empty message would leave the
    operator squinting at ``"error": ""``. Pinning the class name keeps
    the failure mode legible (e.g. ``ConnectionRefusedError`` vs
    ``TimeoutError``) without dragging the full traceback into the response.
    """
    detail = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {detail}" if detail else name


async def check_postgres(pool: PgPool, *, timeout_s: float = _PROBE_TIMEOUT_S) -> ReadyResult:
    """``SELECT 1`` via the pool, bounded by ``timeout_s``.

    A pool that has never been bootstrapped raises ``RepositoryError``
    inside ``get_pool``; the handler resolves that lookup outside this
    function so this body only needs to defend against runtime DB
    failures (connection lost, statement timeout, etc.).
    """
    started = monotonic()
    try:
        async with asyncio.timeout(timeout_s), pool.acquire() as conn:
            await conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — readyz must never raise (asyncio.timeout raises TimeoutError, a subclass of Exception)
        return ReadyResult(status="fail", error=_err_label(exc))
    return ReadyResult(status="ok", latency_ms=int((monotonic() - started) * 1000))


async def check_minio(
    storage: StorageService, *, timeout_s: float = _PROBE_TIMEOUT_S
) -> ReadyResult:
    """``head_bucket`` via the storage service, bounded by ``timeout_s``.

    boto3 is synchronous so the call runs in a worker thread; ``wait_for``
    cancels the awaiting coroutine when the timeout elapses, releasing the
    /readyz handler even if MinIO is wedged. The thread itself may continue
    to completion in the background, which is acceptable at the §C.5 probe
    cadence (10 s) and bounded by the boto3 client's per-call socket
    timeouts (configured in ``StorageService.__init__``).
    """
    started = monotonic()
    try:
        await asyncio.wait_for(asyncio.to_thread(storage.head_bucket), timeout=timeout_s)
    except Exception as exc:  # noqa: BLE001 — readyz must never raise (asyncio.timeout raises TimeoutError, a subclass of Exception)
        return ReadyResult(status="fail", error=_err_label(exc))
    return ReadyResult(status="ok", latency_ms=int((monotonic() - started) * 1000))


async def check_ollama(
    base_url: str,
    expected_model: str,
    *,
    timeout_s: float = _PROBE_TIMEOUT_S,
) -> ReadyResult:
    """``GET {base_url}/api/tags`` and assert ``expected_model`` is present.

    Failure modes mapped onto ``"fail"`` rows:

      * HTTP error / non-2xx — Ollama process is up but unhappy.
      * Connection / timeout error — Ollama is unreachable.
      * Response missing the expected model — model is not pulled (BIBLE
        §H.2: the canonical "service starting…" state).
    """
    started = monotonic()
    url = f"{base_url.rstrip('/')}/api/tags"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return ReadyResult(status="fail", error=_err_label(exc))

    # ``/api/tags`` returns ``{"models": [{"name": "...", "model": "..."}, ...]}``.
    # We accept either ``name`` or ``model`` (Ollama 0.x → 0.2.x renamed the
    # field) so the check survives a minor version bump without churn.
    tags: set[str] = set()
    for entry in payload.get("models", []) or []:
        if isinstance(entry, dict):
            for key in ("name", "model"):
                value = entry.get(key)
                if isinstance(value, str):
                    tags.add(value)

    if expected_model not in tags:
        return ReadyResult(
            status="fail",
            error=f"model {expected_model!r} not present in /api/tags",
        )
    return ReadyResult(status="ok", latency_ms=int((monotonic() - started) * 1000))


# -----------------------------------------------------------------------------
# /readyz — fan out, render the §C.5 envelope, status 200 vs 503.
# -----------------------------------------------------------------------------


def _detail(result: ReadyResult) -> dict[str, Any]:
    """Render the per-dep ``details`` sub-object for the §C.5 envelope.

    On success → ``{"latency_ms": <int>}``. On failure → ``{"error": <str>}``.
    Keeping the keys disjoint between the two states avoids a confused
    ``{"latency_ms": null, "error": null}`` row that would suggest the
    probe never ran.
    """
    if result.ok:
        return {"latency_ms": result.latency_ms}
    return {"error": result.error}


def _resolve_dep(label: str, lookup: Any) -> tuple[Any, ReadyResult | None]:
    """Resolve a singleton via its ``get_*`` accessor or fall back to a fail row.

    ``get_pool`` / ``get_storage`` raise typed errors when their respective
    bootstrap never ran — that's a programmer error (lifespan missed a
    boot step) but ``/readyz`` must keep answering so the operator sees
    the misconfiguration as a 503 rather than a 500 page. Returns a tuple
    of ``(resource, None)`` on success or ``(None, fail_result)`` to
    signal the lookup failed.
    """
    try:
        return lookup(), None
    except Exception as exc:  # noqa: BLE001 — readyz must never raise
        _log.warning("readyz.dep_lookup_failed", dep=label, error=_err_label(exc))
        return None, ReadyResult(status="fail", error=_err_label(exc))


@router.get("/readyz", summary="Readiness probe — DB + MinIO + Ollama")
async def readyz() -> Response:
    """Probe Postgres, MinIO, and Ollama in parallel; return 200 only if all OK.

    Per BIBLE §C.5 the response body is keyed by dep name (``postgres``,
    ``minio``, ``ollama``) so a quick ``curl :8080/readyz | jq .`` shows
    the bad dep without parsing nested shapes. A ``details`` sub-object
    carries the diagnostic info — latency on success, error string on
    failure.
    """
    settings = get_settings()

    pool, pg_fail = _resolve_dep("postgres", get_pool)
    storage, mn_fail = _resolve_dep("minio", get_storage)

    # ``asyncio.gather`` runs the three probes concurrently. We use plain
    # ``gather`` (not ``return_exceptions=True``) because each check function
    # already catches its own exceptions and returns a ``ReadyResult`` — a
    # bare raise here would be a real bug worth surfacing.
    postgres_task = (
        check_postgres(pool)
        if pool is not None and pg_fail is None
        else _wrap(pg_fail or ReadyResult(status="fail", error="pool unavailable"))
    )
    minio_task = (
        check_minio(storage)
        if storage is not None and mn_fail is None
        else _wrap(mn_fail or ReadyResult(status="fail", error="storage unavailable"))
    )
    ollama_task = check_ollama(settings.ollama_base_url, settings.ollama_model)

    postgres, minio, ollama = await asyncio.gather(postgres_task, minio_task, ollama_task)

    all_ok = postgres.ok and minio.ok and ollama.ok
    body: dict[str, Any] = {
        "status": "ok" if all_ok else "fail",
        "version": __version__,
        "postgres": postgres.status,
        "minio": minio.status,
        "ollama": ollama.status,
        "details": {
            "postgres": _detail(postgres),
            "minio": _detail(minio),
            "ollama": _detail(ollama),
        },
    }
    if not all_ok:
        _log.warning(
            "readyz.degraded",
            postgres=postgres.status,
            minio=minio.status,
            ollama=ollama.status,
        )
    return JSONResponse(content=body, status_code=200 if all_ok else 503)


async def _wrap(result: ReadyResult) -> ReadyResult:
    """Return ``result`` from an awaitable so ``gather`` can mix it with checks.

    A bootstrap failure (``get_pool`` raised) already produced a
    ``ReadyResult``; we still need an awaitable to feed ``asyncio.gather``,
    so we wrap the row in a trivial coroutine instead of branching on
    whether the dep ran a real probe.
    """
    return result
