// =============================================================================
// Callidate web — POST /api/v1/feedback (BIBLE §D.5; PROMPTS Phase 5.7).
//
// Tester feedback BFF. The browser POSTs `{turn_id, rating?, corrected_text?,
// tag?, note?}`; this handler injects `source='tester'` server-side and
// forwards to the agent admin port (`POST /api/v1/admin/feedback`). The
// browser cannot reach the admin port directly (it sits on the agent's
// internal :8080 — BIBLE §B.1) and the agent rejects any payload that tries
// to claim `source='admin'` without a `reviewer_id` (the §D CHECK + the
// agent's 400 envelope, see `agent/app/api/admin_feedback.py::_validate`).
//
// Idempotency. Re-rating the same turn UPSERTs onto the §D partial unique
// index `uq_feedback_turn_source`, so a network retry that lands twice
// produces one row regardless. We don't honour `Idempotency-Key` here —
// the upsert itself is idempotent on `(turn_id, source)`.
//
// Rate limit. The §C.4 budget covers `/api/v1/feedback` at 10 rps / burst
// 30 per (IP, tester_name). We have no tester_name in the body (only the
// turn id), so the bucket key fingerprints `route + ip + turn_id` — a
// noisy tester hammering one turn gets rate-limited; two testers rating
// different turns share no bucket.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { withLogger, getRequestLogger } from "@/lib/logger";
import { FeedbackRequest, formatZodIssues } from "@/lib/validators";
import { apiError, apiOk } from "@/lib/errors";
import { enforceRateLimit } from "@/lib/ratelimit";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/feedback";

// Default `http://agent:8080` matches the docker-compose service name on
// the callidate network (BIBLE §B.1). The web container talks to the agent
// inside the network; dev `pnpm dev` on the host Mac uses `localhost:8080`
// because the agent admin port maps out of the compose network.
function agentAdminUrl(): string {
  const base = (process.env.AGENT_HTTP_URL ?? "http://localhost:8080").replace(
    /\/+$/,
    "",
  );
  return `${base}/api/v1/admin/feedback`;
}

function clientIp(h: Headers): string {
  // Mirror of /api/v1/token: x-forwarded-for first (Caddy in prod), x-real-ip
  // second, then a stable sentinel so the rate-limit key is always defined.
  const fwd = h.get("x-forwarded-for");
  if (fwd) return fwd.split(",")[0].trim();
  const real = h.get("x-real-ip");
  if (real) return real.trim();
  return "0.0.0.0";
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  try {
    return await req.json();
  } catch {
    return undefined;
  }
}

interface FeedbackResponse {
  id: string;
  turn_id: string;
  source: "tester" | "admin";
  rating: number | null;
  corrected_text: string | null;
  tag: string | null;
  note: string | null;
}

interface UpstreamErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
  };
}

export const POST = withLogger(async (req: NextRequest) => {
  const log = getRequestLogger();
  const h = await headers();

  const body = await readJsonBody(req);
  if (body === undefined) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "Request body is not valid JSON.",
    });
  }

  const parsed = FeedbackRequest.safeParse(body);
  if (!parsed.success) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "FeedbackRequest failed validation.",
      details: { issues: formatZodIssues(parsed.error) },
    });
  }

  // Rate limit — no-op unless RATE_LIMIT_ENABLED=true.
  const rl = enforceRateLimit({
    key: `${ROUTE}:${clientIp(h)}:${parsed.data.turn_id}`,
  });
  if (!rl.allowed) {
    return apiError({
      code: "RATE_LIMITED",
      message: "Too many feedback submissions; slow down.",
      details: { retry_after_s: rl.retryAfterSeconds },
      headers: { "Retry-After": String(rl.retryAfterSeconds) },
    });
  }

  // Source is injected here — the browser cannot forge it. Any `source` the
  // body might have carried was already rejected by Zod `.strict()` above.
  const upstreamBody = {
    turn_id: parsed.data.turn_id,
    source: "tester" as const,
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
        // Propagate the correlation id so the agent log line stitches into
        // the same trace as this BFF call.
        ...(requestId ? { "X-Request-Id": requestId } : {}),
      },
      body: JSON.stringify(upstreamBody),
      // BFF→agent calls inside the compose network must not loop on a
      // hanging upstream; the per-call socket budget belongs to the
      // turn-budget conversation but Phase 5.7 just keeps it bounded so
      // a wedged agent doesn't hold the browser tab open.
      signal: AbortSignal.timeout(5_000),
    });
  } catch (err) {
    log.error({ err, route: ROUTE }, "feedback.upstream.fetch_failed");
    return apiError({
      code: "UPSTREAM_ERROR",
      message: "Agent admin port unreachable.",
    });
  }

  if (!upstream.ok) {
    // The agent already shipped a §C.2 envelope. We map its code onto our
    // own union: a 4xx came from a request shape the agent rejected (most
    // likely an enum value), so the user gets a VALIDATION_ERROR; a 5xx
    // is an upstream blast.
    let upstreamEnvelope: UpstreamErrorEnvelope = {};
    try {
      upstreamEnvelope = (await upstream.json()) as UpstreamErrorEnvelope;
    } catch {
      // Non-JSON upstream → leave envelope empty; we still surface the status.
    }
    const upstreamCode = upstreamEnvelope.error?.code ?? "upstream_error";
    const upstreamMessage =
      upstreamEnvelope.error?.message ??
      `Agent rejected feedback with ${upstream.status}.`;

    log.warn(
      {
        route: ROUTE,
        upstream_status: upstream.status,
        upstream_code: upstreamCode,
      },
      "feedback.upstream.rejected",
    );

    if (upstream.status >= 400 && upstream.status < 500) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: upstreamMessage,
        status: upstream.status,
      });
    }
    return apiError({
      code: "UPSTREAM_ERROR",
      message: upstreamMessage,
    });
  }

  const upstreamPayload = (await upstream.json()) as FeedbackResponse;
  log.info(
    {
      route: ROUTE,
      turn_id: upstreamPayload.turn_id,
      source: upstreamPayload.source,
      has_correction: upstreamPayload.corrected_text !== null,
      rating: upstreamPayload.rating,
    },
    "feedback.upserted",
  );
  return apiOk(upstreamPayload);
});

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only POST is supported on /api/v1/feedback.",
    status: 405,
    headers: { Allow: "POST" },
  });
}

export const GET = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;
