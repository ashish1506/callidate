// =============================================================================
// Callidate web — admin HMAC cookie shim (Phase 6.1, BIBLE §C.4, ADR-0008).
//
// The brief calls this a SHIM — Phase 8.3 swaps the whole module out for OIDC
// per ADR-0008. Until then `/admin` is gated by:
//
//   1. A single shared password (`ADMIN_SHARED_PASSWORD`) compared with
//      timingSafeEqual in `isAdminSharedPasswordCorrect`. The login route
//      sets a signed cookie on success.
//   2. A signed cookie (`callidate_admin`) whose payload `{sub, exp}` is
//      authenticated with HMAC-SHA256 over a *separate* secret
//      (`ADMIN_SESSION_SECRET`). Rotating the user-visible password does
//      not invalidate active sessions, and a leaked session cookie does
//      not leak the password.
//
// Cookie wire shape (compact two-segment, NOT JWT — we don't need alg
// agility and JWT's `alg:none` footgun is exactly what a shared-secret
// shim should avoid):
//
//   <base64url(JSON({sub, exp}))> "." <base64url(HMAC-SHA256(payloadB64))>
//
// `exp` is unix epoch seconds. We re-verify on every request (no client-side
// trust); the cookie's own `Max-Age` is set to the same TTL so the browser
// drops it once it stops being useful.
//
// All comparisons are constant-time via `crypto.timingSafeEqual`.
// =============================================================================

import { createHmac, timingSafeEqual } from "node:crypto";
import type { NextRequest } from "next/server";

export const ADMIN_COOKIE_NAME = "callidate_admin";

// 8 hours — a working session for the admin curating turns. Long enough that
// a reviewer doesn't get bounced mid-task; short enough that a forgotten
// laptop expires its own cookie before the day is out.
export const ADMIN_COOKIE_TTL_SECONDS = 60 * 60 * 8;

const MIN_SESSION_SECRET_BYTES = 16;

function isProd(): boolean {
  return (
    (process.env.CALLIDATE_ENV ?? "") === "prod" ||
    process.env.NODE_ENV === "production"
  );
}

function getSessionSecret(): string {
  const secret = process.env.ADMIN_SESSION_SECRET;
  if (!secret || secret.length < MIN_SESSION_SECRET_BYTES) {
    // Deferred throw — module import stays safe in tests / SSG. Only
    // sign/verify calls hit this path, and any handler that hits it will
    // surface a 500 (matching the §C.2 envelope from the caller's catch).
    throw new Error(
      `ADMIN_SESSION_SECRET must be set to ≥ ${MIN_SESSION_SECRET_BYTES} chars (generate with \`openssl rand -hex 32\`).`,
    );
  }
  return secret;
}

interface AdminCookiePayload {
  sub: string;
  exp: number;
}

function b64urlEncode(buf: Buffer): string {
  return buf.toString("base64url");
}

function b64urlDecode(input: string): Buffer | null {
  // base64url is a strict subset; reject anything else so a malformed cookie
  // can't slip through Buffer's lenient parser.
  if (!/^[A-Za-z0-9_-]+$/.test(input)) return null;
  try {
    return Buffer.from(input, "base64url");
  } catch {
    return null;
  }
}

function hmacSha256(payloadB64: string, secret: string): Buffer {
  return createHmac("sha256", secret).update(payloadB64).digest();
}

function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

export interface SignedAdminCookie {
  /** Cookie value (`payload.sig`). */
  value: string;
  /** Max-Age in seconds — feed straight into `cookies().set(...)`. */
  maxAge: number;
}

export interface SignAdminCookieOptions {
  /** Subject identifier; defaults to `"admin"`. */
  sub?: string;
  /** Override TTL in seconds; defaults to `ADMIN_COOKIE_TTL_SECONDS`. */
  ttlSeconds?: number;
  /** Override the clock — test-only seam. */
  nowSecondsOverride?: number;
}

export function signAdminCookie(
  options: SignAdminCookieOptions = {},
): SignedAdminCookie {
  const sub = options.sub ?? "admin";
  const ttl = options.ttlSeconds ?? ADMIN_COOKIE_TTL_SECONDS;
  const now = options.nowSecondsOverride ?? nowSeconds();
  const payload: AdminCookiePayload = { sub, exp: now + ttl };
  const payloadB64 = b64urlEncode(Buffer.from(JSON.stringify(payload), "utf8"));
  const sigB64 = b64urlEncode(hmacSha256(payloadB64, getSessionSecret()));
  return { value: `${payloadB64}.${sigB64}`, maxAge: ttl };
}

export interface VerifyAdminCookieOptions {
  /** Override the clock — test-only seam. */
  nowSecondsOverride?: number;
}

/**
 * Verify a raw cookie value (the string the browser stores). Returns the
 * decoded subject on success, `null` on any failure — bad shape, tampered
 * signature, malformed payload, or expired `exp`. Constant-time over the
 * signature byte length.
 *
 * This is the primitive used by both `verifyAdminCookie` (route handlers)
 * and the `/admin` layout (which reads cookies via `next/headers`).
 */
export function verifyAdminCookieValue(
  rawCookie: string | null | undefined,
  options: VerifyAdminCookieOptions = {},
): { sub: string } | null {
  if (!rawCookie) return null;
  const dot = rawCookie.indexOf(".");
  if (dot <= 0 || dot === rawCookie.length - 1) return null;
  const payloadB64 = rawCookie.slice(0, dot);
  const sigB64 = rawCookie.slice(dot + 1);

  const providedSig = b64urlDecode(sigB64);
  if (!providedSig) return null;

  let expectedSig: Buffer;
  try {
    expectedSig = hmacSha256(payloadB64, getSessionSecret());
  } catch {
    return null;
  }
  if (providedSig.length !== expectedSig.length) return null;
  if (!timingSafeEqual(providedSig, expectedSig)) return null;

  const payloadBytes = b64urlDecode(payloadB64);
  if (!payloadBytes) return null;
  let payload: unknown;
  try {
    payload = JSON.parse(payloadBytes.toString("utf8"));
  } catch {
    return null;
  }
  if (typeof payload !== "object" || payload === null) return null;
  const { sub, exp } = payload as Partial<AdminCookiePayload>;
  if (typeof sub !== "string" || sub.length === 0) return null;
  if (typeof exp !== "number" || !Number.isFinite(exp)) return null;

  const now = options.nowSecondsOverride ?? nowSeconds();
  if (exp <= now) return null;

  return { sub };
}

/**
 * Verify the `callidate_admin` cookie carried by a request. Looks the cookie
 * up via `NextRequest.cookies` when available, otherwise parses the raw
 * `Cookie` header so the helper also works against the standard `Request`
 * shape (handy in tests).
 */
export function verifyAdminCookie(
  request: NextRequest | Request,
  options: VerifyAdminCookieOptions = {},
): { sub: string } | null {
  const cookieValue = readCookieFromRequest(request);
  return verifyAdminCookieValue(cookieValue, options);
}

function readCookieFromRequest(
  request: NextRequest | Request,
): string | undefined {
  const nextCookies = (request as Partial<NextRequest>).cookies;
  if (nextCookies && typeof nextCookies.get === "function") {
    return nextCookies.get(ADMIN_COOKIE_NAME)?.value;
  }
  return parseCookieHeader(request.headers.get("cookie"), ADMIN_COOKIE_NAME);
}

function parseCookieHeader(
  header: string | null,
  name: string,
): string | undefined {
  if (!header) return undefined;
  for (const segment of header.split(";")) {
    const eq = segment.indexOf("=");
    if (eq < 0) continue;
    if (segment.slice(0, eq).trim() !== name) continue;
    const value = segment.slice(eq + 1).trim();
    try {
      return decodeURIComponent(value);
    } catch {
      return value;
    }
  }
  return undefined;
}

/**
 * Constant-time compare between a submitted password and the env-configured
 * shared password. Returns `false` (and never throws) when the env var is
 * unset or empty so the route shows a generic 401 rather than a 500.
 *
 * The compare is wrapped in two timingSafeEqual calls — one over the actual
 * pair when lengths match, and a dummy compare over equal-length zero
 * buffers when they don't — so the timing of a wrong-length attempt stays
 * indistinguishable from the wrong-value path.
 */
export function isAdminSharedPasswordCorrect(submitted: string): boolean {
  const expected = process.env.ADMIN_SHARED_PASSWORD;
  if (!expected || expected.length === 0) {
    // Touch the constant-time primitive on a dummy compare so a missing-env
    // production misconfig doesn't leak via timing.
    const z = Buffer.alloc(32);
    timingSafeEqual(z, z);
    return false;
  }
  const a = Buffer.from(submitted, "utf8");
  const b = Buffer.from(expected, "utf8");
  if (a.length !== b.length) {
    const padded = Buffer.alloc(Math.max(a.length, b.length, 1));
    timingSafeEqual(padded, padded);
    return false;
  }
  return timingSafeEqual(a, b);
}

export interface AdminCookieAttributes {
  httpOnly: true;
  sameSite: "lax";
  secure: boolean;
  path: "/";
  maxAge: number;
}

/**
 * Cookie attributes for the `Set-Cookie` response on /api/v1/admin/login.
 * `secure` is on only in prod — dev runs over http://localhost so a `Secure`
 * cookie would be dropped by the browser. `sameSite=lax` lets a top-level
 * navigation carry the cookie while blocking cross-site iframes.
 */
export function adminCookieAttributes(maxAge: number): AdminCookieAttributes {
  return {
    httpOnly: true,
    sameSite: "lax",
    secure: isProd(),
    path: "/",
    maxAge,
  };
}

/** Attributes for clearing the cookie (e.g., on logout). */
export function adminCookieClearAttributes(): AdminCookieAttributes {
  return adminCookieAttributes(0);
}
