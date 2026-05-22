#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 4 gate (BIBLE §G).
#
# Phase 4 acceptance (BIBLE §G): 3-turn Hinglish conversation persists
# fully; warm p95 ≤ 1.8 s; one forced-failure test → dead-letter entry.
#
# The full gate lands incrementally as Stages 4.1–4.6 land their slices.
# Stage 4.4 (per-turn persistence) introduces the meat of the contract —
# the bullet checked below — and the later stages add latency
# instrumentation (4.5) and the dead-letter producer (4.6).
#
# Stage 4.4 checks:
#   1. ruff + mypy clean on the new modules.
#   2. Unit suite green: ``tests/unit/test_persistence.py``.
#   3. Integration suite green:
#      ``tests/integration/test_persistence.py`` — drives a real
#      Postgres + MinIO via testcontainers and asserts the DoD row
#      counts (3 turns + 3 model_runs + ≥ 18 events + 6 MinIO objects).
#
# Exit:
#   0 — every check passed.
#   1 — one or more checks failed; the script prints every failure
#       before exiting so a single run reports the full delta.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "${REPO_ROOT}"

exit_code=0

ok()   { printf "  [  ok  ] %s\n" "$*"; }
fail() { printf "  [ FAIL ] %s\n" "$*" >&2; exit_code=1; }
skip() { printf "  [ skip ] %s\n" "$*"; }
hdr()  { printf "\n%s\n" "$*"; }

printf "verify-phase-4 — Voice pipeline + per-turn persistence gate (BIBLE §G)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"

# -----------------------------------------------------------------------------
# 1. Ruff + mypy on the agent package. Phase 2 already enforces these for
#    the broader codebase; we re-run here so a stage that lands ahead of
#    the full phase-2 gate still has its lint/typecheck verified locally.
# -----------------------------------------------------------------------------
hdr "ruff (agent)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed — install with \`curl -LsSf https://astral.sh/uv/install.sh | sh\`"
elif (cd agent && uv run ruff check . >/tmp/callidate-ruff.log 2>&1); then
    ok "ruff check clean"
else
    fail "ruff reported issues — see /tmp/callidate-ruff.log"
    sed 's/^/         /' /tmp/callidate-ruff.log >&2
fi

hdr "mypy (agent)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif uv --project agent run mypy agent >/tmp/callidate-mypy.log 2>&1; then
    ok "mypy clean"
else
    fail "mypy reported issues — see /tmp/callidate-mypy.log"
    sed 's/^/         /' /tmp/callidate-mypy.log >&2
fi

# -----------------------------------------------------------------------------
# 2. Persistence unit suite — fakes only; fast (<1 s on warm cache).
#
# Pins:
#   * the 7 canonical event types fire per turn (BIBLE §C.5),
#   * the §4.4 MinIO key shape ``audio/{conv}/{idx}/{side}.{ext}``,
#   * the dead-letter routing on storage / persist failures,
#   * the LiveKit 1.5 wiring (``user_input_transcribed`` →
#     ``stt.completed``, ``metrics_collected`` dispatch, etc.).
# -----------------------------------------------------------------------------
hdr "persistence unit tests"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif (cd agent && uv run pytest tests/unit/test_persistence.py -q \
        >/tmp/callidate-persist-unit.log 2>&1); then
    pass_count="$(grep -cE 'PASSED|passed' /tmp/callidate-persist-unit.log || echo 0)"
    ok "persistence unit suite green"
else
    fail "persistence unit suite failed — see /tmp/callidate-persist-unit.log"
    tail -40 /tmp/callidate-persist-unit.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# 3. DoD integration smoke — 3 turns → 3 turns + 3 model_runs + ≥ 18 events
#    + 6 MinIO objects. Spins up Postgres 16 + MinIO via testcontainers
#    so the assertion runs against the same image pin the dev stack uses
#    (BIBLE §C.7).
#
# The test takes ~5–10 s on warm container images; CI runners that don't
# allow container exec can ``SKIP_PHASE_4_INTEGRATION=1`` to bypass.
# -----------------------------------------------------------------------------
hdr "persistence integration (3-turn DoD smoke)"
if [[ "${SKIP_PHASE_4_INTEGRATION:-0}" = "1" ]]; then
    skip "SKIP_PHASE_4_INTEGRATION=1 set — integration smoke skipped"
elif ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif ! command -v docker >/dev/null 2>&1 && ! command -v podman >/dev/null 2>&1; then
    skip "no docker/podman — testcontainers cannot launch Postgres + MinIO"
elif (cd agent && uv run pytest tests/integration/test_persistence.py -q \
        >/tmp/callidate-persist-int.log 2>&1); then
    ok "DoD row counts: 3 turns + 3 model_runs + ≥ 18 events + 6 MinIO objects"
else
    fail "DoD smoke failed — see /tmp/callidate-persist-int.log"
    tail -60 /tmp/callidate-persist-int.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# 4. Phase 4.5 — latency histograms.
#
# Two assertions matter here:
#   (a) the persister populates ``callidate_turn_latency_ms`` for each
#       of the 4 BIBLE §C.5 components ({stt, llm, tts, total}) once a
#       turn flushes — exercised by the unit & integration suites above;
#   (b) the warm-path p95 over 5 sample turns stays ≤ 1800 ms, parsed
#       from the same /metrics text the Prometheus scraper would see.
#
# The 5-turn p95 check runs as a pytest invocation rather than a live
# ``curl http://localhost:8080/metrics`` so the gate is hermetic — a
# developer doesn't have to remember to ``docker-compose up`` first,
# and CI doesn't have to keep a long-lived agent process alive across
# the verify step.
# -----------------------------------------------------------------------------
hdr "latency instrumentation (Phase 4.5)"
if ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif (cd agent && uv run pytest \
        tests/unit/test_persistence.py::test_persister_records_turn_latency_histograms_for_each_component \
        tests/unit/test_persistence.py::test_persister_warm_p95_within_budget_over_five_turns \
        tests/unit/test_persistence.py::test_persister_logs_warning_when_total_exceeds_budget \
        -q >/tmp/callidate-phase4-5.log 2>&1); then
    ok "TURN_LATENCY: 4-component buckets populated; warm p95 ≤ 1800 ms over 5 turns"
else
    fail "Phase 4.5 latency gates failed — see /tmp/callidate-phase4-5.log"
    tail -40 /tmp/callidate-phase4-5.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# 5. Phase 4.6 — dead-letter producer + JSONL fallback + periodic reconciler.
#
# DoD (PROMPTS §4.6): forced Postgres unavailability mid-turn → JSONL line at
# ``/var/log/callidate/failed_turns.jsonl`` → restore DB → reconciler inserts
# → JSONL empty → ``failed_turns`` table has the entry.
#
# The integration test simulates "Postgres unavailable" with a toggleable
# repo wrapper (raises ``RepositoryError`` from inside ``append``) so the
# gate stays hermetic — no ``docker pause`` of the testcontainer required —
# and exercises the same broad-except branch the §H.3 ``InterfaceError`` /
# ``PostgresError`` would land on in prod.
# -----------------------------------------------------------------------------
hdr "dead-letter pattern (Phase 4.6)"
if [[ "${SKIP_PHASE_4_INTEGRATION:-0}" = "1" ]]; then
    skip "SKIP_PHASE_4_INTEGRATION=1 set — dead-letter integration skipped"
elif ! command -v uv >/dev/null 2>&1; then
    fail "uv not installed"
elif ! command -v docker >/dev/null 2>&1 && ! command -v podman >/dev/null 2>&1; then
    skip "no docker/podman — testcontainers cannot launch Postgres"
elif (cd agent && uv run pytest tests/integration/test_dead_letter.py -q \
        >/tmp/callidate-deadletter.log 2>&1); then
    ok "forced PG outage → JSONL → reconcile → failed_turns round-trip"
else
    fail "dead-letter integration failed — see /tmp/callidate-deadletter.log"
    tail -60 /tmp/callidate-deadletter.log | sed 's/^/         /' >&2
fi

# -----------------------------------------------------------------------------
# Summary.
# -----------------------------------------------------------------------------
printf "\n"
if (( exit_code == 0 )); then
    printf "verify-phase-4: PASS\n"
else
    printf "verify-phase-4: FAIL\n" >&2
fi
exit "${exit_code}"
