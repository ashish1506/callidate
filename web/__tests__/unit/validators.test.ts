// Vitest — Zod schemas in `web/lib/validators.ts` (Phase 5.3 DoD).
//
// The DoD calls out "Zod rejects empty name". We cover that plus the rest
// of the contract the schemas promise to keep: `.strict()` actually rejects
// unknown keys, the tester_name regex rejects shapes a UI would let through,
// and the feedback schema's "at-least-one-of" refinement matches the SQL
// CHECK constraint in BIBLE §D.

import { describe, expect, it } from "vitest";
import {
  TokenRequest,
  CreateConversationRequest,
  FeedbackRequest,
  EndConversationRequest,
  formatZodIssues,
} from "@/lib/validators";

describe("TokenRequest", () => {
  it("accepts a valid name + scenario", () => {
    const result = TokenRequest.safeParse({
      tester_name: "Alice",
      scenario_id: "candidate_screening",
    });
    expect(result.success).toBe(true);
  });

  it("rejects an empty tester_name (Phase 5.3 DoD)", () => {
    const result = TokenRequest.safeParse({
      tester_name: "",
      scenario_id: "candidate_screening",
    });
    expect(result.success).toBe(false);
  });

  it("rejects an empty scenario_id", () => {
    const result = TokenRequest.safeParse({
      tester_name: "Alice",
      scenario_id: "",
    });
    expect(result.success).toBe(false);
  });

  it("rejects unknown keys (strict)", () => {
    const result = TokenRequest.safeParse({
      tester_name: "Alice",
      scenario_id: "candidate_screening",
      role: "admin", // injection attempt
    });
    expect(result.success).toBe(false);
  });

  it("rejects script-injection characters in tester_name", () => {
    const result = TokenRequest.safeParse({
      tester_name: "<script>",
      scenario_id: "candidate_screening",
    });
    expect(result.success).toBe(false);
  });

  it("accepts Devanagari / Unicode names", () => {
    const result = TokenRequest.safeParse({
      tester_name: "तेजस शर्मा",
      scenario_id: "exit_interview",
    });
    expect(result.success).toBe(true);
  });

  it("rejects names longer than 64 chars", () => {
    const result = TokenRequest.safeParse({
      tester_name: "A".repeat(65),
      scenario_id: "candidate_screening",
    });
    expect(result.success).toBe(false);
  });

  it("CreateConversationRequest is the same shape as TokenRequest", () => {
    expect(CreateConversationRequest).toBe(TokenRequest);
  });
});

describe("FeedbackRequest", () => {
  const TURN_ID = "00000000-0000-4000-8000-000000000001";

  it("accepts a turn rating", () => {
    const result = FeedbackRequest.safeParse({ turn_id: TURN_ID, rating: 1 });
    expect(result.success).toBe(true);
  });

  it("accepts a correction without a rating", () => {
    const result = FeedbackRequest.safeParse({
      turn_id: TURN_ID,
      corrected_text: "edited",
    });
    expect(result.success).toBe(true);
  });

  it("rejects an empty body (no rating, no correction, no tag)", () => {
    const result = FeedbackRequest.safeParse({ turn_id: TURN_ID });
    expect(result.success).toBe(false);
  });

  it("rejects a rating of 2 (only -1/0/1 allowed)", () => {
    const result = FeedbackRequest.safeParse({ turn_id: TURN_ID, rating: 2 });
    expect(result.success).toBe(false);
  });

  it("rejects an unknown tag", () => {
    const result = FeedbackRequest.safeParse({
      turn_id: TURN_ID,
      tag: "not_a_real_tag",
    });
    expect(result.success).toBe(false);
  });

  it("rejects a malformed turn_id", () => {
    const result = FeedbackRequest.safeParse({
      turn_id: "not-a-uuid",
      rating: 1,
    });
    expect(result.success).toBe(false);
  });
});

describe("EndConversationRequest", () => {
  it("accepts overall_rating 1..5", () => {
    for (const r of [1, 2, 3, 4, 5]) {
      const result = EndConversationRequest.safeParse({ overall_rating: r });
      expect(result.success, `rating ${r}`).toBe(true);
    }
  });

  it("rejects ratings outside 1..5", () => {
    expect(EndConversationRequest.safeParse({ overall_rating: 0 }).success).toBe(
      false,
    );
    expect(EndConversationRequest.safeParse({ overall_rating: 6 }).success).toBe(
      false,
    );
  });

  it("accepts an ended_at-only body (the beacon flow)", () => {
    const result = EndConversationRequest.safeParse({
      ended_at: "2026-05-22T10:00:00Z",
    });
    expect(result.success).toBe(true);
  });

  it("accepts the full modal triple", () => {
    const result = EndConversationRequest.safeParse({
      ended_at: "2026-05-22T10:00:00Z",
      overall_rating: 4,
      notes: "great pace",
    });
    expect(result.success).toBe(true);
  });

  it("rejects an empty body (refine: at-least-one-of)", () => {
    expect(EndConversationRequest.safeParse({}).success).toBe(false);
  });

  it("rejects unknown keys (strict)", () => {
    expect(
      EndConversationRequest.safeParse({
        overall_rating: 3,
        extra: "boom",
      }).success,
    ).toBe(false);
  });

  it("rejects a malformed ended_at", () => {
    expect(
      EndConversationRequest.safeParse({ ended_at: "yesterday" }).success,
    ).toBe(false);
  });
});

describe("formatZodIssues", () => {
  it("flattens the issue list into {path, message}[]", () => {
    const result = TokenRequest.safeParse({
      tester_name: "",
      scenario_id: "x",
    });
    expect(result.success).toBe(false);
    if (result.success) return;
    const issues = formatZodIssues(result.error);
    expect(Array.isArray(issues)).toBe(true);
    expect(issues.length).toBeGreaterThan(0);
    expect(issues[0]).toHaveProperty("path");
    expect(issues[0]).toHaveProperty("message");
  });
});
