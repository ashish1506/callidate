// =============================================================================
// Callidate web — PATCH /api/v1/conversations/[id] (BIBLE §C.9 / Phase 5.8).
//
// Two callers share this route:
//
//   1. The End Conversation modal — once the tester picks a 1-5 star rating
//      and (optionally) leaves a note, the browser PATCHes
//      `{ended_at, overall_rating, notes}` here. Success routes the tester
//      back to `/`.
//
//   2. `beforeunload` beacon (BIBLE §H.6 "Tab closed mid-turn") — when the
//      tester closes the tab mid-conversation, the browser fires
//      `navigator.sendBeacon` with `{ended_at}`. sendBeacon does NOT support
//      Content-Type=application/json directly across all browsers — we send
//      a Blob with `type: "application/json"`, but Request#json() reads the
//      body bytes regardless of header, so either shape lands here.
//
// Race semantics live in `lib/db.ts::updateConversation`: `ended_at` uses
// COALESCE so the FIRST close stamp wins (a beacon fired after a modal
// submit cannot overwrite the modal's earlier timestamp). Rating and notes
// use COALESCE on the parameter side, so a missing field on the wire is
// left untouched.
//
// `deleted_at IS NULL` clause in the UPDATE keeps soft-deleted rows
// immutable — a tester who withdrew consent cannot be re-rated. Missing
// rows return 404; rejected payloads return 400 with the ADR-0003 envelope.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { withLogger, getRequestLogger } from "@/lib/logger";
import { EndConversationRequest, formatZodIssues } from "@/lib/validators";
import { apiError, apiOk } from "@/lib/errors";
import { updateConversation, type UpdateConversationRow } from "@/lib/db";
import { enforceRateLimit } from "@/lib/ratelimit";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/conversations/[id]";

// UUID v4 (1-5) shape — matches the `uuid_generate_v4()` default on the
// `conversations.id` column. A non-UUID lands as VALIDATION_ERROR so the
// DB never tries to cast garbage into a uuid column (which would otherwise
// be a 500 from pg).
const UUID_REGEX =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function clientIp(h: Headers): string {
  const fwd = h.get("x-forwarded-for");
  if (fwd) return fwd.split(",")[0].trim();
  const real = h.get("x-real-ip");
  if (real) return real.trim();
  return "0.0.0.0";
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  // `sendBeacon` may ship the body as a Blob (`application/json`) or as a
  // plain string. `Request#json()` reads bytes through TextDecoder and
  // parses — Content-Type is irrelevant — so the same call covers both
  // shapes. Empty bodies (a malformed beacon) raise SyntaxError.
  try {
    return await req.json();
  } catch {
    return undefined;
  }
}

interface RouteContextLike {
  // Next 16 wraps the dynamic-segment object in a Promise. Inlined here so
  // the file doesn't depend on the generated `RouteContext<'/api/v1/...'>`
  // type (which only exists after `next typegen`/`next build`).
  params: Promise<{ id: string }>;
}

export const PATCH = withLogger(
  async (req: NextRequest, ctx?: RouteContextLike) => {
    const log = getRequestLogger();
    const h = await headers();

    if (!ctx) {
      return apiError({
        code: "INTERNAL_ERROR",
        message: "Route context missing.",
      });
    }
    const { id } = await ctx.params;
    if (!UUID_REGEX.test(id)) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "Conversation id must be a UUID.",
        details: { resource_id: id },
      });
    }

    const body = await readJsonBody(req);
    if (body === undefined) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "Request body is not valid JSON.",
      });
    }

    const parsed = EndConversationRequest.safeParse(body);
    if (!parsed.success) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "EndConversationRequest failed validation.",
        details: { issues: formatZodIssues(parsed.error) },
      });
    }

    // Rate limit — no-op unless RATE_LIMIT_ENABLED=true. Bucket key includes
    // the conversation id so a noisy tester rating one row gets throttled
    // without blocking other testers on the box.
    const rl = enforceRateLimit({
      key: `${ROUTE}:${clientIp(h)}:${id}`,
    });
    if (!rl.allowed) {
      return apiError({
        code: "RATE_LIMITED",
        message: "Too many conversation updates; slow down.",
        details: { retry_after_s: rl.retryAfterSeconds },
        headers: { "Retry-After": String(rl.retryAfterSeconds) },
      });
    }

    let row: UpdateConversationRow | null;
    try {
      row = await updateConversation({
        id,
        endedAt: parsed.data.ended_at,
        overallRating: parsed.data.overall_rating,
        notes: parsed.data.notes,
      });
    } catch (err) {
      log.error({ err, route: ROUTE }, "conversation.update_failed");
      return apiError({
        code: "INTERNAL_ERROR",
        message: "Could not update conversation row.",
      });
    }

    if (!row) {
      return apiError({
        code: "NOT_FOUND",
        message: `conversation "${id}" not found`,
        details: { resource_id: id },
      });
    }

    log.info(
      {
        route: ROUTE,
        conversation_id: row.id,
        has_ended_at: row.ended_at !== null,
        overall_rating: row.overall_rating,
      },
      "conversation.updated",
    );
    return apiOk(row);
  },
);

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only PATCH is supported on /api/v1/conversations/[id].",
    status: 405,
    headers: { Allow: "PATCH" },
  });
}

export const GET = methodNotAllowed;
export const POST = methodNotAllowed;
export const PUT = methodNotAllowed;
export const DELETE = methodNotAllowed;
