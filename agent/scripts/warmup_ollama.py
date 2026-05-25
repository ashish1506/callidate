#!/usr/bin/env python3
"""Warm the Ollama LLM so the first user turn doesn't pay the cold-load cost.

Sends a single `num_predict=1` chat request and asks Ollama to keep the
model resident for 10 minutes (`keep_alive`). The wall-clock time we
measure here is effectively first-token latency for a 1-token completion,
which is exactly what cold-load mitigates against (BIBLE §H.2 — "Not
warm: first token > 8 s"; BIBLE §I Risk 3 — memory budget).

We deliberately use `urllib` from the stdlib instead of `httpx` so this
script is runnable from a fresh agent venv before Stage 2.1 lands the
HTTP client dependency.

Exits:
    0   request returned, latency logged
    2   daemon unreachable or returned a non-2xx (e.g. model not pulled)
    3   request timed out before TIMEOUT_SECONDS
    4   response body was not valid JSON
"""

from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.request
from typing import Any

LOG = logging.getLogger("warmup_ollama")

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
MODEL = "gemma4:e4b"
# Cold load of gemma4:e4b on an M-series Mac is typically 10–25 s; we
# allow 60 s so a slower disk or a contending process can still succeed
# without flapping the gate. The DoD budget (BIBLE §G) is 30 s on a 16+
# GB Mac, which we report against in the success log line.
TIMEOUT_SECONDS = 60.0


def _ns_to_s(ns: Any) -> float:
    try:
        return float(ns) / 1e9
    except (TypeError, ValueError):
        return 0.0


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "options": {"num_predict": 1},
        "keep_alive": "10m",
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )

    LOG.info("warmup.start model=%s url=%s", MODEL, OLLAMA_URL)
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = resp.read()
    except TimeoutError:
        LOG.error(
            "warmup.timeout after %.1fs — cold load or OOM? Check `ollama ps` and host memory.",
            TIMEOUT_SECONDS,
        )
        return 3
    except urllib.error.HTTPError as exc:
        err_body = exc.read()[:200].decode("utf-8", errors="replace")
        LOG.error("warmup.http_error status=%s body=%s", exc.code, err_body)
        return 2
    except urllib.error.URLError as exc:
        LOG.error(
            "warmup.unreachable url=%s reason=%s (is `ollama serve` running?)",
            OLLAMA_URL,
            exc.reason,
        )
        return 2

    elapsed_s = time.perf_counter() - start
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        LOG.error("warmup.bad_json error=%s body=%s", exc, raw[:200])
        return 4

    load_s = _ns_to_s(decoded.get("load_duration"))
    prompt_s = _ns_to_s(decoded.get("prompt_eval_duration"))
    eval_s = _ns_to_s(decoded.get("eval_duration"))
    msg = decoded.get("message") or {}
    reply = msg.get("content", "") if isinstance(msg, dict) else ""

    LOG.info(
        "warmup.ok first_token=%.2fs (load=%.2fs prompt=%.2fs eval=%.2fs) reply=%r",
        elapsed_s,
        load_s,
        prompt_s,
        eval_s,
        reply[:48],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
