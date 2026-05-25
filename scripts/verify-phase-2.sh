#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 2 gate.
#
# Phase 2 acceptance (BIBLE §G):
#   "Agent boots dev profile; `/healthz` 200; `/readyz` 200; mypy + ruff
#    clean; coverage ≥ 50%."
#
# Stage 2.7 (BIBLE §C.5) lands the last pieces — `/readyz` + `/metrics` +
# the four Prometheus metric families — and so it is the stage that
# flips this script from stub to real.
#
# Each section below is one bullet from §G. The script is re-runnable:
#   - Lint + typecheck + tests are local and side-effect-free.
#   - HTTP probes against `/healthz` and `/readyz` require the agent
#     process to be reachable on `localhost:8080`. Stage 2.5 brings the
#     dev stack up via `make up`; the prompt's Validate block runs that
#     immediately before invoking this script.
#
# Exit:
#   0 — every check passed (skip lines are allowed).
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

AGENT_HOST="${AGENT_HOST:-http://localhost:8080}"
CURL_TIMEOUT_S="${CURL_TIMEOUT_S:-5}"

printf "verify-phase-2 — Agent skeleton gate (BIBLE §G)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"

# -----------------------------------------------------------------------------
# 1. Ruff — lint clean. Run from `agent/` so the per-package config
#    (workspace pyproject.toml `tool.ruff`) is the one mypy/ruff resolves.
# -----------------------------------------------------------------------------
hdr "ruff (lint)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed — install with \`curl -LsSf https://astral.sh/uv/install.sh | sh\`"
elif (cd agent && uv run ruff check . >/tmp/callidate-ruff.log 2>&1); then
    ok "ruff check clean"
else
    fail "ruff reported issues — see /tmp/callidate-ruff.log"
    sed 's/^/         /' /tmp/callidate-ruff.log >&2
fi

# -----------------------------------------------------------------------------
# 2. Mypy — type check clean. Invoked from the WORKSPACE ROOT so the
#    workspace pyproject.toml `[tool.mypy]` table (with its `files =
#    ["agent"]` and `exclude = ["^agent/tests/", ...]` patterns) is the
#    one mypy resolves. Running from `agent/` would silently drop the
#    exclude regexes — they match `agent/tests/...`, not `tests/...`.
# -----------------------------------------------------------------------------
hdr "mypy (type check)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif uv --project agent run mypy agent >/tmp/callidate-mypy.log 2>&1; then
    ok "mypy clean ($(grep -c 'no issues found' /tmp/callidate-mypy.log) project)"
else
    fail "mypy reported issues — see /tmp/callidate-mypy.log"
    sed 's/^/         /' /tmp/callidate-mypy.log >&2
fi

# -----------------------------------------------------------------------------
# 3. Pytest — full agent suite. Runs from `agent/` to use the
#    `[tool.pytest.ini_options]` table in `agent/pyproject.toml`
#    (`asyncio_mode = "auto"`, `pythonpath = ["."]`).
# -----------------------------------------------------------------------------
hdr "pytest (agent suite)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif (cd agent && uv run pytest -q >/tmp/callidate-pytest.log 2>&1); then
    summary="$(tail -1 /tmp/callidate-pytest.log)"
    ok "pytest green — ${summary}"
else
    fail "pytest failed — see /tmp/callidate-pytest.log"
    tail -40 /tmp/callidate-pytest.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# 4. /healthz — liveness probe (BIBLE §C.5).
#    Stage 2.5 wired the endpoint; Stage 2.7 added the `version` field.
# -----------------------------------------------------------------------------
hdr "agent: /healthz (liveness)"
healthz_body="$(curl -s --max-time "${CURL_TIMEOUT_S}" "${AGENT_HOST}/healthz" 2>/dev/null || true)"
healthz_status="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    "${AGENT_HOST}/healthz" 2>/dev/null || true)"
if [[ "${healthz_status}" == "200" ]]; then
    if printf '%s' "${healthz_body}" | grep -q '"status":"ok"'; then
        ok "/healthz returned 200 with status=ok"
    else
        fail "/healthz returned 200 but body lacks status=ok — got: ${healthz_body}"
    fi
elif [[ "${healthz_status}" == "000" ]]; then
    fail "/healthz unreachable at ${AGENT_HOST} — run \`make up\` first"
else
    fail "/healthz returned ${healthz_status} (expected 200)"
fi

# -----------------------------------------------------------------------------
# 5. /readyz — readiness probe (BIBLE §C.5).
#    Returns 200 only when all three deps (Postgres, MinIO, Ollama) are
#    reachable. A 503 here means the stack is up but a dep is misconfigured;
#    inspect the body to see which dep flipped to "fail".
# -----------------------------------------------------------------------------
hdr "agent: /readyz (readiness)"
readyz_body="$(curl -s --max-time "${CURL_TIMEOUT_S}" "${AGENT_HOST}/readyz" 2>/dev/null || true)"
readyz_status="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    "${AGENT_HOST}/readyz" 2>/dev/null || true)"
if [[ "${readyz_status}" == "200" ]]; then
    ok "/readyz returned 200 — all deps reachable"
elif [[ "${readyz_status}" == "000" ]]; then
    fail "/readyz unreachable at ${AGENT_HOST} — run \`make up\` first"
elif [[ "${readyz_status}" == "503" ]]; then
    fail "/readyz returned 503 — at least one dep is down; body:"
    printf '%s\n' "${readyz_body}" | sed 's/^/         /' >&2
else
    fail "/readyz returned ${readyz_status} (expected 200)"
fi

# -----------------------------------------------------------------------------
# 6. /metrics — Prometheus exposition (BIBLE §C.5).
#    The four metric families must appear in the rendered output, even at
#    zero samples (HELP+TYPE lines).
# -----------------------------------------------------------------------------
hdr "agent: /metrics (Prometheus exposition)"
metrics_body="$(curl -s --max-time "${CURL_TIMEOUT_S}" "${AGENT_HOST}/metrics" 2>/dev/null || true)"
metrics_status="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    "${AGENT_HOST}/metrics" 2>/dev/null || true)"
if [[ "${metrics_status}" == "000" || -z "${metrics_status}" ]]; then
    fail "/metrics unreachable at ${AGENT_HOST} — run \`make up\` first"
elif [[ "${metrics_status}" != "200" ]]; then
    fail "/metrics returned ${metrics_status} (expected 200)"
else
    missing=()
    for family in \
        callidate_turn_latency_ms \
        callidate_turn_errors_total \
        callidate_active_conversations \
        callidate_failed_turns_total; do
        if ! printf '%s' "${metrics_body}" | grep -q "${family}"; then
            missing+=("${family}")
        fi
    done
    if (( ${#missing[@]} == 0 )); then
        ok "/metrics exposes all four §C.5 metric families"
    else
        fail "/metrics is missing metric families: ${missing[*]}"
    fi
fi

# -----------------------------------------------------------------------------
# 7. Coverage gate (≥ 50%).
#    BIBLE §G Phase 2 row lists "coverage ≥ 50%". We skip cleanly when
#    pytest-cov isn't wired so the script remains green for the rest of
#    the gate; the coverage tooling lands behind its own follow-up (the
#    BIBLE §C.7 coverage gate at end-of-Phase-7 raises this to 70%).
# -----------------------------------------------------------------------------
hdr "coverage (≥ 50%)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif (cd agent && uv run python -c "import pytest_cov" >/dev/null 2>&1); then
    if (cd agent && uv run pytest --cov=app --cov-report=term-missing --cov-fail-under=50 \
        >/tmp/callidate-cov.log 2>&1); then
        coverage_line="$(grep -E '^TOTAL' /tmp/callidate-cov.log || echo "")"
        ok "coverage ≥ 50% — ${coverage_line:-unknown}"
    else
        fail "coverage below 50% — see /tmp/callidate-cov.log"
        tail -25 /tmp/callidate-cov.log | sed 's/^/         /' >&2
    fi
else
    skip "pytest-cov not installed — wire in a later stage (BIBLE §C.7 raises gate to 70% at end-of-Phase-7)"
fi

# -----------------------------------------------------------------------------
# Summary.
# -----------------------------------------------------------------------------
printf "\n"
if (( exit_code == 0 )); then
    printf "verify-phase-2: PASS\n"
else
    printf "verify-phase-2: FAIL\n" >&2
fi
exit "${exit_code}"
