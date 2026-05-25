// =============================================================================
// Callidate web — audit_log appender (BIBLE §D.9, §C.6).
//
// The PII access trail. Every admin action that reads or mutates conversation
// data — list, view, rate, toggle include — must land one row here. The table
// is append-only (no update / delete) and indexed on `(actor, created_at DESC)`
// so the admin UI's "what did user Y do this week" query stays cheap.
//
// Scope (Phase 6.2): producer only. The reader (admin audit page) ships in
// Phase 6.3+ when there are more action types to filter by.
//
// JSONB serialization: pg's parameter binding ships JS objects/arrays through
// the `jsonb` cast at the SQL site. We pass `JSON.stringify(metadata)` and
// cast to `jsonb` in the SQL so a `null` metadata produces a SQL NULL (rather
// than the JSONB literal `null`, which is a distinct value the planner can't
// treat as missing). `request_id` is the §C.5 correlation id from
// `proxy.ts` — its presence is best-effort (some test paths skip the proxy).
// =============================================================================

import { pool } from "@/lib/db";

const INSERT_AUDIT_LOG_SQL = `
  INSERT INTO audit_log (actor, action, resource_type, resource_id, metadata, request_id)
  VALUES ($1, $2, $3, $4::uuid, $5::jsonb, $6)
`;

export interface AppendAuditLogInput {
  /** Subject minted by the HMAC cookie (`"admin"` until ADR-0008's OIDC swap). */
  actor: string;
  /** Closed vocabulary — `list_conversations`, `view_conversation`, etc. */
  action: string;
  /** Optional resource bucket (e.g. `"conversation"`). */
  resourceType?: string | null;
  /** Optional resource UUID — null for collection-level reads. */
  resourceId?: string | null;
  /** Free-form JSON payload; serialized to jsonb. `undefined` collapses to SQL NULL. */
  metadata?: Record<string, unknown> | null;
  /** §C.5 correlation id from proxy.ts. */
  requestId?: string | null;
}

/**
 * Append a single row to the `audit_log` table. Throws on DB error — the
 * caller decides whether that's a 500 or a soft failure. (Phase 6.2: a failed
 * audit insert MUST fail the user-facing request so we never silently lose
 * the trail.)
 */
export async function appendAuditLog(input: AppendAuditLogInput): Promise<void> {
  const metadataJson =
    input.metadata === undefined || input.metadata === null
      ? null
      : JSON.stringify(input.metadata);
  await pool().query(INSERT_AUDIT_LOG_SQL, [
    input.actor,
    input.action,
    input.resourceType ?? null,
    input.resourceId ?? null,
    metadataJson,
    input.requestId ?? null,
  ]);
}
