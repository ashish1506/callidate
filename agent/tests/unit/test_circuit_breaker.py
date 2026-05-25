"""Unit tests for :mod:`app.services._circuit_breaker` (BIBLE §C.2).

Pin the §C.2 state machine — CLOSED → OPEN at threshold, OPEN → HALF_OPEN
after the cooldown, HALF_OPEN → CLOSED on success / OPEN on failure. The
breaker is the shared primitive for every external dependency (Sarvam STT
in 3.1, TTS in 3.2, Ollama in 3.3, MinIO in 3.4) — a regression here
silently breaks all four.

The :class:`AsyncCircuitBreaker` is built with an injectable
``time_source`` so the tests fast-forward through the 60-second OPEN
cooldown without ``await asyncio.sleep``. The stub increments a list-held
counter so each test can advance time deterministically.
"""

from __future__ import annotations

import pytest

from app.services._circuit_breaker import (
    AsyncCircuitBreaker,
    BreakerState,
    CircuitOpenError,
)


class _FakeClock:
    """Manually advanced monotonic-style clock for state-machine tests."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_breaker(clock: _FakeClock) -> AsyncCircuitBreaker:
    return AsyncCircuitBreaker(
        failure_threshold=5,
        failure_window_s=30.0,
        open_duration_s=60.0,
        name="test-breaker",
        time_source=clock,
    )


# =============================================================================
# Closed → Open.
# =============================================================================


async def test_closed_breaker_allows_calls_through() -> None:
    """A fresh breaker is CLOSED and ``allow()`` is a no-op."""
    breaker = _make_breaker(_FakeClock())
    assert breaker.state is BreakerState.CLOSED
    # No raise == allowed.
    await breaker.allow()


async def test_five_failures_within_window_open_the_breaker() -> None:
    """5 ``record_failure`` calls within 30 s → state flips to OPEN."""
    clock = _FakeClock()
    breaker = _make_breaker(clock)

    for _ in range(4):
        await breaker.record_failure()
        assert breaker.state is BreakerState.CLOSED

    await breaker.record_failure()  # 5th — trips the threshold.
    assert breaker.state is BreakerState.OPEN


async def test_open_breaker_short_circuits_allow() -> None:
    """Once OPEN, ``allow()`` raises :class:`CircuitOpenError` for new callers."""
    clock = _FakeClock()
    breaker = _make_breaker(clock)
    for _ in range(5):
        await breaker.record_failure()

    with pytest.raises(CircuitOpenError):
        await breaker.allow()


async def test_failures_outside_window_do_not_count() -> None:
    """Failures older than the rolling window are evicted (BIBLE §C.2 — rolling).

    Four failures at t=0, then one at t=31 — the four early failures fall
    outside the 30 s window, leaving the count at 1. Breaker stays CLOSED.
    """
    clock = _FakeClock()
    breaker = _make_breaker(clock)

    for _ in range(4):
        await breaker.record_failure()
    assert breaker.failure_count == 4

    clock.advance(31.0)  # past the 30 s window
    await breaker.record_failure()

    assert breaker.state is BreakerState.CLOSED
    assert breaker.failure_count == 1


# =============================================================================
# Open → Half-Open → Closed (or Open again).
# =============================================================================


async def test_open_transitions_to_half_open_after_cooldown() -> None:
    """OPEN + 60 s elapsed → ``allow()`` flips to HALF_OPEN and lets one trial through."""
    clock = _FakeClock()
    breaker = _make_breaker(clock)
    for _ in range(5):
        await breaker.record_failure()
    assert breaker.state is BreakerState.OPEN

    clock.advance(60.0)
    await breaker.allow()  # should NOT raise — half-open trial is allowed
    assert breaker.state is BreakerState.HALF_OPEN


async def test_half_open_success_closes_breaker() -> None:
    """A successful half-open trial closes the breaker and resets the window."""
    clock = _FakeClock()
    breaker = _make_breaker(clock)
    for _ in range(5):
        await breaker.record_failure()
    clock.advance(60.0)
    await breaker.allow()
    assert breaker.state is BreakerState.HALF_OPEN

    await breaker.record_success()

    assert breaker.state is BreakerState.CLOSED
    assert breaker.failure_count == 0


async def test_half_open_failure_re_opens_breaker() -> None:
    """A failing half-open trial flips straight back to OPEN with a fresh cooldown."""
    clock = _FakeClock()
    breaker = _make_breaker(clock)
    for _ in range(5):
        await breaker.record_failure()
    clock.advance(60.0)
    await breaker.allow()  # → HALF_OPEN

    await breaker.record_failure()

    assert breaker.state is BreakerState.OPEN

    # New cooldown — short of 60 s, still OPEN.
    clock.advance(59.0)
    with pytest.raises(CircuitOpenError):
        await breaker.allow()


# =============================================================================
# guard() context manager — happy + failure paths.
# =============================================================================


async def test_guard_records_success_on_clean_exit() -> None:
    """``async with breaker.guard()`` records success when the block returns."""
    breaker = _make_breaker(_FakeClock())
    async with breaker.guard():
        pass
    # CLOSED breaker stays CLOSED; failure count unchanged.
    assert breaker.state is BreakerState.CLOSED
    assert breaker.failure_count == 0


async def test_guard_records_failure_on_exception() -> None:
    """``async with breaker.guard()`` records failure if the block raises."""
    breaker = _make_breaker(_FakeClock())

    with pytest.raises(RuntimeError, match="boom"):
        async with breaker.guard():
            raise RuntimeError("boom")

    assert breaker.failure_count == 1
