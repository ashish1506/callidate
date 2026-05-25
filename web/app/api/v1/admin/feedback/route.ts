// =============================================================================
// Callidate web — POST /api/v1/admin/feedback (Phase 6.3; BIBLE §D.5, ADR-0010).
//
// Admin-source counterpart to the Phase 5.7 tester feedback BFF. The browser
// (running inside the cookie-gated `/admin/[id]` page) posts
// `{turn_id, rating?, corrected_text?, tag?, note?}`; this handler:
//
//   1. Verifies the HMAC cookie (Phase 6.1 — `verifyAdminCookie`).
//   2. Injects `source='admin'` + `reviewer_id=<cookie sub>` server-side
//      so the browser can never forge either field.
//   3. Forwards to the agent admin port (`POST /api/v1/admin/feedback`).
//      The agent writes the `turn_feedback` UPSERT *and* the
//      `audit_log(action='rate_turn')` row — the §D ``CHECK (source <>
//      'admin' OR reviewer_id IS NOT NULL)`` is enforced server-side too
//      so a malformed call surfaces as a clean 400 envelope.
//
// Source forging. Even if the browser sends `source='tester'` in the body,
// the BFF's Zod `.strict()` rejects it. The agent admin port would also
// refuse because we never forward an explicit `source` field on this
// route — it's always overridden server-side to `'admin'`.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { verifyAdminCookie } from "@/lib/auth";
import { apiError, apiOk } from "@/lib/errors";
import { withLogger, getRequestLogger } from "@/lib/logger";
import { FeedbackRequest, formatZodIssues } from "@/lib/validators";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/admin/feedback";

function agentAdminUrl(): string {
  const base = (process.env.AGENT_HTTP_URL ?? "http://localhost:8080").replace(
    /\/+$/,
    "",
  );
  return `${base}/api/v1/admin/feedback`;
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  try {
    return await req.json();
  } catch {
    return undefined;
  }
}

interface AdminFeedbackResponse {
  id: string;
  turn_id: string;
  source: "tester" | "admin";
  reviewer_id: string | null;
  rating: number | null;
  corrected_text: string | null;
  tag: string | null;
  note: string | null;
}

interface UpstreamErr {
  error?: { code?: string; message?: string };
}

export const POST = withLogger(async (req: NextRequest) => {
  const log = getRequestLogger();
  const h = await headers();

  const verified = verifyAdminCookie(req);
  if (!verified) {
    return apiError({
      code: "UNAUTHENTICATED",
      message: "Missing or invalid admin session.",
    });
  }

  const body = await readJsonBody(req);
  if (body === undefined) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "Request body is not valid JSON.",
    });
  }

  // Reuse the same shape the tester BFF uses — the union of "rating /
  // corrected_text / tag / note" plus a required turn_id is identical.
  // ``.strict()`` rejects an admin trying to inject `source` or
  // `reviewer_id` directly: those are server-injected only.
  const parsed = FeedbackRequest.safeParse(body);
  if (!parsed.success) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "FeedbackRequest failed validation.",
      details: { issues: formatZodIssues(parsed.error) },
    });
  }

  // Server-side injection — the browser CANNOT forge these because the
  // cookie subject came from a HMAC-verified shim and the source is
  // overridden here, not echoed from the body.
  const upstreamBody = {
    turn_id: parsed.data.turn_id,
    source: "admin" as const,
    reviewer_id: verified.sub,
    rating: parsed.data.rating ?? null,
    corrected_text: parsed.data.corrected_text ?? null,
    tag: parsed.data.tag ?? null,
    note: parsed.data.note ?? null,
  };

  const requestId = h.get("x-request-id") ?? "";
  let upstream: Response;
  try {
    upstream = await fetch(agentAdminUrl(), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(requestId ? { "X-Request-Id": requestId } : {}),
      },
      body: JSON.stringify(upstreamBody),
      signal: AbortSignal.timeout(5_000),
    });
  } catch (err) {
    log.error({ err, route: ROUTE }, "admin.feedback.upstream_fetch_failed");
    return apiError({
      code: "UPSTREAM_ERROR",
      message: "Agent admin port unreachable.",
    });
  }

  if (!upstream.ok) {
    let envelope: UpstreamErr = {};
    try {
      envelope = (await upstream.json()) as UpstreamErr;
    } catch {
      /* leave empty */
    }
    const code = envelope.error?.code ?? "upstream_error";
    const message =
      envelope.error?.message ??
      `Agent rejected admin feedback with ${upstream.status}.`;
    log.warn(
      {
        route: ROUTE,
        upstream_status: upstream.status,
        upstream_code: code,
      },
      "admin.feedback.upstream_rejected",
    );
    if (upstream.status === 404) {
      return apiError({
        code: "NOT_FOUND",
        message,
        details: { resource_id: parsed.data.turn_id },
      });
    }
    if (upstream.status >= 400 && upstream.status < 500) {
      return apiError({
        code: "VALIDATION_ERROR",
        message,
        status: upstream.status,
      });
    }
    return apiError({ code: "UPSTREAM_ERROR", message });
  }

  const payload = (await upstream.json()) as AdminFeedbackResponse;
  log.info(
    {
      route: ROUTE,
      actor: verified.sub,
      turn_id: payload.turn_id,
      rating: payload.rating,
      has_correction: payload.corrected_text !== null,
      tag: payload.tag,
    },
    "admin.feedback.upserted",
  );
  return apiOk(payload);
});

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only POST is supported on /api/v1/admin/feedback.",
    status: 405,
    headers: { Allow: "POST" },
  });
}

export const GET = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;
