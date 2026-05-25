# Callidate — Development Bible

**Status:** v0.1 — source of truth for engineering decisions.
**Audience:** the developer(s) building this. Read top-to-bottom once; thereafter use the TOC.
**Companion:** [`PROMPTS.md`](./PROMPTS.md) — copy-paste prompts to execute every Stage.

---

## Table of Contents

- [A. North Star](#a-north-star)
- [B. Architecture](#b-architecture)
- [C. Non-Functional Requirements](#c-non-functional-requirements)
- [D. Database Schema (Final)](#d-database-schema-final)
- [E. Repository Layout (Final)](#e-repository-layout-final)
- [F. Phased Development Plan](#f-phased-development-plan)
- [G. Phase Gates](#g-phase-gates)
- [H. Failure-Mode Catalog](#h-failure-mode-catalog)
- [I. Risk Register](#i-risk-register)
- [J. ADR Index](#j-adr-index)
- [K. Glossary](#k-glossary)
- [L. Source Citations](#l-source-citations)

---

## A. North Star

**What we are building.** Callidate — an HR voice AI that conducts **Hinglish** voice conversations for candidate screening, employee queries, onboarding, and exit interviews. The local build is an **evaluation harness**: every utterance, response, latency, and rating is captured for fine-tuning the LLM later.

**Three "done" definitions.**

| Milestone | What works | When |
|---|---|---|
| **v1-local** (Phase 7 gate) | Tester opens `http://localhost:3000` on the developer's Mac, picks a scenario, holds a 5-minute Hinglish conversation, hangs up, sees the conversation in `/admin` with audio playback and feedback widget. Six colleagues log >50 sessions across one week. `make export` produces a valid JSONL training set. | Local critical path. |
| **v1-production** (Phase 9 gate) | Same product on a DigitalOcean VM behind TLS, real auth on `/admin`, daily Postgres + MinIO backups, p95 turn latency < 2.0s observed in Grafana, runbook tested via a manual rollback. | Graduation. |
| **v2** | Exotel SIP for inbound phone calls; fine-tuned Gemma checkpoint replaces base model; multi-tenant; RAG over HR policy docs. | Out of scope here; documented as a non-goal. |

**Who uses it.**

- **Phase 0–7 (local):** internal colleagues, ~6 people, sitting at the developer's Mac.
- **Phase 9 (prod):** recruiters and HR staff at remote machines, real candidates after manual go-live.

**Non-goals (explicit).** SSL/TLS in v1-local; real auth in v1-local; SIP/telephony in v1; multi-tenancy in v1; on-the-fly fine-tuning; RAG; mobile native app; production observability stack in v1-local (basic logs + Prometheus endpoint suffice).

---

## B. Architecture

### B.1 Local topology (v1-local, Phase 7)

```
┌────────────────────────────── Host Mac (OrbStack) ───────────────────────────┐
│                                                                              │
│   ┌──────────────────────────────┐                                           │
│   │ Ollama (native, Metal GPU)   │   gemma4:e4b (9.6 GB)                     │
│   │ http://127.0.0.1:11434       │◄────────── HTTP (OpenAI-compat /v1) ──┐   │
│   └──────────────────────────────┘                                       │   │
│                                                                          │   │
│   ┌──────────── docker compose (callidate network) ────────────────────┐ │   │
│   │                                                                    │ │   │
│   │  livekit-server :7880    web :3000     agent (Python)            │ │   │
│   │  (dev mode, WebRTC) ◄────┤Next.js├─►   ┌──────────────────────┐   │ │   │
│   │     ▲    ▲                │       │    │ AgentSession         │   │ │   │
│   │     │    │                │       │    │  ├─ Silero VAD       │   │ │   │
│   │     │    │ /api/v1/...    │       │    │  ├─ sarvam.STT       │──┼─┼───┼─► api.sarvam.ai (HTTPS)
│   │     │    │ token, feedback │       │    │  │  saaras:v3       │   │ │   │     X-Request-Id captured
│   │     │    └─Pino logs──────┘       │    │  │  codemix mode    │   │ │   │
│   │     │                              │    │  ├─ openai.LLM ─────┼───┘ │   │
│   │     │ WebRTC audio + data channel  │    │  │  (Ollama base)   │     │   │
│   │     │                              │    │  └─ sarvam.TTS ─────┼─────┼───┼─► api.sarvam.ai (HTTPS)
│   │     │                              │    │     bulbul:v3        │     │   │
│   │     │                              │    └──────────────────────┘     │   │
│   │     │                              ▼                                 │   │
│   │  ┌──┴──┐  ┌────────┐  ┌──────────┐  ┌──────────┐                     │   │
│   │  │ web │  │postgres│  │  minio   │  │ agent-http│ :8080              │   │
│   │  │ :3000│ │ :5432  │  │  :9000   │  │ /healthz │                     │   │
│   │  └─────┘  └────────┘  │  :9001 ui│  │ /readyz  │                     │   │
│   │                       └──────────┘  │ /metrics │                     │   │
│   │                                     └──────────┘                     │   │
│   └────────────────────────────────────────────────────────────────────────┘ │
│                                                                              │
└──────────────────────────────────────────────────────────────────────────────┘
            ▲
            │ http://localhost:3000  (browser, mic + speakers, dev machine only)
            │
       ┌────┴─────┐
       │ Tester   │
       │ Browser  │
       └──────────┘
```

**Failure domains:** (1) Sarvam HTTPS, (2) Ollama on host, (3) any Docker service. Postgres and MinIO are single-instance — backup-restorable but not HA in v1-local.

**Correlation ID life cycle.** Born in the browser (`x-request-id` header, UUIDv4) → sent to `/api/v1/token` → put on the LiveKit room as a participant attribute → consumed by the agent on room-join → propagated into all Sarvam HTTP calls (`X-Request-Id`) and structured logs.

### B.2 Production topology (v1-production, Phase 9 target)

```
┌──── DigitalOcean Droplet (8GB, Ubuntu 24) ───────────────────────────────────┐
│                                                                              │
│  Caddy (reverse proxy + Let's Encrypt) :443                                   │
│      │                                                                       │
│      ├──► web :3000 (Next.js standalone)                                      │
│      ├──► livekit :7880 (TLS upgraded)                                        │
│      └──► agent-http :8080 (internal only, not exposed publicly)              │
│                                                                              │
│  docker compose --profile prod                                                │
│      web · agent · livekit · postgres · minio · ollama (containerized)        │
│                                                                              │
│  Backups (cron):                                                              │
│      pg_dump → DO Spaces (versioned, 30d)                                     │
│      mc mirror minio → DO Spaces (audio recordings)                           │
│                                                                              │
│  Observability:                                                               │
│      Promtail → Grafana Cloud Logs (or self-hosted Loki)                      │
│      Prometheus scrape /metrics → Grafana Cloud                              │
└──────────────────────────────────────────────────────────────────────────────┘
            ▲
            │ HTTPS
            │
       ┌────┴───────┐
       │ Tester     │
       │ Browser    │
       │ (any LAN)  │
       └────────────┘
```

Production swap-outs vs local: Caddy for TLS, real auth provider on `/admin`, secrets via Doppler (ADR-0004), MinIO bucket private + signed-URL only (no anon), rate-limit middleware enforced, Trivy gate in CI.

---

## C. Non-Functional Requirements

These apply **from Phase 0**. Where a protection is "off in dev, on in prod," the **plumbing must exist** from Phase 0; only the toggle changes.

### C.1 Structured logging

- **Stack:** `structlog` (Python, agent) + `pino` (Node, web). Both emit JSON to stdout. Docker captures.
- **Mandatory fields on every log line:** `ts` (ISO-8601), `level`, `service` (`agent`|`web`|`worker`), `env` (`dev`|`staging`|`prod`), `request_id`, `correlation_id`, `conversation_id?`, `turn_id?`, `trace_id?`.
- **Levels:**
  - `DEBUG` — local-only chatter, off by default in dev.
  - `INFO` — turn-level events (`turn.started`, `turn.completed`), service lifecycle (`agent.boot`, `db.connected`).
  - `WARN` — recoverable degradations (Sarvam retry, Ollama slow-warm, latency budget breach).
  - `ERROR` — typed errors, includes `error_code` and `error_class`.
- **Redaction rules (enforced by a structlog processor + a pino redact list):**
  - Drop entirely: `Authorization`, `api-subscription-key`, `Cookie`, `Set-Cookie`, `password`, `note` (free-text tester input goes to DB, not logs), `corrected_text`.
  - Hash: `tester_name` (SHA-256 first 12 chars).
  - Truncate: any field over 512 chars logs `<truncated:len=...>`.
  - **Never log:** raw audio bytes, full Sarvam request/response bodies (log shape + `request_id` only).
- **Sample log line shape:**
  ```json
  {"ts":"2026-05-20T11:32:14.502Z","level":"info","service":"agent","env":"dev","request_id":"7e2c…","conversation_id":"…","turn_id":"…","event":"stt.completed","stt_latency_ms":612,"sarvam_request_id":"sr_abc…","language_code":"hi-IN"}
  ```

### C.2 Error handling

- **Typed hierarchy (Python):**
  ```
  CallidateError
   ├─ ConfigError          (boot-time)
   ├─ ExternalServiceError
   │   ├─ SarvamSTTError
   │   ├─ SarvamTTSError
   │   ├─ OllamaError
   │   ├─ MinIOError
   │   └─ LiveKitError
   ├─ DataError
   │   ├─ RepositoryError
   │   └─ MigrationError
   ├─ ValidationError
   └─ DeadLetterError      (terminal; caller should drop)
  ```
- **TypeScript mirror:** `class CallidateError extends Error` with `code`, `cause`, `context`. Same subclasses.
- **HTTP error envelope** (web + agent admin port):
  ```json
  { "error": { "code": "SARVAM_STT_TIMEOUT", "message": "human readable", "request_id": "...", "details": {} } }
  ```
- **No bare `except`.** Lint-enforced via `ruff` rule `BLE001`.
- **Timeouts (every external call):**
  | Call | Timeout |
  |---|---|
  | Sarvam STT (REST, ≤30s audio) | **8 s** |
  | Sarvam STT (WebSocket idle) | **30 s** |
  | Sarvam TTS | **6 s** |
  | Ollama chat (streaming first byte) | **8 s** |
  | Ollama chat (total wall clock) | **15 s** |
  | Postgres query | **5 s** |
  | MinIO PUT (audio chunk) | **10 s** |
  | MinIO GET (signed URL gen) | **2 s** |
- **Retry-with-jitter (idempotent transient only):** 3 attempts, initial 100 ms, factor 2.0, jitter ±0.2, cap 2 s. Library: `tenacity`. **Never retry** TTS or LLM mid-stream — re-prompt the user instead.
- **Circuit breaker:** 5 failures within a 30 s rolling window → open 60 s → half-open. Library: `purgatory` (or hand-roll if dep budget tight). One breaker per external service per worker.
- **Dead-letter:** any turn that fails to persist (DB or MinIO) writes to `failed_turns` table; if the DB itself is down, falls back to a JSONL append-only file at `/var/log/callidate/failed_turns.jsonl`. **Never lose a turn.**

### C.3 Configuration

- **Library:** `pydantic-settings` (Python), `zod` (Node) for env validation. Strict mode — unknown fields = boot failure.
- **Three profiles** selected by `CALLIDATE_ENV ∈ {dev, staging, prod}`. Loaded files (precedence top-wins):
  1. Process env
  2. `.env.${CALLIDATE_ENV}.local`  (git-ignored, per-developer overrides)
  3. `.env.${CALLIDATE_ENV}`        (committed, **no secrets**)
  4. `.env`                         (committed defaults)
- **Boot-time validation:** every required key checked; on failure, structured `config.invalid` log and exit 78 (`EX_CONFIG`).
- **Secrets locally:** `.env` files, gitignored. **Production:** Doppler (default recommendation in ADR-0004; SOPS/Vault listed alternatives).
- Secrets **never** appear in logs (C.1 redaction) or in error messages.

### C.4 Security baseline (active from Phase 0; some toggled enforcement in Phase 8)

- **Parameterized SQL only.** asyncpg with named params; **never** f-string SQL. Repository layer is the only file allowed to contain SQL strings (`agent/app/repositories/*.py`).
- **Input validation at every boundary.** Web routes use Zod schemas in `web/lib/validators.ts`. Agent admin port uses Pydantic models. Audio uploads validated for `content-type ∈ {audio/pcm, audio/wav, audio/webm}` and `content-length ≤ 4 MiB` per chunk.
- **CSP & secure headers** via `web/middleware.ts`:
  - `Content-Security-Policy: default-src 'self'; connect-src 'self' ws://localhost:7880 https://api.sarvam.ai; media-src 'self' blob: minio://; script-src 'self' 'unsafe-inline'` (tighten in Phase 8 by removing `unsafe-inline`)
  - `Strict-Transport-Security` (prod only)
  - `X-Content-Type-Options: nosniff`
  - `Referrer-Policy: strict-origin-when-cross-origin`
  - `Permissions-Policy: microphone=(self)`
- **CORS allowlist.** Dev: `http://localhost:3000`. Prod: env-driven.
- **MinIO bucket policy.** **Private from day one.** Audio playback always via short-lived (15-minute) signed URLs. We never enable the anon-download policy that `PROJECT_SPEC.md` describes — that is a deliberate deviation.
- **Rate-limit middleware** is wired in Phase 2 (agent) and Phase 5 (web). **No-op in dev**, **token-bucket per-IP + per-tester_name in prod** (10 req/s sustained, burst 30 — for `/api/v1/feedback` and `/api/v1/token`).
- **Dependency pinning.** `uv.lock` (Python), `pnpm-lock.yaml` (Node). No `latest` tags in any image.
- **Container hardening.** Multi-stage Dockerfiles. `USER 1001:1001` non-root. `--read-only` root FS with explicit writable volumes. `--cap-drop=ALL` then add back only what's needed (none for agent/web).
- **Supply-chain gates in CI:** `gitleaks` (pre-commit + CI), `pip-audit`, `pnpm audit --prod`, `trivy image --severity HIGH,CRITICAL --exit-code 1`. Phase 0 wires them as **warning-only**; Phase 8 flips to **gating**.
- **No live audio bytes in logs.** Sarvam request bodies redacted to `"<binary:bytes=N>"`.

### C.5 Observability

- **Health endpoints (agent admin port :8080):**
  - `/healthz` — liveness; returns `200 {"status":"ok"}` if process up.
  - `/readyz` — readiness; checks DB (`SELECT 1`), MinIO (`HEAD bucket`), Ollama (`GET /api/tags` and `gemma4:e4b` present). Returns `200` only if all three OK; otherwise `503` with per-dep details.
  - `/metrics` — Prometheus exposition; histograms by component:
    ```
    callidate_turn_latency_ms_bucket{component="stt|llm|tts|total", scenario="..."}
    callidate_turn_errors_total{component, error_code}
    callidate_active_conversations{scenario}
    callidate_failed_turns_total
    ```
- **Web equivalents:** `/api/v1/healthz` (liveness), `/api/v1/readyz` (Postgres reachable from web).
- **Correlation ID middleware (both runtimes):** if incoming header missing, generate UUIDv4; bind to logger context; propagate downstream (Sarvam `X-Request-Id`, LiveKit room attribute, response header).
- **Sarvam request_id** captured from response body field `request_id` and logged with `sarvam.{stt|tts}.request_id`.
- **Events table** stores per-turn structured telemetry (see §D) — used for replay and debugging.

### C.6 Data discipline

- **Migrations from day one.** Alembic with async SQLAlchemy engine. `db/init.sql` only creates extensions (`uuid-ossp`, `pgcrypto`). All schema lives in `agent/migrations/versions/`. **Forward-only in prod**; reversibility nice-to-have for dev.
- **Index discipline.** Every index in §D has a justification comment in the migration file. No index without a query in the codebase using it.
- **PII handling.** Free-text columns (`tester_name`, `note`, `corrected_text`) and audio recordings are PII. Audit access via `audit_log` table (Phase 6).
- **Retention policy** documented in `docs/DATA_RETENTION.md` (default: indefinite in dev; 365-day soft-delete + 730-day hard-delete in prod — concrete numbers in Phase 9).
- **Soft delete:** `deleted_at` on `conversations`, `turns`, `turn_feedback`. Queries filter `WHERE deleted_at IS NULL` by default in the repository layer.

### C.7 Testing

- **Pyramid:**
  - **Unit** — pure functions, redaction filter, retry/backoff, validators. Target ≥ 70% coverage on `agent/app/`.
  - **Integration** — repository against ephemeral Postgres (testcontainers), MinIO via the `minio:edge` image fixture.
  - **Contract** — Sarvam STT/TTS, Ollama LLM: against recorded fixtures using `pytest-recording` (VCR cassettes). CI runs with `--block-network` to ensure cassettes are used.
- **Frontend:** `vitest` for unit + `Playwright` for one E2E smoke (mic-permission stub → join room → end → see in admin).
- **Coverage gate at v1-local (end of Phase 7):** agent ≥ 70%, web critical paths covered by E2E + Zod validator unit tests.
- **Contract test refresh procedure:** documented in `docs/RUNBOOK.md`. Re-recording requires a deliberate flag (`PYTEST_VCR_RECORD_MODE=new_episodes`) to prevent accidental quota burn.

### C.8 Supply chain & build

- **Lockfiles committed:** `agent/uv.lock`, `web/pnpm-lock.yaml`. Lockfile drift is a CI failure.
- **Multi-stage Dockerfiles.** Build stage uses full image; runtime uses `python:3.13-slim` (agent) and `node:22-alpine` (web). `apt-get update && apt-get install --no-install-recommends` with cleanup.
- **No `:latest` tags in `infra/compose/docker-compose.prod.yml`.** SHA-pinned base images by Phase 8.
- **SBOM** via `syft` — optional in v1-local, required in Phase 9.

### C.9 API conventions

- **Versioned:** all HTTP routes under `/api/v1/...`. Bumping to `v2` requires an ADR.
- **Idempotency-Key** header honored on `POST` mutating endpoints (`/api/v1/conversations`, `/api/v1/feedback`). Server stores recent keys in a small in-memory LRU + Postgres-backed (24h TTL). Duplicate keys return the original response.
- **Pagination** is **cursor-based** (opaque base64 of `(created_at, id)`) on `/api/v1/admin/conversations`. No `OFFSET`.
- **Timestamps** are ISO-8601 with explicit `Z`. UUIDs externally; serial IDs only inside the DB if ever needed.

---

## D. Database Schema (Final)

Created in Alembic baseline migration `agent/migrations/versions/0001_initial.py`. SQL shown for reference.

```sql
-- Extensions (in db/init.sql, runs once on volume init)
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- =======================
-- 1. Scenarios (seed data)
-- =======================
CREATE TABLE scenarios (
    id              VARCHAR(64) PRIMARY KEY,            -- 'candidate_screening', etc.
    name            VARCHAR(255) NOT NULL,
    description     TEXT,
    prompt_path     VARCHAR(255) NOT NULL,              -- 'prompts/candidate_screening.md'
    default_speaker VARCHAR(64),                        -- Bulbul speaker name, e.g. 'priya'
    default_pace    NUMERIC(3,2) DEFAULT 1.00,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    deleted_at      TIMESTAMPTZ
);

-- =======================
-- 2. Prompt versions (content-addressed)
-- =======================
CREATE TABLE prompt_versions (
    hash        VARCHAR(64) PRIMARY KEY,                -- sha256 of content
    scenario_id VARCHAR(64) NOT NULL REFERENCES scenarios(id),
    content     TEXT NOT NULL,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_prompt_versions_scenario ON prompt_versions(scenario_id, created_at DESC);
-- Justification: admin needs "all prompt versions used for this scenario, newest first" — single index covers list + lookup.

-- =======================
-- 3. Conversations
-- =======================
CREATE TABLE conversations (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    scenario_id     VARCHAR(64) NOT NULL REFERENCES scenarios(id),
    tester_name     VARCHAR(255) NOT NULL,
    model_version   VARCHAR(128) NOT NULL,              -- e.g. 'gemma4:e4b'
    prompt_version  VARCHAR(64) NOT NULL REFERENCES prompt_versions(hash),
    livekit_room    VARCHAR(255),
    started_at      TIMESTAMPTZ DEFAULT NOW(),
    ended_at        TIMESTAMPTZ,
    overall_rating       SMALLINT CHECK (overall_rating BETWEEN 1 AND 5),
    notes                TEXT,
    include_in_training  BOOLEAN NOT NULL DEFAULT TRUE,
    excluded_reason      TEXT,                              -- free-text, set by admin when toggling off
    created_by           VARCHAR(255),
    updated_at           TIMESTAMPTZ DEFAULT NOW(),
    deleted_at           TIMESTAMPTZ,
    CHECK (include_in_training = TRUE OR excluded_reason IS NOT NULL)
);
CREATE INDEX idx_conversations_tenant_started ON conversations(tenant_id, started_at DESC) WHERE deleted_at IS NULL;
-- Justification: admin list, default sort by recency, filtered to live rows.
CREATE INDEX idx_conversations_scenario ON conversations(scenario_id, started_at DESC) WHERE deleted_at IS NULL;
-- Justification: admin filter "show me all exit_interview convos".
CREATE INDEX idx_conversations_tester ON conversations(tester_name, started_at DESC) WHERE deleted_at IS NULL;
-- Justification: per-tester history for personal review and PII access trail.
CREATE INDEX idx_conversations_training ON conversations(include_in_training, scenario_id) WHERE deleted_at IS NULL;
-- Justification: export script's primary filter "all conversations marked include for scenario X".

-- =======================
-- 4. Turns
-- =======================
CREATE TABLE turns (
    id                    UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id             UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    conversation_id       UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_index            INT NOT NULL,
    user_audio_url        VARCHAR(512),
    user_transcript       TEXT,
    llm_response          TEXT,
    tts_audio_url         VARCHAR(512),
    stt_latency_ms        INT,
    llm_latency_ms        INT,
    tts_latency_ms        INT,
    total_latency_ms      INT,
    sarvam_stt_request_id VARCHAR(128),
    sarvam_tts_request_id VARCHAR(128),
    -- Sarvam cost-tracking (migration 0002_sarvam_cost). All four columns
    -- are nullable: turns whose STT/TTS leg never ran (or pre-0002 rows)
    -- stay NULL. Rates ride on Settings (sarvam_*_rate_inr_*); formula in
    -- agent/app/services/sarvam_cost.py.
    stt_audio_sec         NUMERIC(7,3),                      -- user-audio seconds billed by Saaras v3
    tts_char_count        INT,                               -- chars sent to Bulbul v3
    sarvam_stt_cost_inr   NUMERIC(10,4),                     -- stt_audio_sec/60 × rate_per_min
    sarvam_tts_cost_inr   NUMERIC(10,4),                     -- tts_char_count/1000 × rate_per_1k
    include_in_training   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    updated_at            TIMESTAMPTZ DEFAULT NOW(),
    deleted_at            TIMESTAMPTZ,
    UNIQUE(conversation_id, turn_index)
);
CREATE INDEX idx_turns_conversation ON turns(conversation_id, turn_index) WHERE deleted_at IS NULL;
-- Justification: admin detail view loads all turns of a conversation in order. UNIQUE covers most reads; this index supports the WHERE deleted_at filter.
CREATE INDEX idx_turns_training ON turns(conversation_id) WHERE include_in_training = TRUE AND deleted_at IS NULL;
-- Justification: export script joins conversations → turns and filters out admin-excluded turns; partial index keeps the export hot path narrow.

-- =======================
-- 5. Turn feedback
-- =======================
CREATE TABLE turn_feedback (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    turn_id         UUID NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
    source          VARCHAR(16) NOT NULL CHECK (source IN ('tester', 'admin')),
    reviewer_id     VARCHAR(255),                          -- HMAC username (Phase 6) → OAuth subject (Phase 8). NULL allowed only when source='tester'.
    rating          SMALLINT CHECK (rating IN (-1, 0, 1)),
    corrected_text  TEXT,
    tag             VARCHAR(32) CHECK (tag IN (
                        'good',
                        'tone',
                        'factual',
                        'language_mix',
                        'hallucination',
                        'off_policy',
                        'guardrail_violation',
                        'truncated',
                        'other'
                     )),
    note            TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    deleted_at      TIMESTAMPTZ,
    CHECK (rating IS NOT NULL OR corrected_text IS NOT NULL OR tag IS NOT NULL),
    CHECK (source <> 'admin' OR reviewer_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_feedback_turn_source ON turn_feedback(turn_id, source) WHERE deleted_at IS NULL;
-- Justification: each turn has at most one live rating per source (one tester rating + one admin rating). Re-rating UPSERTs the existing row, preserving audit history via updated_at + audit_log.
CREATE INDEX idx_feedback_turn ON turn_feedback(turn_id) WHERE deleted_at IS NULL;
CREATE INDEX idx_feedback_rating ON turn_feedback(rating, source) WHERE deleted_at IS NULL;
CREATE INDEX idx_feedback_tag ON turn_feedback(tag) WHERE deleted_at IS NULL AND tag IS NOT NULL;
-- Justification: detail-view lookup by turn; export filter by (rating, source); cohort selection by tag for targeted fine-tune.

-- =======================
-- 6. Events (per-turn telemetry, structured replay)
-- =======================
CREATE TABLE events (
    id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id        UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    conversation_id  UUID REFERENCES conversations(id) ON DELETE CASCADE,
    turn_id          UUID REFERENCES turns(id) ON DELETE CASCADE,
    type             VARCHAR(64) NOT NULL,
    payload          JSONB,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_events_conversation ON events(conversation_id, created_at);
-- Justification: chronological replay for a given conversation.
CREATE INDEX idx_events_type ON events(type, created_at DESC);
-- Justification: dashboards by event type (e.g. count of "stt.timeout" last hour).

-- Canonical event types:
--   conversation.started | conversation.ended
--   turn.started | turn.completed | turn.dead_lettered
--   stt.started | stt.completed | stt.timeout | stt.retry | stt.cb_open
--   llm.first_token | llm.completed | llm.timeout
--   tts.first_byte | tts.completed | tts.timeout
--   feedback.submitted

-- =======================
-- 7. Model runs (A/B + cost tracking)
-- =======================
CREATE TABLE model_runs (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id         UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    turn_id           UUID NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
    model_name        VARCHAR(128) NOT NULL,            -- 'gemma4:e4b'
    model_revision    VARCHAR(128),                     -- Ollama digest
    prompt_hash       VARCHAR(64) NOT NULL REFERENCES prompt_versions(hash),
    temperature       NUMERIC(4,3),
    top_p             NUMERIC(4,3),
    seed              BIGINT,
    input_tokens      INT,
    output_tokens     INT,
    cost_estimate_inr NUMERIC(10,4),                    -- 0 for Ollama local; populated when we add cloud LLMs
    created_at        TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_model_runs_turn ON model_runs(turn_id);
CREATE INDEX idx_model_runs_prompt_hash ON model_runs(prompt_hash);
CREATE INDEX idx_model_runs_model ON model_runs(model_name, model_revision);
-- Justifications: turn lookup (detail view), prompt-version analytics, cross-model comparisons for A/B.

-- =======================
-- 8. Failed turns (dead letter)
-- =======================
CREATE TABLE failed_turns (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    conversation_id UUID,                                -- nullable; convo may not exist
    turn_index      INT,
    stage           VARCHAR(32) NOT NULL,                -- 'stt'|'llm'|'tts'|'persist'
    raw_payload     JSONB NOT NULL,
    error_code      VARCHAR(64),
    error_message   TEXT,
    request_id      VARCHAR(128),
    retry_count     INT DEFAULT 0,
    last_retry_at   TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_failed_turns_recent ON failed_turns(created_at DESC);
-- Justification: dashboard "show me the last N failures".

-- =======================
-- 9. Audit log (PII access trail)
-- =======================
CREATE TABLE audit_log (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id     UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
    actor         VARCHAR(255) NOT NULL,                 -- tester_name or admin id
    action        VARCHAR(64) NOT NULL,                  -- 'view_conversation'|'export_data'|'delete_conversation'
    resource_type VARCHAR(64),
    resource_id   UUID,
    metadata      JSONB,
    request_id    VARCHAR(128),
    created_at    TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_audit_actor ON audit_log(actor, created_at DESC);
CREATE INDEX idx_audit_resource ON audit_log(resource_type, resource_id);
-- Justification: "who accessed conversation X" and "what did user Y do this week".
```

**Default tenant.** All v1-local rows use `tenant_id = '00000000-0000-0000-0000-000000000000'`. The column exists so multi-tenant migrations later are additive.

---

## E. Repository Layout (Final)

```
callidate/
├── README.md
├── BIBLE.md                            # ← this file
├── PROMPTS.md                          # one paste-per-stage prompt
├── PROJECT_SPEC.md                     # locked spec (read-only)
├── BIBLE_BUILDER_PROMPT.md             # archived meta-prompt
├── Makefile                            # workspace top-level commands
├── .env                                # committed defaults (no secrets)
├── .env.dev                            # committed dev defaults
├── .env.dev.local                      # gitignored, per-developer
├── .env.example                        # template
├── .gitignore
├── .pre-commit-config.yaml
├── .gitleaks.toml
├── pyproject.toml                      # workspace ruff/mypy config (agent inherits)
├── package.json                        # workspace pnpm root (optional)
│
├── agent/
│   ├── Dockerfile
│   ├── pyproject.toml
│   ├── uv.lock
│   ├── alembic.ini
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py                     # LiveKit worker entrypoint
│   │   ├── http_app.py                 # FastAPI admin port
│   │   ├── config.py                   # pydantic-settings
│   │   ├── errors.py
│   │   ├── logging_setup.py
│   │   ├── domain/
│   │   │   ├── __init__.py
│   │   │   ├── models.py               # Conversation, Turn dataclasses
│   │   │   └── events.py               # event-type constants + payloads
│   │   ├── services/
│   │   │   ├── __init__.py
│   │   │   ├── sarvam_stt.py
│   │   │   ├── sarvam_tts.py
│   │   │   ├── ollama_llm.py
│   │   │   ├── storage.py
│   │   │   └── prompt_registry.py
│   │   ├── repositories/
│   │   │   ├── __init__.py
│   │   │   ├── base.py                 # Protocols
│   │   │   ├── pg.py                   # asyncpg pool + transaction helper
│   │   │   ├── conversations.py
│   │   │   ├── turns.py
│   │   │   ├── feedback.py
│   │   │   ├── events.py
│   │   │   └── prompts.py
│   │   ├── middleware/
│   │   │   ├── __init__.py
│   │   │   ├── correlation.py
│   │   │   ├── request_log.py
│   │   │   └── rate_limit.py           # no-op in dev, token-bucket in prod
│   │   ├── observability/
│   │   │   ├── __init__.py
│   │   │   └── metrics.py
│   │   └── api/
│   │       ├── __init__.py
│   │       └── health.py
│   ├── migrations/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/
│   │       └── 0001_initial.py
│   ├── prompts/                        # scenario .md files
│   │   ├── candidate_screening.md
│   │   ├── employee_query.md
│   │   ├── onboarding.md
│   │   └── exit_interview.md
│   ├── scripts/
│   │   ├── pull_gemma.sh
│   │   ├── warmup_ollama.py
│   │   └── export_training_data.py
│   ├── fixtures/
│   │   ├── sarvam_stt_hello.cassette.yaml
│   │   ├── sarvam_tts_hello.cassette.yaml
│   │   └── ollama_chat_hello.cassette.yaml
│   └── tests/
│       ├── conftest.py
│       ├── unit/
│       ├── integration/
│       └── contract/
│
├── web/
│   ├── Dockerfile
│   ├── package.json
│   ├── pnpm-lock.yaml
│   ├── next.config.mjs
│   ├── tsconfig.json
│   ├── tailwind.config.ts
│   ├── postcss.config.mjs
│   ├── .eslintrc.cjs
│   ├── middleware.ts
│   ├── app/
│   │   ├── layout.tsx
│   │   ├── globals.css
│   │   ├── page.tsx
│   │   ├── admin/
│   │   │   ├── layout.tsx
│   │   │   ├── page.tsx
│   │   │   └── [id]/page.tsx
│   │   └── api/v1/
│   │       ├── token/route.ts
│   │       ├── scenarios/route.ts
│   │       ├── conversations/route.ts
│   │       ├── feedback/route.ts
│   │       ├── healthz/route.ts
│   │       ├── readyz/route.ts
│   │       └── admin/
│   │           ├── conversations/route.ts
│   │           ├── conversations/[id]/route.ts
│   │           └── export/route.ts
│   ├── components/
│   │   ├── VoiceRoom.tsx
│   │   ├── ScenarioPicker.tsx
│   │   ├── FeedbackWidget.tsx
│   │   ├── TranscriptLive.tsx
│   │   ├── EndRatingModal.tsx
│   │   └── ui/                         # shadcn primitives
│   ├── lib/
│   │   ├── logger.ts                   # pino
│   │   ├── api.ts
│   │   ├── types.ts
│   │   ├── validators.ts               # zod
│   │   ├── livekit.ts                  # token generator + client helpers
│   │   ├── auth.ts                     # HMAC cookie
│   │   └── db.ts                       # pg pool from web → Postgres
│   └── __tests__/
│       ├── unit/
│       └── e2e/
│           └── smoke.spec.ts
│
├── db/
│   ├── init.sql                        # EXTENSION creation only
│   └── seed.sql                        # four scenario rows
│
├── infra/
│   ├── compose/
│   │   ├── docker-compose.yml
│   │   ├── docker-compose.dev.yml
│   │   └── docker-compose.prod.yml
│   └── ci/
│       └── github/
│           ├── ci.yml
│           └── security.yml
│
├── scripts/
│   ├── verify-phase-0.sh
│   ├── verify-phase-1.sh
│   ├── verify-phase-2.sh
│   ├── verify-phase-3.sh
│   ├── verify-phase-4.sh
│   ├── verify-phase-5.sh
│   ├── verify-phase-6.sh
│   ├── verify-phase-7.sh
│   └── seed.sh
│
└── docs/
    ├── ARCHITECTURE.md
    ├── RUNBOOK.md
    ├── SECURITY.md
    ├── DATA_RETENTION.md
    └── adr/
        ├── 0000-template.md
        ├── 0001-env-profile-strategy.md
        ├── 0002-logging-format.md
        ├── 0003-error-envelope.md
        ├── 0004-secrets-management.md     # filled in Phase 9
        ├── 0005-deployment-target.md      # filled in Phase 9
        ├── 0006-background-jobs.md        # placeholder
        ├── 0007-observability-stack.md    # filled in Phase 9
        ├── 0008-auth-provider.md          # filled in Phase 8
        └── 0009-multi-tenancy.md          # placeholder
```

---

## F. Phased Development Plan

**Granularity rule.** A Stage is a session-sized chunk: 30–120 minutes of work for an engineer with the relevant prompt. Each has a single goal, an explicit Definition of Done, and a verify script.

### Phase 0 — Foundation (no app code)

**Goal:** repo scaffolding, code-quality plumbing, secret hygiene, CI skeleton.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 0.1 | Repo bootstrap | Initialize git repo + base files | `README.md`, `.gitignore` (Python+Node+Mac+IDE), `LICENSE` placeholder, top-level `Makefile` stub, `pyproject.toml` workspace, `package.json` workspace | `git status` clean; `make help` lists commands |
| 0.2 | Code-quality scaffolding | Pre-commit + linters + formatters | `.pre-commit-config.yaml` (ruff, mypy, eslint, prettier, gitleaks, end-of-file-fixer, trailing-whitespace, check-yaml); `agent/pyproject.toml` ruff+mypy config; `web/.eslintrc.cjs`, `web/.prettierrc.json`; `commitlint.config.js` (conventional commits) | `pre-commit run --all-files` passes on empty repo |
| 0.3 | Env profiles + secret hygiene | Profile-based config + `.env` discipline + first ADR | `.env`, `.env.dev`, `.env.dev.example`, `.env.prod.example`, `.gitleaks.toml`; `docs/adr/0001-env-profile-strategy.md` | Gitleaks pre-commit hook installed; `.env*.local` git-ignored |
| 0.4 | Makefile + ADRs 0002/0003 | Workspace commands + decision docs for logging and error envelope | `Makefile` with `up`, `down`, `logs`, `verify-phase-*` stubs; `docs/adr/0000-template.md` (Nygard); `docs/adr/0002-logging-format.md`; `docs/adr/0003-error-envelope.md` | `make help` ≥ 10 targets listed |
| 0.5 | CI skeleton | GitHub Actions wiring (lint, type, test, gitleaks, trivy) | `infra/ci/github/ci.yml`, `infra/ci/github/security.yml` (warning-only Trivy + pip-audit + pnpm audit) | Push to a sandbox branch → workflow green (or yellow w/o blocking) |

**Phase 0 gate:** `bash scripts/verify-phase-0.sh` exits 0 — pre-commit installed, gitleaks scan passes, 3 ADRs present, CI workflow files valid (`actionlint` clean).

---

### Phase 1 — Infrastructure up

**Goal:** Docker services come up healthy; schema migrations work; LiveKit dev server reachable; Ollama on host with `gemma4:e4b` pulled.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 1.1 | Compose overlays | Base + dev + (placeholder) prod compose | `infra/compose/docker-compose.yml` (base: postgres, minio, livekit, agent, web placeholders), `docker-compose.dev.yml` (port mappings, volumes), `docker-compose.prod.yml` (no exposed ports except 80/443). `.env` wiring via `env_file`. | `make up` brings 4 services to `healthy`; `docker compose ps` shows green |
| 1.2 | Postgres + Alembic baseline | Alembic init + 0001_initial migration with full §D schema | `agent/alembic.ini`, `agent/migrations/env.py` (async engine), `agent/migrations/versions/0001_initial.py`; `db/init.sql` (extensions only); `db/seed.sql` (four scenarios with default speakers) | `make migrate` runs `alembic upgrade head` against the dev DB; `psql -c '\dt'` shows 9 tables; `seed.sql` loads 4 scenarios |
| 1.3 | MinIO private + signed URLs | Bucket creation (private), signed-URL helper utility | `infra/compose/docker-compose.yml` includes `minio` + `minio-init` (creates private bucket, **no** anon policy); `agent/app/services/storage.py` (stub with `get_signed_url(key, expires=900)`) | Bucket `hr-voice-recordings` exists, returns 403 on direct fetch, returns 200 via signed URL |
| 1.4 | LiveKit dev + healthchecks | LiveKit dev server reachable; healthcheck wired | LiveKit container config; healthcheck via `livekit-cli` ping; agent + web container healthchecks (curl `/healthz`); aggregate `make health` | `make health` reports all services OK |
| 1.5 | Ollama setup | Pull `gemma4:e4b` + warmup probe script | `agent/scripts/pull_gemma.sh` (idempotent — checks `ollama list`), `agent/scripts/warmup_ollama.py` (sends a 1-token request to wake the model). Documented requirement: ≥ 16 GB unified memory recommended; `gemma4:e2b` fallback documented | `bash agent/scripts/pull_gemma.sh` succeeds; `curl http://localhost:11434/api/tags` lists `gemma4:e4b` |

**Phase 1 gate:** `bash scripts/verify-phase-1.sh` — `make up` → 5 services healthy in ≤ 90s; `\dt` shows 9 tables + 4 scenarios; signed-URL roundtrip works; Ollama lists the model.

---

### Phase 2 — Agent Skeleton

**Goal:** Python agent process boots, exposes health/metrics, has structured logs, typed errors, DB pool, repositories — **no voice yet**.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 2.1 | Package layout | `agent/app` package + `pyproject.toml` + `uv.lock` | `agent/pyproject.toml` (deps: `livekit-agents~=1.5`, `livekit-plugins-sarvam`, `livekit-plugins-openai`, `livekit-plugins-silero`, `fastapi`, `uvicorn`, `asyncpg`, `pydantic-settings`, `structlog`, `tenacity`, `prometheus-client`, `boto3`, `httpx`); `agent/uv.lock`; `agent/app/__init__.py`; multistage `agent/Dockerfile` (non-root, `python:3.13-slim`) | `uv sync` succeeds; `uv run python -c "import app"` succeeds; image builds < 2 min |
| 2.2 | Config | pydantic-settings w/ profile loading + fail-fast | `agent/app/config.py` (`Settings(BaseSettings)`, `model_config = SettingsConfigDict(env_file=...)`), reads `CALLIDATE_ENV`; fields cover all §C.3 keys; boot logs `config.loaded` (no values) | Boot with missing `SARVAM_API_KEY` exits 78 with structured error |
| 2.3 | Structured logging | structlog setup + redaction processor | `agent/app/logging_setup.py` (configures structlog JSONRenderer + redaction filter for §C.1 fields) | First log line on boot is JSON with mandatory fields; `Authorization` token never appears in test |
| 2.4 | Typed errors | Exception hierarchy + envelope helper | `agent/app/errors.py` with all classes per §C.2; helper `to_envelope(exc) -> dict` | `pytest tests/unit/test_errors.py` covers serialization + hierarchy |
| 2.5 | FastAPI admin port + middleware | HTTP app for /healthz, /readyz, /metrics, /v1/... + correlation ID middleware | `agent/app/http_app.py` (FastAPI factory), `middleware/correlation.py`, `middleware/request_log.py`, `middleware/rate_limit.py` (no-op in dev) | `curl :8080/healthz` returns 200 JSON; every response carries `x-request-id` |
| 2.6 | DB pool + repositories | asyncpg pool + transaction helper + repository Protocols + concrete implementations for scenarios/conversations/turns/feedback/events/prompts | `agent/app/repositories/{base,pg,conversations,turns,feedback,events,prompts}.py`; integration tests against testcontainers Postgres | Repository roundtrip test inserts then reads back a `Conversation` |
| 2.7 | Health, readiness, metrics | Implement `/healthz`, `/readyz` (DB+MinIO+Ollama), `/metrics` | `agent/app/api/health.py`; `agent/app/observability/metrics.py` (Prometheus client w/ the four required histograms) | `/readyz` returns 503 when Ollama down; `/metrics` shows zero-count histograms |

**Phase 2 gate:** agent boots in dev profile; `/healthz` 200; `/readyz` 200 once deps up; mypy + ruff clean; tests green; coverage ≥ 50%.

---

### Phase 3 — External Adapters (wrappers, not from scratch)

**Goal:** thin observability+resilience wrappers around the official `livekit-plugins-sarvam` and `livekit-plugins-openai` (for Ollama), plus a MinIO storage helper. **All contract-tested against recorded fixtures.**

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 3.1 | Sarvam STT wrapper | Configure `sarvam.STT(model="saaras:v3", mode="codemix", language_code="hi-IN")` with timeout/retry/CB + correlation; record contract fixture | `agent/app/services/sarvam_stt.py` (subclass or wrap `sarvam.STT`); `agent/tests/contract/test_sarvam_stt.py` w/ `pytest-recording` cassette in `agent/fixtures/` | Contract test passes against cassette w/ network blocked; CB opens after 5 failures |
| 3.2 | Sarvam TTS wrapper | Configure `sarvam.TTS(model="bulbul:v3", target_language_code="hi-IN", speaker=<scenario_default>)`; per-scenario speaker resolution | `agent/app/services/sarvam_tts.py` + contract test + cassette | TTS returns audio bytes; speaker is sourced from `scenarios.default_speaker` |
| 3.3 | Ollama LLM wrapper | Use `livekit-plugins-openai` pointed at Ollama's OpenAI-compat endpoint (`http://host.docker.internal:11434/v1`, model `gemma4:e4b`); add streaming + warmup probe + per-turn metrics | `agent/app/services/ollama_llm.py`; warmup hook in agent boot; contract fixture | Streaming tokens flow in test; first-token latency logged; warmup completes before agent reports `ready` |
| 3.4 | MinIO storage adapter | boto3 client + `put_audio(key, bytes, content_type) -> url` + `get_signed_url(key, expires=900)` | `agent/app/services/storage.py` (now full); unit + integration tests | Upload 1KB synthetic WAV → retrieve via signed URL → audio bytes match |

**Phase 3 gate:** all four contract tests green with `--block-network`; CB behavior verified; p95 fixture-replay STT < 1.0s; redaction filter masks Sarvam API key in all error paths.

---

### Phase 4 — Voice Pipeline

**Goal:** A LiveKit `Agent` joins a room, hears the user, talks back. Per-turn data persisted. Latency budget respected.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 4.1 | Worker + Agent skeleton | LiveKit `WorkerOptions` registered; entry CLI (`python -m app.main start`); echo-mode Agent (no LLM yet) | `agent/app/main.py` (entrypoint, `JobContext` handler, `Agent`, `AgentSession`) | `python -m app.main dev` connects to LiveKit; test browser joining the same room hears its own echo |
| 4.2 | Silero VAD | Wire `livekit-plugins-silero` VAD into `AgentSession` | Update `main.py`; expose VAD sensitivity via env | Logs show `speech_start` / `speech_end` events on real audio |
| 4.3 | Full session compose | `AgentSession(vad=silero, stt=sarvam, llm=openai→ollama, tts=sarvam)` + system prompt loading from `prompts/` | `main.py` updated; prompt registry integration; per-room context (scenario_id from participant metadata) | User says "Namaste" in browser → hears Hinglish reply within 3s (cold) / 1.5s (warm) |
| 4.4 | Per-turn persistence | On `turn.completed`, insert `turns` row, `events` rows, `model_runs` row; upload user + TTS audio to MinIO | New helper `agent/app/domain/persistence.py` hooked via session callbacks | `psql` shows correct rows after a 3-turn conversation; audio fetchable via signed URL |
| 4.5 | Latency instrumentation | Wrap each component to emit `*_latency_ms` metrics + breach warnings | `observability/metrics.py` extended; Prometheus shows turn latency histogram | `/metrics` exposes `callidate_turn_latency_ms_bucket{component=...}` with non-zero counts |
| 4.6 | Dead-letter | On any per-turn failure (STT/LLM/TTS/persist), insert `failed_turns` row; on DB unavailable, append `/var/log/callidate/failed_turns.jsonl` | `domain/persistence.py` failure path; unit + integration tests with forced failures | Killing Postgres mid-turn → reconnect → `failed_turns.jsonl` has the orphan row |

**Phase 4 gate:** 3-turn Hinglish conversation completes end-to-end; warm p95 total latency ≤ 1.8s; all DB rows correct; one forced-failure test → entry in dead-letter.

---

### Phase 5 — Web App

**Goal:** Tester opens `localhost:3000`, picks a scenario, talks, gives feedback, ends with a rating.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 5.1 | Next.js shell | Next.js 16 (app router) + Tailwind + shadcn/ui init | `web/package.json`, `next.config.mjs`, `tailwind.config.ts`, `app/layout.tsx`, `app/globals.css`, `components/ui/*` (shadcn `button`, `card`, `dialog`, `input`, `select`) | `pnpm dev` serves `/` with shadcn button visible |
| 5.2 | Security middleware + logging | `middleware.ts` (CSP, CORS, correlation ID, secure headers per §C.4); `lib/logger.ts` (pino w/ redact) | Files exist; every response has the headers | Browser devtools shows CSP; `lib/logger.ts` masks `password` in test |
| 5.3 | Token + Zod + idempotency | `/api/v1/token` (LiveKit token), `/api/v1/scenarios`; Zod schemas in `lib/validators.ts`; rate-limit shim middleware; `Idempotency-Key` honored | Route files + LiveKit `AccessToken` (livekit-server-sdk) | `curl -X POST /api/v1/token` with body validates; duplicate `Idempotency-Key` returns cached response |
| 5.4 | Scenario picker page | `/` page with tester name input + scenario select → button → POST `/api/v1/conversations` | `app/page.tsx`, `components/ScenarioPicker.tsx`, `app/api/v1/conversations/route.ts` | Selecting a scenario + name → creates a conversation row; rejects empty name |
| 5.5 | VoiceRoom | `components/VoiceRoom.tsx` using `@livekit/components-react` — request mic, join room w/ token, show connection state | LiveKit React SDK wired; mic permission prompt; "End" button | Browser joins room; agent connects; you can speak and hear reply |
| 5.6 | Live transcript | Subscribe to LiveKit data channel from agent; render rolling transcript of user + assistant | `components/TranscriptLive.tsx`; agent publishes `transcript` events on data channel during turns | Transcript updates in real time during a turn |
| 5.7 | Feedback widget | Per-turn 👍/👎/✎ buttons + correction text dialog → POST `/api/v1/feedback` | `components/FeedbackWidget.tsx`, `app/api/v1/feedback/route.ts` (Zod-validated) | Clicking 👎 + entering correction creates a `turn_feedback` row |
| 5.8 | Conversation lifecycle | "End" → modal asking 1-5 stars + note → PATCH `/api/v1/conversations/[id]` with `ended_at`, `overall_rating`, `notes`; redirects home | `components/EndRatingModal.tsx`; PATCH route | DB row updated; UI returns to scenario picker |

**Phase 5 gate:** browser-driven smoke flow (Playwright) — start → 3-turn convo → feedback → end-rating → see in `/admin` list. Lighthouse a11y ≥ 90; CSP present.

---

### Phase 6 — Admin & Export

**Goal:** Review past conversations, play audio, export JSONL.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 6.1 | Auth shim | `/admin` guarded by signed HMAC cookie; login page reads `ADMIN_SHARED_PASSWORD` env; ADR-0008 placeholder | `web/lib/auth.ts`, `app/admin/login/page.tsx`, `app/admin/layout.tsx` guard | Unauthenticated `/admin` → 302 to login; correct password → cookie set |
| 6.2 | Conversation list | `/admin` page lists conversations (cursor pagination, filters: scenario, date, min rating, has-corrections) | `app/admin/page.tsx`, `app/api/v1/admin/conversations/route.ts` (cursor pagination), `components/admin/Filters.tsx` | Loads 25 rows; "Next" button advances cursor; filters narrow results |
| 6.3 | Detail view + audio + retroactive curation | `/admin/[id]` with per-turn transcript + signed-URL audio playback + **per-turn admin rating widget** (👍/👎/✎ + error-tag dropdown + "include this turn" toggle), **per-conversation "include this conversation" toggle**, audit-log entry on every view and every curation change | `app/admin/[id]/page.tsx`, `app/api/v1/admin/conversations/[id]/route.ts`, `app/api/v1/admin/turns/[id]/route.ts` (PATCH for include flag), `app/api/v1/admin/feedback/route.ts` (admin-source POST/PUT — UPSERT on `(turn_id, source='admin')`), reuses `<FeedbackWidget mode="admin">` from 5.7; audit_log inserts for `view_conversation`, `rate_turn`, `toggle_include` | (a) audio plays in browser; (b) viewing inserts an audit row; (c) admin 👎 + tag "factual" + correction inserts a `turn_feedback` row with `source='admin'`; (d) admin un-ticks include on a turn → JSONL export omits that turn |
| 6.4 | JSONL export (fine-tune ready) | `scripts/export_training_data.py` + `/api/v1/admin/export` — Gemma chat-format JSONL, content-hash filename, **corrected_text substitution**, **admin-rating preferred over tester-rating**, **include_in_training filters at both conversation and turn level**, embedded metadata block | Script + route; output `train_<sha256_first_12>.jsonl`; `agent/scripts/check_jsonl.py` validator | Export of 3 sample conversations: (a) lines that had `corrected_text` show the corrected version as the assistant message, not the original; (b) turns flipped `include_in_training=FALSE` are absent; (c) each line carries `metadata.conversation_id`, `metadata.scenario`, `metadata.prompt_version_hash`, `metadata.overall_rating`, `metadata.tags`, `metadata.source_of_truth ∈ {"original","admin_corrected","tester_corrected"}`; (d) ADR-0010 lints clean |

**Phase 6 gate:** admin flow works end-to-end (list → detail → audio playback → per-turn rate/tag/include toggle → conversation include toggle → export); export honors include flags and substitutes `corrected_text`; audit_log captures every view and every curation mutation; ADR-0010 committed.

---

### Phase 7 — Prompt Library + v1-Local Smoke

**Goal:** Four real HR scenarios authored. Conversation persists `prompt_version` correctly. Manual smoke test passes.

| # | Title | Goal | Key Deliverables | Acceptance |
|---|---|---|---|---|
| 7.1 | Prompt registry | Load `prompts/*.md` at boot; compute SHA-256; upsert into `prompt_versions`; conversation row pins `prompt_version` | `agent/app/services/prompt_registry.py`; integration test | Editing a prompt + restarting agent → new hash row; old conversations still resolve old content |
| 7.2 | Authored `candidate_screening.md` | Hinglish system prompt for resume-level pre-screening | `agent/prompts/candidate_screening.md` (per §C structure: role / language / objective / guardrails / turn-taking / tone) | A real test conversation in this scenario stays in Hinglish and asks one question at a time |
| 7.3 | Authored `employee_query.md` | Internal employee Q&A (leave policy, payslip queries) | `agent/prompts/employee_query.md` | Same |
| 7.4 | Authored `onboarding.md` | New-hire week-1 checklist conversation | `agent/prompts/onboarding.md` | Same |
| 7.5 | Authored `exit_interview.md` | Warm, empathetic exit interview | `agent/prompts/exit_interview.md` | Same; tone should be noticeably softer |
| 7.6 | Smoke test checklist | `docs/RUNBOOK.md#smoke-test` — 30-min manual flow + sign-off; `make smoke` printable checklist | Document; printable PDF optional | One developer + one tester complete the smoke; all 12 checklist items green |

**Phase 7 gate (== v1-local DONE):** all 12 smoke items green; export of the smoke conversations passes JSONL schema check; turn p95 ≤ 1.8 s warm.

---

### Phase 8 — Hardening (flip dev shortcuts)

**Goal:** Remove dev-only conveniences; make the codebase production-shaped without deploying.

| # | Title | Goal |
|---|---|---|
| 8.1 | Bucket policy review | Confirm MinIO bucket has no anon policy in any profile; add CI check that grep'd compose files contain no `anonymous` policy |
| 8.2 | Enforce rate-limit | Flip `middleware/rate_limit.py` from no-op to enforced in `prod` profile; tests with synthetic floods |
| 8.3 | Real auth scaffold | ADR-0008 decides provider (recommend: NextAuth + GitHub OAuth for internal use); replace HMAC shim |
| 8.4 | CSRF + secure cookies | `next-csrf` (or hand-rolled double-submit) on `POST/PATCH/DELETE`; `SameSite=Lax`; `Secure` flag in prod |
| 8.5 | Dependency + container gates | Flip CI Trivy + pip-audit + pnpm audit from warning to gating; add `actionlint` |
| 8.6 | OWASP top-10 sweep | `docs/SECURITY.md` checklist with explicit pass/fail per OWASP A01–A10 |

**Phase 8 gate:** CI fails on a synthetic high-severity CVE; rate-limit returns 429 in a smoke test; CSRF blocks an unauth POST; SECURITY.md filled.

---

### Phase 9 — Production Readiness

**Goal:** Make the local thing deployable to DigitalOcean.

| # | Title | Goal |
|---|---|---|
| 9.1 | Deployment target ADR | ADR-0005 chooses among DO App Platform / Droplet+Compose / Droplet+k3s — **recommended: Droplet (8 GB) + docker compose**, justification: Ollama needs persistent VM + GPU not a feature here |
| 9.2 | TLS termination | Caddy as reverse proxy on the Droplet; Let's Encrypt automated; ADR captures Caddy vs Traefik decision |
| 9.3 | Secrets management | ADR-0004 picks Doppler (recommended) vs SOPS vs Vault; cutover plan documented |
| 9.4 | Observability stack | ADR-0007 picks Grafana Cloud (recommended) vs self-host Loki+Prometheus+Grafana; wire Promtail + scrape `/metrics` |
| 9.5 | Backups | `pg_dump` cron → DO Spaces (encrypted); `mc mirror` for MinIO → DO Spaces; restore-tested |
| 9.6 | RUNBOOK | `docs/RUNBOOK.md` complete: deploy, rollback, on-call, common incidents |
| 9.7 | Load + rollback | k6 script (10 concurrent conversations, 5-minute soak); rollback procedure dry-run |

**Phase 9 gate:** staging deploy on DO works, TLS green, backup restored to a scratch DB, k6 soak passes p95 ≤ 2.0 s, rollback completed in ≤ 5 min.

---

## G. Phase Gates

Each gate is a single script that exits 0/non-zero.

| Phase | Verify Command | What it Asserts |
|---|---|---|
| 0 | `bash scripts/verify-phase-0.sh` | Pre-commit installed; gitleaks pass; 3 ADRs exist; CI YAML valid |
| 1 | `bash scripts/verify-phase-1.sh` | `make up` → 5 services healthy; 9 DB tables + 4 scenarios; MinIO private; Ollama lists `gemma4:e4b` |
| 2 | `bash scripts/verify-phase-2.sh` | Agent boots dev profile; `/healthz` 200; `/readyz` 200; mypy + ruff clean; coverage ≥ 50% |
| 3 | `bash scripts/verify-phase-3.sh` | 4 contract tests green w/ `--block-network`; CB opens at 5 failures; fixture p95 < 1.0 s |
| 4 | `bash scripts/verify-phase-4.sh` | 3-turn Hinglish convo persists fully; warm p95 ≤ 1.8 s; dead-letter has 1 row from forced failure |
| 5 | `bash scripts/verify-phase-5.sh` | Playwright smoke completes; CSP header present; Lighthouse a11y ≥ 90 |
| 6 | `bash scripts/verify-phase-6.sh` | Admin login → list → detail → audio playback → retroactive rate/tag/include toggle → export JSONL valid with substitution + metadata + include filters honored |
| 7 | `bash scripts/verify-phase-7.sh` | 4 prompts loaded; prompt_version pinned; 12-item smoke checklist passes |
| 8 | `bash scripts/verify-phase-8.sh` | Rate-limit 429; CSRF block; Trivy high-sev fail; OWASP checklist signed |
| 9 | `bash scripts/verify-phase-9.sh` | DO staging deploy ✅; TLS ✅; backup restore ✅; k6 soak p95 ≤ 2.0 s; rollback dry-run ≤ 5 min |

Phase N+1 cannot begin until N's gate passes. The `Makefile` enforces ordering: `make phase-N` runs only if `phase-N-1.gate` marker file exists.

---

## H. Failure-Mode Catalog

For each external dependency: failure mode → detection → system response → user-visible behavior.

### H.1 Sarvam STT/TTS

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| 5xx | httpx response status | Retry (3x w/ jitter); if exhausted → CB opens | "Sorry, I didn't catch that. Could you repeat?" (TTS canned, pre-recorded) |
| 4xx (bad key) | 401/403 | No retry; structured `ERROR` log; `failed_turns` row | UI shows banner "service unavailable, contact admin" |
| Slow (> 8s STT, > 6s TTS) | httpx timeout | Cancel; emit `stt.timeout` event; retry once | Same canned re-prompt |
| Quota exhausted | Specific Sarvam error code | CB opens immediately (don't waste retries) | Admin sees an alert event in `/admin` |
| Garbage transcript ("uh huh uh huh") | Heuristic: < 3 chars after trim, OR repetition ratio > 0.8 | Treat as silence; ask follow-up | "Sorry, could you say that again louder?" |
| WebSocket disconnect mid-stream | Library callback | Reconnect within 2 s; resume | Brief audible glitch |

### H.2 Ollama / Gemma

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| Not warm (cold first token > 8 s) | First-token timer | Send warmup ping on agent boot; if still cold, return canned "ek sec" filler | User hears "Ek sec…" (filler) then real reply |
| OOM | HTTP 500 + `ollama` log inspection | CB opens; degrade to shorter context (last 4 turns instead of 20) | Slight quality drop, conversation continues |
| Hung (>15s wall) | Total-time guard | Cancel HTTP request; `llm.timeout` event; canned response | Same canned re-prompt |
| Repetition loop | Output similarity check (Jaccard > 0.9 over last 3 turns) | Force re-prompt with `temperature += 0.1` | User hears slightly different reply |
| Off-topic / language drift | Hinglish detector heuristic (Devanagari + ASCII ratio) | Inject system reminder; if still drifts → log warning, do not block | None visible (drift just logged) |
| Model missing | `/api/tags` lacks `gemma4:e4b` | `/readyz` returns 503; agent refuses to mark ready | UI shows "service starting…" |

### H.3 Postgres

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| Pool exhausted | asyncpg `TooManyConnectionsError` | Backpressure: cap concurrent conversations; queue with 30s timeout | UI shows "busy, try in 30s" |
| Connection drop | asyncpg disconnect | Auto-reconnect via pool config | Brief delay |
| Slow query (> 5s) | Server-side `statement_timeout = 5000` | Cancel; turn persists to dead-letter | Conversation may end; admin sees alert |
| Disk full | OS-level | `/readyz` flips to 503; new conversations rejected | UI banner |

### H.4 MinIO

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| PUT fails | boto3 exception | Retry 3x; if still fails → write to dead-letter w/ raw audio base64 | Conversation continues w/o audio storage; admin will see `audio_url=null` |
| Disk full | `/readyz` checks via `HEAD bucket` | Service marked not-ready | UI banner |
| Signed URL expired during playback | Browser audio element error | Re-request fresh URL | Brief reload of audio control |

### H.5 LiveKit

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| Room dropped mid-turn | LiveKit disconnect event | Persist partial turn to `failed_turns`; UI prompts reconnect | "Connection lost — click reconnect" |
| ICE failure | LiveKit ICE state | Surface to UI; suggest network change | Banner |
| Peer count limit (dev mode) | LiveKit error | Reject new joins; admin sees alert | UI shows "session at capacity" |

### H.6 Browser / User

| Failure | Detection | System Response | User-Visible |
|---|---|---|---|
| Mic permission denied | `getUserMedia` reject | Friendly UI explainer + browser-specific instructions | Modal with reset steps |
| Tab closed mid-turn | LiveKit participant-left event | Mark conversation `ended_at = NOW()`; persist partial turn | None (intentional close) |
| Multi-tab same tester | participant_identity collision | Reject second tab w/ message | UI banner |
| Double-click Start | Idempotency-Key on POST `/api/v1/conversations` | Return original conversation | None — just no duplicate |
| Page reload during convo | New session entirely | Mark old conversation ended; start fresh | User has to re-pick scenario |

---

## I. Risk Register

| # | Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|---|
| 1 | Sarvam free-tier quota exhausted mid-day | M | M | Recorded contract-test fixtures; cache repeated TTS phrases ("Ek sec…"); admin sees quota events | _backend_ |
| 2 | Gemma 4 E4B Hinglish quality unproven | H | H | Phase 7 smoke test is the gate; fast prompt-iteration loop via PROMPTS.md re-rolls; planned fine-tune from JSONL exports | _ML_ |
| 3 | Ollama OOM on a 16 GB Mac (browser+docker+model competing) | M | M | Document min 16 GB requirement; `gemma4:e2b` fallback path; warm-keep w/ `keep_alive=5m` | _backend_ |
| 4 | End-to-end latency > 2 s on warm pipeline | M | H | Streaming pipe through all 3 services; pre-emptive TTS first-byte log; Phase 4.5 metrics | _backend_ |
| 5 | LiveKit Agents 1.5 API churn (still maturing) | M | M | Pin minor version `~=1.5.11`; ADR if forced to upgrade; thin wrappers around plugins | _backend_ |
| 6 | PII leakage to logs | L | H | Phase 0 redaction filter + unit tests; gitleaks; manual spot-check in code review | _backend_ |
| 7 | Single-developer machine = single point of failure for testers | M | L | Phase 9 (deployment to DO) graduates this; meanwhile, document the limitation | _ops_ |
| 8 | Schema lock-in (early choices we'll regret) | L | M | Alembic from Phase 1; soft-delete + tenant_id reduce lock-in; ADRs document tradeoffs | _backend_ |
| 9 | Sarvam endpoint shape change | L | M | Contract fixtures catch drift; pin `livekit-plugins-sarvam ~=1.2`; weekly cassette refresh job in Phase 8 | _backend_ |
| 10 | Build complexity scares colleagues away from testing | M | M | `make up` single command; `RUNBOOK.md` 1-pager; smoke test checklist; warm welcome doc | _DX_ |

---

## J. ADR Index

| ADR | Title | Status | Decided In |
|---|---|---|---|
| 0000 | Template (Nygard) | — | Phase 0.4 |
| 0001 | Env / profile strategy (CALLIDATE_ENV + 3 profiles) | Accepted | Phase 0.3 |
| 0002 | Logging format (structlog JSON + pino) | Accepted | Phase 0.4 |
| 0003 | Error envelope shape | Accepted | Phase 0.4 |
| 0004 | Secrets management (local + prod) | Proposed | Phase 9.3 |
| 0005 | Deployment target on DO | Proposed | Phase 9.1 |
| 0006 | Background-job system (asyncio task vs arq vs Celery) | Open | TBD |
| 0007 | Observability stack | Proposed | Phase 9.4 |
| 0008 | Auth provider for `/admin` | Proposed | Phase 8.3 |
| 0009 | Multi-tenancy approach (single-DB tenant_id vs schema-per-tenant) | Open | TBD |
| 0010 | Fine-tune data curation model (sources, tags, include flags, JSONL substitution) | Accepted | Phase 6.3 |
| 0011 | Sarvam fixture recording strategy | Open | TBD |

---

## K. Glossary

- **Turn** — one user utterance + one assistant response. Boundaries defined by Silero VAD speech_start/speech_end.
- **Conversation** — a sequence of turns sharing one LiveKit room, one scenario, one prompt_version.
- **Scenario** — one of four HR personas (candidate_screening, employee_query, onboarding, exit_interview). Defines system prompt + default TTS speaker.
- **Model run** — one invocation of the LLM for one turn. Logged with model, prompt hash, sampling params, token counts.
- **Prompt version** — content-addressed hash of a scenario's prompt file at the time of use.
- **Fixture / cassette** — a recorded HTTP interaction (via `pytest-recording`) used to play back Sarvam/Ollama responses in tests.
- **Gate** — a verify script that must exit 0 before the next phase begins.
- **Profile** — `dev` / `staging` / `prod` config selected by `CALLIDATE_ENV`. Toggles enforcement of dev-only shortcuts.
- **Dead letter** — a row in `failed_turns` (or JSONL fallback) recording a turn that couldn't be processed/persisted. Never lost.
- **Correlation ID** — UUIDv4 originated in the browser, propagated through web → agent → Sarvam, logged on every line.
- **Codemix** — Sarvam Saaras v3 mode designed for Hindi-English mixed speech; matches our Hinglish target.
- **admin-port-thread** — The FastAPI admin port (`/healthz`, `/readyz`, `/metrics` on :8080) runs on a dedicated daemon thread inside the LiveKit worker process. Chosen over an `asyncio.create_task(serve_http())` inside `entrypoint()` because LiveKit's default `JobExecutorType.PROCESS` spawns one child process per job — putting uvicorn in `entrypoint` would race for :8080 from job two onwards. The thread lives on the parent worker process only (spawn-mode multiprocessing carries no threads to children), owns its own asyncio loop via `asyncio.run(uvicorn.Server.serve())`, and is daemonised so a wedged uvicorn never blocks SIGTERM. Wired in Stage 4.1, `agent/app/main.py:_start_admin_http_thread`.

---

## L. Source Citations

- [Sarvam Speech-to-Text REST](https://docs.sarvam.ai/api-reference-docs/speech-to-text/transcribe) — endpoint, models, language codes, response shape.
- [Sarvam Speech-to-Text Streaming WebSocket](https://docs.sarvam.ai/api-reference-docs/api-guides-tutorials/speech-to-text/streaming-api) — `saaras:v3` modes incl. `codemix`, PCM 16 kHz, VAD signals.
- [Sarvam Text-to-Speech REST](https://docs.sarvam.ai/api-reference-docs/api-guides-tutorials/text-to-speech/rest-api) — `bulbul:v3`, speakers, audio formats, char limits.
- [LiveKit Sarvam plugin guide](https://docs.livekit.io/agents/models/tts/plugins/sarvam/) — `livekit-agents[sarvam]~=1.5`, import path, classes.
- [`livekit-plugins-sarvam` on PyPI](https://pypi.org/project/livekit-plugins-sarvam/) — STT + TTS + LLM capabilities.
- [`livekit-agents` on PyPI](https://pypi.org/project/livekit-agents/) — version `1.5.11` (May 19, 2026), `Agent` + `AgentSession`.
- [LiveKit Agents GitHub](https://github.com/livekit/agents) — `WorkerOptions`, CLI modes, plugin patterns.
- [Ollama `gemma4` library](https://ollama.com/library/gemma4) — `e4b` (9.6 GB), `e2b` (7.2 GB).
- [Gemma 4 Ollama setup](https://avenchat.com/blog/run-gemma-4-in-ollama) — release April 2026 in Ollama v0.20.
- [Gemini Live API overview](https://ai.google.dev/gemini-api/docs/live-api) — alternative S2S model evaluated and rejected for v1 (fine-tune story incompatible).
