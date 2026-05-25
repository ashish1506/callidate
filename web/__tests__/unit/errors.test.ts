// Vitest — `web/lib/errors.ts`. Asserts the ADR-0003 wire shape: code →
// status mapping, response envelope, request-id propagation.

import { describe, expect, it, vi } from "vitest";

// next/headers is a server-only module; in vitest we stub it to a static
// header bag so `apiError`/`apiOk` resolve a request id deterministically.
vi.mock("next/headers", () => ({
  headers: async () =>
    new Headers({ "x-request-id": "test-req-deadbeef-1234" }),
}));

describe("errors.ts (ADR-0003)", () => {
  it("statusForCode maps each declared code to its documented status", async () => {
    const { statusForCode } = await import("@/lib/errors");
    expect(statusForCode("VALIDATION_ERROR")).toBe(400);
    expect(statusForCode("NOT_FOUND")).toBe(404);
    expect(statusForCode("IDEMPOTENCY_KEY_CONFLICT")).toBe(409);
    expect(statusForCode("RATE_LIMITED")).toBe(429);
    expect(statusForCode("UPSTREAM_ERROR")).toBe(502);
    expect(statusForCode("INTERNAL_ERROR")).toBe(500);
  });

  it("apiError returns the canonical envelope and echoes the request id", async () => {
    const { apiError } = await import("@/lib/errors");
    const res = await apiError({
      code: "VALIDATION_ERROR",
      message: "bad",
      details: { issues: [{ path: "tester_name", message: "required" }] },
    });
    expect(res.status).toBe(400);
    expect(res.headers.get("X-Request-Id")).toBe("test-req-deadbeef-1234");
    const body = (await res.json()) as {
      error: {
        code: string;
        message: string;
        request_id: string;
        details: { issues: Array<{ path: string }> };
      };
    };
    expect(body.error.code).toBe("VALIDATION_ERROR");
    expect(body.error.message).toBe("bad");
    expect(body.error.request_id).toBe("test-req-deadbeef-1234");
    expect(body.error.details.issues[0].path).toBe("tester_name");
  });

  it("apiOk attaches X-Request-Id when the caller did not", async () => {
    const { apiOk } = await import("@/lib/errors");
    const res = await apiOk({ token: "tok", room: "r" });
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("test-req-deadbeef-1234");
    expect(res.headers.get("Content-Type")).toContain("application/json");
  });

  it("apiError supports a custom status override", async () => {
    const { apiError } = await import("@/lib/errors");
    const res = await apiError({
      code: "VALIDATION_ERROR",
      message: "method not allowed",
      status: 405,
      headers: { Allow: "POST" },
    });
    expect(res.status).toBe(405);
    expect(res.headers.get("Allow")).toBe("POST");
  });
});
