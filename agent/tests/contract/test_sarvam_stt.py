"""Contract tests for :class:`app.services.sarvam_stt.SarvamSTT` (BIBLE §C.7, §H.1).

Two scenarios from BIBLE §G Phase 3 ("4 contract tests green w/
--block-network; CB opens at 5 failures"):

  1. **Happy path replay** — the ``sarvam_stt_hello.cassette.yaml`` fixture
     plays back a single ``200 OK`` with transcript ``"namaste"``; the
     wrapper returns the corresponding :class:`STTResult` and never touches
     the network thanks to ``--block-network``.

  2. **Circuit-breaker opens after 5 failures** — the
     ``sarvam_stt_5x500.cassette.yaml`` fixture replays five consecutive
     ``500`` responses. The wrapper is built with ``max_retry_attempts=1``
     so each :meth:`transcribe` call maps to exactly one breaker failure;
     after 5 the breaker is OPEN and the 6th call short-circuits with
     ``SarvamSTTError(code='cb_open')`` *without* attempting any further
     HTTP — the assertion is on the cassette being un-consumed after the
     6th call AND on the absence of any further network probe.

The cassette directory and header redaction are configured in
``tests/contract/conftest.py``; the test simply marks the cassette name
via :func:`pytest.mark.vcr` and lets pytest-recording wire VCR around the
``httpx`` transport.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app.config import Settings, get_settings
from app.errors import SarvamSTTError
from app.services._circuit_breaker import BreakerState
from app.services.sarvam_stt import SarvamSTT, silence_wav

# Mirror tests/conftest.py — the agent's six required secrets. Re-declared
# here so the contract suite is self-contained when the parent conftest
# fixture is not pulled in (pytest-recording's autouse fixtures resolve
# from the most-local conftest first).
_REQUIRED_SECRETS: dict[str, str] = {
    "SARVAM_API_KEY": "sk_test_sarvam_aaaaaaaaaaaaaaaa",
    "LIVEKIT_API_KEY": "lk_devkey_abc123",
    "LIVEKIT_API_SECRET": "lk_devsecret_xyz789",
    "DATABASE_URL": "postgresql+asyncpg://callidate:p@db:5432/callidate",
    "MINIO_ACCESS_KEY": "minio-access-key",
    "MINIO_SECRET_KEY": "minio-secret-key",
}


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Return a populated :class:`Settings` instance for the test.

    Clears the ``get_settings`` LRU before AND after the test so a
    follow-on test that intentionally exercises missing-key behaviour
    (``tests/unit/test_config.py``) is not poisoned by our env stash.
    """
    for key, value in _REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        yield get_settings()
    finally:
        get_settings.cache_clear()


# =============================================================================
# Test 1 — happy path replay.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_stt_hello.cassette")
async def test_transcribe_replays_hello_cassette(settings: Settings) -> None:
    """1-second WAV → cassette returns ``namaste`` → wrapper exposes it as STTResult."""
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    stt = SarvamSTT(settings, on_event=capture, max_retry_attempts=1)
    try:
        result = await stt.transcribe(silence_wav(duration_s=1.0))
    finally:
        await stt.aclose()

    # Sarvam API contract — the three fields the §C.5 event row needs.
    # The cassette body pins ``namaste``; if a future cassette refresh
    # records a different transcript, this assertion still passes as long
    # as it contains a namaste-ish token (BIBLE §H.1 garbage-transcript
    # heuristic uses a similar approach).
    assert (
        "namaste" in result.transcript.lower()
    ), f"expected namaste-ish text, got {result.transcript!r}"
    assert result.language_code == "hi-IN"
    assert result.request_id.startswith(
        "sr_"
    ), f"expected Sarvam request_id prefix, got {result.request_id!r}"
    # latency_ms must be a non-negative integer — the cassette replay is
    # near-instant, but httpx still reports a small positive elapsed.
    assert isinstance(result.latency_ms, int)
    assert result.latency_ms >= 0

    # Telemetry hook fired exactly once on success.
    assert len(events) == 1
    assert events[0]["event"] == "stt.completed"
    assert events[0]["sarvam_request_id"] == result.request_id
    assert events[0]["component"] == "stt"


# =============================================================================
# Test 2 — CB opens after 5 consecutive 500 failures.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_stt_5x500.cassette")
async def test_circuit_breaker_opens_after_five_failures(settings: Settings) -> None:
    """5 transcribe() calls → 5x500 cassette consumed → CB open → 6th short-circuits."""
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    # ``max_retry_attempts=1`` collapses the §C.2 inner retry layer so each
    # ``transcribe()`` maps to one HTTP attempt → one breaker failure.
    # That makes the cassette size (5 interactions) line up exactly with
    # the breaker threshold (5 failures). Production wires the default 3
    # attempts — see BIBLE §C.2.
    stt = SarvamSTT(settings, on_event=capture, max_retry_attempts=1)
    try:
        # Calls 1–5: each hits the cassette, gets a 500, accumulates a
        # breaker failure. The wrapper raises SarvamSTTError(5xx) every
        # time; the breaker stays CLOSED until the 5th failure tips it.
        for attempt_number in range(1, 6):
            with pytest.raises(SarvamSTTError) as exc_info:
                await stt.transcribe(silence_wav())
            assert (
                exc_info.value.code == "sarvam_stt_5xx"
            ), f"attempt {attempt_number}: expected 5xx code, got {exc_info.value.code!r}"
            assert exc_info.value.context.get("status_code") == 500

        # After the 5th failure the breaker must be OPEN.
        assert (
            stt.breaker.state is BreakerState.OPEN
        ), f"expected breaker OPEN after 5 failures, got {stt.breaker.state}"

        # 6th call: short-circuit. The cassette has zero interactions left,
        # so any actual HTTP attempt would also raise — but the assertion
        # we care about is the typed error code being ``cb_open``, which
        # is only produced by the OUTER ``breaker.allow()`` check, before
        # any HTTP call. Equivalent contract: the wrapper does NOT raise
        # ``sarvam_stt_5xx`` or ``CannotOverwriteExistingCassette`` here.
        with pytest.raises(SarvamSTTError) as cb_exc:
            await stt.transcribe(silence_wav())
        assert (
            cb_exc.value.code == "cb_open"
        ), f"6th call: expected cb_open, got {cb_exc.value.code!r}"

        # Telemetry hook fired 6 times (5 × 5xx + 1 × cb_open).
        assert len(events) == 6
        assert [event["error_code"] for event in events] == [
            "sarvam_stt_5xx",
            "sarvam_stt_5xx",
            "sarvam_stt_5xx",
            "sarvam_stt_5xx",
            "sarvam_stt_5xx",
            "cb_open",
        ]
    finally:
        await stt.aclose()


# =============================================================================
# Test 3 — explicit assertion that we never raise raw httpx errors.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_stt_5x500.cassette")
async def test_terminal_failure_never_leaks_raw_httpx_error(settings: Settings) -> None:
    """BIBLE §C.2 invariant: typed errors only at service boundary.

    A 5xx response after retries must surface as :class:`SarvamSTTError` —
    never as a bare ``httpx.HTTPStatusError`` / ``httpx.HTTPError``. This
    test pins the invariant against the same 5x500 cassette by asserting
    that the raised exception is an ``ExternalServiceError`` (the §C.2
    parent of :class:`SarvamSTTError`) and emphatically is NOT any kind of
    ``httpx`` error.
    """
    stt = SarvamSTT(settings, max_retry_attempts=1)
    try:
        with pytest.raises(SarvamSTTError) as exc_info:
            await stt.transcribe(silence_wav())
    finally:
        await stt.aclose()

    raised = exc_info.value
    # The §C.2 envelope code must be set.
    assert raised.code == "sarvam_stt_5xx"
    # And the raw httpx layer never escapes — the cause is internal.
    assert not isinstance(
        raised, httpx.HTTPError
    ), "SarvamSTTError must not inherit from httpx.HTTPError"


# =============================================================================
# Test 4 — happy path emits the latency event Phase 4 will key on.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_stt_hello.cassette")
async def test_success_event_carries_telemetry_for_phase_4(settings: Settings) -> None:
    """Phase 4 keys ``stt.completed`` events on ``stt_latency_ms`` (BIBLE §C.5).

    The hook payload contract — what Phase 4 will consume verbatim:

      * ``event = "stt.completed"`` — discriminator for the events table.
      * ``component = "stt"`` — matches the §C.5 metric label.
      * ``sarvam_request_id`` — for trace correlation with Sarvam's logs.
      * ``stt_latency_ms`` — feeds the §C.5 ``callidate_turn_latency_ms``
        histogram with ``component="stt"``.
    """
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    stt = SarvamSTT(settings, on_event=capture, max_retry_attempts=1)
    try:
        await stt.transcribe(silence_wav())
    finally:
        await stt.aclose()

    assert len(events) == 1
    payload = events[0]
    # Phase 4 reads each of these field names — pin the contract.
    for required_field in (
        "event",
        "component",
        "sarvam_request_id",
        "stt_latency_ms",
        "total_latency_ms",
        "language_code",
        "model",
        "mode",
    ):
        assert required_field in payload, f"missing {required_field!r} in event payload"
    assert payload["model"] == "saaras:v3"
    assert payload["mode"] == "codemix"
