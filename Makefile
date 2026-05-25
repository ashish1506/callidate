# =============================================================================
# Callidate — workspace Makefile (Stage 0.4)
#
# One entry-point per developer task. Targets either dispatch to a script
# (so phase-specific logic can grow without editing this file) or invoke the
# tool directly with the project-canonical arguments.
#
# Conventions:
#   - Document a target with `## description` on the same line as the target
#     header; `make help` parses these into the help listing.
#   - Targets that are not yet wired emit a "not yet implemented — wired in
#     Phase N.M" stub so the surface contract is visible from Phase 0.4
#     onwards but no implementation gets faked.
#   - Phase-gate targets (`verify-phase-N`) ALWAYS delegate to
#     `scripts/verify-phase-N.sh`; the script owns the per-phase assertions.
#
# BIBLE refs: §E (repo layout), §F (phased plan), §G (phase gates), §C.5
# (health endpoints), §C.7 (testing pyramid), §J (ADR index).
# =============================================================================

SHELL := /bin/bash
.DEFAULT_GOAL := help

# -----------------------------------------------------------------------------
# Compose plumbing.
#   `ENV` selects which overlay to layer on top of the base file. Defaults
#   to dev; `make up ENV=prod` flips to the prod overlay once Phase 9 lands.
#   The compose files don't all exist yet — targets that touch them will
#   error with a clear "no configuration file provided" message until
#   Phase 1.1 / 9.1 fills them in.
#
#   `--env-file` chain (BIBLE §C.3 + ADR-0001): compose's `${VAR}`
#   interpolation only reads files passed via --env-file (default: .env).
#   We chain the same files the application reads so values set in
#   `.env.<profile>.local` are visible BOTH inside the container at runtime
#   AND to compose's parse-time interpolation (e.g., constructing
#   `LIVEKIT_KEYS` from `LIVEKIT_API_KEY` + `LIVEKIT_API_SECRET`). Later
#   files win on conflict. `--env-file` errors on a missing path, so the
#   optional `.local` layer is only added when present.
# -----------------------------------------------------------------------------
ENV ?= dev
COMPOSE_BASE := infra/compose/docker-compose.yml
COMPOSE_OVERRIDE := infra/compose/docker-compose.$(ENV).yml
COMPOSE := docker compose --env-file .env -f $(COMPOSE_BASE) -f $(COMPOSE_OVERRIDE)

# -----------------------------------------------------------------------------
# Help — auto-list documented targets. Run as the default goal.
# -----------------------------------------------------------------------------
.PHONY: help
help: ## Show this help and list all documented targets
	@printf "Callidate — workspace targets\n"
	@printf "=============================\n\n"
	@awk 'BEGIN {FS = ":.*?## "} \
	     /^[a-zA-Z0-9][a-zA-Z0-9_.-]*:.*?## / { \
	         printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2 \
	     }' $(MAKEFILE_LIST)
	@printf "\nProfiles: ENV=$(ENV) (override with 'make <target> ENV=prod')\n"

# -----------------------------------------------------------------------------
# Workspace lifecycle.
# -----------------------------------------------------------------------------
.PHONY: up
up: ## Bring docker compose services up and wait until healthy (Phase 1.1+)
	$(COMPOSE) up -d --wait --remove-orphans

.PHONY: down
down: ## Tear docker compose services down
	$(COMPOSE) down --remove-orphans

.PHONY: logs
logs: ## Tail aggregated docker compose logs
	$(COMPOSE) logs -f --tail=200

.PHONY: agent-logs
agent-logs: ## Tail agent service logs only
	$(COMPOSE) logs -f --tail=200 agent

.PHONY: web-logs
web-logs: ## Tail web service logs only
	$(COMPOSE) logs -f --tail=200 web

.PHONY: clean
clean: ## Stop services and remove volumes — DESTROYS dev data
	$(COMPOSE) down -v --remove-orphans

# -----------------------------------------------------------------------------
# Schema / data / model bootstrap. Each guards on the artifact existing so
# the target is safe to invoke from Phase 0.4 onwards.
# -----------------------------------------------------------------------------
.PHONY: migrate
migrate: ## Run Alembic migrations to head inside the agent container (Phase 1.2+)
	$(COMPOSE) exec agent alembic upgrade head

.PHONY: migrate-rev
migrate-rev: ## Autogenerate a new Alembic revision (override msg='subject line', Phase 1.2+)
	@if [ -z "$(msg)" ]; then \
	    echo "[make migrate-rev] supply a message: make migrate-rev msg='add foo column'"; \
	    exit 2; \
	fi
	$(COMPOSE) exec agent alembic revision --autogenerate -m "$(msg)"

.PHONY: seed
seed: ## Load db/seed.sql (mounted into postgres) into the dev database (Phase 1.2+)
	$(COMPOSE) exec postgres psql -U callidate -d callidate -f /docker-entrypoint-initdb.d/seed.sql

.PHONY: pull-model
pull-model: ## Pull gemma4:e4b on host Ollama (--small for the e2b fallback)
	bash agent/scripts/pull_gemma.sh

.PHONY: warmup
warmup: ## Send a 1-token warmup request to the host LLM (keep_alive=10m)
	uv run --project agent python agent/scripts/warmup_ollama.py

# -----------------------------------------------------------------------------
# Code-quality. `lint` runs the union of hooks via pre-commit so we have a
# single source of truth (ruff, eslint, gitleaks, prettier, …). Typecheck
# and tests gate on whether the relevant tree has any sources yet.
# -----------------------------------------------------------------------------
.PHONY: lint
lint: ## Run all linters via pre-commit (ruff, eslint, gitleaks, prettier, …)
	pre-commit run --all-files

.PHONY: typecheck
typecheck: ## Run mypy (agent) + tsc (web) — gated on Phase 2.2 / 5.1
	@if [ -d agent/app ] && command -v uv >/dev/null 2>&1; then \
	    cd agent && uv run mypy .; \
	else \
	    echo "[make typecheck:agent] not yet implemented — wired in Phase 2.2"; \
	fi
	@if [ -f web/tsconfig.json ]; then \
	    cd web && pnpm exec tsc --noEmit; \
	else \
	    echo "[make typecheck:web] not yet implemented — wired in Phase 5.1"; \
	fi

.PHONY: test
test: test-agent test-web ## Run agent + web test suites

.PHONY: test-agent
test-agent: ## Run agent pytest suite (Phase 2.4+)
	@if [ -d agent/tests ] && command -v uv >/dev/null 2>&1; then \
	    cd agent && uv run pytest; \
	else \
	    echo "[make test-agent] not yet implemented — wired in Phase 2.4"; \
	fi

.PHONY: test-web
test-web: ## Run web vitest suite (Phase 5+)
	@if [ -d web/tests ] || [ -d web/__tests__ ]; then \
	    cd web && pnpm test; \
	else \
	    echo "[make test-web] not yet implemented — wired in Phase 5"; \
	fi

# -----------------------------------------------------------------------------
# Phase gates. Each target is a thin wrapper around its shell script — the
# script holds the assertions and may grow over time. Stage 0.4 ships
# verify-phase-0 as a real check and 1-9 as `exit 0` stubs.
# -----------------------------------------------------------------------------
.PHONY: verify-phase-0
verify-phase-0: ## Run Phase 0 gate (repo + code-quality + CI skeleton)
	bash scripts/verify-phase-0.sh

.PHONY: verify-phase-1
verify-phase-1: ## Run Phase 1 gate (infra up — compose, db, minio, livekit, ollama)
	bash scripts/verify-phase-1.sh

.PHONY: verify-phase-2
verify-phase-2: ## Run Phase 2 gate (agent skeleton — health, logs, repos)
	bash scripts/verify-phase-2.sh

.PHONY: verify-phase-3
verify-phase-3: ## Run Phase 3 gate (external adapters + contract tests)
	bash scripts/verify-phase-3.sh

.PHONY: verify-phase-4
verify-phase-4: ## Run Phase 4 gate (voice pipeline end-to-end + latency)
	bash scripts/verify-phase-4.sh

.PHONY: verify-phase-5
verify-phase-5: ## Run Phase 5 gate (web app — scenarios, voice room, transcript)
	bash scripts/verify-phase-5.sh

.PHONY: verify-phase-6
verify-phase-6: ## Run Phase 6 gate (admin curation + JSONL export)
	bash scripts/verify-phase-6.sh

.PHONY: verify-phase-7
verify-phase-7: ## Run Phase 7 gate (v1-local — six colleagues, >50 sessions)
	bash scripts/verify-phase-7.sh

.PHONY: verify-phase-8
verify-phase-8: ## Run Phase 8 gate (auth + admin hardening pre-prod)
	bash scripts/verify-phase-8.sh

.PHONY: verify-phase-9
verify-phase-9: ## Run Phase 9 gate (v1-production on DigitalOcean)
	bash scripts/verify-phase-9.sh

# -----------------------------------------------------------------------------
# Operability. `health` works at any phase — it shows `compose ps` and runs
# one targeted probe per service (BIBLE §C.5):
#   ✅ — service is up and responding the way we expect.
#   ❌ — service is reachable but not healthy, OR completely unreachable.
#   ⏳ — endpoint not implemented yet (agent /healthz lands in Stage 2.7,
#        web /api/v1/healthz in Stage 5.x). Distinguishes "not yet wired"
#        from "regressed" so the Phase 1.4 gate doesn't lie when an
#        upstream stage hasn't landed.
# Tools:
#   - postgres: `pg_isready` (preferred on host; falls back to in-container
#     when the host doesn't have it — pg_isready ships with libpq).
#   - minio:    HTTP probe to /minio/health/ready (200 == quorum + ready).
#   - livekit:  TCP probe to :7880 (matches the compose healthcheck shape).
#   - agent:    HTTP probe to :8080/healthz.
#   - web:      HTTP probe to :3000/api/v1/healthz.
# Redis is NOT in the topology (BIBLE §B.1) so there is no redis probe.
# -----------------------------------------------------------------------------
.PHONY: health
health: ## Show docker compose status and probe each service (BIBLE §C.5)
	@-$(COMPOSE) ps 2>/dev/null || true
	@printf "\nHealth probes (✅ ok, ❌ unhealthy/unreachable, ⏳ N/A pre-stage):\n"
	@# Postgres — pg_isready against the host-mapped port; falls back to
	@# `compose exec` if the host PATH lacks libpq.
	@if command -v pg_isready >/dev/null 2>&1; then \
	    if pg_isready -q -h localhost -p 5432 -U $${POSTGRES_USER:-callidate} -d $${POSTGRES_DB:-callidate} >/dev/null 2>&1; then \
	        printf "  %-44s ✅\n" "postgres (pg_isready :5432)"; \
	    else \
	        printf "  %-44s ❌\n" "postgres (pg_isready :5432)"; \
	    fi; \
	elif $(COMPOSE) exec -T postgres pg_isready -q -U $${POSTGRES_USER:-callidate} -d $${POSTGRES_DB:-callidate} >/dev/null 2>&1; then \
	    printf "  %-44s ✅\n" "postgres (pg_isready in-container)"; \
	else \
	    printf "  %-44s ❌\n" "postgres (pg_isready)"; \
	fi
	@# MinIO — readiness endpoint (200 = quorum + ready to serve I/O).
	@code=$$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 \
	    http://localhost:9000/minio/health/ready 2>/dev/null); \
	if [ "$$code" = "200" ]; then \
	    printf "  %-44s ✅\n" "minio (:9000/minio/health/ready)"; \
	else \
	    printf "  %-44s ❌ (%s)\n" "minio (:9000/minio/health/ready)" "$$code"; \
	fi
	@# LiveKit — TCP connect to the signalling port (mirrors compose probe).
	@if nc -z -w 2 localhost 7880 >/dev/null 2>&1; then \
	    printf "  %-44s ✅\n" "livekit (TCP :7880)"; \
	else \
	    printf "  %-44s ❌\n" "livekit (TCP :7880)"; \
	fi
	@# Agent — N/A until Stage 2.7 wires the FastAPI /healthz route.
	@code=$$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 \
	    http://localhost:8080/healthz 2>/dev/null); \
	if [ "$$code" = "200" ]; then \
	    printf "  %-44s ✅\n" "agent (:8080/healthz)"; \
	elif [ "$$code" = "000" ]; then \
	    printf "  %-44s ⏳ N/A (wired in Stage 2.7)\n" "agent (:8080/healthz)"; \
	else \
	    printf "  %-44s ❌ (%s)\n" "agent (:8080/healthz)" "$$code"; \
	fi
	@# Web — N/A until Stage 5.x wires the Next.js /api/v1/healthz route.
	@code=$$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 \
	    http://localhost:3000/api/v1/healthz 2>/dev/null); \
	if [ "$$code" = "200" ]; then \
	    printf "  %-44s ✅\n" "web (:3000/api/v1/healthz)"; \
	elif [ "$$code" = "000" ]; then \
	    printf "  %-44s ⏳ N/A (wired in Stage 5.x)\n" "web (:3000/api/v1/healthz)"; \
	else \
	    printf "  %-44s ❌ (%s)\n" "web (:3000/api/v1/healthz)" "$$code"; \
	fi

.PHONY: export
export: ## Export curated JSONL training data (Phase 6.4+)
	@if [ -f agent/scripts/export_training_data.py ]; then \
	    cd agent && uv run python scripts/export_training_data.py; \
	else \
	    echo "[make export] not yet implemented — wired in Phase 6.4"; \
	fi

# -----------------------------------------------------------------------------
# Phase 7 smoke test (BIBLE §F Phase 7.6).
#
# Pair-driven manual gate: prints the 12-item checklist from
# docs/RUNBOOK.md#smoke-test, prompts the developer + tester for sign-off
# names, records the sign-off card under docs/smoke-signoffs/, and only
# exits 0 once both humans type `y`. The programmable subset (items 1, 6,
# 10, 11) lives in scripts/verify-phase-7.sh — run that before signing off.
#
# The checklist body is duplicated here on purpose: the RUNBOOK is the
# authoring source of truth, but the printable card has to render even
# when the runbook isn't open on the tester's screen. If the items below
# diverge from docs/RUNBOOK.md#smoke-test, the RUNBOOK wins — sync this
# target.
# -----------------------------------------------------------------------------
.PHONY: smoke
smoke: ## Phase 7 smoke: print 12-item checklist, prompt pair for sign-off
	@printf "\n"
	@printf "============================================================\n"
	@printf "Callidate — Phase 7 smoke test (v1-local gate)\n"
	@printf "BIBLE §A v1-local DONE; §G row 7; §F Phase 7.6.\n"
	@printf "Full instructions: docs/RUNBOOK.md#smoke-test\n"
	@printf "Programmable subset:  bash scripts/verify-phase-7.sh\n"
	@printf "============================================================\n\n"
	@printf "Checklist (mark each ✅ as you go; 30 min envelope):\n\n"
	@printf "  [ ]  1. make clean && make up && make pull-model && make warmup\n"
	@printf "          succeeds in < 5 min on a stopwatch.\n"
	@printf "  [ ]  2. http://localhost:3000 renders the scenario picker.\n"
	@printf "  [ ]  3. Mic permission grants on first scenario click.\n"
	@printf "  [ ]  4. All 4 scenarios complete a 3-turn Hinglish conversation.\n"
	@printf "  [ ]  5. Subjective warm-turn latency ≤ 2 s on turns 2/3.\n"
	@printf "  [ ]  6. All 4 conversations appear in /admin with correct details.\n"
	@printf "  [ ]  7. Audio playback works on both sides in admin detail.\n"
	@printf "  [ ]  8. 👍 / 👎 / corrected_text submissions persist (UPSERT).\n"
	@printf "  [ ]  9. End-rating modal saves overall_rating on ≥ 2 convos.\n"
	@printf "  [ ] 10. make export → valid train_<hash>.jsonl across the 4 convos.\n"
	@printf "  [ ] 11. psql shows 4 conversations / 12 turns / 12 model_runs /\n"
	@printf "          4 prompt_versions / ≥ 72 events.\n"
	@printf "  [ ] 12. No ERROR-level lines in docker compose logs over the smoke.\n\n"
	@printf "Before signing off:\n"
	@printf "  → run \`bash scripts/verify-phase-7.sh\` and confirm it exits 0\n"
	@printf "    (items 1, 6, 10, 11 are asserted there programmatically).\n\n"
	@printf '%s\n' "------------------------------------------------------------"
	@printf "Sign-off — type the developer's full name (or blank to abort):\n"
	@read -r developer_name; \
	if [ -z "$$developer_name" ]; then \
	    echo "[make smoke] aborted — no developer name given"; \
	    exit 2; \
	fi; \
	printf "Type the tester's full name (or blank to abort):\n"; \
	read -r tester_name; \
	if [ -z "$$tester_name" ]; then \
	    echo "[make smoke] aborted — no tester name given"; \
	    exit 2; \
	fi; \
	printf "Did ALL 12 items pass for %s + %s? [y/N] " "$$developer_name" "$$tester_name"; \
	read -r confirm; \
	case "$$confirm" in \
	    y|Y|yes|YES) ;; \
	    *) echo "[make smoke] sign-off declined — re-run after fixing failures"; exit 1 ;; \
	esac; \
	mkdir -p docs/smoke-signoffs; \
	timestamp="$$(date -u +%Y-%m-%dT%H-%M-%SZ)"; \
	signoff_path="docs/smoke-signoffs/$${timestamp}.txt"; \
	{ \
	    echo "Callidate Phase 7 smoke sign-off"; \
	    echo "Timestamp (UTC): $$timestamp"; \
	    echo "Developer:       $$developer_name"; \
	    echo "Tester:          $$tester_name"; \
	    echo "Git HEAD:        $$(git rev-parse HEAD 2>/dev/null || echo 'unknown')"; \
	    echo "Branch:          $$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'unknown')"; \
	    echo ""; \
	    echo "All 12 checklist items passed (see docs/RUNBOOK.md#smoke-test)."; \
	    echo "Programmable subset (1, 6, 10, 11) asserted via scripts/verify-phase-7.sh."; \
	} > "$$signoff_path"; \
	printf "\nSign-off recorded at %s\n" "$$signoff_path"; \
	printf "Phase 7 (== v1-local DONE) gate: GREEN\n"
