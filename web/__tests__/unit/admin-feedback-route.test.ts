// @vitest-environment node
// =============================================================================
// Vitest — `app/api/v1/admin/feedback/route.ts` (Phase 6.3).
//
// Pinned to node — same constraint as the other admin routes. Scope:
//   * Cookie gate
//   * Body validation (FeedbackRequest .strict() + the at-least-one refine)
//   * Server-side source + reviewer_id injection (browser CANNOT forge)
//   * Upstream error mapping (4xx → VALIDATION_ERROR, 5xx → UPSTREAM_ERROR,
//     fetch throw → UPSTREAM_ERROR)
//   * Method gating
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

const SECRET = "test-session-secret-bytes-32-or-more-please";
const TURN_ID = "00000000-0000-4000-8000-000000000789";

vi.mock("next/headers", () => ({
  headers: async () => new Headers({ "x-request-id": "test-req-admin-fb" }),
}));

interface ErrEnv {
  error: { code: string; message: string; request_id: string };
}

function postReq(body: unknown, cookieValue?: string): NextRequest {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (cookieValue !== undefined) headers.cookie = `callidate_admin=${cookieValue}`;
  return new Request("http://localhost:3000/api/v1/admin/feedback", {
    method: "POST",
    headers,
    body: typeof body === "string" ? body : JSON.stringify(body),
  }) as unknown as NextRequest;
}

async function freshSignedCookie(): Promise<string> {
  const { signAdminCookie } = await import("@/lib/auth");
  return signAdminCookie().value;
}

beforeEach(() => {
  process.env.ADMIN_SESSION_SECRET = SECRET;
});

afterEach(() => {
  delete process.env.ADMIN_SESSION_SECRET;
  vi.unstubAllGlobals();
});

describe("POST /api/v1/admin/feedback — auth", () => {
  it("returns 401 when the cookie is missing", async () => {
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(postReq({ turn_id: TURN_ID, rating: -1 }));
    expect(res.status).toBe(401);
  });
});

describe("POST /api/v1/admin/feedback — validation", () => {
  it("rejects a body with an extra `source` key (Zod .strict())", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(
      postReq(
        { turn_id: TURN_ID, rating: -1, source: "tester" },
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects an empty payload", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(postReq({ turn_id: TURN_ID }, cookie));
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("POST /api/v1/admin/feedback — source injection", () => {
  it("injects source='admin' + reviewer_id from cookie, never trusting the body", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            id: "row-1",
            turn_id: TURN_ID,
            source: "admin",
            reviewer_id: "admin",
            rating: -1,
            corrected_text: "better",
            tag: "factual",
            note: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(
      postReq(
        {
          turn_id: TURN_ID,
          rating: -1,
          corrected_text: "better",
          tag: "factual",
        },
        cookie,
      ),
    );
    expect(res.status).toBe(200);

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const call = fetchSpy.mock.calls[0] as unknown as [string, RequestInit];
    expect(call[0]).toContain("/api/v1/admin/feedback");
    const sent = JSON.parse(call[1].body as string);
    // The BFF MUST inject these — they cannot come from the browser.
    expect(sent.source).toBe("admin");
    expect(sent.reviewer_id).toBe("admin");
    expect(sent.turn_id).toBe(TURN_ID);
    expect(sent.rating).toBe(-1);
    expect(sent.corrected_text).toBe("better");
    expect(sent.tag).toBe("factual");
  });
});

describe("POST /api/v1/admin/feedback — upstream error mapping", () => {
  it("maps upstream 4xx → VALIDATION_ERROR with the agent message", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: {
                code: "validation_error",
                message: "tag must be in the §D enum",
                request_id: "r",
              },
            }),
            { status: 400 },
          ),
      ),
    );
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(
      postReq({ turn_id: TURN_ID, rating: 1, tag: "good" }, cookie),
    );
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
  });

  it("maps upstream 5xx → UPSTREAM_ERROR", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: { code: "internal_error", message: "x", request_id: "r" },
            }),
            { status: 500 },
          ),
      ),
    );
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(postReq({ turn_id: TURN_ID, rating: 1 }, cookie));
    expect(res.status).toBe(502);
  });

  it("maps fetch throw → UPSTREAM_ERROR", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("ECONNREFUSED");
      }),
    );
    const { POST } = await import("@/app/api/v1/admin/feedback/route");
    const res = await POST(postReq({ turn_id: TURN_ID, rating: -1 }, cookie));
    expect(res.status).toBe(502);
  });
});

describe("/api/v1/admin/feedback — method gating", () => {
  it("returns 405 with Allow: POST on GET", async () => {
    const { GET } = await import("@/app/api/v1/admin/feedback/route");
    const res = await GET();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("POST");
  });
});
