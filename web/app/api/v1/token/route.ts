// =============================================================================
// Callidate web — POST /api/v1/token (BIBLE §C.9; PROMPTS Phase 5.3).
//
// Mints a LiveKit access token for a tester to join their voice room. Side
// effect: a `conversations` row is INSERTed before the token is issued, so
// the agent can resolve `conversation_id` from the participant metadata at
// room-join time (BIBLE §C.6).
//
// Idempotency — BIBLE §C.9. `Idempotency-Key` header is honoured:
//   * First request with key X → mint + store the response under X.
//   * Repeat with same X + same body → return the stored response verbatim
//     (no new DB row, no new LiveKit token). Phase 8.2 upgrades this LRU to
//     a Postgres-backed table with the spec's 24h TTL.
//
// Rate limit — `enforceRateLimit` is a no-op in dev (RATE_LIMIT_ENABLED=false).
// Bucket key fingerprints `route + ip + tester_name` so a single noisy
// tester can't drown out the rest of the dev box.
//
// Errors — every non-2xx response follows ADR-0003's `{error: {...}}` envelope.
// =============================================================================

import { headers } from "next/headers";
import type { NextRequest } from "next/server";

import { withLogger, getRequestLogger } from "@/lib/logger";
import { TokenRequest, formatZodIssues } from "@/lib/validators";
import { apiError, apiOk } from "@/lib/errors";
import {
  createConversation,
  getScenario,
  placeholderPromptHash,
} from "@/lib/db";
import { mintAccessToken } from "@/lib/livekit";
import {
  lookupIdempotent,
  storeIdempotent,
  type IdempotencyLookupInput,
} from "@/lib/idempotency";
import { enforceRateLimit } from "@/lib/ratelimit";

export const dynamic = "force-dynamic"; // request-scoped — never cache.
export const runtime = "nodejs"; // pg + livekit-server-sdk need node, not edge.

const ROUTE = "/api/v1/token";
const METHOD = "POST";

interface TokenResponseBody {
  token: string;
  room: string;
  conversation_id: string;
  livekit_url: string;
}

function clientIp(h: Headers): string {
  // x-forwarded-for is the standard header in front of an HTTP proxy
  // (Caddy in prod per BIBLE §B.2). NextRequest.ip was removed in Next 15;
  // we read x-real-ip too for environments that set only that header,
  // then fall back to a sentinel so the rate-limit key is still defined.
  const fwd = h.get("x-forwarded-for");
  if (fwd) return fwd.split(",")[0].trim();
  const real = h.get("x-real-ip");
  if (real) return real.trim();
  return "0.0.0.0";
}

async function readJsonBody(req: NextRequest): Promise<unknown> {
  try {
    return await req.json();
  } catch {
    return undefined;
  }
}

export const POST = withLogger(async (req: NextRequest) => {
  const log = getRequestLogger();
  const h = await headers();

  const body = await readJsonBody(req);
  if (body === undefined) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "Request body is not valid JSON.",
    });
  }

  const parsed = TokenRequest.safeParse(body);
  if (!parsed.success) {
    return apiError({
      code: "VALIDATION_ERROR",
      message: "TokenRequest failed validation.",
      details: { issues: formatZodIssues(parsed.error) },
    });
  }
  const { tester_name, scenario_id } = parsed.data;

  // Rate limit — `enforceRateLimit` no-ops unless RATE_LIMIT_ENABLED=true.
  const rl = enforceRateLimit({
    key: `${ROUTE}:${clientIp(h)}:${tester_name}`,
  });
  if (!rl.allowed) {
    return apiError({
      code: "RATE_LIMITED",
      message: "Too many token mint requests; slow down.",
      details: { retry_after_s: rl.retryAfterSeconds },
      headers: { "Retry-After": String(rl.retryAfterSeconds) },
    });
  }

  // Idempotency-Key — same key + same body returns the stored response.
  // If the header is absent we mint a fresh token every call (per RFC draft).
  const idempotencyKey = h.get("idempotency-key");
  const idemInput: IdempotencyLookupInput | undefined =
    idempotencyKey && idempotencyKey.length > 0
      ? { idempotencyKey, method: METHOD, route: ROUTE, body: parsed.data }
      : undefined;

  if (idemInput) {
    const hit = lookupIdempotent(idemInput);
    if (hit) {
      log.info(
        { idempotency_key: idempotencyKey, route: ROUTE },
        "idempotent.hit",
      );
      return apiOk(hit.body as TokenResponseBody, { status: hit.status });
    }
  }

  // Verify the scenario exists before allocating DB + LiveKit resources.
  const scenario = await getScenario(scenario_id);
  if (!scenario) {
    return apiError({
      code: "NOT_FOUND",
      message: `scenario "${scenario_id}" not found`,
      details: { resource_id: scenario_id },
    });
  }

  // Insert the conversation row and mint the token. If LiveKit secrets are
  // missing the mint throws; we catch and map to UPSTREAM_ERROR rather than
  // letting the unhandled exception leak its message via the default 500.
  const modelVersion = process.env.OLLAMA_MODEL ?? "gemma4:e4b";

  let conversationId: string;
  let livekitRoom: string;
  try {
    // The brief: `livekit_room` (= `room_<conv_id>`). Generating the UUID on
    // the web side (rather than letting the DB default produce one) keeps
    // the id we pass to LiveKit's room grant and the id we persist on the
    // conversations row strictly equal — no off-by-one between
    // `room_${returned_id}` and `room_${client_id}`.
    conversationId = crypto.randomUUID();
    livekitRoom = `room_${conversationId}`;

    await createConversation({
      id: conversationId,
      scenarioId: scenario_id,
      testerName: tester_name,
      modelVersion,
      livekitRoom,
    });

    log.info(
      {
        conversation_id: conversationId,
        scenario_id,
        prompt_version: placeholderPromptHash(scenario_id),
        model_version: modelVersion,
        route: ROUTE,
      },
      "conversation.created",
    );
  } catch (err) {
    log.error({ err, route: ROUTE }, "conversation.create_failed");
    return apiError({
      code: "INTERNAL_ERROR",
      message: "Could not create conversation row.",
    });
  }

  let mint;
  try {
    mint = await mintAccessToken({
      identity: conversationId,
      room: livekitRoom,
      displayName: tester_name,
      metadata: {
        scenario_id,
        tester_name,
        conversation_id: conversationId,
      },
    });
  } catch (err) {
    log.error({ err, route: ROUTE }, "livekit.token.mint_failed");
    return apiError({
      code: "UPSTREAM_ERROR",
      message: "LiveKit access-token mint failed.",
    });
  }

  const responseBody: TokenResponseBody = {
    token: mint.token,
    room: mint.room,
    conversation_id: conversationId,
    livekit_url: mint.livekit_url,
  };
  if (idemInput) {
    storeIdempotent(idemInput, { status: 200, body: responseBody });
  }
  return apiOk(responseBody);
});

// Any non-POST method returns the ADR-0003 envelope with 405. Returning an
// explicit handler here (instead of relying on Next's default) lets us emit
// `Allow: POST` for compliance.
async function methodNotAllowed(): Promise<Response> {
  return apiError({
    code: "VALIDATION_ERROR",
    message: "Only POST is supported on /api/v1/token.",
    status: 405,
    headers: { Allow: "POST" },
  });
}

export const GET = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;
