// =============================================================================
// Vitest — `app/api/v1/feedback/route.ts` (Phase 5.7).
//
// What we pin here:
//   * The browser cannot forge `source` — even if the body carries one, the
//     Zod `.strict()` rejects the payload (extra key) AND the BFF always
//     injects `source='tester'` on the upstream fetch.
//   * Validation errors come back as the ADR-0003 envelope with `code:
//     VALIDATION_ERROR`.
//   * Upstream 4xx maps to the BFF's `VALIDATION_ERROR` (mirror of the
//     agent's typed 400); upstream 5xx maps to `UPSTREAM_ERROR`.
//   * Network failure (fetch throws) maps to `UPSTREAM_ERROR`.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

// Stub next/headers so apiError can resolve a request id without the App
// Router runtime.
vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-feedback-1234" }),
}));

const TURN_ID = "00000000-0000-4000-8000-000000000123";

interface ErrEnv {
  error: {
    code: string;
    message: string;
    request_id: string;
    details?: { issues?: Array<{ path: string; message: string }> };
  };
}

// The route handler is typed against `NextRequest`. At runtime the proxy
// stamps a `NextRequest` on the way in, but the Next.js team explicitly
// supports passing the raw `Request` (it's a structural superset of the
// surface a handler actually reads). The cast is the standard shape used
// in their own route-handler test fixtures.
function jsonReq(body: unknown): NextRequest {
  return new Request("http://localhost:3000/api/v1/feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: typeof body === "string" ? body : JSON.stringify(body),
  }) as unknown as NextRequest;
}

beforeEach(() => {
  vi.unstubAllGlobals();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("POST /api/v1/feedback — validation", () => {
  it("rejects a body with an extra `source` key (zod .strict())", async () => {
    // Fetch must not be called when the schema rejects the body.
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID, rating: -1, source: "admin" }));
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects a body that is not valid JSON", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq("not json"));
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects an empty body (rating/correction/tag all missing)", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID }));
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects an out-of-range rating", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID, rating: 2 }));
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects an unknown tag", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(
      jsonReq({ turn_id: TURN_ID, rating: -1, tag: "not_a_real_tag" }),
    );
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("POST /api/v1/feedback — server-side source injection", () => {
  it("forwards source='tester' upstream and returns the upserted row", async () => {
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            id: "row-1",
            turn_id: TURN_ID,
            source: "tester",
            reviewer_id: null,
            rating: -1,
            corrected_text: "fixed",
            tag: null,
            note: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(
      jsonReq({ turn_id: TURN_ID, rating: -1, corrected_text: "fixed" }),
    );
    expect(res.status).toBe(200);

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const call = fetchSpy.mock.calls[0] as unknown as [string, RequestInit];
    const forwarded = JSON.parse(call[1].body as string);
    // The browser's body had no `source`. The BFF must inject it.
    expect(forwarded.source).toBe("tester");
    expect(forwarded.turn_id).toBe(TURN_ID);
    expect(forwarded.rating).toBe(-1);
    expect(forwarded.corrected_text).toBe("fixed");
    // No reviewer_id field for tester source.
    expect(forwarded.reviewer_id).toBeUndefined();
  });
});

describe("POST /api/v1/feedback — upstream error mapping", () => {
  it("maps an upstream 400 to VALIDATION_ERROR with the agent message", async () => {
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "validation_error",
              message: "tag must be in the §D enum",
              request_id: "agent-req-1",
            },
          }),
          { status: 400, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID, rating: 1 }));
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(env.error.message).toContain("§D enum");
  });

  it("maps an upstream 5xx to UPSTREAM_ERROR", async () => {
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "internal_error",
              message: "boom",
              request_id: "agent-req-2",
            },
          }),
          { status: 500, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID, rating: 1 }));
    expect(res.status).toBe(502);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("UPSTREAM_ERROR");
  });

  it("maps a network failure (fetch throws) to UPSTREAM_ERROR", async () => {
    const fetchSpy = vi.fn(async () => {
      throw new TypeError("ECONNREFUSED");
    });
    vi.stubGlobal("fetch", fetchSpy);

    const { POST } = await import("@/app/api/v1/feedback/route");
    const res = await POST(jsonReq({ turn_id: TURN_ID, rating: -1 }));
    expect(res.status).toBe(502);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("UPSTREAM_ERROR");
  });
});

describe("POST /api/v1/feedback — method gating", () => {
  it("returns 405 with Allow: POST on GET", async () => {
    const { GET } = await import("@/app/api/v1/feedback/route");
    const res = await GET();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("POST");
  });
});
