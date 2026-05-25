// =============================================================================
// Vitest — TranscriptLive helpers (Phase 5.6).
//
// The component itself is wrapped by ``LiveKitRoom`` React context and would
// require a mocked context provider to render in jsdom; the brief's manual
// smoke covers that path. What we pin here are the two exported pure
// helpers: the rolling-window reducer (``appendTranscriptTurn``) and the
// data-channel payload validator (``parseTranscriptMessage``). Both are the
// pieces a future refactor could break silently, so they get the tests.
// =============================================================================

import { describe, expect, it } from "vitest";

import {
  appendTranscriptTurn,
  parseTranscriptMessage,
  type TranscriptTurn,
} from "@/components/TranscriptLive";

function makeBubble(
  overrides: Partial<TranscriptTurn> & { turnId: string },
): TranscriptTurn {
  return {
    role: "user",
    text: "",
    ...overrides,
  };
}

const ENCODER = new TextEncoder();
const encode = (obj: unknown): Uint8Array =>
  ENCODER.encode(JSON.stringify(obj));

describe("appendTranscriptTurn", () => {
  it("appends a new bubble when neither turn nor role matches", () => {
    const prior = [makeBubble({ turnId: "t-1", role: "user", text: "hi" })];
    const next = makeBubble({ turnId: "t-1", role: "assistant", text: "bye" });
    const merged = appendTranscriptTurn(prior, next);

    expect(merged).toHaveLength(2);
    expect(merged[0].role).toBe("user");
    expect(merged[1].role).toBe("assistant");
  });

  it("updates in place when (turnId, role) already exists", () => {
    // The agent can re-publish a finalised transcript on the same key
    // (e.g. an STT correction); the reducer must overwrite, not append.
    const prior = [
      makeBubble({ turnId: "t-1", role: "user", text: "namast" }),
      makeBubble({ turnId: "t-1", role: "assistant", text: "kaise" }),
    ];
    const merged = appendTranscriptTurn(
      prior,
      makeBubble({ turnId: "t-1", role: "user", text: "namaste" }),
    );

    expect(merged).toHaveLength(2);
    expect(merged[0].text).toBe("namaste");
    // Ordering preserved — the assistant bubble for the same turn stays
    // at its original index even though we just rewrote the user side.
    expect(merged[1].text).toBe("kaise");
  });

  it("treats user and assistant on the same turn as distinct keys", () => {
    const prior = [makeBubble({ turnId: "t-1", role: "user", text: "u" })];
    const merged = appendTranscriptTurn(
      prior,
      makeBubble({ turnId: "t-1", role: "assistant", text: "a" }),
    );
    expect(merged.map((b) => `${b.turnId}:${b.role}`)).toEqual([
      "t-1:user",
      "t-1:assistant",
    ]);
  });

  it("evicts oldest-first when exceeding maxBubbles", () => {
    // Spec: "rolling state of last 20 turns". We test with a small cap so
    // the assertion stays terse but the policy stays identical.
    const prior: TranscriptTurn[] = [];
    let acc = prior;
    for (let i = 0; i < 5; i++) {
      acc = appendTranscriptTurn(
        acc,
        makeBubble({ turnId: `t-${i}`, role: "user", text: String(i) }),
        3,
      );
    }
    expect(acc).toHaveLength(3);
    // Oldest two evicted — keep the last 3.
    expect(acc.map((b) => b.turnId)).toEqual(["t-2", "t-3", "t-4"]);
  });

  it("does not evict when an in-place update keeps the window unchanged", () => {
    // Update on an existing key must not push older bubbles out of the
    // window; only new keys trim.
    let acc: TranscriptTurn[] = [];
    for (let i = 0; i < 3; i++) {
      acc = appendTranscriptTurn(
        acc,
        makeBubble({ turnId: `t-${i}`, role: "user", text: String(i) }),
        3,
      );
    }
    acc = appendTranscriptTurn(
      acc,
      makeBubble({ turnId: "t-0", role: "user", text: "rewritten" }),
      3,
    );
    expect(acc).toHaveLength(3);
    expect(acc.map((b) => b.turnId)).toEqual(["t-0", "t-1", "t-2"]);
    expect(acc[0].text).toBe("rewritten");
  });
});

describe("parseTranscriptMessage", () => {
  it("accepts a well-formed user message", () => {
    const payload = encode({
      type: "transcript",
      role: "user",
      text: "namaste",
      turn_id: "uuid-1",
    });
    expect(parseTranscriptMessage(payload)).toEqual({
      type: "transcript",
      role: "user",
      text: "namaste",
      turn_id: "uuid-1",
    });
  });

  it("accepts a well-formed assistant message", () => {
    const payload = encode({
      type: "transcript",
      role: "assistant",
      text: "kaise hain",
      turn_id: "uuid-2",
    });
    const parsed = parseTranscriptMessage(payload);
    expect(parsed?.role).toBe("assistant");
    expect(parsed?.text).toBe("kaise hain");
  });

  it("preserves unicode (Hinglish text round-trips)", () => {
    const payload = encode({
      type: "transcript",
      role: "user",
      text: "नमस्ते दुनिया",
      turn_id: "uuid-3",
    });
    expect(parseTranscriptMessage(payload)?.text).toBe("नमस्ते दुनिया");
  });

  it("rejects payloads with the wrong type discriminator", () => {
    // A future topic on the same data channel (e.g. presence) might
    // arrive with a different ``type``; we must not surface it as a
    // transcript bubble.
    const payload = encode({
      type: "presence",
      role: "user",
      text: "x",
      turn_id: "uuid-x",
    });
    expect(parseTranscriptMessage(payload)).toBeNull();
  });

  it("rejects payloads with an unknown role", () => {
    const payload = encode({
      type: "transcript",
      role: "system",
      text: "x",
      turn_id: "uuid-x",
    });
    expect(parseTranscriptMessage(payload)).toBeNull();
  });

  it("rejects payloads missing required string fields", () => {
    expect(
      parseTranscriptMessage(
        encode({ type: "transcript", role: "user", turn_id: "uuid-x" }),
      ),
    ).toBeNull();
    expect(
      parseTranscriptMessage(
        encode({ type: "transcript", role: "user", text: "x" }),
      ),
    ).toBeNull();
    expect(
      parseTranscriptMessage(
        encode({ type: "transcript", role: "user", text: "x", turn_id: "" }),
      ),
    ).toBeNull();
  });

  it("rejects non-JSON payloads", () => {
    expect(parseTranscriptMessage(ENCODER.encode("not json"))).toBeNull();
    expect(parseTranscriptMessage(ENCODER.encode(""))).toBeNull();
  });

  it("rejects JSON that is not an object (e.g. an array or a number)", () => {
    expect(parseTranscriptMessage(ENCODER.encode("[]"))).toBeNull();
    expect(parseTranscriptMessage(ENCODER.encode("42"))).toBeNull();
    expect(parseTranscriptMessage(ENCODER.encode("null"))).toBeNull();
  });
});
