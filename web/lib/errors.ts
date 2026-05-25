// =============================================================================
// Callidate web — error codes + envelope serializer (ADR-0003, BIBLE §C.2).
//
// Mirrors the closed vocabulary in `agent/app/errors.py`. Both sides must
// stay aligned — the planned Phase 5.2 parity test (`__tests__/unit/
// errors.test.ts`) will assert the TS union equals the Python set so a new
// code on either side requires touching both in the same PR.
//
// Wire shape:
//   { "error": { "code": "...", "message": "...", "request_id": "...",
//                "details": { ... }? } }
// =============================================================================

import { headers } from "next/headers";

export const ERROR_CODES = [
  "VALIDATION_ERROR",
  "NOT_FOUND",
  "IDEMPOTENCY_KEY_CONFLICT",
  "RATE_LIMITED",
  "UNAUTHENTICATED",
  "FORBIDDEN",
  "SARVAM_STT_TIMEOUT",
  "SARVAM_TTS_TIMEOUT",
  "LLM_TIMEOUT",
  "UPSTREAM_ERROR",
  "INTERNAL_ERROR",
] as const;
export type ErrorCode = (typeof ERROR_CODES)[number];

export interface ErrorEnvelopeDetails {
  // Closed shape per ADR-0003: issues for VALIDATION_ERROR, resource_id for NOT_FOUND,
  // retry_after_s for RATE_LIMITED. Anything else MUST NOT appear.
  issues?: Array<{ path: string; message: string }>;
  resource_id?: string;
  retry_after_s?: number;
}

export interface ErrorEnvelope {
  error: {
    code: ErrorCode;
    message: string;
    request_id: string;
    details?: ErrorEnvelopeDetails;
  };
}

const STATUS_BY_CODE: Record<ErrorCode, number> = {
  VALIDATION_ERROR: 400,
  NOT_FOUND: 404,
  IDEMPOTENCY_KEY_CONFLICT: 409,
  RATE_LIMITED: 429,
  UNAUTHENTICATED: 401,
  FORBIDDEN: 403,
  SARVAM_STT_TIMEOUT: 504,
  SARVAM_TTS_TIMEOUT: 504,
  LLM_TIMEOUT: 504,
  UPSTREAM_ERROR: 502,
  INTERNAL_ERROR: 500,
};

export function statusForCode(code: ErrorCode): number {
  return STATUS_BY_CODE[code];
}

// ADR-0003 caps message at 280 chars to keep envelopes compact and prevent
// accidental dumping of raw exception text.
const MAX_MESSAGE_LEN = 280;
function truncateMessage(message: string): string {
  if (message.length <= MAX_MESSAGE_LEN) return message;
  return `${message.slice(0, MAX_MESSAGE_LEN - 1)}…`;
}

async function resolveRequestId(): Promise<string> {
  // `proxy.ts` always stamps `x-request-id` on the request headers. Reading
  // it via `headers()` gives the same id the response carries.
  const h = await headers();
  const fromHeader = h.get("x-request-id");
  return fromHeader && fromHeader.length > 0 ? fromHeader : crypto.randomUUID();
}

export interface ApiErrorInput {
  code: ErrorCode;
  message: string;
  details?: ErrorEnvelopeDetails;
  /** Override the status (rare — only when the default mapping doesn't fit). */
  status?: number;
  /** Additional response headers (e.g. `Retry-After`). */
  headers?: Record<string, string>;
}

export async function apiError(input: ApiErrorInput): Promise<Response> {
  const requestId = await resolveRequestId();
  const status = input.status ?? statusForCode(input.code);
  const envelope: ErrorEnvelope = {
    error: {
      code: input.code,
      message: truncateMessage(input.message),
      request_id: requestId,
      ...(input.details ? { details: input.details } : {}),
    },
  };
  return Response.json(envelope, {
    status,
    headers: {
      "X-Request-Id": requestId,
      "Content-Type": "application/json",
      ...input.headers,
    },
  });
}

// Convenience for 2xx responses — guarantees the X-Request-Id header echoes
// back so the browser can correlate without the route handler having to
// remember to set it.
export async function apiOk<T>(body: T, init?: ResponseInit): Promise<Response> {
  const requestId = await resolveRequestId();
  const headerInit = new Headers(init?.headers);
  if (!headerInit.has("X-Request-Id")) headerInit.set("X-Request-Id", requestId);
  if (!headerInit.has("Content-Type"))
    headerInit.set("Content-Type", "application/json");
  return new Response(JSON.stringify(body), {
    status: init?.status ?? 200,
    headers: headerInit,
  });
}
