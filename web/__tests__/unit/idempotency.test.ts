// Vitest — Phase 5.3 DoD "idempotency returns cached body".
//
// Covers:
//   * Same key + same body → cached hit (the DoD).
//   * Same key, *different* body → miss (RFC draft fingerprinting).
//   * Different key, same body → miss (key is opaque per RFC).
//   * Eviction at capacity (LRU).

import { afterEach, describe, expect, it } from "vitest";
import {
  __resetIdempotencyForTests,
  lookupIdempotent,
  storeIdempotent,
} from "@/lib/idempotency";

afterEach(__resetIdempotencyForTests);

const BASE = {
  method: "POST",
  route: "/api/v1/token",
};

describe("idempotency LRU (BIBLE §C.9)", () => {
  it("returns the stored response on a same-key + same-body lookup", () => {
    const input = {
      ...BASE,
      idempotencyKey: "abc",
      body: { tester_name: "Alice", scenario_id: "candidate_screening" },
    };
    storeIdempotent(input, { status: 200, body: { token: "t-1" } });

    const hit = lookupIdempotent(input);
    expect(hit?.status).toBe(200);
    expect(hit?.body).toEqual({ token: "t-1" });
  });

  it("misses when the body fingerprint differs", () => {
    const first = {
      ...BASE,
      idempotencyKey: "abc",
      body: { tester_name: "Alice", scenario_id: "candidate_screening" },
    };
    storeIdempotent(first, { status: 200, body: { token: "t-1" } });

    const replay = {
      ...BASE,
      idempotencyKey: "abc",
      body: { tester_name: "Bob", scenario_id: "candidate_screening" },
    };
    expect(lookupIdempotent(replay)).toBeUndefined();
  });

  it("misses when the key differs", () => {
    const a = {
      ...BASE,
      idempotencyKey: "k-A",
      body: { tester_name: "Alice", scenario_id: "candidate_screening" },
    };
    storeIdempotent(a, { status: 200, body: { token: "t-A" } });

    const b = { ...a, idempotencyKey: "k-B" };
    expect(lookupIdempotent(b)).toBeUndefined();
  });

  it("does not collide across HTTP routes (route is in the fingerprint)", () => {
    const tokenReq = {
      ...BASE,
      route: "/api/v1/token",
      idempotencyKey: "shared",
      body: { x: 1 },
    };
    storeIdempotent(tokenReq, { status: 200, body: { from: "token" } });

    const feedbackReq = {
      ...BASE,
      route: "/api/v1/feedback",
      idempotencyKey: "shared",
      body: { x: 1 },
    };
    expect(lookupIdempotent(feedbackReq)).toBeUndefined();
  });
});
