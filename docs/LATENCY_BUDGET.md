# Latency Budget — Callidate Voice AI

- **Status:** Draft v0.1
- **Date:** 2026-05-25
- **Scope:** Phase 4+ turn-loop performance plan; informs BIBLE §C "Non-Functional Requirements"
- **Companion:** BIBLE.md (north-star target: p95 turn latency ≤ 1.8s warm)

---

## TL;DR

1. **The metric we are currently optimizing is wrong.** Today's `total_latency_ms` (3.5s in turn-4 logs) includes the agent's full TTS audio playback duration — that's response *length*, not response *latency*. The 1800ms budget was never going to fit a non-trivial answer under that definition.
2. **The metric that actually matters is Time-to-First-Audio (TTFA)** — wall clock from user `END_SPEECH` to first TTS audio packet leaving the server. Today's TTFA is **~1050ms**, which is already in the "acceptable" band.
3. **"Good product" target: TTFA p50 ≤ 800ms, p95 ≤ 1200ms.** "Great product" stretch: p50 ≤ 600ms. Audio playback duration is tracked separately and optimized through prompt design (terser answers), not pipeline tuning.
4. **Biggest wins are not where the warning is firing.** Top three: (a) keep Sarvam TTS WebSocket warm between turns (-300 to -500ms), (b) keep Ollama model loaded (`OLLAMA_KEEP_ALIVE`) + trim the 905-token prompt (-200 to -400ms), (c) fix the broken `stt_latency_ms=0` measurement.

---

## 1. What we are actually measuring

The conversation pipeline has two distinct cost components, and we've been conflating them.

```
user speaks ─┐
             ▼
       END_SPEECH ──────────── compute latency ──────────► first audio plays in user's ear
             │                                                      │
             │ STT post-flush · EOU · LLM TTFT · TTS first byte    │
             │ network + jitter buffer                              │
             │                                                      │ audio playback duration
             │                                                      │ (response_chars × speech_rate)
             │                                                      ▼
             └──────────── total turn wall clock ──────► agent silent again
```

| Metric | What it captures | What it depends on |
|---|---|---|
| **TTFA** (Time-to-First-Audio) | END_SPEECH → first audio byte to client | Pipeline performance — *this is the latency knob* |
| **Audio playback duration** | First audio byte → last audio byte played | Response length × TTS speech rate — *this is the conciseness knob* |
| **Total turn time** | END_SPEECH → agent state returns to `listening` | TTFA + playback duration. **Not a useful single number.** |

**Today's logs, turn 4 ("Chicken. बस।" → "Aapka notice period kya hai?"):**

| Event | Wall clock | Δ from END_SPEECH |
|---|---|---|
| `END_SPEECH` | 08:50:44.766 | 0 ms |
| STT final transcript | 08:50:44.996 | +230 ms |
| LLM preemptive start | 08:50:45.008 | +242 ms |
| TTS WS session start | 08:50:45.584 | +818 ms |
| **TTS first byte** | **~08:50:45.812** | **~1046 ms ← TTFA** |
| LLM total complete | ~08:50:45.876 | +1110 ms |
| TTS generation complete | ~08:50:46.847 | +2081 ms |
| Agent done speaking | 08:50:48.260 | +3494 ms |

The 1632 ms between "TTS generation complete" and "agent done speaking" is **audio playing at realtime speed** — Sarvam generated the audio faster than it can be played. That gap belongs to playback, not latency.

---

## 2. Industry benchmarks (what "good" looks like)

| Product / class | TTFA p50 | Notes |
|---|---|---|
| Human-to-human phone call | 200–500 ms | The bar |
| Sesame demo, OpenAI Realtime API | 300–600 ms | Bleeding edge, custom infra |
| ElevenLabs Conversational, Vapi, Retell | 700–1200 ms | Commercial voice agents, cloud LLM |
| Sarvam own demos (Hinglish) | 900–1500 ms | Comparable stack to ours |
| Twilio + naive agent stitching | 2000–3500 ms | What people complain about |

For an HR phone-screening agent in Hindi/Hinglish, candidates have a **phone-call mental model** — slight lag is normal and forgiven. The bar for "feels professional" is roughly:
- ≤ 800 ms: snappy, real-time conversational
- ≤ 1200 ms: responsive, no awkwardness
- ≤ 1500 ms: noticeable lag, but usable
- ≤ 2000 ms: feels like the system is struggling
- > 2000 ms: candidates start filling silence ("hello?"), call quality perception drops

---

## 3. Target budget

### 3.1 End-to-end TTFA targets

| Tier | TTFA p50 | TTFA p95 | When |
|---|---|---|---|
| **Great** (stretch) | ≤ 600 ms | ≤ 900 ms | After cloud-LLM swap, full pool reuse |
| **Good** (target) | ≤ 800 ms | ≤ 1200 ms | After P0–P4 fixes below — what we ship to v1-local |
| **Acceptable** (floor) | ≤ 1200 ms | ≤ 1800 ms | Current state; aligns with BIBLE §A v1-local gate |
| Warning | > 1500 ms | > 2000 ms | Page on-call / regression |

### 3.2 Per-stage budget for "Good" tier (1200 ms p95)

| Stage | Budget | Provider / mechanism |
|---|---|---|
| STT finalization (END_SPEECH → final transcript) | 200 ms | Sarvam saaras:v3 streaming, codemix |
| EOU detection + scheduling | 50 ms | LiveKit VAD + preemptive generation |
| LLM TTFT (Time-to-First-Token) | 400 ms | Ollama gemma4:e4b (warm, trimmed prompt) |
| LLM → first sentence boundary | 100 ms | Sentence chunker buffer |
| TTS first byte (TTS start → first audio byte) | 200 ms | Sarvam bulbul:v3 with warm WS pool |
| Network + decode + jitter buffer (server → ear) | 250 ms | LiveKit edge (Mumbai region) |
| **TTFA total** | **1200 ms** | |

Note: some stages partially overlap because of preemptive generation and token streaming to TTS. The numbers above assume sequential add — actual wall clock is typically 100–200 ms tighter.

### 3.3 Per-stage budget for "Great" tier (900 ms p95)

Same shape, with these deltas:
- LLM TTFT: 400 → 150 ms (cloud LLM: Groq / Cerebras gemma)
- TTS first byte: 200 → 120 ms (persistent WS, smaller `min_buffer_size`)
- LLM → first sentence: 100 → 50 ms (more aggressive streaming, allow mid-clause TTS)

Total: 900 ms p95.

### 3.4 What about response *length*?

Separate optimization. Track `tts_audio_duration_ms` separately. Targets:
- Average assistant turn: ≤ 1.5 s of audio (matches BIBLE prompt guidance: "brief, two-sentence answers")
- p95: ≤ 3 s of audio
- Anything > 5 s → warning, prompt is verbose

This affects perceived conversation pace but is governed by the system prompt, not the pipeline.

---

## 4. Current state vs target

| Stage | Budget (Good) | Measured today | Gap | Verdict |
|---|---|---|---|---|
| STT post-END_SPEECH | 200 ms | ~230 ms | -30 ms | ✅ at budget (but metric reports 0 — broken) |
| LLM TTFT | 400 ms | 431 ms | -31 ms | ✅ at budget |
| LLM full response (10 tokens) | ~600 ms | 868 ms | -268 ms | ⚠️ slow streaming tail |
| TTS first byte | 200 ms | 228 ms | -28 ms | ✅ at budget (but WS cold every turn) |
| TTS full response (28 chars) | ~500 ms | 977 ms | -477 ms | ⚠️ slow streaming, WS overhead |
| Network + playback | 250 ms | not measured | unknown | ❓ |
| **TTFA total** | **≤ 1200 ms** | **~1046 ms** | **+154 ms headroom** | ✅ in band |

**Bottom line:** TTFA is already within the "Good" budget. The 1800ms warning is firing on the *wrong metric*. After fixing the measurement, expect most turns to be green.

---

## 5. Known issues uncovered while measuring

1. **`stt_latency_ms=0` is bogus.** The persister is logging zero where ~230 ms actually elapsed. Likely measuring `elapsed_ms_in_turn` at turn_started (which is 0 by definition) instead of END_SPEECH → final-transcript.
2. **Persistence dead-lettering on every turn.** `column "stt_audio_sec" of relation "turns" does not exist`. Missing Alembic migration. Not a latency issue, but blocks turn-level analytics, so blocks measuring this plan.
3. **TTS WebSocket evicted every session.** Log line: `Sarvam TTS WebSocket closed while idle in pool; evicting connection`. Each new turn pays full WS reconnect (~300–500 ms) instead of reusing a warm connection.
4. **LLM prompt is 905 tokens for a 10-token response.** Even before latency concerns, this is fat. Each turn pays input-token processing time on Ollama (Ollama prompt caching is partial/version-dependent for gemma).
5. **No TTFA metric at all today.** We measure stages but not the end-to-end perceived number. Need to add `callidate_turn_ttfa_ms` histogram to Prometheus.

---

## 6. Fix plan, ordered by impact/effort ratio

Each task is small enough to land in one PR. Numbers in parentheses are estimated latency wins.

### P0 — Fix measurement (no perf delta, but blocks everything else)

- [ ] **P0.1** Define `ttfa_ms = (first_tts_audio_byte_ts - end_speech_ts)` in the persister and emit on every turn.
- [ ] **P0.2** Fix `stt_latency_ms` to measure `END_SPEECH → user_input_transcribed` (currently 0).
- [ ] **P0.3** Replace the `turn.latency_budget_breach` warning to fire on `ttfa_ms > 1200` instead of `total_ms > 1800`. Keep `total_ms` as informational, rename to `turn_wall_clock_ms` to make its meaning obvious.
- [ ] **P0.4** Add `callidate_turn_ttfa_ms_bucket` to `/metrics` alongside the existing per-stage histograms.
- [ ] **P0.5** Update BIBLE §C §F gates: replace "p95 turn latency ≤ 1.8s" with "p95 TTFA ≤ 1200 ms, p95 turn wall clock ≤ 3.5s" (or whatever the team agrees).

### P1 — Unblock persistence

- [ ] **P1.1** Diagnose missing `stt_audio_sec` column on `turns` — find the Alembic migration that should add it (or create one). Without this, every turn dead-letters and we lose latency analytics.

### P2 — Keep the Sarvam TTS WebSocket warm (-300 to -500 ms on subsequent turns)

The log evidence:
```
08:51:10.082 Sarvam TTS WebSocket closed while idle in pool; evicting connection
```

- [ ] **P2.1** Investigate the WS pool config in `livekit-plugins-sarvam` (or wherever the TTS adapter lives). Identify why idle eviction is set so aggressively.
- [ ] **P2.2** Either (a) keep a persistent pinned connection per worker with periodic pings, or (b) reconnect proactively on session start of next turn, masking the cost.
- [ ] **P2.3** Add a metric `tts_ws_reconnects_per_turn` so we can see if the fix sticks.

### P3 — Keep Ollama warm + trim prompt (-200 to -400 ms on LLM)

- [ ] **P3.1** Set `OLLAMA_KEEP_ALIVE=24h` (or `-1`) on the Ollama service so gemma4:e4b stays loaded between turns. Verify in `docker compose logs ollama` that there's no model load between turns.
- [ ] **P3.2** Audit the system prompt + conversation history compaction. 905 tokens for a turn-4 message implies we're sending full system prompt + 3 prior turns verbatim. Decide: do we need rolling-window compaction, summary-based, or just a shorter system prompt?
- [ ] **P3.3** Re-measure TTFT after each change. Target: 250 ms TTFT, 500 ms total for short responses.

### P4 — TTS chunking tune (-50 to -150 ms on TTS first byte)

Current config in logs:
```json
{"min_buffer_size": 50, "max_chunk_length": 150, "speech_sample_rate": 22050, "output_audio_codec": "mp3"}
```

- [ ] **P4.1** A/B test `min_buffer_size: 50 → 20`. Smaller buffer = first byte sooner.
- [ ] **P4.2** A/B test `max_chunk_length: 150 → 80`. Smaller chunks = first audio sooner at the cost of more network packets.
- [ ] **P4.3** Try `output_audio_codec: opus 64k` instead of `mp3 128k`. Lower bitrate → faster transmission, similar quality for speech.
- [ ] **P4.4** Document chosen values in an ADR.

### P5 — Stretch: cloud LLM swap (-200 to -300 ms TTFT, costs money)

Only pursue if P3 can't hit budget on Ollama.

- [ ] **P5.1** Spike a Groq or Cerebras gemma endpoint behind the same `livekit-plugins-openai` adapter. Measure TTFT.
- [ ] **P5.2** Cost analysis: tokens/turn × turns/session × sessions/day. Compare to v1-local "free Ollama" line in the BIBLE.
- [ ] **P5.3** If pursued, gate behind a config flag so dev still uses Ollama.

### P6 — Stretch: LiveKit region + jitter buffer

Defer until P0 measurements show network is the bottleneck.

- [ ] **P6.1** Confirm LiveKit Cloud region. India users on `us-west` adds 200+ ms one-way.
- [ ] **P6.2** Tune client-side audio jitter buffer if first-audio-to-play is significantly later than first-audio-to-client.

---

## 7. Definition of done

This plan is complete when:

1. `ttfa_ms` is the primary latency metric in logs, Prometheus, and the Grafana panel referenced in BIBLE §F.
2. p95 TTFA over 100 consecutive turns of a Hinglish smoke session is ≤ 1200 ms warm.
3. p50 TTFA is ≤ 800 ms warm.
4. No turn dead-letters for `UndefinedColumnError`.
5. The BIBLE §C latency targets are updated to match this doc (or this doc is updated to match a BIBLE change — whichever way the team decides).

---

## 8. Open questions

- **Q1:** Is the BIBLE §A gate of "p95 turn latency < 2.0s" measuring TTFA or total turn wall clock? If the latter, what's the implied TTFA budget? **Suggested:** update BIBLE to specify TTFA explicitly.
- **Q2:** Are we OK with `audio_duration_ms` as a separately tracked metric (governed by prompt design), or should it be part of the budget?
- **Q3:** Do we have a target distribution of input lengths (number of user words per turn)? This affects STT and prompt compaction tradeoffs.
- **Q4:** What's the LiveKit Cloud region we'll use in v1-production? Mumbai availability vs. cost.

---

## 9. Tracing how-to (P0 land)

OpenTelemetry tracing is wired but off by default. Flip it on per-developer:

### 9.1 Enable + boot

```bash
# In .env.dev.local
OTEL_ENABLED=true
# Defaults are fine; tweak only if you run Tempo elsewhere.
# OTEL_ENDPOINT=http://tempo:4318
# OTEL_SERVICE_NAME=callidate-agent
# OTEL_SAMPLE_RATIO=1.0
```

```bash
# Bring up the stack WITH the observability profile so Tempo runs:
docker compose \
  -f infra/compose/docker-compose.yml \
  -f infra/compose/docker-compose.dev.yml \
  --profile observability \
  up -d --wait
```

Tempo HTTP API lives at `http://localhost:3200`. The OTLP/HTTP receiver (where the agent ships spans) is on `http://localhost:4318` for host-side tooling; in-container the agent uses `http://tempo:4318`.

### 9.2 View flamegraphs

The `observability` profile brings up Grafana alongside Tempo, with Tempo pre-provisioned as the default datasource and anonymous admin enabled in dev. Just open the URL:

```
http://localhost:3001       # Grafana (Explore lands open by default)
http://localhost:3200       # raw Tempo HTTP API (curl/jq path)
```

In Grafana → **Explore** → pick the **Tempo** datasource → **Search** → filter by `service.name = callidate-agent` → click any trace → flamegraph.

For a curl-only sanity check (no UI):

```bash
curl -s 'http://localhost:3200/api/search?tags=service.name%3Dcallidate-agent&limit=10' | jq '.traces[]'
curl -s "http://localhost:3200/api/traces/<traceID>" | jq '.batches[].scopeSpans[].spans[].name'
```

### 9.3 Expected span tree per turn

```
turn  (attrs: conversation_id, scenario_id, turn_index, turn_id,
              stt.latency_ms, llm.ttft_ms, llm.latency_ms,
              llm.prompt_tokens, llm.completion_tokens,
              tts.ttfb_ms, tts.latency_ms)
├─ stt           (latency = stt.latency_ms)
├─ llm           (latency = llm.total_ms, attr: llm.ttft_ms)
├─ tts           (latency = tts.total_ms, attr: tts.ttfb_ms)
└─ (auto-traced HTTP + asyncpg spans nested where they fire)
```

The STT/LLM/TTS child spans are **reconstructed retroactively** from the metric latencies — LiveKit fires metrics events *after* each stage finishes, so we synthesize the bar widths backwards from "now" with `record_child_span()` in `app.observability.tracing`. Auto-instrumentation (httpx, asyncpg) layers real spans on top whenever those clients are touched during the turn window.

### 9.4 Toggling off

Either unset `OTEL_ENABLED` or set it to `false`. The boot logs will show `tracing.disabled reason=otel_enabled=false`, and every span helper becomes a true no-op (no SDK import paths are touched at runtime).

### 9.5 Production posture

Tempo only boots under the `observability` compose profile, so the production overlay (`docker-compose.prod.yml`) never spins it up. If/when we want production tracing, that needs:
- A separate ADR signing off on retention + storage footprint
- `OTEL_SAMPLE_RATIO` dialed down (0.05–0.10 is sane for prod)
- An external collector or managed Tempo, not a sibling container

---

## 10. Changelog

- **2026-05-25 v0.2:** Added P0 tracing implementation (OTel SDK, Tempo, turn-level spans). The metric still needs to be added — `ttfa_ms` is unstamped today, see Section 6 P0 backlog.
- **2026-05-25 v0.1:** Initial draft. Author: pipeline analysis from turn-4 of conversation `2ea100f6-b888-4804-96f7-b742b510b9a6`.
