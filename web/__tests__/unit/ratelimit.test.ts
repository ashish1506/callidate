// Vitest — `web/lib/ratelimit.ts`. Covers the two operating modes:
//   * RATE_LIMIT_ENABLED unset / "false" → always allowed (dev default).
//   * RATE_LIMIT_ENABLED=true → token bucket (burst, refill at 10 rps).
//
// The module reads env at import time, so each block uses vi.resetModules()
// to re-import after mutating process.env.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.resetModules();
  delete process.env.RATE_LIMIT_ENABLED;
  delete process.env.RATE_LIMIT_BURST;
  delete process.env.RATE_LIMIT_SUSTAINED;
});

describe("ratelimit — dev (disabled)", () => {
  beforeEach(() => {
    delete process.env.RATE_LIMIT_ENABLED;
    vi.resetModules();
  });

  it("allows every request when disabled (Phase 5.3 default)", async () => {
    const { enforceRateLimit } = await import("@/lib/ratelimit");
    for (let i = 0; i < 100; i++) {
      const decision = enforceRateLimit({ key: "test" });
      expect(decision.allowed).toBe(true);
    }
  });
});

describe("ratelimit — enabled (token bucket)", () => {
  beforeEach(() => {
    process.env.RATE_LIMIT_ENABLED = "true";
    process.env.RATE_LIMIT_BURST = "3";
    process.env.RATE_LIMIT_SUSTAINED = "10";
    vi.resetModules();
  });

  it("allows burst requests then denies further ones", async () => {
    const { enforceRateLimit, __resetRateLimitForTests } = await import(
      "@/lib/ratelimit"
    );
    __resetRateLimitForTests();
    const key = "burst";
    expect(enforceRateLimit({ key }).allowed).toBe(true);
    expect(enforceRateLimit({ key }).allowed).toBe(true);
    expect(enforceRateLimit({ key }).allowed).toBe(true);
    const denied = enforceRateLimit({ key });
    expect(denied.allowed).toBe(false);
    if (!denied.allowed) {
      expect(denied.retryAfterSeconds).toBeGreaterThan(0);
    }
  });

  it("isolates buckets per key", async () => {
    const { enforceRateLimit, __resetRateLimitForTests } = await import(
      "@/lib/ratelimit"
    );
    __resetRateLimitForTests();
    expect(enforceRateLimit({ key: "a" }).allowed).toBe(true);
    expect(enforceRateLimit({ key: "b" }).allowed).toBe(true);
  });
});
