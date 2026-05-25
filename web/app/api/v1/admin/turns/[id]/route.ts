// =============================================================================
// Callidate web — PATCH /api/v1/admin/turns/[id] (Phase 6.3; ADR-0010).
//
// Forwards the `{include_in_training, excluded_reason}` toggle to the agent
// admin port (`PATCH /api/v1/admin/turns/{id}`). The agent owns the actual
// UPDATE + audit_log write; this BFF's job is:
//
//   1. Verify the HMAC cookie (Phase 6.1).
//   2. Validate the body shape so a misuse never reaches the network. The
//      agent enforces the same rules — defence in depth.
//   3. Forward with the cookie subject as `X-Admin-Subject` so the audit
//      row records the right actor.
//   4. Translate the agent's typed envelope to the web's union (404 ↔
//      NOT_FOUND, 4xx ↔ VALIDATION_ERROR, 5xx ↔ UPSTREAM_ERROR).
//
// We do NOT touch the DB directly here — the agent route is the single
// source of truth for the audit_log + the include flag, matching the
// "agent owns curation writes" decision in ADR-0010.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { verifyAdminCookie } from "@/lib/auth";
import { UUID_REGEX } from "@/lib/admin-conversation-detail";
import { apiError, apiOk } from "@/lib/errors";
import { withLogger, getRequestLogger } from "@/lib/logger";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/admin/turns/[id]";

interface RouteContextLike {
  params: Promise<{ id: string }>;
}

interface PatchBody {
  include_in_training?: unknown;
  excluded_reason?: unknown;
}

interface UpstreamOk {
  id: string;
  conversation_id: string;
  turn_index: number;
  include_in_training: boolean;
  updated_at: string;
}

interface UpstreamErr {
  error?: { code?: string; message?: string };
}

function agentAdminPatchUrl(turnId: string): string {
  const base = (process.env.AGENT_HTTP_URL ?? "http://localhost:8080").replace(
    /\/+$/,
    "",
  );
  return `${base}/api/v1/admin/turns/${turnId}`;
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  try {
    return await req.json();
  } catch {
    return undefined;
  }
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
        message: "Turn id must be a UUID.",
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
            { path: "include_in_training", message: "Expected boolean." },
          ],
        },
      });
    }

    const reason =
      typeof body.excluded_reason === "string"
        ? body.excluded_reason.trim()
        : "";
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
        "admin.turn.patch_upstream_failed",
      );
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
        `Agent rejected PATCH with ${upstream.status}.`;
      log.warn(
        {
          route: ROUTE,
          id,
          upstream_status: upstream.status,
          upstream_code: code,
        },
        "admin.turn.patch_upstream_rejected",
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

    const payload = (await upstream.json()) as UpstreamOk;
    log.info(
      {
        route: ROUTE,
        id,
        actor: verified.sub,
        new_value: payload.include_in_training,
      },
      "admin.turn.patched",
    );
    return apiOk(payload);
  },
);

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only PATCH is supported on /api/v1/admin/turns/[id].",
    status: 405,
    headers: { Allow: "PATCH" },
  });
}

export const GET = methodNotAllowed;
export const POST = methodNotAllowed;
export const PUT = methodNotAllowed;
export const DELETE = methodNotAllowed;
