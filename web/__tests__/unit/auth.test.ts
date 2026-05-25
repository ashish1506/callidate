// @vitest-environment node
// =============================================================================
// Vitest — `web/lib/auth.ts` (Phase 6.1 / ADR-0008).
//
// Pinned to the `node` environment because the module imports from
// `node:crypto` and is otherwise server-only.
//
// What we cover:
//   * sign/verify round-trip (constant-time HMAC over `{sub, exp}`).
//   * Tamper detection — signature change, payload change, missing dot.
//   * Expiry — `exp` in the past returns null.
//   * Missing / empty cookie returns null without throwing.
//   * `verifyAdminCookie` resolves cookies from both NextRequest-shape
//     objects (synthetic `cookies.get`) and plain `Request` headers.
//   * `isAdminSharedPasswordCorrect` constant-time compare, including the
//     length-mismatch dummy path.
//   * `getSessionSecret` throws lazily (not at import) when the env var is
//     unset or too short.
//   * `adminCookieAttributes.secure` flips with CALLIDATE_ENV.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { NextRequest } from "next/server";

const SECRET = "test-session-secret-bytes-32-or-more-please";
const PASSWORD = "hunter2-the-classic";

beforeEach(() => {
  process.env.ADMIN_SESSION_SECRET = SECRET;
  process.env.ADMIN_SHARED_PASSWORD = PASSWORD;
  delete process.env.CALLIDATE_ENV;
});

afterEach(() => {
  delete process.env.ADMIN_SESSION_SECRET;
  delete process.env.ADMIN_SHARED_PASSWORD;
  delete process.env.CALLIDATE_ENV;
});

describe("signAdminCookie + verifyAdminCookieValue", () => {
  it("round-trips a freshly minted cookie back to its subject", async () => {
    const { signAdminCookie, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );
    const signed = signAdminCookie();
    expect(signed.value).toMatch(/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
    expect(signed.maxAge).toBeGreaterThan(0);

    const verified = verifyAdminCookieValue(signed.value);
    expect(verified).toEqual({ sub: "admin" });
  });

  it("honours a custom `sub` and TTL", async () => {
    const { signAdminCookie, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );
    const signed = signAdminCookie({ sub: "reviewer:1", ttlSeconds: 60 });
    expect(signed.maxAge).toBe(60);
    expect(verifyAdminCookieValue(signed.value)).toEqual({ sub: "reviewer:1" });
  });

  it("rejects an expired cookie", async () => {
    const { signAdminCookie, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );
    // Sign with TTL=60 anchored at t=1000; verify at t=2000 (long after exp).
    const signed = signAdminCookie({
      ttlSeconds: 60,
      nowSecondsOverride: 1000,
    });
    const verified = verifyAdminCookieValue(signed.value, {
      nowSecondsOverride: 2000,
    });
    expect(verified).toBeNull();
  });

  it("rejects a tampered signature", async () => {
    const { signAdminCookie, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );
    const signed = signAdminCookie();
    // Flip one byte in the signature segment. The result is still
    // base64url-shaped, so it gets through `b64urlDecode`, but the HMAC
    // compare must reject it.
    const [payload, sig] = signed.value.split(".");
    const flipped = sig[0] === "A" ? `B${sig.slice(1)}` : `A${sig.slice(1)}`;
    expect(verifyAdminCookieValue(`${payload}.${flipped}`)).toBeNull();
  });

  it("rejects a tampered payload (sig no longer matches)", async () => {
    const { signAdminCookie, verifyAdminCookieValue } = await import(
      "@/lib/auth"
    );
    const signed = signAdminCookie();
    const [, sig] = signed.value.split(".");
    // Forge a payload claiming the sub is "root" with a far-future exp;
    // the HMAC over this new payload won't match the original signature.
    const evilPayload = Buffer.from(
      JSON.stringify({ sub: "root", exp: 9999999999 }),
      "utf8",
    ).toString("base64url");
    expect(verifyAdminCookieValue(`${evilPayload}.${sig}`)).toBeNull();
  });

  it("rejects malformed shapes (missing dot, empty halves, bad base64)", async () => {
    const { verifyAdminCookieValue } = await import("@/lib/auth");
    expect(verifyAdminCookieValue("nodothere")).toBeNull();
    expect(verifyAdminCookieValue(".sigonly")).toBeNull();
    expect(verifyAdminCookieValue("payloadonly.")).toBeNull();
    expect(verifyAdminCookieValue("bad/base64!.sig")).toBeNull();
    expect(verifyAdminCookieValue("ok.notbase64$")).toBeNull();
  });

  it("returns null for null, undefined, or empty input without throwing", async () => {
    const { verifyAdminCookieValue } = await import("@/lib/auth");
    expect(verifyAdminCookieValue(null)).toBeNull();
    expect(verifyAdminCookieValue(undefined)).toBeNull();
    expect(verifyAdminCookieValue("")).toBeNull();
  });

  it("rejects a syntactically valid signature over a non-JSON payload", async () => {
    // Forge a cookie where the payload base64url decodes to "not-json" and
    // the signature is the genuine HMAC over that payload. The MAC verifies
    // but the JSON parse step must fail without throwing.
    const { verifyAdminCookieValue } = await import("@/lib/auth");
    const { createHmac } = await import("node:crypto");
    const payloadB64 = Buffer.from("not-json", "utf8").toString("base64url");
    const sigB64 = createHmac("sha256", SECRET)
      .update(payloadB64)
      .digest("base64url");
    expect(verifyAdminCookieValue(`${payloadB64}.${sigB64}`)).toBeNull();
  });
});

describe("verifyAdminCookie (request adapter)", () => {
  it("reads the cookie from a NextRequest-shape `cookies.get`", async () => {
    const { ADMIN_COOKIE_NAME, signAdminCookie, verifyAdminCookie } =
      await import("@/lib/auth");
    const signed = signAdminCookie();
    const fakeNextRequest = {
      cookies: {
        get(name: string) {
          return name === ADMIN_COOKIE_NAME ? { value: signed.value } : undefined;
        },
      },
      headers: new Headers(),
    } as unknown as NextRequest;
    expect(verifyAdminCookie(fakeNextRequest)).toEqual({ sub: "admin" });
  });

  it("falls back to the Cookie header when `cookies` is absent (plain Request)", async () => {
    const { ADMIN_COOKIE_NAME, signAdminCookie, verifyAdminCookie } =
      await import("@/lib/auth");
    const signed = signAdminCookie();
    const req = new Request("http://localhost/admin", {
      headers: {
        Cookie: `other=value; ${ADMIN_COOKIE_NAME}=${signed.value}; trailing=junk`,
      },
    });
    expect(verifyAdminCookie(req)).toEqual({ sub: "admin" });
  });

  it("returns null when the request carries no cookie", async () => {
    const { verifyAdminCookie } = await import("@/lib/auth");
    const req = new Request("http://localhost/admin");
    expect(verifyAdminCookie(req)).toBeNull();
  });
});

describe("isAdminSharedPasswordCorrect", () => {
  it("returns true for the exact password", async () => {
    const { isAdminSharedPasswordCorrect } = await import("@/lib/auth");
    expect(isAdminSharedPasswordCorrect(PASSWORD)).toBe(true);
  });

  it("returns false for the wrong password (same length)", async () => {
    const { isAdminSharedPasswordCorrect } = await import("@/lib/auth");
    const sameLength = "X".repeat(PASSWORD.length);
    expect(isAdminSharedPasswordCorrect(sameLength)).toBe(false);
  });

  it("returns false for the wrong password (different length)", async () => {
    const { isAdminSharedPasswordCorrect } = await import("@/lib/auth");
    expect(isAdminSharedPasswordCorrect("short")).toBe(false);
    expect(isAdminSharedPasswordCorrect(`${PASSWORD}-extra`)).toBe(false);
  });

  it("returns false when ADMIN_SHARED_PASSWORD is unset (no throw)", async () => {
    delete process.env.ADMIN_SHARED_PASSWORD;
    const { isAdminSharedPasswordCorrect } = await import("@/lib/auth");
    expect(isAdminSharedPasswordCorrect("anything")).toBe(false);
  });

  it("returns false when ADMIN_SHARED_PASSWORD is empty (no throw)", async () => {
    process.env.ADMIN_SHARED_PASSWORD = "";
    const { isAdminSharedPasswordCorrect } = await import("@/lib/auth");
    expect(isAdminSharedPasswordCorrect("anything")).toBe(false);
  });
});

describe("session secret guardrails", () => {
  it("throws on sign when ADMIN_SESSION_SECRET is missing", async () => {
    delete process.env.ADMIN_SESSION_SECRET;
    const { signAdminCookie } = await import("@/lib/auth");
    expect(() => signAdminCookie()).toThrow(/ADMIN_SESSION_SECRET/);
  });

  it("throws on sign when ADMIN_SESSION_SECRET is too short (< 16)", async () => {
    process.env.ADMIN_SESSION_SECRET = "tooshort";
    const { signAdminCookie } = await import("@/lib/auth");
    expect(() => signAdminCookie()).toThrow(/ADMIN_SESSION_SECRET/);
  });

  it("verifyAdminCookieValue returns null (no throw) when the secret is missing", async () => {
    delete process.env.ADMIN_SESSION_SECRET;
    const { verifyAdminCookieValue } = await import("@/lib/auth");
    // Even a syntactically valid-looking cookie should fail closed when the
    // server can't compute the expected HMAC.
    expect(verifyAdminCookieValue("aaa.bbb")).toBeNull();
  });
});

describe("adminCookieAttributes", () => {
  it("sets secure=false in dev", async () => {
    const { adminCookieAttributes } = await import("@/lib/auth");
    const attrs = adminCookieAttributes(300);
    expect(attrs).toMatchObject({
      httpOnly: true,
      sameSite: "lax",
      secure: false,
      path: "/",
      maxAge: 300,
    });
  });

  it("sets secure=true when CALLIDATE_ENV=prod", async () => {
    process.env.CALLIDATE_ENV = "prod";
    const { adminCookieAttributes } = await import("@/lib/auth");
    expect(adminCookieAttributes(300).secure).toBe(true);
  });
});
