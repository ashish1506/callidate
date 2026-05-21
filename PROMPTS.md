# Callidate — Stage-by-Stage Implementation Prompts

**How to use.** Open a fresh Claude Code session in `~/Documents/Projects/callidate/`. Copy the prompt for the Stage you're starting. Paste it into the session. Let it run. Run the **Validate** commands. Commit. Move on. Each prompt is self-contained — it does not assume any conversation history. It does assume the prior Stage's gate passed.

**Companion:** [`BIBLE.md`](./BIBLE.md). Prompts reference Bible sections (e.g. `BIBLE §C.4`); do not paste the bible — the model will read it.

---

## Shared Blocks

### [ROLE-BACKEND]

> You are a senior backend engineer with 10+ years building production realtime/voice systems on Python + Postgres. You favor failure-mode thinking, structured logs, and tight typed boundaries. You write code that ships. You read files before changing them. You ask before introducing unlisted libraries.

### [ROLE-FRONTEND]

> You are a senior frontend engineer specializing in Next.js 16, React 19, TypeScript strict, accessibility, and WebRTC. You write tight, accessible components. You prefer composition over abstraction. You ask before introducing unlisted libraries.

### [ROLE-DEVOPS]

> You are a senior infra engineer comfortable with Docker Compose on Mac, Postgres ops, MinIO, LiveKit, and DigitalOcean. You think in profiles (`dev`/`staging`/`prod`) and never bake secrets into images.

### [SHARED-CQ] — Code-quality constraints (apply to every prompt unless overridden)

1. **Structured logging** — `structlog` JSON (Python) or `pino` JSON (Node). Every log line includes `service`, `env`, `request_id`. Honor the redaction rules in **BIBLE §C.1** (Authorization, api-subscription-key, Cookie, password, note, corrected_text → redacted; tester_name → hashed; bodies > 512 chars → truncated). Never log raw audio bytes.
2. **Typed errors only.** No bare `except`. Use the hierarchy in **BIBLE §C.2**.
3. **Timeouts on every external call.** Values from **BIBLE §C.2** table.
4. **Retry-with-jitter** for *idempotent transient* errors only: 3 attempts, 100 ms initial, factor 2, jitter ±0.2, cap 2 s, via `tenacity`. **No retries** for LLM/TTS mid-stream.
5. **Circuit breaker** per **BIBLE §C.2** (5 failures / 30 s → open 60 s → half-open).
6. **Validation at boundaries** — Pydantic for agent, Zod for web. Reject unknown fields.
7. **No secrets in code, error messages, or logs.**
8. **Tests required:** at least one unit test for new logic + one contract test if external call added.
9. **Quality gates must pass:** `ruff check .` + `mypy app/` (agent) or `pnpm lint` + `pnpm typecheck` (web) + relevant `pytest` / `vitest`.
10. **Container changes** — multi-stage Dockerfile, `USER 1001`, no `:latest`, pinned base image.
11. **Conventional Commits.** Format: `<type>(<scope>): <subject>`. Types: `feat|fix|chore|refactor|test|docs|ci|build|perf`. Scopes: `agent|web|infra|db|docs`.

### [VERIFY-PHASE] — How to run the phase gate

After completing all Stages in a Phase, run `bash scripts/verify-phase-N.sh`. Each Stage's Validate section is a subset of the phase gate.

---

# Phase 0 — Foundation

## 0.1 — Repo Bootstrap

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §E (repo layout), §A.
**Assumes:** clean `~/Documents/Projects/callidate/` containing only `PROJECT_SPEC.md`, `BIBLE_BUILDER_PROMPT.md`, `BIBLE.md`, `PROMPTS.md`, `docs/adr/0000-template.md`.

**Task:**
- `git init` if not already.
- Create `.gitignore` covering: Python (`__pycache__`, `*.pyc`, `.venv`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`), Node (`node_modules`, `.next`, `dist`), Mac (`.DS_Store`), IDEs (`.vscode/`, `.idea/`), env (`.env*.local`, `*.local.env`), build (`coverage`, `*.log`), Docker (`postgres_data`, `minio_data`).
- Create `README.md` with sections: "What", "Quick start (3 commands)", "Tech stack table (paste from BIBLE §A)", "Docs index (links to BIBLE, PROMPTS, docs/)".
- Create top-level `Makefile` with no-op targets `help`, `up`, `down`, `logs`, `verify-phase-0` through `verify-phase-9`. `help` prints target names + one-line description.
- Create empty workspace files: `pyproject.toml` (top-level — placeholder for shared tool configs), `package.json` (placeholder workspace root).
- Create empty directories with `.gitkeep`: `agent/`, `web/`, `db/`, `infra/compose/`, `infra/ci/github/`, `scripts/`, `docs/` (docs/adr already exists).
- Add `LICENSE` placeholder (MIT or leave as `# TODO`).

**DoD:**
- `git status` clean after `git add . && git commit -m "chore: initial scaffold"`.
- `make help` lists ≥ 12 targets.
- All directories in BIBLE §E exist.

**Validate:**
```bash
git status
make help | wc -l        # ≥ 12
test -d agent && test -d web && test -d infra/compose && test -f .gitignore && echo OK
```

**Out of scope:** any application code, any Docker config beyond empty directories.

**Commit:** `chore(repo): initial scaffold`

---

## 0.2 — Code-Quality Scaffolding

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §C.4 (security baseline incl. lint), §C.7 (testing), §C.9.
**Assumes:** Stage 0.1 done.

**Task:**
- Install/configure tools via `.pre-commit-config.yaml` at repo root. Pin versions:
  - `pre-commit` ≥ 4.0
  - `ruff` (ruff-pre-commit) — runs `ruff check` and `ruff format`
  - `mypy` (mirrors-mypy) — agent dir scope
  - `eslint` + `prettier` via local hooks
  - `gitleaks` (zricethezav/gitleaks) — `--no-banner`
  - `pre-commit-hooks`: `end-of-file-fixer`, `trailing-whitespace`, `check-yaml`, `check-merge-conflict`, `check-added-large-files` (--maxkb=1024)
  - `commitlint` via a local hook (script that runs `commitlint --edit $1`)
- Top-level `pyproject.toml` adds `[tool.ruff]` (line-length 100, select=`E,F,W,I,UP,B,SIM,BLE` — `BLE` for no-bare-except), `[tool.ruff.lint.per-file-ignores]` (test files), `[tool.mypy]` (strict=false initially, `disallow_untyped_defs = true`, `warn_return_any = true`, `python_version = "3.13"`).
- Create `web/.eslintrc.cjs` (extends next/core-web-vitals + plugin:@typescript-eslint/recommended), `web/.prettierrc.json` (singleQuote=true, trailingComma=all, printWidth=100).
- Create `commitlint.config.js` (extends `@commitlint/config-conventional`, allowed scopes from BIBLE [SHARED-CQ]).
- Install hooks: print exact command in README ("Quick start" → `pre-commit install --install-hooks`).

**DoD:**
- `pre-commit run --all-files` exits 0 against the empty repo.
- A test commit `git commit -m "bad: nope"` is **rejected** by commitlint.
- A test commit `git commit -m "chore: ok"` passes.

**Validate:**
```bash
pre-commit install --install-hooks
pre-commit run --all-files       # exit 0
echo "AWS_SECRET=AKIAFAKETESTKEY1234567890" > /tmp/leakcheck.txt && \
  gitleaks detect --no-banner --redact -v --no-git --source /tmp/leakcheck.txt; echo $?  # non-zero
```

**Out of scope:** running tests; configuring CI.

**Commit:** `chore(repo): pre-commit, ruff, mypy, eslint, gitleaks, commitlint`

---

## 0.3 — Env Profiles + Secret Hygiene + ADR-0001

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §C.3 (config), §J (ADR index).
**Assumes:** 0.1, 0.2 done.

**Task:**
- Create:
  - `.env.example` — every env var from BIBLE §C.3 with placeholder values + brief comment. NO secrets.
  - `.env` — committed defaults (e.g. `CALLIDATE_ENV=dev`, `OLLAMA_MODEL=gemma4:e4b`). NO secrets.
  - `.env.dev` — committed dev defaults.
  - `.env.dev.example` — template for `.env.dev.local`.
  - `.env.prod.example` — production template.
- Confirm `.gitignore` excludes `*.local`, `.env.*.local`.
- Add `.gitleaks.toml` allow-list to ignore `.env.example`-style placeholders (`PLACEHOLDER`, `your_*_here`).
- Write `docs/adr/0001-env-profile-strategy.md` based on the ADR template. Decision: "We will use `CALLIDATE_ENV ∈ {dev,staging,prod}` and a four-file load order per BIBLE §C.3, with `pydantic-settings` strict mode."

**DoD:**
- `gitleaks detect --no-git --source .` exits 0 on the repo.
- ADR-0001 has Status=Accepted, Date=today, and all required sections from the template filled.

**Validate:**
```bash
gitleaks detect --no-git --source . --no-banner --redact -v
test -f docs/adr/0001-env-profile-strategy.md && grep -q "Status: Accepted" docs/adr/0001-env-profile-strategy.md && echo OK
```

**Out of scope:** wiring `pydantic-settings` (that's 2.2).

**Commit:** `docs(config): env profiles + ADR-0001`

---

## 0.4 — Makefile + ADRs 0002, 0003

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §C.1 (logging), §C.2 (error envelope), §J.
**Assumes:** 0.3 done.

**Task:**
- Flesh out top-level `Makefile`:
  - `help`, `up`, `down`, `logs`, `agent-logs`, `web-logs`
  - `migrate`, `seed`, `pull-model`, `warmup`
  - `lint`, `typecheck`, `test`, `test-agent`, `test-web`
  - `verify-phase-0` … `verify-phase-9` (each `bash scripts/verify-phase-N.sh`)
  - `health` (`docker compose ps + curl healthz of every service`)
  - `clean` (compose down -v)
  - `export` (exports JSONL)
  - Each target documented with one-line `## comment` for `help` parsing.
- Stub `scripts/verify-phase-0.sh` (and `1.sh`–`9.sh`) — each prints "TODO" and exits 0 for now; later Stages fill them in.
- Make `scripts/verify-phase-0.sh` real now: assert `.pre-commit-config.yaml`, ADR 0000–0003 exist, `actionlint` (if installed) returns 0 on CI YAMLs (skip if not installed), `gitleaks detect --no-git --source .` is 0.
- Write `docs/adr/0002-logging-format.md`. Decision: "structlog JSON + pino JSON per BIBLE §C.1, never plain-text logs, mandatory fields enforced by a shared processor."
- Write `docs/adr/0003-error-envelope.md`. Decision: "All HTTP error responses use `{error: {code, message, request_id, details?}}` per BIBLE §C.2."

**DoD:**
- `make help` parses inline `##` comments and prints them.
- `bash scripts/verify-phase-0.sh` exits 0.
- ADRs 0002 + 0003 have Status=Accepted.

**Validate:**
```bash
make help
bash scripts/verify-phase-0.sh
ls docs/adr/000{0,1,2,3}-*.md
```

**Out of scope:** any docker / CI implementation.

**Commit:** `docs(adr): logging, error envelope + Makefile`

---

## 0.5 — CI Skeleton

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §C.4 (supply chain gates), §C.7.
**Assumes:** 0.4 done.

**Task:**
- Create `infra/ci/github/ci.yml`:
  - Triggers: `push`, `pull_request`.
  - Jobs (matrix where useful):
    - `lint-py` — `actions/setup-python@v5` (3.13), `uv sync` agent, `ruff check`, `ruff format --check`, `mypy app/`.
    - `lint-web` — `actions/setup-node@v4` (22), `pnpm install --frozen-lockfile`, `pnpm lint`, `pnpm typecheck`.
    - `test-py` — `uv run pytest -q` against ephemeral Postgres via `services:` block + testcontainers fallback.
    - `test-web` — `pnpm test`.
    - `precommit` — runs `pre-commit run --all-files`.
- Create `infra/ci/github/security.yml`:
  - Triggers: same.
  - Jobs:
    - `gitleaks` — `gitleaks/gitleaks-action@v2`, `args: detect --no-banner --redact`.
    - `pip-audit` — `pypa/gh-action-pip-audit@v1` against `agent/uv.lock`. **`continue-on-error: true`** in Phase 0 (warning).
    - `pnpm-audit` — `pnpm audit --prod` in `web/`. **`continue-on-error: true`** in Phase 0.
    - `trivy-image` — placeholder, depends on agent + web image build (skip until 2.1). **`continue-on-error: true`**.
    - `actionlint` — validates the workflow YAMLs themselves.
- Symlink or copy these into `.github/workflows/` (per repo convention; if user uses a different CI, document the swap in `docs/RUNBOOK.md`).

**DoD:**
- `actionlint` (if installed) reports no errors on either workflow.
- A dry-run push (or `act -j lint-py --dryrun`) shows the jobs registered.

**Validate:**
```bash
ls .github/workflows/*.yml || ls infra/ci/github/*.yml
# If actionlint installed:
actionlint .github/workflows/*.yml || actionlint infra/ci/github/*.yml
bash scripts/verify-phase-0.sh
```

**Out of scope:** image building (that's 2.1); enabling gating (that's Phase 8).

**Commit:** `ci(github): lint, type, test, security (warning-only)`

---

# Phase 1 — Infrastructure Up

## 1.1 — Compose Overlays + Service Stubs

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §C.4.
**Assumes:** Phase 0 gate.

**Task:**
- `infra/compose/docker-compose.yml` (base):
  - Services: `postgres`, `minio`, `minio-init`, `livekit`, `agent`, `web`. No port mappings here.
  - Pinned images: `postgres:16.4-alpine`, `minio/minio:RELEASE.2026-03-15T00-00-00Z` (or current; pin by digest in Phase 8), `livekit/livekit-server:v1.8.0`. Use SHA digests in `docker-compose.prod.yml`.
  - `agent` and `web` build from `./agent` and `./web` (Dockerfile created in 2.1 / 5.1 — until then, use a placeholder `python:3.13-slim` and `node:22-alpine` with `command: ["sleep", "infinity"]`).
  - Volumes: `postgres_data`, `minio_data`.
  - Healthchecks on each service per BIBLE §C.5.
  - `agent` has `extra_hosts: ["host.docker.internal:host-gateway"]` (for Linux compat).
- `infra/compose/docker-compose.dev.yml` (overlay): port mappings (`5432`, `9000`, `9001`, `7880-7882`, `3000`, `8080`); bind-mount source for live reload; `CALLIDATE_ENV=dev`.
- `infra/compose/docker-compose.prod.yml` (overlay): no exposed ports except via Caddy; all images SHA-pinned (leave a `# TODO Phase 8: SHA-pin` comment if not done yet); `CALLIDATE_ENV=prod`; `restart: unless-stopped`.
- `Makefile` updates: `up: docker compose -f infra/compose/docker-compose.yml -f infra/compose/docker-compose.dev.yml up -d --wait`.
- `db/init.sql`: only `CREATE EXTENSION IF NOT EXISTS "uuid-ossp"; CREATE EXTENSION IF NOT EXISTS "pgcrypto";`. Schema lives in Alembic (Stage 1.2).
- `db/seed.sql`: four scenario INSERTs with `default_speaker`:
  - `candidate_screening` → `aditya` (neutral male)
  - `employee_query` → `priya` (warm female)
  - `onboarding` → `neha` (warm female)
  - `exit_interview` → `priya` (warm female)

**DoD:**
- `make up` brings 5 containers (postgres, minio, livekit, agent-placeholder, web-placeholder) to healthy (minio-init exits 0).
- `docker compose ps` shows all green.

**Validate:**
```bash
make up
docker compose -f infra/compose/docker-compose.yml -f infra/compose/docker-compose.dev.yml ps
make down
```

**Out of scope:** running migrations; pulling Ollama; writing agent/web app code.

**Commit:** `infra(compose): base + dev + prod overlays + service stubs`

---

## 1.2 — Postgres + Alembic Baseline

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §D (full schema), §C.6 (data discipline).
**Assumes:** 1.1 done.

**Task:**
- Initialize Alembic inside `agent/`:
  - `agent/alembic.ini` (script_location = `migrations`, sqlalchemy.url is loaded from env at runtime).
  - `agent/migrations/env.py` — async pattern using `create_async_engine`, reads `DATABASE_URL` from env, supports `--sql` offline mode.
  - `agent/migrations/script.py.mako` — standard template.
- Write `agent/migrations/versions/0001_initial.py` implementing **the complete schema from BIBLE §D**: all 9 tables + every index w/ justification comment. Use `sa.Column`, `sa.Index` with `postgresql_where=` for partial indexes (e.g. `WHERE deleted_at IS NULL`).
- `Makefile`:
  - `migrate: docker compose exec agent uv run alembic upgrade head`
  - `migrate-rev: docker compose exec agent uv run alembic revision --autogenerate -m "$$msg"`
  - `seed: docker compose exec postgres psql -U callidate -d callidate -f /docker-entrypoint-initdb.d/seed.sql`
- Mount `db/seed.sql` into postgres container as `/docker-entrypoint-initdb.d/seed.sql`.
- For now, Alembic runs in agent container (which has Python). Until 2.1 lands the agent Dockerfile, use an ad-hoc local `uv run alembic upgrade head` against the dev DB.

**DoD:**
- `alembic upgrade head` succeeds against the dev Postgres.
- `psql -c '\dt' callidate` lists 9 tables.
- `SELECT id FROM scenarios ORDER BY id;` returns 4 rows.
- Every index in §D exists (`\di` lists ≥ 14 indexes).

**Validate:**
```bash
make up
# until 2.1, run alembic locally:
cd agent && uv run alembic upgrade head && cd ..
docker compose exec postgres psql -U callidate -d callidate -c "\dt"
docker compose exec postgres psql -U callidate -d callidate -c "SELECT id, name FROM scenarios ORDER BY id;"
```

**Out of scope:** any agent application code beyond Alembic itself.

**Commit:** `db(migrations): baseline schema, 9 tables, partial indexes`

---

## 1.3 — MinIO Private Bucket + Signed-URL Helper Stub

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.4 (no anon bucket policy), §B.1.
**Assumes:** 1.2 done.

**Task:**
- Update `infra/compose/docker-compose.yml` `minio-init` service: creates bucket `hr-voice-recordings` if absent. **Do NOT** set anon policy. Set lifecycle: noncurrent versions deleted after 30 days (configure via `mc ilm import`).
- Create `agent/app/services/storage.py` (stub for now):
  ```python
  class StorageService:
      def __init__(self, endpoint: str, access_key: str, secret_key: str, bucket: str, signed_url_expiry_s: int = 900): ...
      def put_audio(self, key: str, data: bytes, content_type: str) -> str: ...
      def get_signed_url(self, key: str, expires_s: int | None = None) -> str: ...
  ```
- Implement just enough to test signed URLs: use `boto3` against MinIO with `endpoint_url`. Add unit test in `agent/tests/unit/test_storage.py` (uses minio:edge testcontainer or just hits the running dev MinIO — choose testcontainer for hermeticity).

**DoD:**
- `curl http://localhost:9000/hr-voice-recordings/nonexistent` returns 403 (private).
- Unit test uploads 100 bytes, fetches via signed URL, bytes match.

**Validate:**
```bash
make up
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:9000/hr-voice-recordings/nonexistent  # 403
cd agent && uv run pytest tests/unit/test_storage.py -v && cd ..
```

**Out of scope:** wiring storage into the agent runtime (Phase 4).

**Commit:** `feat(agent): MinIO storage helper + private bucket`

---

## 1.4 — LiveKit Dev Server + Aggregate Healthcheck

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §C.5.
**Assumes:** 1.3 done.

**Task:**
- LiveKit dev mode: `command: --dev --bind 0.0.0.0`, API keys read from env `LIVEKIT_KEYS=${LIVEKIT_API_KEY}: ${LIVEKIT_API_SECRET}`.
- Add LiveKit healthcheck (TCP connect to 7880 + LiveKit `livekit-cli verify` — pick whichever works; document choice in compose comments).
- Add a workspace-level `Makefile health` target that runs `docker compose ps` plus `curl :8080/healthz`, `curl :3000/api/v1/healthz`, `curl http://localhost:9000/minio/health/ready`, `pg_isready`, `redis-cli` (no, we don't run redis — skip). Reports each as ✅/❌.

**DoD:**
- `make health` prints ✅ for postgres, minio, livekit (LiveKit healthcheck green); agent/web may still be N/A until 2.x/5.x.

**Validate:**
```bash
make up
make health
```

**Out of scope:** anything beyond Compose.

**Commit:** `infra(livekit): dev server + aggregate health`

---

## 1.5 — Ollama Setup + `gemma4:e4b`

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §I (Risk 3: memory budget).
**Assumes:** 1.4 done. Ollama not running in Docker — runs **natively on the Mac**.

**Task:**
- Create `agent/scripts/pull_gemma.sh`:
  - Idempotent: check `ollama list | grep -q '^gemma4:e4b'`; if not present, `ollama pull gemma4:e4b`.
  - Falls back to `gemma4:e2b` if `--small` flag passed.
  - Prints final `ollama list` output.
- Create `agent/scripts/warmup_ollama.py`:
  - Sends a 1-token request to `http://127.0.0.1:11434/api/chat` with `{"model": "gemma4:e4b", "messages": [{"role":"user","content":"hi"}], "stream": false, "options":{"num_predict": 1}, "keep_alive": "10m"}`.
  - Logs first-token latency.
  - Exits 0 on success.
- Update `Makefile`:
  - `pull-model: bash agent/scripts/pull_gemma.sh`
  - `warmup: uv run --project agent python agent/scripts/warmup_ollama.py`
- README "Quick start" updated to: `brew install ollama && ollama serve &  → make pull-model → make up → make warmup`.

**DoD:**
- `ollama list` shows `gemma4:e4b`.
- `make warmup` returns in < 30 s on a 16+ GB Mac.

**Validate:**
```bash
brew install ollama || true
ollama serve >/tmp/ollama.log 2>&1 &
sleep 2
make pull-model
make warmup
```

**Out of scope:** containerized Ollama (Phase 9 may revisit on Linux).

**Commit:** `infra(ollama): pull script + warmup probe`

**Phase 1 gate now passes.** Update `scripts/verify-phase-1.sh` to run all the above checks programmatically.

---

# Phase 2 — Agent Skeleton

## 2.1 — Python Package Layout + Dockerfile

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §E (repo layout), §C.4 (container hardening), §C.8.
**Assumes:** Phase 1 gate.

**Task:**
- `agent/pyproject.toml`:
  - `[project]` name=`callidate-agent`, requires-python=`>=3.13`, dependencies:
    - `livekit-agents[silero] ~= 1.5.11`
    - `livekit-plugins-sarvam ~= 1.2`
    - `livekit-plugins-openai ~= 1.5`
    - `fastapi ~= 0.115`, `uvicorn[standard] ~= 0.32`
    - `asyncpg ~= 0.30`, `sqlalchemy[asyncio] ~= 2.0`, `alembic ~= 1.14`
    - `pydantic ~= 2.9`, `pydantic-settings ~= 2.6`
    - `structlog ~= 24.4`, `tenacity ~= 9.0`, `prometheus-client ~= 0.21`
    - `boto3 ~= 1.35`, `httpx ~= 0.28`
  - `[project.optional-dependencies] dev`: `pytest`, `pytest-asyncio`, `pytest-recording ~= 0.13`, `testcontainers[postgres,minio] ~= 4.8`, `ruff`, `mypy`, `mypy-extensions`.
  - `[tool.uv]` workspace config.
- `agent/uv.lock` — generate with `uv lock`.
- `agent/Dockerfile` — multi-stage:
  - Stage `build`: `python:3.13-slim`, install `uv`, `uv sync --frozen`.
  - Stage `runtime`: `python:3.13-slim`, copy `.venv` + source, `USER 1001:1001`, healthcheck `CMD curl -f http://localhost:8080/healthz || exit 1`. `EXPOSE 8080`. `CMD ["uv", "run", "python", "-m", "app.main", "start"]`.
- `agent/app/__init__.py` — `__version__ = "0.1.0"`.
- Update `infra/compose/docker-compose.yml` `agent` service to `build: ../../agent` (now real).

**DoD:**
- `cd agent && uv sync` succeeds.
- `cd agent && uv run python -c 'import app; print(app.__version__)'` prints `0.1.0`.
- `docker build agent/ -t callidate-agent:dev` succeeds < 5 min and image < 500 MB.

**Validate:**
```bash
cd agent && uv sync && uv run python -c 'import app; print(app.__version__)' && cd ..
docker build agent/ -t callidate-agent:dev
docker image ls callidate-agent:dev
```

**Out of scope:** any runtime logic.

**Commit:** `feat(agent): package layout, pyproject, multi-stage Dockerfile`

---

## 2.2 — Pydantic Settings Config

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.3.
**Assumes:** 2.1 done.

**Task:**
- Create `agent/app/config.py`:
  ```python
  from pydantic_settings import BaseSettings, SettingsConfigDict
  from pydantic import Field, SecretStr

  class Settings(BaseSettings):
      model_config = SettingsConfigDict(
          env_file=(f".env", f".env.{ENV}", f".env.{ENV}.local"),
          env_file_encoding="utf-8",
          extra="forbid",  # strict mode
      )
      callidate_env: str = "dev"
      # Sarvam
      sarvam_api_key: SecretStr
      sarvam_stt_model: str = "saaras:v3"
      sarvam_stt_mode: str = "codemix"
      sarvam_tts_model: str = "bulbul:v3"
      sarvam_language_code: str = "hi-IN"
      # Ollama
      ollama_base_url: str = "http://host.docker.internal:11434"
      ollama_model: str = "gemma4:e4b"
      ollama_temperature: float = 0.6
      ollama_top_p: float = 0.9
      ollama_keep_alive: str = "10m"
      # LiveKit
      livekit_url: str = "ws://livekit:7880"
      livekit_api_key: SecretStr
      livekit_api_secret: SecretStr
      # DB
      database_url: SecretStr
      db_pool_min: int = 2
      db_pool_max: int = 10
      # MinIO
      minio_endpoint: str = "http://minio:9000"
      minio_access_key: SecretStr
      minio_secret_key: SecretStr
      minio_bucket: str = "hr-voice-recordings"
      signed_url_expiry_s: int = 900
      # Latency budgets (ms)
      stt_timeout_ms: int = 8000
      llm_first_token_timeout_ms: int = 8000
      llm_total_timeout_ms: int = 15000
      tts_timeout_ms: int = 6000
      total_turn_budget_ms: int = 1800
      # Misc
      log_level: str = "INFO"
      admin_port: int = 8080
  ```
- Add factory `get_settings()` with `@functools.lru_cache`.
- Boot-time validation: in `agent/app/main.py` (stub for now), `get_settings()` is the first call. On `ValidationError`, log `config.invalid` + sys.exit(78).
- Unit test in `agent/tests/unit/test_config.py` — missing `SARVAM_API_KEY` → exit 78; valid → all fields populated; secrets stringify as `**********`.

**DoD:**
- All 24 env vars validated.
- Unit test passes.
- Boot with missing key exits 78.

**Validate:**
```bash
cd agent && uv run pytest tests/unit/test_config.py -v
SARVAM_API_KEY="" uv run python -c 'from app.config import get_settings; get_settings()'  # exits 78
cd ..
```

**Out of scope:** using these values anywhere yet.

**Commit:** `feat(agent): pydantic-settings config, profile loading, fail-fast`

---

## 2.3 — Structlog + Redaction

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.1.
**Assumes:** 2.2 done.

**Task:**
- Create `agent/app/logging_setup.py`:
  - `configure_logging(level: str, env: str, service: str = "agent")` configures structlog with:
    - `add_log_level`, `add_logger_name`, `TimeStamper(fmt='iso', utc=True)`.
    - Custom processor `inject_static_fields` adds `service`, `env`.
    - Custom processor `redact_processor` drops keys in {`Authorization`, `api-subscription-key`, `Cookie`, `Set-Cookie`, `password`, `note`, `corrected_text`}; hashes `tester_name` (SHA-256 first 12 chars).
    - Custom processor `truncate_long_strings` truncates any value > 512 chars to `…<truncated:len=N>`.
    - `structlog.processors.JSONRenderer()` as final.
  - Bind context vars `request_id`, `conversation_id`, `turn_id` via `structlog.contextvars.bind_contextvars`.
- Unit test in `tests/unit/test_logging.py`:
  - Log line with `api-subscription-key="real_key"` → key absent in output.
  - `tester_name="Alice"` → emerges as 12-char hex.
  - 1000-char `message` → ends in `<truncated:len=...>`.

**DoD:**
- 5 unit tests covering each redaction rule pass.
- First boot log line is JSON, has all mandatory fields, and `event="agent.boot"`.

**Validate:**
```bash
cd agent && uv run pytest tests/unit/test_logging.py -v && cd ..
```

**Out of scope:** wiring this into FastAPI middleware (next stage).

**Commit:** `feat(agent): structlog JSON + redaction processor`

---

## 2.4 — Typed Errors + Envelope Helper

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.2.
**Assumes:** 2.3 done.

**Task:**
- Create `agent/app/errors.py` implementing the **full hierarchy** from BIBLE §C.2.
  - Each class accepts `message`, `code` (defaults to class name as snake_case), `cause: Exception | None`, `context: dict | None`.
  - `to_envelope(exc: CallidateError, request_id: str) -> dict` returns `{"error": {"code", "message", "request_id", "details"}}`.
  - `from_exception(exc: Exception) -> CallidateError` maps known third-party exceptions (e.g. `httpx.TimeoutException` → `ExternalServiceError`, `asyncpg.PostgresError` → `RepositoryError`).
- Unit tests for: serialization, hierarchy `isinstance` checks, `to_envelope` shape, `from_exception` mapping for ≥ 4 third-party types.

**DoD:**
- All error classes from BIBLE §C.2 implemented.
- ≥ 8 unit tests pass.

**Validate:**
```bash
cd agent && uv run pytest tests/unit/test_errors.py -v && cd ..
```

**Out of scope:** raising these in real code paths (later stages do).

**Commit:** `feat(agent): typed exception hierarchy + HTTP envelope`

---

## 2.5 — FastAPI Admin Port + Middleware

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.5, §C.9.
**Assumes:** 2.4 done.

**Task:**
- Create `agent/app/http_app.py`:
  - `create_app() -> FastAPI` factory.
  - Mount `app.api.health` router.
  - Add middleware in this order:
    1. `CorrelationIdMiddleware` (agent/app/middleware/correlation.py) — reads `x-request-id`, generates UUIDv4 if missing, binds to `structlog.contextvars`, sets response header.
    2. `RequestLogMiddleware` (agent/app/middleware/request_log.py) — logs `http.request` + `http.response` with method, path, status, duration_ms.
    3. `RateLimitMiddleware` (agent/app/middleware/rate_limit.py) — no-op when `CALLIDATE_ENV != 'prod'`. In prod: token-bucket per (IP, route), 10 rps / burst 30.
  - Exception handler: any `CallidateError` → JSONResponse w/ envelope. Any other → log + generic 500 envelope.
- Run via uvicorn in dev. `agent/app/main.py` adds a `serve_http()` coroutine that runs uvicorn alongside the LiveKit worker (concurrent in 4.x). For now, just expose `if __name__ == "__main__": run_http_only()` for testing.
- Unit + integration tests: TestClient hits `/healthz`, asserts `x-request-id` echoed back; force an error endpoint to verify envelope.

**DoD:**
- `curl :8080/healthz` returns 200 JSON `{"status":"ok"}`.
- Every response carries `x-request-id`.
- Forced error returns shaped envelope.

**Validate:**
```bash
cd agent && uv run python -m app.http_app &  # dev runner
sleep 1
curl -s -i http://localhost:8080/healthz | grep -E "200|x-request-id"
kill %1
uv run pytest tests/unit/test_http_app.py tests/integration/test_middleware.py -v
cd ..
```

**Out of scope:** `/readyz`, `/metrics` (next stage).

**Commit:** `feat(agent): FastAPI admin port + correlation + request-log middleware`

---

## 2.6 — asyncpg Pool + Repositories

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.4 (SQL safety), §C.6 (data discipline), §D.
**Assumes:** 2.5 done.

**Task:**
- Create `agent/app/repositories/pg.py`:
  - `PgPool` singleton wrapping `asyncpg.create_pool(min_size, max_size, dsn, statement_cache_size=0, server_settings={'statement_timeout': '5000'})`.
  - `@asynccontextmanager async def transaction()`.
  - Bootstrap hook called from `http_app.create_app()` lifespan.
- `agent/app/repositories/base.py` — Python `Protocol` classes:
  - `ScenariosRepo`, `ConversationsRepo`, `TurnsRepo`, `FeedbackRepo`, `EventsRepo`, `PromptsRepo`, `ModelRunsRepo`, `FailedTurnsRepo`, `AuditLogRepo`.
  - Each Protocol enumerates the **specific methods** needed: e.g. `ConversationsRepo` has `create`, `get_by_id`, `update`, `soft_delete`, `list_cursor(cursor, limit, filters)`.
- Concrete implementations in `agent/app/repositories/*.py` using **parameterized SQL only** (asyncpg `$1, $2, ...` placeholders, no f-strings).
- Repository roundtrip integration test in `agent/tests/integration/test_repositories.py` using `testcontainers.postgres`. Test covers: create + get + soft-delete + cursor pagination.
- Domain models in `agent/app/domain/models.py` — dataclasses (frozen) for `Scenario`, `Conversation`, `Turn`, `Feedback`, `Event`, `PromptVersion`, `ModelRun`.

**DoD:**
- 9 Protocol classes + 9 concrete repos.
- Roundtrip test (`pytest -k roundtrip`) inserts then reads back a `Conversation` correctly.
- `ruff check` finds zero `BLE001` and zero f-string SQL via custom rule (or grep gate in CI).

**Validate:**
```bash
cd agent && uv run pytest tests/integration/test_repositories.py -v && cd ..
# Sanity check no f-string SQL:
grep -RnE 'f".*SELECT|f".*INSERT|f".*UPDATE|f".*DELETE' agent/app/repositories/ && echo "FAIL: f-string SQL found" && exit 1 || echo OK
```

**Out of scope:** using these repos in business logic yet.

**Commit:** `feat(agent): asyncpg pool + repository protocols + concrete impls`

---

## 2.7 — Health, Readiness, Metrics

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.5.
**Assumes:** 2.6 done.

**Task:**
- `agent/app/api/health.py`:
  - `GET /healthz` → 200 `{"status": "ok", "version": app.__version__}`.
  - `GET /readyz` → checks in parallel:
    - DB: `SELECT 1` via pool, timeout 1 s.
    - MinIO: `head_bucket(Bucket=…)` via storage service, timeout 1 s.
    - Ollama: `GET {OLLAMA_BASE_URL}/api/tags` w/ httpx, timeout 1 s; assert `gemma4:e4b` in tags.
  - Returns 200 only if all OK; else 503 with per-dep result.
- `agent/app/observability/metrics.py`:
  - `from prometheus_client import Histogram, Counter, Gauge, generate_latest`.
  - Define:
    ```python
    TURN_LATENCY = Histogram("callidate_turn_latency_ms", "Turn latency", ["component", "scenario"], buckets=(50, 100, 200, 400, 800, 1500, 3000, 6000))
    TURN_ERRORS = Counter("callidate_turn_errors_total", "Turn errors", ["component", "error_code"])
    ACTIVE_CONVERSATIONS = Gauge("callidate_active_conversations", "Active conversations", ["scenario"])
    FAILED_TURNS = Counter("callidate_failed_turns_total", "Dead-lettered turns")
    ```
  - `GET /metrics` returns `generate_latest()`.
- Integration test: spin up testcontainers Postgres + MinIO; stub Ollama with `respx`; assert `/readyz` flips 200 → 503 when each dep is forced down.

**DoD:**
- `curl :8080/readyz` returns 200 with all deps up.
- Killing Postgres → 503 with `{"postgres": "fail", ...}`.
- `/metrics` exposes the 4 metric families.

**Validate:**
```bash
cd agent && uv run pytest tests/integration/test_readyz.py -v && cd ..
make up
curl -s http://localhost:8080/readyz | jq .
curl -s http://localhost:8080/metrics | head -30
```

**Out of scope:** populating histograms (Phase 4 does this).

**Commit:** `feat(agent): /healthz, /readyz, /metrics`

**Phase 2 gate now passes.** Fill `scripts/verify-phase-2.sh`.

---

# Phase 3 — External Adapter Wrappers

## 3.1 — Sarvam STT Wrapper + Contract Fixture

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.2 (timeouts/retry/CB), §H.1, §L.
**Assumes:** Phase 2 gate.

**Task:**
- `agent/app/services/sarvam_stt.py`:
  - Class `SarvamSTT` — composes (does not subclass) `livekit.plugins.sarvam.STT(model="saaras:v3", mode="codemix", language_code="hi-IN", api_key=…)`.
  - Wraps every API call in:
    - `tenacity.AsyncRetrying` (3 attempts, expo jitter, only on `httpx.TransportError` and Sarvam 5xx).
    - Circuit breaker (use `purgatory.AsyncCircuitBreaker` or hand-roll: 5 failures / 30 s).
    - Timeout: `stt_timeout_ms / 1000.0`.
  - On every call, captures `request_id` from response and emits `events` row (Phase 4 wires this).
  - Raises `SarvamSTTError` on terminal failure; **never** raises raw `httpx` errors.
  - Method: `async transcribe(audio: bytes, language_code: str | None = None) -> STTResult` where `STTResult` is a dataclass with `transcript`, `language_code`, `request_id`, `latency_ms`.
- Contract test `agent/tests/contract/test_sarvam_stt.py` with `pytest-recording`:
  - Cassette location: `agent/fixtures/sarvam_stt_hello.cassette.yaml`.
  - Record initially with `PYTEST_VCR_RECORD_MODE=once` (requires real API key locally; documented in `docs/RUNBOOK.md`).
  - Replay test: blocks network (`pytest --block-network`), feeds 1-second WAV of "namaste", asserts transcript contains `namaste`-ish text.
  - Failure test: cassette w/ 5 consecutive 500s → asserts CB opens; next call short-circuits w/ `SarvamSTTError(code='cb_open')` w/o network.

**DoD:**
- Cassette exists.
- `pytest tests/contract/test_sarvam_stt.py -v --block-network` green.
- CB opens after 5 failures; integration verified.

**Validate:**
```bash
cd agent && uv run pytest tests/contract/test_sarvam_stt.py -v --block-network && cd ..
```

**Out of scope:** wiring into LiveKit session (Phase 4).

**Commit:** `feat(agent): Sarvam STT wrapper (saaras:v3 codemix) + contract`

---

## 3.2 — Sarvam TTS Wrapper + Contract Fixture

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.2, §H.1.
**Assumes:** 3.1 done.

**Task:**
- `agent/app/services/sarvam_tts.py`:
  - Class `SarvamTTS` composing `livekit.plugins.sarvam.TTS(model="bulbul:v3", target_language_code="hi-IN", speaker=…, pace=…)`.
  - Constructor accepts `speaker_resolver: Callable[[str], tuple[str, float]]` (scenario_id → (speaker, pace)) so the same `SarvamTTS` instance serves all scenarios.
  - Retry / timeout / CB per `tts_timeout_ms`.
  - Method: `async synth(text: str, scenario_id: str) -> TTSResult` (`audio_bytes`, `content_type`, `request_id`, `latency_ms`).
- Contract test w/ cassette of "Namaste! Aap kaise hain?" using speaker `priya`. Assert audio bytes ≥ 5 KB.

**DoD:**
- `pytest tests/contract/test_sarvam_tts.py -v --block-network` green.
- TTS resolves speaker correctly per scenario.

**Validate:**
```bash
cd agent && uv run pytest tests/contract/test_sarvam_tts.py -v --block-network && cd ..
```

**Out of scope:** streaming TTS chunks to LiveKit (4.x).

**Commit:** `feat(agent): Sarvam TTS wrapper (bulbul:v3, per-scenario speaker)`

---

## 3.3 — Ollama LLM Wrapper + Warmup

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.2, §H.2.
**Assumes:** 3.2 done.

**Task:**
- `agent/app/services/ollama_llm.py`:
  - `OllamaLLM` wraps `livekit.plugins.openai.LLM(base_url=settings.ollama_base_url + "/v1", model=settings.ollama_model, api_key="ollama")` — Ollama's OpenAI-compatible endpoint.
  - First-token timeout = 8 s; total timeout = 15 s.
  - Streaming generator yields chunks.
  - `async def warmup() -> None` sends a 1-token request and asserts first-byte latency logged. Called from `http_app.create_app()` lifespan.
  - Captures `input_tokens`, `output_tokens`, `model_revision` (from `/api/show`) → returned in `LLMResult` for `model_runs` persistence (4.4).
- Contract test using **stubbed HTTP** (`respx`) — Ollama runs locally and varies; we record the schema once and stub. Cassette equivalent is a `respx` fixture file.

**DoD:**
- Warmup completes in < 30 s on a warm Ollama.
- Streaming test yields ≥ 3 chunks for a "tell me a joke" prompt.

**Validate:**
```bash
# Ollama must be running:
make warmup
cd agent && uv run pytest tests/contract/test_ollama_llm.py -v && cd ..
```

**Out of scope:** wiring into LiveKit session (4.x).

**Commit:** `feat(agent): Ollama LLM via livekit-plugins-openai + warmup`

---

## 3.4 — MinIO Storage Adapter (Full)

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.4, §H.4.
**Assumes:** 3.3 done. Stage 1.3 wrote a stub.

**Task:**
- Promote `agent/app/services/storage.py` from stub to full implementation:
  - `async put_audio(key, data, content_type) -> str` returns the S3 key (NOT a public URL — the caller asks for signed URL when needed).
  - `async get_signed_url(key, expires_s=None) -> str` — uses boto3's `generate_presigned_url('get_object', ExpiresIn=…)`.
  - Retry transient errors (3x); raise `MinIOError` on terminal.
  - Use boto3 async via aioboto3 or wrap sync boto3 in `asyncio.to_thread` (latter is fine here).
  - All upload operations attach `Metadata={'tester-name-hash': sha256(tester_name)[:12], 'request-id': request_id, 'scenario': scenario_id}` for forensic trail.
- Integration test w/ testcontainers MinIO: upload PCM bytes → signed URL → fetch → bytes match.

**DoD:**
- Roundtrip integration test green.
- Signed URL has `Expires` in query params; expired URL returns 403.

**Validate:**
```bash
cd agent && uv run pytest tests/integration/test_storage.py -v && cd ..
```

**Out of scope:** lifecycle policies (Phase 9 Backups).

**Commit:** `feat(agent): MinIO storage adapter (full, signed URLs)`

**Phase 3 gate now passes.**

---

# Phase 4 — Voice Pipeline

## 4.1 — LiveKit Worker + Agent Skeleton (Echo)

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §L (LiveKit Agents 1.5.x).
**Assumes:** Phase 3 gate.

**Task:**
- `agent/app/main.py`:
  - LiveKit `WorkerOptions(entrypoint_fnc=entrypoint, ws_url=settings.livekit_url, api_key=…, api_secret=…)`.
  - `entrypoint(ctx: JobContext)`:
    - `await ctx.connect()`
    - Create an `Agent(instructions="You are an echo bot.")` (replaced with real prompts in 4.3).
    - Create `AgentSession()` (no STT/LLM/TTS yet) and pass-through audio echo: subscribe to participant audio, publish it back. Use LiveKit's `AudioStream` + `AudioSource`.
  - Wire: `if __name__ == "__main__":  cli.run_app(WorkerOptions(...))`.
- Run modes: `python -m app.main dev` (hot reload), `python -m app.main start` (production).
- Update `infra/compose/docker-compose.dev.yml` agent service to: `command: ["uv", "run", "python", "-m", "app.main", "dev"]`.
- Concurrently run FastAPI admin port in the same process — use `asyncio.create_task(run_http_server())` inside `entrypoint` OR run uvicorn in a separate thread; document choice in BIBLE Glossary update.

**DoD:**
- `make up` → agent joins LiveKit on a test room.
- Browser join (manual smoke) → speaking yields echo within 200 ms.
- `/healthz` continues to return 200 from the same process.

**Validate:**
```bash
make up
docker compose logs agent | grep -E "worker.connected|room.joined"
# Manual: open localhost:3000 (still stub) OR use livekit-cli to join a room with audio and verify echo.
```

**Out of scope:** STT/LLM/TTS — that's 4.2/4.3.

**Commit:** `feat(agent): LiveKit worker + Agent/AgentSession echo skeleton`

---

## 4.2 — Silero VAD Plugin

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §B.1.
**Assumes:** 4.1 done.

**Task:**
- Update `agent/app/main.py`:
  - `from livekit.plugins import silero`
  - `vad = silero.VAD.load(min_silence_duration_ms=500, activation_threshold=0.5, sample_rate=16000)`
  - Pass `vad=vad` into `AgentSession(...)`.
- Subscribe to VAD events: log `vad.speech_start`, `vad.speech_end` with current `conversation_id`.
- Expose `VAD_MIN_SILENCE_MS` and `VAD_THRESHOLD` env vars in `config.py` (defaults 500 / 0.5).

**DoD:**
- Speaking → logs show `vad.speech_start` then `vad.speech_end` within 1 s of silence.

**Validate:**
```bash
docker compose logs agent | grep vad
```

**Out of scope:** turn orchestration (4.3).

**Commit:** `feat(agent): Silero VAD wired`

---

## 4.3 — Full Session Compose

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §F (Phase 4).
**Assumes:** 4.2 done.

**Task:**
- Update `agent/app/main.py` to compose the full pipeline:
  ```python
  session = AgentSession(
      vad=silero.VAD.load(...),
      stt=SarvamSTT(...),
      llm=OllamaLLM(...),
      tts=SarvamTTS(speaker_resolver=...),
  )
  scenario_id = ctx.room.metadata.get("scenario_id") or "candidate_screening"
  scenario = await scenarios_repo.get(scenario_id)
  prompt = await prompt_registry.load(scenario)  # see 7.1
  agent = Agent(instructions=prompt.content)
  await session.start(agent=agent, room=ctx.room)
  ```
- Stub `prompt_registry.load(scenario)` for now — returns a placeholder system prompt: `"You are a helpful HR assistant. Respond in Hinglish, one short sentence at a time."` (Phase 7 replaces this).
- Participant metadata: when web's `/api/v1/token` mints a token, it includes `metadata={"scenario_id": ..., "tester_name": ...}` (web change is in Phase 5; for now, accept room name fallback).

**DoD:**
- User says "Namaste, kaise ho?" → agent responds in Hinglish in ≤ 3 s (cold) / 1.5 s (warm).
- `docker compose logs agent` shows the full lifecycle: `vad.speech_end → stt.completed → llm.first_token → tts.first_byte`.

**Validate:**
```bash
make warmup       # warm Ollama
# Manual: join room via livekit-cli or Phase 5.5 browser. Speak. Hear reply.
docker compose logs agent | grep -E "stt|llm|tts" | tail -20
```

**Out of scope:** persistence (4.4).

**Commit:** `feat(agent): full session compose (Silero+Sarvam+Ollama+Sarvam)`

---

## 4.4 — Per-Turn Persistence

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §D, §C.6.
**Assumes:** 4.3 done.

**Task:**
- `agent/app/domain/persistence.py`:
  - `class TurnPersister`:
    - On `turn.started`: allocate `turn_id`, capture `turn_index` (incremented per conversation).
    - On `stt.completed`: store `user_transcript`, `stt_latency_ms`, `sarvam_stt_request_id`.
    - On `llm.completed`: store `llm_response`, `llm_latency_ms`; insert `model_runs` row with prompt_hash from prompt_registry.
    - On `tts.completed`: store `tts_latency_ms`, `sarvam_tts_request_id`.
    - On `turn.completed`:
      - Upload user audio → MinIO key `audio/{conv_id}/{turn_index}/user.{ext}`.
      - Upload TTS audio → MinIO key `audio/{conv_id}/{turn_index}/assistant.{ext}`.
      - INSERT `turns` (single statement, transactional with model_runs).
      - INSERT `events` rows (5–7 per turn: stt.started, stt.completed, llm.first_token, llm.completed, tts.first_byte, tts.completed, turn.completed).
- Wire into AgentSession event callbacks. Use `session.on("user_speech_committed", …)` etc. (consult `livekit-agents` 1.5 events).
- All persistence is `async`, fire-and-forget (`asyncio.create_task`) but errors caught and routed to dead-letter (4.6).

**DoD:**
- 3-turn conversation → `psql` shows 3 turns + 3 model_runs + ≥ 18 events + 6 MinIO objects.

**Validate:**
```bash
# After a 3-turn manual smoke:
docker compose exec postgres psql -U callidate -d callidate -c "SELECT count(*) FROM turns; SELECT count(*) FROM events; SELECT count(*) FROM model_runs;"
docker compose exec minio-mc mc ls local/hr-voice-recordings/audio/  # or via aws-cli with signed URL
```

**Out of scope:** dead-letter path (4.6).

**Commit:** `feat(agent): per-turn persistence (turns, events, model_runs, audio)`

---

## 4.5 — Latency Instrumentation

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.5, §I (Risk 4).
**Assumes:** 4.4 done.

**Task:**
- Instrument each adapter to emit `TURN_LATENCY.labels(component=…, scenario=…).observe(ms)`.
- `agent/app/domain/persistence.py` reads `total_turn_budget_ms` from settings and, if exceeded, logs `WARN turn.latency_budget_breach` with per-component breakdown.
- Add /metrics integration check: after 3 turns, histogram buckets show non-zero counts for `stt`, `llm`, `tts`, `total`.
- Update `scripts/verify-phase-4.sh` to assert warm p95 ≤ 1800 ms over 5 sample turns (via `/metrics` parsing).

**DoD:**
- 5 sample turns → p95 from `/metrics` ≤ 1.8 s warm.
- Forcing slow Sarvam (set timeout to 50 ms) → WARN log appears.

**Validate:**
```bash
curl -s http://localhost:8080/metrics | grep callidate_turn_latency_ms_bucket | head -20
bash scripts/verify-phase-4.sh
```

**Out of scope:** alerts (Phase 9).

**Commit:** `feat(agent): latency histograms + budget-breach warnings`

---

## 4.6 — Dead-Letter Pattern

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §C.2 (dead letter), §D (failed_turns), §H.3 (Postgres unavail).
**Assumes:** 4.5 done.

**Task:**
- Extend `TurnPersister` to catch any persist failure and route to `FailedTurnsRepo.insert(...)`.
- If DB itself unreachable: fallback append to `/var/log/callidate/failed_turns.jsonl` (Docker volume; mounted in compose). JSONL lines are the same payload as a `failed_turns` row.
- Increment `FAILED_TURNS` counter.
- Periodic reconciler (background task, every 60 s) tries to migrate JSONL lines into the DB once it's reachable; on success, truncate the JSONL.
- Integration test: forced Postgres unavailability mid-turn → JSONL has entry → restore DB → reconciler inserts → JSONL empty.

**DoD:**
- Forced-failure integration test green.
- `failed_turns` table has the entry post-recovery.

**Validate:**
```bash
cd agent && uv run pytest tests/integration/test_dead_letter.py -v && cd ..
```

**Out of scope:** alerting on failed_turns rate.

**Commit:** `feat(agent): dead-letter to failed_turns + JSONL fallback + reconciler`

**Phase 4 gate now passes.**

---

# Phase 5 — Web App

## 5.1 — Next.js Shell + Tailwind + shadcn/ui

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §E (web layout), §A.
**Assumes:** Phase 4 gate.

**Task:**
- `pnpm create next-app@latest web --typescript --tailwind --app --no-src-dir --turbopack --import-alias '@/*'`.
- Initialize shadcn: `pnpm dlx shadcn@latest init` (style: new-york, base color: slate). Install: `button`, `card`, `dialog`, `input`, `select`, `label`, `textarea`, `toast`, `badge`, `separator`.
- Replace stock `app/page.tsx` with a "Hello, Callidate" placeholder + a shadcn `Button` to confirm setup.
- `web/package.json` scripts: `dev`, `build`, `start`, `lint` (next lint), `typecheck` (`tsc --noEmit`), `test` (vitest), `e2e` (playwright).
- Add `vitest.config.ts`, `playwright.config.ts` (one browser: chromium, headed=false in CI).
- `web/Dockerfile` multi-stage: build then `node:22-alpine` runtime; non-root user; `EXPOSE 3000`.

**DoD:**
- `pnpm dev` serves localhost:3000 with the page rendering a shadcn `Button`.
- `pnpm typecheck` + `pnpm lint` pass.
- Docker image builds < 4 min, < 600 MB.

**Validate:**
```bash
cd web && pnpm install --frozen-lockfile && pnpm typecheck && pnpm lint && cd ..
docker build web/ -t callidate-web:dev
```

**Out of scope:** any feature pages.

**Commit:** `feat(web): Next.js 16 + Tailwind + shadcn/ui shell`

---

## 5.2 — Security Middleware + Pino

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §C.1, §C.4.
**Assumes:** 5.1 done.

**Task:**
- `web/middleware.ts` adds, per BIBLE §C.4:
  - CSP, HSTS (prod only), X-Content-Type-Options, Referrer-Policy, Permissions-Policy, X-Frame-Options.
  - CORS: dev allowlist `["http://localhost:3000"]`.
  - Correlation: read `x-request-id`, generate if missing, propagate via header on response + put in `request.headers` for downstream API routes via `NextRequest.headers.set` (use `headers()` API).
- `web/lib/logger.ts`:
  - pino instance with `formatters.level` (numeric → name), `redact: ['req.headers.authorization', 'req.headers.cookie', '*.password', '*.note', '*.corrected_text']`, `transport: pino-pretty` in dev, JSON in prod.
  - Helper `withLogger(handler)` to wrap API route handlers and bind `requestId`.
- Unit tests on the redaction (vitest).

**DoD:**
- `curl -i http://localhost:3000/` shows CSP, X-Content-Type-Options, X-Request-Id.
- Vitest passes.

**Validate:**
```bash
cd web && pnpm dev &
sleep 3
curl -i http://localhost:3000/ | grep -E "Content-Security-Policy|X-Request-Id"
kill %1
pnpm test
cd ..
```

**Out of scope:** rate limiting (8.2).

**Commit:** `feat(web): CSP, secure headers, correlation ID, pino redaction`

---

## 5.3 — /api/v1/token + Zod + Idempotency

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §C.9.
**Assumes:** 5.2 done.

**Task:**
- Install `livekit-server-sdk` + `zod` + `nanoid`.
- `web/lib/validators.ts` — Zod schemas for `TokenRequest` (`tester_name: z.string().min(1).max(64).regex(...)`, `scenario_id: z.string().min(1)`), `FeedbackRequest`, `CreateConversationRequest`, etc.
- `web/app/api/v1/token/route.ts`:
  - `POST` only; parse body w/ Zod (rejects unknown fields).
  - Create a `Conversation` row via `lib/db.ts` (pg pool) — store `model_version`, `prompt_version` (TBD; pass empty for now, filled in 7.1), `livekit_room` (= `room_<conv_id>`).
  - Mint LiveKit token w/ `AccessToken` from `livekit-server-sdk`. Grant: `canPublish`, `canSubscribe`. Attach metadata: `JSON.stringify({scenario_id, tester_name, conversation_id})`.
  - Honor `Idempotency-Key` header — store recent keys in a simple in-memory LRU + a Postgres-backed table OR rely on `(tester_name, scenario_id, created_at < now()-1m)` uniqueness; choose LRU now, document the Postgres-backed upgrade for Phase 8.
  - Return `{ token, room, conversation_id }` JSON.
- `web/app/api/v1/scenarios/route.ts` — `GET` returns the four scenarios from DB.
- Rate-limit middleware on `POST /token` (no-op in dev).
- E2E sanity: `curl -X POST -H 'Content-Type: application/json' -H 'Idempotency-Key: abc' -d '{...}'` returns a token; second identical call with same key returns the same response.

**DoD:**
- Zod rejects empty name; idempotency returns cached body.
- Token decodes with the LiveKit secret and shows correct metadata.

**Validate:**
```bash
cd web && pnpm dev &
sleep 3
curl -X POST http://localhost:3000/api/v1/token \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: test1' \
  -d '{"tester_name":"Alice","scenario_id":"candidate_screening"}' | jq .
kill %1
cd ..
```

**Out of scope:** the rest of the conversation lifecycle (5.8).

**Commit:** `feat(web): /api/v1/token + Zod + idempotency`

---

## 5.4 — Scenario Picker Page

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §A.
**Assumes:** 5.3 done.

**Task:**
- `web/components/ScenarioPicker.tsx`:
  - Input for tester name (validates non-empty).
  - Select dropdown bound to `GET /api/v1/scenarios`.
  - "Start Conversation" button — disabled until both filled — POSTs to `/api/v1/token`, navigates to `/room?token=…&room=…&conv=…`.
- `web/app/page.tsx` renders the picker centered, with a brief description.
- `web/app/room/page.tsx` placeholder (consumes search params; real component lands in 5.5).
- A11y: every input has a `<Label>`; keyboard navigation works; focus ring visible.

**DoD:**
- Loading `/` shows picker; submitting navigates to `/room?...` with the token in URL params.
- Lighthouse a11y on `/` ≥ 95.

**Validate:**
```bash
cd web && pnpm dev &
sleep 3
open http://localhost:3000   # macOS
# Manual: fill name + scenario, click start → URL changes to /room?...
kill %1
cd ..
```

**Out of scope:** actual mic UX (5.5).

**Commit:** `feat(web): scenario picker page`

---

## 5.5 — VoiceRoom Component

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §B.1, §H.6.
**Assumes:** 5.4 done.

**Task:**
- Install `@livekit/components-react @livekit/components-styles livekit-client`.
- `web/components/VoiceRoom.tsx`:
  - Wraps `<LiveKitRoom token={token} serverUrl={NEXT_PUBLIC_LIVEKIT_URL} audio video={false} connect>`.
  - Inside: `<RoomAudioRenderer />`, a custom `<StartAudio>` if needed (browser autoplay), a connection-status badge, mute toggle, "End Conversation" button.
  - Mic permission gated by a friendly prompt + clear "blocked" message + browser-specific reset instructions.
- `web/app/room/page.tsx` renders `<VoiceRoom>`.
- Handle errors: room dropped → toast + redirect to `/`.

**DoD:**
- Browser joins; status changes to "Connected"; speaking yields agent reply (from Phase 4).
- "End" button leaves the room cleanly.

**Validate:**
```bash
make warmup
make up
# Manual: localhost:3000 → fill → start → speak → hear reply → end.
```

**Out of scope:** transcript display + feedback (5.6, 5.7).

**Commit:** `feat(web): VoiceRoom component (LiveKit RTC + mic UX)`

---

## 5.6 — Live Transcript Display

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §B.1.
**Assumes:** 5.5 done.

**Task:**
- Agent (5.6.a — small backend change): on `stt.completed` and `llm.completed`, publish a LiveKit data message to the room:
  ```python
  await ctx.room.local_participant.publish_data(
      json.dumps({"type": "transcript", "role": "user"|"assistant", "text": "...", "turn_id": "..."}),
      reliable=True
  )
  ```
- `web/components/TranscriptLive.tsx`: subscribes to `useDataChannel()` (LiveKit React), maintains rolling state of last 20 turns; renders as a chat-style scroller; auto-scrolls.
- Integrate into `<VoiceRoom>` (right column).

**DoD:**
- During a real conversation, transcript updates within 100 ms of agent emitting events.

**Validate:** manual smoke. (Playwright test deferred to Phase 5 gate.)

**Out of scope:** persisting transcript display (already done in 4.4).

**Commit:** `feat(web|agent): live transcript via LiveKit data channel`

---

## 5.7 — Feedback Widget

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §A, §D.
**Assumes:** 5.6 done.

**Task:**
- `web/components/FeedbackWidget.tsx`:
  - Props: `{ turnId: string; mode: 'tester' | 'admin'; existing?: TurnFeedback; }` — `mode` defaults to `'tester'` for this stage; **admin mode is wired in Stage 6.3** and reuses this same component (the tag dropdown + correction textarea become permanently visible in admin mode).
  - In tester mode: renders inline 👍 / 👎 / ✎ next to each assistant turn in the transcript. 👎 opens a `<Dialog>` with a `Textarea` for correction + optional note → POST to `/api/v1/feedback` with body `{turn_id, rating, corrected_text?, note?}` (server fills `source='tester'`).
  - Optimistic UI: the icon flips immediately; rollback + toast on error.
- `web/app/api/v1/feedback/route.ts`:
  - Zod schema (`turn_id`, `rating ∈ {-1,0,1} | null`, `corrected_text?`, `note?`; refine: at least one of rating/corrected_text/tag must be present).
  - Forwards to agent admin port `POST /api/v1/admin/feedback` with `source='tester'` injected server-side (browser cannot forge source).
- Agent side: extend `agent/app/repositories/feedback.py` with `upsert_feedback(turn_id, source, reviewer_id, rating, corrected_text, tag, note)` — single SQL using the §D unique index `uq_feedback_turn_source` (`ON CONFLICT (turn_id, source) WHERE deleted_at IS NULL DO UPDATE`).

**DoD:**
- Submitting 👎 + correction as a tester creates a `turn_feedback(source='tester', reviewer_id=NULL)` row.
- Resubmitting on the same turn UPDATEs the existing row (count stays 1, not 2); `updated_at` advances.
- Browser cannot inject `source='admin'` — agent rejects with 400.
- Optimistic UI snaps back on injected 500.

**Validate:**
```bash
# Manual + DB query
docker compose exec postgres psql -U callidate -d callidate -c "SELECT * FROM turn_feedback ORDER BY created_at DESC LIMIT 3;"
```

**Out of scope:** showing feedback in admin (Phase 6).

**Commit:** `feat(web): per-turn feedback widget`

---

## 5.8 — Conversation Lifecycle (End + Overall Rating)

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §A, §D.
**Assumes:** 5.7 done.

**Task:**
- `web/components/EndRatingModal.tsx`: 5-star rating + optional note.
- "End Conversation" button now: disconnects LiveKit → opens modal → PATCH `/api/v1/conversations/[id]` with `{ended_at, overall_rating, notes}` → toast "Thanks!" → router push `/`.
- `web/app/api/v1/conversations/[id]/route.ts` — `PATCH` route.
- Also handle: tab close mid-conversation → use `beforeunload` to fire a `navigator.sendBeacon` PATCH with `ended_at` only.

**DoD:**
- End → modal → rating saved → home.
- Close tab mid-call → `ended_at` populated by beacon.

**Validate:**
```bash
# Manual smoke
docker compose exec postgres psql -U callidate -d callidate -c "SELECT id, scenario_id, ended_at, overall_rating FROM conversations ORDER BY started_at DESC LIMIT 3;"
```

**Out of scope:** admin views (Phase 6).

**Commit:** `feat(web): conversation lifecycle + end-rating modal`

**Phase 5 gate.** Add Playwright smoke test in `web/__tests__/e2e/smoke.spec.ts` covering: start → 1 turn (mock audio) → feedback → end. Run via `pnpm e2e`. Wire into `scripts/verify-phase-5.sh`.

---

# Phase 6 — Admin & Export

## 6.1 — Auth Shim + /admin Guard

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §C.4, §J (ADR-0008 placeholder).
**Assumes:** Phase 5 gate.

**Task:**
- `web/lib/auth.ts`:
  - HMAC cookie signer (`crypto.createHmac('sha256', SECRET)`). Cookie name `callidate_admin`. Payload: `{sub, exp}`.
  - `verifyAdminCookie(req): {sub} | null`.
- `web/app/admin/login/page.tsx`: form (password only); POSTs to `/api/v1/admin/login` which compares `ADMIN_SHARED_PASSWORD` env (timing-safe), sets the cookie on success.
- `web/app/admin/layout.tsx`: server component that checks cookie; on failure, `redirect("/admin/login")`.
- All `/api/v1/admin/...` routes verify the cookie first.
- Placeholder `docs/adr/0008-auth-provider.md` (Status: Proposed; "v1-local uses an HMAC shim with a shared password; Phase 8 replaces with OIDC").

**DoD:**
- Unauthenticated `/admin` → 302 to `/admin/login`.
- Correct password → cookie set → can access `/admin`.
- Wrong password → 401 + no cookie.

**Validate:**
```bash
curl -i http://localhost:3000/admin | grep "Location: /admin/login"
```

**Out of scope:** OIDC (Phase 8.3).

**Commit:** `feat(web): /admin HMAC cookie guard + login`

---

## 6.2 — Admin Conversation List (Cursor + Filters)

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §C.9, §D.
**Assumes:** 6.1 done.

**Task:**
- `web/app/api/v1/admin/conversations/route.ts` — `GET`:
  - Query params: `cursor?`, `limit=25`, `scenario_id?`, `min_rating?`, `has_corrections?`, `tester_name?`, `from?`, `to?`.
  - Cursor: base64 of `(started_at_iso, id)`. WHERE `(started_at, id) < cursor` ORDER BY `(started_at, id) DESC`. Returns `{items, next_cursor}`.
  - Inserts an `audit_log` row (`action='list_conversations'`).
- `web/app/admin/page.tsx`: Table with the filters above; "Load more" advances cursor; URL state via `searchParams`.

**DoD:**
- 30 conversations seeded → 25 + cursor + 5 = full pagination.
- Each filter narrows the result correctly.
- Audit log row inserted per page load.

**Validate:**
```bash
curl -s -b 'callidate_admin=...' "http://localhost:3000/api/v1/admin/conversations?limit=25" | jq '.items | length'
docker compose exec postgres psql -U callidate -d callidate -c "SELECT count(*) FROM audit_log WHERE action='list_conversations';"
```

**Out of scope:** detail view.

**Commit:** `feat(web): /admin list with cursor pagination + filters`

---

## 6.3 — Detail View + Audio Playback + Retroactive Curation

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**BIBLE refs:** §D (conversations.include_in_training, turns.include_in_training, turn_feedback.source/tag), §F Phase 6.3, ADR-0010.
**Assumes:** 6.2 done, `<FeedbackWidget>` from 5.7 exists.

**Why this stage matters.** This is where v1-local's fine-tune dataset gets *curated*. Live tester ratings are gut-reaction; admin review here is the source of truth that flows into the JSONL export (6.4). Every mutation is an audited write — we never lose the original.

**Task:**

**Backend (agent → admin port, called via web internal fetch):**
- `agent/app/api/v1/admin/turns.py` — `PATCH /api/v1/admin/turns/{id}` body `{include_in_training: bool, excluded_reason?: str}`. Validates the turn exists; updates; inserts `audit_log(action='toggle_turn_include', resource_id=turn.id, payload={old, new, reason})`.
- `agent/app/api/v1/admin/conversations.py` — extend with `PATCH /api/v1/admin/conversations/{id}` body `{include_in_training: bool, excluded_reason?: str}` (must be non-null when setting to FALSE per the §D CHECK); audit-logged.
- `agent/app/repositories/feedback.py` — add `upsert_admin_feedback(turn_id, reviewer_id, rating, corrected_text, tag, note)` — single SQL `INSERT … ON CONFLICT (turn_id, source) WHERE deleted_at IS NULL DO UPDATE …` so re-rating overwrites the previous admin row but the unique index keeps cardinality at 1. Bumps `updated_at`.

**Web (Next.js):**
- `web/app/api/v1/admin/conversations/[id]/route.ts` — `GET`:
  - Joins `conversations + turns + turn_feedback (both sources) + model_runs + events`.
  - For each turn: fresh signed URL (proxy via agent admin port — single source of truth).
  - Inserts `audit_log(action='view_conversation', resource_id=...)`.
- `web/app/api/v1/admin/conversations/[id]/route.ts` — `PATCH`: forward to agent admin port; **reject `include_in_training=false` with empty `excluded_reason`**.
- `web/app/api/v1/admin/turns/[id]/route.ts` — `PATCH` (include toggle): forward to agent admin port; on success returns updated row.
- `web/app/api/v1/admin/feedback/route.ts` — `POST` (admin source): forwards to `upsert_admin_feedback`; populates `reviewer_id` from the HMAC cookie subject (Phase 8 will swap for OAuth `sub`).
- `web/app/admin/[id]/page.tsx` — per-turn card layout (renders top-down):
  - Header strip: turn index · latencies (STT/LLM/TTS/total) · audio `<audio controls src={signedUrl}>`.
  - Body: user transcript (left), assistant transcript (right). If admin-corrected, show the original as struck-through and the corrected text in green below.
  - Right rail per turn: `<FeedbackWidget mode="admin" turnId={...} existing={adminFeedback}>` — exposes rating (👍/👎/✎), tag dropdown (the 9 BIBLE-pinned values), correction textarea, note textarea, "include in training" switch (default = `turns.include_in_training`).
  - Show tester rating (if any) as a small chip "tester: 👎" — informational, not editable from admin.
  - Top of page: conversation-level "Include this entire conversation in training" switch with `excluded_reason` textarea that appears when toggled off; disabled-save until reason filled.
- `web/components/FeedbackWidget.tsx` — extend props with `mode: 'tester' | 'admin'`. In admin mode: tag dropdown visible; correction textarea always visible; submit calls `/api/v1/admin/feedback` instead of `/api/v1/feedback`.

**Audit-log entries** (one row each):
- `view_conversation` on GET detail page
- `rate_turn` on every admin POST/PUT to feedback (payload = full new feedback object minus PII)
- `toggle_turn_include` on every turn-level toggle (payload = `{old, new, reason}`)
- `toggle_conversation_include` on every conversation-level toggle (payload = `{old, new, reason}`)

**DoD:**
- Viewing inserts one `view_conversation` audit row + audio plays in browser; signed URLs expire after 15 min.
- Admin 👎 + tag `factual` + correction "..." inserts a `turn_feedback(source='admin', reviewer_id=<hmac-sub>, rating=-1, tag='factual', corrected_text='...')` row.
- Re-rating the same turn UPDATEs the same row (not a new one); `updated_at` advances; unique-index cardinality stays at 1; previous state appears in `audit_log` as the "old" payload.
- Toggling include OFF on a turn without reason → 400 with structured error envelope; with reason → 200 + row updated + audit row.
- Toggling include OFF on a conversation without reason → 400 (matches the §D CHECK constraint).

**Validate:**
```bash
# Manual: open /admin/<id>, play audio, rate a turn, toggle include off+on, check audit + feedback rows
docker compose exec postgres psql -U callidate -d callidate -c "
  SELECT action, resource_id, created_at, payload->>'tag' AS tag
  FROM audit_log WHERE action IN ('view_conversation','rate_turn','toggle_turn_include','toggle_conversation_include')
  ORDER BY created_at DESC LIMIT 10;
"
docker compose exec postgres psql -U callidate -d callidate -c "
  SELECT turn_id, source, rating, tag, LEFT(corrected_text, 40) AS correction
  FROM turn_feedback WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 10;
"
# Unique-index check: two admin feedbacks on one turn must collapse to one row.
docker compose exec postgres psql -U callidate -d callidate -c "
  SELECT turn_id, source, COUNT(*) FROM turn_feedback WHERE deleted_at IS NULL
  GROUP BY turn_id, source HAVING COUNT(*) > 1;
"  # → must return zero rows
```

**Out of scope:** hard delete of turns (use soft-delete via `deleted_at` in a future stage), bulk rate ("mark next 20 ✓"), inter-reviewer disagreement UI.

**Commit:** `feat(web|agent): admin detail view with retroactive turn curation + audit log`

---

## 6.4 — JSONL Export (Fine-Tune Ready)

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §A (export goal), §D, §F Phase 6.4, ADR-0010.
**Assumes:** 6.3 done.

**Task:**
- `agent/scripts/export_training_data.py` — produces Gemma chat-format JSONL with **per-conversation grouping** (one JSONL line per conversation, not per turn — preserves multi-turn context).
  - CLI flags:
    - `--scenario {candidate_screening|employee_query|onboarding|exit_interview|all}` (default `all`)
    - `--from YYYY-MM-DD` / `--to YYYY-MM-DD`
    - `--min-overall-rating 1..5` (default `3`)
    - `--require-admin-reviewed` (when set, only conversations where ≥ 1 turn has an admin `turn_feedback` row are exported)
    - `--include-tagged tone,factual,...` (comma list of tags — opt-in; default empty = no tag filter)
    - `--exclude-tagged hallucination,off_policy,guardrail_violation` (always-default; admin-flagged disasters)
    - `--output PATH`
    - `--dry-run` (prints count + file hash without writing)
  - **Filter chain (applied in order):**
    1. `conversations.deleted_at IS NULL` AND `conversations.include_in_training = TRUE`
    2. `conversations.overall_rating >= --min-overall-rating`
    3. Optional scenario / date / admin-reviewed filters.
    4. For each surviving conversation, fetch its turns: `turns.deleted_at IS NULL` AND `turns.include_in_training = TRUE`.
    5. For each turn, fetch the **highest-priority** `turn_feedback` row:
       - Priority: admin > tester. Within source: most-recent `updated_at` wins. (Unique index on `(turn_id, source)` makes this deterministic.)
    6. Drop the turn if its highest-priority feedback is `rating = -1` AND `corrected_text IS NULL` (we know it's bad, no gold answer).
    7. If `--exclude-tagged` matches any tag on the highest-priority admin feedback → drop the turn.
    8. If `--include-tagged` is non-empty, drop the turn unless its admin tag is in the list.
  - **Assistant-message resolution per turn** (this is the substitution rule that makes the dataset valuable):
    1. If admin `corrected_text IS NOT NULL` → use it. Set `source_of_truth = "admin_corrected"`.
    2. Else if tester `corrected_text IS NOT NULL` → use it. Set `source_of_truth = "tester_corrected"`.
    3. Else → use `turns.llm_response`. Set `source_of_truth = "original"`.
  - **Per-conversation JSONL line shape** (one line = one conversation):
    ```json
    {
      "messages": [
        {"role": "system",    "content": "<prompt_versions.content for the pinned hash>"},
        {"role": "user",      "content": "<turn 1 user_transcript>"},
        {"role": "assistant", "content": "<turn 1 resolved assistant message>"},
        {"role": "user",      "content": "<turn 2 user_transcript>"},
        {"role": "assistant", "content": "<turn 2 resolved assistant message>"}
      ],
      "metadata": {
        "conversation_id":      "uuid",
        "scenario_id":          "exit_interview",
        "prompt_version_hash":  "<sha256>",
        "overall_rating":       4,
        "tester_name_hash":     "<sha256:12>",
        "started_at":           "2026-05-21T10:00:00Z",
        "turn_count":           7,
        "turns": [
          {"turn_index": 0, "source_of_truth": "original",         "tags": []},
          {"turn_index": 1, "source_of_truth": "admin_corrected",  "tags": ["tone"]},
          {"turn_index": 2, "source_of_truth": "original",         "tags": ["good"]}
        ]
      }
    }
    ```
    Note: `metadata` is *not* used for training (most fine-tune libraries ignore unknown top-level keys) — it's for cohort selection, audit, and reproducibility. Document this in ADR-0010.
  - Filename: `train_<sha256-first-12-of-payload>_<ISO_date>.jsonl` (content-addressed → same data → same name; rerunning the export is idempotent).
  - Stable ordering: conversations by `started_at ASC`, turns by `turn_index ASC` — so SHA is reproducible.
- `web/app/api/v1/admin/export/route.ts` — POST endpoint that proxies to a `python -m scripts.export_training_data` invocation on the agent container; streams the file back as `application/x-ndjson`. Audit row: `action='export_training_data', payload={filters, line_count, sha256, dry_run}`.
- `agent/scripts/check_jsonl.py` — validator:
  - Each line parses as JSON.
  - `messages` array length ≥ 3 (system + ≥ 1 user/assistant pair) and length is odd (system + alternating pairs).
  - First message has `role='system'`; following messages alternate `user` / `assistant`.
  - Every assistant content is non-empty and < 4096 chars (sanity bound; bump in ADR-0010 if it ever fires).
  - Every metadata block has the 7 required fields.

**DoD:**
- Running export on the 3 smoke-test conversations yields 3 JSONL lines (one per conversation, not per turn).
- For any turn where an admin set `corrected_text`, that conversation's JSONL line contains the correction as the assistant content AND its `metadata.turns[i].source_of_truth = "admin_corrected"`.
- Toggling `turns.include_in_training=FALSE` on a turn and re-exporting → that turn is absent from the conversation's messages but the *rest* of the conversation is intact (sibling turns preserved, indices may be remapped — document the remap rule in ADR-0010).
- Toggling `conversations.include_in_training=FALSE` on a conversation → no line for that conversation.
- `check_jsonl.py` exits 0 on the generated file.
- Two consecutive exports with identical inputs produce **byte-identical files** (filename ends with the same hash).

**Validate:**
```bash
docker compose exec agent uv run python scripts/export_training_data.py --min-overall-rating 3 --output /tmp/train.jsonl
docker compose cp agent:/tmp/train.jsonl ./train.jsonl
docker compose exec agent uv run python scripts/check_jsonl.py /tmp/train.jsonl
# Idempotency:
docker compose exec agent uv run python scripts/export_training_data.py --min-overall-rating 3 --output /tmp/train2.jsonl
docker compose exec agent diff /tmp/train.jsonl /tmp/train2.jsonl   # → no output
# Substitution sanity:
jq -r '.metadata.turns[] | select(.source_of_truth=="admin_corrected") | .turn_index' < train.jsonl
```

**Out of scope:** scheduled exports (Phase 9), DPO pair generation (separate ADR later), inter-reviewer agreement metrics.

**Commit:** `feat(agent|web): fine-tune-ready JSONL export with admin curation + correction substitution`

**Phase 6 gate.**

---

# Phase 7 — Prompt Library + v1-Local Smoke

## 7.1 — Prompt Registry

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**BIBLE refs:** §D (prompt_versions), §F (Phase 7).
**Assumes:** Phase 6 gate.

**Task:**
- `agent/app/services/prompt_registry.py`:
  - On boot, walk `agent/prompts/*.md`, for each file compute `sha256(content)` and UPSERT into `prompt_versions(hash, scenario_id, content)`.
  - `async load(scenario_id) -> PromptVersion`: returns the latest hash for that scenario.
- Wire into `agent/app/main.py` `entrypoint`: load the prompt at room join → set `Agent(instructions=prompt.content)` → pin `conversations.prompt_version` to that hash.
- Repository test: edit a prompt file → restart agent → new hash row exists, old conversations still resolve old content.

**DoD:**
- After editing a prompt, `SELECT count(*) FROM prompt_versions WHERE scenario_id='exit_interview';` increments.

**Validate:**
```bash
docker compose exec postgres psql -U callidate -d callidate -c "SELECT scenario_id, count(*) FROM prompt_versions GROUP BY scenario_id;"
```

**Out of scope:** actually authoring the four prompts (7.2–7.5).

**Commit:** `feat(agent): prompt registry + content-hash versioning`

---

## 7.2–7.5 — Author the Four Scenario Prompts

**Apply [ROLE-BACKEND] (with HR sensibility) + [SHARED-CQ].**
**BIBLE refs:** §A, §K.
**Assumes:** 7.1 done.

For each of the four scenarios, write a single prompt file. Use the prompt below, substituting `<SCENARIO>`:

```
Apply [ROLE-BACKEND] + [SHARED-CQ].

Author agent/prompts/<SCENARIO>.md. The structure must include, in this exact order:

1. Role definition — "You are an HR assistant conducting a <SCENARIO>."
2. Language — "Reply in Hinglish (Devanagari OK, Roman common). Mirror the caller's code-switching. Keep replies to 1–2 sentences."
3. Objective — what to achieve in this conversation (e.g. for candidate_screening: collect name, role applied for, years of experience, current CTC, notice period; for exit_interview: warm reasons for leaving + future plans, no judgment).
4. Guardrails — never promise salary/offer/start date; never reveal internal policies verbatim; escalate to human (say "Main aapko HR team se connect kar deti hoon") on legal/payroll/medical specifics.
5. Turn-taking — one question at a time; acknowledge before asking the next.
6. Tone — `<SCENARIO>` specific:
   - candidate_screening: neutral-professional
   - employee_query: friendly-helpful
   - onboarding: enthusiastic-supportive
   - exit_interview: warm-empathetic-non-judgmental

DoD:
- File parseable by prompt_registry (UTF-8, no front-matter).
- 100% Hinglish in examples.
- One paragraph per section.

Validate by editing → restarting agent → SELECT in prompt_versions → having one real test conversation per scenario.
```

Execute the prompt 4 times, once per scenario:

- **7.2** Stage prompt: `<SCENARIO> = candidate_screening`. Commit `feat(prompts): candidate_screening (Hinglish)`.
- **7.3** Stage prompt: `<SCENARIO> = employee_query`. Commit `feat(prompts): employee_query (Hinglish)`.
- **7.4** Stage prompt: `<SCENARIO> = onboarding`. Commit `feat(prompts): onboarding (Hinglish)`.
- **7.5** Stage prompt: `<SCENARIO> = exit_interview`. Commit `feat(prompts): exit_interview (Hinglish, empathetic)`.

---

## 7.6 — v1-Local Smoke Test Checklist

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**BIBLE refs:** §A (v1-local definition), §G.
**Assumes:** 7.2–7.5 done.

**Task:**
- Author `docs/RUNBOOK.md` with a `## Smoke Test` section — 12 checklist items:
  1. Fresh `make clean && make up && make pull-model && make warmup` succeeds in < 5 min.
  2. `localhost:3000` renders the picker.
  3. Mic permission grants.
  4. Each of 4 scenarios completes a 3-turn convo.
  5. Latency observed (subjectively) ≤ 2 s per turn warm.
  6. Each conversation appears in `/admin`.
  7. Audio plays in admin detail.
  8. 👍 / 👎 / correction submission works.
  9. End-rating modal saves the rating.
 10. `make export` produces valid JSONL across the 4 conversations.
 11. `psql` shows expected counts (4 conversations, 12 turns, 12 model_runs, 4×prompt_versions, ≥ 72 events).
 12. No ERROR-level log lines in `docker compose logs` for the entire smoke.
- Author `make smoke` target that prints the checklist and waits for human sign-off.
- Update `scripts/verify-phase-7.sh` to assert items 1, 6, 10, 11 programmatically.

**DoD:**
- A pair (developer + tester) walks through all 12 items in ≤ 30 min and signs off.

**Validate:**
```bash
make clean && make up && make pull-model && make warmup
bash scripts/verify-phase-7.sh
make smoke   # prints checklist; humans verify
```

**Commit:** `docs(runbook): v1-local smoke test checklist`

**🎉 Phase 7 = v1-local DONE.**

---

# Phase 8 — Hardening

## 8.1 — Bucket Policy Sweep

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Ensure no `anonymous` policy on MinIO bucket in any compose file. Add a CI grep gate (`grep -RnE 'anonymous|public-read' infra/compose/ && exit 1 || exit 0`).
**Validate:** CI grep returns 0; manual `curl http://localhost:9000/hr-voice-recordings/xxx` returns 403.
**Commit:** `chore(infra): assert MinIO bucket is private in all profiles`

## 8.2 — Enforce Rate-Limit

**Apply [ROLE-BACKEND] + [SHARED-CQ].**
**Task:** Implement real token-bucket in `agent/app/middleware/rate_limit.py` (Redis-backed if Redis is available; else in-memory). Activate when `CALLIDATE_ENV='prod'`. Mirror in `web/middleware.ts` (per-IP + per-cookie). Add load tests (k6 script in `infra/loadtests/rate_limit.js`).
**Validate:** k6 fires 100 rps → ~10 rps sustained + 30 burst → 429s appear; logs show `rate_limit.exceeded`.
**Commit:** `feat(security): enforce rate-limit middleware`

## 8.3 — Real Auth Scaffold + ADR-0008

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**Task:** Decide via ADR-0008 (recommend: NextAuth + GitHub OAuth for internal). Replace HMAC shim. Document migration in `docs/RUNBOOK.md`. Keep HMAC as fallback for `dev`.
**Validate:** `/admin` redirects to provider; round-trip authenticates.
**Commit:** `feat(security): real auth via NextAuth + ADR-0008`

## 8.4 — CSRF + Secure Cookies

**Apply [ROLE-FRONTEND] + [SHARED-CQ].**
**Task:** Add CSRF double-submit pattern on `POST/PATCH/DELETE` web routes. Set cookies with `Secure` (prod), `HttpOnly`, `SameSite=Lax`.
**Validate:** unauthenticated cross-origin POST returns 403; same-origin POST with token works.
**Commit:** `feat(security): CSRF + secure cookies`

## 8.5 — Dependency + Container Gates

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Flip `pip-audit`, `pnpm audit`, `trivy image` from `continue-on-error: true` to gating. Add `actionlint` job. Add weekly `cron` workflow that re-records contract fixtures (manual dispatch only — auto-record is too risky).
**Validate:** synthetic CVE in lockfile fails CI.
**Commit:** `ci(security): gate on dep + image audits`

## 8.6 — OWASP Top-10 Sweep

**Apply [ROLE-BACKEND, ROLE-FRONTEND] + [SHARED-CQ].**
**Task:** Author `docs/SECURITY.md` w/ checklist per OWASP A01–A10. For each: pass/fail/N/A + evidence (file path or test command).
**Validate:** sign-off in a code review.
**Commit:** `docs(security): OWASP top-10 checklist`

**Phase 8 gate.**

---

# Phase 9 — Production Readiness (DigitalOcean)

## 9.1 — Deployment Target ADR (0005)

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Author ADR-0005. Options table: App Platform / Droplet + Compose / Droplet + k3s. Recommend Droplet + Compose (Ollama needs persistent VM with adequate RAM; k3s/App Platform add cost+complexity without benefit at our scale). Decision date today.
**Commit:** `docs(adr): 0005 deployment target — Droplet + Compose`

## 9.2 — TLS Termination

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Add `caddy` service to `docker-compose.prod.yml`. `Caddyfile` with automatic Let's Encrypt for the chosen domain. Route `/` → web, `/livekit` → livekit (WSS upgrade), `/api/v1/admin/internal/*` → agent admin (with IP allowlist). Choose Caddy over Traefik in a one-paragraph ADR addendum (simpler, smaller config).
**Validate:** `curl -I https://staging.callidate.ai` returns 200 with valid LE cert.
**Commit:** `feat(infra): Caddy reverse proxy + TLS`

## 9.3 — Secrets Management ADR (0004) + Cutover

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Pick Doppler (recommend). Migrate `.env.prod` values into Doppler. Update `Makefile` `up-prod` to `doppler run -- docker compose ...`. Document rotation procedure.
**Validate:** prod compose boots with values from Doppler; `.env.prod` file removed from server.
**Commit:** `feat(infra): Doppler-managed secrets + ADR-0004`

## 9.4 — Observability Stack ADR (0007) + Wiring

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** ADR-0007: Grafana Cloud free tier (recommend; cheaper than self-host for 1 droplet). Configure Promtail (ships docker JSON logs to Loki) + `prometheus` scrape job. Add Grafana dashboards: turn latency, error rates, dead-letter rate, MinIO + Postgres health. Commit dashboard JSONs to `infra/observability/grafana/`.
**Validate:** logs visible in Grafana within 30 s of emission; `callidate_turn_latency_ms` graph populates.
**Commit:** `feat(observability): Grafana Cloud + dashboards + ADR-0007`

## 9.5 — Backups

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** Cron `pg_dump | gzip | mc cp` to DO Spaces, daily 02:00 IST, 30-day retention. `mc mirror` for MinIO audio → DO Spaces, hourly. Restore test script `scripts/restore_test.sh` that pulls latest dump, restores into a scratch DB, runs `\dt` + count checks.
**Validate:** Daily cron logs in journald; restore test green.
**Commit:** `feat(ops): automated Postgres + MinIO backups + restore test`

## 9.6 — RUNBOOK

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** `docs/RUNBOOK.md` complete: deploy steps, rollback steps (git revert + image SHA pin swap), common incidents (Sarvam down, Ollama OOM, MinIO full, Postgres slow), on-call escalation. Smoke checklist from 7.6 still applies.
**Commit:** `docs(runbook): production deploy/rollback/on-call`

## 9.7 — Load Test + Rollback Drill

**Apply [ROLE-DEVOPS] + [SHARED-CQ].**
**Task:** k6 script: 10 concurrent simulated conversations (using LiveKit's loadtester or a recorded WebRTC fixture) for 5 minutes. Assert p95 ≤ 2.0 s. Rollback drill: push a broken image SHA → observe failure → revert SHA → recovery in ≤ 5 min, documented.
**Validate:** k6 report + rollback-time captured in `docs/RUNBOOK.md`.
**Commit:** `chore(ops): k6 soak + rollback drill`

**Phase 9 gate = v1-production DONE.**

---

# End of Prompts

If you reached this without skipping a Validate step, you've shipped a usable internal Hinglish HR voice AI and graduated it to a production-shaped codebase. Take a screenshot for the project channel.
