#!/usr/bin/env bash
# =============================================================================
# Callidate — Phase 0 gate.
#
# Asserts per BIBLE §G:
#   - `.pre-commit-config.yaml` is present (Phase 0.2).
#   - ADRs 0000–0003 exist on disk (Phase 0.3 + 0.4).
#   - `gitleaks detect --no-git --source .` returns 0 (Phase 0.3, BIBLE §C.4).
#   - `actionlint` is clean on any `infra/ci/github/*.{yml,yaml}` if installed
#     (Phase 0.5). Skipped — not failed — when actionlint is unavailable or
#     no CI workflow YAMLs are present yet (pre-0.5).
#
# Exit:
#   0 — every check passed (or skipped where allowed).
#   1 — one or more checks failed; the script prints all failures before
#       exiting so one run reports the full delta to fix.
#
# Designed to be re-runnable, fast (< 2s on a warm cache), and safe to wire
# into CI from Phase 0.5 onwards without modification.
# =============================================================================
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "${REPO_ROOT}"

exit_code=0

ok()   { printf "  [  ok  ] %s\n" "$*"; }
fail() { printf "  [ FAIL ] %s\n" "$*" >&2; exit_code=1; }
skip() { printf "  [ skip ] %s\n" "$*"; }
hdr()  { printf "\n%s\n" "$*"; }

printf "verify-phase-0 — repo + code-quality + CI skeleton (BIBLE §G)\n"
printf "Working dir: %s\n" "${REPO_ROOT}"

# -----------------------------------------------------------------------------
# 1. Pre-commit config present (Phase 0.2).
# -----------------------------------------------------------------------------
hdr "pre-commit"
if [[ -f .pre-commit-config.yaml ]]; then
  ok ".pre-commit-config.yaml present"
else
  fail ".pre-commit-config.yaml missing — re-run Phase 0.2"
fi

# -----------------------------------------------------------------------------
# 2. ADRs 0000-0003 present (Phase 0.3 / 0.4).
#    Match the canonical "NNNN-<slug>.md" pattern documented in BIBLE §J.
# -----------------------------------------------------------------------------
hdr "ADRs (0000-0003)"
for n in 0000 0001 0002 0003; do
  # shellcheck disable=SC2206  # intentional glob expansion to capture both filename and existence
  matches=( docs/adr/${n}-*.md )
  if [[ -f "${matches[0]}" ]]; then
    ok "$(basename "${matches[0]}")"
  else
    fail "docs/adr/${n}-*.md not found"
  fi
done

# -----------------------------------------------------------------------------
# 3. Gitleaks (Phase 0.3, BIBLE §C.4).
#    `--no-git --source .` scans the working tree, catching uncommitted
#    secrets before they ever reach git. Required to exist; required to
#    exit 0.
# -----------------------------------------------------------------------------
hdr "gitleaks (working tree)"
if command -v gitleaks >/dev/null 2>&1; then
  if gitleaks detect --no-git --source . --no-banner --redact >/tmp/callidate-gitleaks.log 2>&1; then
    ok "no secrets found in working tree"
  else
    fail "gitleaks reported findings — see /tmp/callidate-gitleaks.log"
  fi
else
  fail "gitleaks not installed (required by BIBLE §C.4 — \`brew install gitleaks\`)"
fi

# -----------------------------------------------------------------------------
# 4. actionlint (Phase 0.5).
#    Lint any GitHub Actions workflow YAML under infra/ci/github/. Skip
#    cleanly when actionlint isn't on PATH (developer machine without it)
#    or when no workflows exist yet (pre-Phase-0.5 state).
# -----------------------------------------------------------------------------
hdr "actionlint (CI workflow YAML)"
if command -v actionlint >/dev/null 2>&1; then
  # Collect candidate workflow files; -mindepth excludes the directory itself.
  # `while read` keeps compatibility with bash 3.2 (macOS system default) —
  # `mapfile` would be tidier but is bash 4+ only.
  yaml_files=()
  while IFS= read -r f; do
    yaml_files+=("$f")
  done < <(find infra/ci/github -mindepth 1 -type f \( -name '*.yml' -o -name '*.yaml' \) 2>/dev/null || true)
  if (( ${#yaml_files[@]} > 0 )); then
    if actionlint "${yaml_files[@]}"; then
      ok "actionlint clean on ${#yaml_files[@]} file(s)"
    else
      fail "actionlint reported issues — fix before merge"
    fi
  else
    skip "no CI workflow YAMLs yet (Phase 0.5 not landed)"
  fi
else
  skip "actionlint not installed locally — CI runs it (Phase 0.5+)"
fi

# -----------------------------------------------------------------------------
# Summary.
# -----------------------------------------------------------------------------
printf "\n"
if (( exit_code == 0 )); then
  printf "verify-phase-0: PASS\n"
else
  printf "verify-phase-0: FAIL\n" >&2
fi
exit "${exit_code}"
