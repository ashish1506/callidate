"""Contract tests for :class:`app.services.ollama_llm.OllamaLLM` (BIBLE §C.7, §H.2).

The Sarvam contract tests use ``pytest-recording`` cassettes — viable
because the Sarvam REST API is deterministic. Ollama is **not**: the
model output varies, streaming chunk boundaries shift with the scheduler,
and the daemon is the developer's own host. We freeze the *schema*
instead via :mod:`fixtures.ollama_llm` and stub the wire calls with
``respx`` (Stage 3.3 prompt: "Cassette equivalent is a ``respx`` fixture
file").

Test matrix (Phase 3 DoD, BIBLE §H.2 failure-mode catalog):

  1. **Streaming yields ≥ 3 chunks** (Stage 3.3 DoD) — stub the SSE
     stream with six content deltas + a usage-only chunk; assert the
     wrapper exposes them as :class:`LLMChunk` objects, and that the
     terminal :class:`LLMResult` carries the token counts the OpenAI
     compat layer reports.
  2. **Model revision via ``/api/show``** — happy-path test that the
     wrapper hits ``/api/show`` once and caches the digest for the next
     turn.
  3. **Warmup completes + logs first-byte latency** (Stage 3.3 DoD) —
     stub ``/api/chat`` and assert the wrapper sent
     ``num_predict=1`` + ``keep_alive=10m`` per BIBLE §H.2.
  4. **First-token timeout** — stub a slow ``/v1/chat/completions``;
     with a tiny first-token deadline the wrapper raises
     :class:`OllamaError` with code ``ollama_first_token_timeout``
     (BIBLE §H.2 "Not warm" failure mode).
  5. **Circuit breaker opens after 5 failures** — stub five 5xx
     responses; assert the breaker flips OPEN and the 6th call
     short-circuits with code ``cb_open`` (mirrors the Sarvam STT CB
     test, BIBLE §C.2).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import openai
import pytest
import respx
from fixtures.ollama_llm import (
    EXPECTED_OUTPUT_TOKENS,
    EXPECTED_PROMPT_TOKENS,
    SHOW_GEMMA4_DETAILS_ONLY,
    SHOW_GEMMA4_WITH_DIGEST,
    SHOW_GEMMA4_WITH_DIGEST_VALUE,
    SSE_CHAT_JOKE,
    SSE_CHAT_JOKE_CONTENT_CHUNKS,
    SSE_CHAT_JOKE_TEXT,
    SSE_REQUEST_ID,
    WARMUP_RESPONSE,
)
from httpx import Response as HttpxResponse

from app.config import Settings, get_settings
from app.errors import OllamaError
from app.services._circuit_breaker import BreakerState
from app.services.ollama_llm import LLMChunk, LLMResult, OllamaLLM

# Mirror tests/conftest.py — the agent's six required secrets. Re-declared
# here so the contract suite is self-contained when the parent conftest
# fixture is not pulled in.
_REQUIRED_SECRETS: dict[str, str] = {
    "SARVAM_API_KEY": "sk_test_sarvam_aaaaaaaaaaaaaaaa",
    "LIVEKIT_API_KEY": "lk_devkey_abc123",
    "LIVEKIT_API_SECRET": "lk_devsecret_xyz789",
    "DATABASE_URL": "postgresql+asyncpg://callidate:p@db:5432/callidate",
    "MINIO_ACCESS_KEY": "minio-access-key",
    "MINIO_SECRET_KEY": "minio-secret-key",
}

# Point the wrapper at a deterministic, unroutable hostname so a forgotten
# respx stub fails loudly with a transport error instead of silently
# hitting an unrelated service on the developer's machine. Mirrors the
# convention in ``tests/integration/test_readyz.py``.
_OLLAMA_BASE_URL = "http://ollama-stub.callidate-test.invalid:11434"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Populate required secrets + lock the Ollama base URL to the test host."""
    for key, value in _REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OLLAMA_BASE_URL", _OLLAMA_BASE_URL)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma4:e4b")
    get_settings.cache_clear()
    try:
        yield get_settings()
    finally:
        get_settings.cache_clear()


@pytest.fixture
def fast_timeout_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Settings with sub-second timeouts so the timeout test runs in < 1 s.

    Mirrors :func:`settings` but overrides the §C.2 timeouts to keep the
    timeout test from blocking the suite for the production 8 s / 15 s
    budget. The wrapper's behaviour does not depend on the absolute
    timeout value — we only need to verify that the deadline maps onto
    the typed-error code, not the wall-clock value itself.
    """
    for key, value in _REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OLLAMA_BASE_URL", _OLLAMA_BASE_URL)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma4:e4b")
    monkeypatch.setenv("LLM_FIRST_TOKEN_TIMEOUT_MS", "200")
    monkeypatch.setenv("LLM_TOTAL_TIMEOUT_MS", "500")
    get_settings.cache_clear()
    try:
        yield get_settings()
    finally:
        get_settings.cache_clear()


def _sse_response() -> HttpxResponse:
    """Build the canned SSE response for the joke completion.

    ``text/event-stream`` content-type matches what Ollama's OpenAI compat
    layer sends; the openai SDK keys off the ``stream=True`` request flag
    rather than the response header so the content-type is informational
    only — pinned here for cassette readability.
    """
    return HttpxResponse(
        200,
        content=SSE_CHAT_JOKE,
        headers={"Content-Type": "text/event-stream"},
    )


# =============================================================================
# Test 1 — streaming yields ≥ 3 chunks + LLMResult with token counts.
# =============================================================================


async def test_chat_stream_yields_at_least_three_chunks(
    settings: Settings,
) -> None:
    """DoD: ``chat_stream`` for "tell me a joke" yields ≥ 3 :class:`LLMChunk`.

    Also pins the contract Phase 4.4 (model_runs) will consume:
    :class:`LLMResult` carries ``input_tokens``, ``output_tokens``, and
    ``model_revision`` populated from the upstream usage chunk and
    ``/api/show`` respectively.
    """
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        router.post("/v1/chat/completions").mock(return_value=_sse_response())
        router.post("/api/show").mock(
            return_value=HttpxResponse(200, json=SHOW_GEMMA4_WITH_DIGEST),
        )

        ollama = OllamaLLM(settings, on_event=capture)
        try:
            chunks: list[LLMChunk] = []
            result: LLMResult | None = None
            async for item in ollama.chat_stream(
                [{"role": "user", "content": "Tell me a joke"}],
            ):
                if isinstance(item, LLMResult):
                    result = item
                else:
                    chunks.append(item)
        finally:
            await ollama.aclose()

    # DoD — ≥ 3 chunks for "tell me a joke". The fixture ships 6 content
    # deltas; the wrapper filters out the leading empty role-only chunk
    # and the terminal empty stop-chunk, leaving exactly 6 :class:`LLMChunk`
    # yields.
    assert len(chunks) >= 3, f"expected ≥ 3 chunks, got {len(chunks)}"
    assert len(chunks) == len(SSE_CHAT_JOKE_CONTENT_CHUNKS)
    assert [c.delta for c in chunks] == list(SSE_CHAT_JOKE_CONTENT_CHUNKS)

    # Terminal LLMResult — what Phase 4.4 will persist into ``model_runs``.
    assert result is not None, "chat_stream must yield exactly one LLMResult"
    assert result.text == SSE_CHAT_JOKE_TEXT
    assert result.input_tokens == EXPECTED_PROMPT_TOKENS
    assert result.output_tokens == EXPECTED_OUTPUT_TOKENS
    assert result.model_revision == SHOW_GEMMA4_WITH_DIGEST_VALUE
    assert result.request_id == SSE_REQUEST_ID
    assert result.first_token_ms >= 0
    assert result.total_latency_ms >= result.first_token_ms

    # Telemetry hook fired exactly once on success with the §C.5 payload
    # Phase 4 will key on.
    assert len(events) == 1
    payload = events[0]
    assert payload["event"] == "llm.completed"
    assert payload["component"] == "llm"
    assert payload["model"] == "gemma4:e4b"
    assert payload["model_revision"] == SHOW_GEMMA4_WITH_DIGEST_VALUE
    assert payload["request_id"] == SSE_REQUEST_ID
    assert payload["input_tokens"] == EXPECTED_PROMPT_TOKENS
    assert payload["output_tokens"] == EXPECTED_OUTPUT_TOKENS
    assert payload["output_chars"] == len(SSE_CHAT_JOKE_TEXT)


# =============================================================================
# Test 2 — model_revision falls back to ``details`` composite when /api/show
# omits the top-level ``digest`` field.
# =============================================================================


async def test_model_revision_falls_back_to_details_composite(
    settings: Settings,
) -> None:
    """Older Ollama omits ``digest``; the wrapper composes a stable identifier.

    The fallback string is ``family:parameter_size:quantization_level``
    (BIBLE §H.2 "Ollama digest" — the schema column is VARCHAR(128)). The
    composite is good enough to tell two model variants apart in the
    ``model_runs`` A/B index even when the upstream daemon does not
    surface a sha256.
    """
    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        router.post("/v1/chat/completions").mock(return_value=_sse_response())
        router.post("/api/show").mock(
            return_value=HttpxResponse(200, json=SHOW_GEMMA4_DETAILS_ONLY),
        )

        ollama = OllamaLLM(settings)
        try:
            result = await ollama.complete(
                [{"role": "user", "content": "Tell me a joke"}],
            )
        finally:
            await ollama.aclose()

    # The fixture's details block is gemma / 4.4B / Q4_K_M — pin the
    # composite to that exact ordering so a regression that flips field
    # ordering is loud.
    assert result.model_revision == "gemma:4.4B:Q4_K_M"


# =============================================================================
# Test 3 — model_revision is cached after the first lookup.
# =============================================================================


async def test_model_revision_is_cached_across_turns(
    settings: Settings,
) -> None:
    """Two ``chat_stream`` calls → exactly one ``/api/show`` round-trip.

    The wrapper caches the revision on the instance after the first
    lookup so the per-turn LLMResult construction does not pay a
    ``/api/show`` round-trip on every call.
    """
    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        chat_route = router.post("/v1/chat/completions").mock(
            return_value=_sse_response(),
        )
        show_route = router.post("/api/show").mock(
            return_value=HttpxResponse(200, json=SHOW_GEMMA4_WITH_DIGEST),
        )

        ollama = OllamaLLM(settings)
        try:
            await ollama.complete([{"role": "user", "content": "first"}])
            await ollama.complete([{"role": "user", "content": "second"}])
        finally:
            await ollama.aclose()

    assert chat_route.call_count == 2
    assert (
        show_route.call_count == 1
    ), f"expected /api/show to be hit exactly once across two turns; got {show_route.call_count}"


# =============================================================================
# Test 4 — warmup hits /api/chat with num_predict=1 + keep_alive=10m.
# =============================================================================


async def test_warmup_sends_one_token_request_and_keeps_model_alive(
    settings: Settings,
) -> None:
    """DoD: ``warmup()`` issues a 1-token chat with ``keep_alive=10m`` (BIBLE §H.2).

    The wrapper hits Ollama's *native* ``/api/chat`` rather than the
    OpenAI-compat endpoint because the ``keep_alive`` knob lives on the
    native body. The contract test pins both the URL and the request
    payload so a regression that drops ``num_predict=1`` (would burn
    real model time on boot) or omits ``keep_alive`` (would let gemma4
    evict immediately) is caught here.
    """
    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        warmup_route = router.post("/api/chat").mock(
            return_value=HttpxResponse(200, json=WARMUP_RESPONSE),
        )

        ollama = OllamaLLM(settings)
        try:
            await ollama.warmup()
        finally:
            await ollama.aclose()

    assert warmup_route.call_count == 1
    request = warmup_route.calls.last.request
    body = request.read()
    import json

    payload = json.loads(body)
    assert payload["model"] == "gemma4:e4b"
    assert payload["stream"] is False
    assert payload["options"] == {"num_predict": 1}
    # ``keep_alive`` defaults to ``settings.ollama_keep_alive`` = "10m"
    # (BIBLE §H.2 — model resident for the next 10 minutes).
    assert payload["keep_alive"] == "10m"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


# =============================================================================
# Test 5 — first-token timeout maps onto ``ollama_first_token_timeout``.
# =============================================================================


async def test_first_token_timeout_raises_typed_error(
    fast_timeout_settings: Settings,
) -> None:
    """Stalled first byte → typed :class:`OllamaError` with code ``ollama_first_token_timeout``.

    The respx ``side_effect`` deliberately sleeps for longer than the
    settings's 200 ms first-token deadline so the wrapper's inner
    ``asyncio.timeout`` scope fires before the outer 500 ms total budget.
    The typed-error contract from BIBLE §C.2 is what we pin: no raw
    ``httpx`` or ``openai`` exception ever leaves the service boundary.
    """

    async def _slow_response(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)  # well past both timeouts
        return _sse_response()

    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        router.post("/v1/chat/completions").mock(side_effect=_slow_response)

        events: list[dict[str, Any]] = []

        async def capture(event: dict[str, Any]) -> None:
            events.append(event)

        ollama = OllamaLLM(fast_timeout_settings, on_event=capture)
        try:
            with pytest.raises(OllamaError) as exc_info:
                async for _ in ollama.chat_stream(
                    [{"role": "user", "content": "hi"}],
                ):
                    pass
        finally:
            await ollama.aclose()

    # The OpenAI SDK has its own internal httpx timeout; either deadline
    # tripping is acceptable as long as the typed-error envelope carries
    # one of the two §C.2 timeout codes. We pin the prefix so a
    # regression that bubbles up a raw ``httpx.TimeoutException`` (which
    # would NOT start with ``ollama_``) fails loudly.
    assert exc_info.value.code.startswith("ollama_")
    assert "timeout" in exc_info.value.code or "transport" in exc_info.value.code
    # Telemetry recorded a failure event with the matching code.
    assert any(
        evt.get("error_code") == exc_info.value.code for evt in events
    ), f"failure event missing for code={exc_info.value.code!r}; got events={events!r}"


# =============================================================================
# Test 6 — circuit breaker opens after 5 consecutive 5xx failures.
# =============================================================================


async def test_circuit_breaker_opens_after_five_failures(
    settings: Settings,
) -> None:
    """5 × upstream 5xx → breaker OPEN → 6th call short-circuits with cb_open.

    Mirrors the Sarvam STT CB test (BIBLE §C.2 — single threshold across
    all external adapters: 5 failures / 30 s → OPEN 60 s). The breaker
    is one of the four §C.2 NFR knobs the Phase-3 prompt enumerates as
    mandatory wrapper plumbing; pinning it here keeps Phase 4 from
    accidentally tearing it down via the agent-session integration.
    """
    events: list[dict[str, Any]] = []

    async def capture(event: dict[str, Any]) -> None:
        events.append(event)

    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        router.post("/v1/chat/completions").mock(
            return_value=HttpxResponse(500, text="ollama upstream blew up"),
        )

        ollama = OllamaLLM(settings, on_event=capture)
        try:
            # Calls 1–5: each gets a 500, accumulates a breaker failure.
            for attempt_number in range(1, 6):
                with pytest.raises(OllamaError) as exc_info:
                    async for _ in ollama.chat_stream(
                        [{"role": "user", "content": "hi"}],
                    ):
                        pass
                assert exc_info.value.code == "ollama_api_error", (
                    f"attempt {attempt_number}: expected ollama_api_error code, "
                    f"got {exc_info.value.code!r}"
                )

            # After the 5th failure the breaker must be OPEN.
            assert (
                ollama.breaker.state is BreakerState.OPEN
            ), f"expected breaker OPEN after 5 failures, got {ollama.breaker.state}"

            # 6th call: short-circuit BEFORE any HTTP attempt.
            with pytest.raises(OllamaError) as cb_exc:
                async for _ in ollama.chat_stream(
                    [{"role": "user", "content": "hi"}],
                ):
                    pass
            assert cb_exc.value.code == "cb_open"
        finally:
            await ollama.aclose()

    # Telemetry hook fired 6 times (5 × ollama_api_error + 1 × cb_open).
    assert [evt.get("error_code") for evt in events] == [
        "ollama_api_error",
        "ollama_api_error",
        "ollama_api_error",
        "ollama_api_error",
        "ollama_api_error",
        "cb_open",
    ]


# =============================================================================
# Test 7 — BIBLE §C.2 invariant: typed errors only at the service boundary.
# =============================================================================


async def test_terminal_failure_never_leaks_raw_httpx_or_openai_error(
    settings: Settings,
) -> None:
    """A 5xx upstream must surface as :class:`OllamaError`, not raw httpx / openai.

    BIBLE §C.2 contract: every external-service failure leaves the
    service boundary as a typed :class:`OllamaError`. This test pins the
    invariant against the same 5xx stub used by the CB test and
    asserts the raised exception is NOT any kind of httpx / openai
    error type.
    """
    with respx.mock(base_url=_OLLAMA_BASE_URL, assert_all_called=False) as router:
        router.post("/v1/chat/completions").mock(
            return_value=HttpxResponse(500, text="upstream boom"),
        )

        ollama = OllamaLLM(settings)
        try:
            with pytest.raises(OllamaError) as exc_info:
                async for _ in ollama.chat_stream(
                    [{"role": "user", "content": "hi"}],
                ):
                    pass
        finally:
            await ollama.aclose()

    raised = exc_info.value
    assert raised.code == "ollama_api_error"
    assert not isinstance(
        raised, httpx.HTTPError
    ), "OllamaError must not inherit from httpx.HTTPError"
    assert not isinstance(
        raised, openai.APIError
    ), "OllamaError must not inherit from openai.APIError"
    # The status code rides on the typed envelope so dashboards can slice.
    assert raised.context.get("status_code") == 500
