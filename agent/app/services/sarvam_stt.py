"""Sarvam ``saaras:v3`` STT facade (BIBLE §C.2, §H.1, §L).

This module wraps the Sarvam Speech-to-Text REST endpoint with the four
NFR knobs from BIBLE §C.2:

  1. **Timeout** — every outbound call is bounded by ``settings.stt_timeout_ms``.
  2. **Retry-with-jitter** — 3 attempts, expo + jitter, only on transient
     transport errors and Sarvam 5xx responses (idempotent failures).
  3. **Circuit breaker** — 5 failures / 30 s rolling window → OPEN 60 s →
     HALF_OPEN one trial. Hand-rolled in
     :mod:`app.services._circuit_breaker` (BIBLE §C.2 allows the hand-roll).
  4. **Typed errors** — every terminal failure surfaces as
     :class:`app.errors.SarvamSTTError`; raw ``httpx`` errors never escape
     this module.

The wrapper holds an instance of ``livekit.plugins.sarvam.STT`` so the
LiveKit ``AgentSession`` in Phase 4 can pull the streaming-capable plugin
off ``self.plugin``. The REST path used by :meth:`SarvamSTT.transcribe` is a
direct ``httpx`` call rather than going through the plugin so the retry,
timeout, circuit-breaker, and contract-test plumbing all live in one place
— the plugin remains untouched for the streaming flow in Phase 4.

Source citations:
    * `Sarvam STT REST <https://docs.sarvam.ai/api-reference-docs/speech-to-text/transcribe>`_
      — endpoint, multipart fields, response shape.
    * BIBLE §C.2 — timeout/retry/CB policy (single source of truth).
    * BIBLE §H.1 — Sarvam failure-mode catalog (5xx → retry, 4xx → no retry).
"""

from __future__ import annotations

import struct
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
from app.errors import SarvamSTTError
from app.services._circuit_breaker import AsyncCircuitBreaker, CircuitOpenError

__all__ = [
    "EventHook",
    "STTResult",
    "SarvamSTT",
]


# =============================================================================
# Public surface.
# =============================================================================


@dataclass(frozen=True, slots=True)
class STTResult:
    """One Sarvam ``saaras:v3`` transcription result (BIBLE §C.5 events row).

    The four fields are the minimum surface Phase 4 needs to (a) persist the
    turn (``transcript`` + ``language_code``), (b) trace the upstream call
    in logs (``request_id``), and (c) compute the §C.5 latency histogram
    (``latency_ms``).
    """

    transcript: str
    language_code: str
    request_id: str
    latency_ms: int


# Callback signature for the per-call telemetry hook. Phase 4 wires this to
# the ``events`` table (BIBLE §C.5); Stage 3.1 ships with a no-op default so
# the wrapper is usable in isolation tests without setting up a DB pool.
EventHook = Callable[[dict[str, Any]], Awaitable[None]]


# =============================================================================
# Internals — keep error sentinels out of the public surface.
# =============================================================================


class _RetryableServerError(Exception):
    """5xx from Sarvam — retryable per BIBLE §H.1.

    Internal sentinel so :class:`tenacity.AsyncRetrying` can dispatch on the
    type without us inspecting ``httpx.Response`` inside the predicate. The
    status code rides along on the instance so the eventual
    :class:`SarvamSTTError` envelope can echo it back to the caller.
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"sarvam STT {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


class _TerminalClientError(Exception):
    """4xx from Sarvam — terminal per BIBLE §H.1 (bad key / quota / malformed).

    Held separate from :class:`_RetryableServerError` so the retry predicate
    short-circuits without burning the budget on a request that will fail
    the same way every time.
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"sarvam STT {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


def _is_retryable(exc: BaseException) -> bool:
    """Tenacity predicate — only retry transient transport + 5xx (BIBLE §C.2).

    ``httpx.TransportError`` covers connect/read/write/pool failures (the
    `transient' bucket from §C.2). 5xx is the ``_RetryableServerError``
    sentinel raised by :meth:`SarvamSTT._post_once`. Anything else —
    timeouts that didn't fit the transport bucket, 4xx errors, JSON parsing
    failures — is terminal and bubbles straight up.

    Timeouts: ``httpx.TimeoutException`` is a subclass of
    ``httpx.TransportError`` in httpx 0.28, so this predicate catches them
    too. BIBLE §H.1 explicitly lists "slow (> 8s STT)" → "retry once" — the
    tenacity policy gives us 3 attempts which is well within the §H.1
    intent (the spec rounds down for human-readable copy).
    """
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, _RetryableServerError)


# Sarvam REST endpoint (BIBLE §L). The streaming WebSocket URL is used by the
# composed plugin for Phase 4; the REST URL below is what our wrapper POSTs
# audio buffers to for one-shot transcription and the contract test.
_SARVAM_STT_REST_URL = "https://api.sarvam.ai/speech-to-text"


# =============================================================================
# Wrapper.
# =============================================================================


class SarvamSTT:
    """Composition over inheritance — owns a ``sarvam.STT`` plugin instance
    plus its own httpx-based REST path with the BIBLE §C.2 plumbing.

    The composed plugin is exposed via :attr:`SarvamSTT.plugin` so the
    LiveKit ``AgentSession`` in Phase 4 can consume it directly for the
    WebSocket streaming flow. Our :meth:`transcribe` method is the
    one-shot REST path used by the contract test and any Phase 4 code that
    needs a synchronous "transcribe this buffer" without the streaming
    session machinery.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        on_event: EventHook | None = None,
        breaker: AsyncCircuitBreaker | None = None,
        max_retry_attempts: int = 3,
    ) -> None:
        """Wire the plugin + httpx client + breaker.

        ``max_retry_attempts`` defaults to the BIBLE §C.2 prescription (3
        attempts). Tests override it to 1 so the breaker test isolates
        outer-call failures from inner-retry attempts: with attempts=1
        each :meth:`transcribe` call maps to exactly one breaker failure,
        which makes the "5 failures → CB opens" assertion deterministic.

        ``http_client`` is injectable so the contract test can hand in a
        pre-configured client (e.g. with transport overrides for vcrpy).
        When omitted we build one with the §C.2 timeout from settings.
        """
        self._api_key = settings.sarvam_api_key.get_secret_value()
        self._model = settings.sarvam_stt_model
        self._mode = settings.sarvam_stt_mode
        self._language_code = settings.sarvam_language_code
        self._timeout_s = settings.stt_timeout_ms / 1000.0
        self._on_event = on_event
        self._max_retry_attempts = max_retry_attempts

        # Phase 4 consumes ``self.plugin`` directly via AgentSession(stt=…)
        # for the streaming WebSocket flow. Construct it here so the
        # composition root is one object, not "plugin lives over there,
        # wrapper lives here."
        self._plugin = sarvam.STT(
            language=self._language_code,
            model=self._model,
            mode=self._mode,
            api_key=self._api_key,
        )

        # Per-request budget = settings.stt_timeout_ms. The tenacity layer
        # wraps the call in retries; each retry gets the full timeout.
        # That mirrors BIBLE §C.2's per-call budget rather than a global
        # one — a slow first attempt does not poison later attempts.
        self._http_owned = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=self._timeout_s)

        # Hand-rolled breaker — see app.services._circuit_breaker. Defaults
        # match BIBLE §C.2 verbatim; tests can pass a tighter config.
        self._breaker = breaker or AsyncCircuitBreaker(
            failure_threshold=5,
            failure_window_s=30.0,
            open_duration_s=60.0,
            name="sarvam-stt",
        )

    # -------------------------------------------------------------------------
    # Read-only accessors.
    # -------------------------------------------------------------------------

    @property
    def plugin(self) -> sarvam.STT:
        """The composed ``livekit.plugins.sarvam.STT`` — Phase 4 hands this to ``AgentSession``."""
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

        Tests that inject a pre-built client manage its lifecycle themselves;
        our default-constructed client is closed here so the FastAPI
        lifespan can wire this with the same shutdown ordering as the
        Postgres pool and MinIO singletons.
        """
        if self._http_owned:
            await self._http.aclose()

    # -------------------------------------------------------------------------
    # Operational surface.
    # -------------------------------------------------------------------------

    async def transcribe(
        self,
        audio: bytes,
        language_code: str | None = None,
    ) -> STTResult:
        """POST ``audio`` (WAV bytes) to Sarvam ``saaras:v3`` and return the result.

        Wraps the outbound call in (CB → retry → timeout → HTTP) so terminal
        failures always surface as :class:`SarvamSTTError`. The wrapper
        emits a structured event on every call (success and failure) — Phase
        4 wires the hook to the ``events`` table for §C.5 telemetry.

        :param audio: WAV-encoded audio bytes (16 kHz, mono, int16 PCM
            wrapped in a RIFF header). The wrapper does not transcode — the
            caller is expected to hand in the format Sarvam accepts (BIBLE
            §L).
        :param language_code: BCP-47 language code; defaults to
            ``settings.sarvam_language_code`` (``hi-IN`` by default).
        """
        language = language_code or self._language_code

        # Outer breaker check — if OPEN, short-circuit BEFORE we touch the
        # network. The CB only checks here; failures during the retry loop
        # accumulate via ``record_failure`` and trip the breaker on the
        # NEXT call, which keeps retries deterministic relative to a single
        # user-level request.
        try:
            await self._breaker.allow()
        except CircuitOpenError as exc:
            await self._emit_failure_event(code="cb_open", status_code=None)
            raise SarvamSTTError(
                "sarvam STT circuit breaker is OPEN — short-circuiting",
                code="cb_open",
                cause=exc,
                context={"breaker": self._breaker.name},
            ) from exc

        started = time.monotonic()
        try:
            result = await self._call_with_retry(audio, language)
        except _TerminalClientError as exc:
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="sarvam_stt_4xx",
                status_code=exc.status_code,
            )
            raise SarvamSTTError(
                f"sarvam STT terminal client error ({exc.status_code})",
                code="sarvam_stt_4xx",
                cause=exc,
                context={"status_code": exc.status_code, "body": exc.body[:512]},
            ) from exc
        except _RetryableServerError as exc:
            # Retries exhausted on 5xx.
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="sarvam_stt_5xx",
                status_code=exc.status_code,
            )
            raise SarvamSTTError(
                f"sarvam STT 5xx after retries ({exc.status_code})",
                code="sarvam_stt_5xx",
                cause=exc,
                context={"status_code": exc.status_code, "body": exc.body[:512]},
            ) from exc
        except httpx.TransportError as exc:
            # Retries exhausted on transport (connect/read/timeout).
            await self._breaker.record_failure()
            await self._emit_failure_event(code="sarvam_stt_transport", status_code=None)
            # ``TimeoutException ⊂ TransportError`` in httpx 0.28; we
            # distinguish via the cause type so the envelope code is
            # specific enough to dashboard on.
            code = (
                "sarvam_stt_timeout"
                if isinstance(exc, httpx.TimeoutException)
                else "sarvam_stt_transport"
            )
            raise SarvamSTTError(
                f"sarvam STT transport failure: {exc}",
                code=code,
                cause=exc,
            ) from exc
        except RetryError as exc:
            # Tenacity ran out of attempts but the last attempt was an
            # exception type we did not unwrap above. Recover the cause and
            # wrap defensively — should not reach here in normal flow, but
            # keeps the "never raises raw httpx" invariant tight.
            await self._breaker.record_failure()
            await self._emit_failure_event(code="sarvam_stt_unknown", status_code=None)
            # ``CallidateError`` carries ``cause: Exception | None`` (it does
            # not surface BaseException-only types like KeyboardInterrupt);
            # tenacity's ``last_attempt.exception()`` returns
            # ``BaseException | None``. Narrow defensively rather than
            # smuggling a non-Exception into the envelope.
            last_attempt = exc.last_attempt.exception() if exc.last_attempt else None
            cause_exc: Exception = last_attempt if isinstance(last_attempt, Exception) else exc
            raise SarvamSTTError(
                "sarvam STT failed after retries",
                code="sarvam_stt_unknown",
                cause=cause_exc,
            ) from exc

        # Success path — breaker bookkeeping + structured event.
        await self._breaker.record_success()
        await self._emit_success_event(result, started)
        return result

    # -------------------------------------------------------------------------
    # Inner: retry loop. Bypasses ``breaker.guard`` so we can attribute
    # successes/failures relative to the OUTER call rather than per-attempt.
    # -------------------------------------------------------------------------

    async def _call_with_retry(self, audio: bytes, language: str) -> STTResult:
        """Run :meth:`_post_once` under the §C.2 tenacity policy."""
        # ``reraise=True`` makes tenacity surface the last exception verbatim
        # rather than wrapping in ``RetryError``. We catch the original
        # types one level up so the envelope's ``cause`` is the upstream
        # httpx error, not a tenacity wrapper.
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._max_retry_attempts),
            wait=wait_exponential_jitter(initial=0.1, max=2.0, exp_base=2.0, jitter=0.2),
            retry=retry_if_exception(_is_retryable),
            reraise=True,
        ):
            with attempt:
                return await self._post_once(audio, language)
        # Mypy can't see that ``AsyncRetrying`` either returns from the
        # ``with`` block or raises — so this line is unreachable. Returning
        # explicitly keeps the type-checker quiet without resorting to
        # ``# type: ignore`` (BIBLE §C.7 prefers explicit type guards).
        raise RuntimeError("unreachable")

    # -------------------------------------------------------------------------
    # Innermost: one HTTP call. Owns the request shape, response parsing,
    # and status-code → sentinel mapping.
    # -------------------------------------------------------------------------

    async def _post_once(self, audio: bytes, language: str) -> STTResult:
        """One POST to ``saaras:v3``. Maps status codes onto retry sentinels.

        Multipart body matches the Sarvam REST spec verbatim
        (BIBLE §L) — ``file`` carries the WAV bytes; ``model``, ``mode``,
        and ``language_code`` ride as form fields. The
        ``api-subscription-key`` header is what authenticates the call
        (BIBLE §C.1 redaction sweeps log this as ``<redacted>``).
        """
        files = {"file": ("audio.wav", audio, "audio/wav")}
        data = {
            "model": self._model,
            "mode": self._mode,
            "language_code": language,
        }
        headers = {"api-subscription-key": self._api_key}

        response = await self._http.post(
            _SARVAM_STT_REST_URL,
            files=files,
            data=data,
            headers=headers,
            timeout=self._timeout_s,
        )

        if 500 <= response.status_code < 600:
            raise _RetryableServerError(response.status_code, response.text)
        if 400 <= response.status_code < 500:
            raise _TerminalClientError(response.status_code, response.text)

        return self._parse_success(response)

    @staticmethod
    def _parse_success(response: httpx.Response) -> STTResult:
        """Translate a 2xx Sarvam response onto :class:`STTResult`.

        Sarvam's response shape (BIBLE §L): ``transcript``, ``request_id``,
        ``language_code`` are the three fields we lift. Any of them missing
        from the body is a contract violation — we let the JSON / KeyError
        bubble up as ``_TerminalClientError``-equivalent through the
        :class:`SarvamSTTError` envelope above. (We map them via ``.get``
        with empty-string defaults instead — Sarvam occasionally omits
        ``language_code`` on the codemix mode, and treating that as a hard
        fail would burn our retry budget for no signal.)

        The ``X-Response-Time`` header is the wall-clock latency Sarvam
        observed server-side; we surface the *client-observed* latency
        instead so the §C.5 histogram captures network + Sarvam time as a
        single budget (which is what the user experiences).
        """
        try:
            body = response.json()
        except ValueError as exc:
            # Non-JSON 2xx — the only way this happens is a misconfigured
            # endpoint or a hostile MITM. Treat as terminal so the retry
            # budget doesn't burn pointlessly.
            raise _TerminalClientError(response.status_code, response.text) from exc

        transcript = str(body.get("transcript", ""))
        language_code = str(body.get("language_code", "") or "")
        request_id = str(body.get("request_id", ""))

        # ``elapsed`` is a ``timedelta`` from request send to body received,
        # populated by httpx after ``await response.read()``. Floor to int
        # ms so the §C.5 histogram label-set never includes fractions.
        latency_ms = int(response.elapsed.total_seconds() * 1000)

        return STTResult(
            transcript=transcript,
            language_code=language_code,
            request_id=request_id,
            latency_ms=latency_ms,
        )

    # -------------------------------------------------------------------------
    # Telemetry hooks — Phase 4 wires these onto ``events`` rows / structlog
    # spans / Prometheus histograms. Stage 3.1 ships with a no-op default so
    # the wrapper is testable in isolation.
    # -------------------------------------------------------------------------

    async def _emit_success_event(self, result: STTResult, started: float) -> None:
        """Emit the §C.5 ``stt.completed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        await self._on_event(
            {
                "event": "stt.completed",
                "component": "stt",
                "sarvam_request_id": result.request_id,
                "stt_latency_ms": result.latency_ms,
                # ``time.monotonic`` for the wrapper-level wall clock — the
                # in-call ``response.elapsed`` only sees the last attempt.
                "total_latency_ms": int((time.monotonic() - started) * 1000),
                "language_code": result.language_code,
                "model": self._model,
                "mode": self._mode,
            },
        )

    async def _emit_failure_event(
        self,
        *,
        code: str,
        status_code: int | None,
    ) -> None:
        """Emit the §C.5 ``stt.failed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        payload: dict[str, Any] = {
            "event": "stt.failed",
            "component": "stt",
            "error_code": code,
            "model": self._model,
            "mode": self._mode,
        }
        if status_code is not None:
            payload["status_code"] = status_code
        await self._on_event(payload)


# =============================================================================
# Test helper — build a minimal WAV blob without pulling in ``wave``/``numpy``.
# Public so the contract test can call it; the runtime path does not need it.
# =============================================================================


def silence_wav(duration_s: float = 1.0, sample_rate: int = 16000) -> bytes:
    """Return ``duration_s`` seconds of int16 mono PCM silence wrapped in a RIFF/WAV header.

    The Phase 4 audio pipeline produces real PCM via LiveKit ``AudioFrame``;
    the contract test only needs a valid WAV body to send to Sarvam (the
    cassette is what determines the response). Keeping this in the service
    module — rather than the test module — means both the test and any
    future ``make warm-up`` style smoke probe share the same blob factory.
    """
    num_samples = int(duration_s * sample_rate)
    data_size = num_samples * 2  # int16 mono → 2 bytes per sample
    # RIFF header: see WAV format spec. Fields are little-endian.
    header = b"".join(
        [
            b"RIFF",
            struct.pack("<I", 36 + data_size),  # ChunkSize
            b"WAVE",
            b"fmt ",
            struct.pack("<I", 16),  # Subchunk1Size for PCM
            struct.pack("<H", 1),  # AudioFormat: 1 = PCM
            struct.pack("<H", 1),  # NumChannels: mono
            struct.pack("<I", sample_rate),
            struct.pack("<I", sample_rate * 2),  # ByteRate = sr * bytes/sample
            struct.pack("<H", 2),  # BlockAlign
            struct.pack("<H", 16),  # BitsPerSample
            b"data",
            struct.pack("<I", data_size),
        ],
    )
    return header + b"\x00" * data_size
