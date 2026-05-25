// =============================================================================
// Callidate web — /room (Phase 5.5).
//
// 5.4 routed the picker → /room?token=…&room=…&conv=…. 5.5 mounts the
// LiveKitRoom client component using those params. We keep the page itself
// a server component (Next 16: `searchParams` is a Promise) so the client
// payload only ships the audio-loop code, and the params are normalized
// before they hit the React tree.
//
// `NEXT_PUBLIC_LIVEKIT_URL` is the browser-facing URL (BIBLE §C.3 — dev
// is `ws://localhost:7880`). We read it here and forward as a prop so the
// VoiceRoom client component does not have to import the env shim twice.
// =============================================================================

import Link from "next/link";

import { VoiceRoom } from "@/components/VoiceRoom";
import { Button } from "@/components/ui/button";

interface RoomSearchParams {
  token?: string;
  room?: string;
  conv?: string;
}

interface RoomPageProps {
  searchParams: Promise<RoomSearchParams>;
}

function MissingParams() {
  return (
    <main className="flex flex-1 flex-col items-center justify-center gap-6 p-6">
      <section className="bg-card text-card-foreground flex w-full max-w-md flex-col gap-4 rounded-xl p-6 ring-1 ring-foreground/10">
        <h1 className="text-xl font-semibold tracking-tight">
          Conversation link expired
        </h1>
        <p className="text-muted-foreground text-sm">
          This room URL is missing the token, room, or conversation id. Pick a
          scenario again to start a fresh conversation.
        </p>
        <Button nativeButton={false} render={<Link href="/" />}>Back to scenarios</Button>
      </section>
    </main>
  );
}

export default async function RoomPage({ searchParams }: RoomPageProps) {
  const params = await searchParams;
  const token = params.token?.trim() ?? "";
  const room = params.room?.trim() ?? "";
  const conv = params.conv?.trim() ?? "";

  if (!token || !room || !conv) return <MissingParams />;

  const serverUrl =
    process.env.NEXT_PUBLIC_LIVEKIT_URL?.trim() || "ws://localhost:7880";

  return (
    <VoiceRoom
      token={token}
      room={room}
      conversationId={conv}
      serverUrl={serverUrl}
    />
  );
}
