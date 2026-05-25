// @vitest-environment node
// =============================================================================
// Vitest — `app/api/v1/admin/conversations/[id]/route.ts` (Phase 6.3).
//
// Pinned to the `node` environment because the route imports `node:crypto`
// (via `lib/auth.ts`) and the data-loader (via `lib/admin-conversation-detail`).
// Both lib modules are mocked wholesale so the suite never touches a real
// pg pool.
//
// Scope:
//   * Cookie gate — 401 with no helper call when the cookie is missing or
//     tampered.
//   * UUID guard — non-UUID id → VALIDATION_ERROR.
//   * GET happy path — helper resolved → returns the wrapped envelope.
//   * GET not-found — helper throws `ConversationNotFoundError` → NOT_FOUND.
//   * GET helper error → INTERNAL_ERROR.
//   * PATCH validation — non-boolean `include_in_training`, missing reason
//     when going OFF.
//   * PATCH happy path — forwards `include_in_training` + cookie subject
//     header, returns upstream JSON.
//   * PATCH upstream error mapping — 404 → NOT_FOUND, 400 → VALIDATION_ERROR,
//     5xx → UPSTREAM_ERROR, fetch throw → UPSTREAM_ERROR.
//   * Method gating — non-{GET,PATCH} returns 405 with Allow header.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NextRequest } from "next/server";

import type * as DetailModule from "@/lib/admin-conversation-detail";

const SECRET = "test-session-secret-bytes-32-or-more-please";
const CONV_ID = "00000000-0000-4000-8000-000000000123";

vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-conv-detail-1" }),
}));

const loadMock = vi.fn();
vi.mock("@/lib/admin-conversation-detail", async (importActual) => {
  const actual = (await importActual()) as typeof DetailModule;
  return {
    ...actual,
    loadConversationDetail: (...args: unknown[]) => loadMock(...args),
  };
});

interface ErrEnv {
  error: {
    code: string;
    message: string;
    request_id: string;
    details?: { resource_id?: string };
  };
}

interface OkDetail {
  conversation: { id: string };
  turns: Array<{ id: string }>;
  events: Array<{ id: string }>;
}

function getReq(url: string, cookieValue?: string): NextRequest {
  const headers: Record<string, string> = {};
  if (cookieValue !== undefined) headers.cookie = `callidate_admin=${cookieValue}`;
  return new Request(url, { method: "GET", headers }) as unknown as NextRequest;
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
  loadMock.mockReset();
});

afterEach(() => {
  delete process.env.ADMIN_SESSION_SECRET;
  vi.unstubAllGlobals();
});

// =============================================================================
// GET
// =============================================================================

describe("GET /api/v1/admin/conversations/[id] — auth gate", () => {
  it("returns 401 when the cookie is missing", async () => {
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(`http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(401);
    expect(loadMock).not.toHaveBeenCalled();
  });

  it("returns 401 when the cookie signature is tampered", async () => {
    const cookie = await freshSignedCookie();
    // Flip a byte ~mid-signature so the change definitely shifts the
    // upper bits of a base64url group (the last char carries only 4 bits
    // of payload — flipping its low 2 bits is a no-op on the decoded
    // HMAC, which would falsely verify).
    const sigStart = cookie.indexOf(".") + 1;
    const mid = Math.floor((cookie.length - sigStart) / 2) + sigStart;
    const swap = cookie[mid] === "X" ? "Y" : "X";
    const tampered = cookie.slice(0, mid) + swap + cookie.slice(mid + 1);
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        tampered,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(401);
    expect(loadMock).not.toHaveBeenCalled();
  });
});

describe("GET /api/v1/admin/conversations/[id] — id validation", () => {
  it("rejects non-UUID id with VALIDATION_ERROR", async () => {
    const cookie = await freshSignedCookie();
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(
        "http://localhost:3000/api/v1/admin/conversations/not-a-uuid",
        cookie,
      ),
      { params: Promise.resolve({ id: "not-a-uuid" }) },
    );
    expect(res.status).toBe(400);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("VALIDATION_ERROR");
    expect(loadMock).not.toHaveBeenCalled();
  });
});

describe("GET /api/v1/admin/conversations/[id] — happy path", () => {
  it("returns the loaded detail envelope", async () => {
    loadMock.mockResolvedValueOnce({
      conversation: { id: CONV_ID },
      turns: [{ id: "t1" }, { id: "t2" }],
      events: [{ id: "e1" }],
    } satisfies OkDetail);

    const cookie = await freshSignedCookie();
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as OkDetail;
    expect(body.conversation.id).toBe(CONV_ID);
    expect(body.turns).toHaveLength(2);

    expect(loadMock).toHaveBeenCalledTimes(1);
    const arg = loadMock.mock.calls[0][0] as {
      conversationId: string;
      actor: string;
    };
    expect(arg.conversationId).toBe(CONV_ID);
    expect(arg.actor).toBe("admin");
  });
});

describe("GET /api/v1/admin/conversations/[id] — error mapping", () => {
  it("maps ConversationNotFoundError → 404 NOT_FOUND", async () => {
    const { ConversationNotFoundError } = await import(
      "@/lib/admin-conversation-detail"
    );
    loadMock.mockRejectedValueOnce(new ConversationNotFoundError(CONV_ID));

    const cookie = await freshSignedCookie();
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(404);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("NOT_FOUND");
    expect(env.error.details?.resource_id).toBe(CONV_ID);
  });

  it("maps any other thrown error → 500 INTERNAL_ERROR", async () => {
    loadMock.mockRejectedValueOnce(new Error("pg fell over"));
    const cookie = await freshSignedCookie();
    const { GET } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await GET(
      getReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(500);
  });
});

// =============================================================================
// PATCH
// =============================================================================

describe("PATCH /api/v1/admin/conversations/[id] — validation", () => {
  it("requires include_in_training to be a boolean", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: "yes" },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("rejects include=false with empty reason BEFORE hitting the network", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: false },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(400);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("PATCH /api/v1/admin/conversations/[id] — happy path", () => {
  it("forwards to the agent with X-Admin-Subject + body, returns upstream JSON", async () => {
    const cookie = await freshSignedCookie();
    const fetchSpy = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            id: CONV_ID,
            include_in_training: false,
            excluded_reason: "off-script",
            updated_at: "2026-05-22T10:00:00.000Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchSpy);

    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: false, excluded_reason: "off-script" },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(200);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const call = fetchSpy.mock.calls[0] as unknown as [string, RequestInit];
    expect(call[0]).toContain(`/api/v1/admin/conversations/${CONV_ID}`);
    const sentHeaders = (call[1].headers ?? {}) as Record<string, string>;
    expect(sentHeaders["X-Admin-Subject"]).toBe("admin");
    const sent = JSON.parse(call[1].body as string);
    expect(sent.include_in_training).toBe(false);
    expect(sent.excluded_reason).toBe("off-script");
  });
});

describe("PATCH /api/v1/admin/conversations/[id] — upstream errors", () => {
  it("maps upstream 404 → NOT_FOUND", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: {
                code: "not_found",
                message: "conversation not found",
                request_id: "r",
              },
            }),
            { status: 404 },
          ),
      ),
    );
    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(404);
    const env = (await res.json()) as ErrEnv;
    expect(env.error.code).toBe("NOT_FOUND");
  });

  it("maps upstream 4xx → VALIDATION_ERROR", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: {
                code: "validation_error",
                message: "reason missing",
                request_id: "r",
              },
            }),
            { status: 400 },
          ),
      ),
    );
    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        // Body is otherwise valid — the agent itself returns 400 here.
        { include_in_training: false, excluded_reason: "x" },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(400);
  });

  it("maps upstream 5xx → UPSTREAM_ERROR", async () => {
    const cookie = await freshSignedCookie();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              error: { code: "internal_error", message: "boom", request_id: "r" },
            }),
            { status: 500 },
          ),
      ),
    );
    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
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
    const { PATCH } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await PATCH(
      patchReq(
        `http://localhost:3000/api/v1/admin/conversations/${CONV_ID}`,
        { include_in_training: true },
        cookie,
      ),
      { params: Promise.resolve({ id: CONV_ID }) },
    );
    expect(res.status).toBe(502);
  });
});

// =============================================================================
// Method gating
// =============================================================================

describe("/api/v1/admin/conversations/[id] — method gating", () => {
  it("returns 405 with Allow header on POST", async () => {
    const { POST } = await import(
      "@/app/api/v1/admin/conversations/[id]/route"
    );
    const res = await POST();
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("GET, PATCH");
  });
});
