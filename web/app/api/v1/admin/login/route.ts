// =============================================================================
// Callidate web — POST /api/v1/admin/login (Phase 6.1; BIBLE §C.4, ADR-0008).
//
// The HMAC shim that gates `/admin`. Flow:
//
//   1. Browser POSTs `{password}` — Zod `.strict()` rejects extra fields.
//   2. `isAdminSharedPasswordCorrect` does a constant-time compare against
//      `ADMIN_SHARED_PASSWORD`. Wrong password → 401 UNAUTHENTICATED with
//      the §C.2 envelope and **no Set-Cookie header**.
//   3. Right password → mint a signed `callidate_admin` cookie via
//      `signAdminCookie` (HMAC-SHA256 over `ADMIN_SESSION_SECRET`) and set
//      it with HttpOnly + SameSite=Lax + Secure-in-prod.
//
// This is the ONLY `/api/v1/admin/*` route that does NOT require an existing
// cookie — it's where the cookie is minted. Phase 6.2+ admin routes call
// `verifyAdminCookie(request)` first and return UNAUTHENTICATED if missing.
//
// Rate limit. `enforceRateLimit` keys on (route, IP) — there's no
// `tester_name` here, just a password being brute-forced. The bucket is
// process-local; Phase 8.2 swaps in Redis for multi-instance dedupe.
//
// `password` is in the §C.1 logger redaction list, so even if the request
// body lands in a log line by accident it's stamped `[redacted]`.
// =============================================================================

import { cookies, headers } from "next/headers";
import type { NextRequest } from "next/server";

import {
  ADMIN_COOKIE_NAME,
  adminCookieAttributes,
  isAdminSharedPasswordCorrect,
  signAdminCookie,
} from "@/lib/auth";
import { apiError, apiOk } from "@/lib/errors";
import { withLogger, getRequestLogger } from "@/lib/logger";
import { enforceRateLimit } from "@/lib/ratelimit";
import { AdminLoginRequest, formatZodIssues } from "@/lib/validators";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const ROUTE = "/api/v1/admin/login";

function clientIp(h: Headers): string {
  // Same precedence as the other §C.9 routes — XFF first (Caddy in prod),
  // x-real-ip second, sentinel last so the rate-limit key is always
  // defined.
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

interface LoginResponse {
  ok: true;
  sub: "admin";
}

export const POST = withLogger(async (req: NextRequest) => {
  const log = getRequestLogger();
  const h = await headers();
  const ip = clientIp(h);

  // Rate limit BEFORE parsing so a flood of garbage JSON can't bypass the
  // budget. RATE_LIMIT_ENABLED=false in dev (default) keeps this a no-op.
  const rl = enforceRateLimit({ key: `${ROUTE}:${ip}` });
  if (!rl.allowed) {
    return apiError({
      code: "RATE_LIMITED",
      message: "Too many login attempts; slow down.",
      details: { retry_after_s: rl.retryAfterSeconds },
      headers: { "Retry-After": String(rl.retryAfterSeconds) },
    });
  }

  const body = await readJsonBody(req);
  if (body === undefined) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "Request body is not valid JSON.",
    });
  }
  const parsed = AdminLoginRequest.safeParse(body);
  if (!parsed.success) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "AdminLoginRequest failed validation.",
      details: { issues: formatZodIssues(parsed.error) },
    });
  }

  if (!isAdminSharedPasswordCorrect(parsed.data.password)) {
    // Generic message — never reveal whether the env var is set or whether
    // the password is "close". `ip` is logged so prod operators can spot a
    // brute-force pattern even with the shim in place.
    log.warn({ route: ROUTE, ip }, "admin.login.failed");
    return apiError({
      code: "UNAUTHENTICATED",
      message: "Invalid password.",
    });
  }

  let signed;
  try {
    signed = signAdminCookie({ sub: "admin" });
  } catch (err) {
    // ADMIN_SESSION_SECRET missing or too short — operator error, not a
    // request-shape problem. Surface as 500 so it doesn't masquerade as a
    // 401 (which would loop the login form).
    log.error({ err, route: ROUTE }, "admin.cookie.sign_failed");
    return apiError({
      code: "INTERNAL_ERROR",
      message: "Could not issue admin session cookie.",
    });
  }

  const store = await cookies();
  store.set(ADMIN_COOKIE_NAME, signed.value, adminCookieAttributes(signed.maxAge));

  log.info({ route: ROUTE, sub: "admin", ttl_s: signed.maxAge }, "admin.login.success");
  const response: LoginResponse = { ok: true, sub: "admin" };
  return apiOk(response);
});

async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only POST is supported on /api/v1/admin/login.",
    status: 405,
    headers: { Allow: "POST" },
  });
}

export const GET = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;
