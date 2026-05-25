"""Observability surface for the agent (BIBLE §C.5).

This package owns the Prometheus metric families and the ``/metrics`` route.
Stage 2.7 lands the four families listed in §C.5; Phase 4 populates them as
the voice pipeline emits real turns. Keeping the definitions in one module
means every call site (Sarvam wrapper, LiveKit dispatcher, dead-letter
handler) imports the *same* metric instance — Prometheus' global registry
will refuse a duplicate registration, so the single-module discipline is
not optional.
"""

from app.observability.metrics import (
    ACTIVE_CONVERSATIONS,
    FAILED_TURNS,
    TURN_ERRORS,
    TURN_LATENCY,
    Component,
    observe_turn_latency,
    parse_histogram_p95_ms,
    router,
)
from app.observability.tracing import (
    configure_tracing,
    end_turn_span,
    get_tracer,
    record_child_span,
    shutdown_tracing,
    start_turn_span,
)

__all__ = [
    "ACTIVE_CONVERSATIONS",
    "FAILED_TURNS",
    "TURN_ERRORS",
    "TURN_LATENCY",
    "Component",
    "configure_tracing",
    "end_turn_span",
    "get_tracer",
    "observe_turn_latency",
    "parse_histogram_p95_ms",
    "record_child_span",
    "router",
    "shutdown_tracing",
    "start_turn_span",
]
