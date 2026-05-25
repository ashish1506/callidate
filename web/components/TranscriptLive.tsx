// =============================================================================
// Callidate web — TranscriptLive (BIBLE §B.1 / Phase 5.6).
//
// Subscribes to the LiveKit data channel on topic="transcript" and renders a
// rolling chat-style scroller of the latest 20 turns. The agent publishes
// one message per (turn_id, role) on each ``stt.completed`` / ``llm.completed``
// pipeline event — see ``agent/app/services/transcript_publisher.py``.
//
// Why a pure ``appendTranscriptTurn`` reducer (exported). The component lives
// behind the LiveKitRoom React context and is awkward to mount in jsdom; the
// unit test pins the rolling-window dedupe semantics on the reducer directly.
// A future refactor that lifts the state into a Zustand store can re-use the
// same reducer body without touching tests.
//
// Wire format (mirror of the agent-side ``TranscriptPublisher``):
//
//   { "type": "transcript", "role": "user" | "assistant",
//     "text": "...", "turn_id": "<uuid>" }
//
// Dedupe key. The same ``turn_id`` carries one user and one assistant
// bubble; we key bubbles by ``${turn_id}:${role}`` so a re-fire on the
// same key updates the text in place rather than appending a duplicate.
// =============================================================================
"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useDataChannel } from "@livekit/components-react";

import { FeedbackWidget } from "@/components/FeedbackWidget";
import { cn } from "@/lib/utils";

// -----------------------------------------------------------------------------
// Public types
// -----------------------------------------------------------------------------

export type TranscriptRole = "user" | "assistant";

export interface TranscriptTurn {
  turnId: string;
  role: TranscriptRole;
  text: string;
}

export interface TranscriptMessage {
  type: "transcript";
  role: TranscriptRole;
  text: string;
  turn_id: string;
}

// Rolling-window cap. Spec: "maintains rolling state of last 20 turns".
// 20 bubbles ≈ 10 full turns (user + assistant) which is enough scrollback
// for the 5-minute conversation budget without unbounded DOM growth.
const MAX_BUBBLES = 20;

// Topic on the data channel — mirror of the agent-side constant.
const TRANSCRIPT_TOPIC = "transcript";

const DECODER = new TextDecoder("utf-8");

// -----------------------------------------------------------------------------
// Pure helpers — exported for unit testing
// -----------------------------------------------------------------------------

/**
 * Merge an incoming transcript turn into the rolling window.
 *
 * Behaviour:
 *   - If a bubble with the same (turnId, role) exists, update its text in
 *     place — preserves chronological order while letting the agent
 *     re-publish a finalised text without creating duplicates.
 *   - Otherwise append. If the result exceeds ``maxBubbles`` (default 20),
 *     trim oldest-first.
 */
export function appendTranscriptTurn(
  prior: TranscriptTurn[],
  next: TranscriptTurn,
  maxBubbles: number = MAX_BUBBLES,
): TranscriptTurn[] {
  const idx = prior.findIndex(
    (b) => b.turnId === next.turnId && b.role === next.role,
  );
  if (idx >= 0) {
    const merged = prior.slice();
    merged[idx] = next;
    return merged;
  }
  const appended = [...prior, next];
  return appended.length > maxBubbles
    ? appended.slice(appended.length - maxBubbles)
    : appended;
}

/**
 * Decode + validate a data-channel payload as a ``TranscriptMessage``.
 *
 * Returns ``null`` on any malformed input — corrupt JSON, missing
 * fields, unknown role — so a future topic on the same channel cannot
 * surface as a stray bubble.
 */
export function parseTranscriptMessage(
  payload: Uint8Array,
): TranscriptMessage | null {
  let text: string;
  try {
    text = DECODER.decode(payload);
  } catch {
    return null;
  }
  let obj: unknown;
  try {
    obj = JSON.parse(text);
  } catch {
    return null;
  }
  if (!obj || typeof obj !== "object") return null;
  const candidate = obj as Record<string, unknown>;
  if (candidate.type !== "transcript") return null;
  if (candidate.role !== "user" && candidate.role !== "assistant") return null;
  if (typeof candidate.text !== "string") return null;
  if (typeof candidate.turn_id !== "string" || candidate.turn_id === "") {
    return null;
  }
  return {
    type: "transcript",
    role: candidate.role,
    text: candidate.text,
    turn_id: candidate.turn_id,
  };
}

// -----------------------------------------------------------------------------
// Component
// -----------------------------------------------------------------------------

export function TranscriptLive() {
  const [bubbles, setBubbles] = useState<TranscriptTurn[]>([]);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const handleMessage = useCallback((msg: { payload: Uint8Array }) => {
    const parsed = parseTranscriptMessage(msg.payload);
    if (!parsed) return;
    setBubbles((prior) =>
      appendTranscriptTurn(prior, {
        turnId: parsed.turn_id,
        role: parsed.role,
        text: parsed.text,
      }),
    );
  }, []);

  // ``useDataChannel(topic, ...)`` filters to messages with that topic; any
  // other topic on the same data channel is ignored by this subscriber.
  useDataChannel(TRANSCRIPT_TOPIC, handleMessage);

  // Auto-scroll on every update — the user sees the newest bubble without
  // having to track the scroll position by hand. Uses ``scrollTop`` rather
  // than ``scrollIntoView`` so a focused element inside a bubble does not
  // get pulled into view (which would steal focus mid-conversation).
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [bubbles]);

  return (
    <section
      aria-label="Live transcript"
      className="bg-card text-card-foreground flex h-full min-h-[24rem] w-full flex-col gap-3 rounded-xl p-6 ring-1 ring-foreground/10"
    >
      <header className="flex items-baseline justify-between">
        <h2 className="text-base font-semibold tracking-tight">Transcript</h2>
        <span
          className="text-muted-foreground text-xs uppercase tracking-wide"
          aria-hidden
        >
          Live
        </span>
      </header>
      <div
        ref={scrollRef}
        data-testid="transcript-scroller"
        className="flex flex-1 flex-col gap-2 overflow-y-auto pr-1"
      >
        {bubbles.length === 0 ? (
          <p className="text-muted-foreground text-sm">
            Your speech and the agent&apos;s replies will appear here as the
            conversation goes on.
          </p>
        ) : (
          bubbles.map((b) => <TranscriptBubble key={bubbleKey(b)} bubble={b} />)
        )}
      </div>
    </section>
  );
}

function bubbleKey(b: TranscriptTurn): string {
  return `${b.turnId}:${b.role}`;
}

function TranscriptBubble({ bubble }: { bubble: TranscriptTurn }) {
  const isUser = bubble.role === "user";
  return (
    <article
      data-role={bubble.role}
      className={cn(
        "flex max-w-[85%] flex-col gap-1.5 rounded-lg px-3 py-2 text-sm",
        isUser
          ? "bg-muted text-foreground self-end"
          : "bg-primary/10 text-foreground self-start",
      )}
    >
      <div className="text-muted-foreground text-[10px] font-semibold uppercase tracking-wide">
        {isUser ? "You" : "Agent"}
      </div>
      <p className="whitespace-pre-wrap break-words">{bubble.text}</p>
      {bubble.role === "assistant" && (
        // Phase 5.7 — per-assistant-turn feedback widget. Tester mode by
        // default; the admin detail view (Stage 6.3) renders a different
        // transcript shell with the admin-mode variant.
        <FeedbackWidget turnId={bubble.turnId} />
      )}
    </article>
  );
}
