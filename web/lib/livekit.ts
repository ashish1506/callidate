// =============================================================================
// Callidate web — LiveKit access-token minter (BIBLE §C.9).
//
// One small wrapper around `livekit-server-sdk`'s `AccessToken`. Lives in its
// own module so:
//   * env reads happen in one place (key + secret never leak into route code),
//   * the test suite can replace the minter with a deterministic fake by
//     mocking this module without having to stub the SDK,
//   * 5.5 (VoiceRoom component) can re-use the same `LIVEKIT_URL` resolver
//     if/when the API token endpoint moves servers.
//
// Grant policy (BIBLE §C.9 / §C.6 voice-room semantics):
//   * `roomJoin: true` — required when a room name is in the grant.
//   * `canPublish: true` — the tester must publish microphone audio.
//   * `canSubscribe: true` — the tester must hear the agent's TTS.
//   * `canPublishData: true` — Stage 5.6 will publish data messages
//     (`stt.completed` / `llm.completed`) for the transcript pane; granting
//     it now keeps the token stable across that change.
// Participant metadata carries `{scenario_id, tester_name, conversation_id}`
// — the agent reads it on `room.local_participant.metadata` at join time
// (Phase 3.x / BIBLE §C.6).
// =============================================================================

import { AccessToken } from "livekit-server-sdk";

const TOKEN_TTL_SECONDS = 30 * 60; // 30 minutes; matches BIBLE §C.6 max session.

function readSecret(name: string): string {
  const v = process.env[name];
  if (!v || v.trim() === "") {
    throw new Error(
      `${name} is required to mint a LiveKit token; set it in .env.`,
    );
  }
  return v;
}

export interface MintTokenInput {
  /** identity reported to LiveKit; we use `conversationId` so two browser
   *  tabs minting under the same tester_name don't collide on the room. */
  identity: string;
  room: string;
  displayName: string;
  metadata: {
    scenario_id: string;
    tester_name: string;
    conversation_id: string;
  };
}

export interface MintTokenResult {
  token: string;
  room: string;
  livekit_url: string;
}

export async function mintAccessToken(
  input: MintTokenInput,
): Promise<MintTokenResult> {
  const apiKey = readSecret("LIVEKIT_API_KEY");
  const apiSecret = readSecret("LIVEKIT_API_SECRET");

  const at = new AccessToken(apiKey, apiSecret, {
    identity: input.identity,
    name: input.displayName,
    ttl: TOKEN_TTL_SECONDS,
    metadata: JSON.stringify(input.metadata),
  });
  at.addGrant({
    room: input.room,
    roomJoin: true,
    canPublish: true,
    canSubscribe: true,
    canPublishData: true,
  });

  const token = await at.toJwt();

  // `NEXT_PUBLIC_LIVEKIT_URL` is the browser-facing URL (BIBLE §C.3 — dev
  // resolves to `ws://localhost:7880`; prod is `wss://livekit.example.com`).
  // `LIVEKIT_URL` is in-cluster and not what the browser should ever see;
  // we return the public form so the client side can use the response
  // directly without an extra env read.
  const publicUrl =
    process.env.NEXT_PUBLIC_LIVEKIT_URL?.trim() ||
    process.env.LIVEKIT_URL?.trim() ||
    "ws://localhost:7880";

  return { token, room: input.room, livekit_url: publicUrl };
}
