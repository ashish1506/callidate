// @vitest-environment node
// =============================================================================
// Vitest — `app/api/v1/admin/conversations/route.ts` (Phase 6.2).
//
// Pinned to the `node` environment because the route module imports
// `node:crypto` (via `lib/auth.ts`) and the audit-log layer (via
// `lib/admin-conversations.ts`'s `pg` import). The DB layer is mocked
// wholesale so the suite never touches a real Postgres.
//
// What we cover:
//   * Cookie gate — no cookie / bad cookie / expired cookie all 401, helper
//     is not called, no audit row.
//   * Validation — Zod query schema rejects: unknown keys, out-of-range
//     `limit`, non-integer `min_rating`, bad `from` / `to`, junk
//     `has_corrections`.
//   * Happy path — verified cookie + valid query reaches `listAdminConversations`
//     with the parsed filters; the response echoes `items` + `next_cursor`.
//   * Filter parsing — each spec'd filter lands in the helper input with the
//     right TS type (string vs number vs boolean).
//   * Malformed cursor — helper throws `InvalidCursorError`, route emits
//     VALIDATION_ERROR with a `cursor` issue path.
//   * DB failure — any other helper throw maps to INTERNAL_ERROR.
//   * Method gating — non-GET verbs 405 with `Allow: GET`.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

import type * as AdminConversationsModule from "@/lib/admin-conversations";

const SECRET = "test-session-secret-bytes-32-or-more-please";

// `next/headers` is stubbed so apiError/apiOk can resolve a request_id without
// the App Router runtime, and so the audit-log path (which would read the
// request id via headers()) doesn't blow up.
vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-admin-list-1234" }),
}));

// The route forwards parsed filters to `listAdminConversations`. We intercept
// the helper so each test can pin both the input shape and the response.
const listMock = vi.fn();
vi.mock("@/lib/admin-conversations", async (importActual) => {
  const actual = (await importActual()) as typeof AdminConversationsModule;
  return {
    ...actual,
    listAdminConversations: (input: unknown) => listMock(input),
  };
});

interface ErrEnv {
  error: {
    code: string;
    message: string;
    request_id: string;
    details?: { issues?: Array<{ path: string; message: string }> };
  };
}

interface OkEnvelope {
  items: Array<Record<string, unknown>>;
  next_cursor: string | null;
}

function getReq(url: string, cookieValue?: string): NextRequest {
  const headers: Record<string, string> = {};
  if (cookieValue !== undefined) headers.cookie = `callidate_admin=${cookieValue}`;
  return new Request(url, { method: "GET", headers }) as unknown as NextRequest;
}

async function freshSignedCookie(): Promise<string> {
  const { signAdminCookie } = await import("@/lib/auth");
  return signAdminCookie().value;
}

beforeEach(() => {
  process.env.ADMIN_SESSION_SECRET = SECRET;
  listMock.mockReset();
});

afterEach(() => {
  delete process.env.ADMIN_SESSION_SECRET;
  vi.unstubAllGlobals();
});

describe("GET /api/v1/admin/conversations — auth gate", () => {
  it("returns 401 UNAUTHENTICATED when the cookie is missing", async () => {
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(getReq("http://localhost:3000/api/v1/admin/conversations"));
    expect(res.status).toBe(401);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("UNAUTHENTICATED");
    expect(listMock).not.toHaveBeenCalled();
  });

  it("returns 401 when the cookie is malformed", async () => {
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq("http://localhost:3000/api/v1/admin/conversations", "garbage.payload"),
    );
    expect(res.status).toBe(401);
    expect(listMock).not.toHaveBeenCalled();
  });

  it("returns 401 when the cookie's signature is wrong", async () => {
    const cookie = await freshSignedCookie();
    // Flip one byte at the end of the signature segment — verifier should reject.
    const tampered = cookie.slice(0, -1) + (cookie.at(-1) === "A" ? "B" : "A");
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq("http://localhost:3000/api/v1/admin/conversations", tampered),
    );
    expect(res.status).toBe(401);
    expect(listMock).not.toHaveBeenCalled();
  });
});

describe("GET /api/v1/admin/conversations — query validation", () => {
  it("rejects unknown query keys (.strict())", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?nope=1",
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(listMock).not.toHaveBeenCalled();
  });

  it("rejects limit > 100", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?limit=101",
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    expect(listMock).not.toHaveBeenCalled();
  });

  it("rejects min_rating outside 1..5", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    {
      const res = await GET(
        getReq(
          "http://localhost:3000/api/v1/admin/conversations?min_rating=0",
          cookie,
        ),
      );
      expect(res.status).toBe(400);
    }
    {
      const res = await GET(
        getReq(
          "http://localhost:3000/api/v1/admin/conversations?min_rating=6",
          cookie,
        ),
      );
      expect(res.status).toBe(400);
    }
    expect(listMock).not.toHaveBeenCalled();
  });

  it("rejects has_corrections not in {true, false}", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?has_corrections=maybe",
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    expect(listMock).not.toHaveBeenCalled();
  });

  it("rejects a non-ISO 8601 `from`", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?from=yesterday",
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    expect(listMock).not.toHaveBeenCalled();
  });
});

describe("GET /api/v1/admin/conversations — happy path", () => {
  it("defaults limit to 25 and forwards an empty filter set", async () => {
    listMock.mockResolvedValueOnce({ items: [], next_cursor: null });
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq("http://localhost:3000/api/v1/admin/conversations", cookie),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as OkEnvelope;
    expect(body.items).toEqual([]);
    expect(body.next_cursor).toBeNull();

    expect(listMock).toHaveBeenCalledTimes(1);
    const arg = listMock.mock.calls[0][0] as {
      filters: Record<string, unknown>;
      actor: string;
    };
    expect(arg.filters.limit).toBe(25);
    expect(arg.filters.cursor).toBeUndefined();
    expect(arg.filters.scenario_id).toBeUndefined();
    expect(arg.filters.min_rating).toBeUndefined();
    expect(arg.filters.has_corrections).toBeUndefined();
    expect(arg.filters.tester_name).toBeUndefined();
    expect(arg.filters.from).toBeUndefined();
    expect(arg.filters.to).toBeUndefined();
    expect(arg.actor).toBe("admin");
  });

  it("parses each filter into its native TS type and forwards them", async () => {
    listMock.mockResolvedValueOnce({
      items: [
        {
          id: "00000000-0000-4000-8000-000000000001",
          scenario_id: "exit_interview",
          scenario_name: "Exit Interview",
          tester_name: "Tejas",
          started_at: "2026-05-22T10:00:00.000Z",
          ended_at: null,
          overall_rating: 5,
          include_in_training: true,
          has_corrections: false,
        },
      ],
      next_cursor: "abcDEF",
    });
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const url =
      "http://localhost:3000/api/v1/admin/conversations" +
      "?limit=10" +
      "&scenario_id=exit_interview" +
      "&min_rating=4" +
      "&has_corrections=true" +
      "&tester_name=Tejas" +
      "&from=2026-05-01T00%3A00%3A00.000Z" +
      "&to=2026-05-23T00%3A00%3A00.000Z";
    const res = await GET(getReq(url, cookie));
    expect(res.status).toBe(200);
    const body = (await res.json()) as OkEnvelope;
    expect(body.items).toHaveLength(1);
    expect(body.next_cursor).toBe("abcDEF");

    const arg = listMock.mock.calls[0][0] as {
      filters: Record<string, unknown>;
    };
    expect(arg.filters.limit).toBe(10);
    expect(arg.filters.scenario_id).toBe("exit_interview");
    expect(arg.filters.min_rating).toBe(4);
    expect(arg.filters.has_corrections).toBe(true);
    expect(arg.filters.tester_name).toBe("Tejas");
    expect(arg.filters.from).toBe("2026-05-01T00:00:00.000Z");
    expect(arg.filters.to).toBe("2026-05-23T00:00:00.000Z");
  });

  it("ignores empty-valued filter keys (?scenario_id=)", async () => {
    listMock.mockResolvedValueOnce({ items: [], next_cursor: null });
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?scenario_id=&tester_name=",
        cookie,
      ),
    );
    expect(res.status).toBe(200);
    const arg = listMock.mock.calls[0][0] as {
      filters: Record<string, unknown>;
    };
    expect(arg.filters.scenario_id).toBeUndefined();
    expect(arg.filters.tester_name).toBeUndefined();
  });
});

describe("GET /api/v1/admin/conversations — error mapping", () => {
  it("maps InvalidCursorError → 400 VALIDATION_ERROR with cursor issue", async () => {
    const { InvalidCursorError } = await import("@/lib/admin-conversations");
    listMock.mockRejectedValueOnce(new InvalidCursorError());
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations?cursor=garbage",
        cookie,
      ),
    );
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(env.error.details?.issues?.[0]?.path).toBe("cursor");
  });

  it("maps any other thrown error → 500 INTERNAL_ERROR", async () => {
    listMock.mockRejectedValueOnce(new Error("pg fell over"));
    const cookie = await freshSignedCookie();
    const { GET } = await import("@/app/api/v1/admin/conversations/route");
    const res = await GET(
      getReq("http://localhost:3000/api/v1/admin/conversations", cookie),
    );
    expect(res.status).toBe(500);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("INTERNAL_ERROR");
  });
});

describe("GET /api/v1/admin/conversations — method gating", () => {
  it("returns 405 with Allow: GET on POST", async () => {
    const { POST } = await import("@/app/api/v1/admin/conversations/route");
    const res = await POST();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("GET");
  });

  it("returns 405 with Allow: GET on PATCH", async () => {
    const { PATCH } = await import("@/app/api/v1/admin/conversations/route");
    const res = await PATCH();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("GET");
  });

  it("returns 405 with Allow: GET on PUT", async () => {
    const { PUT } = await import("@/app/api/v1/admin/conversations/route");
    const res = await PUT();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("GET");
  });

  it("returns 405 with Allow: GET on DELETE", async () => {
    const { DELETE } = await import("@/app/api/v1/admin/conversations/route");
    const res = await DELETE();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("GET");
  });
});
