// =============================================================================
// Callidate web — Zod request schemas (BIBLE §C.9).
//
// Every POST/PATCH handler under /api/v1/* parses its body through one of the
// schemas here. `.strict()` is applied at every entry point so unknown fields
// produce a 400 instead of silently dropping — this is the contract from
// BIBLE §C.9 "API conventions": versioned routes, explicit shapes.
//
// Where two stages share a body (5.3 mints the token AND creates the
// conversation row), they reuse the same schema rather than duplicating —
// `CreateConversationRequest` is an alias of `TokenRequest` until 5.4 splits
// them apart (it currently won't, but the alias keeps the option open).
// =============================================================================

import { z } from "zod";

// Allow Unicode letters + marks (Devanagari names like "तेजस") plus digits,
// spaces, hyphens, apostrophes, and periods (initials). Rejects control
// characters, angle brackets, quotes — the usual XSS / log-injection shapes.
// The 64-char cap comes from the task brief; BIBLE §D's column is
// VARCHAR(255) so the web cap is the binding constraint.
const TESTER_NAME_REGEX = /^[\p{L}\p{M}\p{N} '\-.]{1,64}$/u;

export const TokenRequest = z
  .object({
    tester_name: z.string().min(1).max(64).regex(TESTER_NAME_REGEX, {
      message:
        "tester_name must be 1-64 chars of letters / digits / spaces / hyphens / apostrophes",
    }),
    scenario_id: z.string().min(1),
  })
  .strict();
export type TokenRequest = z.infer<typeof TokenRequest>;

// 5.4 currently shares the same shape as 5.3 — declare the alias now so
// the page can `import { CreateConversationRequest }` and we don't have to
// refactor when scenario_id picker is wired up.
export const CreateConversationRequest = TokenRequest;
export type CreateConversationRequest = z.infer<
  typeof CreateConversationRequest
>;

// BIBLE §D turn_feedback.tag enum. Kept in sync with the SQL CHECK constraint;
// if either side changes, the other must too.
export const FEEDBACK_TAGS = [
  "good",
  "tone",
  "factual",
  "language_mix",
  "hallucination",
  "off_policy",
  "guardrail_violation",
  "truncated",
  "other",
] as const;

// BIBLE §D constraint: at least one of (rating, corrected_text, tag) must be
// present. The DB enforces it too, but parsing it out at the edge gives a
// 400 with a useful message instead of a 500 from a CHECK violation.
export const FeedbackRequest = z
  .object({
    turn_id: z.uuid(),
    rating: z.union([z.literal(-1), z.literal(0), z.literal(1)]).optional(),
    corrected_text: z.string().min(1).max(8192).optional(),
    tag: z.enum(FEEDBACK_TAGS).optional(),
    note: z.string().max(2048).optional(),
  })
  .strict()
  .refine(
    (v) =>
      v.rating !== undefined ||
      v.corrected_text !== undefined ||
      v.tag !== undefined,
    {
      message:
        "feedback requires at least one of: rating, corrected_text, tag",
    },
  );
export type FeedbackRequest = z.infer<typeof FeedbackRequest>;

// 5.8 PATCH /api/v1/conversations/[id]. Two callers share this shape:
//
//   * The End modal posts the full triple `{ended_at, overall_rating, notes}`.
//   * The `beforeunload` beacon (BIBLE §H.6 "Tab closed mid-turn") posts just
//     `{ended_at}` — the tester didn't get to rate, so the row should still
//     get a stamped close time.
//
// Every field is optional and `.refine` requires at least one — a totally
// empty PATCH would otherwise be a 200 no-op, which is a confusing contract.
// `overall_rating`'s 1..5 range mirrors the §D `ck_conversations_overall_rating_range`
// CHECK constraint so the DB never has to reject a Zod-accepted payload.
export const EndConversationRequest = z
  .object({
    ended_at: z.iso.datetime({ offset: true }).optional(),
    overall_rating: z.number().int().min(1).max(5).optional(),
    notes: z.string().max(8192).optional(),
  })
  .strict()
  .refine(
    (v) =>
      v.ended_at !== undefined ||
      v.overall_rating !== undefined ||
      v.notes !== undefined,
    {
      message:
        "PATCH requires at least one of: ended_at, overall_rating, notes",
    },
  );
export type EndConversationRequest = z.infer<typeof EndConversationRequest>;

// 6.1 POST /api/v1/admin/login. Password-only shim per ADR-0008. The min
// length is just `1` so we accept whatever the operator set in env (dev may
// use a short string); the max stops a megabyte-of-junk DoS. Field name
// `password` is on the §C.1 redaction list so it never lands in logs.
export const AdminLoginRequest = z
  .object({
    password: z.string().min(1).max(256),
  })
  .strict();
export type AdminLoginRequest = z.infer<typeof AdminLoginRequest>;

// 6.2 GET /api/v1/admin/conversations query string. Cursor pagination plus
// the five admin filters spelled out in BIBLE §C.9 / PROMPTS 6.2. Every value
// arrives as a string from `URLSearchParams`; `z.coerce.number()` does the
// integer parsing for `limit` and `min_rating` so the handler stays unaware
// of the wire/typed split. `has_corrections` is the only field whose string
// form (`"true"` / `"false"`) maps to a JS boolean — we don't accept `"1"` /
// `"0"` because the cookie-gated admin UI emits exactly the canonical strings
// and a third value would make the audit-log payload ambiguous.
//
// `.strict()` rejects unknown keys so a stray query param (a stale dashboard
// link, a fuzz attempt) surfaces as a 400 instead of being silently dropped.
// The route's URL→object converter omits empty values, so `?scenario_id=`
// behaves like the absence of the field rather than failing the min-length
// check.
const LIST_CONVERSATIONS_DEFAULT_LIMIT = 25;
const LIST_CONVERSATIONS_MAX_LIMIT = 100;

export const ListConversationsQuery = z
  .object({
    cursor: z.string().min(1).max(2048).optional(),
    limit: z.coerce
      .number()
      .int()
      .min(1)
      .max(LIST_CONVERSATIONS_MAX_LIMIT)
      .default(LIST_CONVERSATIONS_DEFAULT_LIMIT),
    scenario_id: z.string().min(1).max(64).optional(),
    min_rating: z.coerce.number().int().min(1).max(5).optional(),
    has_corrections: z
      .enum(["true", "false"])
      .optional()
      .transform((v) => (v === undefined ? undefined : v === "true")),
    tester_name: z.string().min(1).max(255).optional(),
    from: z.iso.datetime({ offset: true }).optional(),
    to: z.iso.datetime({ offset: true }).optional(),
  })
  .strict();
export type ListConversationsQuery = z.infer<typeof ListConversationsQuery>;

// Convenience: format a ZodError into a stable shape that matches the agent's
// error envelope (BIBLE §C / ADR-0003). Route handlers can return this as
// the body of a 400 without each one re-implementing the mapping.
type FormattedIssue = { path: string; message: string };
export function formatZodIssues(err: z.ZodError): FormattedIssue[] {
  return err.issues.map((issue) => ({
    path: issue.path.join("."),
    message: issue.message,
  }));
}
