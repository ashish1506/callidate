"""Prometheus metric families + ``/metrics`` exposition (BIBLE §C.5).

The four families below are the §C.5 contract verbatim. They are defined at
module import time so Prometheus' global ``REGISTRY`` registers each family
exactly once per process — a re-import (e.g. test reload) would raise
``ValueError: Duplicated timeseries in CollectorRegistry``, which is the
behaviour we want: the metric surface is a singleton, not an instance.

Labels are deliberately low-cardinality:

* ``component`` ∈ {``stt``, ``llm``, ``tts``, ``total``}
* ``scenario`` ∈ the four §A scenarios (``candidate_screening``,
  ``employee_query``, ``onboarding``, ``exit_interview``)
* ``error_code`` is the snake_case from ``CallidateError.code`` (BIBLE §C.2)

The histogram buckets are picked to cover the §C.2 turn-latency budgets:

* p50 target ≈ 800 ms (fast bucket boundaries below this so we can read p50
  off the cumulative count),
* p95 budget = 1 800 ms (a bucket boundary at 1 500 ms lets us see breaches
  cleanly),
* p99 / outlier visibility up to 6 000 ms before we collapse into ``+Inf``.

Stage 2.7 only lands the definitions and the exposition route; Phase 4
wires call sites (``services.sarvam_stt``, ``services.ollama_llm``,
``services.sarvam_tts``, the turn dispatcher, the dead-letter handler).
The ``_bucket`` / ``_count`` / ``_sum`` series will show as zero-sample
families in ``/metrics`` until that wiring lands — the §C.5 DoD bullet
"``/metrics`` shows zero-count histograms" describes exactly this state.
"""

from __future__ import annotations

import math
import re
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

__all__ = [
    "ACTIVE_CONVERSATIONS",
    "FAILED_TURNS",
    "TURN_ERRORS",
    "TURN_LATENCY",
    "Component",
    "observe_turn_latency",
    "parse_histogram_p95_ms",
    "router",
]


# The four §C.5 components the histogram is sliced on. Holding the literal
# narrows mypy at every call site so a typo like ``component="sttt"``
# becomes a static error rather than a silent low-cardinality leak.
Component = Literal["stt", "llm", "tts", "total"]


# -----------------------------------------------------------------------------
# Metric families — names + label sets are the §C.5 contract. Bumping a
# name or a label is a breaking change for any downstream Grafana dashboard,
# so it requires a paired ADR.
# -----------------------------------------------------------------------------

TURN_LATENCY = Histogram(
    "callidate_turn_latency_ms",
    "Per-component turn latency in milliseconds (BIBLE §C.5).",
    labelnames=("component", "scenario"),
    buckets=(50, 100, 200, 400, 800, 1500, 3000, 6000),
)

TURN_ERRORS = Counter(
    "callidate_turn_errors_total",
    "Per-component turn errors keyed by typed error code (BIBLE §C.2, §C.5).",
    labelnames=("component", "error_code"),
)

ACTIVE_CONVERSATIONS = Gauge(
    "callidate_active_conversations",
    "Number of in-flight conversations per scenario (BIBLE §C.5).",
    labelnames=("scenario",),
)

FAILED_TURNS = Counter(
    "callidate_failed_turns_total",
    "Turns that exhausted retries and landed in ``failed_turns`` (BIBLE §C.2).",
)


# -----------------------------------------------------------------------------
# Exposition — single route, root-mounted alongside ``/healthz`` and
# ``/readyz``. The Prometheus scraper expects the ``text/plain`` content
# type with the version tag (``CONTENT_TYPE_LATEST``); FastAPI's default
# ``JSONResponse`` would silently break scrapes by serving ``application/json``.
# -----------------------------------------------------------------------------

router = APIRouter(tags=["observability"])


@router.get(
    "/metrics",
    summary="Prometheus exposition",
    response_class=Response,
)
async def metrics() -> Response:
    """Render every registered metric in the default ``REGISTRY``.

    ``generate_latest()`` walks ``prometheus_client.REGISTRY`` and renders
    the text-format exposition. Returning a raw ``Response`` (not
    ``PlainTextResponse``) gives us explicit control over the
    Content-Type — the scraper is strict about the version tag in the MIME.
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# -----------------------------------------------------------------------------
# Observation + exposition helpers (Phase 4.5).
#
# Both the persister and the cassette-driven contract tests funnel into
# :func:`observe_turn_latency` so the ``(component, scenario)`` label set
# is constructed in exactly one place. Refactoring the label set is a §C.5
# wire-shape break — keeping the cardinality discipline single-sourced
# means a future label-name change is a one-file diff with one matching
# dashboard ADR.
#
# :func:`parse_histogram_p95_ms` is what ``scripts/verify-phase-4.sh``
# and the warm-p95 unit test consume to assert "warm p95 ≤ 1.8 s" against
# the real Prometheus exposition (BIBLE §G Phase 4 acceptance).
# -----------------------------------------------------------------------------


def observe_turn_latency(component: Component, scenario: str, ms: float) -> None:
    """Record one per-component latency sample (BIBLE §C.5).

    Single funnel point for every TURN_LATENCY observation in the
    process. Routing both the per-component (stt/llm/tts) and the
    aggregate (total) observations through the same helper keeps the
    histogram labels — and any future cardinality limit on ``scenario``
    — under one enforcement site. ``ms`` is coerced to float because
    the streaming-metrics path receives ints and the contract tests use
    floats; observe() handles either but the explicit cast keeps the
    histogram bucket arithmetic consistent.
    """
    TURN_LATENCY.labels(component=component, scenario=scenario).observe(float(ms))


# Prometheus exposition line:
#   callidate_turn_latency_ms_bucket{component="total",scenario="x",le="1500"} 5.0
# Match the metric+label prefix and capture the ``le`` boundary + count.
_BUCKET_LINE_RE = re.compile(
    r"^callidate_turn_latency_ms_bucket\{(?P<labels>[^}]*)\}\s+(?P<count>[\d.eE+\-]+)\s*$",
    re.MULTILINE,
)
_LABEL_KV_RE = re.compile(r'(\w+)="([^"]*)"')


def parse_histogram_p95_ms(
    exposition: str,
    *,
    component: Component,
    scenario: str,
) -> float | None:
    """Parse Prometheus exposition text → p95 (in ms) for one label set.

    Walks the ``callidate_turn_latency_ms_bucket{...}`` lines that
    match the requested ``(component, scenario)`` label pair, builds an
    ascending ``(le, cumulative_count)`` table, and returns the smallest
    bucket boundary whose cumulative count covers the 95th percentile.

    Returns ``None`` when no samples are present (the helper is consumed
    by both the verify script and the unit test — a missing label set
    must be distinguishable from a zero-latency observation, which would
    legitimately land in the ``le=50`` bucket).

    The function is deliberately tolerant of the ``+Inf`` bucket: if p95
    only resolves on the open-ended top bucket, the return is
    ``math.inf`` so the caller (e.g. the bash gate) sees the breach
    rather than ``None``.
    """
    boundaries: list[tuple[float, float]] = []
    for match in _BUCKET_LINE_RE.finditer(exposition):
        labels = dict(_LABEL_KV_RE.findall(match.group("labels")))
        if labels.get("component") != component or labels.get("scenario") != scenario:
            continue
        le_raw = labels.get("le")
        if le_raw is None:
            continue
        le_val = math.inf if le_raw == "+Inf" else float(le_raw)
        try:
            count = float(match.group("count"))
        except ValueError:
            continue
        boundaries.append((le_val, count))

    if not boundaries:
        return None

    boundaries.sort(key=lambda pair: pair[0])
    total_count = boundaries[-1][1]
    if total_count <= 0:
        return None

    target = total_count * 0.95
    for le_val, cumulative in boundaries:
        if cumulative >= target:
            return le_val
    # Defensive: the final cumulative count IS the total, so the loop
    # above is guaranteed to return — but if the exposition is malformed
    # (e.g. monotonicity broken), fall through to ``+Inf`` so the gate
    # treats the input as a breach rather than a false-pass.
    return math.inf
