// =============================================================================
// Callidate web — in-memory idempotency cache (BIBLE §C.9).
//
// BIBLE §C.9 mandates `Idempotency-Key` support on POST mutating endpoints
// and calls for a small in-memory LRU + Postgres-backed (24h TTL) store.
// 5.3 ships only the in-memory half — single Next.js dev server, single
// node process, no replication. Documented Phase 8 upgrade: surface to a
// `request_idempotency` table keyed on `(tenant_id, key)` with the response
// body + status hashed in.
//
// Key shape. The key on the wire is the caller-supplied header value
// (opaque), but the cache key bakes the request fingerprint into it
// (`<method>:<route>:<body-hash>`). This way a client that re-uses the
// same `Idempotency-Key` against a *different* payload doesn't get a
// stale response — RFC draft-ietf-httpapi-idempotency-key-header §2.4.
//
// TTL. 1 hour is plenty for the local prototype (a tester re-clicks "Start"
// within seconds, never within an hour). Phase 8 raises this to BIBLE-mandated
// 24h once the Postgres table lands.
// =============================================================================

import { createHash } from "node:crypto";

const TTL_MS = 60 * 60 * 1000; // 1 hour
const MAX_ENTRIES = 1024;

type CachedResponse = {
  status: number;
  body: unknown;
  storedAt: number;
};

// Insertion order on Map is FIFO; we re-insert on read to bump entries to
// the MRU end, giving a true LRU without a separate doubly-linked list.
const cache = new Map<string, CachedResponse>();

function fingerprint(method: string, route: string, body: unknown): string {
  const hash = createHash("sha256");
  hash.update(method);
  hash.update("\0");
  hash.update(route);
  hash.update("\0");
  hash.update(typeof body === "string" ? body : JSON.stringify(body ?? null));
  return hash.digest("hex");
}

function makeCacheKey(
  idempotencyKey: string,
  method: string,
  route: string,
  body: unknown,
): string {
  return `${idempotencyKey}:${fingerprint(method, route, body)}`;
}

function purgeExpired(now: number): void {
  for (const [k, v] of cache) {
    if (now - v.storedAt > TTL_MS) cache.delete(k);
    else break; // Map iteration is insertion order; once we hit a live entry the rest are newer.
  }
}

function evictLruIfFull(): void {
  while (cache.size >= MAX_ENTRIES) {
    const oldest = cache.keys().next().value;
    if (oldest === undefined) break;
    cache.delete(oldest);
  }
}

export interface IdempotencyLookupInput {
  idempotencyKey: string;
  method: string;
  route: string;
  body: unknown;
}

export function lookupIdempotent(
  input: IdempotencyLookupInput,
): CachedResponse | undefined {
  const now = Date.now();
  purgeExpired(now);
  const key = makeCacheKey(
    input.idempotencyKey,
    input.method,
    input.route,
    input.body,
  );
  const entry = cache.get(key);
  if (!entry) return undefined;
  if (now - entry.storedAt > TTL_MS) {
    cache.delete(key);
    return undefined;
  }
  // Bump MRU.
  cache.delete(key);
  cache.set(key, entry);
  return entry;
}

export function storeIdempotent(
  input: IdempotencyLookupInput,
  response: { status: number; body: unknown },
): void {
  const key = makeCacheKey(
    input.idempotencyKey,
    input.method,
    input.route,
    input.body,
  );
  evictLruIfFull();
  cache.set(key, {
    status: response.status,
    body: response.body,
    storedAt: Date.now(),
  });
}

// Test-only: wipe the cache between cases.
export function __resetIdempotencyForTests(): void {
  cache.clear();
}
