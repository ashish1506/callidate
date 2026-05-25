#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 7 gate (== v1-local DONE).
#
# Phase 7 acceptance (BIBLE §G row 7, §F Phase 7.6):
#   "4 prompts loaded; prompt_version pinned; 12-item smoke checklist
#    passes; turn p95 ≤ 1.8 s warm; export produces valid JSONL."
#
# This script asserts the **programmable subset** of the 12-item smoke
# checklist (docs/RUNBOOK.md#smoke-test):
#
#   * Item  1 — Fresh `make up && make pull-model && make warmup`
#               left the stack healthy and the gemma4:e4b model present.
#               (The < 5 min wall-clock is enforced by the developer's
#                stopwatch; we only check the *post-conditions* of the
#                sequence so this script does NOT call `make clean` —
#                that would destroy the smoke conversations.)
#   * Item  6 — 4 conversations live in the conversations table
#               (proxy for "each appears in /admin", which is what the
#                tester confirms by eye).
#   * Item 10 — `make export` produces a valid JSONL artifact carrying
#               the §6.4 metadata block on every line, with at least
#               one line per scenario.
#   * Item 11 — psql counts: 4 conversations, 12 turns, 12 model_runs,
#               4 prompt_versions, ≥ 72 events (BIBLE §C.5 puts the
#               floor at 6 telemetry events per turn).
#
# Items 2, 3, 4, 5, 7, 8, 9, 12 are inherently observational (browser
# UX, subjective latency, log eyeballing) — those stay in the
# checklist and `make smoke` collects the sign-off.
#
# Run *after* the smoke conversations have been recorded; if the DB is
# empty the script fails fast with a clear "no smoke data yet" message.
#
# Exit:
#   0 — every programmable assertion passed.
#   1 — one or more failed; all failures are reported before exit.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "${REPO_ROOT}"

exit_code=0

ok()   { printf "  [  ok  ] %s\n" "$*"; }
fail() { printf "  [ FAIL ] %s\n" "$*" >&2; exit_code=1; }
skip() { printf "  [ skip ] %s\n" "$*"; }
hdr()  { printf "\n%s\n" "$*"; }

# -----------------------------------------------------------------------------
# Knobs — mirror the Makefile so a developer can override one value
# without copying the whole compose invocation.
# -----------------------------------------------------------------------------
ENV_PROFILE="${ENV:-dev}"
COMPOSE_BASE="infra/compose/docker-compose.yml"
COMPOSE_OVERRIDE="infra/compose/docker-compose.${ENV_PROFILE}.yml"
COMPOSE_ENV_FLAGS=(--env-file .env --env-file ".env.${ENV_PROFILE}")
if [[ -f ".env.${ENV_PROFILE}.local" ]]; then
    COMPOSE_ENV_FLAGS+=(--env-file ".env.${ENV_PROFILE}.local")
fi
COMPOSE=(docker compose "${COMPOSE_ENV_FLAGS[@]}" -f "${COMPOSE_BASE}" -f "${COMPOSE_OVERRIDE}")

PG_USER="${POSTGRES_USER:-callidate}"
PG_DB="${POSTGRES_DB:-callidate}"
AGENT_HOST="${AGENT_HOST:-http://localhost:8080}"
WEB_HOST="${WEB_HOST:-http://localhost:3000}"
OLLAMA_HOST="${OLLAMA_HOST:-http://127.0.0.1:11434}"
CURL_TIMEOUT_S="${CURL_TIMEOUT_S:-5}"

# Expected smoke fixture sizes (4 scenarios × 3 turns).
EXP_CONVOS=4
EXP_TURNS=12
EXP_MODEL_RUNS=12
EXP_PROMPT_VERSIONS=4
MIN_EVENTS=72

# Pretty-print a heredoc'd SQL string and return its single-cell numeric
# result. Postgres prints integers literally; we strip whitespace so the
# value compares cleanly against the bash-side expected count.
psql_count() {
    local sql="$1"
    "${COMPOSE[@]}" exec -T postgres \
        psql -U "${PG_USER}" -d "${PG_DB}" -t -A -c "${sql}" 2>/dev/null \
        | tr -d '[:space:]'
}

printf "verify-phase-7 — v1-local smoke gate (BIBLE §G row 7, §F Phase 7.6)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"
printf "Compose profile: %s\n" "${ENV_PROFILE}"

# -----------------------------------------------------------------------------
# Pre-flight — docker reachable, compose stack defined.
# -----------------------------------------------------------------------------
hdr "pre-flight"
if ! command -v docker >/dev/null 2>&1; then
    fail "docker not on PATH — install Docker Desktop or OrbStack"
    printf "\nverify-phase-7: FAIL (docker required)\n" >&2
    exit 1
fi
if [[ ! -f "${COMPOSE_BASE}" || ! -f "${COMPOSE_OVERRIDE}" ]]; then
    fail "compose files missing: ${COMPOSE_BASE} / ${COMPOSE_OVERRIDE}"
    printf "\nverify-phase-7: FAIL (compose stack not defined)\n" >&2
    exit 1
fi
ok "docker + compose files present (profile ${ENV_PROFILE})"

# =============================================================================
# Item 1 — Stack health (post-condition of the `make up && pull-model &&
#          warmup` chain). Wall-clock < 5 min is the developer's stopwatch
#          read on item 1 of the checklist; we only verify the outcome.
# =============================================================================
hdr 'item 1 — stack health (post `make up && pull-model && warmup`)'

# 1a. Postgres reachable inside the compose network.
if "${COMPOSE[@]}" exec -T postgres pg_isready -q -U "${PG_USER}" -d "${PG_DB}" >/dev/null 2>&1; then
    ok "postgres reachable (pg_isready)"
else
    fail "postgres not reachable — run \`make up\` and wait for healthcheck"
fi

# 1b. MinIO readiness (200 = quorum + ready to serve I/O).
minio_code="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    http://localhost:9000/minio/health/ready 2>/dev/null || true)"
if [[ "${minio_code}" == "200" ]]; then
    ok "minio ready (:9000/minio/health/ready)"
else
    fail "minio not ready — got HTTP ${minio_code:-000} at :9000/minio/health/ready"
fi

# 1c. LiveKit signalling port.
if nc -z -w 2 localhost 7880 >/dev/null 2>&1; then
    ok "livekit reachable (TCP :7880)"
else
    fail "livekit not reachable at TCP :7880"
fi

# 1d. Agent /readyz — green only when Postgres + MinIO + Ollama all reachable.
readyz_code="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    "${AGENT_HOST}/readyz" 2>/dev/null || true)"
if [[ "${readyz_code}" == "200" ]]; then
    ok "agent /readyz returned 200"
else
    fail "agent /readyz returned ${readyz_code:-000} (expected 200)"
fi

# 1e. Web /api/v1/healthz — confirms the Next.js BFF booted.
web_code="$(curl -s -o /dev/null -w "%{http_code}" --max-time "${CURL_TIMEOUT_S}" \
    "${WEB_HOST}/api/v1/healthz" 2>/dev/null || true)"
if [[ "${web_code}" == "200" ]]; then
    ok "web /api/v1/healthz returned 200"
else
    fail "web /api/v1/healthz returned ${web_code:-000} (expected 200)"
fi

# 1f. Ollama has gemma4:e4b (or :e2b fallback per BIBLE §I Risk 3).
if ! curl -fsS --max-time "${CURL_TIMEOUT_S}" "${OLLAMA_HOST}/api/tags" >/tmp/callidate-ollama-tags.json 2>&1; then
    fail "ollama daemon unreachable at ${OLLAMA_HOST} — run \`ollama serve &\` on host"
elif grep -q '"name":"gemma4:e4b"' /tmp/callidate-ollama-tags.json; then
    ok "ollama has gemma4:e4b"
elif grep -q '"name":"gemma4:e2b"' /tmp/callidate-ollama-tags.json; then
    ok "ollama has gemma4:e2b (small-memory fallback per BIBLE §I Risk 3)"
else
    fail "ollama list missing gemma4:e4b — run \`make pull-model\`"
fi

# =============================================================================
# Item 11 — psql row counts. We run this **before** items 6 and 10 because
#           items 6 and 10 read from the same tables; if the smoke data
#           isn't there at all, all three downstream checks fail with the
#           same root cause and we want one clear "smoke not run yet"
#           message rather than three confusing JSONL/admin failures.
# =============================================================================
hdr "item 11 — psql row counts (after smoke)"

if ! "${COMPOSE[@]}" exec -T postgres pg_isready -q -U "${PG_USER}" -d "${PG_DB}" >/dev/null 2>&1; then
    fail "skipping count assertions — postgres unreachable (see item 1)"
else
    convos="$(psql_count 'SELECT COUNT(*) FROM conversations WHERE deleted_at IS NULL;')"
    turns="$(psql_count 'SELECT COUNT(*) FROM turns          WHERE deleted_at IS NULL;')"
    model_runs="$(psql_count 'SELECT COUNT(*) FROM model_runs;')"
    prompt_versions="$(psql_count 'SELECT COUNT(*) FROM prompt_versions;')"
    events="$(psql_count 'SELECT COUNT(*) FROM events;')"

    # Detect the "smoke not yet run" state and emit one clear message
    # instead of a cascade of mismatched-count failures.
    if [[ "${convos:-0}" == "0" ]]; then
        fail "no conversations in DB — run the smoke test first (docs/RUNBOOK.md#smoke-test)"
        skip "(turns / model_runs / events checks skipped while DB is empty)"
    else
        if [[ "${convos}" == "${EXP_CONVOS}" ]]; then
            ok "conversations = ${convos} (expected ${EXP_CONVOS})"
        else
            fail "conversations = ${convos} (expected ${EXP_CONVOS})"
        fi
        if [[ "${turns}" == "${EXP_TURNS}" ]]; then
            ok "turns = ${turns} (expected ${EXP_TURNS})"
        else
            fail "turns = ${turns} (expected ${EXP_TURNS})"
        fi
        if [[ "${model_runs}" == "${EXP_MODEL_RUNS}" ]]; then
            ok "model_runs = ${model_runs} (expected ${EXP_MODEL_RUNS})"
        else
            fail "model_runs = ${model_runs} (expected ${EXP_MODEL_RUNS})"
        fi
        if [[ "${prompt_versions}" == "${EXP_PROMPT_VERSIONS}" ]]; then
            ok "prompt_versions = ${prompt_versions} (expected ${EXP_PROMPT_VERSIONS})"
        else
            fail "prompt_versions = ${prompt_versions} (expected ${EXP_PROMPT_VERSIONS} — one per scenario)"
        fi
        if [[ -n "${events}" ]] && (( events >= MIN_EVENTS )); then
            ok "events = ${events} (≥ ${MIN_EVENTS} required; floor = 6 per turn × 12 turns)"
        else
            fail "events = ${events:-0} (expected ≥ ${MIN_EVENTS})"
        fi
    fi
fi

# =============================================================================
# Item 6 — Each smoke conversation appears in `/admin`.
#          We verify via SQL because the GET /api/v1/admin/conversations
#          listing route is owned by the web BFF (web/app/api/v1/admin/
#          conversations/route.ts); a SQL check is hermetic and avoids
#          coupling this gate to a route signature that may change.
# =============================================================================
hdr "item 6 — 4 conversations available for /admin listing"

if ! "${COMPOSE[@]}" exec -T postgres pg_isready -q -U "${PG_USER}" -d "${PG_DB}" >/dev/null 2>&1; then
    fail "skipping — postgres unreachable (see item 1)"
else
    # One conversation per scenario (Phase 7.2–7.5) is the smoke contract.
    distinct_scenarios="$(psql_count \
        'SELECT COUNT(DISTINCT scenario_id) FROM conversations WHERE deleted_at IS NULL;')"
    if [[ "${distinct_scenarios:-0}" == "${EXP_CONVOS}" ]]; then
        ok "${distinct_scenarios} distinct scenarios represented (one conversation each)"
    else
        fail "only ${distinct_scenarios:-0} distinct scenarios in conversations (expected ${EXP_CONVOS})"
    fi

    # Every conversation must have its prompt_version pinned (Phase 7.1).
    # NULLs would mean the prompt registry didn't fire — gate-breaking.
    unpinned="$(psql_count \
        'SELECT COUNT(*) FROM conversations WHERE deleted_at IS NULL AND prompt_version IS NULL;')"
    if [[ "${unpinned:-1}" == "0" ]]; then
        ok "every conversation pins a prompt_version (Phase 7.1 contract)"
    else
        fail "${unpinned} conversations have NULL prompt_version — Phase 7.1 regression"
    fi

    # Every conversation must have ended_at set; orphaned rooms break /admin
    # detail (audio playback hangs on an in-flight conversation).
    open_rooms="$(psql_count \
        'SELECT COUNT(*) FROM conversations WHERE deleted_at IS NULL AND ended_at IS NULL;')"
    if [[ "${open_rooms:-1}" == "0" ]]; then
        ok "no orphaned in-flight conversations"
    else
        fail "${open_rooms} conversations have NULL ended_at — hang-up didn't fire cleanly"
    fi
fi

# =============================================================================
# Item 10 — `make export` produces valid JSONL across the 4 conversations.
#           Phase 6.4 deliverable (BIBLE §F 6.4): emits
#           `train_<sha256_first_12>.jsonl` with the §6.4 metadata block on
#           every line. We run it, locate the freshest artifact, and
#           validate either via `agent/scripts/check_jsonl.py` (if present)
#           or with a JSON-per-line + metadata-key fallback.
# =============================================================================
hdr "item 10 — make export produces valid JSONL"

export_log="$(mktemp -t callidate-export.XXXXXX.log)"
trap 'rm -f "${export_log}"' EXIT

if ! make export >"${export_log}" 2>&1; then
    fail "\`make export\` exited non-zero — see log:"
    sed 's/^/         /' "${export_log}" >&2
elif grep -q 'not yet implemented' "${export_log}"; then
    fail "\`make export\` is a stub — Phase 6.4 hasn't landed yet (BIBLE §F 6.4)"
    sed 's/^/         /' "${export_log}" >&2
else
    # Find the freshest `train_*.jsonl` artifact under the agent workspace.
    # Phase 6.4 doesn't fix an output directory — we search the likely
    # locations and pick the most recent file by mtime.
    jsonl_file="$(find agent -maxdepth 4 -type f -name 'train_*.jsonl' \
        -not -path '*/.venv/*' -not -path '*/node_modules/*' \
        -print 2>/dev/null \
        | xargs -I{} stat -f '%m %N' {} 2>/dev/null \
        | sort -nr | head -1 | awk '{$1=""; sub(/^ /, ""); print}')"

    if [[ -z "${jsonl_file}" || ! -f "${jsonl_file}" ]]; then
        fail "no train_<hash>.jsonl artifact produced under agent/ — \`make export\` ran but emitted nothing"
        sed 's/^/         /' "${export_log}" >&2
    else
        ok "export artifact: ${jsonl_file}"

        line_count="$(wc -l <"${jsonl_file}" | tr -d '[:space:]')"
        if (( line_count == 0 )); then
            fail "JSONL is empty — every smoke turn was filtered out (include_in_training?)"
        else
            ok "JSONL has ${line_count} line(s)"
        fi

        # Prefer the official validator when present; fall back to a
        # per-line `python -m json.tool` parse + metadata-key spot-check.
        if [[ -f agent/scripts/check_jsonl.py ]]; then
            if (cd agent && uv run python scripts/check_jsonl.py \
                    "../${jsonl_file}" >/tmp/callidate-checkjsonl.log 2>&1); then
                ok "check_jsonl.py validated the file"
            else
                fail "check_jsonl.py rejected the file — see /tmp/callidate-checkjsonl.log"
                sed 's/^/         /' /tmp/callidate-checkjsonl.log >&2
            fi
        else
            # Inline fallback: each line must parse and carry the §6.4
            # metadata keys. Uses python3 (stdlib only) so the gate
            # works even when uv is offline.
            if python3 - "${jsonl_file}" <<'PY' >/tmp/callidate-jsonl-inline.log 2>&1
import json, sys
required = {"conversation_id", "scenario", "prompt_version_hash",
            "overall_rating", "tags", "source_of_truth"}
path = sys.argv[1]
scenarios = set()
with open(path, encoding="utf-8") as fh:
    for n, raw in enumerate(fh, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"line {n}: not valid JSON — {exc}")
            sys.exit(1)
        meta = row.get("metadata") or {}
        missing = required - set(meta)
        if missing:
            print(f"line {n}: metadata missing keys: {sorted(missing)}")
            sys.exit(1)
        if meta.get("scenario"):
            scenarios.add(meta["scenario"])
if len(scenarios) < 4:
    print(f"only {len(scenarios)} scenario(s) represented in export: {sorted(scenarios)}")
    sys.exit(1)
print(f"ok — {len(scenarios)} scenarios, every line carries §6.4 metadata")
PY
            then
                ok "$(tail -1 /tmp/callidate-jsonl-inline.log)"
            else
                fail "inline JSONL validation failed — see /tmp/callidate-jsonl-inline.log"
                sed 's/^/         /' /tmp/callidate-jsonl-inline.log >&2
            fi
        fi
    fi
fi

# =============================================================================
# Summary.
# =============================================================================
printf "\n"
if (( exit_code == 0 )); then
    printf "verify-phase-7: PASS (items 1, 6, 10, 11 green — humans still own 2–5, 7–9, 12)\n"
    printf "Next: run \`make smoke\` and collect the developer + tester sign-off.\n"
else
    printf "verify-phase-7: FAIL — fix the issues above before signing off the smoke\n" >&2
fi
exit "${exit_code}"
