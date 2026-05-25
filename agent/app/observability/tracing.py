"""OpenTelemetry tracing setup + turn-span helpers (LATENCY_BUDGET.md §P0).

Tracing is the answer to the "where did the second go?" question that the
flat Prometheus histograms can't answer on their own. The flow is:

    user_input_transcribed
            ┌──── turn (root span) ─────────────────────┐
            │                                            │
            │  stt        llm           tts              │
            │  └ child    └ child       └ child          │
            │                                            │
            │  + auto-traced spans for asyncpg / httpx   │
            └────────────────────────────────────────────┘
                          ▲
                      conversation_id / scenario_id / turn_id
                      attached as span attributes


The module's public surface is **three** symbols only:

  * :func:`configure_tracing` — boot-time init; safe to call from both the
    LiveKit worker entry-point (``app.main.main``) and the FastAPI lifespan
    (``app.http_app._lifespan``) because it is idempotent and short-circuits
    when ``OTEL_ENABLED=false``.
  * :func:`shutdown_tracing` — flushes the batch span processor on clean
    teardown so a manual ``Ctrl+C`` in dev does not drop the last few turns.
  * :func:`get_tracer` — returns the module-scoped tracer used by the
    :class:`app.domain.persistence.SessionBinding` to start the per-turn
    root span and the reconstructed STT/LLM/TTS child spans.

Why imports live at the top of the module (not inside the init function):
the wheel always installs ``opentelemetry-*`` packages anyway (they're
pyproject dependencies, not optional extras), so a top-level import keeps
the type surface honest for mypy without changing runtime cost when tracing
is disabled — the SDK only does work when ``TracerProvider`` is constructed.

The "fully disabled" contract is: when ``settings.otel_enabled is False``,
:func:`configure_tracing` returns ``False`` after a single boot-line log
emission and **does not touch** the global ``trace.set_tracer_provider``.
OTel's default global provider is a ``ProxyTracerProvider`` that resolves
to a no-op — so any later call to ``get_tracer()`` returns a tracer whose
spans are zero-cost no-ops. This is the §C-style "production-grade plumbing
from Phase 0 (toggleable)" pattern from the memory: the call sites stay
unconditional, the wire stays cold until ops flips the env var.
"""

from __future__ import annotations

import time
from typing import Any

import structlog
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
    OTLPSpanExporter,
)
from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import (
    DEPLOYMENT_ENVIRONMENT,
    SERVICE_NAME,
    SERVICE_VERSION,
    Resource,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_OFF,
    ParentBased,
    Sampler,
    TraceIdRatioBased,
)
from opentelemetry.trace import Span, Tracer

from app import __version__
from app.config import Settings

__all__ = [
    "configure_tracing",
    "end_turn_span",
    "get_tracer",
    "record_child_span",
    "shutdown_tracing",
    "start_turn_span",
]

_log = structlog.get_logger("app.observability.tracing")

# Tracer name — kept module-scoped (not per-call) so every span emitted by
# the agent groups under one logical instrumentation library in the
# Tempo/Jaeger UI. Bumping this is a Grafana-dashboard breaking change.
_TRACER_NAME = "app"

# Sentinel attribute on the configured TracerProvider so callers can
# inspect ``trace.get_tracer_provider()`` and see whether the agent
# itself wired it. Tests rely on this attribute; the idempotency check
# below uses a module-level boolean instead, because OTel's
# ``set_tracer_provider`` rejects overrides silently (only warns), so
# probing the global provider after a set is unreliable.
_PROVIDER_MARKER = "_callidate_tracer_provider"

# Module-level once-flag. Idempotency hinges on this rather than on the
# global provider's attributes because ``trace.set_tracer_provider``
# refuses subsequent calls (it owns its own ``_TRACER_PROVIDER_SET_ONCE``),
# meaning a second invocation would warn but our wrapper would still
# install a BatchSpanProcessor on a provider that never becomes active.
# Tracking state here means the second call short-circuits cleanly.
_CONFIGURED: bool = False


def _build_sampler(ratio: float) -> Sampler:
    """Construct a ParentBased(TraceIdRatioBased) sampler from a 0..1 ratio.

    ParentBased means: if an incoming HTTP request already carries a trace
    context (W3C ``traceparent`` header), we respect the upstream decision.
    Only top-level (parent-less) turns are subject to the ratio, which is
    what an ops dashboard expects when it dials the rate down.

    ``ratio <= 0`` collapses to ``ALWAYS_OFF`` — a defensive guard against
    a misconfigured env var dialing the sampler to "0%" without realising
    that ``TraceIdRatioBased(0.0)`` still creates a sampler instance.
    """
    if ratio <= 0:
        return ALWAYS_OFF
    capped = min(1.0, ratio)
    return ParentBased(root=TraceIdRatioBased(capped))


def _build_resource(settings: Settings) -> Resource:
    """Resource attributes stamped onto every span (service / env / version).

    These end up in Tempo's "Resource" tab and are the primary filter axis
    in the trace search UI. Keeping the three fields populated means a
    multi-service deployment (web BFF traces alongside agent traces, for
    example) stays browseable from day one.
    """
    return Resource.create(
        {
            SERVICE_NAME: settings.otel_service_name,
            SERVICE_VERSION: __version__,
            DEPLOYMENT_ENVIRONMENT: settings.callidate_env,
        }
    )


def configure_tracing(settings: Settings) -> bool:
    """Wire OTel SDK + auto-instrumentations; safe to call multiple times.

    Returns ``True`` when tracing was activated, ``False`` when it was
    skipped (the toggle is off, or a previous call already configured the
    provider). Callers can use the return value to gate a follow-up
    ``shutdown_tracing()`` in their teardown without tracking state
    themselves.

    Idempotency: a second call with the toggle on detects the previous
    provider (sentinel attribute) and is a no-op. Tests that need a fresh
    provider call :func:`shutdown_tracing` first.

    Auto-instrumentations are installed *only* when tracing is on — the
    instrumentors patch globals (httpx.Client, asyncpg.connect, FastAPI's
    middleware stack), so registering them while disabled would add
    overhead for no signal.
    """
    global _CONFIGURED  # noqa: PLW0603 — module-level once flag, see comment above.

    if not settings.otel_enabled:
        _log.info("tracing.disabled", reason="otel_enabled=false")
        return False

    if _CONFIGURED:
        _log.info("tracing.already_configured", endpoint=settings.otel_endpoint)
        return False

    provider = TracerProvider(
        resource=_build_resource(settings),
        sampler=_build_sampler(settings.otel_sample_ratio),
    )

    # OTLP/HTTP path → ``/v1/traces`` is the well-known suffix; the env-side
    # ``OTEL_ENDPOINT`` is the *base* URL (Tempo's 4318 listener at
    # ``http://tempo:4318``). The exporter appends ``/v1/traces`` itself
    # when no path is present.
    exporter = OTLPSpanExporter(endpoint=f"{settings.otel_endpoint.rstrip('/')}/v1/traces")
    # BatchSpanProcessor batches + ships off the hot path. Default queue is
    # 2048 spans, schedule_delay 5 s — plenty for our turn volume.
    provider.add_span_processor(BatchSpanProcessor(exporter))
    setattr(provider, _PROVIDER_MARKER, True)
    trace.set_tracer_provider(provider)

    # Auto-instrumentation. Each instrumentor is idempotent on repeat calls
    # (they no-op if the target has already been patched), so a second
    # ``configure_tracing`` from a different boot path (worker child + admin
    # parent) doesn't double-wrap.
    FastAPIInstrumentor().instrument()
    AsyncPGInstrumentor().instrument()
    HTTPXClientInstrumentor().instrument()

    _CONFIGURED = True
    _log.info(
        "tracing.configured",
        endpoint=settings.otel_endpoint,
        service=settings.otel_service_name,
        sample_ratio=settings.otel_sample_ratio,
    )
    return True


def shutdown_tracing() -> None:
    """Flush the batch processor on clean teardown.

    Called from the FastAPI lifespan teardown + the LiveKit worker's
    ``_drain`` callback. Safe to call when tracing was never configured —
    the global provider in that case is the no-op proxy, which has no
    ``shutdown`` method to call. We probe with ``hasattr`` so a foreign
    provider (a test that injected its own InMemorySpanExporter, e.g.)
    is also flushed properly.
    """
    global _CONFIGURED  # noqa: PLW0603 — paired with configure_tracing.
    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        provider.shutdown()
    _CONFIGURED = False


def get_tracer() -> Tracer:
    """Return the module-scoped tracer.

    Cheap to call (the SDK caches by name); call sites grab a fresh tracer
    rather than holding a module-level singleton so a test that swaps the
    global provider sees the new one without a reload.
    """
    return trace.get_tracer(_TRACER_NAME, __version__)


# -----------------------------------------------------------------------------
# Turn-span helpers — used by ``app.domain.persistence.SessionBinding`` to
# bracket one voice turn with a root span and emit reconstructed child spans
# from the after-the-fact STT/LLM/TTS latency metrics.
# -----------------------------------------------------------------------------


def start_turn_span(
    *,
    conversation_id: str,
    scenario_id: str,
    turn_index: int | None,
    turn_id: str | None = None,
) -> Span:
    """Start the per-turn root span with the §C.5 correlation attributes.

    Attributes use the ``callidate.*`` prefix so they don't collide with
    OTel semantic-convention keys, and so a future Grafana dashboard can
    filter the agent's turns without ambiguity (``service.name`` already
    narrows to the agent process; ``callidate.*`` narrows further to
    turn-level state).

    The span is started **without** being made current — the binding stores
    the reference and re-enters it via ``trace.use_span`` inside each
    event callback so the in-flight context propagates to any auto-traced
    HTTP/DB call made while the turn is open.
    """
    tracer = get_tracer()
    span = tracer.start_span("turn")
    span.set_attribute("callidate.conversation_id", conversation_id)
    span.set_attribute("callidate.scenario_id", scenario_id)
    if turn_index is not None:
        span.set_attribute("callidate.turn_index", turn_index)
    if turn_id is not None:
        span.set_attribute("callidate.turn_id", turn_id)
    return span


def end_turn_span(span: Span | None) -> None:
    """End a turn span emitted by :func:`start_turn_span`; tolerant of ``None``.

    The ``None`` path covers two real cases:
      * Tracing is disabled — the binding never allocated a span.
      * The session closed before any turn started — the persister's
        ``handle_close`` may be called with no in-flight turn.
    """
    if span is None:
        return
    span.end()


def record_child_span(
    *,
    parent: Span | None,
    name: str,
    latency_ms: int,
    attributes: dict[str, Any] | None = None,
) -> None:
    """Emit a child span whose duration matches a known-good latency value.

    The LiveKit metrics events fire *after* each stage finishes (STT
    finalised, LLM finished streaming, TTS finished generating), so we
    don't have natural ``with`` blocks to wrap. Instead we reconstruct the
    timing: end-time is "now", start-time is "now − latency_ms". This
    gives the Tempo flamegraph the right bar widths even though the spans
    are emitted after the fact.

    The ``parent`` is intentionally optional: when tracing is off (or the
    turn root span never started) the helper short-circuits, so call sites
    can stay unconditional. A non-positive ``latency_ms`` is also a
    no-op — a 0-ms span carries no signal and would clutter the trace UI.
    """
    if parent is None or latency_ms <= 0:
        return
    tracer = get_tracer()
    now_ns = time.time_ns()
    start_ns = now_ns - latency_ms * 1_000_000
    # ``context=`` pins the child under the turn root; without it OTel's
    # current-context resolution would walk the contextvar (empty in this
    # callback) and the span would land as a root, breaking the flamegraph.
    span = tracer.start_span(
        name,
        context=trace.set_span_in_context(parent),
        start_time=start_ns,
    )
    span.set_attribute("callidate.latency_ms", latency_ms)
    if attributes:
        for key, value in attributes.items():
            if value is not None:
                span.set_attribute(key, value)
    span.end(end_time=now_ns)


def _span_attrs_for_test(span: ReadableSpan) -> dict[str, Any]:
    """Extract a span's attributes as a plain dict for ergonomic assertions.

    Kept here (not in the test file) so the test suite imports the helper
    by name — a future refactor of the underlying ``ReadableSpan`` shape
    only needs to update this one helper, not every test that inspects a
    span.
    """
    return dict(span.attributes or {})
