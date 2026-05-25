# Callidate

> HR voice AI that conducts **Hinglish** conversations for candidate screening,
> employee queries, onboarding, and exit interviews. The local build is an
> **evaluation harness**: every utterance, response, latency, and rating is
> captured for fine-tuning the LLM later.

---

## What

Callidate runs an HR-domain Hinglish voice agent locally on a developer Mac. A
tester opens `http://localhost:3000`, picks a scenario, holds a ~5-minute
voice call with the agent, hangs up, and the conversation appears in `/admin`
with audio playback and a feedback widget. The pipeline (Sarvam STT → Ollama
LLM → Sarvam TTS, orchestrated by a LiveKit Agents worker) is recorded
turn-by-turn so the resulting JSONL can be used to fine-tune the LLM later.

This repo is the **single source of truth** for engineering decisions; the
documents under `Docs index` below are normative.

---

## Quick start

> Prerequisites: macOS (Apple Silicon, ≥ 16 GB unified memory),
> [OrbStack](https://orbstack.dev/) (or Docker Desktop),
> [`pre-commit`](https://pre-commit.com/) (≥ 4.0),
> [`gitleaks`](https://gitleaks.io/), Node 22+ with Corepack, `make`, `git`.
> Ollama runs **natively** on the host Mac (Metal GPU); the dockerized
> services talk to it via `host.docker.internal:11434`. Detailed setup lives
> in the RUNBOOK (see Docs index).

```bash
# Fill SARVAM_API_KEY + LIVEKIT secrets in .env (single file at repo root)

brew install ollama              # 1. install the LLM runtime (idempotent)
ollama serve &                   # 2. start daemon on http://127.0.0.1:11434
make pull-model                  # 3. pull gemma4:e4b (~9.6 GB, one-time)
make up                          # 4. boot postgres, minio, livekit, agent, web
make warmup                      # 5. keep the model resident (10 min TTL)
open http://localhost:3000       # 6. pick a scenario, start talking
```

On a 16 GB Mac under memory pressure, run `bash agent/scripts/pull_gemma.sh
--small` instead of step 3 to use the lighter `gemma4:e2b` (~7.2 GB) — see
[`BIBLE.md`](./BIBLE.md) §I Risk 3.

`make help` lists every workspace target. `make verify-phase-0` (and the other
`verify-phase-*` targets) runs the gate check for that phase.

### One-time developer setup

Install the git hooks (lint, format, secrets, commitlint) once per clone:

```bash
pre-commit install --install-hooks
```

The hook config (`.pre-commit-config.yaml`) declares both `pre-commit` and
`commit-msg` install types, so a single `pre-commit install` wires every hook.
Run `pre-commit run --all-files` to lint the whole tree on demand.

---

## Tech stack

| Layer | Choice | Notes |
|---|---|---|
| Speech-to-text | **Sarvam `saaras:v3`** | Hinglish codemix mode (HTTPS, `api.sarvam.ai`) |
| Text-to-speech | **Sarvam `bulbul:v3`** | HTTPS, `api.sarvam.ai` |
| LLM | **Ollama `gemma4:e4b`** | Native on host Mac, Metal GPU, OpenAI-compat `/v1` |
| Voice orchestration | **LiveKit Agents 1.5.x** (Python) | `livekit-plugins-sarvam`, `-openai`, `-silero` |
| WebRTC server | **LiveKit dev server** | `:7880`, dev mode locally; TLS-upgraded in prod |
| Web app | **Next.js 16** (TypeScript) | App Router, `/api/v1/...`, `/admin` |
| Database | **Postgres 16** | asyncpg pool; Alembic migrations from day 1 |
| Object storage | **MinIO** | Private bucket only; signed URLs (no anon policy, ever) |
| Container runtime | **OrbStack** (Docker compose) | base + `dev` + `prod` overlays |
| Host OS | **macOS** | Developer Mac (Apple Silicon, ≥ 16 GB unified memory) |
| Deploy target (Phase 9) | **DigitalOcean Droplet** | Caddy TLS, Doppler secrets, daily Postgres + MinIO backups |

See [`BIBLE.md`](./BIBLE.md) §B for the full architecture and §E for the
canonical repository layout.

---

## Docs index

| Doc | Purpose |
|---|---|
| [`BIBLE.md`](./BIBLE.md) | Engineering source of truth — architecture, schema, repo layout, phase plan, gates, risks, ADR index, glossary. Read top-to-bottom once. |
| [`PROMPTS.md`](./PROMPTS.md) | One paste-per-stage prompt to execute every Stage in the 57-stage plan. |
| [`PROJECT_SPEC.md`](./PROJECT_SPEC.md) | Locked product spec (read-only). |
| [`docs/`](./docs/) | Operational docs: `ARCHITECTURE.md`, `RUNBOOK.md`, `SECURITY.md`, `DATA_RETENTION.md` (filled in later phases). |
| [`docs/adr/`](./docs/adr/) | Architecture Decision Records (Nygard format). `0000-template.md` is the template. |

---

## License

See [`LICENSE`](./LICENSE).
