// =============================================================================
// Callidate web — Proxy (BIBLE §C.4 + §C.5).
//
// Next.js 16 renamed the `middleware.ts` file convention to `proxy.ts`
// (v16.0.0). BIBLE §C.4 was authored against the older name; the wiring
// landing here is the same primitive.
//
// Responsibilities:
//   * Security headers (CSP, X-Content-Type-Options, Referrer-Policy,
//     Permissions-Policy, X-Frame-Options) on every response.
//   * HSTS — production profile only.
//   * CORS allowlist — dev hardcoded to http://localhost:3000; prod is
//     env-driven via CORS_ALLOWED_ORIGINS (CSV).
//   * Correlation: read `x-request-id`, mint a UUIDv4 if missing, echo on
//     the response, and re-stamp it on the request headers passed to
//     downstream route handlers so they read the same id via
//     `headers()` from `next/headers`.
//
// Out of scope (Phase 8.2): rate limiting; tightening CSP by dropping
// `'unsafe-inline'` from `script-src`.
// =============================================================================

import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

const REQUEST_ID_HEADER = "x-request-id";

// BIBLE §C.3 — CALLIDATE_ENV is the source of truth; NODE_ENV is the
// Next.js fallback so `next build` / `next start` still pick the prod
// profile when a deploy forgets to export CALLIDATE_ENV.
const CALLIDATE_ENV = process.env.CALLIDATE_ENV ?? "";
const IS_PROD =
  CALLIDATE_ENV === "prod" || process.env.NODE_ENV === "production";

// BIBLE §C.4 dev CSP. `script-src 'unsafe-inline'` is intentionally permissive
// for dev; Phase 8 tightens it. `'unsafe-eval'` is added only in non-prod
// because React's dev runtime uses eval() to reconstruct server-side error
// stacks in the browser (Next 16 docs: app/guides/content-security-policy).
// Neither React nor Next.js use eval() in production.
const SCRIPT_SRC = IS_PROD
  ? "script-src 'self' 'unsafe-inline'"
  : "script-src 'self' 'unsafe-inline' 'unsafe-eval'";

const CSP = [
  "default-src 'self'",
  "connect-src 'self' ws://localhost:7880 http://localhost:7880 https://api.sarvam.ai",
  "media-src 'self' blob: minio:",
  SCRIPT_SRC,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join("; ");

// `microphone=(self)` per BIBLE §C.4 — the mic is the whole product. Camera +
// geolocation are explicitly denied so a future bug can't quietly start
// asking for them.
const PERMISSIONS_POLICY = "microphone=(self), camera=(), geolocation=()";

const DEV_CORS_ORIGINS = ["http://localhost:3000"];
const PROD_CORS_ORIGINS = (process.env.CORS_ALLOWED_ORIGINS ?? "")
  .split(",")
  .map((origin) => origin.trim())
  .filter(Boolean);

function allowedOrigins(): readonly string[] {
  return IS_PROD ? PROD_CORS_ORIGINS : DEV_CORS_ORIGINS;
}

function applySecurityHeaders(headers: Headers): void {
  headers.set("Content-Security-Policy", CSP);
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  headers.set("Permissions-Policy", PERMISSIONS_POLICY);
  headers.set("X-Frame-Options", "DENY");
  if (IS_PROD) {
    // 2y + subdomains + preload — only safe once TLS is fronted by Caddy
    // (BIBLE §B.2). Never enable in dev where http://localhost would break.
    headers.set(
      "Strict-Transport-Security",
      "max-age=63072000; includeSubDomains; preload",
    );
  }
}

function applyCorsHeaders(headers: Headers, origin: string | null): void {
  if (!origin) return;
  if (!allowedOrigins().includes(origin)) return;
  headers.set("Access-Control-Allow-Origin", origin);
  headers.append("Vary", "Origin");
  headers.set(
    "Access-Control-Allow-Methods",
    "GET, POST, PUT, PATCH, DELETE, OPTIONS",
  );
  headers.set(
    "Access-Control-Allow-Headers",
    "Content-Type, Authorization, X-Request-Id, Idempotency-Key",
  );
  headers.set("Access-Control-Max-Age", "600");
}

export function proxy(request: NextRequest): NextResponse {
  const requestId =
    request.headers.get(REQUEST_ID_HEADER) ?? crypto.randomUUID();
  const origin = request.headers.get("origin");

  // CORS preflight short-circuit. Returning early skips the route render
  // entirely, which is exactly what browsers expect for OPTIONS.
  if (request.method === "OPTIONS") {
    const preflight = new NextResponse(null, { status: 204 });
    applySecurityHeaders(preflight.headers);
    applyCorsHeaders(preflight.headers, origin);
    preflight.headers.set(REQUEST_ID_HEADER, requestId);
    return preflight;
  }

  // Per Next.js 16 docs: cloning the incoming headers and passing them via
  // `NextResponse.next({ request: { headers } })` is how proxy → route
  // handler header propagation works. Downstream code reads the bound id
  // via `headers()` from `next/headers`.
  const requestHeaders = new Headers(request.headers);
  requestHeaders.set(REQUEST_ID_HEADER, requestId);

  // Stamp the current pathname so server components (notably the /admin
  // layout's auth gate) can branch on it. Next.js does NOT expose pathname
  // to layouts/pages directly — `headers()` is the supported channel for
  // proxy → server-component metadata. Trailing slash is preserved.
  requestHeaders.set("x-pathname", request.nextUrl.pathname);

  const response = NextResponse.next({
    request: { headers: requestHeaders },
  });

  applySecurityHeaders(response.headers);
  applyCorsHeaders(response.headers, origin);
  response.headers.set(REQUEST_ID_HEADER, requestId);

  return response;
}

// Run on every path; skip Next internals + favicon so static asset latency
// doesn't pay the proxy cost on every chunk. /api/* is *not* excluded
// because BFF routes need CSP + CORS + the same request_id.
export const config = {
  matcher: [
    "/((?!_next/static|_next/image|favicon.ico|sitemap.xml|robots.txt).*)",
  ],
};
