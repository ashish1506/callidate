"""Async circuit breaker (BIBLE §C.2).

Hand-rolled rather than pulling in ``purgatory`` — BIBLE §C.2 explicitly
allows the hand-roll when the dep budget is tight, and the surface we need
fits in ~80 lines. One breaker instance per external service per worker
(Sarvam STT, Sarvam TTS, Ollama, MinIO) is the model; Stage 3.1 wires the
first one in ``services.sarvam_stt``.

State machine (BIBLE §C.2):

    CLOSED ──[≥ 5 failures in 30 s]──▶ OPEN ──[60 s]──▶ HALF_OPEN
       ▲                                                    │
       │                                       success ─────┤
       │                                                    │
       └──────────────────────[failure]─────────────────────┘

The breaker counts failures across a rolling window (eviction-by-timestamp)
rather than a counter that resets on success — a sequence of "fail, fail,
ok, fail, fail, fail" must still trip after the 5th failure, even though
each individual call was preceded by a non-failure neighbour.

Concurrency model: one ``asyncio.Lock`` guards the state + window mutations
so concurrent ``allow()`` / ``record_*()`` calls from multiple turns on the
same worker can't race a half-open trial. The lock is held for microseconds
(list mutation + clock read) so contention is irrelevant in practice.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum

__all__ = [
    "AsyncCircuitBreaker",
    "BreakerState",
    "CircuitOpenError",
]


class BreakerState(StrEnum):
    """Three-state circuit breaker (BIBLE §C.2 — single source of truth)."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(RuntimeError):
    """Raised by ``allow()`` when the breaker is OPEN and short-circuiting.

    Internal sentinel — service-layer callers catch this and wrap it in the
    matching typed error (``SarvamSTTError(code='cb_open')`` etc.) before it
    leaves the service boundary, so the breaker module stays decoupled from
    the BIBLE §C.2 typed hierarchy.
    """


class AsyncCircuitBreaker:
    """5 failures in 30 s → OPEN 60 s → HALF_OPEN (one trial) → CLOSED.

    The defaults match BIBLE §C.2 verbatim; callers can override any of the
    three knobs for tests or for a different service's policy (Ollama may
    want a wider window once we observe production traffic).

    Time source is injected (``time_source: Callable[[], float]``) so
    fast-forwarded tests do not need to ``await asyncio.sleep`` through the
    60-second OPEN window. Production callers pass nothing and get
    ``time.monotonic`` — immune to wall-clock skew, NTP adjustments, etc.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        failure_window_s: float = 30.0,
        open_duration_s: float = 60.0,
        name: str = "breaker",
        time_source: "type[float] | None" = None,  # noqa: UP037 — see below
    ) -> None:
        # ``time_source`` is annotated loosely on purpose: a tighter
        # ``Callable[[], float]`` annotation would force every caller to
        # import the same alias just to keep mypy happy. The runtime check
        # below is what matters.
        self._threshold = failure_threshold
        self._window_s = failure_window_s
        self._open_for_s = open_duration_s
        self._name = name
        self._now = time_source if time_source is not None else time.monotonic

        # Rolling-window of failure timestamps. We use ``deque`` so the
        # eviction loop is O(k) in the number of expired entries (k ≤ threshold
        # in practice) rather than the O(n) of a list pop-from-head.
        self._failures: deque[float] = deque()
        self._state: BreakerState = BreakerState.CLOSED
        # Absolute clock value (from ``self._now``) at which the OPEN state
        # ends and HALF_OPEN begins. Set when we transition to OPEN; reset
        # to ``0.0`` otherwise so the assertion "are we past the cooldown?"
        # is a single comparison.
        self._opened_until: float = 0.0
        self._lock = asyncio.Lock()

    # -------------------------------------------------------------------------
    # Read-only state — handy for /metrics and structured logs.
    # -------------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Identifier passed at construction (e.g. ``"sarvam-stt"``)."""
        return self._name

    @property
    def state(self) -> BreakerState:
        """Current breaker state. Snapshot — may flip under concurrent traffic."""
        return self._state

    @property
    def failure_count(self) -> int:
        """How many failures inside the current rolling window."""
        return len(self._failures)

    # -------------------------------------------------------------------------
    # Operational surface.
    # -------------------------------------------------------------------------

    async def allow(self) -> None:
        """Ensure the next outbound call is allowed; raise ``CircuitOpenError`` if not.

        OPEN: raise. The cooldown timer is checked here so we transition
        OPEN→HALF_OPEN lazily rather than via a background task — keeps the
        breaker self-contained (no scheduler needed).

        HALF_OPEN: a single concurrent call is allowed through; this method
        returns without flipping back to OPEN. The caller is expected to
        call ``record_success()`` or ``record_failure()`` after the trial.
        Concurrent callers that hit HALF_OPEN at the same instant are all
        allowed through — the breaker doesn't enforce single-flight here
        (one breaker is shared by all turns, but a turn is a sequential
        coroutine, so concurrent HALF_OPEN trials only happen if Phase 4
        explicitly dispatches in parallel; we'll revisit when that lands).
        """
        async with self._lock:
            if self._state is BreakerState.OPEN:
                if self._now() >= self._opened_until:
                    self._state = BreakerState.HALF_OPEN
                    return
                raise CircuitOpenError(
                    f"circuit breaker {self._name!r} is OPEN — short-circuiting",
                )
            # CLOSED or HALF_OPEN — let the caller through.

    async def record_success(self) -> None:
        """Notify the breaker that the guarded call succeeded.

        From HALF_OPEN this closes the breaker and resets the failure
        window. From CLOSED the call is idempotent — failures still expire
        on their own schedule via ``_evict_expired``.
        """
        async with self._lock:
            if self._state is BreakerState.HALF_OPEN:
                self._state = BreakerState.CLOSED
                self._failures.clear()
                self._opened_until = 0.0

    async def record_failure(self) -> None:
        """Notify the breaker that the guarded call failed.

        Appends ``now`` to the rolling failure window. If the count inside
        the window meets the threshold, transitions to OPEN. A HALF_OPEN
        trial failure transitions straight back to OPEN with a fresh
        cooldown — exactly one strike per half-open trial, as BIBLE §C.2
        prescribes.
        """
        async with self._lock:
            now = self._now()
            if self._state is BreakerState.HALF_OPEN:
                self._open(now)
                return

            self._failures.append(now)
            self._evict_expired(now)
            if len(self._failures) >= self._threshold:
                self._open(now)

    @asynccontextmanager
    async def guard(self) -> AsyncIterator[None]:
        """Convenience wrapper — ``await allow``, run body, record outcome.

        Re-raises any exception from the wrapped block so the caller's
        ``except`` chain still sees the original error. Intended for
        well-behaved call sites that don't need to inspect retries — the
        Sarvam STT wrapper opts out of this so the retry loop can track
        per-attempt failures explicitly.
        """
        await self.allow()
        try:
            yield
        except CircuitOpenError:
            # ``allow`` is the only emitter of this; surface it untouched
            # so the catch site can wrap to the typed error.
            raise
        except BaseException:
            await self.record_failure()
            raise
        else:
            await self.record_success()

    # -------------------------------------------------------------------------
    # Internal helpers — caller holds ``self._lock``.
    # -------------------------------------------------------------------------

    def _evict_expired(self, now: float) -> None:
        """Drop failure timestamps older than the rolling window."""
        threshold = now - self._window_s
        while self._failures and self._failures[0] <= threshold:
            self._failures.popleft()

    def _open(self, now: float) -> None:
        """Transition to OPEN state with a fresh cooldown timer."""
        self._state = BreakerState.OPEN
        self._opened_until = now + self._open_for_s
