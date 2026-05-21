# HR Voice AI — Local Development Project Specification

## Project Context

Build a local development environment for an HR voice AI product that conducts Hinglish voice conversations for candidate screening, employee queries, onboarding, and exit interviews. The goal of this local build is a **testing harness** where internal colleagues can talk to the AI via a web browser, conversations are logged, feedback is captured, and the data is used to continuously fine-tune the LLM.

This is NOT the production system. This is the evaluation loop that will drive fine-tuning.

## Tech Stack (Locked)

| Layer | Component | Notes |
|---|---|---|
| Telephony (production only) | Exotel | Not used in local build |
| STT | Sarvam Saarika v2 | Hosted API |
| LLM | Gemma 4 E4B | Runs via Ollama on host machine (not Docker) |
| TTS | Sarvam Bulbul v2 | Hosted API |
| Orchestrator | LiveKit Agents (Python) | WebRTC for browser, SIP-ready for Exotel later |
| Frontend | LiveKit Agents Playground (forked React) | Browser mic UI |
| Database | PostgreSQL 16 | Conversation logs, feedback |
| Object Storage | MinIO (S3-compatible) | Audio recordings |
| Container Runtime | OrbStack / Docker Desktop | Mac-first |
| Hosting (future) | DigitalOcean | Out of scope for local |

## Goals of Local Build

1. A developer can run `docker compose up` (plus one native Ollama process) and have a working voice agent.
2. A colleague opens `http://localhost:3000`, clicks a mic button, selects an HR scenario, and talks to the agent in Hinglish.
3. Every conversation is logged: audio files, transcripts, LLM responses, latencies.
4. Colleagues rate each AI response (thumbs up/down + optional note).
5. An admin view lists all conversations with filters, audio playback, and JSONL export for fine-tuning.
6. System prompt, model version, and scenario are versioned per conversation for comparison.

## Non-Goals (Explicitly Out of Scope)

- Production deployment, SSL, auth hardening, multi-tenant
- Exotel telephony integration (will come after local validation)
- Fine-tuning pipeline itself (we only produce the training data here)
- RAG implementation (can be added later; start with system prompts only)
- Monitoring/observability beyond basic logging

## Repository Structure

```
hr-voice-ai/
├── README.md
├── docker-compose.yml
├── .env.example
├── .gitignore
├── Makefile                          # Common commands: up, down, logs, seed
│
├── agent/                            # LiveKit agent (Python 3.11)
│   ├── Dockerfile
│   ├── pyproject.toml
│   ├── requirements.txt88888
│   ├── main.py                       # Agent entry point
│   ├── config.py                     # Env var loading
│   ├── services/
│   │   ├── __init__.py
│   │   ├── sarvam_stt.py             # Saarika v2 client
│   │   ├── sarvam_tts.py             # Bulbul v2 client
│   │   ├── ollama_llm.py             # Gemma 4 E4B via Ollama HTTP
│   │   ├── logger.py                 # Writes to Postgres + MinIO
│   │   └── prompts.py                # Loads system prompts per scenario
│   ├── prompts/
│   │   ├── candidate_screening.md
│   │   ├── employee_query.md
│   │   ├── onboarding.md
│   │   └── exit_interview.md
│   └── tests/
│       └── test_smoke.py
│
├── web/                              # Frontend (Next.js 14 + LiveKit React SDK)
│   ├── Dockerfile
│   ├── package.json
│   ├── next.config.js
│   ├── tsconfig.json
│   ├── app/
│   │   ├── layout.tsx
│   │   ├── page.tsx                  # Scenario picker + mic UI
│   │   ├── admin/
│   │   │   └── page.tsx              # Conversation list + playback
│   │   └── api/
│   │       ├── token/route.ts        # LiveKit token generation
│   │       ├── conversations/route.ts
│   │       └── feedback/route.ts
│   ├── components/
│   │   ├── VoiceRoom.tsx             # LiveKit room + mic controls
│   │   ├── ScenarioPicker.tsx
│   │   ├── FeedbackWidget.tsx        # Per-turn thumbs up/down+++++++
│   │   ├── TranscriptLive.tsx        # Real-time transcript display
│   │   └── ConversationList.tsx
│   └── lib/
│       ├── livekit.ts
│       └── api.ts
│
├── db/
│   ├── init.sql                      # Schema creation
│   └── seed.sql                      # Sample scenarios
│
├── scripts/
│   ├── export_training_data.py       # JSONL export for fine-tuning
│   └── pull_gemma.sh                 # Ollama model pull
│
└── docs/
    ├── ARCHITECTURE.md
    ├── RUNBOOK.md                    # How to run, debug, test
    └── SCENARIOS.md                  # Example Hinglish HR conversations
```

## Architecture (Local)

```
┌─────────────────────────────────────────────────────────────────────┐
│  Host Machine (Mac)                                                  │
│                                                                      │
│  ┌──────────────────────────────────────┐                           │
│  │  Ollama (native, uses Metal GPU)     │                           │
│  │  Port: 11434                         │◄────┐                     │
│  │  Model: gemma3:4b (Gemma 4 E4B)      │     │                     │
│  └──────────────────────────────────────┘     │                     │
│                                                │ HTTP                │
│  ┌──────────────── Docker / OrbStack ──────────┼───────────────────┐│
│  │                                              │                   ││
│  │  ┌──────────────┐   ┌──────────────┐  ┌─────┴───────────┐      ││
│  │  │  livekit     │   │  web         │  │  agent          │      ││
│  │  │  (SFU)       │◄──┤  (Next.js)   │  │  (Python)       │      ││
│  │  │  7880        │   │  3000        │  │  joins room     │      ││
│  │  └──────▲───────┘   └──────────────┘  └─────┬───────────┘      ││
│  │         │ WebRTC                            │                   ││
│  │         │                                   │ HTTP              ││
│  │         │          ┌───────────┐            │                   ││
│  │         │          │  postgres │◄───────────┤                   ││
│  │         │          │  5432     │            │                   ││
│  │         │          └───────────┘            │                   ││
│  │         │                                   │                   ││
│  │         │          ┌───────────┐            │                   ││
│  │         │          │  minio    │◄───────────┤                   ││
│  │         │          │  9000     │            │                   ││
│  │         │          └───────────┘            │                   ││
│  │         │                                   │                   ││
│  └─────────┼───────────────────────────────────┼───────────────────┘│
│            │                                   │                     │
└────────────┼───────────────────────────────────┼─────────────────────┘
             │                                   │
             │                                   │ HTTPS
             │                                   ▼
             │                        ┌──────────────────────┐
             │                        │  Sarvam API          │
             │                        │  - Saarika v2 (STT)  │
             │                        │  - Bulbul v2 (TTS)   │
             │                        └──────────────────────┘
             │
     ┌───────┴────────┐
     │  User Browser  │
     │  Mic + Speaker │
     └────────────────┘
```

### Conversation Turn Flow

1. User clicks mic in browser → WebRTC audio stream → LiveKit server
2. Agent subscribes to user's audio track from LiveKit
3. Agent detects end of user turn (silence detection / VAD)
4. Agent sends audio buffer → **Sarvam Saarika v2** → transcript (Hinglish text)
5. Agent sends transcript + conversation history + scenario system prompt → **Ollama (Gemma 4 E4B)** → response text
6. Agent sends response text → **Sarvam Bulbul v2** → audio bytes
7. Agent publishes audio track back to LiveKit → user hears response
8. Agent logs turn to Postgres, stores audio to MinIO

## Database Schema

```sql
-- db/init.sql

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

CREATE TABLE scenarios (
    id           VARCHAR(64) PRIMARY KEY,          -- e.g. 'candidate_screening'
    name         VARCHAR(255) NOT NULL,
    description  TEXT,
    prompt_path  VARCHAR(255) NOT NULL,            -- path to .md file
    created_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE conversations (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    scenario_id     VARCHAR(64) REFERENCES scenarios(id),
    tester_name     VARCHAR(255),                   -- colleague identifier
    model_version   VARCHAR(128) NOT NULL,          -- e.g. 'gemma3:4b'
    prompt_version  VARCHAR(64) NOT NULL,           -- git sha or hash of prompt
    started_at      TIMESTAMPTZ DEFAULT NOW(),
    ended_at        TIMESTAMPTZ,
    overall_rating  SMALLINT,                       -- 1-5, nullable
    notes           TEXT
);

CREATE TABLE turns (
    id                 UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    conversation_id    UUID REFERENCES conversations(id) ON DELETE CASCADE,
    turn_index         INT NOT NULL,
    user_audio_url     VARCHAR(512),                -- MinIO path
    user_transcript    TEXT,
    llm_response       TEXT,
    tts_audio_url      VARCHAR(512),
    stt_latency_ms     INT,
    llm_latency_ms     INT,
    tts_latency_ms     INT,
    total_latency_ms   INT,
    created_at         TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE turn_feedback (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    turn_id         UUID REFERENCES turns(id) ON DELETE CASCADE,
    rating          SMALLINT NOT NULL,              -- -1 (bad), 0 (neutral), +1 (good)
    corrected_text  TEXT,                           -- what the AI SHOULD have said
    note            TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX idx_conversations_scenario ON conversations(scenario_id);
CREATE INDEX idx_conversations_started ON conversations(started_at DESC);
CREATE INDEX idx_turns_conversation ON turns(conversation_id, turn_index);
CREATE INDEX idx_feedback_rating ON turn_feedback(rating);
```

## Environment Variables (`.env.example`)

```bash
# LiveKit
LIVEKIT_API_KEY=devkey
LIVEKIT_API_SECRET=devsecret_change_me_32_characters_minimum
LIVEKIT_URL=ws://localhost:7880

# Sarvam (get from https://dashboard.sarvam.ai)
SARVAM_API_KEY=your_sarvam_key_here
SARVAM_STT_MODEL=saarika:v2
SARVAM_TTS_MODEL=bulbul:v2
SARVAM_TTS_SPEAKER=meera            # default female Hinglish voice
SARVAM_LANGUAGE_CODE=hi-IN          # Hinglish handled via hi-IN + English mix

# Ollama (running on host, not in Docker)
# From Docker container, host is accessible via host.docker.internal
OLLAMA_BASE_URL=http://host.docker.internal:11434
OLLAMA_MODEL=gemma3:4b

# Postgres
POSTGRES_USER=hrvoice
POSTGRES_PASSWORD=hrvoice_dev
POSTGRES_DB=hrvoice
DATABASE_URL=postgresql://hrvoice:hrvoice_dev@postgres:5432/hrvoice

# MinIO
MINIO_ROOT_USER=minioadmin
MINIO_ROOT_PASSWORD=minioadmin
MINIO_ENDPOINT=http://minio:9000
MINIO_BUCKET=hr-voice-recordings

# Web
NEXT_PUBLIC_LIVEKIT_URL=ws://localhost:7880
NEXT_PUBLIC_API_URL=http://localhost:3000
```

## docker-compose.yml

```yaml
services:
  livekit:
    image: livekit/livekit-server:latest
    command: --dev --bind 0.0.0.0
    ports:
      - "7880:7880"     # WebSocket
      - "7881:7881"     # TCP
      - "7882:7882/udp" # UDP
    environment:
      LIVEKIT_KEYS: "${LIVEKIT_API_KEY}: ${LIVEKIT_API_SECRET}"

  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ${POSTGRES_DB}
    volumes:
      - postgres_data:/var/lib/postgresql/data
      - ./db/init.sql:/docker-entrypoint-initdb.d/01-init.sql
      - ./db/seed.sql:/docker-entrypoint-initdb.d/02-seed.sql
    ports:
      - "5432:5432"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER}"]
      interval: 5s
      retries: 5

  minio:
    image: minio/minio:latest
    command: server /data --console-address ":9001"
    environment:
      MINIO_ROOT_USER: ${MINIO_ROOT_USER}
      MINIO_ROOT_PASSWORD: ${MINIO_ROOT_PASSWORD}
    volumes:
      - minio_data:/data
    ports:
      - "9000:9000"
      - "9001:9001"
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9000/minio/health/live"]
      interval: 5s

  minio-init:
    image: minio/mc:latest
    depends_on:
      minio:
        condition: service_healthy
    entrypoint: >
      /bin/sh -c "
      mc alias set local http://minio:9000 ${MINIO_ROOT_USER} ${MINIO_ROOT_PASSWORD};
      mc mb --ignore-existing local/${MINIO_BUCKET};
      mc anonymous set download local/${MINIO_BUCKET};
      "

  agent:
    build: ./agent
    env_file: .env
    depends_on:
      postgres:
        condition: service_healthy
      livekit:
        condition: service_started
      minio:
        condition: service_healthy
    extra_hosts:
      - "host.docker.internal:host-gateway"   # Required for Linux; no-op on Mac

  web:
    build: ./web
    env_file: .env
    ports:
      - "3000:3000"
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      NEXT_PUBLIC_LIVEKIT_URL: ${LIVEKIT_URL}

volumes:
  postgres_data:
  minio_data:
```

## Agent Implementation Notes

### Dependencies (`agent/requirements.txt`)
```
livekit-agents>=0.11
livekit-plugins-silero>=0.7     # VAD
httpx>=0.27
pydantic>=2.5
asyncpg>=0.29
boto3>=1.34                      # MinIO (S3-compatible)
python-dotenv>=1.0
structlog>=24.1
```

### Key Implementation Requirements

1. **Use LiveKit Agents framework's VoiceAssistant class** — don't reinvent turn-taking.
2. **Plugin pattern**: Implement custom `STT`, `LLM`, `TTS` plugins for Sarvam + Ollama following LiveKit's plugin interfaces. Reference: https://docs.livekit.io/agents/plugins/
3. **Streaming where possible**:
   - Sarvam STT: use streaming endpoint if available
   - Ollama: stream tokens (LiveKit can pipe to TTS as tokens arrive)
   - Sarvam TTS: chunk output to minimize first-byte latency
4. **Latency budget**: Target end-to-end < 1.5s from user stop talking → first TTS audio byte. Log each component's latency.
5. **Logging**: After each turn, insert row into `turns` table and upload audio to MinIO. Do this async so it doesn't block the next turn.
6. **Conversation state**: Maintain message history in memory for the active session, passed to Ollama each turn. Max 20 turns of context.

### Sarvam API Reference
- STT: `POST https://api.sarvam.ai/speech-to-text` with `model=saarika:v2`, `language_code=hi-IN`
- TTS: `POST https://api.sarvam.ai/text-to-speech` with `model=bulbul:v2`, speaker selection
- Auth: `api-subscription-key` header
- Verify current endpoints at https://docs.sarvam.ai before implementing

### Ollama Usage
```bash
# On host machine (not in Docker)
ollama pull gemma3:4b         # Gemma 4 E4B
ollama serve                   # usually auto-starts
```

Agent calls `POST http://host.docker.internal:11434/api/chat` with streaming.

## Frontend Implementation Notes

### Key Pages

**`/` — Tester Home**
- Name input (who is testing)
- Scenario dropdown (pulled from `/api/scenarios`)
- "Start Conversation" button → creates conversation row → joins LiveKit room → starts mic
- Live transcript panel (both sides)
- Per-turn thumbs up / thumbs down buttons (POST to `/api/feedback`)
- "End" button → closes session, asks for overall rating 1-5 + note

**`/admin` — Review Dashboard**
- Table of conversations: scenario, tester, date, duration, overall rating, # of bad turns
- Filters: scenario, date range, min rating, has-corrections
- Click row → detail view with full transcript + audio playback per turn + all feedback
- "Export as JSONL" button → calls `/api/export` → downloads fine-tuning dataset

### LiveKit Room Setup
- Frontend requests token from `/api/token` with `{roomName, participantName}`
- Token grants publish audio + subscribe to agent audio
- Agent is dispatched to the room automatically by LiveKit Agents framework

### Styling
Use Tailwind + shadcn/ui. Don't over-design — this is internal tooling.

## Fine-tuning Data Export Format

`scripts/export_training_data.py` outputs JSONL where each line is a conversation in Gemma chat format:

```json
{"messages": [
  {"role": "system", "content": "You are an HR assistant conducting..."},
  {"role": "user", "content": "Haan mujhe leave policy ke baare mein batao"},
  {"role": "assistant", "content": "Bilkul, aapke paas saal mein 12 casual..."}
]}
```

Filters:
- `--min-rating +1` (only good responses)
- `--with-corrections` (use `corrected_text` as assistant response instead of actual)
- `--scenario candidate_screening`

## System Prompts (Starter Content)

Each prompt file in `agent/prompts/` should include:
1. Role definition (HR assistant persona)
2. Language instruction (respond in Hinglish, match user's code-switching)
3. Scenario-specific objective (what to achieve in this call)
4. Guardrails (don't make promises about salary/offers, escalate to human if asked about legal matters)
5. Turn-taking cues (keep responses under 2 sentences, ask one question at a time)
6. Tone (warm for exit interview, neutral-professional for screening)

## Makefile

```makefile
.PHONY: up down logs agent-logs web-logs seed clean pull-model export

up:
	docker compose up -d
	@echo "Web: http://localhost:3000"
	@echo "Admin: http://localhost:3000/admin"
	@echo "MinIO: http://localhost:9001"
	@echo "Ensure Ollama is running: ollama serve"

down:
	docker compose down

logs:
	docker compose logs -f

agent-logs:
	docker compose logs -f agent

web-logs:
	docker compose logs -f web

pull-model:
	ollama pull gemma3:4b

seed:
	docker compose exec postgres psql -U hrvoice -d hrvoice -f /docker-entrypoint-initdb.d/02-seed.sql

clean:
	docker compose down -v
	rm -rf postgres_data minio_data

export:
	docker compose exec agent python scripts/export_training_data.py --min-rating 1 --output /tmp/train.jsonl
	docker cp $$(docker compose ps -q agent):/tmp/train.jsonl ./train.jsonl
```

## Setup Steps (for the developer)

1. Install **OrbStack** (Mac) or Docker Desktop.
2. Install **Ollama** natively: `brew install ollama`
3. Pull Gemma 4: `ollama pull gemma3:4b` (confirm exact tag — may be `gemma4:e4b` when released on Ollama)
4. `cp .env.example .env` and fill in `SARVAM_API_KEY`
5. `make up`
6. Open `http://localhost:3000`

## Acceptance Criteria

- [ ] A developer can run `make up` and reach a working web UI within 60 seconds (after first-time image pull)
- [ ] User can hold a full voice conversation in Hinglish with the agent, round trip under ~2s per turn
- [ ] All audio, transcripts, and LLM responses are persisted correctly in Postgres + MinIO
- [ ] Feedback thumbs work and persist
- [ ] Admin page lists conversations and plays audio
- [ ] `make export` produces valid JSONL that can be fed to a fine-tuning script
- [ ] Adding a new scenario requires only: new prompt file + row in `scenarios` table + redeploy agent

## Implementation Order (Recommended)

1. docker-compose.yml skeleton + Postgres + MinIO running (no app code yet)
2. Schema + seed data loaded
3. Next.js app shell with scenario picker (mock data, no voice yet)
4. LiveKit integration: web can join a room, publish mic
5. Python agent: joins room, echoes audio back (plumbing check)
6. Wire Sarvam STT → log transcript, no LLM yet
7. Wire Ollama LLM → log response text
8. Wire Sarvam TTS → play audio back in browser
9. Database logging for every turn
10. Feedback widget + persistence
11. Admin page (list + detail + audio playback)
12. Export script
13. Prompt authoring for four scenarios
14. Manual smoke test end-to-end

## Known Gotchas

- **Ollama model tag**: Gemma 4 E4B tag on Ollama library may be `gemma3:4b` (naming uses numeric version) or `gemma4:e4b`. Check `ollama list` and the Ollama library page. Adjust `OLLAMA_MODEL` env var accordingly.
- **Mac + Docker + localhost**: `host.docker.internal` only works on Docker Desktop / OrbStack. Do not use `localhost` from inside containers to reach Ollama.
- **LiveKit dev mode**: `--dev` flag uses permissive settings fine for local. Don't use this in production.
- **Sarvam rate limits**: Free tier is limited. Expect throttling during heavy testing. Cache during development where reasonable.
- **First Ollama response is slow**: Model load takes 10–30s on first request. Warm it up on agent startup.
- **MinIO public access**: `minio-init` makes the bucket publicly readable for simple audio URL playback in browser. Fine for local only.

## What NOT to Build Yet

- Authentication (use a simple name field for now)
- SSL/TLS termination (LiveKit dev mode handles insecure WebRTC)
- Rate limiting
- Multi-room / multi-tenant support
- Production logging / observability (Datadog, Sentry, etc.)
- CI/CD
- Kubernetes manifests

## References

- LiveKit Agents: https://docs.livekit.io/agents/
- LiveKit Agents Playground (fork source): https://github.com/livekit/agents-playground
- Sarvam API Docs: https://docs.sarvam.ai
- Ollama: https://ollama.com/library
- Gemma 4 model card: https://ai.google.dev/gemma/docs/core/model_card_4
