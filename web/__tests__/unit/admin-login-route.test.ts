// @vitest-environment node
// =============================================================================
// Vitest — `app/api/v1/admin/login/route.ts` (Phase 6.1).
//
// What we pin here:
//   * Wrong password → 401 UNAUTHENTICATED + no Set-Cookie.
//   * Correct password → 200 + Set-Cookie via the mocked `cookies()` store.
//     The cookie value the route stores must round-trip through
//     `verifyAdminCookieValue` to confirm it's a real signed cookie.
//   * Validation: empty body, non-JSON body, extra fields all 400.
//   * Method gating: GET/PUT/PATCH/DELETE return 405 with `Allow: POST`.
//   * Rate limit: respects the §C.4 budget when RATE_LIMIT_ENABLED=true.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

const SECRET = "test-session-secret-bytes-32-or-more-please";
const PASSWORD = "hunter2-the-classic";

// `cookies().set` is what the route handler calls on success. We capture
// every set so each `it` can assert on the most recent call.
const cookieSetSpy = vi.fn();

vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-admin-login-1234" }),
  cookies: async () => ({
    set: cookieSetSpy,
    get: vi.fn(),
    delete: vi.fn(),
  }),
}));

function jsonReq(body: unknown): NextRequest {
  return new Request("http://localhost:3000/api/v1/admin/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: typeof body === "string" ? body : JSON.stringify(body),
  }) as unknown as NextRequest;
}

interface ErrEnv {
  error: {
    code: string;
    message: string;
    request_id: string;
    details?: { issues?: Array<{ path: string; message: string }> };
  };
}

beforeEach(async () => {
  process.env.ADMIN_SESSION_SECRET = SECRET;
  process.env.ADMIN_SHARED_PASSWORD = PASSWORD;
  delete process.env.RATE_LIMIT_ENABLED;
  delete process.env.RATE_LIMIT_BURST;
  delete process.env.RATE_LIMIT_SUSTAINED;
  cookieSetSpy.mockReset();
  // Reset rate-limit state — the bucket is module-scoped, so two tests
  // sharing a process see the same buckets.
  const { __resetRateLimitForTests } = await import("@/lib/ratelimit");
  __resetRateLimitForTests();
});

afterEach(() => {
  delete process.env.ADMIN_SESSION_SECRET;
  delete process.env.ADMIN_SHARED_PASSWORD;
});

describe("POST /api/v1/admin/login — validation", () => {
  it("rejects a body that is not valid JSON", async () => {
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const res = await POST(jsonReq("not json"));
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(cookieSetSpy).not.toHaveBeenCalled();
  });

  it("rejects an empty body (zod required)", async () => {
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const res = await POST(jsonReq({}));
    expect(res.status).toBe(400);
    expect(cookieSetSpy).not.toHaveBeenCalled();
  });

  it("rejects a body with extra fields (zod .strict())", async () => {
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const res = await POST(jsonReq({ password: PASSWORD, sub: "root" }));
    expect(res.status).toBe(400);
    expect(cookieSetSpy).not.toHaveBeenCalled();
  });
});

describe("POST /api/v1/admin/login — authentication", () => {
  it("returns 401 UNAUTHENTICATED with no Set-Cookie on wrong password", async () => {
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const res = await POST(jsonReq({ password: "wrong-password" }));
    expect(res.status).toBe(401);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("UNAUTHENTICATED");
    expect(cookieSetSpy).not.toHaveBeenCalled();
  });

  it("returns 200 + a verifiable signed cookie on correct password", async () => {
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const { ADMIN_COOKIE_NAME, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );

    const res = await POST(jsonReq({ password: PASSWORD }));
    expect(res.status).toBe(200);
    const body = (await res.json()) as { ok: boolean; sub: string };
    expect(body).toEqual({ ok: true, sub: "admin" });

    expect(cookieSetSpy).toHaveBeenCalledTimes(1);
    const [name, value, options] = cookieSetSpy.mock.calls[0] as [
      string,
      string,
      { httpOnly: boolean; sameSite: string; secure: boolean; path: string; maxAge: number },
    ];
    expect(name).toBe(ADMIN_COOKIE_NAME);
    expect(options.httpOnly).toBe(true);
    expect(options.sameSite).toBe("lax");
    expect(options.secure).toBe(false); // dev defaults
    expect(options.path).toBe("/");
    expect(options.maxAge).toBeGreaterThan(0);

    // The cookie value the route stored must verify under the same
    // secret — proving the route really signed it, not just hardcoded a
    // sentinel.
    expect(verifyAdminCookieValue(value)).toEqual({ sub: "admin" });
  });

  it("returns 500 when ADMIN_SESSION_SECRET is misconfigured", async () => {
    delete process.env.ADMIN_SESSION_SECRET;
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const res = await POST(jsonReq({ password: PASSWORD }));
    expect(res.status).toBe(500);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("INTERNAL_ERROR");
    expect(cookieSetSpy).not.toHaveBeenCalled();
  });
});

describe("POST /api/v1/admin/login — method gating", () => {
  it("returns 405 with Allow: POST on GET", async () => {
    const { GET } = await import("@/app/api/v1/admin/login/route");
    const res = await GET();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("POST");
  });

  it("returns 405 with Allow: POST on PUT", async () => {
    const { PUT } = await import("@/app/api/v1/admin/login/route");
    const res = await PUT();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("POST");
  });
});

describe("POST /api/v1/admin/login — rate limit", () => {
  it("returns 429 RATE_LIMITED after the bucket drains", async () => {
    process.env.RATE_LIMIT_ENABLED = "true";
    process.env.RATE_LIMIT_BURST = "2";
    process.env.RATE_LIMIT_SUSTAINED = "1";
    // Re-import so the ratelimit module re-reads the env. The login route
    // imports ratelimit at load time, so this also yields a fresh route.
    vi.resetModules();
    const { POST } = await import("@/app/api/v1/admin/login/route");
    const { __resetRateLimitForTests } = await import("@/lib/ratelimit");
    __resetRateLimitForTests();

    // Burn the burst with wrong-password attempts so we don't try to set
    // a cookie. The rate-limit check runs BEFORE password verify.
    const r1 = await POST(jsonReq({ password: "bad-1" }));
    const r2 = await POST(jsonReq({ password: "bad-2" }));
    expect([r1.status, r2.status]).toEqual([401, 401]);
    const r3 = await POST(jsonReq({ password: "bad-3" }));
    expect(r3.status).toBe(429);
    const env = (await r3.json()) as ErrEnv;
    expect(env.error.code).toBe("RATE_LIMITED");
    expect(r3.headers.get("Retry-After")).toBeTruthy();
  });
});
