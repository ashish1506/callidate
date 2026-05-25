// =============================================================================
// Callidate web — admin conversation-detail loader (Phase 6.3; BIBLE §D, §C.6,
// ADR-0010).
//
// One helper owns the "load everything we need to render a conversation's
// admin review page" path so the GET route, the server-rendered detail
// page, and the (future) Phase 6.4 export script can all read the same
// shape. The shape covers:
//
//   * The conversation header row (`conversations`).
//   * Every live turn in order (`turns` joined to `model_runs` for the
//     A/B + cost row that landed alongside the turn).
//   * Both feedback rows per turn (tester + admin) — at most one of each
//     thanks to the §D `uq_feedback_turn_source` partial unique index.
//   * Replayable events for the conversation (`events`) — useful for
//     dashboards but cheap enough to fetch alongside.
//   * Fresh, batch-signed audio URLs per turn (BIBLE §C.4 — bucket is
//     private, playback always via short-lived signed URLs).
//
// The signing call lives on the agent admin port (BIBLE §B.1 — the agent
// owns MinIO config). We make one batch fetch with every non-empty
// `user_audio_url` / `tts_audio_url` from the SQL result, then merge the
// returned map back onto the turn rows. A failed signing call degrades
// gracefully — the turn renders without an audio URL rather than failing
// the whole request — so an admin can still review transcripts when MinIO
// is down (the §H "service starting…" case).
//
// Audit-log write happens at the tail. A failed read short-circuits before
// we leave a stale "I viewed this" trail (the §D.9 column is meant for
// successful PII access, not attempts).
// =============================================================================

import type { Pool, QueryResult } from "pg";

import { appendAuditLog } from "@/lib/audit-log";
import { pool } from "@/lib/db";

// UUID v1-v5 — same shape pin used elsewhere on the BFF (reject malformed
// ids before they reach the pg uuid cast).
export const UUID_REGEX =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

// =============================================================================
// Public types — what the GET route and detail page render against.
// =============================================================================

export interface ConversationHeader {
  id: string;
  scenario_id: string;
  scenario_name: string | null;
  tester_name: string;
  model_version: string;
  prompt_version: string;
  livekit_room: string | null;
  started_at: string;
  ended_at: string | null;
  overall_rating: number | null;
  notes: string | null;
  include_in_training: boolean;
  excluded_reason: string | null;
}

export interface TurnFeedbackRow {
  id: string;
  source: "tester" | "admin";
  reviewer_id: string | null;
  rating: -1 | 0 | 1 | null;
  corrected_text: string | null;
  tag: string | null;
  note: string | null;
  updated_at: string;
}

export interface ModelRunRow {
  id: string;
  model_name: string;
  model_revision: string | null;
  prompt_hash: string;
  temperature: string | null;
  top_p: string | null;
  seed: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_estimate_inr: string | null;
}

export interface TurnDetailRow {
  id: string;
  turn_index: number;
  user_transcript: string | null;
  llm_response: string | null;
  user_audio_url: string | null;
  tts_audio_url: string | null;
  user_audio_signed_url: string | null;
  tts_audio_signed_url: string | null;
  stt_latency_ms: number | null;
  llm_latency_ms: number | null;
  tts_latency_ms: number | null;
  total_latency_ms: number | null;
  include_in_training: boolean;
  tester_feedback: TurnFeedbackRow | null;
  admin_feedback: TurnFeedbackRow | null;
  model_runs: ModelRunRow[];
}

export interface EventRow {
  id: string;
  type: string;
  turn_id: string | null;
  payload: unknown;
  created_at: string;
}

export interface ConversationDetail {
  conversation: ConversationHeader;
  turns: TurnDetailRow[];
  events: EventRow[];
}

/** Distinguished error so the GET route can map a missing conversation to a
 *  clean 404 envelope without sniffing pg error codes. */
export class ConversationNotFoundError extends Error {
  constructor(public readonly conversationId: string) {
    super(`conversation ${conversationId} not found`);
    this.name = "ConversationNotFoundError";
  }
}

// =============================================================================
// SQL — one query per logical entity. We deliberately avoid a single mega-
// CTE because pg's planner makes better choices when each filter is its own
// query, and the row counts are small enough that the extra round-trips are
// not the bottleneck (the audit_log write at the tail dominates).
// =============================================================================

const SQL_CONVERSATION_HEADER = `
  SELECT
    c.id::text                                     AS id,
    c.scenario_id                                  AS scenario_id,
    s.name                                         AS scenario_name,
    c.tester_name                                  AS tester_name,
    c.model_version                                AS model_version,
    c.prompt_version                               AS prompt_version,
    c.livekit_room                                 AS livekit_room,
    c.started_at                                   AS started_at,
    c.ended_at                                     AS ended_at,
    c.overall_rating                               AS overall_rating,
    c.notes                                        AS notes,
    c.include_in_training                          AS include_in_training,
    c.excluded_reason                              AS excluded_reason
  FROM conversations c
  LEFT JOIN scenarios s ON s.id = c.scenario_id
  WHERE c.id = $1
    AND c.deleted_at IS NULL
`;

const SQL_TURNS_FOR_CONVERSATION = `
  SELECT
    t.id::text                                     AS id,
    t.turn_index                                   AS turn_index,
    t.user_transcript                              AS user_transcript,
    t.llm_response                                 AS llm_response,
    t.user_audio_url                               AS user_audio_url,
    t.tts_audio_url                                AS tts_audio_url,
    t.stt_latency_ms                               AS stt_latency_ms,
    t.llm_latency_ms                               AS llm_latency_ms,
    t.tts_latency_ms                               AS tts_latency_ms,
    t.total_latency_ms                             AS total_latency_ms,
    t.include_in_training                          AS include_in_training
  FROM turns t
  WHERE t.conversation_id = $1
    AND t.deleted_at IS NULL
  ORDER BY t.turn_index ASC
`;

const SQL_FEEDBACK_FOR_CONVERSATION = `
  SELECT
    tf.id::text                                    AS id,
    tf.turn_id::text                               AS turn_id,
    tf.source                                      AS source,
    tf.reviewer_id                                 AS reviewer_id,
    tf.rating                                      AS rating,
    tf.corrected_text                              AS corrected_text,
    tf.tag                                         AS tag,
    tf.note                                        AS note,
    tf.updated_at                                  AS updated_at
  FROM turn_feedback tf
  JOIN turns t ON t.id = tf.turn_id
  WHERE t.conversation_id = $1
    AND tf.deleted_at IS NULL
`;

const SQL_MODEL_RUNS_FOR_CONVERSATION = `
  SELECT
    mr.id::text                                    AS id,
    mr.turn_id::text                               AS turn_id,
    mr.model_name                                  AS model_name,
    mr.model_revision                              AS model_revision,
    mr.prompt_hash                                 AS prompt_hash,
    mr.temperature::text                           AS temperature,
    mr.top_p::text                                 AS top_p,
    mr.seed::text                                  AS seed,
    mr.input_tokens                                AS input_tokens,
    mr.output_tokens                               AS output_tokens,
    mr.cost_estimate_inr::text                     AS cost_estimate_inr
  FROM model_runs mr
  JOIN turns t ON t.id = mr.turn_id
  WHERE t.conversation_id = $1
  ORDER BY mr.created_at ASC
`;

const SQL_EVENTS_FOR_CONVERSATION = `
  SELECT
    e.id::text                                     AS id,
    e.type                                         AS type,
    e.turn_id::text                                AS turn_id,
    e.payload                                      AS payload,
    e.created_at                                   AS created_at
  FROM events e
  WHERE e.conversation_id = $1
  ORDER BY e.created_at ASC
  LIMIT 500
`;

// =============================================================================
// Row types — what pg returns. Most fields are already shaped as strings;
// timestamptz comes back as a Date and we normalise to ISO at the boundary.
// =============================================================================

interface HeaderRow {
  id: string;
  scenario_id: string;
  scenario_name: string | null;
  tester_name: string;
  model_version: string;
  prompt_version: string;
  livekit_room: string | null;
  started_at: Date;
  ended_at: Date | null;
  overall_rating: number | null;
  notes: string | null;
  include_in_training: boolean;
  excluded_reason: string | null;
}

interface TurnRow {
  id: string;
  turn_index: number;
  user_transcript: string | null;
  llm_response: string | null;
  user_audio_url: string | null;
  tts_audio_url: string | null;
  stt_latency_ms: number | null;
  llm_latency_ms: number | null;
  tts_latency_ms: number | null;
  total_latency_ms: number | null;
  include_in_training: boolean;
}

interface FeedbackRowPg {
  id: string;
  turn_id: string;
  source: "tester" | "admin";
  reviewer_id: string | null;
  rating: number | null;
  corrected_text: string | null;
  tag: string | null;
  note: string | null;
  updated_at: Date;
}

interface ModelRunRowPg {
  id: string;
  turn_id: string;
  model_name: string;
  model_revision: string | null;
  prompt_hash: string;
  temperature: string | null;
  top_p: string | null;
  seed: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_estimate_inr: string | null;
}

interface EventRowPg {
  id: string;
  type: string;
  turn_id: string | null;
  payload: unknown;
  created_at: Date;
}

function toIso(value: Date | string): string {
  return value instanceof Date
    ? value.toISOString()
    : new Date(value).toISOString();
}

function toIsoOrNull(value: Date | string | null): string | null {
  return value === null ? null : toIso(value);
}

function asFeedbackRating(value: number | null): -1 | 0 | 1 | null {
  if (value === -1 || value === 0 || value === 1) return value;
  return null;
}

// =============================================================================
// Signed-URL fetch — calls the agent admin port's batch signer (§C.4
// "playback via short-lived signed URLs"). One round-trip per detail-page
// render.
// =============================================================================

interface SignedUrlsEnvelope {
  urls: Record<string, string>;
}

function agentSignedUrlsEndpoint(): string {
  const base = (process.env.AGENT_HTTP_URL ?? "http://localhost:8080").replace(
    /\/+$/,
    "",
  );
  return `${base}/api/v1/admin/storage/signed-urls`;
}

export interface SignedUrlFetcher {
  (keys: ReadonlyArray<string>, requestId: string | null): Promise<
    Record<string, string>
  >;
}

export const defaultSignedUrlFetcher: SignedUrlFetcher = async (
  keys,
  requestId,
) => {
  const unique = Array.from(new Set(keys.filter((k) => k && k.length > 0)));
  if (unique.length === 0) return {};
  const response = await fetch(agentSignedUrlsEndpoint(), {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(requestId ? { "X-Request-Id": requestId } : {}),
    },
    body: JSON.stringify({ keys: unique }),
    // The agent's signer is local crypto (no network) — bound to a few
    // hundred ms even on a cold box. 5s is the same socket budget the
    // other agent-side BFF calls use.
    signal: AbortSignal.timeout(5_000),
  });
  if (!response.ok) {
    // Soft-fail — the audio columns just stay null. This keeps the
    // transcript review path functional when MinIO is degraded.
    return {};
  }
  const body = (await response.json()) as SignedUrlsEnvelope;
  return body.urls ?? {};
};

// =============================================================================
// Loader — the public surface.
// =============================================================================

export interface LoadConversationDetailInput {
  conversationId: string;
  /** Cookie subject from `verifyAdminCookie` — lands in `audit_log.actor`. */
  actor: string;
  /** §C.5 correlation id from proxy.ts (may be null in tests). */
  requestId: string | null;
}

export interface LoadConversationDetailOptions {
  /** Override for tests — defaults to the live agent batch signer. */
  signUrls?: SignedUrlFetcher;
  /** Pool override — tests pass an in-memory pg-mem instance. */
  pool?: Pool;
}

export async function loadConversationDetail(
  input: LoadConversationDetailInput,
  options: LoadConversationDetailOptions = {},
): Promise<ConversationDetail> {
  const { conversationId, actor, requestId } = input;
  const p = options.pool ?? pool();
  const signUrls = options.signUrls ?? defaultSignedUrlFetcher;

  // 1. Header. A miss here short-circuits the whole load — no audit row
  // is written for a 404 (audit_log is for *successful* PII access).
  const headerResult: QueryResult<HeaderRow> = await p.query<HeaderRow>(
    SQL_CONVERSATION_HEADER,
    [conversationId],
  );
  const header = headerResult.rows[0];
  if (!header) {
    throw new ConversationNotFoundError(conversationId);
  }

  // 2. Turns, feedback, model_runs, events — issued in parallel because
  // they're independent reads of the same conversation_id. pg's pool
  // bounds concurrent queries to `DB_POOL_MAX` already, so four parallel
  // reads stay well within the budget.
  const [turnsResult, feedbackResult, runsResult, eventsResult] =
    await Promise.all([
      p.query<TurnRow>(SQL_TURNS_FOR_CONVERSATION, [conversationId]),
      p.query<FeedbackRowPg>(SQL_FEEDBACK_FOR_CONVERSATION, [conversationId]),
      p.query<ModelRunRowPg>(SQL_MODEL_RUNS_FOR_CONVERSATION, [
        conversationId,
      ]),
      p.query<EventRowPg>(SQL_EVENTS_FOR_CONVERSATION, [conversationId]),
    ]);

  // 3. Index the side-loads by turn_id so each turn picks up its rows
  // with one map lookup instead of an N×M scan.
  const feedbackByTurn = new Map<
    string,
    { tester: TurnFeedbackRow | null; admin: TurnFeedbackRow | null }
  >();
  for (const row of feedbackResult.rows) {
    const bucket = feedbackByTurn.get(row.turn_id) ?? {
      tester: null,
      admin: null,
    };
    const shaped: TurnFeedbackRow = {
      id: row.id,
      source: row.source,
      reviewer_id: row.reviewer_id,
      rating: asFeedbackRating(row.rating),
      corrected_text: row.corrected_text,
      tag: row.tag,
      note: row.note,
      updated_at: toIso(row.updated_at),
    };
    if (row.source === "tester") bucket.tester = shaped;
    else bucket.admin = shaped;
    feedbackByTurn.set(row.turn_id, bucket);
  }

  const runsByTurn = new Map<string, ModelRunRow[]>();
  for (const row of runsResult.rows) {
    const arr = runsByTurn.get(row.turn_id) ?? [];
    arr.push({
      id: row.id,
      model_name: row.model_name,
      model_revision: row.model_revision,
      prompt_hash: row.prompt_hash,
      temperature: row.temperature,
      top_p: row.top_p,
      seed: row.seed,
      input_tokens: row.input_tokens,
      output_tokens: row.output_tokens,
      cost_estimate_inr: row.cost_estimate_inr,
    });
    runsByTurn.set(row.turn_id, arr);
  }

  // 4. Batch-sign every audio key in one agent call.
  const keys: string[] = [];
  for (const row of turnsResult.rows) {
    if (row.user_audio_url) keys.push(row.user_audio_url);
    if (row.tts_audio_url) keys.push(row.tts_audio_url);
  }
  const signed = await signUrls(keys, requestId);

  // 5. Assemble the turn rows in display order.
  const turns: TurnDetailRow[] = turnsResult.rows.map((row) => {
    const fb = feedbackByTurn.get(row.id) ?? { tester: null, admin: null };
    return {
      id: row.id,
      turn_index: row.turn_index,
      user_transcript: row.user_transcript,
      llm_response: row.llm_response,
      user_audio_url: row.user_audio_url,
      tts_audio_url: row.tts_audio_url,
      user_audio_signed_url:
        row.user_audio_url && signed[row.user_audio_url]
          ? signed[row.user_audio_url]
          : null,
      tts_audio_signed_url:
        row.tts_audio_url && signed[row.tts_audio_url]
          ? signed[row.tts_audio_url]
          : null,
      stt_latency_ms: row.stt_latency_ms,
      llm_latency_ms: row.llm_latency_ms,
      tts_latency_ms: row.tts_latency_ms,
      total_latency_ms: row.total_latency_ms,
      include_in_training: row.include_in_training,
      tester_feedback: fb.tester,
      admin_feedback: fb.admin,
      model_runs: runsByTurn.get(row.id) ?? [],
    };
  });

  // 6. Shape the conversation header for the wire.
  const conversation: ConversationHeader = {
    id: header.id,
    scenario_id: header.scenario_id,
    scenario_name: header.scenario_name,
    tester_name: header.tester_name,
    model_version: header.model_version,
    prompt_version: header.prompt_version,
    livekit_room: header.livekit_room,
    started_at: toIso(header.started_at),
    ended_at: toIsoOrNull(header.ended_at),
    overall_rating: header.overall_rating,
    notes: header.notes,
    include_in_training: header.include_in_training,
    excluded_reason: header.excluded_reason,
  };

  // 7. Events — flatten to ISO timestamps and pass payload through. The
  // payload is JSONB → pg returns it as a parsed JS value already.
  const events: EventRow[] = eventsResult.rows.map((row) => ({
    id: row.id,
    type: row.type,
    turn_id: row.turn_id,
    payload: row.payload,
    created_at: toIso(row.created_at),
  }));

  // 8. Audit trail — one row per successful detail load (§D.9). The
  // metadata captures the *shape* of what the admin saw (turn count,
  // feedback presence) without re-encoding any PII.
  await appendAuditLog({
    actor,
    action: "view_conversation",
    resourceType: "conversation",
    resourceId: conversation.id,
    metadata: {
      turn_count: turns.length,
      has_tester_feedback: turns.some((t) => t.tester_feedback !== null),
      has_admin_feedback: turns.some((t) => t.admin_feedback !== null),
      signed_url_count: Object.keys(signed).length,
      event_count: events.length,
    },
    requestId,
  });

  return { conversation, turns, events };
}
