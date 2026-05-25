// =============================================================================
// Callidate web — admin conversation detail view (Phase 6.3; ADR-0010).
//
// Client component that renders the data the server page fetched via
// ``loadConversationDetail``. The server-side load already wrote the
// ``view_conversation`` audit row (BIBLE §D.9), so this component is pure
// presentation + interactive curation:
//
//   * Top: a conversation-level "include in training" toggle. Flipping it
//     OFF reveals an ``excluded_reason`` textarea; Save is disabled until
//     the reason has at least one non-whitespace character (matches the
//     §D CHECK constraint).
//   * Per turn: a card with timing chips, audio elements (signed URLs
//     come down with the load — 15-minute TTL), transcripts (with the
//     admin-corrected text shown in green underneath the strike-through
//     original when an admin correction exists), a tester-rating chip if
//     the tester left feedback, and the admin ``FeedbackWidget`` in
//     admin mode for the new rating + tag + correction + note.
//
// Why optimistic UI here too. The toggles are HTTP-roundtripping mutations
// that should feel snappy; the FeedbackWidget already implements the same
// pattern, so the toggle wrappers mirror it for consistency.
// =============================================================================
"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Separator } from "@/components/ui/separator";
import {
  FeedbackWidget,
  submitAdminFeedback,
  type FeedbackRating,
  type FeedbackTag,
  type TurnFeedback,
} from "@/components/FeedbackWidget";
import type {
  ConversationDetail,
  TurnDetailRow,
  TurnFeedbackRow,
} from "@/lib/admin-conversation-detail";

// -----------------------------------------------------------------------------
// Public API.
// -----------------------------------------------------------------------------

export interface ConversationDetailViewProps {
  detail: ConversationDetail;
}

// IST formatter — Callidate's team is in India and rows display in local
// time (the wire format remains ISO).
const IST_FORMATTER = new Intl.DateTimeFormat("en-IN", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "Asia/Kolkata",
});

function formatTimestamp(iso: string | null): string {
  if (iso === null) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : IST_FORMATTER.format(d);
}

function fmtMs(value: number | null): string {
  return value === null ? "—" : `${value} ms`;
}

// -----------------------------------------------------------------------------
// Conversation-level toggle.
// -----------------------------------------------------------------------------

interface ConversationIncludeToggleProps {
  conversationId: string;
  initialInclude: boolean;
  initialReason: string | null;
}

function ConversationIncludeToggle({
  conversationId,
  initialInclude,
  initialReason,
}: ConversationIncludeToggleProps) {
  const [include, setInclude] = useState<boolean>(initialInclude);
  const [reason, setReason] = useState<string>(initialReason ?? "");
  const [saving, setSaving] = useState(false);
  // ``draftInclude`` lets the user *consider* turning the flag off without
  // immediately committing — the textarea appears the moment they
  // un-check, and Save is disabled until the reason has a real value.
  const [draftInclude, setDraftInclude] = useState<boolean>(initialInclude);

  const dirty =
    draftInclude !== include ||
    (draftInclude === false && reason.trim() !== (initialReason ?? "").trim());

  const trimmedReason = reason.trim();
  const canSave =
    !saving &&
    dirty &&
    (draftInclude === true || trimmedReason.length > 0);

  async function save() {
    setSaving(true);
    try {
      const res = await fetch(
        `/api/v1/admin/conversations/${conversationId}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            include_in_training: draftInclude,
            // Always send the reason even when going ON — empty string
            // collapses to "no change" on the agent side because the §D
            // CHECK only fires when include=false.
            excluded_reason: draftInclude ? null : trimmedReason,
          }),
        },
      );
      if (!res.ok) {
        const body = (await res.json().catch(() => ({}))) as {
          error?: { message?: string };
        };
        throw new Error(body.error?.message ?? `HTTP ${res.status}`);
      }
      setInclude(draftInclude);
      toast.success("Conversation curation saved.");
    } catch (err) {
      toast.error(
        err instanceof Error ? err.message : "Could not save conversation toggle.",
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <section
      data-testid="conversation-include-section"
      className="rounded-lg border border-foreground/10 bg-card p-4"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h2 className="text-sm font-semibold tracking-tight">
            Include this conversation in training
          </h2>
          <p className="text-muted-foreground text-xs">
            Off-script, out-of-policy, or tester-gamed conversations should
            be excluded — reviewers must capture the reason for the
            audit&nbsp;trail.
          </p>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={draftInclude}
            onChange={(e) => setDraftInclude(e.target.checked)}
            disabled={saving}
            data-testid="conversation-include-checkbox"
          />
          <span>Include</span>
        </label>
      </div>

      {!draftInclude && (
        <div className="mt-3 flex flex-col gap-1.5">
          <Label htmlFor="excluded-reason">Excluded reason</Label>
          <Textarea
            id="excluded-reason"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="Why is this conversation being excluded from training?"
            rows={2}
            maxLength={2048}
            disabled={saving}
            data-testid="conversation-excluded-reason"
          />
        </div>
      )}

      <div className="mt-3 flex items-center justify-end gap-2">
        {dirty && (
          <span className="text-muted-foreground text-xs">unsaved changes</span>
        )}
        <Button
          type="button"
          onClick={() => {
            void save();
          }}
          disabled={!canSave}
          size="sm"
          data-testid="conversation-include-save"
        >
          {saving ? "Saving…" : "Save"}
        </Button>
      </div>

      {!include && initialReason && (
        <p className="text-muted-foreground mt-2 text-xs">
          Currently excluded — reason on record: <em>{initialReason}</em>
        </p>
      )}
    </section>
  );
}

// -----------------------------------------------------------------------------
// Per-turn include toggle.
// -----------------------------------------------------------------------------

interface TurnIncludeToggleProps {
  turnId: string;
  initialInclude: boolean;
}

function TurnIncludeToggle({ turnId, initialInclude }: TurnIncludeToggleProps) {
  const [include, setInclude] = useState<boolean>(initialInclude);
  const [reason, setReason] = useState<string>("");
  const [saving, setSaving] = useState(false);
  const [draftInclude, setDraftInclude] = useState<boolean>(initialInclude);

  const dirty = draftInclude !== include;
  const trimmedReason = reason.trim();
  const canSave =
    !saving && dirty && (draftInclude === true || trimmedReason.length > 0);

  async function save() {
    setSaving(true);
    try {
      const res = await fetch(`/api/v1/admin/turns/${turnId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          include_in_training: draftInclude,
          excluded_reason: draftInclude ? null : trimmedReason,
        }),
      });
      if (!res.ok) {
        const body = (await res.json().catch(() => ({}))) as {
          error?: { message?: string };
        };
        throw new Error(body.error?.message ?? `HTTP ${res.status}`);
      }
      setInclude(draftInclude);
      setReason("");
      toast.success("Turn curation saved.");
    } catch (err) {
      toast.error(
        err instanceof Error ? err.message : "Could not save turn toggle.",
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      data-testid={`turn-include-${turnId}`}
      className="flex flex-col gap-2 rounded-md bg-muted/30 p-2"
    >
      <label className="flex items-center gap-2 text-xs">
        <input
          type="checkbox"
          checked={draftInclude}
          onChange={(e) => setDraftInclude(e.target.checked)}
          disabled={saving}
          data-testid={`turn-include-checkbox-${turnId}`}
        />
        <span>Include in training</span>
      </label>
      {!draftInclude && (
        <Textarea
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Why exclude this turn?"
          rows={2}
          maxLength={2048}
          disabled={saving}
          data-testid={`turn-include-reason-${turnId}`}
        />
      )}
      {dirty && (
        <Button
          type="button"
          onClick={() => {
            void save();
          }}
          disabled={!canSave}
          size="sm"
          data-testid={`turn-include-save-${turnId}`}
        >
          {saving ? "Saving…" : "Save"}
        </Button>
      )}
    </div>
  );
}

// -----------------------------------------------------------------------------
// Per-turn card.
// -----------------------------------------------------------------------------

function feedbackRowToWidget(row: TurnFeedbackRow | null): TurnFeedback | undefined {
  if (row === null) return undefined;
  return {
    rating: row.rating as FeedbackRating | null,
    corrected_text: row.corrected_text,
    tag: row.tag as FeedbackTag | null,
    note: row.note,
  };
}

interface TurnCardProps {
  turn: TurnDetailRow;
  totalTurns: number;
}

function TurnCard({ turn, totalTurns }: TurnCardProps) {
  const adminWidget = useMemo(
    () => feedbackRowToWidget(turn.admin_feedback),
    [turn.admin_feedback],
  );
  const testerRating = turn.tester_feedback?.rating;
  const correctedText = turn.admin_feedback?.corrected_text ?? null;

  return (
    <article
      data-testid={`turn-card-${turn.id}`}
      className="rounded-lg border border-foreground/10 bg-card p-4"
    >
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="flex items-baseline gap-2">
          <h3 className="text-sm font-semibold">
            Turn {turn.turn_index + 1}{" "}
            <span className="text-muted-foreground text-xs">
              of {totalTurns}
            </span>
          </h3>
          {testerRating === -1 && (
            <Badge variant="destructive" data-testid="tester-rating-chip">
              tester: 👎
            </Badge>
          )}
          {testerRating === 1 && (
            <Badge variant="secondary" data-testid="tester-rating-chip">
              tester: 👍
            </Badge>
          )}
        </div>
        <span className="text-muted-foreground text-xs">
          STT {fmtMs(turn.stt_latency_ms)} · LLM {fmtMs(turn.llm_latency_ms)} ·
          TTS {fmtMs(turn.tts_latency_ms)} · total {fmtMs(turn.total_latency_ms)}
        </span>
      </header>

      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        <div className="flex flex-col gap-2">
          <Label className="text-xs uppercase text-muted-foreground">
            User
          </Label>
          {turn.user_audio_signed_url ? (
            <audio
              controls
              src={turn.user_audio_signed_url}
              data-testid={`user-audio-${turn.id}`}
              className="w-full"
            />
          ) : (
            <span className="text-muted-foreground text-xs">
              (no user audio)
            </span>
          )}
          <p className="text-sm">{turn.user_transcript ?? "(no transcript)"}</p>
        </div>

        <div className="flex flex-col gap-2">
          <Label className="text-xs uppercase text-muted-foreground">
            Assistant
          </Label>
          {turn.tts_audio_signed_url ? (
            <audio
              controls
              src={turn.tts_audio_signed_url}
              data-testid={`tts-audio-${turn.id}`}
              className="w-full"
            />
          ) : (
            <span className="text-muted-foreground text-xs">
              (no assistant audio)
            </span>
          )}
          {correctedText ? (
            <div className="flex flex-col gap-1">
              <p className="text-muted-foreground text-sm line-through">
                {turn.llm_response ?? "(no response)"}
              </p>
              <p
                className="text-sm text-emerald-600 dark:text-emerald-400"
                data-testid={`corrected-text-${turn.id}`}
              >
                {correctedText}
              </p>
            </div>
          ) : (
            <p className="text-sm">{turn.llm_response ?? "(no response)"}</p>
          )}
        </div>
      </div>

      <Separator className="my-3" />

      <div className="grid gap-3 lg:grid-cols-[1fr_280px]">
        <div className="flex flex-col gap-2">
          <Label className="text-xs uppercase text-muted-foreground">
            Admin curation
          </Label>
          <FeedbackWidget
            turnId={turn.id}
            mode="admin"
            existing={adminWidget}
            submit={submitAdminFeedback}
          />
        </div>
        <TurnIncludeToggle
          turnId={turn.id}
          initialInclude={turn.include_in_training}
        />
      </div>
    </article>
  );
}

// -----------------------------------------------------------------------------
// Top-level layout.
// -----------------------------------------------------------------------------

export function ConversationDetailView({ detail }: ConversationDetailViewProps) {
  const { conversation, turns } = detail;
  return (
    <main className="flex flex-1 flex-col gap-6 p-6">
      <header className="flex flex-wrap items-baseline justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight">
            {conversation.scenario_name ?? conversation.scenario_id}
          </h1>
          <p className="text-muted-foreground text-sm">
            {conversation.tester_name} · started{" "}
            {formatTimestamp(conversation.started_at)} · {turns.length} turns
            {conversation.overall_rating !== null && (
              <> · tester rated {conversation.overall_rating}★</>
            )}
          </p>
        </div>
        <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
          Back to list
        </Button>
      </header>

      <ConversationIncludeToggle
        conversationId={conversation.id}
        initialInclude={conversation.include_in_training}
        initialReason={conversation.excluded_reason}
      />

      <div className="flex flex-col gap-4">
        {turns.map((t) => (
          <TurnCard key={t.id} turn={t} totalTurns={turns.length} />
        ))}
      </div>
    </main>
  );
}
