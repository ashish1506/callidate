// =============================================================================
// Callidate web — admin conversation listing + cursor codec (Phase 6.2;
// BIBLE §C.9, §D).
//
// One place owns the "list conversations for the admin UI" read path so the
// route handler (`/api/v1/admin/conversations`) and the server-rendered
// `/admin` page share the same SQL, the same cursor format, and the same
// `audit_log` write — load the page or hit the API, exactly one
// `list_conversations` row lands per call.
//
// Cursor shape (BIBLE §C.9 "opaque base64 of (created_at, id)"). We use
// `started_at` as the wire field name because that's what BIBLE §D calls the
// equivalent column on `conversations`. The cursor is JSON `{started_at, id}`
// base64url-encoded. A malformed cursor returns `null` from the decoder; the
// route maps that to VALIDATION_ERROR.
//
// SQL shape. We compute `has_corrections` once per conversation in a CTE so
// the filter and the SELECT share a single EXISTS — no double evaluation, no
// duplication. Row-value comparison `(started_at, id) < ($cursor_ts, $cursor_id)`
// is the natural way to express "rows strictly past this cursor under the
// `(started_at DESC, id DESC)` ordering". Pulling `limit+1` lets us decide
// `next_cursor` without a second round-trip — if we got the bonus row, the
// caller knows there's at least one more page.
//
// `audit_log` write happens at the tail of the helper so a failed read
// doesn't leave a stale "I read this" trail. JSON metadata captures the
// filters and the page shape so the §C.6 PII trail is searchable.
// =============================================================================

import type { Pool, QueryResult } from "pg";

import { appendAuditLog } from "@/lib/audit-log";
import { pool } from "@/lib/db";

// UUID v1-v5 shape — used by the cursor decoder to reject obviously-malformed
// ids before they reach the pg uuid cast (a cast failure would surface as a
// 500, not the intended 400).
const UUID_REGEX =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export interface ListConversationsCursor {
  /** ISO 8601 datetime string (UTC). */
  started_at: string;
  /** Conversation UUID. */
  id: string;
}

/**
 * Encode a `(started_at, id)` pair into the opaque base64url cursor the API
 * returns as `next_cursor`. `started_at` is always rendered via
 * `Date.prototype.toISOString()` so the decoder can rely on the canonical
 * `YYYY-MM-DDTHH:MM:SS.sssZ` form.
 */
export function encodeListConversationsCursor(
  cursor: ListConversationsCursor,
): string {
  const payload = JSON.stringify({
    started_at: cursor.started_at,
    id: cursor.id,
  });
  return Buffer.from(payload, "utf8").toString("base64url");
}

/**
 * Decode a cursor string back into its `(started_at, id)` pair. Returns
 * `null` for any malformed input: bad base64, bad JSON, missing field, bad
 * UUID, or unparseable timestamp. The route handler maps `null` to a 400
 * VALIDATION_ERROR so we never have to deal with a cursor-shaped 500 from pg.
 */
export function decodeListConversationsCursor(
  raw: string,
): ListConversationsCursor | null {
  if (typeof raw !== "string" || raw.length === 0) return null;
  // base64url is a strict alphabet; reject anything else so a tampered cursor
  // can't slip through `Buffer.from`'s lenient parser.
  if (!/^[A-Za-z0-9_-]+$/.test(raw)) return null;

  let json: unknown;
  try {
    const decoded = Buffer.from(raw, "base64url").toString("utf8");
    json = JSON.parse(decoded);
  } catch {
    return null;
  }

  if (typeof json !== "object" || json === null) return null;
  const { started_at, id } = json as Partial<ListConversationsCursor>;
  if (typeof started_at !== "string" || started_at.length === 0) return null;
  if (typeof id !== "string" || !UUID_REGEX.test(id)) return null;
  if (Number.isNaN(Date.parse(started_at))) return null;
  return { started_at, id };
}

export interface AdminConversationsListItem {
  id: string;
  scenario_id: string;
  scenario_name: string | null;
  tester_name: string;
  started_at: string;
  ended_at: string | null;
  overall_rating: number | null;
  include_in_training: boolean;
  has_corrections: boolean;
}

export interface AdminConversationsList {
  items: AdminConversationsListItem[];
  next_cursor: string | null;
}

export interface ListAdminConversationsFilters {
  cursor?: string;
  limit: number;
  scenario_id?: string;
  min_rating?: number;
  has_corrections?: boolean;
  tester_name?: string;
  from?: string;
  to?: string;
}

export interface ListAdminConversationsInput {
  filters: ListAdminConversationsFilters;
  /** Cookie subject from `verifyAdminCookie` — lands in `audit_log.actor`. */
  actor: string;
  /** §C.5 correlation id from proxy.ts (may be null in tests). */
  requestId: string | null;
}

/** Distinguished error so the route handler can map this to VALIDATION_ERROR
 *  without sniffing the message. Any other thrown error is INTERNAL_ERROR. */
export class InvalidCursorError extends Error {
  constructor(message = "cursor is malformed") {
    super(message);
    this.name = "InvalidCursorError";
  }
}

interface ListRow {
  id: string;
  scenario_id: string;
  scenario_name: string | null;
  tester_name: string;
  started_at: Date;
  ended_at: Date | null;
  overall_rating: number | null;
  include_in_training: boolean;
  has_corrections: boolean;
}

// CTE pulls each conversation once, evaluates `has_corrections` exactly once,
// then the outer SELECT applies the boolean filter + ordering. Row-value
// comparison `(started_at, id) < ($cursor_ts, $cursor_id)` uses the row-value
// less-than to express the cursor predicate without manual `OR` branches.
const LIST_CONVERSATIONS_SQL = `
  WITH base AS (
    SELECT
      c.id,
      c.scenario_id,
      c.tester_name,
      c.started_at,
      c.ended_at,
      c.overall_rating,
      c.include_in_training,
      EXISTS (
        SELECT 1
        FROM turns t
        JOIN turn_feedback tf ON tf.turn_id = t.id
        WHERE t.conversation_id = c.id
          AND t.deleted_at IS NULL
          AND tf.deleted_at IS NULL
          AND tf.corrected_text IS NOT NULL
      ) AS has_corrections
    FROM conversations c
    WHERE c.deleted_at IS NULL
      AND ($1::text IS NULL OR c.scenario_id = $1)
      AND ($2::int IS NULL OR c.overall_rating >= $2)
      AND ($3::text IS NULL OR c.tester_name = $3)
      AND ($4::timestamptz IS NULL OR c.started_at >= $4)
      AND ($5::timestamptz IS NULL OR c.started_at < $5)
      AND (
        $7::timestamptz IS NULL
        OR (c.started_at, c.id) < ($7::timestamptz, $8::uuid)
      )
  )
  SELECT
    b.id::text                            AS id,
    b.scenario_id                         AS scenario_id,
    s.name                                AS scenario_name,
    b.tester_name                         AS tester_name,
    b.started_at                          AS started_at,
    b.ended_at                            AS ended_at,
    b.overall_rating                      AS overall_rating,
    b.include_in_training                 AS include_in_training,
    b.has_corrections                     AS has_corrections
  FROM base b
  LEFT JOIN scenarios s ON s.id = b.scenario_id
  WHERE ($6::boolean IS NULL OR b.has_corrections = $6)
  ORDER BY b.started_at DESC, b.id DESC
  LIMIT $9
`;

function toIso(value: Date | string): string {
  // pg returns timestamptz as a JS Date. Stringify to canonical ISO so the
  // cursor encoder and the wire response agree.
  return value instanceof Date ? value.toISOString() : new Date(value).toISOString();
}

function toIsoOrNull(value: Date | string | null): string | null {
  return value === null ? null : toIso(value);
}

export async function listAdminConversations(
  input: ListAdminConversationsInput,
  poolOverride?: Pool,
): Promise<AdminConversationsList> {
  const { filters, actor, requestId } = input;

  // Decode the cursor up front so a malformed value short-circuits before we
  // hit the DB. The error type is recognised by the route to emit a 400.
  let cursor: ListConversationsCursor | null = null;
  if (filters.cursor !== undefined) {
    cursor = decodeListConversationsCursor(filters.cursor);
    if (cursor === null) {
      throw new InvalidCursorError();
    }
  }

  const limit = filters.limit;
  // limit + 1: the bonus row tells us there's at least one more page without
  // a second round-trip. We drop the extra before returning the items.
  const limitPlusOne = limit + 1;

  const p = poolOverride ?? pool();
  const result: QueryResult<ListRow> = await p.query<ListRow>(
    LIST_CONVERSATIONS_SQL,
    [
      filters.scenario_id ?? null,
      filters.min_rating ?? null,
      filters.tester_name ?? null,
      filters.from ?? null,
      filters.to ?? null,
      filters.has_corrections === undefined ? null : filters.has_corrections,
      cursor?.started_at ?? null,
      cursor?.id ?? null,
      limitPlusOne,
    ],
  );

  const fetched = result.rows;
  const hasMore = fetched.length > limit;
  const pageRows = hasMore ? fetched.slice(0, limit) : fetched;

  const items: AdminConversationsListItem[] = pageRows.map((r) => ({
    id: r.id,
    scenario_id: r.scenario_id,
    scenario_name: r.scenario_name,
    tester_name: r.tester_name,
    started_at: toIso(r.started_at),
    ended_at: toIsoOrNull(r.ended_at),
    overall_rating: r.overall_rating,
    include_in_training: r.include_in_training,
    has_corrections: r.has_corrections,
  }));

  let nextCursor: string | null = null;
  if (hasMore && items.length > 0) {
    const last = items[items.length - 1];
    nextCursor = encodeListConversationsCursor({
      started_at: last.started_at,
      id: last.id,
    });
  }

  // Audit trail — one row per page load (BIBLE §C.6, §D.9). Filter values
  // ship as metadata so a future "who looked at exit_interview rows last
  // week" query is a single audit_log SELECT.
  await appendAuditLog({
    actor,
    action: "list_conversations",
    resourceType: "conversation",
    resourceId: null,
    metadata: {
      filters: {
        scenario_id: filters.scenario_id ?? null,
        min_rating: filters.min_rating ?? null,
        has_corrections: filters.has_corrections ?? null,
        tester_name: filters.tester_name ?? null,
        from: filters.from ?? null,
        to: filters.to ?? null,
      },
      limit,
      cursor_present: cursor !== null,
      returned: items.length,
      has_more: hasMore,
    },
    requestId,
  });

  return { items, next_cursor: nextCursor };
}
