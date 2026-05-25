// @vitest-environment node
// =============================================================================
// Vitest — `app/api/v1/admin/turns/[id]/route.ts` (Phase 6.3).
//
// Same auth + forwarding pattern as the conversation PATCH route. We pin:
//   * Cookie gate
//   * UUID guard
//   * Body validation (include must be boolean; OFF requires reason)
//   * Forwarding to the agent admin port with X-Admin-Subject
//   * 404 / 4xx / 5xx / network failure error mapping
//   * Method gating
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

const SECRET = "test-session-secret-bytes-32-or-more-please";
const TURN_ID = "00000000-0000-4000-8000-000000000456";

vi.mock("next/headers", () => ({
  headers: async () => new Headers({ "x-request-id": "test-req-turn-patch" }),
}));

interface ErrEnv {
  error: { code: string; message: string; request_id: string };
}

function patchReq(url: string, body: unknown, cookieValue?: string): NextRequest {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (cookieValue !== undefined) headers.cookie = `callidate_admin=${cookieValue}`;
  return new Request(url, {
    method: "PATCH",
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

describe("PATCH /api/v1/admin/turns/[id] — auth + validation", () => {
  it("returns 401 when the cookie is missing", async () => {
    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/turns/${TURN_ID}`,
        { include_in_training: true },
      ),
      { params: Promise.resolve({ id: TURN_ID }) },
    );
    expect(res.status).toBe(401);
  });

  it("rejects non-UUID id", async () => {
    const cookie = await freshSignedCookie();
    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        "http://localhost:3000/api/v1/admin/turns/abc",
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: "abc" }) },
    );
    expect(res.status).toBe(400);
  });

  it("rejects include=false without a reason", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/turns/${TURN_ID}`,
        { include_in_training: false },
        cookie,
      ),
      { params: Promise.resolve({ id: TURN_ID }) },
    );
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("PATCH /api/v1/admin/turns/[id] — forwarding", () => {
  it("forwards the include flag + reason and the cookie subject header", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            id: TURN_ID,
            conversation_id: "00000000-0000-4000-8000-aaaaaaaaaaaa",
            turn_index: 3,
            include_in_training: false,
            updated_at: "2026-05-22T10:00:00.000Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/turns/${TURN_ID}`,
        { include_in_training: false, excluded_reason: "tone" },
        cookie,
      ),
      { params: Promise.resolve({ id: TURN_ID }) },
    );
    expect(res.status).toBe(200);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const call = fetchSpy.mock.calls[0] as unknown as [string, RequestInit];
    expect(call[0]).toContain(`/api/v1/admin/turns/${TURN_ID}`);
    const headers = (call[1].headers ?? {}) as Record<string, string>;
    expect(headers["X-Admin-Subject"]).toBe("admin");
    const body = JSON.parse(call[1].body as string);
    expect(body.include_in_training).toBe(false);
    expect(body.excluded_reason).toBe("tone");
  });
});

describe("PATCH /api/v1/admin/turns/[id] — upstream error mapping", () => {
  it("maps upstream 404 → NOT_FOUND", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: { code: "not_found", message: "missing", request_id: "r" },
            }),
            { status: 404 },
          ),
      ),
    );
    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/turns/${TURN_ID}`,
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: TURN_ID }) },
    );
    expect(res.status).toBe(404);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("NOT_FOUND");
  });

  it("maps fetch throw → UPSTREAM_ERROR", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("ECONNREFUSED");
      }),
    );
    const { PATCH } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/turns/${TURN_ID}`,
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: TURN_ID }) },
    );
    expect(res.status).toBe(502);
  });
});

describe("/api/v1/admin/turns/[id] — method gating", () => {
  it("returns 405 with Allow on GET", async () => {
    const { GET } = await import("@/app/api/v1/admin/turns/[id]/route");
    const res = await GET();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("PATCH");
  });
});
