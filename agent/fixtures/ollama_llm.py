"""Respx fixtures for the Ollama LLM contract test (BIBLE §C.7).

Cassette equivalent for :mod:`tests.contract.test_ollama_llm`. Sarvam's
contract tests use ``pytest-recording`` cassettes (YAML files in this
same directory) because the Sarvam REST API is deterministic enough
that one recorded round-trip per scenario captures every wire-level
detail. Ollama is different: the model output varies per run, the
streaming chunk boundaries depend on the inference scheduler, and the
HTTP server is the developer's own host — recording a cassette there
would freeze us against one machine's behaviour.

The fixtures below freeze the **schema** instead — the response shapes
Ollama is contracted to return for the three endpoints the wrapper
touches:

  * ``POST /v1/chat/completions`` — OpenAI-compatible streaming SSE
    with ``stream_options.include_usage=true`` (Ollama >= 0.5 ships the
    final usage chunk). The wrapper yields one :class:`LLMChunk` per
    content delta and one :class:`LLMResult` at the end with the
    aggregated usage block.
  * ``POST /api/show`` — Ollama-native model metadata. The wrapper
    prefers a top-level ``digest`` when present (newer Ollama builds)
    and falls back to a composite of ``details.{family,parameter_size,
    quantization_level}`` otherwise — both code paths are covered by
    the contract test via two distinct fixtures.
  * ``POST /api/chat`` — Ollama-native warmup endpoint. The 1-token
    response shape is the canonical one the existing
    ``scripts/warmup_ollama.py`` script consumes (BIBLE §H.2).
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "EXPECTED_OUTPUT_TOKENS",
    "EXPECTED_PROMPT_TOKENS",
    "SHOW_GEMMA4_DETAILS_ONLY",
    "SHOW_GEMMA4_WITH_DIGEST",
    "SHOW_GEMMA4_WITH_DIGEST_VALUE",
    "SSE_CHAT_JOKE",
    "SSE_CHAT_JOKE_CONTENT_CHUNKS",
    "SSE_CHAT_JOKE_TEXT",
    "SSE_REQUEST_ID",
    "WARMUP_RESPONSE",
]


# =============================================================================
# Streaming chat completion fixture — "Tell me a joke" → 6 content chunks +
# 1 usage chunk + DONE. Mirrors the wire shape Ollama emits for OpenAI-compat
# streaming with ``stream_options.include_usage=true``.
# =============================================================================


# The id is what the wrapper exposes as :attr:`LLMResult.request_id`.
SSE_REQUEST_ID = "chatcmpl-ollama-joke-1"

# The six content deltas combine into the joke body. We expose them as a tuple
# so the test can assert both "≥ 3 chunks" (the DoD) and exact reassembly.
SSE_CHAT_JOKE_CONTENT_CHUNKS: tuple[str, ...] = (
    "Why ",
    "did ",
    "the chicken ",
    "cross ",
    "the ",
    "road?",
)

SSE_CHAT_JOKE_TEXT: str = "".join(SSE_CHAT_JOKE_CONTENT_CHUNKS)

# Usage block keys — Ollama mirrors OpenAI's naming for the compat layer.
EXPECTED_PROMPT_TOKENS = 12
EXPECTED_OUTPUT_TOKENS = 6


def _sse_event(payload_json: str) -> bytes:
    """Frame ``payload_json`` as one SSE ``data: …\\n\\n`` event."""
    return f"data: {payload_json}\n\n".encode()


def _chunk_envelope(
    *,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> str:
    """Build one OpenAI-format streaming chunk as compact JSON.

    A real Ollama chunk also carries ``object="chat.completion.chunk"`` and
    a ``created`` timestamp; we pin them here so the wrapper sees a
    schema-faithful payload (the openai SDK will tolerate missing fields
    but the contract test treats the schema as part of what we're
    verifying — Phase 4.4 will count tokens off this exact shape).
    """
    import json

    chunk: dict[str, Any] = {
        "id": SSE_REQUEST_ID,
        "object": "chat.completion.chunk",
        "created": 1717100000,
        "model": "gemma4:e4b",
    }
    choices: list[dict[str, Any]] = []
    if delta is not None or finish_reason is not None:
        choices.append({"index": 0, "delta": delta or {}, "finish_reason": finish_reason})
    chunk["choices"] = choices
    if usage is not None:
        chunk["usage"] = usage
    return json.dumps(chunk, separators=(",", ":"))


def _build_chat_sse() -> bytes:
    """Compose the canonical SSE byte stream for the joke completion.

    Order of events Ollama emits in OpenAI-compat streaming mode:

      1. leading chunk with ``delta.role="assistant"`` and empty content
         (the SDK uses this to set up the choice object; the wrapper
         filters out empty deltas via :func:`_extract_deltas`).
      2. one chunk per content delta.
      3. terminal chunk with ``finish_reason="stop"`` and empty delta.
      4. usage-only chunk (``choices=[]``, ``usage={…}``) when
         ``include_usage=true``.
      5. ``data: [DONE]\\n\\n`` sentinel.
    """
    events: list[bytes] = []

    # 1. Leading role chunk.
    events.append(_sse_event(_chunk_envelope(delta={"role": "assistant", "content": ""})))

    # 2. Content deltas.
    for delta in SSE_CHAT_JOKE_CONTENT_CHUNKS:
        events.append(_sse_event(_chunk_envelope(delta={"content": delta})))

    # 3. Terminal stop chunk.
    events.append(_sse_event(_chunk_envelope(delta={}, finish_reason="stop")))

    # 4. Usage-only chunk.
    events.append(
        _sse_event(
            _chunk_envelope(
                usage={
                    "prompt_tokens": EXPECTED_PROMPT_TOKENS,
                    "completion_tokens": EXPECTED_OUTPUT_TOKENS,
                    "total_tokens": EXPECTED_PROMPT_TOKENS + EXPECTED_OUTPUT_TOKENS,
                },
            ),
        ),
    )

    # 5. Stream terminator.
    events.append(b"data: [DONE]\n\n")

    return b"".join(events)


SSE_CHAT_JOKE: bytes = _build_chat_sse()


# =============================================================================
# /api/show fixtures — two variants to exercise both digest-extraction paths.
# =============================================================================


# Newer Ollama exposes a top-level ``digest`` field; the wrapper prefers it.
SHOW_GEMMA4_WITH_DIGEST_VALUE = (
    "sha256:e4babcdef0123456789abcdef0123456789abcdef0123456789abcdef01234567"
)

SHOW_GEMMA4_WITH_DIGEST: dict[str, Any] = {
    "license": "Gemma Terms of Use",
    "modelfile": "FROM gemma4:e4b\n",
    "parameters": 'stop "<end_of_turn>"\nstop "<start_of_turn>"\n',
    "template": "<start_of_turn>user\n{{ .Prompt }}<end_of_turn>",
    "details": {
        "parent_model": "",
        "format": "gguf",
        "family": "gemma",
        "families": ["gemma"],
        "parameter_size": "4.4B",
        "quantization_level": "Q4_K_M",
    },
    "model_info": {
        "general.architecture": "gemma",
        "general.parameter_count": 4_400_000_000,
    },
    "digest": SHOW_GEMMA4_WITH_DIGEST_VALUE,
}


# Older Ollama omits ``digest``; the wrapper falls back to the composite
# ``family:parameter_size:quantization_level`` identifier.
SHOW_GEMMA4_DETAILS_ONLY: dict[str, Any] = {
    "license": "Gemma Terms of Use",
    "modelfile": "FROM gemma4:e4b\n",
    "parameters": 'stop "<end_of_turn>"\n',
    "template": "<start_of_turn>user\n{{ .Prompt }}<end_of_turn>",
    "details": {
        "parent_model": "",
        "format": "gguf",
        "family": "gemma",
        "families": ["gemma"],
        "parameter_size": "4.4B",
        "quantization_level": "Q4_K_M",
    },
    "model_info": {
        "general.architecture": "gemma",
        "general.parameter_count": 4_400_000_000,
    },
}


# =============================================================================
# /api/chat warmup fixture — the 1-token response Ollama returns for
# ``num_predict=1`` with ``stream=false``.
# =============================================================================


WARMUP_RESPONSE: dict[str, Any] = {
    "model": "gemma4:e4b",
    "created_at": "2026-05-22T12:00:00Z",
    "message": {"role": "assistant", "content": "Hi"},
    "done": True,
    "done_reason": "length",
    # Nanosecond fields Ollama populates on every chat response — the
    # warmup helper script reads them to surface load/prompt/eval timings.
    "load_duration": 250_000_000,
    "prompt_eval_count": 1,
    "prompt_eval_duration": 10_000_000,
    "eval_count": 1,
    "eval_duration": 5_000_000,
    "total_duration": 280_000_000,
}
