"""Ollama ``gemma4:e4b`` LLM facade (BIBLE §C.2, §H.2, §L).

Sister module to :mod:`app.services.sarvam_stt` / :mod:`app.services.sarvam_tts`
for the third Phase-3 external adapter. The wrapper composes
``livekit.plugins.openai.LLM`` pointed at Ollama's OpenAI-compatible
``/v1`` endpoint (so the LiveKit ``AgentSession`` in Phase 4 can pull the
streaming-capable plugin off :attr:`OllamaLLM.plugin`) and adds the §C.2
NFR plumbing around our own OpenAI-compatible streaming call:

  1. **First-token timeout** — bounded by ``settings.llm_first_token_timeout_ms``
     (8 s per BIBLE §C.2). Captured by ``asyncio.timeout`` around the
     first ``__anext__`` of the SSE stream.
  2. **Total timeout** — bounded by ``settings.llm_total_timeout_ms`` (15 s).
     Wraps the whole streaming exchange so a model that produces a slow
     trickle never blows past the per-turn budget (BIBLE §C.2).
  3. **No mid-stream retries** — BIBLE §C.2 explicitly forbids retrying
     LLM mid-stream ("re-prompt the user instead"). The wrapper therefore
     has no tenacity layer; circuit breaker + timeout + typed error is
     the entire policy.
  4. **Circuit breaker** — hand-rolled in :mod:`app.services._circuit_breaker`,
     5 failures / 30 s → OPEN 60 s → HALF_OPEN.

Streaming surface — :meth:`OllamaLLM.chat_stream` is an async generator
that yields :class:`LLMChunk` for each content delta and a terminal
:class:`LLMResult` carrying the aggregated metadata Phase 4.4 needs for
``model_runs`` persistence (input/output tokens, model revision from
``/api/show``, latency markers). Callers that only need the final
result use :meth:`OllamaLLM.complete`.

Warmup — :meth:`OllamaLLM.warmup` mirrors ``agent/scripts/warmup_ollama.py``
(BIBLE §H.2): a 1-token chat against Ollama's native ``/api/chat`` with
``keep_alive`` so the model stays resident for the next 10 minutes. The
FastAPI lifespan in :mod:`app.http_app` fires this as a background task
so a cold Ollama does not block ``/healthz`` from responding.

Source citations:
    * `Ollama OpenAI compat <https://ollama.com/blog/openai-compatibility>`_
      — ``/v1/chat/completions`` schema + ``stream_options.include_usage``.
    * `Ollama API show <https://github.com/ollama/ollama/blob/main/docs/api.md#show-model-information>`_
      — ``/api/show`` returns ``details`` block + (newer) ``digest`` field.
    * BIBLE §C.2 — timeout + CB policy (single source of truth).
    * BIBLE §H.2 — Ollama / Gemma failure-mode catalog.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx
import openai
import structlog
from livekit.plugins import openai as livekit_openai
from openai.types.chat import ChatCompletionMessageParam

from app.config import Settings
from app.errors import OllamaError
from app.services._circuit_breaker import AsyncCircuitBreaker, CircuitOpenError

__all__ = [
    "EventHook",
    "LLMChunk",
    "LLMResult",
    "OllamaLLM",
    "bootstrap_ollama",
    "get_ollama",
    "shutdown_ollama",
]


_log = structlog.get_logger("app.services.ollama_llm")


# =============================================================================
# Public surface — dataclasses returned from the streaming generator.
# =============================================================================


@dataclass(frozen=True, slots=True)
class LLMChunk:
    """One content delta from the Ollama stream.

    Phase 4 forwards ``delta`` straight into the LiveKit TTS pipeline; Phase
    4.4 also keeps a running concatenation so it can persist the full
    transcript alongside the :class:`LLMResult` token counts.
    """

    delta: str


@dataclass(frozen=True, slots=True)
class LLMResult:
    """Aggregated metadata for the ``model_runs`` row (BIBLE §D.7).

    ``input_tokens`` / ``output_tokens`` come from the final OpenAI usage
    chunk (Ollama emits one when ``stream_options.include_usage=true``);
    they are ``None`` if the upstream omits the usage block on this
    request (best-effort — the row still inserts).

    ``model_revision`` is sourced from Ollama's native ``/api/show``
    (lazy-cached per process). The schema column is ``VARCHAR(128)``;
    when ``/api/show`` exposes a top-level ``digest`` we use it verbatim,
    otherwise we compose a stable identifier from the ``details`` block
    (``family:parameter_size:quantization_level``).
    """

    text: str
    input_tokens: int | None
    output_tokens: int | None
    model_revision: str | None
    request_id: str
    first_token_ms: int
    total_latency_ms: int


# Callback signature for per-call telemetry — Phase 4 wires this to the
# ``events`` table for §C.5 turn-latency histograms.
EventHook = Callable[[dict[str, Any]], Awaitable[None]]


# =============================================================================
# Internals — keep sentinel types out of the public surface.
# =============================================================================


class _FirstTokenTimeout(Exception):
    """Inner-timeout sentinel for the 8-second first-byte deadline.

    Held distinct from the outer ``asyncio.TimeoutError`` (the 15-second
    wall-clock guard) so the wrapper can map the two onto different
    typed-error codes (``ollama_first_token_timeout`` vs
    ``ollama_total_timeout``) without inspecting the active timeout
    scope. The class is private — :class:`OllamaError` is the only thing
    a service-layer caller ever sees.
    """


# =============================================================================
# Wrapper.
# =============================================================================


class OllamaLLM:
    """Composition over inheritance — owns a ``livekit.plugins.openai.LLM``
    plus our own ``openai.AsyncOpenAI`` client for the §C.2-bounded
    streaming path and an ``httpx.AsyncClient`` for the Ollama-native
    endpoints (``/api/show`` for the model revision, ``/api/chat`` for
    warmup).

    Phase 4 consumes :attr:`OllamaLLM.plugin` directly via
    ``AgentSession(llm=…)`` for the LiveKit-integrated streaming flow;
    our :meth:`chat_stream` / :meth:`complete` methods drive the same
    Ollama daemon over a separate ``openai.AsyncOpenAI`` so all the
    timeout / CB / telemetry plumbing has a single, contract-tested home.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: openai.AsyncOpenAI | None = None,
        http_client: httpx.AsyncClient | None = None,
        on_event: EventHook | None = None,
        breaker: AsyncCircuitBreaker | None = None,
    ) -> None:
        """Wire the plugin + OpenAI client + httpx client + breaker.

        ``client`` / ``http_client`` are injectable so the contract test
        can hand in a respx-wired transport without rebuilding the
        wrapper's surface. The defaults match the production policy:

          * The ``openai.AsyncOpenAI`` client is constructed with
            ``max_retries=0`` — BIBLE §C.2 forbids LLM mid-stream
            retries, so the SDK's own retry layer must stay disabled.
          * The httpx timeout on the OpenAI client is generous on
            ``read`` (the first-token deadline is enforced by
            ``asyncio.timeout`` *around* the stream iteration, not by
            httpx — see :meth:`chat_stream`).
          * The Ollama-native ``httpx.AsyncClient`` carries a 30 s
            timeout so ``/api/show`` and ``/api/chat`` warmup survive a
            cold-load Mac (BIBLE §H.2 — cold-load budget is 30 s).
        """
        self._model = settings.ollama_model
        self._base_url = settings.ollama_base_url.rstrip("/")
        self._openai_base = self._base_url + "/v1"
        self._temperature = settings.ollama_temperature
        self._top_p = settings.ollama_top_p
        self._keep_alive = settings.ollama_keep_alive
        self._first_token_timeout_s = settings.llm_first_token_timeout_ms / 1000.0
        self._total_timeout_s = settings.llm_total_timeout_ms / 1000.0
        self._on_event = on_event

        # Phase 4 consumes this via AgentSession(llm=…). The plugin owns
        # its own ``openai.AsyncClient`` internally — we do NOT share the
        # one below because LiveKit's chat() method drives the stream
        # through the agent runtime, where the §C.2 timeout/CB plumbing
        # is wired by the session layer rather than by this wrapper.
        # ``livekit_openai.LLM`` defaults to ``httpx.Timeout(connect=15, read=5)``
        # which is fatal for cold Gemma 4 e4b on a Mac — the read timeout
        # fires on every per-chunk SSE wait, killing the stream at ~5 s.
        # We mirror the §C.2 ``llm_total_timeout_ms`` knob onto the read +
        # pool dimensions so the AgentSession sees the same headroom the
        # wrapper's own ``chat_stream`` already enjoys.
        self._plugin = livekit_openai.LLM(
            model=self._model,
            api_key="ollama",
            base_url=self._openai_base,
            temperature=self._temperature,
            top_p=self._top_p,
            timeout=httpx.Timeout(
                connect=5.0,
                read=self._total_timeout_s,
                write=5.0,
                pool=5.0,
            ),
        )

        # Our own OpenAI-compatible client — drives :meth:`chat_stream` and
        # :meth:`complete`. ``max_retries=0`` because BIBLE §C.2 explicitly
        # forbids retrying LLM mid-stream.
        self._client_owned = client is None
        self._client = client or openai.AsyncOpenAI(
            api_key="ollama",
            base_url=self._openai_base,
            max_retries=0,
            timeout=httpx.Timeout(
                connect=5.0,
                read=self._total_timeout_s,
                write=5.0,
                pool=5.0,
            ),
        )

        # Ollama-native httpx — ``/api/show`` (revision lookup) and
        # ``/api/chat`` (warmup). Bypass the OpenAI compat layer because
        # both endpoints take Ollama-specific request bodies and return
        # Ollama-specific response shapes.
        self._http_owned = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(30.0),
        )

        # Lazy-cached model revision — populated on first call to
        # :meth:`model_revision`. Kept on the instance so the per-turn
        # LLMResult construction doesn't pay the ``/api/show`` round-trip.
        self._model_revision: str | None = None

        # Hand-rolled breaker — matches BIBLE §C.2 verbatim; tests can
        # override for tighter or looser thresholds.
        self._breaker = breaker or AsyncCircuitBreaker(
            failure_threshold=5,
            failure_window_s=30.0,
            open_duration_s=60.0,
            name="ollama-llm",
        )

    # -------------------------------------------------------------------------
    # Read-only accessors.
    # -------------------------------------------------------------------------

    @property
    def plugin(self) -> livekit_openai.LLM:
        """The composed ``livekit.plugins.openai.LLM`` — Phase 4 hands this to ``AgentSession``."""
        return self._plugin

    @property
    def breaker(self) -> AsyncCircuitBreaker:
        """Expose the breaker for ``/metrics`` and structured-log enrichment."""
        return self._breaker

    @property
    def model(self) -> str:
        """The configured Ollama model tag (e.g. ``"gemma4:e4b"``)."""
        return self._model

    # -------------------------------------------------------------------------
    # Lifecycle.
    # -------------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close client(s) we own; tests that inject their own manage the lifecycle."""
        if self._client_owned:
            await self._client.close()
        if self._http_owned:
            await self._http.aclose()
        await self._plugin.aclose()

    # -------------------------------------------------------------------------
    # /api/show — model revision lookup, lazy + cached per process.
    # -------------------------------------------------------------------------

    async def model_revision(self) -> str | None:
        """Fetch the model revision from Ollama's ``/api/show`` (cached).

        Returns the upstream ``digest`` field when present (newer Ollama
        builds expose it at the top level); otherwise composes a stable
        identifier from the ``details`` block —
        ``family:parameter_size:quantization_level`` — so the schema's
        ``model_runs.model_revision`` column (VARCHAR(128)) still tracks
        a meaningful per-variant string for A/B comparisons.

        Failures are non-fatal: we log a warning and return ``None`` so a
        broken ``/api/show`` doesn't block the whole turn from
        persisting. The next call retries (no caching of ``None``).
        """
        if self._model_revision is not None:
            return self._model_revision

        try:
            response = await self._http.post(
                "/api/show",
                json={"name": self._model},
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning(
                "ollama.show.failed",
                model=self._model,
                error=str(exc),
            )
            return None

        # Newer Ollama (>= 0.5.x in late 2025) exposes ``digest`` at the top
        # level of ``/api/show``; older builds only carry ``details``. We
        # prefer the digest when available because it's the same identifier
        # ``/api/tags`` returns (matches §H.2 "Ollama digest" verbatim).
        digest_raw = body.get("digest")
        if isinstance(digest_raw, str) and digest_raw:
            revision = digest_raw
        else:
            details = body.get("details") if isinstance(body, dict) else None
            details = details if isinstance(details, dict) else {}
            parts = [
                str(details.get("family", "")),
                str(details.get("parameter_size", "")),
                str(details.get("quantization_level", "")),
            ]
            revision = ":".join(p for p in parts if p) or self._model

        # VARCHAR(128) — defensively truncate in case Ollama ever returns a
        # very long composite tag.
        revision = revision[:128]
        self._model_revision = revision
        return revision

    # -------------------------------------------------------------------------
    # Warmup — ``/api/chat`` with num_predict=1 + keep_alive=10m.
    # -------------------------------------------------------------------------

    async def warmup(self) -> None:
        """Send a 1-token chat to load the model + log first-byte latency.

        Mirrors ``agent/scripts/warmup_ollama.py`` (BIBLE §H.2):
        ``options.num_predict=1`` minimizes tokens generated;
        ``keep_alive`` pins the model resident for the next 10 minutes
        so the first real user turn does not pay the cold-load cost.

        We use Ollama's native ``/api/chat`` rather than the OpenAI-compat
        ``/v1/chat/completions`` because Ollama's keep-alive control
        lives on the native body (it can be passed through OpenAI compat
        via ``extra_body`` too, but the native path is what the existing
        bare-metal warmup script uses, so cassette comparisons stay
        apples-to-apples).

        Raises :class:`OllamaError` on transport / non-2xx failure so the
        caller can decide whether to short-circuit (the FastAPI lifespan
        treats this as a warning, not a boot blocker — see
        :mod:`app.http_app`).
        """
        started = time.monotonic()
        payload = {
            "model": self._model,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
            "options": {"num_predict": 1},
            "keep_alive": self._keep_alive,
        }
        try:
            response = await self._http.post(
                "/api/chat",
                json=payload,
                timeout=30.0,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _log.error(
                "ollama.warmup.failed",
                model=self._model,
                elapsed_ms=elapsed_ms,
                error=str(exc),
            )
            raise OllamaError(
                f"ollama warmup failed: {exc}",
                code="ollama_warmup_failed",
                cause=exc,
                context={"elapsed_ms": elapsed_ms, "model": self._model},
            ) from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        _log.info(
            "ollama.warmup.ok",
            model=self._model,
            first_byte_ms=elapsed_ms,
            keep_alive=self._keep_alive,
        )

    # -------------------------------------------------------------------------
    # Streaming surface — :meth:`chat_stream` yields LLMChunk + a terminal
    # LLMResult. :meth:`complete` is the non-streaming convenience.
    # -------------------------------------------------------------------------

    async def chat_stream(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        *,
        temperature: float | None = None,
        top_p: float | None = None,
    ) -> AsyncIterator[LLMChunk | LLMResult]:
        """Stream a chat completion; yield :class:`LLMChunk` per content delta.

        After the final content chunk, yields exactly one
        :class:`LLMResult` carrying the aggregated metadata Phase 4.4
        needs for ``model_runs`` persistence. The result is yielded —
        not stashed on the instance — so concurrent callers (parallel
        agents on the same wrapper) never race on per-call state.

        Timeouts are enforced via nested ``asyncio.timeout`` scopes:

          * **outer** (``llm_total_timeout_ms``) bounds the whole call.
          * **inner** (``llm_first_token_timeout_ms``) bounds the wait
            for the first SSE event. A timeout here is mapped onto the
            ``ollama_first_token_timeout`` typed-error code so dashboards
            can distinguish "model never started" from "model stalled
            mid-generation".

        ``temperature`` / ``top_p`` default to the configured profile
        values; Phase 4 may override per-turn (e.g. BIBLE §H.2 "Repetition
        loop → temperature += 0.1").
        """
        # Outer breaker check — short-circuit BEFORE we touch the network.
        try:
            await self._breaker.allow()
        except CircuitOpenError as exc:
            await self._emit_failure_event(code="cb_open", status_code=None)
            raise OllamaError(
                "ollama LLM circuit breaker is OPEN — short-circuiting",
                code="cb_open",
                cause=exc,
                context={"breaker": self._breaker.name},
            ) from exc

        started = time.monotonic()
        first_token_ms = 0
        text_parts: list[str] = []
        request_id = ""
        input_tokens: int | None = None
        output_tokens: int | None = None

        materialised_messages = list(messages)
        effective_temperature = temperature if temperature is not None else self._temperature
        effective_top_p = top_p if top_p is not None else self._top_p

        async def _drive() -> AsyncIterator[LLMChunk]:
            """Inner async generator — yields LLMChunks under the timeout scopes.

            Splitting the timeout-wrapped streaming from the outer envelope
            keeps the ``try/except`` matrix legible: this nested generator
            owns the timeout scopes and stops short of doing any
            ``LLMResult`` book-keeping; the outer ``chat_stream`` body
            consumes its yields and handles error mapping.
            """
            nonlocal first_token_ms, request_id, input_tokens, output_tokens

            # ``asyncio.timeout`` is a Python 3.11+ context manager that
            # cancels the current task once the deadline elapses. Nested
            # timeouts are independent scopes — the inner one raising
            # TimeoutError does NOT auto-fire the outer one (which still
            # has wall-clock budget remaining for the rest of the stream).
            import asyncio  # noqa: PLC0415 — local import keeps the public surface tight

            async with asyncio.timeout(self._total_timeout_s):
                stream = await self._client.chat.completions.create(
                    model=self._model,
                    messages=materialised_messages,
                    stream=True,
                    # ``include_usage=True`` asks Ollama to emit a final
                    # chunk with ``usage.{prompt_tokens, completion_tokens}``.
                    # Supported by Ollama >= 0.5 (memory: locked tech stack
                    # pins Ollama >= 0.20.0 / April 2026).
                    stream_options={"include_usage": True},
                    temperature=effective_temperature,
                    top_p=effective_top_p,
                    # Ollama-specific knob — keeps the model resident
                    # across turns. The OpenAI compat layer passes this
                    # through to the Ollama backend as a top-level field
                    # via ``extra_body``.
                    extra_body={"keep_alive": self._keep_alive},
                )

                stream_iter = stream.__aiter__()

                # First chunk under the 8-second first-byte deadline. The
                # try/except here narrows the timeout-attribution problem:
                # any TimeoutError raised inside this block came from the
                # inner scope (first-token), not from the outer 15-second
                # total budget.
                try:
                    async with asyncio.timeout(self._first_token_timeout_s):
                        first_chunk = await stream_iter.__anext__()
                except TimeoutError as exc:
                    raise _FirstTokenTimeout() from exc

                first_token_ms = int((time.monotonic() - started) * 1000)

                # Process first chunk + remaining chunks under the outer
                # total-time budget.
                for delta_text in _extract_deltas(first_chunk):
                    text_parts.append(delta_text)
                    yield LLMChunk(delta=delta_text)
                if first_chunk.id and not request_id:
                    request_id = first_chunk.id
                if first_chunk.usage is not None:
                    input_tokens = first_chunk.usage.prompt_tokens
                    output_tokens = first_chunk.usage.completion_tokens

                async for chunk in stream_iter:
                    if chunk.id and not request_id:
                        request_id = chunk.id
                    if chunk.usage is not None:
                        input_tokens = chunk.usage.prompt_tokens
                        output_tokens = chunk.usage.completion_tokens
                    for delta_text in _extract_deltas(chunk):
                        text_parts.append(delta_text)
                        yield LLMChunk(delta=delta_text)

        try:
            async for chunk in _drive():
                yield chunk
        except _FirstTokenTimeout as exc:
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="ollama_first_token_timeout",
                status_code=None,
            )
            raise OllamaError(
                f"ollama first-token timeout > {self._first_token_timeout_s}s",
                code="ollama_first_token_timeout",
                cause=exc.__cause__ if isinstance(exc.__cause__, Exception) else None,
                context={"first_token_timeout_s": self._first_token_timeout_s},
            ) from exc
        except TimeoutError as exc:
            # Outer ``asyncio.timeout`` raised: the 15-second wall-clock
            # budget elapsed *after* the first token arrived (otherwise
            # the inner scope would have raised first and routed through
            # the _FirstTokenTimeout arm above).
            await self._breaker.record_failure()
            await self._emit_failure_event(code="ollama_total_timeout", status_code=None)
            raise OllamaError(
                f"ollama total timeout > {self._total_timeout_s}s",
                code="ollama_total_timeout",
                cause=exc,
                context={"total_timeout_s": self._total_timeout_s},
            ) from exc
        except openai.APIStatusError as exc:
            # Non-2xx from the OpenAI compat layer (Ollama 4xx/5xx). The
            # ``status_code`` attribute is set on APIStatusError; we ride
            # it into the envelope so dashboards can slice on it.
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="ollama_api_error",
                status_code=exc.status_code,
            )
            raise OllamaError(
                f"ollama API error ({exc.status_code}): {exc}",
                code="ollama_api_error",
                cause=exc,
                context={"status_code": exc.status_code},
            ) from exc
        except openai.APIError as exc:
            # Catch-all for the OpenAI SDK's own error hierarchy
            # (APIConnectionError, APITimeoutError, etc.).
            await self._breaker.record_failure()
            await self._emit_failure_event(code="ollama_api_error", status_code=None)
            raise OllamaError(
                f"ollama API error: {exc}",
                code="ollama_api_error",
                cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            # Transport-level failures the openai SDK didn't wrap (rare,
            # but defensive — keeps the "never raises raw httpx" invariant
            # tight per BIBLE §C.2).
            await self._breaker.record_failure()
            await self._emit_failure_event(
                code="ollama_transport_error",
                status_code=None,
            )
            raise OllamaError(
                f"ollama transport failure: {exc}",
                code="ollama_transport_error",
                cause=exc,
            ) from exc

        # Success path — breaker bookkeeping, revision lookup, telemetry, and
        # the terminal LLMResult yield. The revision call is best-effort
        # (returns ``None`` on failure) so a flapping ``/api/show`` does not
        # tip a successful turn into the failure arm.
        await self._breaker.record_success()
        revision = await self.model_revision()
        total_latency_ms = int((time.monotonic() - started) * 1000)
        result = LLMResult(
            text="".join(text_parts),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model_revision=revision,
            request_id=request_id,
            first_token_ms=first_token_ms,
            total_latency_ms=total_latency_ms,
        )
        await self._emit_success_event(result)
        yield result

    async def complete(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        *,
        temperature: float | None = None,
        top_p: float | None = None,
    ) -> LLMResult:
        """Drain :meth:`chat_stream` and return the terminal :class:`LLMResult`.

        Convenience for callers that don't need streaming (e.g. batch
        evals, Phase 4.4 unit tests that just want token counts).
        Production Phase 4 uses ``self.plugin`` directly via
        ``AgentSession(llm=…)``, which streams chunks into the LiveKit
        TTS pipeline; this method is for everything else.
        """
        final: LLMResult | None = None
        async for item in self.chat_stream(
            messages,
            temperature=temperature,
            top_p=top_p,
        ):
            if isinstance(item, LLMResult):
                final = item
        if final is None:  # pragma: no cover — chat_stream invariant
            raise OllamaError(
                "ollama chat_stream completed without yielding LLMResult",
                code="ollama_no_result",
            )
        return final

    # -------------------------------------------------------------------------
    # Telemetry hooks — Phase 4 wires these onto ``events`` rows / structlog
    # spans / Prometheus histograms. Stage 3.3 ships with a no-op default so
    # the wrapper is testable in isolation.
    # -------------------------------------------------------------------------

    async def _emit_success_event(self, result: LLMResult) -> None:
        """Emit the §C.5 ``llm.completed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        await self._on_event(
            {
                "event": "llm.completed",
                "component": "llm",
                "model": self._model,
                "model_revision": result.model_revision,
                "request_id": result.request_id,
                "first_token_ms": result.first_token_ms,
                "llm_latency_ms": result.total_latency_ms,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "output_chars": len(result.text),
            },
        )

    async def _emit_failure_event(
        self,
        *,
        code: str,
        status_code: int | None,
    ) -> None:
        """Emit the §C.5 ``llm.failed`` event payload (Phase 4 wires it)."""
        if self._on_event is None:
            return
        payload: dict[str, Any] = {
            "event": "llm.failed",
            "component": "llm",
            "error_code": code,
            "model": self._model,
        }
        if status_code is not None:
            payload["status_code"] = status_code
        await self._on_event(payload)


# =============================================================================
# Helpers.
# =============================================================================


def _extract_deltas(chunk: Any) -> list[str]:
    """Pull non-empty content deltas from one OpenAI streaming chunk.

    Ollama's OpenAI-compat layer occasionally emits chunks whose
    ``choices`` is an empty list (the terminal usage-only chunk) or
    whose ``delta.content`` is ``None`` (the leading role-announcement
    chunk). Filtering both keeps the yielded :class:`LLMChunk` stream
    tight — every yielded chunk carries non-empty text.

    Returns a list rather than yielding directly so the caller can keep
    the LLMResult bookkeeping (request_id / usage) and the chunk yield
    in lockstep — that ordering matters when the final chunk carries
    *both* a closing delta and the usage block.
    """
    deltas: list[str] = []
    for choice in chunk.choices:
        delta = getattr(choice, "delta", None)
        if delta is None:
            continue
        content = getattr(delta, "content", None)
        if isinstance(content, str) and content:
            deltas.append(content)
    return deltas


# =============================================================================
# Module-level singleton — bootstrapped from the FastAPI lifespan; mirrors the
# pattern in ``app.repositories.pg`` + ``app.services.storage`` so all boot
# resources share one composition root.
# =============================================================================


_INSTANCE: OllamaLLM | None = None


def bootstrap_ollama(settings: Settings) -> OllamaLLM:
    """Construct the process-wide :class:`OllamaLLM` and stash it module-level.

    Idempotent: a second call returns the existing instance untouched so
    tests that boot the app twice (or invoke ``bootstrap_ollama``
    directly) don't end up with two ``openai.AsyncOpenAI`` clients
    pointed at the same daemon.

    Constructor does not perform any network I/O — the OpenAI / httpx
    clients build lazily on the first request, and the warmup ping (the
    actual HTTP touch-point) is fired as a background task from the
    lifespan after this call returns.
    """
    global _INSTANCE
    if _INSTANCE is not None:
        return _INSTANCE
    _INSTANCE = OllamaLLM(settings)
    return _INSTANCE


def get_ollama() -> OllamaLLM:
    """Return the singleton :class:`OllamaLLM`; raise if bootstrap never ran.

    Matches the surface of :func:`app.repositories.pg.get_pool` and
    :func:`app.services.storage.get_storage` — a missing bootstrap is a
    programmer error (lifespan skipped a step), not a runtime
    condition, so we surface a typed :class:`OllamaError` rather than
    a None-fall-through into ``AttributeError`` noise downstream.
    """
    if _INSTANCE is None:
        raise OllamaError(
            "ollama service is not bootstrapped — call bootstrap_ollama() "
            "from the FastAPI lifespan before serving requests",
            code="ollama_not_initialised",
        )
    return _INSTANCE


async def shutdown_ollama() -> None:
    """Close client(s) and clear the singleton slot.

    Safe to call when no ollama was bootstrapped — the no-op branch
    keeps the lifespan's ``finally`` block from blowing up when a
    pre-warmup boot failure pre-empted the bootstrap.
    """
    global _INSTANCE
    if _INSTANCE is None:
        return
    await _INSTANCE.aclose()
    _INSTANCE = None
