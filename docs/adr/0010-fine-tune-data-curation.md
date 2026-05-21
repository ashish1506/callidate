# ADR-0010: Fine-Tune Data Curation Model

- **Status:** Accepted
- **Date:** 2026-05-21
- **Deciders:** ashish2010sharma@gmail.com (+ Callidate engineering)
- **Tags:** `data`, `ml`, `backend`, `schema`

---

## Context

The whole point of v1-local is to produce a JSONL dataset for fine-tuning Gemma 4 on the user's own HR Hinglish conversations (BIBLE §A "North Star"). The data captured by the agent (BIBLE §D schema) records *what happened*, but earlier revisions did not capture enough signal about *what is worth training on*. Three concrete gaps:

1. **No distinction between tester ratings and admin ratings.** A tester's live 👎 during a call is a gut reaction; an admin's review-time 👎 is considered judgment. Both deserve to be captured, but only the admin signal should drive export filtering by default.
2. **No explicit "include in training" flag.** The previous export used heuristic CLI filters (`--min-rating`, `--with-corrections`). That fails open in both directions — a perfectly good turn with no rating was silently excluded, and a bad turn with no rating was silently included.
3. **No error categories.** Bad responses fail in distinguishable ways — tone, factual error, language-mix drift, hallucination, off-policy speech. Capturing the *kind* of failure enables targeted fine-tuning cohorts later ("show me 50 examples where the model violated turn-taking").

This ADR pins the schema, the export rules, the JSONL line format, and the substitution semantics that together make the dataset useful for Gemma fine-tune.

## Decision

> We will curate per-turn fine-tune data through a (source, rating, tag, corrected_text, include_in_training) tuple in `turn_feedback` + `turns` + `conversations`, with admin judgments overriding tester judgments at export time, and `corrected_text` substituting for the original assistant response in the JSONL output.

## Schema additions

(See BIBLE §D for the canonical definitions; this ADR records the rationale.)

### `turn_feedback`

| Column | Type | Purpose |
|---|---|---|
| `source` | `VARCHAR(16) NOT NULL CHECK (source IN ('tester','admin'))` | Distinguishes live tester rating from retroactive admin rating. |
| `reviewer_id` | `VARCHAR(255)` | Who reviewed. HMAC username in Phase 6 → OAuth `sub` in Phase 8. `NULL` permitted only when `source='tester'` (the tester is identified at the conversation level by `tester_name`). |
| `tag` | `VARCHAR(32) CHECK (tag IN (…))` | Error category. Nine values pinned: `good`, `tone`, `factual`, `language_mix`, `hallucination`, `off_policy`, `guardrail_violation`, `truncated`, `other`. |
| `updated_at` | `TIMESTAMPTZ` | Last write. UPSERT on re-rating bumps this. |
| `uq_feedback_turn_source` | unique index | At most one live feedback row per `(turn_id, source)`. Re-rating UPDATEs in place; full history reconstructable from `audit_log`. |

### `turns`

| Column | Type | Purpose |
|---|---|---|
| `include_in_training` | `BOOLEAN NOT NULL DEFAULT TRUE` | Admin flips OFF to exclude a single turn from export without affecting the rest of the conversation. |

### `conversations`

| Column | Type | Purpose |
|---|---|---|
| `include_in_training` | `BOOLEAN NOT NULL DEFAULT TRUE` | Admin flips OFF to exclude an entire conversation. |
| `excluded_reason` | `TEXT` | Required (CHECK constraint) when `include_in_training = FALSE`. Forces the admin to record *why* (data quality / off-script / tester gaming / etc). |

## Export semantics

The export script (`agent/scripts/export_training_data.py`) and matching admin endpoint apply this filter chain **in order**:

1. `conversations.deleted_at IS NULL` AND `conversations.include_in_training = TRUE`.
2. `conversations.overall_rating >= --min-overall-rating` (CLI flag, default `3`).
3. Optional `--scenario`, `--from`, `--to`, `--require-admin-reviewed` filters.
4. For each surviving conversation, fetch turns where `turns.deleted_at IS NULL` AND `turns.include_in_training = TRUE`.
5. For each turn, fetch the **highest-priority** `turn_feedback` row:
   - **Admin > tester.** If both exist, admin wins.
   - Within source, the unique index ensures exactly one live row.
6. Drop turns whose highest-priority feedback has `rating = -1` AND `corrected_text IS NULL` — we know it's wrong, but have no gold answer. Training on it would teach the model the wrong reply.
7. Optional `--include-tagged` / `--exclude-tagged` filters by `tag`.

## Assistant-message resolution (substitution rule)

This is the core value-add. For each surviving turn:

| Condition | Assistant content used | `source_of_truth` metadata value |
|---|---|---|
| Admin `corrected_text IS NOT NULL` | `corrected_text` | `admin_corrected` |
| Else tester `corrected_text IS NOT NULL` | `corrected_text` | `tester_corrected` |
| Else | `turns.llm_response` (the original) | `original` |

The model **never sees the wrong original** when a correction exists. That is where the fine-tune quality lift comes from — the dataset teaches the desired HR response shape, not just the conversations that already happened to go well.

## JSONL line format

One JSONL line per **conversation** (not per turn — preserves multi-turn context):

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
    "conversation_id":     "uuid",
    "scenario_id":         "exit_interview",
    "prompt_version_hash": "<sha256>",
    "overall_rating":      4,
    "tester_name_hash":    "<sha256:12>",
    "started_at":          "2026-05-21T10:00:00Z",
    "turn_count":          7,
    "turns": [
      {"turn_index": 0, "source_of_truth": "original",         "tags": []},
      {"turn_index": 1, "source_of_truth": "admin_corrected",  "tags": ["tone"]},
      {"turn_index": 2, "source_of_truth": "original",         "tags": ["good"]}
    ]
  }
}
```

**Constraints on the line:**
- `messages` length is odd (`1 + 2k`, k ≥ 1): one system + alternating user/assistant pairs.
- `messages[0].role = "system"`; subsequent strictly alternate user/assistant.
- Every assistant content is non-empty and ≤ 4096 chars (sanity bound).
- `metadata` has all 7 required top-level fields + a `turns` array of length matching the number of assistant messages.

**Metadata is non-load-bearing for training.** Most fine-tune libraries (Unsloth, HF SFTTrainer, axolotl) ignore unknown top-level JSON keys. Metadata's job is cohort selection, audit, and reproducibility — not gradient updates.

## Index-remapping rule for partial exclusion

If a turn is excluded mid-conversation (admin toggled `include_in_training=FALSE`), the surrounding turns are preserved and `metadata.turns[].turn_index` retains the **original** database index — so an exported conversation with turns 0, 2, 3 still says `turn_index: 0`, `turn_index: 2`, `turn_index: 3`. This keeps lineage to the source DB intact. If any consumer needs dense indexing, it re-numbers on its side. Documented here to avoid silent renumbering bugs.

## Idempotency

- The export script sorts conversations by `started_at ASC` and turns by `turn_index ASC`.
- Filename is `train_<sha256-first-12-of-payload>_<ISO_date>.jsonl`.
- Two consecutive exports with identical inputs produce byte-identical files. The `Validate` block of Stage 6.4 enforces this via `diff`.

## Options Considered

| Option | Pros | Cons |
|---|---|---|
| **A. Curation columns on existing tables + JSONL substitution** (chosen) | Single source of truth, simple export logic, all decisions captured in the DB, audit-logged | Schema gets wider; another Alembic migration |
| B. Side table `training_decisions(turn_id, decision_id, ...)` | Cleanest separation of "happened" vs "curated" | More joins on every export; two places to read for the same conceptual question |
| C. JSON sidecar curation files in MinIO | Avoids schema growth | Loses referential integrity, no FK to turns, no audit_log integration, easy to drift out of sync with DB |
| D. No curation; export everything that wasn't soft-deleted | Simplest | Defeats the purpose — dataset quality depends on review, and soft-delete is too coarse |

Option A wins on referential integrity and audit-ability; the schema-width cost is paid once now and small.

## Consequences

### Positive
- Dataset quality has a single, auditable provenance: who-rated, when, what tag, what correction.
- Admin retroactive curation is a first-class flow, not a SQL hack.
- Substitution rule means the model trains on *desired* responses, not actual responses, when admin has marked a correction.
- Cohort-driven fine-tune ("only turns tagged `tone`") is one CLI flag away.
- Re-running the export is deterministic — same inputs produce the same file hash.

### Negative / Tradeoffs
- Three new columns, one new index, one new check constraint, one new audit-log action. Phase 1 migration is correspondingly larger; this ADR exists partly to justify that.
- Tag list is fixed at 9 values. If the team needs new categories, add via Alembic migration and bump this ADR.
- Admin can in principle exclude a conversation maliciously to bias the dataset. We accept this risk for v1-local (small trusted team); Phase 8 ADR-0008 may add an approval workflow.

### Neutral / Notes
- The unique index `uq_feedback_turn_source WHERE deleted_at IS NULL` means re-rating overwrites, not appends. Full history is in `audit_log`. If we ever need to *score* inter-temporal reviewer disagreement, we can soft-delete and write a new row; the unique index permits that.
- Soft-delete on `turn_feedback` enables historical recovery without losing the row's identity.

## Implementation Notes

- Migration `agent/migrations/versions/0002_curation_fields.py` adds the columns. (Phase 1's `0001_initial.py` does NOT include them — they were added in Phase 6.3.)
- Repository changes: `agent/app/repositories/feedback.py` — `upsert_feedback(turn_id, source, reviewer_id, rating, corrected_text, tag, note)`.
- New routes: `PATCH /api/v1/admin/turns/{id}`, `PATCH /api/v1/admin/conversations/{id}` (include flag), `POST /api/v1/admin/feedback` (admin-source UPSERT).
- Audit-log actions added: `rate_turn`, `toggle_turn_include`, `toggle_conversation_include`.
- JSONL validator: `agent/scripts/check_jsonl.py`.
- All assistant-message content (corrections + originals) inherits the redaction rules from BIBLE §C.1; admin-pasted corrections must pass through the same redaction filter before persistence.

## Open Questions

- Do we want a per-tester "trust score" that auto-prioritizes admin review queues for low-trust testers? Punt to Phase 8.
- Should `tag` allow multiple values per feedback row (e.g. "tone" + "factual")? Currently single-valued for simplicity. If the export starts needing multi-tag filtering, migrate to `tag VARCHAR[]` and update this ADR.
- DPO (Direct Preference Optimization) pairs: when both `original` and `corrected_text` exist, that's a natural preference pair. We don't emit a DPO file in v1-local — that's a future ADR.

## Rollback / Exit Strategy

- The three new columns are additive with safe defaults (`include_in_training DEFAULT TRUE`, `source` only required on new rows). Reverting the schema is a single Alembic downgrade.
- If we abandon admin curation entirely and revert to heuristic export, the columns become dead but cause no failures.
- If the JSONL format turns out wrong for Gemma fine-tune, only the export script changes — the DB stays authoritative.

## References

- BIBLE.md §A (north-star: fine-tune from JSONL exports)
- BIBLE.md §D (full schema, including these columns)
- BIBLE.md §F Phase 6.3 (retroactive curation UI)
- BIBLE.md §F Phase 6.4 (export script)
- BIBLE.md §C.1 (logging redaction rules — applied to admin-pasted corrections)
- ADR-0008 — Auth provider (will swap HMAC `reviewer_id` for OAuth `sub`)
- Gemma chat template: https://ai.google.dev/gemma/docs/core/prompt-structure
- Unsloth fine-tune format: ignores unknown JSON keys (verified via Unsloth source as of 2026-05)
