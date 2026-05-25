"""Sarvam ``bulbul:v3`` TTS facade (BIBLE §C.2, §H.1, §L).

Sister module to :mod:`app.services.sarvam_stt` — same four NFR knobs
(timeout / retry-with-jitter / circuit breaker / typed errors) wired
around the Sarvam Text-to-Speech REST endpoint. The wrapper holds a
composed ``livekit.plugins.sarvam.TTS`` so the LiveKit ``AgentSession``
in Phase 4 can pull the streaming-capable plugin off
:attr:`SarvamTTS.plugin`; the REST path used by :meth:`SarvamTTS.synth`
is a direct ``httpx`` call so retry/timeout/CB plumbing and the
contract-test cassette all live in one place.

Per-scenario speaker selection — the key wrinkle vs. STT — is solved by
a ``speaker_resolver`` callable injected at construction. The same
``SarvamTTS`` instance therefore serves all four scenarios from BIBLE
§A (candidate_screening, employee_query, onboarding, exit_interview); a
lookup against the ``scenarios`` table happens once per turn at the
boundary, and the wrapper threads (speaker, pace) onto the Sarvam JSON
payload.

Source citations:
    * `Sarvam TTS REST <https://docs.sarvam.ai/api-reference-docs/text-to-speech/convert>`_
      — endpoint, JSON body, ``audios`` (base64) response shape.
    * BIBLE §C.2 — timeout/retry/CB policy (single source of truth).
    * BIBLE §H.1 — Sarvam failure-mode catalog (5xx → retry, 4xx → no retry).
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from livekit.plugins import sarvam
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.config import Settings
from app.errors import SarvamTTSError
from app.services._circuit_breaker import AsyncCircuitBreaker, CircuitOpenError

__all__ = [
    "EventHook",
    "SarvamTTS",
    "SpeakerResolver",
    "TTSResult",
]


# =============================================================================
# Public surface.
# =============================================================================


@dataclass(frozen=True, slots=True)
class TTSResult:
    """One Sarvam ``bulbul:v3`` synthesis result (BIBLE §C.5 events row).

    The four fields are the minimum Phase 4 needs to (a) hand audio
    bytes to LiveKit (``audio_bytes`` + ``content_type``), (b) trace
    the upstream call in structured logs (``request_id``), and (c)
    populate the §C.5 latency histogram (``latency_ms``).
    """

    audio_bytes: bytes
    content_type: str
    request_id: str
    latency_ms: int


# Resolves a scenario id to ``(speaker, pace)``. BIBLE §A pins the default
# mapping (candidate_screening=aditya, employee_query=priya,
# onboarding=neha, exit_interview=priya); Phase 4 wires the real resolver
# against the ``scenarios`` table.
SpeakerResolver = Callable[[str], tuple[str, float]]


# Callback signature for the per-call telemetry hook. Mirrors the §C.5
# event hook used by :mod:`app.services.sarvam_stt`.
EventHook = Callable[[dict[str, Any]], Awaitable[None]]


# =============================================================================
# Internals — keep error sentinels out of the public surface.
# =============================================================================


class _RetryableServerError(Exception):
    """5xx from Sarvam — retryable per BIBLE §H.1."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"sarvam TTS {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


class _TerminalClientError(Exception):
    """4xx (or malformed 2xx) from Sarvam — terminal per BIBLE §H.1."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"sarvam TTS {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


def _is_retryable(exc: BaseException) -> bool:
    """Tenacity predicate — only retry transient transport + 5xx (BIBLE §C.2)."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, _RetryableServerError)


_SARVAM_TTS_REST_URL = "https://api.sarvam.ai/text-to-speech"

# The REST endpoint returns audio in the codec named by ``output_audio_codec``.
# We pin ``wav`` rather than the plugin default ``mp3`` for two reasons:
#  1. WAV is uncompressed PCM-in-RIFF, so the contract-test "≥ 5 KB" assertion
#     is a direct property of the audio content (no codec-dependent surprise).
#  2. LiveKit ``AudioFrame`` consumes PCM natively in Phase 4 — handing back
#     WAV saves a decode hop the agent runtime would otherwise have to do.
_OUTPUT_AUDIO_CODEC = "wav"
_OUTPUT_CONTENT_TYPE = "audio/wav"

# Sarvam's REST API expects ``speech_sample_rate`` in the request body even
# though our wrapper does not transcode. 22 050 matches the LiveKit plugin
# default — staying on the same rate keeps the Phase 4 streaming-plugin and
# our REST path producing bit-identical PCM, which simplifies any test that
# wants to A/B the two flows.
_SPEECH_SAMPLE_RATE = 22050


# =============================================================================
# Wrapper.
# =============================================================================


class SarvamTTS:
    """Composition over inheritance — owns a ``sarvam.TTS`` plugin plus
    its own httpx-based REST path with the BIBLE §C.2 plumbing.

    The composed plugin is exposed via :attr:`SarvamTTS.plugin` so Phase
    4 can feed it into ``AgentSession(tts=…)`` for streaming
    synthesis. :meth:`synth` is the one-shot REST path used by the
    contract test and any Phase 4 code that needs a synchronous
    "synthesize this text under scenario X" without an active session.
    """

    def __init__(
        self,
        settings: Settings,
        speaker_resolver: SpeakerResolver,
        *,
        http_client: httpx.AsyncClient | None = None,
        on_event: EventHook | None = None,
        breaker: AsyncCircuitBreaker | None = None,
        max_retry_attempts: int = 3,
    ) -> None:
        """Wire the plugin + httpx client + breaker + speaker resolver.

        ``speaker_resolver`` is a hard dependency — there is no sensible
        default because the scenario→speaker mapping lives in the
        ``scenarios`` table (BIBLE §A) and the service module must not
        embed it. Phase 4 will wire ``ScenarioRepository.get_voice``
        here; tests pass a tiny in-memory dict-backed callable.

        ``max_retry_attempts`` defaults to BIBLE §C.2's 3 attempts. The
        circuit-breaker variant of the contract test overrides this to 1
        so the breaker threshold and cassette interaction count line up.
        """
        self._api_key = settings.sarvam_api_key.get_secret_value()
        self._model = settings.sarvam_tts_model
        self._language_code = settings.sarvam_language_code
        self._timeout_s = settings.tts_timeout_ms / 1000.0
        self._speaker_resolver = speaker_resolver
        self._on_event = on_event
        self._max_retry_attempts = max_retry_attempts

        # Phase 4 consumes ``self.plugin`` directly via AgentSession(tts=…)
        # for the streaming WebSocket flow. ``speaker`` is intentionally
        # not pinned here — the plugin's internal default is overridden
        # by AgentSession's per-call options in Phase 4, and our REST
        # path resolves speaker through ``self._speaker_resolver`` anyway.
        self._plugin = sarvam.TTS(
            model=self._model,
            target_language_code=self._language_code,
            api_key=self._api_key,
        )

        # Per-request budget = settings.tts_timeout_ms. Tenacity wraps
        # the call in retries; each retry gets the full timeout — mirrors
        # the per-call budget contract from BIBLE §C.2.
        self._http_owned = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=self._timeout_s)

        # Hand-rolled breaker — see :mod:`app.services._circuit_breaker`.
        # Defaults match BIBLE §C.2 verbatim; tests can override.
        self._breaker = breaker or AsyncCircuitBreaker(
            failure_threshold=5,
            failure_window_s=30.0,
            open_duration_s=60.0,
            name="sarvam-tts",
        )

    # -------------------------------------------------------------------------
    # Read-only accessors.
    # -------------------------------------------------------------------------

    @property
    def plugin(self) -> sarvam.TTS:
        """The composed ``livekit.plugins.sarvam.TTS`` — Phase 4 hands this to ``AgentSession``."""
        return self._plugin

    @property
    def breaker(self) -> AsyncCircuitBreaker:
        """Expose the breaker for ``/metrics`` and structured-log enrichment."""
        return self._breaker

    # -------------------------------------------------------------------------
    # Lifecycle.
    # -------------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close the httpx client (only if we own it).

        Caller-owned clients are not closed here so a test that injects
        its own transport can manage the lifecycle itself.
        """
        if self._http_owned:
            await self._http.aclose()

    # -------------------------------------------------------------------------
    # Operational surface.
    # -------------------------------------------------------------------------

    async def synth(self, text: str, scenario_id: str) -> TTSResult:
        """Synthesize ``text`` under the voice mapped to ``scenario_id``.

        Resolves the scenario via the injected resolver (BIBLE §A pins
        the table), then runs the outbound call under (CB → retry →
        timeout → HTTP). Terminal failures surface as
        :class:`SarvamTTSError`; the wrapper emits a structured event on
        every call (success and failure) so Phase 4's ``events`` table
        gets the §C.5 telemetry without further plumbing.

        :param text: The Hinglish utterance to synthesize. Sarvam
            chunks long text server-side (see ``max_chunk_length`` in
            the plugin); our REST path passes it through verbatim.
        :param scenario_id: Resolves to ``(speaker, pace)`` via the
            constructor-injected callable. Unknown ids surface
            whatever the resolver raises (typically ``KeyError`` →
            wrapped as ``SarvamTTSError(code='scenario_lookup_failed')``).
        """
        try:
            speaker, pace = self._speaker_resolver(scenario_id)
        except Exception as exc:
            # The resolver is host-injected (Phase 4 hits the DB); a
            # lookup miss is a caller bug, not an upstream failure.
            # Surface as a typed error so the §C.2 envelope can be
            # built at the route handler without leaking the repository
            # exception type.
            await self._emit_failure_event(
                code="scenario_lookup_failed",
                status_code=None,
                scenario_id=scenario_id,
            )
            raise SarvamTTSError(
                f"speaker_resolver failed for scenario_id={scenario_id!r}",
                code="scenario_lookup_failed",
                cause=exc,
                context={"scenario_id": scenario_id},
            ) from exc

        # Outer breaker check — short-circuit BEFORE we touch the network.
        try:
            await self._breaker.allow()
        except CircuitOpenError as exc:
            await self._emit_failure_event(
                code="cb_open",
                status_code=None,
                scenario_id=scenario_id,
            )
            raise SarvamTTSError(
                "sarvam TTS circuit breaker is OPEN — short-circuiting",
                code="cb_open",
                cause=exc,
                context={
                    "breaker": self._breaker.name,
                    "scenario_id": scenario_id,
                },
            ) from exc

        started = time.monotonic()
        try:
            result = await self._call_with_retry(text, speaker, pace)
        except _TerminalClientError as exc:
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="sarvam_tts_4xx",
                status_code=exc.status_code,
                scenario_id=scenario_id,
            )
            raise SarvamTTSError(
                f"sarvam TTS terminal client error ({exc.status_code})",
                code="sarvam_tts_4xx",
                cause=exc,
                context={
                    "status_code": exc.status_code,
                    "body": exc.body[:512],
                    "scenario_id": scenario_id,
                },
            ) from exc
        except _RetryableServerError as exc:
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="sarvam_tts_5xx",
                status_code=exc.status_code,
                scenario_id=scenario_id,
            )
            raise SarvamTTSError(
                f"sarvam TTS 5xx after retries ({exc.status_code})",
                code="sarvam_tts_5xx",
                cause=exc,
                context={
                    "status_code": exc.status_code,
                    "body": exc.body[:512],
                    "scenario_id": scenario_id,
                },
            ) from exc
        except httpx.TransportError as exc:
            await self._breaker.record_failure()
            code = (
                "sarvam_tts_timeout"
                if isinstance(exc, httpx.TimeoutException)
                else "sarvam_tts_transport"
            )
            await self._emit_failure_event(
                code=code,
                status_code=None,
                scenario_id=scenario_id,
            )
            raise SarvamTTSError(
                f"sarvam TTS transport failure: {exc}",
                code=code,
                cause=exc,
                context={"scenario_id": scenario_id},
            ) from exc
        except RetryError as exc:
            # Defensive — tenacity ran out of attempts on a type we did
            # not unwrap above. Keeps the "never raises raw httpx"
            # invariant tight (BIBLE §C.2).
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="sarvam_tts_unknown",
                status_code=None,
                scenario_id=scenario_id,
            )
            last_attempt = exc.last_attempt.exception() if exc.last_attempt else None
            cause_exc: Exception = last_attempt if isinstance(last_attempt, Exception) else exc
            raise SarvamTTSError(
                "sarvam TTS failed after retries",
                code="sarvam_tts_unknown",
                cause=cause_exc,
                context={"scenario_id": scenario_id},
            ) from exc

        await self._breaker.record_success()
        await self._emit_success_event(
            result,
            started,
            scenario_id=scenario_id,
            speaker=speaker,
            pace=pace,
        )
        return result

    # -------------------------------------------------------------------------
    # Inner: retry loop. Bypasses ``breaker.guard`` so we can attribute
    # successes/failures relative to the OUTER call rather than per-attempt.
    # -------------------------------------------------------------------------

    async def _call_with_retry(
        self,
        text: str,
        speaker: str,
        pace: float,
    ) -> TTSResult:
        """Run :meth:`_post_once` under the §C.2 tenacity policy."""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._max_retry_attempts),
            wait=wait_exponential_jitter(initial=0.1, max=2.0, exp_base=2.0, jitter=0.2),
            retry=retry_if_exception(_is_retryable),
            reraise=True,
        ):
            with attempt:
                return await self._post_once(text, speaker, pace)
        raise RuntimeError("unreachable")

    # -------------------------------------------------------------------------
    # Innermost: one HTTP call. Owns the request shape, response parsing,
    # and status-code → sentinel mapping.
    # -------------------------------------------------------------------------

    async def _post_once(self, text: str, speaker: str, pace: float) -> TTSResult:
        """One POST to ``bulbul:v3``. Maps status codes onto retry sentinels.

        JSON body shape matches Sarvam's REST spec verbatim (BIBLE §L);
        ``output_audio_codec=wav`` pins the response so the audio bytes
        we hand back are a real WAV blob, not codec-dependent.
        """
        payload: dict[str, Any] = {
            "text": text,
            "target_language_code": self._language_code,
            "speaker": speaker,
            "model": self._model,
            "pace": pace,
            "speech_sample_rate": _SPEECH_SAMPLE_RATE,
            "output_audio_codec": _OUTPUT_AUDIO_CODEC,
        }
        headers = {
            "api-subscription-key": self._api_key,
            "Content-Type": "application/json",
        }

        response = await self._http.post(
            _SARVAM_TTS_REST_URL,
            json=payload,
            headers=headers,
            timeout=self._timeout_s,
        )

        if 500 <= response.status_code < 600:
            raise _RetryableServerError(response.status_code, response.text)
        if 400 <= response.status_code < 500:
            raise _TerminalClientError(response.status_code, response.text)

        return self._parse_success(response)

    @staticmethod
    def _parse_success(response: httpx.Response) -> TTSResult:
        """Translate a 2xx Sarvam response onto :class:`TTSResult`.

        Sarvam's response shape (BIBLE §L): ``audios`` is a list of
        base64-encoded chunks of audio bytes; ``request_id`` is the
        upstream correlation id. The wrapper concatenates the chunks
        into a single bytes buffer — Sarvam returns one chunk for short
        utterances, multiple for long ones.

        An empty ``audios`` list, malformed base64, or a non-JSON 2xx
        body all collapse onto :class:`_TerminalClientError` so retries
        don't burn against a deterministic content issue.
        """
        try:
            body = response.json()
        except ValueError as exc:
            raise _TerminalClientError(response.status_code, response.text) from exc

        audios = body.get("audios")
        if not isinstance(audios, list) or not audios:
            raise _TerminalClientError(
                response.status_code,
                f"missing/empty audios in TTS response: {response.text[:200]}",
            )

        try:
            # ``b"".join`` over the decoded chunks is the canonical reassembly
            # — Sarvam splits long synthesis at ``max_chunk_length`` and the
            # caller is meant to stitch them back, in order, before playback.
            audio_bytes = b"".join(base64.b64decode(str(chunk)) for chunk in audios)
        except (binascii.Error, ValueError) as exc:
            raise _TerminalClientError(
                response.status_code,
                f"invalid base64 in TTS audios: {exc}",
            ) from exc

        request_id = str(body.get("request_id", ""))
        latency_ms = int(response.elapsed.total_seconds() * 1000)

        return TTSResult(
            audio_bytes=audio_bytes,
            content_type=_OUTPUT_CONTENT_TYPE,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    # -------------------------------------------------------------------------
    # Telemetry hooks — Phase 4 wires these onto ``events`` rows / structlog
    # spans / Prometheus histograms. Stage 3.2 ships with a no-op default so
    # the wrapper is testable in isolation.
    # -------------------------------------------------------------------------

    async def _emit_success_event(
        self,
        result: TTSResult,
        started: float,
        *,
        scenario_id: str,
        speaker: str,
        pace: float,
    ) -> None:
        """Emit the §C.5 ``tts.completed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        await self._on_event(
            {
                "event": "tts.completed",
                "component": "tts",
                "sarvam_request_id": result.request_id,
                "tts_latency_ms": result.latency_ms,
                "total_latency_ms": int((time.monotonic() - started) * 1000),
                "audio_bytes": len(result.audio_bytes),
                "model": self._model,
                "scenario_id": scenario_id,
                "speaker": speaker,
                "pace": pace,
            },
        )

    async def _emit_failure_event(
        self,
        *,
        code: str,
        status_code: int | None,
        scenario_id: str,
    ) -> None:
        """Emit the §C.5 ``tts.failed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        payload: dict[str, Any] = {
            "event": "tts.failed",
            "component": "tts",
            "error_code": code,
            "model": self._model,
            "scenario_id": scenario_id,
        }
        if status_code is not None:
            payload["status_code"] = status_code
        await self._on_event(payload)
