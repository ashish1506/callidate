// @vitest-environment node
// Vitest — `web/lib/livekit.ts`. Phase 5.3 DoD: "Token decodes with the
// LiveKit secret and shows correct metadata." We verify with the same SDK's
// `TokenVerifier` so we're testing the round-trip a real LiveKit server
// performs at WebSocket auth time.
//
// Pinned to the `node` environment because livekit-server-sdk's signer
// switches to a browser-bundle path when jsdom's `window` is present —
// that path warns about "API secret in your web client bundle" and uses
// a stub crypto provider that fails the `Uint8Array` assertion in `jose`.
// API route handlers always run in node, so testing the node code path is
// what we want.

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TokenVerifier } from "livekit-server-sdk";

const API_KEY = "test-api-key";
const API_SECRET = "test-secret-min-32-characters-long-enough";

beforeEach(() => {
  process.env.LIVEKIT_API_KEY = API_KEY;
  process.env.LIVEKIT_API_SECRET = API_SECRET;
});

afterEach(() => {
  delete process.env.LIVEKIT_API_KEY;
  delete process.env.LIVEKIT_API_SECRET;
});

describe("mintAccessToken (Phase 5.3 DoD)", () => {
  it("returns a JWT that verifies with the LiveKit secret and carries the metadata", async () => {
    const { mintAccessToken } = await import("@/lib/livekit");
    const conversationId = "00000000-0000-4000-8000-000000000abc";
    const result = await mintAccessToken({
      identity: conversationId,
      room: `room_${conversationId}`,
      displayName: "Alice",
      metadata: {
        scenario_id: "candidate_screening",
        tester_name: "Alice",
        conversation_id: conversationId,
      },
    });

    expect(result.room).toBe(`room_${conversationId}`);
    expect(typeof result.token).toBe("string");
    expect(result.token.split(".")).toHaveLength(3); // JWT = header.payload.signature

    const verifier = new TokenVerifier(API_KEY, API_SECRET);
    const claims = await verifier.verify(result.token);

    expect(claims.video?.room).toBe(`room_${conversationId}`);
    expect(claims.video?.roomJoin).toBe(true);
    expect(claims.video?.canPublish).toBe(true);
    expect(claims.video?.canSubscribe).toBe(true);
    expect(claims.video?.canPublishData).toBe(true);

    // Participant metadata round-trips as a JSON string.
    expect(typeof claims.metadata).toBe("string");
    const decoded = JSON.parse(claims.metadata ?? "{}");
    expect(decoded).toEqual({
      scenario_id: "candidate_screening",
      tester_name: "Alice",
      conversation_id: conversationId,
    });
  });

  it("throws when LIVEKIT_API_SECRET is missing", async () => {
    delete process.env.LIVEKIT_API_SECRET;
    const { mintAccessToken } = await import("@/lib/livekit");
    await expect(
      mintAccessToken({
        identity: "i",
        room: "r",
        displayName: "Alice",
        metadata: {
          scenario_id: "s",
          tester_name: "Alice",
          conversation_id: "c",
        },
      }),
    ).rejects.toThrow(/LIVEKIT_API_SECRET/);
  });
});
