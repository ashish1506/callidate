// @vitest-environment node
// =============================================================================
// Vitest — `lib/admin-conversations.ts` cursor codec (Phase 6.2).
//
// Pinned to the `node` environment because the module's helpers ride on
// `Buffer` and the surrounding library imports `pg` at module load. The
// codec itself is a pure function pair; testing it without the route handler
// makes the round-trip + malformed-input contract explicit.
//
// What we cover:
//   * encode → decode round-trips the (started_at, id) pair byte-for-byte.
//   * Malformed cursors return null (not throws): bad alphabet, bad base64,
//     bad JSON, missing field, wrong UUID shape, unparseable timestamp.
//   * Encoded form is URL-safe (only [A-Za-z0-9_-]) so it can ride a query
//     string without further escaping.
// =============================================================================

import { describe, expect, it } from "vitest";

import {
  decodeListConversationsCursor,
  encodeListConversationsCursor,
} from "@/lib/admin-conversations";

const VALID_TS = "2026-05-22T10:00:00.000Z";
const VALID_UUID = "00000000-0000-4000-8000-000000000abc";

describe("encodeListConversationsCursor / decodeListConversationsCursor", () => {
  it("round-trips a (started_at, id) pair", () => {
    const cursor = { started_at: VALID_TS, id: VALID_UUID };
    const encoded = encodeListConversationsCursor(cursor);
    const decoded = decodeListConversationsCursor(encoded);
    expect(decoded).toEqual(cursor);
  });

  it("emits a URL-safe base64url string", () => {
    const encoded = encodeListConversationsCursor({
      started_at: VALID_TS,
      id: VALID_UUID,
    });
    expect(encoded).toMatch(/^[A-Za-z0-9_-]+$/);
  });

  it("returns null on the empty string", () => {
    expect(decodeListConversationsCursor("")).toBeNull();
  });

  it("returns null on a non-base64url alphabet", () => {
    expect(decodeListConversationsCursor("not base64!!!")).toBeNull();
  });

  it("returns null on base64url that isn't valid JSON", () => {
    const garbage = Buffer.from("not-json-at-all", "utf8").toString("base64url");
    expect(decodeListConversationsCursor(garbage)).toBeNull();
  });

  it("returns null when started_at is missing", () => {
    const partial = Buffer.from(JSON.stringify({ id: VALID_UUID }), "utf8").toString(
      "base64url",
    );
    expect(decodeListConversationsCursor(partial)).toBeNull();
  });

  it("returns null when id is missing", () => {
    const partial = Buffer.from(JSON.stringify({ started_at: VALID_TS }), "utf8").toString(
      "base64url",
    );
    expect(decodeListConversationsCursor(partial)).toBeNull();
  });

  it("returns null when id is not a UUID", () => {
    const bad = Buffer.from(
      JSON.stringify({ started_at: VALID_TS, id: "not-a-uuid" }),
      "utf8",
    ).toString("base64url");
    expect(decodeListConversationsCursor(bad)).toBeNull();
  });

  it("returns null when started_at is not parseable", () => {
    const bad = Buffer.from(
      JSON.stringify({ started_at: "yesterday", id: VALID_UUID }),
      "utf8",
    ).toString("base64url");
    expect(decodeListConversationsCursor(bad)).toBeNull();
  });

  it("returns null when JSON is a primitive (not an object)", () => {
    const bad = Buffer.from(JSON.stringify("just a string"), "utf8").toString(
      "base64url",
    );
    expect(decodeListConversationsCursor(bad)).toBeNull();
  });
});
