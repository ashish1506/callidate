"""Contract tests for :class:`app.services.sarvam_tts.SarvamTTS` (BIBLE §C.7, §H.1).

Mirror of ``test_sarvam_stt.py`` for the TTS slice of Phase 3 (BIBLE §G):

  1. **Happy-path replay** — the ``sarvam_tts_priya.cassette.yaml`` fixture
     plays back a single ``200 OK`` whose ``audios`` array decodes to a
     1-second silence WAV (~32 KB). The wrapper returns the corresponding
     :class:`TTSResult`; the test asserts the audio bytes are ≥ 5 KB
     (DoD threshold).

  2. **Speaker resolution per scenario** — the constructor-injected
     :data:`SpeakerResolver` callable is invoked once per :meth:`synth`
     and its ``(speaker, pace)`` tuple flows through to the JSON payload.
     The test feeds two different scenario ids through the same
     ``SarvamTTS`` instance, captures the resolver's argument list, and
     pins the BIBLE §A mapping (employee_query → priya, candidate_screening
     → aditya).

  3. **§C.5 telemetry payload** — the ``tts.completed`` event carries the
     fields Phase 4 will key on (``speaker``, ``scenario_id``,
     ``audio_bytes``, ``tts_latency_ms``, …).

Cassette directory and header redaction are configured in
``tests/contract/conftest.py`` (BIBLE §C.1 — never persist the Sarvam
key in a fixture file).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from app.config import Settings, get_settings
from app.services.sarvam_tts import SarvamTTS, SpeakerResolver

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

# BIBLE §A — default scenario → speaker mapping. The seed migration
# populates the ``scenarios`` table with exactly these voices; tests
# encode them inline so a schema rename can't silently rewrite the
# contract that Phase 4 consumes.
_SCENARIO_VOICES: dict[str, tuple[str, float]] = {
    "candidate_screening": ("aditya", 1.0),
    "employee_query": ("priya", 1.0),
    "onboarding": ("neha", 1.0),
    "exit_interview": ("priya", 1.0),
}


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Return a populated :class:`Settings` instance for the test."""
    for key, value in _REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        yield get_settings()
    finally:
        get_settings.cache_clear()


def _make_resolver(
    calls: list[str] | None = None,
) -> SpeakerResolver:
    """Build a deterministic resolver backed by :data:`_SCENARIO_VOICES`.

    If ``calls`` is provided, the resolver appends each ``scenario_id``
    it receives so the test can pin the call order. Tests that don't
    care pass ``None`` and use the default lookup behaviour.
    """

    def resolve(scenario_id: str) -> tuple[str, float]:
        if calls is not None:
            calls.append(scenario_id)
        return _SCENARIO_VOICES[scenario_id]

    return resolve


# =============================================================================
# Test 1 — happy path replay; "Namaste! Aap kaise hain?" → priya → ≥ 5 KB.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_tts_priya.cassette")
async def test_synth_replays_priya_cassette(settings: Settings) -> None:
    """``"Namaste! Aap kaise hain?"`` under ``employee_query`` → priya → audio ≥ 5 KB."""
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    tts = SarvamTTS(
        settings,
        _make_resolver(),
        on_event=capture,
        max_retry_attempts=1,
    )
    try:
        result = await tts.synth("Namaste! Aap kaise hain?", "employee_query")
    finally:
        await tts.aclose()

    # DoD — the audio bytes returned by the wrapper must be at least 5 KB.
    # Cassette is a 1-second 16 kHz int16 mono silence WAV (~32 KB), so
    # the assertion has plenty of headroom; a regression that drops a
    # base64 chunk or returns only the header would tip below 5 KB.
    assert (
        len(result.audio_bytes) >= 5 * 1024
    ), f"expected ≥ 5 KB of audio, got {len(result.audio_bytes)} bytes"
    # WAV blob must start with the RIFF/WAVE magic — pins that the
    # wrapper concatenated base64 chunks correctly rather than handing
    # back, say, the base64 text itself.
    assert result.audio_bytes[:4] == b"RIFF"
    assert result.audio_bytes[8:12] == b"WAVE"

    # Wrapper-level contract surface.
    assert result.content_type == "audio/wav"
    assert result.request_id == "tts_test_priya_xyz789"
    assert isinstance(result.latency_ms, int)
    assert result.latency_ms >= 0

    # Telemetry hook fired exactly once on success, with the §A speaker
    # resolved through the injected callable.
    assert len(events) == 1
    payload = events[0]
    assert payload["event"] == "tts.completed"
    assert payload["component"] == "tts"
    assert payload["scenario_id"] == "employee_query"
    assert payload["speaker"] == "priya"
    assert payload["pace"] == 1.0
    assert payload["audio_bytes"] == len(result.audio_bytes)
    assert payload["sarvam_request_id"] == result.request_id


# =============================================================================
# Test 2 — the same SarvamTTS instance serves all four scenarios; the
# speaker resolver is called per ``synth`` with the correct id.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_tts_priya.cassette")
async def test_speaker_resolver_runs_per_scenario(settings: Settings) -> None:
    """Resolver invoked once per ``synth(...)``; (speaker, pace) flows to the event payload."""
    events: list[dict[str, Any]] = []
    resolver_calls: list[str] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    tts = SarvamTTS(
        settings,
        _make_resolver(resolver_calls),
        on_event=capture,
        max_retry_attempts=1,
    )
    try:
        # Two synths against two different scenarios — same cassette
        # serves both because pytest-recording rewinds between tests
        # and our wrapper produces the same wire-level request shape
        # modulo body content (which the matcher ignores).
        await tts.synth("Namaste! Aap kaise hain?", "employee_query")
        await tts.synth("Aap kaise hain?", "candidate_screening")
    finally:
        await tts.aclose()

    # Resolver received exactly the two scenario ids the caller passed.
    assert resolver_calls == ["employee_query", "candidate_screening"]

    # And the resulting (speaker, pace) flowed through to telemetry per call.
    assert len(events) == 2
    assert events[0]["scenario_id"] == "employee_query"
    assert events[0]["speaker"] == "priya"
    assert events[1]["scenario_id"] == "candidate_screening"
    assert events[1]["speaker"] == "aditya"


# =============================================================================
# Test 3 — §C.5 success event carries the field set Phase 4 will consume.
# =============================================================================


@pytest.mark.vcr
@pytest.mark.default_cassette("sarvam_tts_priya.cassette")
async def test_success_event_carries_telemetry_for_phase_4(settings: Settings) -> None:
    """Phase 4 keys ``tts.completed`` events on ``tts_latency_ms`` (BIBLE §C.5)."""
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    tts = SarvamTTS(
        settings,
        _make_resolver(),
        on_event=capture,
        max_retry_attempts=1,
    )
    try:
        await tts.synth("Namaste!", "employee_query")
    finally:
        await tts.aclose()

    assert len(events) == 1
    payload = events[0]
    # Phase 4 reads each of these field names — pin the contract.
    for required_field in (
        "event",
        "component",
        "sarvam_request_id",
        "tts_latency_ms",
        "total_latency_ms",
        "audio_bytes",
        "model",
        "scenario_id",
        "speaker",
        "pace",
    ):
        assert required_field in payload, f"missing {required_field!r} in event payload"
    assert payload["model"] == "bulbul:v3"
    assert payload["component"] == "tts"
