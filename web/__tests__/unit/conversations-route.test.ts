// =============================================================================
// Vitest — `app/api/v1/conversations/[id]/route.ts` (Phase 5.8).
//
// What we pin here:
//   * `:id` must be a UUID — anything else returns VALIDATION_ERROR.
//   * Empty / non-JSON / unknown-key bodies return VALIDATION_ERROR.
//   * A missing row returns NOT_FOUND.
//   * A full triple body (modal flow) reaches `updateConversation` with the
//     right shape; a `{ ended_at }` body (beacon flow) does too.
//   * Non-PATCH verbs return 405 with `Allow: PATCH`.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

// Stub next/headers so apiError/apiOk can resolve a request id without the
// App Router runtime (mirrors __tests__/unit/feedback-route.test.ts).
vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-conversations-1234" }),
}));

// Stub the DB layer — we don't want the route to instantiate a `pg.Pool`
// against a real Postgres in a unit test. `updateConversation` is the only
// thing the route touches.
const updateConversationMock = vi.fn();
vi.mock("@/lib/db", () => ({
  updateConversation: (input: unknown) => updateConversationMock(input),
}));

const CONV_ID = "00000000-0000-4000-8000-000000000abc";

interface OkRow {
  id: string;
  ended_at: string | null;
  overall_rating: number | null;
  notes: string | null;
  updated_at: string;
}

interface ErrEnv {
  error: {
    code: string;
    message: string;
    request_id: string;
    details?: { issues?: Array<{ path: string; message: string }> };
  };
}

function patchReq(id: string, body: unknown): {
  req: NextRequest;
  ctx: { params: Promise<{ id: string }> };
} {
  const req = new Request(`http://localhost:3000/api/v1/conversations/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: typeof body === "string" ? body : JSON.stringify(body),
  }) as unknown as NextRequest;
  return { req, ctx: { params: Promise.resolve({ id }) } };
}

beforeEach(() => {
  updateConversationMock.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("PATCH /api/v1/conversations/[id] — id validation", () => {
  it("rejects a non-UUID id", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq("not-a-uuid", { overall_rating: 3 });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(updateConversationMock).not.toHaveBeenCalled();
  });
});

describe("PATCH /api/v1/conversations/[id] — body validation", () => {
  it("rejects a body that is not valid JSON", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, "not-json");
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(400);
    expect(updateConversationMock).not.toHaveBeenCalled();
  });

  it("rejects an empty body (no fields)", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, {});
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(updateConversationMock).not.toHaveBeenCalled();
  });

  it("rejects unknown keys (.strict())", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, {
      overall_rating: 3,
      extra_field: "boom",
    });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(400);
    expect(updateConversationMock).not.toHaveBeenCalled();
  });

  it("rejects overall_rating outside 1..5", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    {
      const { req, ctx } = patchReq(CONV_ID, { overall_rating: 0 });
      const res = await PATCH(req, ctx);
      expect(res.status).toBe(400);
    }
    {
      const { req, ctx } = patchReq(CONV_ID, { overall_rating: 6 });
      const res = await PATCH(req, ctx);
      expect(res.status).toBe(400);
    }
    expect(updateConversationMock).not.toHaveBeenCalled();
  });

  it("rejects a malformed ended_at (not ISO 8601)", async () => {
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, { ended_at: "yesterday" });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(400);
    expect(updateConversationMock).not.toHaveBeenCalled();
  });
});

describe("PATCH /api/v1/conversations/[id] — modal flow (full triple)", () => {
  it("accepts {ended_at, overall_rating, notes} and updates the row", async () => {
    const okRow: OkRow = {
      id: CONV_ID,
      ended_at: "2026-05-22T10:00:00Z",
      overall_rating: 4,
      notes: "great pace",
      updated_at: "2026-05-22T10:00:01Z",
    };
    updateConversationMock.mockResolvedValueOnce(okRow);

    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, {
      ended_at: "2026-05-22T10:00:00Z",
      overall_rating: 4,
      notes: "great pace",
    });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(200);
    expect(updateConversationMock).toHaveBeenCalledTimes(1);
    expect(updateConversationMock.mock.calls[0][0]).toEqual({
      id: CONV_ID,
      endedAt: "2026-05-22T10:00:00Z",
      overallRating: 4,
      notes: "great pace",
    });
    const body = (await res.json()) as OkRow;
    expect(body.overall_rating).toBe(4);
  });
});

describe("PATCH /api/v1/conversations/[id] — beacon flow (ended_at only)", () => {
  it("accepts {ended_at} alone and updates the row", async () => {
    updateConversationMock.mockResolvedValueOnce({
      id: CONV_ID,
      ended_at: "2026-05-22T10:00:00Z",
      overall_rating: null,
      notes: null,
      updated_at: "2026-05-22T10:00:01Z",
    } satisfies OkRow);

    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, {
      ended_at: "2026-05-22T10:00:00Z",
    });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(200);
    expect(updateConversationMock).toHaveBeenCalledTimes(1);
    expect(updateConversationMock.mock.calls[0][0]).toEqual({
      id: CONV_ID,
      endedAt: "2026-05-22T10:00:00Z",
      overallRating: undefined,
      notes: undefined,
    });
  });
});

describe("PATCH /api/v1/conversations/[id] — missing row", () => {
  it("returns 404 NOT_FOUND when updateConversation resolves null", async () => {
    updateConversationMock.mockResolvedValueOnce(null);
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, { overall_rating: 3 });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(404);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("NOT_FOUND");
  });
});

describe("PATCH /api/v1/conversations/[id] — DB failure", () => {
  it("maps a thrown error to INTERNAL_ERROR", async () => {
    updateConversationMock.mockRejectedValueOnce(new Error("pg down"));
    const { PATCH } = await import("@/app/api/v1/conversations/[id]/route");
    const { req, ctx } = patchReq(CONV_ID, { overall_rating: 5 });
    const res = await PATCH(req, ctx);
    expect(res.status).toBe(500);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("INTERNAL_ERROR");
  });
});

describe("PATCH /api/v1/conversations/[id] — method gating", () => {
  it("returns 405 with Allow: PATCH on GET", async () => {
    const { GET } = await import("@/app/api/v1/conversations/[id]/route");
    const res = await GET();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("PATCH");
  });

  it("returns 405 with Allow: PATCH on POST", async () => {
    const { POST } = await import("@/app/api/v1/conversations/[id]/route");
    const res = await POST();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("PATCH");
  });
});
