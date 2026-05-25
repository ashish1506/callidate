// =============================================================================
// Callidate web — /api/v1/admin/conversations/[id] (Phase 6.3; BIBLE §D, §C.6,
// ADR-0010).
//
// Two verbs sit on this route:
//
//   * GET — server-side join of `conversations + turns + turn_feedback +
//     model_runs + events`, with fresh signed audio URLs proxied via the
//     agent admin port (BIBLE §C.4 — bucket is private, playback always
//     via short-lived URLs). One `audit_log(action='view_conversation')`
//     row lands per successful response.
//
//   * PATCH — forwards `{include_in_training, excluded_reason}` to the
//     agent admin port's matching PATCH route. The web BFF refuses
//     `include_in_training=false` with an empty `excluded_reason` *before*
//     hitting the network so a misuse never even reaches the agent (the
//     agent enforces the same rule too — defence in depth).
//
// Both verbs cookie-gate against the `callidate_admin` HMAC shim
// (ADR-0008). A missing / tampered cookie collapses to 401 with no leak
// about which leg failed.
//
// Method routing follows the same `methodNotAllowed` convention as the
// other /admin/* routes so a stray PUT lands on 405 with `Allow: GET, PATCH`.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { verifyAdminCookie } from "@/lib/auth";
import {
  ConversationNotFoundError,
  loadConversationDetail,
  UUID_REGEX,
  type ConversationDetail,
} from "@/lib/admin-conversation-detail";
import { apiError, apiOk } from "@/lib/errors";
import { withLogger, getRequestLogger } from "@/lib/logger";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/admin/conversations/[id]";

interface RouteContextLike {
  params: Promise<{ id: string }>;
}

// -----------------------------------------------------------------------------
// Helpers reused by GET + PATCH.
// -----------------------------------------------------------------------------

function agentAdminPatchUrl(conversationId: string): string {
  const base = (process.env.AGENT_HTTP_URL ?? "http://localhost:8080").replace(
    /\/+$/,
    "",
  );
  return `${base}/api/v1/admin/conversations/${conversationId}`;
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  try {
    return await req.json();
  } catch {
    return undefined;
  }
}

// -----------------------------------------------------------------------------
// GET — assemble the detail view.
// -----------------------------------------------------------------------------

export const GET = withLogger(
  async (req: NextRequest, ctx?: RouteContextLike) => {
    const log = getRequestLogger();
    const h = await headers();

    const verified = verifyAdminCookie(req);
    if (!verified) {
      return apiError({
        code: "UNAUTHENTICATED",
        message: "Missing or invalid admin session.",
      });
    }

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

    let detail: ConversationDetail;
    try {
      detail = await loadConversationDetail({
        conversationId: id,
        actor: verified.sub,
        requestId: h.get("x-request-id"),
      });
    } catch (err) {
      if (err instanceof ConversationNotFoundError) {
        return apiError({
          code: "NOT_FOUND",
          message: `conversation "${id}" not found`,
          details: { resource_id: id },
        });
      }
      log.error({ err, route: ROUTE, id }, "admin.conversation.detail_failed");
      return apiError({
        code: "INTERNAL_ERROR",
        message: "Could not load conversation detail.",
      });
    }

    log.info(
      {
        route: ROUTE,
        actor: verified.sub,
        conversation_id: id,
        turn_count: detail.turns.length,
        event_count: detail.events.length,
      },
      "admin.conversation.viewed",
    );
    return apiOk(detail);
  },
);

// -----------------------------------------------------------------------------
// PATCH — toggle include_in_training (forwards to agent admin port).
// -----------------------------------------------------------------------------

interface PatchEnvelopeOk {
  id: string;
  include_in_training: boolean;
  excluded_reason: string | null;
  updated_at: string;
}

interface PatchEnvelopeErr {
  error?: {
    code?: string;
    message?: string;
  };
}

interface PatchBody {
  include_in_training?: unknown;
  excluded_reason?: unknown;
}

function asPatchBody(value: unknown): PatchBody | null {
  if (typeof value !== "object" || value === null) return null;
  const record = value as Record<string, unknown>;
  return {
    include_in_training: record.include_in_training,
    excluded_reason: record.excluded_reason,
  };
}

export const PATCH = withLogger(
  async (req: NextRequest, ctx?: RouteContextLike) => {
    const log = getRequestLogger();
    const h = await headers();

    const verified = verifyAdminCookie(req);
    if (!verified) {
      return apiError({
        code: "UNAUTHENTICATED",
        message: "Missing or invalid admin session.",
      });
    }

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

    const raw = await readJsonBody(req);
    const body = asPatchBody(raw);
    if (body === null) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "Request body is not a JSON object.",
      });
    }
    if (typeof body.include_in_training !== "boolean") {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "include_in_training must be a boolean.",
        details: {
          issues: [
            {
              path: "include_in_training",
              message: "Expected boolean.",
            },
          ],
        },
      });
    }

    const reason =
      typeof body.excluded_reason === "string"
        ? body.excluded_reason.trim()
        : "";
    // Early refusal — mirrors the §D CHECK and the agent's enforcement.
    // Catching here saves a network round-trip and lets the BFF emit a
    // focused `field` hint without parsing the agent's envelope.
    if (body.include_in_training === false && reason.length === 0) {
      return apiError({
        code: "VALIDATION_ERROR",
        message:
          "excluded_reason is required when include_in_training is false.",
        details: {
          issues: [
            {
              path: "excluded_reason",
              message:
                "excluded_reason must be a non-empty string when turning off.",
            },
          ],
        },
      });
    }

    const upstreamBody: Record<string, unknown> = {
      include_in_training: body.include_in_training,
    };
    if (typeof body.excluded_reason === "string") {
      // Forward the raw value (with leading/trailing whitespace preserved
      // server-side — the agent will trim again) so the audit_log payload
      // matches what the reviewer typed.
      upstreamBody.excluded_reason = body.excluded_reason;
    }

    const requestId = h.get("x-request-id") ?? "";
    let upstream: Response;
    try {
      upstream = await fetch(agentAdminPatchUrl(id), {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          "X-Admin-Subject": verified.sub,
          ...(requestId ? { "X-Request-Id": requestId } : {}),
        },
        body: JSON.stringify(upstreamBody),
        signal: AbortSignal.timeout(5_000),
      });
    } catch (err) {
      log.error(
        { err, route: ROUTE, id },
        "admin.conversation.patch_upstream_failed",
      );
      return apiError({
        code: "UPSTREAM_ERROR",
        message: "Agent admin port unreachable.",
      });
    }

    if (!upstream.ok) {
      let envelope: PatchEnvelopeErr = {};
      try {
        envelope = (await upstream.json()) as PatchEnvelopeErr;
      } catch {
        /* leave empty */
      }
      const code = envelope.error?.code ?? "upstream_error";
      const message =
        envelope.error?.message ??
        `Agent rejected PATCH with ${upstream.status}.`;
      log.warn(
        {
          route: ROUTE,
          id,
          upstream_status: upstream.status,
          upstream_code: code,
        },
        "admin.conversation.patch_upstream_rejected",
      );
      if (upstream.status === 404) {
        return apiError({
          code: "NOT_FOUND",
          message,
          details: { resource_id: id },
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

    const payload = (await upstream.json()) as PatchEnvelopeOk;
    log.info(
      {
        route: ROUTE,
        id,
        actor: verified.sub,
        new_value: payload.include_in_training,
      },
      "admin.conversation.patched",
    );
    return apiOk(payload);
  },
);

// -----------------------------------------------------------------------------
// Method gating.
// -----------------------------------------------------------------------------

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message:
      "Only GET and PATCH are supported on /api/v1/admin/conversations/[id].",
    status: 405,
    headers: { Allow: "GET, PATCH" },
  });
}

export const POST = methodNotAllowed;
export const PUT = methodNotAllowed;
export const DELETE = methodNotAllowed;
