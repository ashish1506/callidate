"""FastAPI admin port factory + dev runner (BIBLE §C.5, §C.9).

``create_app()`` returns the configured FastAPI instance. The factory is the
single composition root for the agent's HTTP surface — every middleware, every
route, every exception handler attaches here so a reader can audit the request
path in one file.

Middleware ordering. Starlette wraps middleware **inside-out**: the last
``add_middleware`` call ends up outermost in the runtime stack. We want the
execution order

    incoming → CorrelationId → RequestLog → RateLimit → handler

so we *register* them in reverse:

    add_middleware(RateLimitMiddleware)       # innermost
    add_middleware(RequestLogMiddleware)
    add_middleware(CorrelationIdMiddleware)   # outermost

This means the §C.1 ``request_id`` is bound *before* the access logger fires,
and the rate limiter sees the same ``request.state.request_id`` so its 429
envelope is correlated like every other response.

Exception handlers. ``CallidateError`` (BIBLE §C.2) renders the §C.2 envelope
with a status code chosen by subclass (``ValidationError`` → 400,
``ExternalServiceError`` and subclasses → 502, everything else → 500).
``Exception`` is a deliberate catch-all that emits the generic ``internal_error``
envelope so an un-wrapped bug never leaks an internal stack trace to the
caller. FastAPI's defaults for ``HTTPException`` and ``RequestValidationError``
keep their own behaviour — registering for ``Exception`` does not shadow
the more specific built-ins.

Run modes. ``run_http_only()`` (and the ``python -m app.http_app`` entry
below) is a dev-only synchronous runner kept around for ad-hoc HTTP-only
debugging. Stage 4.1 made it non-default: ``python -m app.main dev`` now
boots both the LiveKit worker and the FastAPI admin port from one process
(uvicorn runs on a daemon thread inside ``app.main``; see BIBLE §K
``admin-port-thread``). The factory itself stays unchanged between the two
modes so the test surface never diverges from prod.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import __version__
from app.api import admin_feedback, health
from app.api.v1.admin import conversations as admin_conversations
from app.api.v1.admin import storage as admin_storage
from app.api.v1.admin import turns as admin_turns
from app.config import get_settings
from app.errors import (
    CallidateError,
    ExternalServiceError,
    NotFoundError,
    ValidationError,
    to_envelope,
)
from app.logging_setup import configure_logging
from app.middleware import (
    CorrelationIdMiddleware,
    RateLimitMiddleware,
    RequestLogMiddleware,
)
from app.middleware.correlation import REQUEST_ID_HEADER
from app.observability import configure_tracing, shutdown_tracing
from app.observability import router as metrics_router
from app.repositories.pg import bootstrap_pool, shutdown_pool
from app.services.ollama_llm import bootstrap_ollama, shutdown_ollama
from app.services.storage import bootstrap_storage, shutdown_storage

__all__ = ["create_app", "run_http_only"]


_log = structlog.get_logger("app.http_app")


def _status_for(exc: CallidateError) -> int:
    """Map a typed error onto an HTTP status (BIBLE §C.2 → envelope wire shape).

    * ``ValidationError`` is a client-side input failure → 400.
    * ``NotFoundError`` is a SELECT-came-back-empty → 404 (Phase 6.3 admin
      PATCH handlers raise it when the turn/conversation id is unknown).
    * ``ExternalServiceError`` (Sarvam / Ollama / MinIO / LiveKit) → 502.
      This signals to a caller (and to a future LB) that the failure was
      *upstream* of us; retry logic and alerting policies key off it.
    * Everything else (``ConfigError``, ``DataError`` family, ``DeadLetterError``,
      and the bare ``CallidateError`` root) → 500.
    """
    if isinstance(exc, ValidationError):
        return 400
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ExternalServiceError):
        return 502
    return 500


async def _callidate_error_handler(request: Request, exc: CallidateError) -> JSONResponse:
    """Render the §C.2 envelope for any typed Callidate error.

    Typed-error responses are dispatched by FastAPI's inner ``ExceptionMiddleware``
    so they would normally re-traverse the user middleware stack and pick up
    the ``x-request-id`` header on the way out. We set it here anyway so the
    two error-rendering code paths (typed vs. unhandled) ship identical
    response shapes — and so a refactor that moves the handler does not
    silently drop the correlation header.
    """
    request_id: str = getattr(request.state, "request_id", "")
    _log.warning(
        "http.error",
        method=request.method,
        path=request.url.path,
        error_code=exc.code,
        error_class=type(exc).__name__,
    )
    response = JSONResponse(status_code=_status_for(exc), content=to_envelope(exc, request_id))
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Render a generic 500 envelope for any non-``CallidateError`` failure.

    The ``code`` is the literal ``internal_error`` so dashboards can alert
    on it as a distinct, high-signal event: by §C.2 contract every expected
    failure ships as a typed Callidate error, so ``internal_error`` only
    fires for genuine surprises (uncaught ``RuntimeError`` etc.).

    ``x-request-id`` must be set on the response here. FastAPI routes the
    ``Exception`` handler through Starlette's *outer* ``ServerErrorMiddleware``
    (FastAPI lifts handlers registered for ``500`` / ``Exception`` to that
    outermost slot), so the response bypasses our user middleware entirely
    and ``CorrelationIdMiddleware`` never gets a chance to stamp the header.
    """
    request_id: str = getattr(request.state, "request_id", "")
    _log.exception(
        "http.unhandled_error",
        method=request.method,
        path=request.url.path,
        error_class=type(exc).__name__,
    )
    wrapped = CallidateError("Internal Server Error", code="internal_error")
    response = JSONResponse(status_code=500, content=to_envelope(wrapped, request_id))
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bootstrap + tear down process-wide resources around request serving.

    Stage 2.6 landed the asyncpg connection pool (BIBLE §C.6 / §C.4); Stage
    2.7 (§C.5) adds the MinIO ``StorageService`` singleton so ``/readyz``
    can issue a ``head_bucket`` probe via the same client the upload path
    will use in Phase 4. Stage 3.3 adds the Ollama LLM wrapper + a
    fire-and-forget warmup task (BIBLE §H.2) so the first user turn does
    not pay the cold-load cost. Each bootstrap is idempotent and each
    shutdown is no-op safe, so a failed boot of one dep never crashes
    another's tear-down.

    Warmup is deliberately a *background* task: the §H.2 cold-load budget
    is 30 s on a fresh Mac, which would otherwise block ``/healthz``
    from responding inside the FastAPI lifespan window. Running it as a
    task lets uvicorn serve the liveness probe immediately; the
    ``/readyz`` probe will already flip "ollama: fail" if the daemon
    itself is unreachable.
    """
    settings = get_settings()
    # Tracing first so the asyncpg auto-instrumentation patches before the
    # pool opens its first connection. ``configure_tracing`` is a no-op
    # when ``OTEL_ENABLED=false`` (the default) and idempotent on repeat
    # calls — the LiveKit worker's ``main()`` configures it at process boot,
    # so an in-process FastAPI lifespan re-entry is harmless.
    configure_tracing(settings)
    await bootstrap_pool(settings)
    bootstrap_storage(settings)
    ollama = bootstrap_ollama(settings)
    warmup_task = asyncio.create_task(ollama.warmup(), name="ollama-warmup")
    warmup_task.add_done_callback(_log_warmup_outcome)
    try:
        yield
    finally:
        # Cancel a still-running warmup so the lifespan teardown doesn't
        # block on a slow Ollama. ``suppress(BaseException)`` swallows
        # ``CancelledError`` (raised by ``task.cancel()``) AND any
        # straggling ``OllamaError`` the warmup raises — we already
        # logged the outcome via the done-callback, and shutdown is not
        # the place to re-raise an upstream warmup failure.
        warmup_task.cancel()
        with contextlib.suppress(BaseException):
            await warmup_task
        await shutdown_ollama()
        shutdown_storage()
        await shutdown_pool()
        # Flush any buffered spans on lifespan teardown. Symmetric to the
        # ``configure_tracing`` call above; safe when tracing was off.
        shutdown_tracing()


def _log_warmup_outcome(task: asyncio.Task[None]) -> None:
    """Done-callback for the fire-and-forget Ollama warmup task.

    Without an explicit consumer Python warns "Task exception was never
    retrieved" the first time the warmup raises. The callback
    short-circuits on ``cancelled`` (clean lifespan teardown) and logs
    any unexpected exception at WARN level — BIBLE §H.2 treats a cold
    Ollama as a degradation, not a boot blocker, so we never re-raise.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _log.warning("agent.ollama.warmup_failed", error=str(exc))


def create_app(*, with_db: bool = True) -> FastAPI:
    """Compose the agent's FastAPI admin port (BIBLE §C.5, §C.9).

    Idempotent w.r.t. logging: callers that have already invoked
    ``configure_logging`` (e.g. ``app.main.main()``) get a no-op wiring;
    callers that have not (test fixtures, ``run_http_only``) get a default
    INFO/dev configuration so the boot line still lands in JSON.

    ``with_db`` toggles the DB-bootstrapping lifespan. Production callers
    always want it; pure HTTP unit tests (``test_middleware.py``) opt out
    so they don't need a live Postgres at import time.
    """
    settings = get_settings()

    app = FastAPI(
        title="Callidate Agent",
        version=__version__,
        lifespan=_lifespan if with_db else None,
        # /docs and /redoc default-on; admin port is internal-only (BIBLE §B.1)
        # so the schema doc surface is harmless and useful in dev.
    )

    # Routers — Stage 2.5 mounted ``health`` (``/healthz``); Stage 2.7 adds
    # ``/readyz`` (same router) and the ``/metrics`` router from the
    # observability package. Liveness/readiness/metrics all sit at the
    # root (no /api/v1 prefix) so a stock Docker HEALTHCHECK + Prometheus
    # scraper can hit them without path versioning churn.
    app.include_router(health.router)
    app.include_router(metrics_router)
    # Stage 5.7 — feedback UPSERT (tester + admin sources). The web BFF
    # forwards tester rows here with ``source='tester'`` injected
    # server-side; Stage 6.3 extended the same endpoint to also write an
    # ``audit_log(action='rate_turn')`` row whenever the source is admin.
    app.include_router(admin_feedback.router)
    # Stage 6.3 — admin curation: per-turn + per-conversation
    # ``include_in_training`` toggles, each audit-logged. The routers
    # mount under the same ``/api/v1/admin`` prefix as ``admin_feedback``
    # so the BFF treats the agent admin port as one cohesive surface.
    app.include_router(admin_turns.router)
    app.include_router(admin_conversations.router)
    # Stage 6.3 also wires the batch URL signer the detail-page BFF calls
    # once per render. Centralising signing here keeps the §C.4 TTL +
    # bucket config on the agent, even though the web tier also touches
    # the DB.
    app.include_router(admin_storage.router)

    # Middleware — registered in the reverse of execution order; see the
    # module docstring for the explanation of this inversion.
    app.add_middleware(RateLimitMiddleware, env=settings.callidate_env)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(CorrelationIdMiddleware)

    # Exception handlers — ``CallidateError`` wins over the generic
    # ``Exception`` handler thanks to Starlette's most-specific-class
    # resolution.
    app.add_exception_handler(CallidateError, _callidate_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, _unhandled_exception_handler)

    return app


def run_http_only() -> None:
    """Dev-only entry point: configure logging, run uvicorn until SIGINT.

    Stage 2.5 Validate used this via ``python -m app.http_app``. Stage 4.1
    moved the default dev runner to ``python -m app.main dev`` (which hosts
    both the LiveKit worker and this admin port on one process — uvicorn
    runs on a daemon thread; see BIBLE §K ``admin-port-thread``); this
    function is kept as an ad-hoc HTTP-only entry for cases where the
    LiveKit worker is not wanted (manual /healthz probing, middleware
    debugging). The factory above is identical in both modes.
    """
    settings = get_settings()
    configure_logging(level=settings.log_level, env=settings.callidate_env, service="agent")
    _log.info("agent.http.boot", version=__version__, port=settings.admin_port)

    # ``log_config=None`` — structlog has already taken over stdlib root
    # logging in ``configure_logging``; letting uvicorn install its own
    # default config would smuggle non-JSON access lines into stdout.
    uvicorn.run(
        create_app(),
        host="0.0.0.0",  # noqa: S104 — admin port is bound inside compose net only
        port=settings.admin_port,
        log_config=None,
    )


if __name__ == "__main__":  # pragma: no cover — exercised by the Validate cmd
    run_http_only()
