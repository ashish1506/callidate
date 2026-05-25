"""Unit tests for ``agent/app/observability/tracing.py`` (LATENCY_BUDGET.md §P0).

Three concerns:

  * **Disabled toggle is a true no-op.** ``configure_tracing`` with
    ``otel_enabled=False`` must NOT mutate the global tracer provider —
    we lean on OTel's default proxy so call sites stay unconditional.
  * **Enabled toggle wires the SDK.** A second call with the toggle on
    constructs a real ``TracerProvider`` whose spans land in the
    in-memory exporter we inject; idempotency means a third call is a
    no-op (the sentinel marker on the provider).
  * **The turn-span helpers do the right thing.** :func:`start_turn_span`
    stamps the §C.5 correlation attributes, and :func:`record_child_span`
    reconstructs a span whose duration matches the supplied latency
    within microsecond tolerance (the call site supplies ms; the helper
    converts to ns and uses ``time.time_ns()``).

The fixtures wire ``trace.set_tracer_provider`` to a fresh ``TracerProvider``
with an :class:`InMemorySpanExporter` attached via a synchronous processor
so ``span.end()`` flushes immediately — no batch / sleep dance in the
assertions.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from app.config import Settings
from app.observability.tracing import (
    _PROVIDER_MARKER,  # type: ignore[attr-defined]
    configure_tracing,
    record_child_span,
    shutdown_tracing,
    start_turn_span,
)
from tests.conftest import REQUIRED_SECRETS


def _settings(*, otel_enabled: bool = True, **overrides: object) -> Settings:
    """Build a ``Settings`` instance with the OTel toggle in a known state.

    Tests in this module sidestep the env-cascade by passing the secrets +
    OTel knobs directly to the constructor, which keeps the assertions
    decoupled from whatever shell the dev has open.
    """
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        sarvam_api_key=REQUIRED_SECRETS["SARVAM_API_KEY"],
        livekit_api_key=REQUIRED_SECRETS["LIVEKIT_API_KEY"],
        livekit_api_secret=REQUIRED_SECRETS["LIVEKIT_API_SECRET"],
        database_url=REQUIRED_SECRETS["DATABASE_URL"],
        minio_access_key=REQUIRED_SECRETS["MINIO_ACCESS_KEY"],
        minio_secret_key=REQUIRED_SECRETS["MINIO_SECRET_KEY"],
        otel_enabled=otel_enabled,
        **overrides,
    )


@pytest.fixture
def _reset_tracer_provider() -> Iterator[None]:
    """Restore OTel's default proxy provider after each test.

    ``trace.set_tracer_provider`` is a process-global side effect; without
    this teardown, a test that flips the toggle on would leak the SDK
    provider into the next test (which expects the no-op proxy).
    """
    # ``_TRACER_PROVIDER_SET_ONCE`` is OTel's once-only guard. We can re-
    # set the provider by clearing that flag — OTel exposes the override
    # mechanism via ``trace._TRACER_PROVIDER_SET_ONCE`` only after 1.x;
    # for our test we just stash and restore.
    original = trace.get_tracer_provider()
    try:
        yield
    finally:
        # Calling ``shutdown_tracing`` flushes any pending spans on the
        # current provider before we swap back.
        shutdown_tracing()
        # Direct attribute write — set_tracer_provider warns once on
        # repeat sets, which is fine for tests but noisy. Using the
        # private slot keeps the test output clean.
        trace._TRACER_PROVIDER = original  # type: ignore[attr-defined]


# -----------------------------------------------------------------------------
# configure_tracing — toggle semantics.
# -----------------------------------------------------------------------------


def test_configure_tracing_disabled_is_noop(
    _reset_tracer_provider: None,
) -> None:
    """``otel_enabled=False`` returns False and does not touch the global provider."""
    before = trace.get_tracer_provider()

    result = configure_tracing(_settings(otel_enabled=False))

    assert result is False
    # The proxy provider survives untouched — we identify it by the absence
    # of our sentinel attribute (a real configured provider would have it).
    after = trace.get_tracer_provider()
    assert after is before
    assert not getattr(after, _PROVIDER_MARKER, False)


def test_configure_tracing_enabled_installs_sdk_provider(
    _reset_tracer_provider: None,
) -> None:
    """``otel_enabled=True`` swaps in a real ``TracerProvider`` with our marker."""
    result = configure_tracing(_settings(otel_enabled=True))

    assert result is True
    provider = trace.get_tracer_provider()
    assert getattr(provider, _PROVIDER_MARKER, False) is True


def test_configure_tracing_is_idempotent(
    _reset_tracer_provider: None,
) -> None:
    """A second ``configure_tracing`` with the toggle on is a no-op.

    Idempotency matters because the LiveKit worker's ``main()`` configures
    tracing at process boot AND the FastAPI lifespan re-enters
    ``configure_tracing`` when an in-process test exercises the admin
    port factory; doubling up the BatchSpanProcessor would duplicate every
    exported span.
    """
    first = configure_tracing(_settings(otel_enabled=True))
    second = configure_tracing(_settings(otel_enabled=True))

    assert first is True
    assert second is False  # detected via the sentinel attribute.


# -----------------------------------------------------------------------------
# Turn-span helpers — attributes + reconstructed child timing.
# -----------------------------------------------------------------------------


@pytest.fixture
def _in_memory_exporter() -> Iterator[InMemorySpanExporter]:
    """Provider + exporter wired with a SimpleSpanProcessor for sync flush.

    The default ``BatchSpanProcessor`` would defer the export by seconds;
    ``SimpleSpanProcessor`` ships every span at ``end()`` so the test can
    inspect them on the next line.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    setattr(provider, _PROVIDER_MARKER, True)
    original = trace.get_tracer_provider()
    trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]
    try:
        yield exporter
    finally:
        provider.shutdown()
        trace._TRACER_PROVIDER = original  # type: ignore[attr-defined]


def test_start_turn_span_stamps_correlation_attributes(
    _in_memory_exporter: InMemorySpanExporter,
) -> None:
    """The §C.5 correlation tags land on the root span."""
    span = start_turn_span(
        conversation_id="conv-1",
        scenario_id="candidate_screening",
        turn_index=4,
        turn_id="turn-uuid",
    )
    span.end()

    finished = _in_memory_exporter.get_finished_spans()
    assert len(finished) == 1
    attrs = dict(finished[0].attributes or {})
    assert finished[0].name == "turn"
    assert attrs["callidate.conversation_id"] == "conv-1"
    assert attrs["callidate.scenario_id"] == "candidate_screening"
    assert attrs["callidate.turn_index"] == 4
    assert attrs["callidate.turn_id"] == "turn-uuid"


def test_record_child_span_reconstructs_duration_from_latency_ms(
    _in_memory_exporter: InMemorySpanExporter,
) -> None:
    """``record_child_span`` produces a span whose duration matches ``latency_ms``."""
    parent = start_turn_span(
        conversation_id="conv-1",
        scenario_id="candidate_screening",
        turn_index=4,
    )
    record_child_span(
        parent=parent,
        name="stt",
        latency_ms=230,
        attributes={"callidate.stt.request_id": "rq-1"},
    )
    parent.end()

    finished = _in_memory_exporter.get_finished_spans()
    assert {span.name for span in finished} == {"turn", "stt"}

    child = next(span for span in finished if span.name == "stt")
    duration_ms = (child.end_time - child.start_time) / 1_000_000
    # Allow ±2 ms — the helper computes end_time = time.time_ns() AFTER
    # the span is constructed, which adds a few µs of slack on a busy CI box.
    assert abs(duration_ms - 230) < 2.0

    attrs = dict(child.attributes or {})
    assert attrs["callidate.latency_ms"] == 230
    assert attrs["callidate.stt.request_id"] == "rq-1"
    # Child must be parented under the turn for the flamegraph to nest.
    assert child.parent is not None
    assert child.parent.span_id == parent.get_span_context().span_id


def test_record_child_span_with_no_parent_is_noop(
    _in_memory_exporter: InMemorySpanExporter,
) -> None:
    """``parent=None`` returns without emitting — tracing disabled path."""
    record_child_span(parent=None, name="stt", latency_ms=230)
    assert _in_memory_exporter.get_finished_spans() == ()


def test_record_child_span_with_zero_latency_is_noop(
    _in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A non-positive ``latency_ms`` produces no span (zero-width is noise)."""
    parent = start_turn_span(
        conversation_id="conv-1",
        scenario_id="candidate_screening",
        turn_index=4,
    )
    record_child_span(parent=parent, name="stt", latency_ms=0)
    parent.end()

    finished = _in_memory_exporter.get_finished_spans()
    assert {span.name for span in finished} == {"turn"}
