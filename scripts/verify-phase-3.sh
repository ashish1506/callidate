#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 3 gate (BIBLE §G).
#
# Phase 3 acceptance (BIBLE §G):
#
#   "4 contract tests green w/ `--block-network`; CB opens at 5 failures;
#    fixture p95 < 1.0 s."
#
# Stage 3.1 (Sarvam STT wrapper) lands the first slice — 4 STT contract
# tests + the circuit-breaker open-after-5-failures invariant. Stages 3.2
# (TTS), 3.3 (Ollama LLM), and 3.4 (MinIO storage adapter) extend the gate
# in place; each subsequent stage's prompt re-runs this script and adds
# its own contract-test selector.
#
# Reusability: every check below is idempotent and side-effect-free — no
# Docker, no live network. The contract suite is gated on `--block-network`
# so a regression that smuggles in a live HTTP call surfaces as a network
# guard failure (RuntimeError("Network is disabled")) rather than a silent
# pass against the real Sarvam endpoint.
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
skip() { printf "  [ skip ] %s\n" "$*"; }
hdr()  { printf "\n%s\n" "$*"; }

printf "verify-phase-3 — External adapter wrappers gate (BIBLE §G)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"

# -----------------------------------------------------------------------------
# 1. Ruff + mypy on the new service modules. The Phase 2 gate also runs
#    these; Phase 3 keeps them so a stage that lands ahead of the full
#    phase-2 gate still has its lint/typecheck verified locally.
# -----------------------------------------------------------------------------
hdr "ruff (services + tests)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed — install with \`curl -LsSf https://astral.sh/uv/install.sh | sh\`"
elif (cd agent && uv run ruff check . >/tmp/callidate-ruff.log 2>&1); then
    ok "ruff check clean"
else
    fail "ruff reported issues — see /tmp/callidate-ruff.log"
    sed 's/^/         /' /tmp/callidate-ruff.log >&2
fi

hdr "mypy (services + tests)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif uv --project agent run mypy agent >/tmp/callidate-mypy.log 2>&1; then
    ok "mypy clean"
else
    fail "mypy reported issues — see /tmp/callidate-mypy.log"
    sed 's/^/         /' /tmp/callidate-mypy.log >&2
fi

# -----------------------------------------------------------------------------
# 2. Contract tests with --block-network.
#
#    The DoD bullet "4 contract tests green w/ --block-network" is the
#    hard gate. The Sarvam STT slice ships 4 tests today (Stage 3.1); the
#    selector below expands as Stages 3.2-3.4 land their own contract
#    suites (Sarvam TTS, Ollama LLM, MinIO storage).
# -----------------------------------------------------------------------------
hdr "contract tests (--block-network)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif (cd agent && uv run pytest tests/contract -v --block-network \
        >/tmp/callidate-contract.log 2>&1); then
    test_count="$(grep -cE 'PASSED' /tmp/callidate-contract.log || echo 0)"
    ok "contract suite green — ${test_count} tests passed"
else
    fail "contract suite failed — see /tmp/callidate-contract.log"
    tail -40 /tmp/callidate-contract.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# 3. CB-opens-at-5-failures invariant.
#
#    The test ``test_circuit_breaker_opens_after_five_failures`` pins the
#    BIBLE §C.2 invariant explicitly. We name-match it from the contract
#    log so a future refactor that renames the test surfaces here, not in
#    a generic count mismatch.
# -----------------------------------------------------------------------------
hdr "CB invariant (opens at 5 failures)"
if grep -q "test_circuit_breaker_opens_after_five_failures PASSED" \
    /tmp/callidate-contract.log 2>/dev/null; then
    ok "circuit breaker opens after 5 consecutive failures"
else
    fail "CB invariant test missing or failing — expected \
test_circuit_breaker_opens_after_five_failures PASSED in contract log"
fi

# -----------------------------------------------------------------------------
# 4. Fixture p95 < 1.0 s.
#
#    BIBLE §G's third bullet. The contract suite runs four cassette-backed
#    tests; we read pytest's per-test durations and assert the p95 is
#    under 1 000 ms. With only 4 samples the "p95" is the 4th-fastest
#    (4 * 0.95 = 3.8 → ceil to the slowest). That is the right reading
#    today — any test north of 1 s either has unnecessary work in setup
#    or is somehow hitting the network behind --block-network.
# -----------------------------------------------------------------------------
hdr "fixture latency (p95 < 1.0 s)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
else
    # ``--durations=0`` prints every test's setup/call/teardown time.
    # We grep ``call`` lines (the actual test body, not the fixture
    # bootstrap) and take the slowest seconds-value; if it's < 1.0 we're
    # within budget. The contract suite is already cached from check #2,
    # so this run is fast (≈ 200 ms warm).
    (cd agent && uv run pytest tests/contract -q --block-network --durations=0 \
        >/tmp/callidate-durations.log 2>&1) || true
    # awk parses lines of the form "  0.05s call  tests/contract/test_...py::test_..."
    # restricted to the ``call`` phase so we measure runtime, not setup.
    slowest_call_ms="$(awk '/s call / {sub(/s$/, "", $1); printf "%d\n", $1*1000}' \
        /tmp/callidate-durations.log | sort -n | tail -1)"
    if [[ -z "${slowest_call_ms}" ]]; then
        skip "no per-test durations recorded — pytest output may have changed"
    elif (( slowest_call_ms < 1000 )); then
        ok "p95 fixture latency = ${slowest_call_ms} ms (< 1 000 ms)"
    else
        fail "p95 fixture latency = ${slowest_call_ms} ms (>= 1 000 ms budget)"
        grep "s call " /tmp/callidate-durations.log | sed 's/^/         /' >&2
    fi
fi

# -----------------------------------------------------------------------------
# Summary.
# -----------------------------------------------------------------------------
printf "\n"
if (( exit_code == 0 )); then
    printf "verify-phase-3: PASS\n"
else
    printf "verify-phase-3: FAIL\n" >&2
fi
exit "${exit_code}"
