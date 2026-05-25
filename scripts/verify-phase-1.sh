#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 1 gate.
#
# This script is the executable form of the Stage 1.5 DoD (BIBLE §G):
#   - Ollama daemon reachable on http://127.0.0.1:11434.
#   - `ollama list` includes `gemma4:e4b` (or `gemma4:e2b` on a 16 GB Mac
#     when the fallback was used).
#   - `make warmup` returns in < 30 s, the wall-clock budget BIBLE §I Risk 3
#     stakes the memory-pressure mitigation against.
#
# Stages 1.1–1.4 (compose stack, schema, MinIO, LiveKit) extend this script
# in later commits; each adds its own header block and helpers. Today the
# script only asserts the Ollama half of the Phase 1 gate because that is
# what Stage 1.5 landed. Run `make up && make health` separately to confirm
# the rest of the topology — that path is already wired (BIBLE §C.5).
#
# Exit:
#   0 — every check passed.
#   1 — one or more checks failed; the script prints every failure before
#       exiting so a single run reports the full delta.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "${REPO_ROOT}"

exit_code=0

ok()   { printf "  [  ok  ] %s\n" "$*"; }
fail() { printf "  [ FAIL ] %s\n" "$*" >&2; exit_code=1; }
hdr()  { printf "\n%s\n" "$*"; }

OLLAMA_HOST="${OLLAMA_HOST:-http://127.0.0.1:11434}"
WARMUP_BUDGET_SECONDS="${WARMUP_BUDGET_SECONDS:-30}"

printf "verify-phase-1 — Stage 1.5 (Ollama + gemma4:e4b) gate (BIBLE §G)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"

# -----------------------------------------------------------------------------
# 1. Ollama daemon reachable.
# -----------------------------------------------------------------------------
hdr "ollama daemon"
if ! command -v ollama >/dev/null 2>&1; then
    fail "ollama binary not on PATH — run \`brew install ollama\` or install Ollama.app"
elif ! curl -fsS --max-time 3 "${OLLAMA_HOST}/api/tags" >/dev/null 2>&1; then
    fail "daemon unreachable at ${OLLAMA_HOST} — start with \`ollama serve &\`"
else
    ok "daemon reachable at ${OLLAMA_HOST}"
fi

# -----------------------------------------------------------------------------
# 2. gemma4:e4b (or e2b fallback) is pulled.
#
# Capture `ollama list` into a variable rather than piping into `grep -q`
# below — `grep -q` exits on first match, which closes the pipe and kills
# `ollama` with SIGPIPE. Combined with `pipefail` this would make every
# match look like a miss, even when the model is clearly present.
# -----------------------------------------------------------------------------
hdr "model registry"
if ! command -v ollama >/dev/null 2>&1; then
    fail "ollama binary missing — cannot enumerate models"
elif ! listing="$(ollama list 2>&1)"; then
    fail "\`ollama list\` failed: ${listing}"
elif grep -q '^gemma4:e4b' <<<"${listing}"; then
    ok "gemma4:e4b present"
elif grep -q '^gemma4:e2b' <<<"${listing}"; then
    ok "gemma4:e2b present (small-memory fallback per BIBLE §I Risk 3)"
else
    fail "neither gemma4:e4b nor gemma4:e2b in \`ollama list\` — run \`make pull-model\`"
fi

# -----------------------------------------------------------------------------
# 3. Warmup wall-clock < 30 s (BIBLE §I Risk 3).
#    Run the script directly rather than via `make warmup` so this gate works
#    even when uv is offline; the script only uses the Python stdlib.
# -----------------------------------------------------------------------------
hdr "warmup latency (< ${WARMUP_BUDGET_SECONDS}s)"
warmup_log="$(mktemp -t callidate-warmup.XXXXXX.log)"
trap 'rm -f "${warmup_log}"' EXIT
start_s=$(date +%s)
if python3 agent/scripts/warmup_ollama.py >"${warmup_log}" 2>&1; then
    elapsed_s=$(( $(date +%s) - start_s ))
    if (( elapsed_s <= WARMUP_BUDGET_SECONDS )); then
        ok "warmup completed in ${elapsed_s}s"
    else
        fail "warmup completed in ${elapsed_s}s — budget is ${WARMUP_BUDGET_SECONDS}s (BIBLE §I Risk 3)"
        sed 's/^/         /' "${warmup_log}" >&2
    fi
else
    fail "warmup script exited non-zero — see log:"
    sed 's/^/         /' "${warmup_log}" >&2
fi

# -----------------------------------------------------------------------------
# Summary.
# -----------------------------------------------------------------------------
printf "\n"
if (( exit_code == 0 )); then
    printf "verify-phase-1: PASS\n"
else
    printf "verify-phase-1: FAIL\n" >&2
fi
exit "${exit_code}"
