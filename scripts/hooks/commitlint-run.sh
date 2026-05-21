#!/usr/bin/env bash
# =============================================================================
# Callidate — commitlint runner (invoked by pre-commit at the commit-msg stage).
#
# pre-commit passes the path to the COMMIT_EDITMSG file as $1. We prefer the
# workspace-installed commitlint (`node_modules/.bin/commitlint`, populated by
# `pnpm install` at repo root) and self-bootstrap into ~/.cache/callidate/
# commitlint otherwise so the hook works in a fresh clone without any prior
# install step.
# =============================================================================
set -euo pipefail

if [[ "${#}" -lt 1 ]]; then
  echo "commitlint-run.sh: expected commit-msg file path as \$1" >&2
  exit 2
fi

COMMIT_MSG_FILE="$1"
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "${REPO_ROOT}"

# Preferred path: a workspace install pinned by package.json + lockfile.
if [[ -x node_modules/.bin/commitlint ]]; then
  exec node_modules/.bin/commitlint --edit "${COMMIT_MSG_FILE}"
fi

# Fallback path: a self-contained install in a stable user cache.
CACHE_BASE="${XDG_CACHE_HOME:-${HOME}/.cache}/callidate/commitlint"
CACHE_BIN="${CACHE_BASE}/node_modules/.bin/commitlint"

if [[ ! -x "${CACHE_BIN}" ]]; then
  if ! command -v npm >/dev/null 2>&1; then
    echo "commitlint-run.sh: npm not found — install Node (>=20) or run 'pnpm install' at repo root" >&2
    exit 1
  fi
  mkdir -p "${CACHE_BASE}"
  echo "commitlint-run.sh: bootstrapping commitlint into ${CACHE_BASE} (first run only)" >&2
  ( cd "${CACHE_BASE}" \
    && npm install --no-audit --no-fund --silent --prefix . \
       @commitlint/cli@^19.6.0 \
       @commitlint/config-conventional@^19.6.0 ) >&2
fi

# Expose the cache's node_modules so commitlint's resolver finds the
# config-conventional extends from the project root.
export NODE_PATH="${CACHE_BASE}/node_modules${NODE_PATH:+:${NODE_PATH}}"
exec "${CACHE_BIN}" --edit "${COMMIT_MSG_FILE}"
