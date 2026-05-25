// =============================================================================
// Callidate web — VoiceRoom (BIBLE §B.1, §H.6 / Phase 5.5).
//
// Owns the browser side of the WebRTC voice loop: ask for the mic, mount the
// LiveKit room, render the agent's audio, and offer mute + End controls. The
// transcript pane + per-turn feedback widget land in 5.6/5.7 — this component
// is intentionally audio-only.
//
// Permission gate (BIBLE §H.6 row "Mic permission denied"). We ask for the
// mic *before* mounting LiveKitRoom so the user sees a friendly Callidate
// dialog (not a bare LiveKit error toast) on first run, and a clear set of
// reset instructions when the OS prompt was previously dismissed. We do a
// dry-run `getUserMedia` → immediately release the stream → let LiveKit
// re-acquire the device on connect. The permission grant survives the gap
// in every supported browser.
//
// Disconnect handling (BIBLE §H.6 rows "Tab closed mid-turn" / "Multi-tab
// same tester"). CLIENT_INITIATED disconnects are silent (the user clicked
// End); every other reason surfaces a toast and routes home. The agent
// (Phase 4.x) is what actually closes the conversations row on its end —
// the browser's job is only to leave cleanly and tell the user.
//
// CSS: `@livekit/components-styles` is the SDK's base stylesheet — needed
// for the embedded media element layout. Importing it here (a client
// component) keeps the global stylesheet free of widget-specific rules.
// =============================================================================
"use client";

import "@livekit/components-styles";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { toast } from "sonner";
import {
  LiveKitRoom,
  RoomAudioRenderer,
  StartAudio,
  useConnectionState,
  useDisconnectButton,
  useTrackToggle,
} from "@livekit/components-react";
import {
  ConnectionState,
  DisconnectReason,
  MediaDeviceFailure,
  Track,
} from "livekit-client";
import { MicIcon, MicOffIcon, PhoneOffIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { TranscriptLive } from "@/components/TranscriptLive";
import {
  EndRatingModal,
  type EndRatingPayload,
} from "@/components/EndRatingModal";

// -----------------------------------------------------------------------------
// Public API
// -----------------------------------------------------------------------------

export interface VoiceRoomProps {
  /** Short-lived LiveKit JWT minted by POST /api/v1/token (Phase 5.3). */
  token: string;
  /** The room name the JWT was scoped to (`room_<conversation_id>`). */
  room: string;
  /** Conversation id, surfaced in the header for support / log grep. */
  conversationId: string;
  /** Browser-facing LiveKit URL from the token response (or the env). */
  serverUrl: string;
}

// -----------------------------------------------------------------------------
// Browser-detection helper — exported so the unit suite can pin the wording
// without spinning up a real userAgent string in jsdom.
// -----------------------------------------------------------------------------

export type BrowserFamily = "chromium" | "firefox" | "safari" | "other";

export function detectBrowserFamily(userAgent: string): BrowserFamily {
  // Order matters: Edge contains "Chrome", Chrome on iOS contains "Safari", etc.
  if (/Firefox\//i.test(userAgent)) return "firefox";
  if (/Edg\/|Chrome\/|Chromium\//i.test(userAgent)) return "chromium";
  if (/Safari\//i.test(userAgent)) return "safari";
  return "other";
}

export function micResetInstructions(family: BrowserFamily): string {
  switch (family) {
    case "chromium":
      return "Click the tune / camera icon at the right of the address bar → Microphone → Allow, then reload this page.";
    case "firefox":
      return "Click the padlock icon at the left of the address bar → Permissions → clear the blocked microphone entry, then reload this page.";
    case "safari":
      return "Safari menu → Settings for This Website… → set Microphone to Allow, then reload this page.";
    case "other":
      return "Open your browser's site permissions for localhost and re-allow the microphone, then reload this page.";
  }
}

// -----------------------------------------------------------------------------
// Permission gate — runs before LiveKitRoom mounts.
// -----------------------------------------------------------------------------

type MicState =
  | { phase: "idle" }
  | { phase: "requesting" }
  | { phase: "granted" }
  | { phase: "denied" }
  | { phase: "unavailable"; message: string };

async function requestMicrophone(): Promise<MicState> {
  if (
    typeof navigator === "undefined" ||
    typeof navigator.mediaDevices?.getUserMedia !== "function"
  ) {
    return {
      phase: "unavailable",
      message:
        "This browser does not expose microphone access. Use a recent Chrome, Edge, Firefox, or Safari build.",
    };
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    // Stop the dry-run tracks so LiveKit can re-acquire the device cleanly.
    stream.getTracks().forEach((t) => t.stop());
    return { phase: "granted" };
  } catch (err) {
    const name = err instanceof Error ? err.name : "";
    if (name === "NotAllowedError" || name === "SecurityError") {
      return { phase: "denied" };
    }
    if (name === "NotFoundError" || name === "OverconstrainedError") {
      return {
        phase: "unavailable",
        message:
          "No microphone was found on this device. Plug one in and reload the page.",
      };
    }
    return {
      phase: "unavailable",
      message:
        err instanceof Error
          ? `Could not access the microphone: ${err.message}`
          : "Could not access the microphone.",
    };
  }
}

function MicGate({ onGranted }: { onGranted: () => void }) {
  const [state, setState] = useState<MicState>({ phase: "idle" });
  const browser = useMemo<BrowserFamily>(
    () =>
      typeof navigator !== "undefined"
        ? detectBrowserFamily(navigator.userAgent)
        : "other",
    [],
  );

  const ask = useCallback(async () => {
    setState({ phase: "requesting" });
    const next = await requestMicrophone();
    setState(next);
    if (next.phase === "granted") onGranted();
  }, [onGranted]);

  const heading =
    state.phase === "denied"
      ? "Microphone is blocked"
      : state.phase === "unavailable"
        ? "Microphone unavailable"
        : "Allow microphone access";

  const description =
    state.phase === "denied"
      ? "Callidate cannot start the conversation without microphone audio. Re-enable it in your browser settings:"
      : state.phase === "unavailable"
        ? state.message
        : "Callidate needs your microphone to hold a five-minute Hinglish conversation. Audio is recorded for evaluation per the consent shown when you started.";

  return (
    <section
      aria-live="polite"
      className="bg-card text-card-foreground flex w-full max-w-md flex-col gap-4 rounded-xl p-6 ring-1 ring-foreground/10"
    >
      <h2 className="text-xl font-semibold tracking-tight">{heading}</h2>
      <p className="text-muted-foreground text-sm">{description}</p>
      {state.phase === "denied" ? (
        <p className="bg-muted text-muted-foreground rounded-lg p-3 text-sm">
          {micResetInstructions(browser)}
        </p>
      ) : null}
      <div className="flex gap-2">
        {state.phase === "unavailable" ? null : (
          <Button
            type="button"
            onClick={ask}
            disabled={state.phase === "requesting"}
          >
            <MicIcon />
            {state.phase === "requesting"
              ? "Requesting…"
              : state.phase === "denied"
                ? "Retry"
                : "Allow microphone"}
          </Button>
        )}
      </div>
    </section>
  );
}

// -----------------------------------------------------------------------------
// Connection badge / mute toggle / end button — children of LiveKitRoom.
// -----------------------------------------------------------------------------

function StatusBadge() {
  const state = useConnectionState();
  const label =
    state === ConnectionState.Connected
      ? "Connected"
      : state === ConnectionState.Connecting
        ? "Connecting…"
        : state === ConnectionState.Reconnecting ||
            state === ConnectionState.SignalReconnecting
          ? "Reconnecting…"
          : "Disconnected";
  // Variants align with the visual urgency: connected = ghost (calm), the
  // two transient states = secondary (notice), disconnected = destructive.
  const variant =
    state === ConnectionState.Connected
      ? "outline"
      : state === ConnectionState.Disconnected
        ? "destructive"
        : "secondary";
  return (
    <Badge variant={variant} aria-live="polite" data-testid="status-badge">
      {label}
    </Badge>
  );
}

function MicToggleButton() {
  const { toggle, enabled, pending } = useTrackToggle({
    source: Track.Source.Microphone,
  });
  return (
    <Button
      type="button"
      variant={enabled ? "outline" : "destructive"}
      onClick={() => toggle()}
      disabled={pending}
      aria-pressed={!enabled}
      aria-label={enabled ? "Mute microphone" : "Unmute microphone"}
    >
      {enabled ? <MicIcon /> : <MicOffIcon />}
      {enabled ? "Mute" : "Unmute"}
    </Button>
  );
}

interface EndConversationButtonProps {
  /** Fires alongside the LiveKit disconnect so the parent can open the
   *  rating modal. Runs first so React state is queued before LiveKit's
   *  onDisconnected callback resolves. */
  onEndClicked: () => void;
  /** Forced disabled state — true while the rating PATCH is in flight so
   *  the user can't re-trigger the disconnect / modal cycle. */
  disabled?: boolean;
}

function EndConversationButton({
  onEndClicked,
  disabled,
}: EndConversationButtonProps) {
  // `stopTracks: true` releases the mic on disconnect so the OS recording
  // indicator clears immediately (a Chrome quirk if you don't).
  const { buttonProps } = useDisconnectButton({ stopTracks: true });
  return (
    <Button
      type="button"
      variant="destructive"
      onClick={(e) => {
        onEndClicked();
        buttonProps.onClick?.(e);
      }}
      disabled={disabled || buttonProps.disabled}
    >
      <PhoneOffIcon />
      End Conversation
    </Button>
  );
}

// -----------------------------------------------------------------------------
// Disconnect reason → user-facing copy. CLIENT_INITIATED returns null so the
// happy-path End button stays silent.
// -----------------------------------------------------------------------------

export function describeDisconnect(reason?: DisconnectReason): string | null {
  switch (reason) {
    case undefined:
    case DisconnectReason.CLIENT_INITIATED:
      return null;
    case DisconnectReason.DUPLICATE_IDENTITY:
      return "Another tab joined this conversation. This one has been disconnected.";
    case DisconnectReason.SERVER_SHUTDOWN:
      return "The voice server is restarting. Please start a new conversation.";
    case DisconnectReason.PARTICIPANT_REMOVED:
    case DisconnectReason.ROOM_DELETED:
      return "The conversation was ended by the server.";
    case DisconnectReason.JOIN_FAILURE:
      return "Could not join the voice room. Check your network and try again.";
    case DisconnectReason.MIGRATION:
    case DisconnectReason.STATE_MISMATCH:
    case DisconnectReason.SIGNAL_CLOSE:
    case DisconnectReason.ROOM_CLOSED:
      return "Lost connection to the voice room. Please start a new conversation.";
    default:
      return "Lost connection to the voice room. Please start a new conversation.";
  }
}

function describeMediaDeviceFailure(
  failure: MediaDeviceFailure | undefined,
): string {
  switch (failure) {
    case MediaDeviceFailure.PermissionDenied:
      return "Microphone permission was revoked mid-call. Re-allow it in your browser settings.";
    case MediaDeviceFailure.NotFound:
      return "Lost access to the microphone. Plug one in and start a new conversation.";
    case MediaDeviceFailure.DeviceInUse:
      return "Another app is using the microphone. Close it and try again.";
    default:
      return "Microphone is unavailable. Start a new conversation.";
  }
}

// -----------------------------------------------------------------------------
// Top-level component.
// -----------------------------------------------------------------------------

// `phase` tracks the End flow. `active` is the normal in-call state;
// `rating` shows the modal after the user has clicked End and LiveKit has
// disconnected; `submitting` flips during the PATCH so the buttons disable.
type EndFlowPhase = "active" | "rating" | "submitting";

interface ApiErrorEnvelope {
  error?: { message?: string };
}

// Internal helper: PATCH the conversations row. Returns true on 2xx so the
// parent can decide whether to surface a success toast.
async function patchConversation(
  conversationId: string,
  body: Record<string, unknown>,
): Promise<{ ok: true } | { ok: false; message: string }> {
  let res: Response;
  try {
    res = await fetch(`/api/v1/conversations/${conversationId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch (err) {
    return {
      ok: false,
      message: err instanceof Error ? err.message : "Network error.",
    };
  }
  if (res.ok) return { ok: true };
  let message = `${res.status} ${res.statusText || "request failed"}`;
  try {
    const env = (await res.json()) as ApiErrorEnvelope;
    if (env?.error?.message) message = env.error.message;
  } catch {
    /* leave default */
  }
  return { ok: false, message };
}

export function VoiceRoom({
  token,
  room,
  conversationId,
  serverUrl,
}: VoiceRoomProps) {
  const router = useRouter();
  const [granted, setGranted] = useState(false);
  const [phase, setPhase] = useState<EndFlowPhase>("active");

  // `endClickedRef` lets the LiveKit `onDisconnected` callback distinguish
  // "user clicked End" (modal owns navigation) from "LiveKit dropped us"
  // (toast + immediate redirect). The ref is more reliable than `phase`
  // here because LiveKit may fire the callback in the same tick the state
  // update was queued.
  const endClickedRef = useRef(false);
  // `endedAtSentRef` is the "already PATCHed `ended_at` once" flag. Set by
  // both the modal flow and the beforeunload beacon so we don't double-fire
  // when the user submits the modal and then the navigation away from /room
  // also queues the unload listener.
  const endedAtSentRef = useRef(false);

  const goHome = useCallback(() => {
    router.replace("/");
  }, [router]);

  const submitRating = useCallback(
    async (payload: EndRatingPayload) => {
      setPhase("submitting");
      const result = await patchConversation(conversationId, {
        ended_at: new Date().toISOString(),
        overall_rating: payload.rating,
        ...(payload.notes !== null ? { notes: payload.notes } : {}),
      });
      endedAtSentRef.current = true;
      if (result.ok) {
        toast.success("Thanks!");
      } else {
        toast.error(result.message);
      }
      goHome();
    },
    [conversationId, goHome],
  );

  const skipRating = useCallback(async () => {
    setPhase("submitting");
    // Best-effort PATCH — the user declined to rate; we still stamp
    // ended_at so the row isn't stuck open forever. Failures don't toast
    // because the user wasn't promised any feedback for the skip path.
    await patchConversation(conversationId, {
      ended_at: new Date().toISOString(),
    });
    endedAtSentRef.current = true;
    goHome();
  }, [conversationId, goHome]);

  const handleEndClicked = useCallback(() => {
    endClickedRef.current = true;
    setPhase("rating");
  }, []);

  const handleDisconnected = useCallback(
    (reason?: DisconnectReason) => {
      // User-initiated End: the modal owns the next move (PATCH + nav).
      // Stay put so the modal stays mounted on /room.
      if (endClickedRef.current) return;
      const message = describeDisconnect(reason);
      if (message) toast.error(message);
      goHome();
    },
    [goHome],
  );

  const handleError = useCallback(
    (error: Error) => {
      toast.error(
        error.message ||
          "Voice room error. Please start a new conversation.",
      );
      goHome();
    },
    [goHome],
  );

  const handleMediaDeviceFailure = useCallback(
    (failure?: MediaDeviceFailure) => {
      toast.error(describeMediaDeviceFailure(failure));
    },
    [],
  );

  // Tab-close beacon (BIBLE §H.6 "Tab closed mid-turn"). On `beforeunload`
  // we PATCH `{ended_at}` with `fetch({ keepalive: true })`. We deliberately
  // do NOT use `navigator.sendBeacon` despite the name — sendBeacon is
  // POST-only by spec, and our route is PATCH for semantic clarity. fetch
  // with `keepalive: true` is the modern equivalent of sendBeacon and
  // supports arbitrary methods, so the browser still flushes the request
  // even as the page is unloading.
  //
  // `endedAtSentRef` guards against double-fire: a successful modal submit
  // already stamped `ended_at`, and `router.replace("/")` will not trigger
  // beforeunload (internal nav), but a hard reload or close on top of the
  // submit must not overwrite the earlier timestamp.
  useEffect(() => {
    if (!granted) return;
    const onBeforeUnload = () => {
      if (endedAtSentRef.current) return;
      endedAtSentRef.current = true;
      try {
        fetch(`/api/v1/conversations/${conversationId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ended_at: new Date().toISOString() }),
          keepalive: true,
        });
      } catch {
        // Page is unloading — nothing we can do if the dispatch fails.
      }
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [granted, conversationId]);

  if (!granted) {
    return (
      <main className="flex flex-1 flex-col items-center justify-center gap-6 p-6">
        <MicGate onGranted={() => setGranted(true)} />
      </main>
    );
  }

  const submitting = phase === "submitting";

  return (
    <>
      <LiveKitRoom
        token={token}
        serverUrl={serverUrl}
        audio
        video={false}
        connect
        onDisconnected={handleDisconnected}
        onError={handleError}
        onMediaDeviceFailure={handleMediaDeviceFailure}
        className="flex flex-1 flex-col"
      >
        <RoomAudioRenderer />
        {/* Two-column layout (Phase 5.6): controls on the left, live
            transcript on the right. Stacks on small screens so the
            conversation copy never sits below the fold on mobile. */}
        <main className="mx-auto flex w-full max-w-5xl flex-1 flex-col gap-6 p-6 md:grid md:grid-cols-[minmax(0,28rem)_minmax(0,1fr)] md:items-start">
          <section className="bg-card text-card-foreground flex w-full flex-col gap-5 rounded-xl p-6 ring-1 ring-foreground/10">
            <header className="flex items-center justify-between gap-3">
              <div className="flex flex-col gap-1">
                <h1 className="text-xl font-semibold tracking-tight">
                  Voice room
                </h1>
                <p className="text-muted-foreground text-xs font-mono break-all">
                  {conversationId}
                </p>
              </div>
              <StatusBadge />
            </header>
            <p className="text-muted-foreground text-sm">
              Speak naturally in Hinglish. The agent listens and replies turn
              by turn. Use Mute if you need a moment, or End when you&apos;re
              done.
            </p>
            <StartAudio
              label="Click to enable audio"
              className="bg-primary text-primary-foreground rounded-lg px-3 py-2 text-sm"
            />
            <div className="flex flex-wrap gap-2">
              <MicToggleButton />
              <EndConversationButton
                onEndClicked={handleEndClicked}
                disabled={phase !== "active"}
              />
            </div>
            <p className="text-muted-foreground text-xs">
              Room: <span className="font-mono break-all">{room}</span>
            </p>
          </section>
          <TranscriptLive />
        </main>
      </LiveKitRoom>
      <EndRatingModal
        open={phase === "rating" || phase === "submitting"}
        submitting={submitting}
        onSubmit={(payload) => {
          void submitRating(payload);
        }}
        onSkip={() => {
          void skipRating();
        }}
      />
    </>
  );
}
