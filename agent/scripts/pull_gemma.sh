#!/usr/bin/env bash
# =============================================================================
# Callidate — Ollama model bootstrap (Stage 1.5).
#
# Pulls the Hinglish LLM that the agent runs against. Ollama itself is a
# native macOS daemon (BIBLE §B.1 — local topology); we deliberately do not
# containerize it because the Metal GPU is only reachable from a native
# process and the docker-desktop port-forward adds ~50 ms per inference.
#
# Default model is `gemma4:e4b` (~9.6 GB, BIBLE §A). Pass `--small` on a
# 16 GB Mac under memory pressure to fall back to `gemma4:e2b` (~7.2 GB,
# documented as the OOM mitigation in BIBLE §I — Risk 3).
#
# The script is idempotent: a second invocation when the model is already
# resident is a no-op (the `ollama list` check below). This matters because
# `make pull-model` is part of the quick-start docs and devs will run it
# repeatedly.
# =============================================================================
set -euo pipefail

MODEL="gemma4:e4b"
case "${1:-}" in
    "")        ;;
    --small)   MODEL="gemma4:e2b" ;;
    -h|--help)
        cat <<'EOF'
Usage: pull_gemma.sh [--small]

  (no flag)   Pull gemma4:e4b (~9.6 GB, default).
  --small     Pull gemma4:e2b (~7.2 GB, fallback for 16 GB Macs).
EOF
        exit 0
        ;;
    *)
        echo "[pull_gemma] unknown argument: $1 (try --help)" >&2
        exit 2
        ;;
esac

if ! command -v ollama >/dev/null 2>&1; then
    echo "[pull_gemma] ollama not found on PATH. Install with: brew install ollama" >&2
    exit 1
fi

if ! ollama list >/dev/null 2>&1; then
    echo "[pull_gemma] ollama daemon unreachable. Start it with: ollama serve &" >&2
    exit 1
fi

# Idempotency: `ollama list` prints `NAME  ID  SIZE  MODIFIED` with names
# anchored to the start of each row, so a line-anchored grep is reliable.
# Capture the listing into a variable rather than piping into `grep -q`
# directly: `grep -q` exits the moment it finds a match, which closes the
# pipe early; `ollama list` is then killed with SIGPIPE (rc=141), and with
# `pipefail` the whole pipeline reports failure — making the check look
# like a miss on every run after the first.
listing="$(ollama list)"
if grep -q "^${MODEL}" <<<"${listing}"; then
    echo "[pull_gemma] ${MODEL} already present — skipping pull"
else
    echo "[pull_gemma] pulling ${MODEL} (this can take several minutes on first run)…"
    ollama pull "${MODEL}"
fi

echo
ollama list
