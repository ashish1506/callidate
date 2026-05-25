#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 5 gate (progressive).
#
# Phase 5 acceptance (BIBLE §G): Playwright smoke completes (start → 3-turn
# convo → feedback → end-rating → admin list); CSP header present;
# Lighthouse a11y ≥ 90. The full gate lands with Phase 5.8.
#
# This script grows stage by stage. Today it asserts what Phase 5.3 ships:
#   * Web typechecks clean.
#   * Vitest suite passes (validators, idempotency, ratelimit, errors,
#     livekit, logger).
#   * `web/lib/{validators,db,livekit,idempotency,ratelimit,errors}.ts`
#     and the two route files exist (catches accidental file deletions).
#
# Stages 5.4+ extend this script with Playwright + Lighthouse runs.
#
# Exit 0 = all checks passed; 1 = at least one failure (all failures
# reported before exit).
# =============================================================================
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "${REPO_ROOT}"

exit_code=0

ok()   { printf "  [  ok  ] %s\n" "$*"; }
fail() { printf "  [ FAIL ] %s\n" "$*" >&2; exit_code=1; }
hdr()  { printf "\n%s\n" "$*"; }

printf "verify-phase-5 — Stage 5.5 (VoiceRoom) gate\n"

# -----------------------------------------------------------------------------
# File contract — keeps a future refactor from silently dropping a module.
# -----------------------------------------------------------------------------
hdr "files present (Phase 5.3 + 5.4 + 5.5)"
required_files=(
  "web/lib/validators.ts"
  "web/lib/db.ts"
  "web/lib/livekit.ts"
  "web/lib/idempotency.ts"
  "web/lib/ratelimit.ts"
  "web/lib/errors.ts"
  "web/app/api/v1/token/route.ts"
  "web/app/api/v1/scenarios/route.ts"
  "web/components/ScenarioPicker.tsx"
  "web/components/VoiceRoom.tsx"
  "web/app/page.tsx"
  "web/app/room/page.tsx"
)
for f in "${required_files[@]}"; do
  if [[ -f "${f}" ]]; then
    ok "${f}"
  else
    fail "missing: ${f}"
  fi
done

# -----------------------------------------------------------------------------
# Web typecheck.
# -----------------------------------------------------------------------------
hdr "tsc --noEmit (web)"
if (cd web && pnpm exec tsc --noEmit >/tmp/callidate-tsc.log 2>&1); then
  ok "web typecheck clean"
else
  fail "web typecheck failed; see /tmp/callidate-tsc.log"
fi

# -----------------------------------------------------------------------------
# Vitest unit suite.
# -----------------------------------------------------------------------------
hdr "pnpm test (vitest)"
if (cd web && pnpm test >/tmp/callidate-vitest.log 2>&1); then
  ok "vitest passed"
else
  fail "vitest failed; see /tmp/callidate-vitest.log"
fi

# -----------------------------------------------------------------------------
# Result.
# -----------------------------------------------------------------------------
hdr "summary"
if [[ ${exit_code} -eq 0 ]]; then
  ok "phase 5 (stage 5.5) gate green"
else
  fail "phase 5 gate not yet green"
fi
exit "${exit_code}"
