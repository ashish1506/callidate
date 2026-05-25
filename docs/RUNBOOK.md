# Callidate Operations Runbook

One-pager for the on-call developer (BIBLE §I.10). Procedures referenced
from elsewhere in the codebase land here; nothing here repeats what the
BIBLE or PROMPTS already document.

## Table of Contents

- [Smoke Test](#smoke-test)
- [Cassette refresh — Sarvam STT](#cassette-refresh--sarvam-stt)

---

## Smoke Test

**When:** the Phase 7 gate (BIBLE §G row 7, §A "v1-local DONE"). One
developer + one tester walk the 12 items below in ≤ 30 minutes; signing
off means v1-local is shippable to colleagues.

**Pair roles:**
- **Developer** owns the host machine — runs `make` targets, watches
  `docker compose logs`, runs the verify script.
- **Tester** drives the browser at `http://localhost:3000`, holds the
  Hinglish conversations, reviews `/admin`.

**Pre-conditions:**
- Phases 0–6 gates are green (`bash scripts/verify-phase-{0..6}.sh`).
- All four prompt files exist under `agent/prompts/` (Phase 7.2–7.5).
- The host has Ollama running with the gemma model layer cached on the
  developer's machine — `make pull-model` is a no-op on the second run.
- A working microphone and a quiet room (background noise wrecks the
  Sarvam STT confidence and skews item 5's subjective latency read).

**Sign-off mechanics:** `make smoke` reprints this checklist as a
printable card, records the names + timestamp under
`docs/smoke-signoffs/<UTC-ISO8601>.txt`, and only returns 0 once both
the developer and the tester type `y`. The programmable subset (items
1, 6, 10, 11) is enforced by `bash scripts/verify-phase-7.sh` — run it
between item 9 (tester finished interacting) and `make smoke` (final
sign-off).

### Checklist

The numbering below is **load-bearing** — `make smoke` and
`scripts/verify-phase-7.sh` reference items by number. Do not renumber
without updating both.

- [ ] **1. Fresh stack boots green in < 5 min.**
      Run `make clean && make up && make pull-model && make warmup`
      from a clean clone (or after `make clean`). The four-command
      chain must finish in under five minutes, end with `make health`
      showing ✅ for postgres, minio, livekit, agent, and web, and
      with `ollama list` (host) showing `gemma4:e4b`. Time it with a
      stopwatch; do not skip steps even if the model is already
      cached.
- [ ] **2. Scenario picker renders.**
      Open `http://localhost:3000` in a fresh Chrome/Brave profile.
      All four scenarios (candidate screening, employee query,
      onboarding, exit interview) appear in the picker with their
      descriptions. No console errors in DevTools.
- [ ] **3. Mic permission grants.**
      Click any scenario → browser prompts for microphone access →
      grant it. The `VoiceRoom` component transitions to the
      connected state without an error toast.
- [ ] **4. Four scenarios × three-turn conversation.**
      Hold a three-turn Hinglish conversation in each of the four
      scenarios (12 turns total). Each conversation ends cleanly via
      the hang-up control — no stuck rooms in LiveKit, no orphaned
      `started_at IS NOT NULL AND ended_at IS NULL` rows.
- [ ] **5. Warm-turn latency feels ≤ 2 s.**
      Subjective stopwatch read: from "I stop speaking" to "agent
      starts speaking" is ≤ 2 s on a warm turn (i.e., turn 2 or 3 of
      each conversation, after Ollama keep-alive has the model
      resident). One outlier per conversation is acceptable; two is a
      regression — file an issue against Phase 4.5.
- [ ] **6. Each conversation appears in `/admin`.**
      Open `http://localhost:3000/admin`. All four conversations are
      listed, newest first, with the correct scenario, tester name,
      duration, and turn count. Click into each detail page and
      confirm the three turns are present in order.
- [ ] **7. Audio plays in admin detail.**
      In each conversation detail view, play back both the user-side
      and agent-side audio for at least one turn. Playback starts
      within 1 s of the play button; no MinIO 403/AccessDenied in
      DevTools network panel (signed URLs working).
- [ ] **8. Feedback widget submissions persist.**
      In admin detail, exercise all three feedback paths on any one
      turn per scenario: 👍 (rating=+1), 👎 (rating=-1), and a
      corrected_text submission. Reload the page — the feedback row
      survives and renders. `turn_feedback` UPSERTs (no duplicate
      rows per `(turn_id, source)`).
- [ ] **9. End-rating modal saves.**
      On at least two of the four conversations, set
      `overall_rating` (1–5) via the end-rating modal in admin.
      Reload — the rating persists. Bonus: leave a `notes` text on
      one of them.
- [ ] **10. `make export` produces valid JSONL.**
      Run `make export`. The script emits one
      `train_<sha256_first_12>.jsonl` artifact (BIBLE §6.4). Every
      line parses as JSON, carries the §6.4 metadata block
      (`conversation_id`, `scenario`, `prompt_version_hash`,
      `overall_rating`, `tags`, `source_of_truth`), and at least one
      line per scenario is present (4 conversations × 3 turns = 12
      turns minus any `include_in_training=FALSE` exclusions).
      `agent/scripts/check_jsonl.py` validates the file.
- [ ] **11. `psql` shows the expected row counts.**
      Connect via `make psql` (or
      `docker compose exec postgres psql -U callidate -d callidate`)
      and assert:
      ```sql
      SELECT
        (SELECT COUNT(*) FROM conversations  WHERE deleted_at IS NULL) AS conversations,
        (SELECT COUNT(*) FROM turns          WHERE deleted_at IS NULL) AS turns,
        (SELECT COUNT(*) FROM model_runs)                              AS model_runs,
        (SELECT COUNT(*) FROM prompt_versions)                         AS prompt_versions,
        (SELECT COUNT(*) FROM events)                                  AS events;
      ```
      Expected: `conversations = 4`, `turns = 12`, `model_runs = 12`,
      `prompt_versions = 4`, `events >= 72`. The 72 floor is 12 turns
      × the 6 canonical telemetry events per turn (BIBLE §C.5).
- [ ] **12. No `ERROR` log lines during the smoke.**
      `docker compose logs --no-color | grep -E '"level":\s*"ERROR"|^\S+\s+\|\s+ERROR'`
      across the entire smoke window must return zero matches. A
      single `WARNING` is allowed (e.g., warm-up latency exceeded
      budget on the first turn); any `ERROR` is a hard fail.

### Sign-off

`make smoke` records the pair's names + the UTC timestamp under
`docs/smoke-signoffs/`. Commit that file alongside the gate-passing
commit so the Phase 7 audit trail lives in git. The gate is not
"closed" until both names are recorded and `scripts/verify-phase-7.sh`
exits 0 on the same checkout.

### Recovery — partial failures

- **Item 1 timeout (> 5 min):** record the elapsed time; if it's the
  model pull that's slow, retry with the gemma layer already cached
  (`docker volume inspect callidate_ollama`). If it's compose health
  that's slow, look at `make health` to find the late service.
- **Items 6–9 missing data:** confirm the agent's persister isn't in
  dead-letter fallback (`ls /var/log/callidate/failed_turns.jsonl`
  in-container should be empty or absent); a non-empty JSONL means
  Postgres was briefly unavailable and the reconciler is still
  draining.
- **Item 10 export empty:** `include_in_training=FALSE` filters at
  both conversation AND turn level. If you flipped any rows during
  item 8, the export drops them — re-check the count math before
  blaming the exporter.

---

## Cassette refresh — Sarvam STT

**When:** the recorded fixtures under `agent/fixtures/sarvam_stt_*.cassette.yaml`
fall out of sync with Sarvam's REST response shape — most commonly when
`livekit-plugins-sarvam` is bumped, or when a new field appears in the
documented response (BIBLE §L).

**Why deliberate:** BIBLE §C.7 calls this out — "Re-recording requires a
deliberate flag (`PYTEST_VCR_RECORD_MODE=new_episodes`) to prevent
accidental quota burn." A blanket `--record-mode=once` over the suite
would silently re-record every cassette on a developer's first run after a
fresh clone — even ones we trust to be canonical. The procedure below is
the **only** path that touches a real Sarvam endpoint.

### Prerequisites

- A real Sarvam API key. Set `SARVAM_API_KEY=sk_live_...` in
  `.env.dev.local` (gitignored — BIBLE §C.3). The shared `.env.dev` only
  has placeholders.
- The current cassette to refresh is deleted — VCR's `once` mode appends
  to an existing cassette rather than overwriting:
  ```bash
  rm agent/fixtures/sarvam_stt_hello.cassette.yaml
  ```
- A 1-second WAV blob ready as the input. The
  `app.services.sarvam_stt.silence_wav()` helper produces a deterministic
  16 kHz mono int16 PCM-in-RIFF blob — the contract test passes it
  through unmodified, so the cassette body matches the helper's output
  even when re-recorded later. For the `sarvam_stt_hello` cassette
  specifically, replace with a real "namaste" recording from the test
  microphone — Sarvam transcribes it to confirm the codemix mode is
  working end-to-end.

### Procedure

```bash
cd agent

# 1. Confirm the key is loaded and the cassette is absent.
test -n "${SARVAM_API_KEY:-}" || { echo "SARVAM_API_KEY missing"; exit 1; }
test ! -f fixtures/sarvam_stt_hello.cassette.yaml || \
    { echo "cassette still exists — rm it first"; exit 1; }

# 2. Re-record. ``--block-network`` is OFF here — this is the one path
#    that hits the real Sarvam endpoint.
PYTEST_VCR_RECORD_MODE=once \
    uv run pytest \
        tests/contract/test_sarvam_stt.py::test_transcribe_replays_hello_cassette \
        -v --record-mode=once

# 3. Verify replay works against the freshly-recorded cassette.
uv run pytest tests/contract/test_sarvam_stt.py -v --block-network

# 4. Inspect the cassette by eye — confirm no auth header survived the
#    redaction filter (BIBLE §C.1). The conftest's `filter_headers` should
#    have replaced ``api-subscription-key`` with ``REDACTED``.
grep -i 'api-subscription-key' fixtures/sarvam_stt_hello.cassette.yaml | \
    grep -v REDACTED && { echo "leaked key — DO NOT COMMIT"; exit 1; }
```

### Refreshing the 5x500 failure cassette

`sarvam_stt_5x500.cassette.yaml` is **synthetic** — Sarvam does not
willingly serve five consecutive 500s on demand. Keep it hand-authored:

- Five `interactions` entries, each with `status.code: 500`.
- Body string ``Internal Server Error`` (a realistic upstream blast — the
  wrapper truncates to 512 chars for the envelope's `context.body`).
- No request body / headers (matched on method + URL only — see
  `tests/contract/conftest.py`).

If the wrapper ever needs a different failure mode (4xx terminal,
malformed JSON 2xx, etc.), add a sibling cassette beside this one with a
descriptive name — do not overload the 5x500 fixture with mixed responses,
because the contract test relies on the cassette returning the same
status for every interaction.
