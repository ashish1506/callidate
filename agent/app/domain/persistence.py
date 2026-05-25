"""Per-turn persistence orchestrator — Stage 4.4 (BIBLE §D, §C.5, §C.6).

The :class:`TurnPersister` owns the per-turn write path: it stitches the
five sub-events emitted by the voice pipeline (``stt.started``,
``stt.completed``, ``llm.first_token``, ``llm.completed``, ``tts.first_byte``,
``tts.completed``, ``turn.completed``) onto a single ``turns`` row + a
``model_runs`` row + 5–7 ``events`` rows + two MinIO uploads (``user.wav``
+ ``assistant.wav``). The orchestrator deliberately holds the lifecycle
hooks the BIBLE §C.5 event taxonomy already names, rather than coupling
itself to LiveKit's wire events — the LiveKit wiring lives in
:func:`bind_session` so swapping the runtime (or driving the persister
directly from a test) is a one-file diff.

Why a single class. The five sub-events build up a single in-flight row;
representing that as a stateful object with a small surface area
(``on_*``, ``attach_*``, ``on_turn_completed``) keeps the call sites
inside ``app.main`` legible and the unit tests boring. The internal
``_TurnInFlight`` dataclass collects the partial state; ``on_turn_completed``
flushes it via :meth:`_flush` and never raises into the caller — every
async failure is caught and routed at the call site
(``asyncio.create_task`` + done-callback). Phase 4.6 lands the dead-letter
producer; today the catch logs and best-efforts a ``failed_turns`` insert
so the manual-smoke test does not leak unobserved task exceptions.

Why fire-and-forget. The DoD requires ``< 1.8 s`` warm p95 per turn
(BIBLE §C.5); a synchronous flush on ``turn.completed`` would block the
session loop on the MinIO PUT (10 s ceiling) and the DB INSERT. We
schedule the flush as an ``asyncio.create_task`` so the next user turn
can start while the previous turn's audio + rows go to disk; a done
callback logs success/failure so a regression that breaks the write path
surfaces in dashboards rather than silently swallowing turns.

Citations:
    * BIBLE §D     — schema (``turns``, ``model_runs``, ``events`` columns).
    * BIBLE §C.5   — event-type taxonomy (``stt.started`` … ``turn.completed``).
    * BIBLE §C.6   — data discipline (transactional inserts, soft-delete, PII).
    * BIBLE §C.2   — failure-mode dispatch (dead-letter on persist failure).
    * PROMPTS §4.4 — task spec (MinIO key shape, in-line model_runs insert).
"""

from __future__ import annotations

import asyncio
import struct
import threading
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import structlog

from app.domain.models import (
    DEFAULT_TENANT_ID,
    Event,
    FailedTurn,
    ModelRun,
    Turn,
)
from app.observability import (
    FAILED_TURNS,
    end_turn_span,
    observe_turn_latency,
    record_child_span,
    start_turn_span,
)
from app.services.sarvam_cost import estimate_costs

if TYPE_CHECKING:
    from opentelemetry.trace import Span

    from app.repositories.base import (
        EventsRepo,
        FailedTurnsRepo,
        ModelRunsRepo,
        TurnsRepo,
    )
    from app.repositories.pg import PgPool
    from app.services.storage import StorageService
    from app.services.transcript_publisher import (
        TranscriptPublisher,
        TranscriptRole,
    )

__all__ = [
    "AudioBuffer",
    "PerTurnAudioCapture",
    "SessionBinder",
    "SessionBinding",
    "TurnPersister",
    "bind_session",
    "frames_duration_sec",
    "frames_to_wav",
]


_log = structlog.get_logger("app.domain.persistence")


# BIBLE §C.1 caps log-line field bodies at 512 chars; we cap at 500 and
# tack on a ``<truncated:len=N>`` marker so the original length stays
# observable when a single utterance overflows.
_LOG_PREVIEW_LIMIT = 500


def _preview(text: str | None, limit: int = _LOG_PREVIEW_LIMIT) -> str | None:
    """Truncate ``text`` for log emission while staying under §C.1's 512 cap.

    ``None`` round-trips as ``None`` so log lines reading "no value" are
    distinguishable from "empty string". Longer-than-limit text is
    suffixed with ``<truncated:len=N>`` so the dashboard / grep flow
    can see the original size without paging the full body.
    """
    if text is None:
        return None
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…<truncated:len={len(text)}>"


# BIBLE §D.6 — canonical event types this persister emits. Holding them
# as module-level constants makes a future event-type rename a single-file
# diff and lets the unit test pin "exactly these 7 types per turn" without
# duplicating the string literals.
_EVENT_STT_STARTED = "stt.started"
_EVENT_STT_COMPLETED = "stt.completed"
_EVENT_LLM_FIRST_TOKEN = "llm.first_token"
_EVENT_LLM_COMPLETED = "llm.completed"
_EVENT_TTS_FIRST_BYTE = "tts.first_byte"
_EVENT_TTS_COMPLETED = "tts.completed"
_EVENT_TURN_COMPLETED = "turn.completed"

# Default MinIO content-type for audio uploads when the caller did not
# supply one. WAV (PCM in RIFF) is what :func:`frames_to_wav` produces and
# what Sarvam returns for TTS by default (BIBLE §L); the helper below maps
# this back to a file extension so the §D.4 ``user_audio_url`` /
# ``tts_audio_url`` columns end with the right suffix.
_DEFAULT_AUDIO_CONTENT_TYPE = "audio/wav"

# Content-type → file extension. The §D ``user_audio_url`` column stores
# the *MinIO key* (not a signed URL — the bucket is private and admin
# routes mint signed URLs at read time, BIBLE §C.4), so the extension is
# purely cosmetic; matching the codec keeps `mc ls` output readable.
_EXT_FOR_CONTENT_TYPE: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/pcm": "pcm",
}


# =============================================================================
# Audio buffer — minimal value-type the persister consumes.
# =============================================================================


@dataclass(frozen=True, slots=True)
class AudioBuffer:
    """One audio blob queued for upload — raw bytes + MIME content-type.

    Kept as a value class (not a tuple) so the call sites are
    self-documenting and a future evolution (e.g. tagging the buffer with
    a duration so dashboards can plot per-turn audio length) is additive.

    ``duration_sec`` is set by :class:`PerTurnAudioCapture` (which knows
    the per-frame sample rate × frame count) and consumed by the cost
    estimator in :func:`TurnPersister._flush`. Callers that construct
    an ``AudioBuffer`` directly from raw bytes (e.g. unit tests) may
    leave it ``None`` — the §D.4 cost column then stays NULL.
    """

    data: bytes
    content_type: str = _DEFAULT_AUDIO_CONTENT_TYPE
    duration_sec: float | None = None


# =============================================================================
# In-flight turn — mutable scratch space the persister populates as the
# five sub-events arrive.
# =============================================================================


@dataclass(slots=True)
class _TurnInFlight:
    """Per-turn accumulator the persister flushes on ``turn.completed``.

    Mutable on purpose — the same object is updated by each ``on_*`` hook
    and then flushed atomically. Defaults are set so a turn that's missing
    an upstream signal (e.g. STT timed out so ``user_transcript`` stays
    ``None``) still inserts a meaningful row.
    """

    turn_id: UUID
    turn_index: int
    started_monotonic: float
    user_transcript: str | None = None
    stt_latency_ms: int | None = None
    sarvam_stt_request_id: str | None = None
    llm_response: str | None = None
    llm_latency_ms: int | None = None
    llm_first_token_ms: int | None = None
    llm_request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    model_revision: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    tts_latency_ms: int | None = None
    tts_first_byte_ms: int | None = None
    sarvam_tts_request_id: str | None = None
    user_audio: AudioBuffer | None = None
    assistant_audio: AudioBuffer | None = None
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


# =============================================================================
# Public surface.
# =============================================================================


class TurnPersister:
    """Stitch per-turn sub-events into ``turns`` + ``model_runs`` + ``events``.

    Lifecycle (one method per BIBLE §C.5 event, in arrival order):

      * :meth:`on_turn_started` — allocates a new ``turn_index`` and
        ``turn_id``; emits ``stt.started`` into the per-turn event buffer.
      * :meth:`on_stt_completed` — captures ``user_transcript``,
        ``stt_latency_ms``, ``sarvam_stt_request_id``; emits ``stt.completed``.
      * :meth:`on_llm_first_token` — records the §C.5 first-token marker
        and emits ``llm.first_token``.
      * :meth:`on_llm_completed` — captures the assistant text, latency,
        token counts, and model revision; emits ``llm.completed``.
      * :meth:`on_tts_first_byte` — records first audio byte; emits
        ``tts.first_byte``.
      * :meth:`on_tts_completed` — captures TTS latency + request id;
        emits ``tts.completed``.
      * :meth:`attach_user_audio` / :meth:`attach_assistant_audio` —
        attach captured audio blobs (set by :class:`PerTurnAudioCapture`
        or by tests). Audio is optional; missing buffers leave the §D
        ``*_audio_url`` columns NULL.
      * :meth:`on_turn_completed` — fire-and-forget flush: uploads audio,
        inserts ``turns`` + ``model_runs`` transactionally, appends all
        events. Failures route to the dead-letter producer (Phase 4.6).

    The persister never raises into the caller. Persistence happens off
    the session loop via ``asyncio.create_task``; the done-callback logs
    success or routes the failure to :meth:`_dead_letter`. Tests that
    want to await flushes synchronously use :meth:`drain`.
    """

    def __init__(
        self,
        *,
        pool: PgPool,
        turns: TurnsRepo,
        events: EventsRepo,
        model_runs: ModelRunsRepo,
        failed_turns: FailedTurnsRepo,
        storage: StorageService,
        conversation_id: UUID,
        prompt_hash: str,
        model_name: str,
        tester_name: str,
        scenario_id: str,
        tenant_id: UUID = DEFAULT_TENANT_ID,
        temperature: float | None = None,
        top_p: float | None = None,
        total_turn_budget_ms: int | None = None,
        stt_rate_inr_per_min: float = 0.0,
        tts_rate_inr_per_1k_chars: float = 0.0,
    ) -> None:
        # Repository handles — all asyncpg-backed, see app.repositories.*.
        # The pool is held separately so the §C.6 transactional INSERT
        # (turns + model_runs in one BEGIN/COMMIT) can route via
        # ``pool.transaction()`` rather than each repo opening its own.
        self._pool = pool
        self._turns = turns
        self._events = events
        self._model_runs = model_runs
        self._failed_turns = failed_turns
        self._storage = storage

        # Per-session immutable context — captured once at construction
        # so the per-turn flush path doesn't have to thread these through
        # every call site.
        self._conversation_id = conversation_id
        self._prompt_hash = prompt_hash
        self._model_name = model_name
        self._tester_name = tester_name
        self._scenario_id = scenario_id
        self._tenant_id = tenant_id
        # Convert floats to Decimal at the boundary so the asyncpg call
        # always receives the §D ``NUMERIC(4,3)`` shape; the §D defaults
        # are stored under ``model_runs`` whether or not the wrapper
        # passes a per-turn override.
        self._temperature: Decimal | None = (
            Decimal(str(temperature)) if temperature is not None else None
        )
        self._top_p: Decimal | None = Decimal(str(top_p)) if top_p is not None else None
        # ``total_turn_budget_ms`` is the §C.2 warm-path p95 budget the
        # flush path compares against. ``None`` disables the check so
        # tests that don't care about budget enforcement (e.g. the
        # in-memory unit suite) get the same row-count behaviour as
        # before this stage landed.
        self._total_turn_budget_ms = total_turn_budget_ms
        # Sarvam cost-estimate rates (BIBLE §D.4 — turns.sarvam_*_cost_inr).
        # Defaults are 0.0 so a test or unwired call site gets ``₹0`` (not
        # ``None``) when audio / chars were measured — the §D.4 NULL/0
        # distinction is preserved at the column level by the flush logic.
        self._stt_rate_inr_per_min = stt_rate_inr_per_min
        self._tts_rate_inr_per_1k_chars = tts_rate_inr_per_1k_chars

        # In-flight turn — populated by ``on_turn_started`` and consumed
        # by ``on_turn_completed``. ``None`` between turns; a defensive
        # pre-flush in ``on_turn_started`` covers the (impossible-by-
        # contract) case where two ``turn.started`` arrive back-to-back.
        self._current: _TurnInFlight | None = None
        # Monotonic counter; the §D ``UNIQUE(conversation_id, turn_index)``
        # constraint will catch duplicate indices if anything ever races
        # this counter against itself.
        self._next_index = 0
        # Track outstanding flush tasks so :meth:`drain` can await them
        # at session close. ``WeakSet`` would be ideal but the GC timing
        # is too loose for the drain semantics we want — a plain set with
        # discard-on-done-callback is deterministic.
        self._tasks: set[asyncio.Task[None]] = set()
        self._log = _log.bind(
            conversation_id=str(conversation_id),
            scenario_id=scenario_id,
        )

    # -------------------------------------------------------------------------
    # Read-only accessors — used by ``bind_session`` and tests.
    # -------------------------------------------------------------------------

    @property
    def conversation_id(self) -> UUID:
        """The conversation this persister is bound to."""
        return self._conversation_id

    @property
    def scenario_id(self) -> str:
        """The scenario id pinned at persister construction.

        Exposed read-only so :class:`SessionBinding` can stamp the value
        onto its per-turn OTel root span without reaching into the private
        ``_scenario_id`` slot. The persister owns the canonical value
        because it also threads it into the Prometheus latency labels
        (``observe_turn_latency``) and the dead-letter payload — keeping
        one source of truth means a future tenancy change ripples through
        one property, not a dozen call sites.
        """
        return self._scenario_id

    @property
    def current_turn_index(self) -> int | None:
        """The in-flight turn's index, or ``None`` between turns."""
        return self._current.turn_index if self._current is not None else None

    @property
    def current_turn_id(self) -> UUID | None:
        """The in-flight turn's UUID, or ``None`` between turns.

        Used by :class:`SessionBinding` to stamp ``turn_id`` onto the
        live-transcript data-channel payloads (Phase 5.6.a). The id is
        the same UUID the §D ``turns`` row will eventually carry, so the
        web client's rolling-window dedupe key matches what the admin
        UI (Phase 6) will show on the persisted detail view.
        """
        return self._current.turn_id if self._current is not None else None

    @property
    def current_turn_elapsed_ms(self) -> int | None:
        """Milliseconds since ``on_turn_started`` for the in-flight turn.

        ``None`` between turns. Used by :class:`SessionBinding` so every
        event-hop log carries a relative timestamp — letting a single
        grep across one turn show the wall-clock waterfall (STT done at
        +1.2s, LLM first token at +2.1s, …) without joining log ts.
        """
        if self._current is None:
            return None
        return int((time.monotonic() - self._current.started_monotonic) * 1000)

    @property
    def pending_tasks(self) -> int:
        """Outstanding fire-and-forget flush tasks (used by tests)."""
        return len(self._tasks)

    # -------------------------------------------------------------------------
    # Lifecycle hooks — one per BIBLE §C.5 sub-event, in arrival order.
    # -------------------------------------------------------------------------

    def on_turn_started(self) -> None:
        """Allocate a fresh ``turn_index`` + ``turn_id`` and queue ``stt.started``.

        A prior in-flight turn (defensive: should not happen — the
        runtime emits ``turn.completed`` between turns) is flushed
        before the new one is allocated, so the queue never silently
        drops a turn's worth of state.
        """
        if self._current is not None:
            # Defensive — if the runtime ever fires two ``turn.started``
            # back-to-back, flush the older one rather than silently
            # overwriting it. Logged so the regression is observable.
            self._log.warning(
                "persistence.turn.unflushed_prior",
                stale_turn_index=self._current.turn_index,
            )
            prior = self._current
            self._current = None
            self._spawn(self._flush(prior))

        idx = self._next_index
        self._next_index += 1
        self._current = _TurnInFlight(
            turn_id=uuid4(),
            turn_index=idx,
            started_monotonic=time.monotonic(),
            temperature=float(self._temperature) if self._temperature is not None else None,
            top_p=float(self._top_p) if self._top_p is not None else None,
        )
        self._log.info(
            "persister.turn.started",
            turn_index=idx,
            turn_id=str(self._current.turn_id),
        )
        self._current.events.append(
            (
                _EVENT_STT_STARTED,
                {"turn_index": idx},
            ),
        )

    def on_stt_completed(
        self,
        *,
        transcript: str,
        latency_ms: int,
        request_id: str | None = None,
    ) -> None:
        """Store STT outputs onto the in-flight turn; queue ``stt.completed``.

        ``request_id`` is optional because the LiveKit streaming STT does
        not always surface Sarvam's per-utterance id (BIBLE §H.1 — the
        cassette-backed contract test asserts it on the REST path; the
        streaming path may omit it on partial-completed scenarios). The
        §D column is nullable on purpose.
        """
        if self._current is None:
            self._log.warning("persistence.stt.no_turn", hook="stt_completed")
            return
        self._current.user_transcript = transcript
        self._current.stt_latency_ms = latency_ms
        self._current.sarvam_stt_request_id = request_id
        observe_turn_latency("stt", self._scenario_id, latency_ms)
        self._log.info(
            "persister.stt.completed",
            turn_index=self._current.turn_index,
            transcript_chars=len(transcript),
            transcript=_preview(transcript),
            stt_latency_ms=latency_ms,
            sarvam_stt_request_id=request_id,
            elapsed_ms_in_turn=int(
                (time.monotonic() - self._current.started_monotonic) * 1000,
            ),
        )
        self._current.events.append(
            (
                _EVENT_STT_COMPLETED,
                {
                    "stt_latency_ms": latency_ms,
                    "sarvam_stt_request_id": request_id,
                    "transcript_chars": len(transcript),
                },
            ),
        )

    def on_llm_first_token(
        self,
        *,
        first_token_ms: int,
        request_id: str | None = None,
    ) -> None:
        """Queue ``llm.first_token`` with the §C.5 first-token marker."""
        if self._current is None:
            self._log.warning("persistence.llm.no_turn", hook="llm_first_token")
            return
        self._current.llm_first_token_ms = first_token_ms
        if request_id and not self._current.llm_request_id:
            self._current.llm_request_id = request_id
        self._log.info(
            "persister.llm.first_token",
            turn_index=self._current.turn_index,
            first_token_ms=first_token_ms,
            request_id=request_id,
            elapsed_ms_in_turn=int(
                (time.monotonic() - self._current.started_monotonic) * 1000,
            ),
        )
        self._current.events.append(
            (
                _EVENT_LLM_FIRST_TOKEN,
                {
                    "first_token_ms": first_token_ms,
                    "request_id": request_id,
                },
            ),
        )

    def on_llm_completed(
        self,
        *,
        response: str,
        latency_ms: int,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        model_revision: str | None = None,
        request_id: str | None = None,
    ) -> None:
        """Store LLM outputs onto the in-flight turn; queue ``llm.completed``.

        ``response`` is the concatenated assistant text — the persister
        does not stream; the LiveKit pipeline already buffers per-chunk
        deltas and only fires ``llm.completed`` once the response is
        fully generated. ``input_tokens`` / ``output_tokens`` /
        ``model_revision`` are persisted on the ``model_runs`` row
        (BIBLE §D.7) so per-prompt analytics survive a schema-wide
        truncate of ``turns``.
        """
        if self._current is None:
            self._log.warning("persistence.llm.no_turn", hook="llm_completed")
            return
        # ``conversation_item_added`` may have already populated the
        # response (LiveKit fires the chat-context event before the
        # metrics event in some runtime paths). Honour whichever arrived
        # first — they're the same text under normal flow.
        if not self._current.llm_response:
            self._current.llm_response = response
        self._current.llm_latency_ms = latency_ms
        if input_tokens is not None:
            self._current.input_tokens = input_tokens
        if output_tokens is not None:
            self._current.output_tokens = output_tokens
        if model_revision and not self._current.model_revision:
            self._current.model_revision = model_revision
        if request_id and not self._current.llm_request_id:
            self._current.llm_request_id = request_id
        observe_turn_latency("llm", self._scenario_id, latency_ms)
        self._log.info(
            "persister.llm.completed",
            turn_index=self._current.turn_index,
            llm_latency_ms=latency_ms,
            output_chars=len(response),
            response=_preview(response),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id,
            elapsed_ms_in_turn=int(
                (time.monotonic() - self._current.started_monotonic) * 1000,
            ),
        )
        self._current.events.append(
            (
                _EVENT_LLM_COMPLETED,
                {
                    "llm_latency_ms": latency_ms,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "model_revision": model_revision,
                    "request_id": request_id,
                    "output_chars": len(response),
                },
            ),
        )

    def on_tts_first_byte(
        self,
        *,
        first_byte_ms: int,
        request_id: str | None = None,
    ) -> None:
        """Queue ``tts.first_byte`` with the §C.5 first-audio-byte marker."""
        if self._current is None:
            self._log.warning("persistence.tts.no_turn", hook="tts_first_byte")
            return
        self._current.tts_first_byte_ms = first_byte_ms
        if request_id and not self._current.sarvam_tts_request_id:
            self._current.sarvam_tts_request_id = request_id
        self._log.info(
            "persister.tts.first_byte",
            turn_index=self._current.turn_index,
            first_byte_ms=first_byte_ms,
            request_id=request_id,
            elapsed_ms_in_turn=int(
                (time.monotonic() - self._current.started_monotonic) * 1000,
            ),
        )
        self._current.events.append(
            (
                _EVENT_TTS_FIRST_BYTE,
                {
                    "first_byte_ms": first_byte_ms,
                    "request_id": request_id,
                },
            ),
        )

    def on_tts_completed(
        self,
        *,
        latency_ms: int,
        request_id: str | None = None,
    ) -> None:
        """Store TTS latency + request id; queue ``tts.completed``."""
        if self._current is None:
            self._log.warning("persistence.tts.no_turn", hook="tts_completed")
            return
        self._current.tts_latency_ms = latency_ms
        if request_id and not self._current.sarvam_tts_request_id:
            self._current.sarvam_tts_request_id = request_id
        observe_turn_latency("tts", self._scenario_id, latency_ms)
        self._log.info(
            "persister.tts.completed",
            turn_index=self._current.turn_index,
            tts_latency_ms=latency_ms,
            request_id=request_id,
            elapsed_ms_in_turn=int(
                (time.monotonic() - self._current.started_monotonic) * 1000,
            ),
        )
        self._current.events.append(
            (
                _EVENT_TTS_COMPLETED,
                {
                    "tts_latency_ms": latency_ms,
                    "sarvam_tts_request_id": request_id,
                },
            ),
        )

    def set_llm_response(self, response: str) -> None:
        """Late-set the LLM response (from ``conversation_item_added``).

        LiveKit 1.5 emits ``conversation_item_added`` for the assistant
        message before ``metrics_collected(LLMMetrics)``; the metrics
        event carries the latency but no text. The wiring layer calls
        this when it sees the assistant item so the persister has the
        text ready when the metrics event lands.
        """
        if self._current is None or self._current.llm_response:
            return
        self._current.llm_response = response

    def attach_user_audio(self, buffer: AudioBuffer) -> None:
        """Attach the captured user-audio buffer to the in-flight turn."""
        if self._current is None:
            self._log.warning("persistence.audio.no_turn", side="user")
            return
        self._current.user_audio = buffer

    def attach_assistant_audio(self, buffer: AudioBuffer) -> None:
        """Attach the captured TTS-audio buffer to the in-flight turn."""
        if self._current is None:
            self._log.warning("persistence.audio.no_turn", side="assistant")
            return
        self._current.assistant_audio = buffer

    def on_turn_completed(self) -> None:
        """Hand the in-flight turn off to a background flush task.

        Returns immediately. The flush task uploads audio, writes the
        ``turns`` + ``model_runs`` rows transactionally, and appends the
        per-turn events. Failures are caught and routed to the
        dead-letter producer; the next turn can start without waiting
        for the previous one's I/O.
        """
        if self._current is None:
            self._log.warning("persistence.turn.completed_without_start")
            return
        finished = self._current
        total_ms = int((time.monotonic() - finished.started_monotonic) * 1000)
        # One-line per-turn waterfall summary — every component latency and
        # both texts side by side, so grepping ``event=persister.turn.summary``
        # gives a complete view of what happened in the turn without joining
        # individual hop events. Texts are §C.1-truncated; bodies always
        # under 512 chars on the wire.
        self._log.info(
            "persister.turn.summary",
            turn_index=finished.turn_index,
            turn_id=str(finished.turn_id),
            total_ms=total_ms,
            stt_latency_ms=finished.stt_latency_ms,
            llm_first_token_ms=finished.llm_first_token_ms,
            llm_total_ms=finished.llm_latency_ms,
            tts_first_byte_ms=finished.tts_first_byte_ms,
            tts_total_ms=finished.tts_latency_ms,
            user_transcript_chars=(
                len(finished.user_transcript) if finished.user_transcript else 0
            ),
            user_transcript=_preview(finished.user_transcript),
            llm_response_chars=(len(finished.llm_response) if finished.llm_response else 0),
            llm_response=_preview(finished.llm_response),
            sarvam_stt_request_id=finished.sarvam_stt_request_id,
            sarvam_tts_request_id=finished.sarvam_tts_request_id,
            input_tokens=finished.input_tokens,
            output_tokens=finished.output_tokens,
            has_user_audio=finished.user_audio is not None,
            has_assistant_audio=finished.assistant_audio is not None,
        )
        self._current = None
        self._spawn(self._flush(finished))

    async def drain(self, *, timeout_s: float | None = 5.0) -> None:
        """Await all outstanding flush tasks.

        Called from the LiveKit job's shutdown callback so a clean
        session end does not leave half-flushed turns in flight. Tests
        also use this to assert state after a deterministic number of
        ``on_turn_completed`` calls.

        ``timeout_s=None`` waits indefinitely (test path); the default
        5 s mirrors the session-shutdown budget so a stuck flush does
        not block LiveKit's job teardown.
        """
        if not self._tasks:
            return
        gather = asyncio.gather(*list(self._tasks), return_exceptions=True)
        try:
            if timeout_s is None:
                await gather
            else:
                async with asyncio.timeout(timeout_s):
                    await gather
        except TimeoutError:
            self._log.warning(
                "persistence.drain.timeout",
                outstanding=len(self._tasks),
                timeout_s=timeout_s,
            )

    # -------------------------------------------------------------------------
    # Internals — flush, upload, dead-letter.
    # -------------------------------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Schedule a flush coroutine and track it for ``drain()``."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_flush_done)

    def _on_flush_done(self, task: asyncio.Task[None]) -> None:
        """Discard the task from the tracking set and log failures.

        Done-callbacks run synchronously on the event loop. We must
        retrieve the exception (if any) here or Python warns with
        "Task exception was never retrieved" the first time a flush
        raises — and the dashboards lose the signal.
        """
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # The flush body already routed the failure to the dead-letter
            # producer; this is the trailing log so a regression that
            # raises *out of* the routing path still surfaces.
            self._log.warning(
                "persistence.flush.callback_unhandled",
                error_class=type(exc).__name__,
                error=str(exc)[:512],
            )

    async def _flush(self, t: _TurnInFlight) -> None:
        """Upload audio + insert rows + emit events for one completed turn.

        Failures route to :meth:`_dead_letter`. The function never
        re-raises into the task's exception so the done-callback above
        sees ``task.exception() is None`` on the happy and on the
        dead-letter-recovered paths — we want the warning log to fire
        only when *neither* succeeded.
        """
        total_latency_ms = int((time.monotonic() - t.started_monotonic) * 1000)
        # Observe + budget-check BEFORE the I/O hops below so dashboards
        # see the user-perceived turn latency even when the flush itself
        # later fails out into the dead-letter path. The §C.5 ``total``
        # bucket is the user-facing budget (BIBLE §I Risk 4), not the
        # "persist took N ms" book-keeping number.
        observe_turn_latency("total", self._scenario_id, total_latency_ms)
        self._check_latency_budget(t, total_latency_ms)
        try:
            user_url, tts_url = await self._upload_audio(t)
        except Exception as exc:  # noqa: BLE001 — routed to typed dead-letter
            await self._dead_letter(t, stage="storage", exc=exc)
            return

        try:
            turn_row, model_run_row = await self._write_rows(
                t,
                user_url,
                tts_url,
                total_latency_ms,
            )
        except Exception as exc:  # noqa: BLE001 — routed to typed dead-letter
            await self._dead_letter(t, stage="persist", exc=exc)
            return

        # Events are append-only and live outside the (turns + model_runs)
        # transaction — a row write that fails after the events would
        # leave a forensic trail orphan, which is worse than the alternative
        # of a successful turn write with no events. The §C.5 event stream
        # is best-effort by design.
        t.events.append(
            (
                _EVENT_TURN_COMPLETED,
                {
                    "turn_index": t.turn_index,
                    "total_latency_ms": total_latency_ms,
                    "stt_latency_ms": t.stt_latency_ms,
                    "llm_latency_ms": t.llm_latency_ms,
                    "tts_latency_ms": t.tts_latency_ms,
                },
            ),
        )
        await self._emit_events(t, turn_row.id)

        self._log.info(
            "persistence.turn.flushed",
            turn_id=str(turn_row.id),
            turn_index=t.turn_index,
            total_latency_ms=total_latency_ms,
            events_emitted=len(t.events),
            user_audio_url=user_url,
            tts_audio_url=tts_url,
            model_run_id=str(model_run_row.id),
        )

    def _check_latency_budget(self, t: _TurnInFlight, total_latency_ms: int) -> None:
        """Log ``turn.latency_budget_breach`` if ``total > budget`` (BIBLE §C.2).

        Per-component breakdown rides on the log line so a dashboard
        scroll can attribute the breach to STT / LLM / TTS without
        cross-referencing the events table. ``None`` budget (the
        constructor default) disables the check — kept tolerant so a
        test that wants to exercise the row-write path without setting
        a budget doesn't have to teach itself the §C.2 number.
        """
        budget = self._total_turn_budget_ms
        if budget is None or total_latency_ms <= budget:
            return
        self._log.warning(
            "turn.latency_budget_breach",
            turn_index=t.turn_index,
            scenario_id=self._scenario_id,
            total_latency_ms=total_latency_ms,
            budget_ms=budget,
            stt_latency_ms=t.stt_latency_ms,
            llm_latency_ms=t.llm_latency_ms,
            tts_latency_ms=t.tts_latency_ms,
            llm_first_token_ms=t.llm_first_token_ms,
            tts_first_byte_ms=t.tts_first_byte_ms,
        )

    async def _upload_audio(
        self,
        t: _TurnInFlight,
    ) -> tuple[str | None, str | None]:
        """Upload user + assistant audio under the §4.4-prescribed key shape.

        Key layout (PROMPTS §4.4):

            audio/{conv_id}/{turn_index}/user.{ext}
            audio/{conv_id}/{turn_index}/assistant.{ext}

        ``ext`` is derived from the buffer's MIME type so a future codec
        swap (e.g. opus → mp3 on the TTS side) lands the right suffix
        without a call-site change. Missing buffers (the persister was
        driven from a unit test, or the audio tap was not wired)
        return ``None`` so the §D columns stay nullable.
        """
        user_url = await self._put_audio(t, t.user_audio, side="user")
        assistant_url = await self._put_audio(t, t.assistant_audio, side="assistant")
        return user_url, assistant_url

    async def _put_audio(
        self,
        t: _TurnInFlight,
        buffer: AudioBuffer | None,
        *,
        side: str,
    ) -> str | None:
        """Upload one side of the turn's audio; return the MinIO key (or None)."""
        if buffer is None or not buffer.data:
            return None
        ext = _EXT_FOR_CONTENT_TYPE.get(buffer.content_type, "bin")
        key = f"audio/{self._conversation_id}/{t.turn_index}/{side}.{ext}"
        # ``put_audio`` already wraps timeouts + retries + CB + typed error;
        # we forward the §C.4 forensic trio so an audit-log → MinIO join
        # is a string-equal lookup on ``request-id``.
        await self._storage.put_audio(
            key,
            buffer.data,
            content_type=buffer.content_type,
            tester_name=self._tester_name,
            request_id=str(t.turn_id),
            scenario_id=self._scenario_id,
        )
        return key

    async def _write_rows(
        self,
        t: _TurnInFlight,
        user_audio_url: str | None,
        tts_audio_url: str | None,
        total_latency_ms: int,
    ) -> tuple[Turn, ModelRun]:
        """INSERT ``turns`` + ``model_runs`` inside a single transaction.

        ``pool.transaction()`` yields one asyncpg connection that we
        thread into both repos via their ``conn=`` kwarg (Stage 4.4
        repo extension). Both INSERTs therefore share one BEGIN/COMMIT
        envelope — a failure on either rolls back the other, which is
        the §C.6 atomicity contract.

        Using the repos here (rather than raw SQL) keeps the §C.4 SQL
        grep gate honest — all §D writes still go through the
        repository layer.
        """
        # Sarvam cost-estimate (BIBLE §D.4 — turns.sarvam_*_cost_inr).
        # Inputs are NULL when the corresponding leg never produced a
        # measurable quantity: ``stt_audio_sec`` is NULL when no audio
        # was captured (or the buffer carried no duration metadata —
        # e.g. unit-test raw bytes); ``tts_char_count`` is NULL when
        # the LLM produced no text (e.g. STT failed upstream and the
        # turn dead-letters before the LLM ran). The cost column then
        # also stays NULL — preserving the §D.7 "0 vs NULL" distinction
        # the model_runs column already encodes.
        stt_audio_sec_value: float | None = (
            t.user_audio.duration_sec if t.user_audio is not None else None
        )
        tts_char_count: int | None = len(t.llm_response) if t.llm_response is not None else None
        costs = estimate_costs(
            stt_audio_sec_value,
            tts_char_count,
            stt_rate_inr_per_min=self._stt_rate_inr_per_min,
            tts_rate_inr_per_1k_chars=self._tts_rate_inr_per_1k_chars,
        )
        stt_audio_sec_decimal: Decimal | None = (
            Decimal(str(stt_audio_sec_value)).quantize(Decimal("0.001"))
            if stt_audio_sec_value is not None
            else None
        )
        sarvam_stt_cost_inr: Decimal | None = (
            costs.stt_inr if stt_audio_sec_value is not None else None
        )
        sarvam_tts_cost_inr: Decimal | None = costs.tts_inr if tts_char_count is not None else None

        turn = Turn(
            id=t.turn_id,
            conversation_id=self._conversation_id,
            turn_index=t.turn_index,
            tenant_id=self._tenant_id,
            user_audio_url=user_audio_url,
            user_transcript=t.user_transcript,
            llm_response=t.llm_response,
            tts_audio_url=tts_audio_url,
            stt_latency_ms=t.stt_latency_ms,
            llm_latency_ms=t.llm_latency_ms,
            tts_latency_ms=t.tts_latency_ms,
            total_latency_ms=total_latency_ms,
            sarvam_stt_request_id=t.sarvam_stt_request_id,
            sarvam_tts_request_id=t.sarvam_tts_request_id,
            stt_audio_sec=stt_audio_sec_decimal,
            tts_char_count=tts_char_count,
            sarvam_stt_cost_inr=sarvam_stt_cost_inr,
            sarvam_tts_cost_inr=sarvam_tts_cost_inr,
        )
        async with self._pool.transaction() as conn:
            turn_row = await self._turns.create(turn, conn=conn)
            model_run = ModelRun(
                id=UUID(int=0),
                turn_id=turn_row.id,
                tenant_id=self._tenant_id,
                model_name=self._model_name,
                model_revision=t.model_revision,
                prompt_hash=self._prompt_hash,
                temperature=self._temperature,
                top_p=self._top_p,
                input_tokens=t.input_tokens,
                output_tokens=t.output_tokens,
                # Ollama-local LLM cost is zero (no per-call billing); we
                # write the literal 0 INR so a future BigQuery / dashboards
                # query that SUMs the column doesn't blow up on NULL.
                cost_estimate_inr=Decimal("0.0000"),
            )
            model_run_row = await self._model_runs.create(model_run, conn=conn)
        return turn_row, model_run_row

    async def _emit_events(self, t: _TurnInFlight, turn_id: UUID) -> None:
        """Append every accumulated event row for this turn.

        Best-effort: any single failure logs + continues so a transient
        DB hiccup on event N does not lose events N+1..N+k from a
        downstream §C.5 replay. Phase 4.6's dead-letter will pick this
        up by routing batched failures.
        """
        for ev_type, payload in t.events:
            try:
                await self._events.append(
                    Event(
                        id=UUID(int=0),
                        type=ev_type,
                        tenant_id=self._tenant_id,
                        conversation_id=self._conversation_id,
                        turn_id=turn_id,
                        payload=payload,
                    ),
                )
            except Exception as exc:  # noqa: BLE001 — best-effort telemetry
                self._log.warning(
                    "persistence.event.append_failed",
                    event_type=ev_type,
                    error_class=type(exc).__name__,
                    error=str(exc)[:512],
                )

    async def _dead_letter(
        self,
        t: _TurnInFlight,
        *,
        stage: str,
        exc: Exception,
    ) -> None:
        """Route a persist failure to the dead-letter sink (BIBLE §C.2).

        Production wiring (``app.main``) passes a
        :class:`app.domain.dead_letter.DeadLetterRouter` as the
        ``failed_turns`` constructor arg; the router writes to the §D.8
        table first and falls back to ``/var/log/callidate/failed_turns.jsonl``
        when Postgres itself is unreachable (BIBLE §H.3). A periodic
        :class:`DeadLetterReconciler` drains the JSONL into the table
        once the DB recovers.

        Either sink is acceptable for the §C.2 "never lose a turn"
        contract; this method's job is to (1) tick the FAILED_TURNS
        counter and (2) call the sink. The outer try/except is a last
        resort — if the sink *itself* raises (router covers DB + disk,
        so the only way past it is a programmer bug) we log + drop
        rather than leak the exception into the asyncio task.
        """
        # Truncate the message to the §C.1 512-char body limit so a
        # giant traceback does not blow up the events.payload column.
        error_message = str(exc)[:512]
        code_attr = getattr(exc, "code", None)
        error_code = code_attr if isinstance(code_attr, str) else type(exc).__name__
        self._log.warning(
            "persistence.turn.dead_letter",
            stage=stage,
            error_code=error_code,
            error=error_message,
            turn_index=t.turn_index,
        )
        # BIBLE §C.5 — one tick per dead-lettered turn, irrespective of
        # which sink (DB row vs JSONL line) the router lands on. Keeping
        # the increment here rather than inside the router means the
        # counter is on the persister's contract, not the sink's.
        FAILED_TURNS.inc()
        try:
            await self._failed_turns.append(
                FailedTurn(
                    id=UUID(int=0),
                    conversation_id=self._conversation_id,
                    turn_index=t.turn_index,
                    stage=stage,
                    tenant_id=self._tenant_id,
                    raw_payload={
                        "turn_id": str(t.turn_id),
                        "scenario_id": self._scenario_id,
                        "user_transcript": t.user_transcript,
                        "llm_response": t.llm_response,
                        "stt_latency_ms": t.stt_latency_ms,
                        "llm_latency_ms": t.llm_latency_ms,
                        "tts_latency_ms": t.tts_latency_ms,
                    },
                    error_code=error_code,
                    error_message=error_message,
                    request_id=str(t.turn_id),
                ),
            )
        except Exception as nested_exc:  # noqa: BLE001 — last-resort logging
            # The router already catches DB + disk failures; reaching
            # this branch means a non-router sink (e.g. a unit-test
            # fake) raised, or the router itself has a bug. Log loudly
            # so the regression surfaces in dashboards.
            self._log.error(
                "persistence.dead_letter.write_failed",
                stage=stage,
                error_class=type(nested_exc).__name__,
                error=str(nested_exc)[:512],
            )


# =============================================================================
# Per-turn audio capture — wraps LiveKit's AudioInput / AudioOutput so the
# persister has WAV bytes to upload at turn boundaries. The wiring layer
# (``bind_session``) attaches one of these onto the AgentSession's input
# and output audio chains; the persister calls ``take_user_buffer()`` and
# ``take_assistant_buffer()`` at turn-completed.
# =============================================================================


def frames_duration_sec(frames: list[Any]) -> float | None:
    """Return total audio duration in seconds, or ``None`` for an empty list.

    Used by :class:`PerTurnAudioCapture` to stamp ``AudioBuffer.duration_sec``
    so the cost estimator in :func:`TurnPersister._flush` can bill STT
    against actual audio length rather than processing latency. Each
    frame contributes ``samples_per_channel / sample_rate`` seconds; the
    function assumes a uniform sample rate (matches the v1-local
    pipeline, which only carries 16 kHz mono). A frame whose
    ``sample_rate`` is missing or zero is skipped — defensive against a
    future codec swap that produces partial metadata.
    """
    if not frames:
        return None
    total = 0.0
    for f in frames:
        rate = int(getattr(f, "sample_rate", 0) or 0)
        samples = int(getattr(f, "samples_per_channel", 0) or 0)
        if rate > 0 and samples > 0:
            total += samples / rate
    return total if total > 0 else None


def frames_to_wav(frames: list[Any]) -> bytes:
    """Concatenate ``rtc.AudioFrame``-shaped objects into a single WAV blob.

    Each frame is a ``livekit.rtc.AudioFrame`` (or any duck-typed object
    with ``data: bytes``, ``num_channels: int``, ``samples_per_channel: int``,
    ``sample_rate: int``). The function returns a PCM int16 RIFF/WAV blob
    suitable for upload to MinIO as ``audio/wav``.

    Frames are concatenated *as-is*; if upstream produced mixed sample
    rates or channel counts (rare but possible — LiveKit may emit
    different rates depending on the source track), the WAV header
    reflects the first frame's parameters and downstream players may
    mis-time the audio. The §C.5 cassette tests today emit a single
    16 kHz mono stream so the mismatch surfaces nowhere in the v1-local
    pipeline.

    The empty-list path returns an empty bytes object so the persister
    can treat "no frames captured" the same as "no audio buffer".
    """
    if not frames:
        return b""
    first = frames[0]
    sample_rate = int(first.sample_rate)
    num_channels = int(first.num_channels)
    pcm = b"".join(bytes(f.data) for f in frames)
    return _wrap_riff_wav(pcm, sample_rate, num_channels)


def _wrap_riff_wav(pcm: bytes, sample_rate: int, num_channels: int) -> bytes:
    """Wrap raw int16 PCM bytes in a RIFF/WAV header (16-bit, little-endian)."""
    bits_per_sample = 16
    bytes_per_sample = bits_per_sample // 8
    byte_rate = sample_rate * num_channels * bytes_per_sample
    block_align = num_channels * bytes_per_sample
    data_size = len(pcm)
    header = b"".join(
        [
            b"RIFF",
            struct.pack("<I", 36 + data_size),
            b"WAVE",
            b"fmt ",
            struct.pack("<I", 16),  # Subchunk1Size for PCM
            struct.pack("<H", 1),  # AudioFormat: 1 = PCM
            struct.pack("<H", num_channels),
            struct.pack("<I", sample_rate),
            struct.pack("<I", byte_rate),
            struct.pack("<H", block_align),
            struct.pack("<H", bits_per_sample),
            b"data",
            struct.pack("<I", data_size),
        ],
    )
    return header + pcm


class PerTurnAudioCapture:
    """Buffers AudioInput / AudioOutput frames and emits per-turn WAVs.

    Designed to be lazily wired by :func:`bind_session` — *if* LiveKit
    runtime is available the wiring layer installs the input/output
    taps; *if not* (unit test path), the persister still works because
    the audio buffers default to ``None``.

    The capture buffers frames as they arrive on the audio path and
    serves them back to the persister on demand:

        cap = PerTurnAudioCapture()
        session.input.audio = cap.wrap_input(session.input.audio)
        session.output.audio = cap.wrap_output(session.output.audio)
        # ... turn lifecycle ...
        persister.attach_user_audio(cap.take_user_buffer())
        persister.attach_assistant_audio(cap.take_assistant_buffer())

    Locks. Frames arrive on the asyncio loop (input is iterated in the
    session's STT pump; output is written by the TTS publisher). The
    "take" methods are called from the persister's lifecycle hooks
    (also on the loop) but we still guard the buffer list with a
    ``threading.Lock`` so a future move of either side onto a worker
    thread (or a defensive RecorderIO-style encode thread) does not
    introduce a quiet race.
    """

    __slots__ = (
        "_assistant_frames",
        "_lock",
        "_user_frames",
    )

    def __init__(self) -> None:
        self._user_frames: list[Any] = []
        self._assistant_frames: list[Any] = []
        self._lock = threading.Lock()

    # -------------------------------------------------------------------------
    # Public surface — used by the persister at turn boundaries.
    # -------------------------------------------------------------------------

    def take_user_buffer(self) -> AudioBuffer | None:
        """Return a ``WAV`` buffer of frames captured since the last call.

        Returns ``None`` when no frames have been buffered (e.g. mic was
        muted, or the input tap was not wired). Callers pass the result
        to :meth:`TurnPersister.attach_user_audio`. ``duration_sec`` is
        derived from per-frame ``samples_per_channel`` × ``sample_rate``
        so the §D.4 cost column can bill against actual audio length.
        """
        with self._lock:
            frames = self._user_frames
            self._user_frames = []
        wav = frames_to_wav(frames)
        if not wav:
            return None
        return AudioBuffer(
            data=wav,
            content_type=_DEFAULT_AUDIO_CONTENT_TYPE,
            duration_sec=frames_duration_sec(frames),
        )

    def take_assistant_buffer(self) -> AudioBuffer | None:
        """Return a ``WAV`` buffer of TTS frames captured since the last call.

        ``duration_sec`` is set symmetrically with the user side so a
        future "TTS billed seconds vs delivered seconds" dashboard can
        join on the same column. TTS is billed by character (§D.4
        ``tts_char_count``), not by seconds — duration here is for
        observability, not cost.
        """
        with self._lock:
            frames = self._assistant_frames
            self._assistant_frames = []
        wav = frames_to_wav(frames)
        if not wav:
            return None
        return AudioBuffer(
            data=wav,
            content_type=_DEFAULT_AUDIO_CONTENT_TYPE,
            duration_sec=frames_duration_sec(frames),
        )

    # -------------------------------------------------------------------------
    # Wiring — wraps the AgentSession's audio chains. The wrapped objects
    # forward to the underlying source/sink so the LiveKit runtime keeps
    # streaming as before; the tap just observes the frames.
    # -------------------------------------------------------------------------

    def record_user_frame(self, frame: Any) -> None:
        """Public hook to push one frame into the user-side buffer.

        Used by :func:`bind_session` and tests. The frame must duck-type
        like ``rtc.AudioFrame`` (``data``, ``num_channels``,
        ``samples_per_channel``, ``sample_rate``).
        """
        with self._lock:
            self._user_frames.append(frame)

    def record_assistant_frame(self, frame: Any) -> None:
        """Public hook to push one frame into the assistant-side buffer."""
        with self._lock:
            self._assistant_frames.append(frame)


# =============================================================================
# AgentSession wiring — maps LiveKit 1.5 events onto the persister hooks.
# =============================================================================


@dataclass(slots=True)
class _PendingSTT:
    """Buffered STT signals — fired into the persister once both halves land.

    ``user_input_transcribed`` carries the transcript but no latency;
    ``metrics_collected(STTMetrics)`` carries the latency + request_id
    but no transcript. The two events can arrive in either order on the
    LiveKit streaming path. We buffer here and emit a single
    ``stt.completed`` once both fields are populated — the persister's
    ``on_stt_completed`` hook receives all three pieces at once, which
    is what the BIBLE §C.5 event taxonomy assumes.
    """

    transcript: str | None = None
    latency_ms: int | None = None
    request_id: str | None = None

    def is_complete(self) -> bool:
        """Both halves have arrived → ready to fire ``stt.completed``."""
        return self.transcript is not None and self.latency_ms is not None

    def reset(self) -> None:
        """Clear so the next turn starts with a blank pending state."""
        self.transcript = None
        self.latency_ms = None
        self.request_id = None


class SessionBinding:
    """Bound state for one :func:`bind_session` call — turn boundary state-machine.

    Held by the closures registered on the AgentSession so we don't
    have to push everything into module-level globals (one bind per
    job; clean teardown on session close). Tests exercise the inner
    methods directly via the public surface below.
    """

    __slots__ = (
        "_audio_capture",
        "_log",
        "_persister",
        "_scenario_id",
        "_stt",
        "_transcript_publisher",
        "_turn_span",
    )

    def __init__(
        self,
        persister: TurnPersister,
        audio_capture: PerTurnAudioCapture | None,
        *,
        transcript_publisher: TranscriptPublisher | None = None,
    ) -> None:
        self._persister = persister
        self._audio_capture = audio_capture
        # Optional — Phase 5.6.a injects a publisher so user / assistant
        # text can be broadcast on the LiveKit data channel as soon as
        # each side completes. Tests that exercise the persistence path
        # directly omit it (publishing is a side-channel concern).
        self._transcript_publisher = transcript_publisher
        self._stt = _PendingSTT()
        # Scenario id pulled off the persister so the OTel turn span can
        # tag without re-resolving from the room metadata.
        self._scenario_id = persister.scenario_id
        # Per-turn OTel root span. ``None`` between turns, and ``None``
        # always when tracing is disabled (``start_turn_span`` is a thin
        # passthrough that allocates spans on the no-op tracer in that
        # case — keeping the slot lets us re-end the same instance on
        # close without an ``is_recording`` probe at every call site).
        self._turn_span: Span | None = None
        # Pre-bound logger so every event-hop line carries the
        # conversation_id and the publisher-attached flag without each
        # log call repeating them. Greppable end-to-end:
        # ``logger=app.domain.persistence event=binding.*``.
        self._log = _log.bind(
            conversation_id=str(persister.conversation_id),
            transcript_publisher=transcript_publisher is not None,
        )

    # -------------------------------------------------------------------------
    # AgentSession event handlers — each is invoked by an ``on(...)`` callback
    # registered in :func:`bind_session`.
    # -------------------------------------------------------------------------

    def handle_user_input_transcribed(self, event: Any) -> None:
        """Capture the final transcript; allocate a turn on first arrival."""
        is_final = bool(getattr(event, "is_final", False))
        transcript = str(getattr(event, "transcript", "") or "")
        self._log.info(
            "binding.user_input_transcribed",
            is_final=is_final,
            chars=len(transcript),
            text=_preview(transcript),
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        if not is_final:
            return  # interim hypothesis — not a turn boundary.
        if self._persister.current_turn_index is None:
            self._persister.on_turn_started()
            # Allocate the OTel root span for this turn. The span starts
            # at "now" — close enough to user END_SPEECH for the Tempo
            # waterfall, since LiveKit hands ``user_input_transcribed``
            # to us within tens of ms of the VAD endpoint. ``turn_id``
            # is the persister's UUID so the span correlates with the
            # §D ``turns`` row when an admin clicks through.
            self._open_turn_span()
        self._stt.transcript = transcript
        self._flush_stt_if_ready()

    def handle_conversation_item_added(self, event: Any) -> None:
        """Record the assistant text the moment LiveKit logs it to chat ctx.

        Also fires the Phase 5.6.a transcript publisher so the web client
        sees the assistant reply within ~100 ms of it being finalised —
        the chat-context event fires before the LLMMetrics ``llm.completed``
        and is the lowest-latency observation point for the completed
        assistant text on the LiveKit 1.5 event stream.
        """
        item = getattr(event, "item", None)
        role = getattr(item, "role", None) if item is not None else None
        if item is None or role != "assistant":
            self._log.info(
                "binding.conversation_item_added.skipped",
                role=role,
                has_item=item is not None,
            )
            return
        text = getattr(item, "text_content", None)
        if not isinstance(text, str):
            # Some 1.5 builds expose ``content`` as a list of parts;
            # join them best-effort so a future structured-content shape
            # does not silently drop the text.
            content = getattr(item, "content", None)
            text = "".join(str(p) for p in content) if isinstance(content, list) else ""
        # This is the *final assistant text the TTS will synthesize* — log
        # it in full (truncated only at §C.1's 512-char cap) so a dev who
        # asks "what did the agent actually say?" has a single grep target.
        self._log.info(
            "binding.conversation_item_added",
            role=role,
            chars=len(text),
            text_to_tts=_preview(text),
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        self._persister.set_llm_response(text)
        self._publish_transcript(role="assistant", text=text)

    def handle_metrics_collected(self, event: Any) -> None:
        """Dispatch on the metrics ``type`` discriminator (STT / LLM / TTS)."""
        m = getattr(event, "metrics", None)
        if m is None:
            self._log.info("binding.metrics_collected.empty")
            return
        m_type = getattr(m, "type", None)
        if m_type == "stt_metrics":
            self._on_stt_metrics(m)
        elif m_type == "llm_metrics":
            self._on_llm_metrics(m)
        elif m_type == "tts_metrics":
            self._on_tts_metrics(m)
        else:
            # ``eou_metrics`` / ``vad_metrics`` are §C.5 useful but not on
            # the §D turn-row hot path; Phase 4.5 (latency instrumentation)
            # will route them to the Prometheus histogram. We still log the
            # type so a missed signal is visible end-to-end.
            self._log.info("binding.metrics_collected.other", metrics_type=m_type)

    def handle_agent_state_changed(self, event: Any) -> None:
        """Flush the turn when the assistant stops speaking."""
        old_state = getattr(event, "old_state", None)
        new_state = getattr(event, "new_state", None)
        self._log.info(
            "binding.agent_state_changed",
            old_state=old_state,
            new_state=new_state,
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        if old_state == "speaking" and new_state == "listening":
            self._attach_audio_if_present()
            self._persister.on_turn_completed()
            self._close_turn_span()
            self._stt.reset()

    def handle_close(self, _event: Any) -> None:
        """On session close, flush whatever in-flight turn remains."""
        self._attach_audio_if_present()
        if self._persister.current_turn_index is not None:
            self._persister.on_turn_completed()
            self._close_turn_span()
            self._stt.reset()

    # -------------------------------------------------------------------------
    # Inner helpers.
    # -------------------------------------------------------------------------

    def _on_stt_metrics(self, m: Any) -> None:
        """Stash STT latency + request id; flush ``stt.completed`` if ready."""
        latency_ms = int(float(getattr(m, "duration", 0.0)) * 1000)
        request_id_raw = str(getattr(m, "request_id", "") or "")
        audio_sec = float(getattr(m, "audio_duration", 0.0) or 0.0) or None
        self._log.info(
            "binding.stt_metrics",
            stt_latency_ms=latency_ms,
            sarvam_stt_request_id=request_id_raw or None,
            audio_duration_sec=audio_sec,
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
            stt_pending_transcript_chars=(
                len(self._stt.transcript) if self._stt.transcript is not None else None
            ),
        )
        if self._persister.current_turn_index is None:
            self._persister.on_turn_started()
            self._open_turn_span()
        self._stt.latency_ms = latency_ms
        self._stt.request_id = request_id_raw or None
        # Reconstruct a child span for STT with the right bar width in
        # the Tempo flamegraph. No-op when tracing is off or the parent
        # span never opened (see :func:`record_child_span`).
        record_child_span(
            parent=self._turn_span,
            name="stt",
            latency_ms=latency_ms,
            attributes={
                "callidate.stt.request_id": request_id_raw or None,
                "callidate.stt.audio_duration_sec": audio_sec,
            },
        )
        if self._turn_span is not None:
            self._turn_span.set_attribute("callidate.stt.latency_ms", latency_ms)
        self._flush_stt_if_ready()

    def _on_llm_metrics(self, m: Any) -> None:
        """Map LLMMetrics onto the persister's first-token + completed hooks."""
        ttft_ms = int(float(getattr(m, "ttft", 0.0)) * 1000)
        total_ms = int(float(getattr(m, "duration", 0.0)) * 1000)
        request_id = str(getattr(m, "request_id", "") or "") or None
        prompt_tokens = int(getattr(m, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(m, "completion_tokens", 0) or 0)
        self._log.info(
            "binding.llm_metrics",
            llm_first_token_ms=ttft_ms,
            llm_total_ms=total_ms,
            request_id=request_id,
            prompt_tokens=prompt_tokens or None,
            completion_tokens=completion_tokens or None,
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        # Reconstructed child span: width = total LLM latency. The TTFT
        # is stamped as an attribute on the same span (rather than a
        # nested span) so the flamegraph stays readable for short turns.
        record_child_span(
            parent=self._turn_span,
            name="llm",
            latency_ms=total_ms,
            attributes={
                "callidate.llm.ttft_ms": ttft_ms,
                "callidate.llm.request_id": request_id,
                "callidate.llm.prompt_tokens": prompt_tokens or None,
                "callidate.llm.completion_tokens": completion_tokens or None,
            },
        )
        if self._turn_span is not None:
            self._turn_span.set_attribute("callidate.llm.ttft_ms", ttft_ms)
            self._turn_span.set_attribute("callidate.llm.latency_ms", total_ms)
            if prompt_tokens:
                self._turn_span.set_attribute("callidate.llm.prompt_tokens", prompt_tokens)
            if completion_tokens:
                self._turn_span.set_attribute("callidate.llm.completion_tokens", completion_tokens)
        self._persister.on_llm_first_token(
            first_token_ms=ttft_ms,
            request_id=request_id,
        )
        # ``response=""`` is the conservative default — the
        # ``conversation_item_added`` handler already populated the
        # text via :meth:`TurnPersister.set_llm_response`. The persister
        # honours the first non-empty value, so the empty string here
        # is a no-op when the chat-context event has already fired.
        self._persister.on_llm_completed(
            response="",
            latency_ms=total_ms,
            input_tokens=prompt_tokens or None,
            output_tokens=completion_tokens or None,
            model_revision=None,
            request_id=request_id,
        )

    def _on_tts_metrics(self, m: Any) -> None:
        """Map TTSMetrics onto the persister's first-byte + completed hooks."""
        ttfb_ms = int(float(getattr(m, "ttfb", 0.0)) * 1000)
        total_ms = int(float(getattr(m, "duration", 0.0)) * 1000)
        request_id = str(getattr(m, "request_id", "") or "") or None
        self._log.info(
            "binding.tts_metrics",
            tts_first_byte_ms=ttfb_ms,
            tts_total_ms=total_ms,
            request_id=request_id,
            current_turn_index=self._persister.current_turn_index,
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        # TTS child span: bar width covers the full generation cost; the
        # ``ttfb_ms`` attribute on the parent turn span carries the §C.5
        # first-byte marker (the Tempo UI's table view filters on it).
        record_child_span(
            parent=self._turn_span,
            name="tts",
            latency_ms=total_ms,
            attributes={
                "callidate.tts.ttfb_ms": ttfb_ms,
                "callidate.tts.request_id": request_id,
            },
        )
        if self._turn_span is not None:
            self._turn_span.set_attribute("callidate.tts.ttfb_ms", ttfb_ms)
            self._turn_span.set_attribute("callidate.tts.latency_ms", total_ms)
        self._persister.on_tts_first_byte(
            first_byte_ms=ttfb_ms,
            request_id=request_id,
        )
        self._persister.on_tts_completed(
            latency_ms=total_ms,
            request_id=request_id,
        )

    def _flush_stt_if_ready(self) -> None:
        """Emit ``stt.completed`` once both transcript and latency are present."""
        if not self._stt.is_complete():
            return
        # ``is_complete`` ensures both fields are set — narrow for mypy.
        assert self._stt.transcript is not None
        assert self._stt.latency_ms is not None
        self._persister.on_stt_completed(
            transcript=self._stt.transcript,
            latency_ms=self._stt.latency_ms,
            request_id=self._stt.request_id,
        )
        # Phase 5.6.a — broadcast the user transcript on the data channel
        # so the web ``TranscriptLive`` pane updates as soon as STT
        # finalises (the §5.6 DoD: ~100 ms after the agent emits).
        self._publish_transcript(role="user", text=self._stt.transcript)
        # We do NOT reset here — the persister's ``stt.completed`` event
        # is idempotent on re-fire (the on_stt_completed body overwrites
        # the in-flight fields), and the reset happens on turn boundary.

    def _publish_transcript(self, *, role: TranscriptRole, text: str) -> None:
        """Push a transcript message onto the LiveKit data channel.

        No-op when (a) no publisher is wired (the persistence-only test
        path); (b) there is no in-flight turn (defensive — the binding
        always allocates one before reaching the publish points); or
        (c) the text is empty (publishing an empty bubble would only
        confuse the rolling-window view).
        """
        if self._transcript_publisher is None or not text:
            self._log.info(
                "binding.publish_transcript.skipped",
                role=role,
                chars=len(text),
                reason=("no_publisher" if self._transcript_publisher is None else "empty_text"),
            )
            return
        turn_id = self._persister.current_turn_id
        if turn_id is None:
            self._log.info(
                "binding.publish_transcript.skipped",
                role=role,
                chars=len(text),
                reason="no_inflight_turn",
            )
            return
        self._log.info(
            "binding.publish_transcript",
            role=role,
            chars=len(text),
            text=_preview(text),
            turn_id=str(turn_id),
            elapsed_ms_in_turn=self._persister.current_turn_elapsed_ms,
        )
        self._transcript_publisher.publish(
            role=role,
            text=text,
            turn_id=str(turn_id),
        )

    def _attach_audio_if_present(self) -> None:
        """Push captured audio buffers into the persister, if a capture is wired."""
        cap = self._audio_capture
        if cap is None:
            return
        user = cap.take_user_buffer()
        if user is not None:
            self._persister.attach_user_audio(user)
        assistant = cap.take_assistant_buffer()
        if assistant is not None:
            self._persister.attach_assistant_audio(assistant)

    # -------------------------------------------------------------------------
    # OTel turn-span lifecycle (LATENCY_BUDGET.md §P0).
    #
    # ``_open_turn_span`` allocates the root span on either branch of the
    # turn-start race (``user_input_transcribed`` final OR ``stt_metrics``,
    # whichever arrives first — see :class:`_PendingSTT` for why both paths
    # touch ``on_turn_started``). Idempotent so the second branch is a no-op.
    #
    # ``_close_turn_span`` ends the span on the assistant-finished-speaking
    # state transition. The helper tolerates a missing span so the close
    # path can be unconditional (tracing-disabled + tests-don't-allocate).
    # -------------------------------------------------------------------------

    def _open_turn_span(self) -> None:
        """Allocate the OTel root span for the in-flight turn, if not already open.

        Reads the freshly-allocated ``current_turn_id`` off the persister so
        the span attribute matches the §D ``turns`` row's primary key. A
        ``None`` ``turn_id`` (the persister already started a turn but the
        UUID hasn't materialised — defensive) is passed through; the span
        still anchors the conversation + scenario tags.
        """
        if self._turn_span is not None:
            return
        turn_id = self._persister.current_turn_id
        self._turn_span = start_turn_span(
            conversation_id=str(self._persister.conversation_id),
            scenario_id=self._scenario_id,
            turn_index=self._persister.current_turn_index,
            turn_id=str(turn_id) if turn_id is not None else None,
        )

    def _close_turn_span(self) -> None:
        """End the in-flight turn span and clear the slot."""
        end_turn_span(self._turn_span)
        self._turn_span = None


def bind_session(
    session: Any,
    persister: TurnPersister,
    *,
    audio_capture: PerTurnAudioCapture | None = None,
    transcript_publisher: TranscriptPublisher | None = None,
) -> SessionBinding:
    """Wire a LiveKit ``AgentSession`` to drive a :class:`TurnPersister`.

    Mapping (LiveKit 1.5 event → persister hook):

      * ``user_input_transcribed(is_final=True)`` → buffer transcript;
        emit ``stt.completed`` once STT metrics also arrive.
      * ``conversation_item_added(role="assistant")`` →
        :meth:`TurnPersister.set_llm_response` (records the assistant
        text before the metrics event lands).
      * ``metrics_collected(STTMetrics | LLMMetrics | TTSMetrics)`` →
        the matching latency hooks with the §C.5 fields.
      * ``agent_state_changed("speaking" → "listening")`` and
        ``close`` → :meth:`TurnPersister.on_turn_completed` (assistant
        finished speaking; flush the turn).

    PROMPTS §4.4 calls out ``user_speech_committed`` as the wiring
    surface — that event name predates the §C.5 1.5.x event taxonomy
    and the closest real event is ``user_input_transcribed``. The
    rename lives here so a reader grepping the prompt finds the map.

    ``audio_capture`` is the optional :class:`PerTurnAudioCapture`
    instance; when supplied, captured WAV buffers are attached just
    before flush. Tests driving the persister directly omit it.

    ``transcript_publisher`` is the optional Phase 5.6.a broadcaster;
    when supplied, the binding fires a data-channel ``transcript``
    message on each ``stt.completed`` (user text) and on
    ``conversation_item_added`` (assistant text, which arrives at or
    before ``llm.completed`` on the LiveKit 1.5 event stream). Tests
    that only care about persistence omit it.

    Returns the :class:`SessionBinding` so tests can fire handlers
    synthetically and the call site can stash a reference for the
    drain callback (it is not used elsewhere, but holding a strong
    reference keeps the registered closures alive past the binder
    function frame).
    """
    binding = SessionBinding(
        persister,
        audio_capture,
        transcript_publisher=transcript_publisher,
    )
    session.on("user_input_transcribed", binding.handle_user_input_transcribed)
    session.on("conversation_item_added", binding.handle_conversation_item_added)
    session.on("metrics_collected", binding.handle_metrics_collected)
    session.on("agent_state_changed", binding.handle_agent_state_changed)
    session.on("close", binding.handle_close)
    return binding


# Re-export the callable surface for ``app.main`` so it doesn't have to
# import private helpers. Type alias kept narrow on purpose.
SessionBinder = Callable[..., SessionBinding]
