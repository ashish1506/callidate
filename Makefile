# =============================================================================
# Callidate — workspace Makefile
# Phase 0.1 / 0.4 — stubs only. Targets are no-ops until later phases fill them.
# BIBLE refs: §E (repo layout), §F (phased plan), §G (phase gates).
# =============================================================================

SHELL := /bin/bash
.DEFAULT_GOAL := help

# -----------------------------------------------------------------------------
# Help: auto-list documented targets.
# Document a target with `## description` on the same line as the target.
# -----------------------------------------------------------------------------
.PHONY: help
help: ## Show this help and list all targets
	@printf "Callidate — workspace targets\n"
	@printf "=============================\n\n"
	@awk 'BEGIN {FS = ":.*?## "} \
	     /^[a-zA-Z0-9][a-zA-Z0-9_.-]*:.*?## / { \
	         printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2 \
	     }' $(MAKEFILE_LIST)
	@printf "\n"

# -----------------------------------------------------------------------------
# Workspace lifecycle (filled in Phase 1).
# -----------------------------------------------------------------------------
.PHONY: up
up: ## Bring docker compose services up (Phase 1+)
	@echo "[make up] not yet implemented — wired in Phase 1.1"

.PHONY: down
down: ## Tear docker compose services down (Phase 1+)
	@echo "[make down] not yet implemented — wired in Phase 1.1"

.PHONY: logs
logs: ## Tail aggregated docker compose logs (Phase 1+)
	@echo "[make logs] not yet implemented — wired in Phase 1.1"

# -----------------------------------------------------------------------------
# Phase gate verifications (filled per-phase in scripts/verify-phase-*.sh).
# Each delegates to its shell script once that phase lands.
# -----------------------------------------------------------------------------
.PHONY: verify-phase-0
verify-phase-0: ## Run Phase 0 gate (repo + code-quality + CI skeleton)
	@echo "[verify-phase-0] not yet implemented — wired in Phase 0.5"

.PHONY: verify-phase-1
verify-phase-1: ## Run Phase 1 gate (infra up — compose, db, minio, livekit, ollama)
	@echo "[verify-phase-1] not yet implemented — wired in Phase 1"

.PHONY: verify-phase-2
verify-phase-2: ## Run Phase 2 gate (agent skeleton — health, logs, repos)
	@echo "[verify-phase-2] not yet implemented — wired in Phase 2"

.PHONY: verify-phase-3
verify-phase-3: ## Run Phase 3 gate (voice pipeline end-to-end)
	@echo "[verify-phase-3] not yet implemented — wired in Phase 3"

.PHONY: verify-phase-4
verify-phase-4: ## Run Phase 4 gate (web app — scenarios, voice room, admin)
	@echo "[verify-phase-4] not yet implemented — wired in Phase 4"

.PHONY: verify-phase-5
verify-phase-5: ## Run Phase 5 gate (feedback capture + admin UI)
	@echo "[verify-phase-5] not yet implemented — wired in Phase 5"

.PHONY: verify-phase-6
verify-phase-6: ## Run Phase 6 gate (export — JSONL training data)
	@echo "[verify-phase-6] not yet implemented — wired in Phase 6"

.PHONY: verify-phase-7
verify-phase-7: ## Run Phase 7 gate (v1-local — six colleagues, >50 sessions)
	@echo "[verify-phase-7] not yet implemented — wired in Phase 7"

.PHONY: verify-phase-8
verify-phase-8: ## Run Phase 8 gate (auth + admin hardening pre-prod)
	@echo "[verify-phase-8] not yet implemented — wired in Phase 8"

.PHONY: verify-phase-9
verify-phase-9: ## Run Phase 9 gate (v1-production on DigitalOcean)
	@echo "[verify-phase-9] not yet implemented — wired in Phase 9"
