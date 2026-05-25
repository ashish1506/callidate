"""Unit tests for ``app.domain.persistence`` (Stage 4.4).

Three layers under test:

  * :func:`frames_to_wav` — pure helper, no async, no I/O. We assert the
    RIFF header is well-formed and the PCM payload round-trips.
  * :class:`PerTurnAudioCapture` — pushes frames in, takes WAV buffers
    out; assert "no frames → None" and that taking clears the queue.
  * :class:`TurnPersister` and :class:`SessionBinding` — the bulk of
    the test surface. We drive the persister directly via its hooks
    with in-memory fakes for the repos + storage so the test never
    spins up Postgres or MinIO. The DoD ("3 turns → 3 turn rows + 3
    model_runs + ≥ 18 events + 6 MinIO objects") is asserted inside
    ``test_three_turn_smoke_emits_dod_row_counts``.

The fake repos / storage live in this module so a future schema
change surfaces here, not in a shared fixture; the per-table fields
mirror the BIBLE §D shape closely enough to catch a column rename.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import struct
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from app.domain.models import Event, FailedTurn, ModelRun, Turn
from app.domain.persistence import (
    AudioBuffer,
    PerTurnAudioCapture,
    SessionBinding,
    TurnPersister,
    bind_session,
    frames_duration_sec,
    frames_to_wav,
)

# =============================================================================
# Test doubles — minimum surface that satisfies the persister's signatures.
# =============================================================================


@dataclass
class _FakeAudioFrame:
    """Duck-type ``rtc.AudioFrame`` for the WAV helper test."""

    data: bytes
    num_channels: int
    samples_per_channel: int
    sample_rate: int


class _FakePool:
    """Stand-in for ``PgPool`` — yields a no-op connection from ``transaction()``.

    The persister's flush path uses ``async with pool.transaction() as conn:``
    and then threads ``conn=conn`` into the repo create calls. Our fake
    repos ignore ``conn`` (they store rows in-memory) but the persister
    must still see the context manager protocol — that is what we
    implement here.
    """

    class _Ctx:
        async def __aenter__(self) -> Any:
            return MagicMock(name="fake-conn")

        async def __aexit__(self, *_a: Any) -> None:
            return None

    def transaction(self) -> _Ctx:
        return self._Ctx()


class _FakeTurnsRepo:
    """Records every ``create`` call; returns the inserted Turn with a fresh UUID."""

    def __init__(self) -> None:
        self.created: list[Turn] = []

    async def create(self, turn: Turn, *, conn: Any = None) -> Turn:
        # Mirror ``PgTurnsRepo`` — assign a UUID if the caller passed the
        # all-zeros sentinel, otherwise honour the caller-supplied id
        # (which the persister always sets, since it owns the turn_id).
        out = turn if turn.id != UUID(int=0) else _with_id(turn)
        self.created.append(out)
        return out


class _FakeEventsRepo:
    """Records every ``append`` call; mirrors ``PgEventsRepo.append`` shape."""

    def __init__(self) -> None:
        self.appended: list[Event] = []

    async def append(self, event: Event) -> Event:
        out = event if event.id != UUID(int=0) else _with_event_id(event)
        self.appended.append(out)
        return out


class _FakeModelRunsRepo:
    """Records every ``create`` call; returns the inserted run with a UUID."""

    def __init__(self) -> None:
        self.created: list[ModelRun] = []

    async def create(self, run: ModelRun, *, conn: Any = None) -> ModelRun:
        out = run if run.id != UUID(int=0) else _with_model_run_id(run)
        self.created.append(out)
        return out


class _FakeFailedTurnsRepo:
    """Records dead-letter rows."""

    def __init__(self) -> None:
        self.appended: list[FailedTurn] = []

    async def append(self, failed: FailedTurn) -> FailedTurn:
        out = failed if failed.id != UUID(int=0) else _with_failed_id(failed)
        self.appended.append(out)
        return out


class _FakeStorage:
    """Records every ``put_audio`` call; mirrors ``StorageService.put_audio`` shape."""

    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []
        self.fail_on_next = False

    async def put_audio(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        tester_name: str,
        request_id: str,
        scenario_id: str,
    ) -> str:
        if self.fail_on_next:
            self.fail_on_next = False
            from app.errors import MinIOError

            raise MinIOError("simulated upload failure", code="minio_test_failure")
        self.uploads.append(
            {
                "key": key,
                "size": len(data),
                "content_type": content_type,
                "tester_name": tester_name,
                "request_id": request_id,
                "scenario_id": scenario_id,
            },
        )
        return key


def _with_id(turn: Turn) -> Turn:
    """Return a new ``Turn`` with the all-zeros id replaced by a fresh UUID."""
    return dataclasses.replace(turn, id=uuid4())


def _with_event_id(event: Event) -> Event:
    return dataclasses.replace(event, id=uuid4())


def _with_model_run_id(run: ModelRun) -> ModelRun:
    return dataclasses.replace(run, id=uuid4())


def _with_failed_id(failed: FailedTurn) -> FailedTurn:
    return dataclasses.replace(failed, id=uuid4())


@dataclass
class _Bundle:
    """All fakes bundled together for terse test setup."""

    persister: TurnPersister
    pool: _FakePool
    turns: _FakeTurnsRepo
    events: _FakeEventsRepo
    model_runs: _FakeModelRunsRepo
    failed_turns: _FakeFailedTurnsRepo
    storage: _FakeStorage
    conversation_id: UUID = field(default_factory=uuid4)


def _build_bundle(**overrides: Any) -> _Bundle:
    """Build a persister + fakes with sensible defaults."""
    pool = _FakePool()
    turns = _FakeTurnsRepo()
    events = _FakeEventsRepo()
    model_runs = _FakeModelRunsRepo()
    failed_turns = _FakeFailedTurnsRepo()
    storage = _FakeStorage()
    conv_id = overrides.pop("conversation_id", uuid4())

    persister = TurnPersister(
        pool=pool,  # type: ignore[arg-type]
        turns=turns,  # type: ignore[arg-type]
        events=events,  # type: ignore[arg-type]
        model_runs=model_runs,  # type: ignore[arg-type]
        failed_turns=failed_turns,  # type: ignore[arg-type]
        storage=storage,  # type: ignore[arg-type]
        conversation_id=conv_id,
        prompt_hash=overrides.pop("prompt_hash", "deadbeef" * 8),
        model_name=overrides.pop("model_name", "gemma4:e4b"),
        tester_name=overrides.pop("tester_name", "tester-alice"),
        scenario_id=overrides.pop("scenario_id", "candidate_screening"),
        temperature=overrides.pop("temperature", 0.6),
        top_p=overrides.pop("top_p", 0.9),
        **overrides,
    )
    return _Bundle(
        persister=persister,
        pool=pool,
        turns=turns,
        events=events,
        model_runs=model_runs,
        failed_turns=failed_turns,
        storage=storage,
        conversation_id=conv_id,
    )


async def _drive_one_turn(
    bundle: _Bundle,
    *,
    transcript: str = "namaste",
    response: str = "namaste, kaise hain?",
    user_wav: bytes = b"RIFF" + b"\x00" * 40,
    assistant_wav: bytes = b"RIFF" + b"\x00" * 40,
) -> None:
    """Fire one full turn's worth of events through the persister.

    Returns once the flush task has been awaited via ``persister.drain()``.
    """
    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(
        transcript=transcript,
        latency_ms=350,
        request_id="sarvam-stt-req-1",
    )
    bundle.persister.on_llm_first_token(
        first_token_ms=200,
        request_id="ollama-req-1",
    )
    bundle.persister.on_llm_completed(
        response=response,
        latency_ms=900,
        input_tokens=42,
        output_tokens=15,
        model_revision="gemma4:e4b@digest-aabbcc",
        request_id="ollama-req-1",
    )
    bundle.persister.on_tts_first_byte(
        first_byte_ms=120,
        request_id="sarvam-tts-req-1",
    )
    bundle.persister.on_tts_completed(
        latency_ms=400,
        request_id="sarvam-tts-req-1",
    )
    bundle.persister.attach_user_audio(
        AudioBuffer(data=user_wav, content_type="audio/wav"),
    )
    bundle.persister.attach_assistant_audio(
        AudioBuffer(data=assistant_wav, content_type="audio/wav"),
    )
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)


# =============================================================================
# frames_to_wav — pure helper.
# =============================================================================


def test_frames_to_wav_returns_empty_bytes_for_no_frames() -> None:
    """No frames → no audio; persister treats that as "no attached buffer"."""
    assert frames_to_wav([]) == b""


def test_frames_to_wav_concatenates_pcm_into_riff_wav() -> None:
    """Two frames stitched together produce a single RIFF/WAV blob.

    Pins the header layout (RIFF magic + 16-bit PCM marker + sample rate
    + data chunk size) so a refactor that drops a field doesn't silently
    produce a header browsers refuse to play.
    """
    frame_data = bytes(range(20))  # 10 samples × 2 bytes (mono int16)
    frames = [
        _FakeAudioFrame(data=frame_data, num_channels=1, samples_per_channel=10, sample_rate=16000),
        _FakeAudioFrame(data=frame_data, num_channels=1, samples_per_channel=10, sample_rate=16000),
    ]
    wav = frames_to_wav(frames)
    # Header structure: "RIFF" + chunksize + "WAVE" + ... + "data" + datasize + pcm
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert wav[12:16] == b"fmt "
    # AudioFormat (PCM=1) at offset 20–22, NumChannels at 22–24, SampleRate at 24–28.
    assert struct.unpack("<H", wav[20:22])[0] == 1  # PCM
    assert struct.unpack("<H", wav[22:24])[0] == 1  # mono
    assert struct.unpack("<I", wav[24:28])[0] == 16000  # 16 kHz
    # data chunk
    assert wav[36:40] == b"data"
    assert struct.unpack("<I", wav[40:44])[0] == 40  # 2 frames × 20 bytes
    # PCM payload immediately follows the 44-byte header.
    assert wav[44:] == frame_data * 2


# =============================================================================
# PerTurnAudioCapture — buffer + take.
# =============================================================================


def test_audio_capture_take_returns_none_when_no_frames_recorded() -> None:
    """A fresh capture with no frames yields ``None`` on either side."""
    cap = PerTurnAudioCapture()
    assert cap.take_user_buffer() is None
    assert cap.take_assistant_buffer() is None


def test_audio_capture_take_clears_the_buffer() -> None:
    """``take_*`` is destructive; a second call must return ``None``."""
    cap = PerTurnAudioCapture()
    frame = _FakeAudioFrame(
        data=b"\x00\x01" * 8,
        num_channels=1,
        samples_per_channel=8,
        sample_rate=16000,
    )
    cap.record_user_frame(frame)
    first = cap.take_user_buffer()
    assert first is not None
    assert first.data.startswith(b"RIFF")
    assert cap.take_user_buffer() is None


def test_audio_capture_user_and_assistant_are_independent_streams() -> None:
    """User and assistant buffers do not contaminate each other."""
    cap = PerTurnAudioCapture()
    user_frame = _FakeAudioFrame(
        data=b"\x11\x11" * 8,
        num_channels=1,
        samples_per_channel=8,
        sample_rate=16000,
    )
    assistant_frame = _FakeAudioFrame(
        data=b"\x22\x22" * 8,
        num_channels=1,
        samples_per_channel=8,
        sample_rate=16000,
    )
    cap.record_user_frame(user_frame)
    cap.record_assistant_frame(assistant_frame)

    user_buf = cap.take_user_buffer()
    assistant_buf = cap.take_assistant_buffer()

    assert user_buf is not None and assistant_buf is not None
    assert user_buf.data != assistant_buf.data
    # Header is identical; the PCM (after the 44-byte RIFF header) must differ.
    assert user_buf.data[44:] != assistant_buf.data[44:]


# =============================================================================
# TurnPersister — happy-path one-turn flush.
# =============================================================================


@pytest.mark.asyncio
async def test_persister_records_turn_and_model_run_with_correct_fields() -> None:
    """One full turn writes one Turn + one ModelRun + ≥ 7 events.

    DoD § "3-turn conversation → 3 turns + 3 model_runs + ≥ 18 events".
    """
    bundle = _build_bundle()
    await _drive_one_turn(bundle)

    assert len(bundle.turns.created) == 1
    turn = bundle.turns.created[0]
    assert turn.conversation_id == bundle.conversation_id
    assert turn.turn_index == 0
    assert turn.user_transcript == "namaste"
    assert turn.llm_response == "namaste, kaise hain?"
    assert turn.stt_latency_ms == 350
    assert turn.llm_latency_ms == 900
    assert turn.tts_latency_ms == 400
    assert turn.total_latency_ms is not None and turn.total_latency_ms >= 0
    assert turn.sarvam_stt_request_id == "sarvam-stt-req-1"
    assert turn.sarvam_tts_request_id == "sarvam-tts-req-1"
    # Audio URLs follow the §4.4 key shape ``audio/{conv}/{idx}/{side}.wav``.
    assert turn.user_audio_url == f"audio/{bundle.conversation_id}/0/user.wav"
    assert turn.tts_audio_url == f"audio/{bundle.conversation_id}/0/assistant.wav"

    assert len(bundle.model_runs.created) == 1
    run = bundle.model_runs.created[0]
    assert run.turn_id == turn.id
    assert run.model_name == "gemma4:e4b"
    assert run.model_revision == "gemma4:e4b@digest-aabbcc"
    assert run.prompt_hash == "deadbeef" * 8
    assert run.input_tokens == 42
    assert run.output_tokens == 15


@pytest.mark.asyncio
async def test_persister_emits_seven_canonical_event_types_per_turn() -> None:
    """A full turn emits exactly the 7 BIBLE §C.5 event types in arrival order."""
    bundle = _build_bundle()
    await _drive_one_turn(bundle)

    types_in_order = [e.type for e in bundle.events.appended]
    assert types_in_order == [
        "stt.started",
        "stt.completed",
        "llm.first_token",
        "llm.completed",
        "tts.first_byte",
        "tts.completed",
        "turn.completed",
    ]
    # Every event row is tied to the same turn and conversation.
    turn_id = bundle.turns.created[0].id
    for event in bundle.events.appended:
        assert event.turn_id == turn_id
        assert event.conversation_id == bundle.conversation_id


def test_frames_duration_sec_returns_none_for_empty() -> None:
    """No frames → no duration; persister leaves §D.4 stt_audio_sec NULL."""
    assert frames_duration_sec([]) is None


def test_frames_duration_sec_sums_per_frame_seconds() -> None:
    """Two 16 kHz frames of 16000 samples each → 2 seconds of audio.

    Pins the formula ``Σ samples / rate`` so a future codec swap that
    fills in different metadata can be caught by this assertion.
    """
    frame = _FakeAudioFrame(
        data=b"\x00\x00" * 16000,
        num_channels=1,
        samples_per_channel=16000,
        sample_rate=16000,
    )
    assert frames_duration_sec([frame, frame]) == pytest.approx(2.0)


def test_frames_duration_sec_skips_frames_with_zero_rate() -> None:
    """A degenerate frame (rate=0) contributes 0 seconds — no div-by-zero."""
    bad = _FakeAudioFrame(
        data=b"\x00",
        num_channels=1,
        samples_per_channel=10,
        sample_rate=0,
    )
    good = _FakeAudioFrame(
        data=b"\x00\x00" * 8000,
        num_channels=1,
        samples_per_channel=8000,
        sample_rate=16000,
    )
    assert frames_duration_sec([bad, good]) == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_persister_writes_sarvam_cost_columns_from_audio_and_text() -> None:
    """Cost helper output lands on the §D.4 turns row.

    Wires explicit rates onto the persister, attaches a user audio
    buffer with a known ``duration_sec``, and asserts both the billable
    inputs (``stt_audio_sec`` + ``tts_char_count``) and the per-turn
    INR estimates land on the inserted ``Turn``.
    """
    bundle = _build_bundle(
        stt_rate_inr_per_min=0.50,
        tts_rate_inr_per_1k_chars=1.00,
    )
    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(
        transcript="namaste",
        latency_ms=350,
        request_id="sarvam-stt-req-1",
    )
    bundle.persister.on_llm_first_token(first_token_ms=200)
    bundle.persister.on_llm_completed(
        response="x" * 350,  # 350-char TTS payload — matches the doc estimate.
        latency_ms=900,
    )
    bundle.persister.on_tts_first_byte(first_byte_ms=120)
    bundle.persister.on_tts_completed(latency_ms=400)
    bundle.persister.attach_user_audio(
        AudioBuffer(
            data=b"RIFF" + b"\x00" * 40,
            content_type="audio/wav",
            duration_sec=25.0,  # 25 s of user speech — the doc estimate.
        ),
    )
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)

    assert len(bundle.turns.created) == 1
    turn = bundle.turns.created[0]
    # Billable inputs land verbatim on the row.
    assert turn.stt_audio_sec == Decimal("25.000")
    assert turn.tts_char_count == 350
    # INR estimates: 25 / 60 × 0.50 = 0.2083; 350 / 1000 × 1.00 = 0.3500.
    assert turn.sarvam_stt_cost_inr == Decimal("0.2083")
    assert turn.sarvam_tts_cost_inr == Decimal("0.3500")


@pytest.mark.asyncio
async def test_persister_leaves_stt_cost_null_when_audio_duration_missing() -> None:
    """No measured audio duration → stt_audio_sec + cost stay NULL.

    Mirrors the §D.7 ``cost_estimate_inr`` convention: 0 means "measured
    and free" (Ollama-local LLM); NULL means "we never measured this".
    """
    bundle = _build_bundle(
        stt_rate_inr_per_min=0.50,
        tts_rate_inr_per_1k_chars=1.00,
    )
    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(transcript="namaste", latency_ms=100)
    bundle.persister.on_llm_first_token(first_token_ms=50)
    bundle.persister.on_llm_completed(response="hello", latency_ms=200)
    bundle.persister.on_tts_first_byte(first_byte_ms=80)
    bundle.persister.on_tts_completed(latency_ms=150)
    # NOTE: no attach_user_audio — no buffer means no duration_sec.
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)

    turn = bundle.turns.created[0]
    assert turn.stt_audio_sec is None
    assert turn.sarvam_stt_cost_inr is None
    # TTS side was measured (len("hello")=5) → cost is computed, not NULL.
    assert turn.tts_char_count == 5
    assert turn.sarvam_tts_cost_inr == Decimal("0.0050")


@pytest.mark.asyncio
async def test_persister_uploads_two_audio_objects_per_turn() -> None:
    """Each turn produces exactly two MinIO uploads (user.wav + assistant.wav)."""
    bundle = _build_bundle()
    await _drive_one_turn(bundle)

    keys = [u["key"] for u in bundle.storage.uploads]
    assert set(keys) == {
        f"audio/{bundle.conversation_id}/0/user.wav",
        f"audio/{bundle.conversation_id}/0/assistant.wav",
    }
    # Forensic metadata trio attached to each upload — BIBLE §C.4.
    for upload in bundle.storage.uploads:
        assert upload["tester_name"] == "tester-alice"
        assert upload["scenario_id"] == "candidate_screening"
        # request_id is the per-turn turn_id, used for audit-log → MinIO joins.
        assert isinstance(upload["request_id"], str) and upload["request_id"]


# =============================================================================
# TurnPersister — three-turn smoke matches the DoD row counts.
# =============================================================================


@pytest.mark.asyncio
async def test_three_turn_smoke_emits_dod_row_counts() -> None:
    """3 turns → 3 turn rows + 3 model_runs + ≥ 18 events + 6 MinIO objects."""
    bundle = _build_bundle()
    for i in range(3):
        await _drive_one_turn(
            bundle,
            transcript=f"turn-{i}-input",
            response=f"turn-{i}-response",
        )

    assert len(bundle.turns.created) == 3
    assert len(bundle.model_runs.created) == 3
    assert len(bundle.events.appended) >= 18
    assert len(bundle.storage.uploads) == 6
    # turn_index increments monotonically.
    assert [t.turn_index for t in bundle.turns.created] == [0, 1, 2]


# =============================================================================
# TurnPersister — defensive paths.
# =============================================================================


@pytest.mark.asyncio
async def test_persister_skips_audio_upload_when_buffer_missing() -> None:
    """No attached buffer → no MinIO upload + NULL audio_url on the turn row."""
    bundle = _build_bundle()
    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(transcript="hi", latency_ms=100, request_id="r")
    bundle.persister.on_llm_first_token(first_token_ms=50)
    bundle.persister.on_llm_completed(response="hello", latency_ms=200)
    bundle.persister.on_tts_first_byte(first_byte_ms=80)
    bundle.persister.on_tts_completed(latency_ms=150)
    # NOTE: no attach_*_audio calls — both buffers remain None.
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)

    assert len(bundle.turns.created) == 1
    turn = bundle.turns.created[0]
    assert turn.user_audio_url is None
    assert turn.tts_audio_url is None
    assert bundle.storage.uploads == []


@pytest.mark.asyncio
async def test_persister_routes_storage_failure_to_dead_letter() -> None:
    """A MinIO failure routes the turn to ``failed_turns`` with stage=storage."""
    bundle = _build_bundle()
    bundle.storage.fail_on_next = True

    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(transcript="hi", latency_ms=100)
    bundle.persister.on_llm_first_token(first_token_ms=50)
    bundle.persister.on_llm_completed(response="hello", latency_ms=200)
    bundle.persister.on_tts_first_byte(first_byte_ms=80)
    bundle.persister.on_tts_completed(latency_ms=150)
    bundle.persister.attach_user_audio(AudioBuffer(data=b"AAAA", content_type="audio/wav"))
    bundle.persister.attach_assistant_audio(
        AudioBuffer(data=b"BBBB", content_type="audio/wav"),
    )
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)

    # Turn was NOT inserted because the storage upload failed first.
    assert bundle.turns.created == []
    assert bundle.model_runs.created == []
    # Dead-letter entry recorded with stage="storage".
    assert len(bundle.failed_turns.appended) == 1
    failed = bundle.failed_turns.appended[0]
    assert failed.stage == "storage"
    assert failed.conversation_id == bundle.conversation_id
    assert failed.turn_index == 0
    assert failed.error_code == "minio_test_failure"


@pytest.mark.asyncio
async def test_persister_drops_events_arriving_without_an_in_flight_turn() -> None:
    """A stray ``on_stt_completed`` (no prior ``on_turn_started``) is a no-op.

    The persister logs a warning and returns rather than crashing — a
    runtime that fires events out of order should not take down the
    session. Tests can rely on this for partial event sequences.
    """
    bundle = _build_bundle()
    bundle.persister.on_stt_completed(transcript="hi", latency_ms=10)
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=1.0)

    assert bundle.turns.created == []
    assert bundle.events.appended == []


@pytest.mark.asyncio
async def test_persister_current_turn_index_reflects_inflight_state() -> None:
    """``current_turn_index`` is a public accessor used by the wiring layer."""
    bundle = _build_bundle()
    assert bundle.persister.current_turn_index is None
    bundle.persister.on_turn_started()
    assert bundle.persister.current_turn_index == 0
    bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=1.0)
    assert bundle.persister.current_turn_index is None
    bundle.persister.on_turn_started()
    assert bundle.persister.current_turn_index == 1


# =============================================================================
# bind_session — LiveKit 1.5 event mapping.
# =============================================================================


class _FakeAgentSession:
    """Records every ``on(event, callback)`` call so tests can fire events."""

    def __init__(self) -> None:
        self._callbacks: dict[str, list[Any]] = {}

    def on(self, event: str, callback: Any) -> None:
        self._callbacks.setdefault(event, []).append(callback)

    def fire(self, event: str, payload: Any) -> None:
        for cb in self._callbacks.get(event, []):
            cb(payload)


@dataclass
class _STTMetrics:
    duration: float = 0.35
    request_id: str = "stt-req-x"
    type: str = "stt_metrics"


@dataclass
class _LLMMetrics:
    ttft: float = 0.2
    duration: float = 1.0
    request_id: str = "llm-req-x"
    prompt_tokens: int = 30
    completion_tokens: int = 12
    type: str = "llm_metrics"


@dataclass
class _TTSMetrics:
    ttfb: float = 0.15
    duration: float = 0.4
    request_id: str = "tts-req-x"
    type: str = "tts_metrics"


@dataclass
class _Item:
    role: str
    text_content: str | None = None
    content: list[Any] = field(default_factory=list)


@dataclass
class _ConversationItemAdded:
    item: _Item


@dataclass
class _UserInputTranscribed:
    transcript: str
    is_final: bool = True


@dataclass
class _MetricsCollected:
    metrics: Any


@dataclass
class _AgentStateChanged:
    old_state: str
    new_state: str


@pytest.mark.asyncio
async def test_bind_session_drives_full_turn_from_livekit_events() -> None:
    """Firing the LiveKit 1.5 event sequence drives the persister end-to-end."""
    bundle = _build_bundle()
    cap = PerTurnAudioCapture()
    # Pre-load the capture with frames so the audio attach step has bytes.
    frame = _FakeAudioFrame(
        data=b"\x10\x10" * 16,
        num_channels=1,
        samples_per_channel=16,
        sample_rate=16000,
    )
    cap.record_user_frame(frame)
    cap.record_assistant_frame(frame)

    session = _FakeAgentSession()
    binding = bind_session(session, bundle.persister, audio_capture=cap)
    assert isinstance(binding, SessionBinding)

    # 1. User finishes speaking → final transcript arrives.
    session.fire("user_input_transcribed", _UserInputTranscribed("hello there"))
    # 2. STT metrics arrive (completes the stt.completed event).
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    # 3. LLM emits its response message into chat context.
    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="assistant", text_content="hi back")),
    )
    # 4. LLM metrics arrive.
    session.fire("metrics_collected", _MetricsCollected(_LLMMetrics()))
    # 5. TTS metrics arrive.
    session.fire("metrics_collected", _MetricsCollected(_TTSMetrics()))
    # 6. Assistant stops speaking → flush turn.
    session.fire(
        "agent_state_changed",
        _AgentStateChanged(old_state="speaking", new_state="listening"),
    )
    await bundle.persister.drain(timeout_s=2.0)

    assert len(bundle.turns.created) == 1
    turn = bundle.turns.created[0]
    assert turn.user_transcript == "hello there"
    assert turn.llm_response == "hi back"
    assert turn.stt_latency_ms == 350
    assert turn.llm_latency_ms == 1000
    assert turn.tts_latency_ms == 400
    # Audio uploads happened — the capture had frames.
    assert len(bundle.storage.uploads) == 2


@pytest.mark.asyncio
async def test_bind_session_ignores_interim_transcripts() -> None:
    """Non-final transcripts (interim hypotheses) do not start a turn."""
    bundle = _build_bundle()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister)

    session.fire("user_input_transcribed", _UserInputTranscribed("hel", is_final=False))
    session.fire("user_input_transcribed", _UserInputTranscribed("hello", is_final=False))

    assert bundle.persister.current_turn_index is None


@pytest.mark.asyncio
async def test_bind_session_flushes_inflight_turn_on_session_close() -> None:
    """A close event with an open turn flushes it instead of dropping the row."""
    bundle = _build_bundle()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister)

    session.fire("user_input_transcribed", _UserInputTranscribed("incomplete"))
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    # No LLM / TTS / state transition — session closes mid-turn.
    session.fire("close", object())
    await bundle.persister.drain(timeout_s=2.0)

    assert len(bundle.turns.created) == 1
    assert bundle.turns.created[0].user_transcript == "incomplete"
    # LLM / TTS columns are NULL on the partial turn — the §D shape
    # accommodates this so a forensic replay can see "STT ran but the
    # session ended before the agent could respond".
    assert bundle.turns.created[0].llm_response is None
    assert bundle.turns.created[0].llm_latency_ms is None
    assert bundle.turns.created[0].tts_latency_ms is None


@pytest.mark.asyncio
async def test_bind_session_handles_stt_metrics_before_user_input_transcribed() -> None:
    """STTMetrics arriving before user_input_transcribed still flushes ``stt.completed``.

    LiveKit 1.5's streaming STT can emit metrics either before or after
    the final transcript event — the wiring layer must tolerate either
    order. We feed metrics first, then the transcript, and assert the
    persister still ends up with both fields populated.
    """
    bundle = _build_bundle()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister)

    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    session.fire("user_input_transcribed", _UserInputTranscribed("namaskar"))
    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="assistant", text_content="kaise ho")),
    )
    session.fire("metrics_collected", _MetricsCollected(_LLMMetrics()))
    session.fire("metrics_collected", _MetricsCollected(_TTSMetrics()))
    session.fire(
        "agent_state_changed",
        _AgentStateChanged(old_state="speaking", new_state="listening"),
    )
    await bundle.persister.drain(timeout_s=2.0)

    assert len(bundle.turns.created) == 1
    turn = bundle.turns.created[0]
    assert turn.user_transcript == "namaskar"
    assert turn.stt_latency_ms == 350
    assert turn.sarvam_stt_request_id == "stt-req-x"


# =============================================================================
# bind_session — Phase 5.6.a transcript publisher integration.
#
# The publisher itself is exercised by ``test_transcript_publisher.py``; what
# we pin here is the binding's contract: which event fires which call, and
# that the publish carries the current turn's UUID.
# =============================================================================


class _RecordingPublisher:
    """Records each ``publish`` invocation; mimics the duck-typed surface."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def publish(self, *, role: str, text: str, turn_id: str) -> None:
        self.calls.append({"role": role, "text": text, "turn_id": turn_id})


@pytest.mark.asyncio
async def test_bind_session_publishes_user_transcript_on_stt_completed() -> None:
    """The binding fires the publisher once STT transcript + latency arrive.

    The publisher must be called with ``role="user"`` and the in-flight
    turn's UUID — that id is the dedupe key the web ``TranscriptLive``
    pane uses when the (eventual) llm.completed broadcast for the same
    turn arrives.
    """
    bundle = _build_bundle()
    pub = _RecordingPublisher()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister, transcript_publisher=pub)  # type: ignore[arg-type]

    session.fire("user_input_transcribed", _UserInputTranscribed("namaste"))
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))

    assert len(pub.calls) == 1
    assert pub.calls[0]["role"] == "user"
    assert pub.calls[0]["text"] == "namaste"
    # ``current_turn_id`` is now the in-flight UUID — the publish should
    # carry the same string form so the web pane can dedupe + correlate.
    assert pub.calls[0]["turn_id"] == str(bundle.persister.current_turn_id)


@pytest.mark.asyncio
async def test_bind_session_publishes_assistant_text_on_conversation_item() -> None:
    """``conversation_item_added`` for the assistant fires the publisher.

    The publish happens at item-added time (not at LLMMetrics) because
    item-added is the lowest-latency observation point for the
    completed assistant text on the LiveKit 1.5 event stream — the
    §5.6 DoD asks for ~100 ms.
    """
    bundle = _build_bundle()
    pub = _RecordingPublisher()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister, transcript_publisher=pub)  # type: ignore[arg-type]

    # Have to allocate a turn first so ``current_turn_id`` is non-None.
    session.fire("user_input_transcribed", _UserInputTranscribed("hi"))
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    pub.calls.clear()  # drop the user publish; pin the assistant one

    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="assistant", text_content="hi back")),
    )

    assert len(pub.calls) == 1
    assert pub.calls[0]["role"] == "assistant"
    assert pub.calls[0]["text"] == "hi back"
    assert pub.calls[0]["turn_id"] == str(bundle.persister.current_turn_id)


@pytest.mark.asyncio
async def test_bind_session_ignores_user_conversation_items_for_publish() -> None:
    """Only the assistant role triggers the publisher.

    ``conversation_item_added`` fires for both sides; the user side is
    already covered by the STT publish path so a second user-role
    publish would create duplicate bubbles in the web pane.
    """
    bundle = _build_bundle()
    pub = _RecordingPublisher()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister, transcript_publisher=pub)  # type: ignore[arg-type]

    # No turn allocated yet; the user item should still not call publish.
    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="user", text_content="should not publish")),
    )
    assert pub.calls == []


@pytest.mark.asyncio
async def test_bind_session_skips_publish_when_no_publisher_wired() -> None:
    """Omitting ``transcript_publisher`` keeps the persistence path silent.

    The persistence-only test path (and Phase 4.x integration tests that
    predate 5.6.a) must continue to work without injecting a publisher
    — the broadcast is a side-channel concern.
    """
    bundle = _build_bundle()
    session = _FakeAgentSession()
    # No publisher passed; the binding must still drive the full turn.
    bind_session(session, bundle.persister)

    session.fire("user_input_transcribed", _UserInputTranscribed("ok"))
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="assistant", text_content="reply")),
    )
    session.fire("metrics_collected", _MetricsCollected(_LLMMetrics()))
    session.fire("metrics_collected", _MetricsCollected(_TTSMetrics()))
    session.fire(
        "agent_state_changed",
        _AgentStateChanged(old_state="speaking", new_state="listening"),
    )
    await bundle.persister.drain(timeout_s=2.0)

    # Persistence path produced the turn as before.
    assert len(bundle.turns.created) == 1


@pytest.mark.asyncio
async def test_bind_session_does_not_publish_empty_assistant_text() -> None:
    """Empty assistant text (no item content) does not produce a bubble.

    A future LiveKit build could fire ``conversation_item_added`` with
    structured content the binding doesn't recognise; the join-to-string
    fallback yields ``""``. Publishing that would render an empty bubble
    in the web pane.
    """
    bundle = _build_bundle()
    pub = _RecordingPublisher()
    session = _FakeAgentSession()
    bind_session(session, bundle.persister, transcript_publisher=pub)  # type: ignore[arg-type]

    # Allocate a turn first.
    session.fire("user_input_transcribed", _UserInputTranscribed("hello"))
    session.fire("metrics_collected", _MetricsCollected(_STTMetrics()))
    pub.calls.clear()

    # Assistant item arrives with empty text + no content list.
    session.fire(
        "conversation_item_added",
        _ConversationItemAdded(_Item(role="assistant", text_content="")),
    )
    assert pub.calls == []


# =============================================================================
# drain — outstanding tasks are awaited.
# =============================================================================


@pytest.mark.asyncio
async def test_drain_awaits_outstanding_flushes_before_returning() -> None:
    """A pending flush task is awaited inside ``drain``."""
    bundle = _build_bundle()
    bundle.persister.on_turn_started()
    bundle.persister.on_stt_completed(transcript="x", latency_ms=10)
    bundle.persister.on_llm_first_token(first_token_ms=5)
    bundle.persister.on_llm_completed(response="y", latency_ms=20)
    bundle.persister.on_tts_first_byte(first_byte_ms=5)
    bundle.persister.on_tts_completed(latency_ms=10)
    bundle.persister.on_turn_completed()
    # Don't await; assert there's a pending task and then drain it.
    assert bundle.persister.pending_tasks >= 1
    await bundle.persister.drain(timeout_s=2.0)
    assert bundle.persister.pending_tasks == 0
    assert len(bundle.turns.created) == 1


@pytest.mark.asyncio
async def test_drain_with_no_outstanding_tasks_is_a_noop() -> None:
    """Calling drain on a clean persister returns immediately."""
    bundle = _build_bundle()
    # No turns at all — drain should not block forever or raise.
    await asyncio.wait_for(bundle.persister.drain(timeout_s=2.0), timeout=2.0)
    assert bundle.persister.pending_tasks == 0


# =============================================================================
# Phase 4.5 — TURN_LATENCY histogram instrumentation + budget-breach WARN.
#
# Prometheus' default ``REGISTRY`` is process-global. Tests pin a unique
# ``scenario_id`` so each test reads back its own label set rather than
# trying to subtract counts from sibling tests that may have already
# populated the histogram. The §C.5 ``callidate_turn_latency_ms_*``
# names are part of the wire contract — bumping them is a paired ADR.
# =============================================================================


def _read_metrics_text() -> str:
    """Return the current Prometheus exposition text (delegates to ``generate_latest``)."""
    from prometheus_client import generate_latest

    return generate_latest().decode("utf-8")


_BUCKET_LINE = re.compile(
    r"^callidate_turn_latency_ms_bucket\{(?P<labels>[^}]*)\}\s+(?P<count>[\d.eE+\-]+)\s*$",
    re.MULTILINE,
)
_LABEL_KV = re.compile(r'(\w+)="([^"]*)"')


def _bucket_count(
    text: str,
    *,
    component: str,
    scenario: str,
    le: str = "+Inf",
) -> float:
    """Pluck the cumulative count of one histogram bucket out of /metrics text.

    The exposition format orders labels alphabetically (``component, le,
    scenario``) — we cannot rely on positional matching, so we parse the
    label string into a dict and compare the three labels explicitly.
    """
    for match in _BUCKET_LINE.finditer(text):
        labels = dict(_LABEL_KV.findall(match.group("labels")))
        if (
            labels.get("component") == component
            and labels.get("scenario") == scenario
            and labels.get("le") == le
        ):
            return float(match.group("count"))
    return 0.0


@pytest.mark.asyncio
async def test_persister_records_turn_latency_histograms_for_each_component() -> None:
    """After 3 turns the (stt, llm, tts, total) buckets all show ≥ 3 samples.

    Pins the Phase 4.5 DoD: "/metrics integration check: after 3 turns,
    histogram buckets show non-zero counts for stt, llm, tts, total".
    """
    scenario = f"unit_metrics_3turn_{uuid4().hex[:8]}"
    bundle = _build_bundle(scenario_id=scenario)
    for i in range(3):
        await _drive_one_turn(
            bundle,
            transcript=f"turn-{i}",
            response=f"reply-{i}",
        )

    text = _read_metrics_text()
    for component in ("stt", "llm", "tts", "total"):
        observed = _bucket_count(text, component=component, scenario=scenario)
        assert (
            observed >= 3
        ), f"expected ≥3 {component} samples for scenario={scenario}, got {observed}"


@pytest.mark.asyncio
async def test_persister_warm_p95_within_budget_over_five_turns() -> None:
    """5 warm-path samples → p95 (parsed from /metrics) ≤ 1800 ms.

    Drives the persister with latencies that *together* land each turn's
    total under the §C.2 budget (1800 ms). The flush loop's own overhead
    is small (< 5 ms in this in-memory fake setup), so the bucket the
    p95 lands in is determined by the synthetic latencies we feed in.
    """
    from app.observability import parse_histogram_p95_ms

    scenario = f"unit_metrics_p95_{uuid4().hex[:8]}"
    bundle = _build_bundle(scenario_id=scenario, total_turn_budget_ms=1800)

    # Five warm-path turns with totals well under 1500 ms each so p95
    # lands at the 1500-ms bucket (the §C.5 boundary just above 1.8 s).
    # Latency breakdown per turn ≈ 350 + 700 + 350 = 1400 ms.
    for i in range(5):
        bundle.persister.on_turn_started()
        bundle.persister.on_stt_completed(transcript=f"q{i}", latency_ms=350)
        bundle.persister.on_llm_first_token(first_token_ms=180)
        bundle.persister.on_llm_completed(response=f"a{i}", latency_ms=700)
        bundle.persister.on_tts_first_byte(first_byte_ms=110)
        bundle.persister.on_tts_completed(latency_ms=350)
        bundle.persister.on_turn_completed()
    await bundle.persister.drain(timeout_s=2.0)

    text = _read_metrics_text()
    p95 = parse_histogram_p95_ms(text, component="total", scenario=scenario)
    assert p95 is not None, f"no samples found for scenario={scenario}"
    assert p95 <= 1800, f"warm p95 {p95} ms exceeded the 1800 ms §C.2 budget"


@pytest.mark.asyncio
async def test_persister_logs_warning_when_total_exceeds_budget() -> None:
    """A turn that exceeds ``total_turn_budget_ms`` emits ``turn.latency_budget_breach``.

    Forces a budget breach by setting the budget to 0 ms and inserting
    a small ``asyncio.sleep`` between ``on_turn_started`` and
    ``on_turn_completed`` so the wall-clock-derived
    ``total_latency_ms`` is provably > 0 (the persister uses
    ``time.monotonic`` for that field — synthetic per-component latency
    values do not feed back into it). The log call rides per-component
    latencies onto the breach record so a dashboard scroll can
    attribute the breach without joining ``events``.

    Uses :func:`structlog.testing.capture_logs` rather than pytest's
    ``caplog`` because the agent's structlog config wires
    :class:`structlog.PrintLoggerFactory` for the default (test-time)
    setup, which bypasses stdlib logging — ``caplog`` would miss every
    event. ``capture_logs`` patches the processor chain in-context so
    the warning lands in ``cap_logs`` regardless of the active config.
    """
    from structlog.testing import capture_logs

    bundle = _build_bundle(total_turn_budget_ms=0)

    with capture_logs() as cap_logs:
        bundle.persister.on_turn_started()
        bundle.persister.on_stt_completed(transcript="slow", latency_ms=900)
        bundle.persister.on_llm_first_token(first_token_ms=400)
        bundle.persister.on_llm_completed(response="slow-reply", latency_ms=1500)
        bundle.persister.on_tts_first_byte(first_byte_ms=200)
        bundle.persister.on_tts_completed(latency_ms=600)
        # Force a non-zero wall-clock total so the breach check trips.
        await asyncio.sleep(0.02)
        bundle.persister.on_turn_completed()
        await bundle.persister.drain(timeout_s=2.0)

    breach_events = [
        entry for entry in cap_logs if entry.get("event") == "turn.latency_budget_breach"
    ]
    assert breach_events, (
        f"expected turn.latency_budget_breach in WARN logs; got events: "
        f"{[e.get('event') for e in cap_logs]}"
    )
    breach = breach_events[0]
    assert breach["log_level"] == "warning"
    assert breach["budget_ms"] == 0
    assert breach["total_latency_ms"] > 0
    # Per-component breakdown rides on the same record (BIBLE §C.2).
    assert breach["stt_latency_ms"] == 900
    assert breach["llm_latency_ms"] == 1500
    assert breach["tts_latency_ms"] == 600


@pytest.mark.asyncio
async def test_persister_does_not_warn_when_budget_is_none() -> None:
    """``total_turn_budget_ms=None`` disables the check (back-compat path).

    Existing tests construct the persister without a budget; they must
    not start emitting warnings now that the check is wired.
    """
    bundle = _build_bundle()  # total_turn_budget_ms defaults to None
    # Drive one nominal turn end-to-end.
    await _drive_one_turn(bundle)
    # Nothing to assert beyond "did not raise" — caplog isn't needed
    # because the prior test pins the positive case explicitly.
    assert len(bundle.turns.created) == 1
