// =============================================================================
// Callidate web — per-route rate-limit shim (BIBLE §B.2, §C.4).
//
// Spec calls for a token bucket: **10 req/s sustained, burst 30, per-IP +
// per-tester_name** on `/api/v1/feedback` and `/api/v1/token`. That lands
// behind a flag now — `RATE_LIMIT_ENABLED=true` flips it on. Dev defaults
// to OFF so manual curl loops and Playwright runs don't trip the limiter.
//
// The bucket is in-memory and process-local. Phase 8.2 swaps to Redis once
// the production stack stands one up; the surface (`enforceRateLimit`) is
// the boundary so the swap is a 1-file change.
// =============================================================================

const ENABLED = (process.env.RATE_LIMIT_ENABLED ?? "false").toLowerCase() === "true";

const CAPACITY = Number(process.env.RATE_LIMIT_BURST ?? 30);
const REFILL_PER_SECOND = Number(process.env.RATE_LIMIT_SUSTAINED ?? 10);

interface Bucket {
  tokens: number;
  lastRefillMs: number;
}

const buckets = new Map<string, Bucket>();

function refill(b: Bucket, now: number): void {
  const elapsedMs = now - b.lastRefillMs;
  if (elapsedMs <= 0) return;
  const added = (elapsedMs / 1000) * REFILL_PER_SECOND;
  b.tokens = Math.min(CAPACITY, b.tokens + added);
  b.lastRefillMs = now;
}

export interface RateLimitInput {
  /** Bucket key — `${route}:${ip}:${tester_name?}`. */
  key: string;
}

export interface RateLimitOk {
  allowed: true;
  remaining: number;
}
export interface RateLimitDenied {
  allowed: false;
  retryAfterSeconds: number;
}
export type RateLimitDecision = RateLimitOk | RateLimitDenied;

export function enforceRateLimit(input: RateLimitInput): RateLimitDecision {
  if (!ENABLED) return { allowed: true, remaining: CAPACITY };

  const now = Date.now();
  const existing = buckets.get(input.key);
  const bucket: Bucket = existing ?? {
    tokens: CAPACITY,
    lastRefillMs: now,
  };
  refill(bucket, now);

  if (bucket.tokens >= 1) {
    bucket.tokens -= 1;
    buckets.set(input.key, bucket);
    return { allowed: true, remaining: Math.floor(bucket.tokens) };
  }

  // Tokens fractional but < 1 — caller has to wait for one full token.
  const deficit = 1 - bucket.tokens;
  const retryAfterSeconds = Math.max(1, Math.ceil(deficit / REFILL_PER_SECOND));
  buckets.set(input.key, bucket);
  return { allowed: false, retryAfterSeconds };
}

// Test-only: wipe state between cases.
export function __resetRateLimitForTests(): void {
  buckets.clear();
}
