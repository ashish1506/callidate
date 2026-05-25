// =============================================================================
// Callidate web — GET /api/v1/admin/conversations (Phase 6.2; BIBLE §C.9, §D).
//
// Lists conversations for the admin review UI with cursor pagination and the
// §C.9 filter set (scenario, rating floor, has-corrections, tester name, time
// window). Cookie-gated against the `callidate_admin` HMAC shim (ADR-0008);
// requests without a verifiable cookie return 401 UNAUTHENTICATED with no
// hint about the failure mode (matches the /admin/login behaviour so an
// attacker cannot probe which leg failed).
//
// Audit. Each successful read inserts one `audit_log` row with
// `action='list_conversations'`, the cookie subject as `actor`, and the
// filter set as JSONB metadata — so the §C.6 PII trail captures the *shape*
// of every admin read. The insert lives inside `listAdminConversations` so
// the route handler can't accidentally skip it.
//
// Errors. A malformed cursor surfaces from the helper as `InvalidCursorError`
// and is mapped to VALIDATION_ERROR; anything else thrown is INTERNAL_ERROR.
// The §C.2 error envelope and `X-Request-Id` echo are handled by
// `apiError` / `apiOk` so this handler stays focused on policy.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { verifyAdminCookie } from "@/lib/auth";
import {
  InvalidCursorError,
  listAdminConversations,
  type AdminConversationsList,
} from "@/lib/admin-conversations";
import { apiError, apiOk } from "@/lib/errors";
import { getRequestLogger, withLogger } from "@/lib/logger";
import { ListConversationsQuery, formatZodIssues } from "@/lib/validators";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/admin/conversations";

// Build a parseable object from the request's query string. Empty values are
// stripped so `?scenario_id=` is treated as "field absent" rather than
// "field present with empty string" (which Zod would reject as too short).
// Multi-valued params take the first occurrence — none of the §C.9 filters
// here are repeatable, so duplicates from a buggy client collapse cleanly.
function queryFromUrl(url: URL): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of url.searchParams) {
    if (value === "" || key in out) continue;
    out[key] = value;
  }
  return out;
}

export const GET = withLogger(async (req: NextRequest) => {
  const log = getRequestLogger();
  const h = await headers();

  // Cookie gate — mirrors the /admin layout's behaviour for the API surface.
  // Verified BEFORE query parsing so the §C.6 audit trail never records a
  // would-be-anonymous read attempt as a real one.
  const verified = verifyAdminCookie(req);
  if (!verified) {
    log.warn({ route: ROUTE }, "admin.conversations.unauthenticated");
    return apiError({
      code: "UNAUTHENTICATED",
      message: "Missing or invalid admin session.",
    });
  }

  const url = new URL(req.url);
  const queryObject = queryFromUrl(url);
  const parsed = ListConversationsQuery.safeParse(queryObject);
  if (!parsed.success) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "ListConversationsQuery failed validation.",
      details: { issues: formatZodIssues(parsed.error) },
    });
  }

  const requestId = h.get("x-request-id");
  let result: AdminConversationsList;
  try {
    result = await listAdminConversations({
      filters: parsed.data,
      actor: verified.sub,
      requestId,
    });
  } catch (err) {
    if (err instanceof InvalidCursorError) {
      return apiError({
        code: "VALIDATION_ERROR",
        message: "cursor is malformed",
        details: { issues: [{ path: "cursor", message: err.message }] },
      });
    }
    log.error({ err, route: ROUTE }, "admin.conversations.list_failed");
    return apiError({
      code: "INTERNAL_ERROR",
      message: "Could not list conversations.",
    });
  }

  log.info(
    {
      route: ROUTE,
      actor: verified.sub,
      returned: result.items.length,
      has_next_cursor: result.next_cursor !== null,
      filter_keys: Object.keys(queryObject).filter((k) => k !== "cursor"),
    },
    "admin.conversations.listed",
  );

  return apiOk(result);
});

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only GET is supported on /api/v1/admin/conversations.",
    status: 405,
    headers: { Allow: "GET" },
  });
}

export const POST = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;
