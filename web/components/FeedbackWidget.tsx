// =============================================================================
// Callidate web — FeedbackWidget (BIBLE §A, §D / PROMPTS Phase 5.7).
//
// Per-turn rating chip that sits next to each assistant transcript bubble.
// One component covers both source modes:
//
//   * Tester mode (this stage, 5.7) — inline 👍 / 👎 / ✎ chips. 👍 / 👎 POST
//     immediately; ✎ opens a <Dialog> with a correction textarea. Submitting
//     the dialog POSTs to /api/v1/feedback (server injects source='tester').
//   * Admin mode (Stage 6.3) — the same chips but the tag dropdown and
//     correction textarea are always visible (no dialog). Admin POSTs go to
//     /api/v1/admin/feedback (Stage 6.3 wires that route).
//
// Optimistic UI. The chip flips state the moment the user clicks; if the
// POST fails we snap back and fire an error toast. This keeps the
// conversation feeling live — a 200 ms round-trip would otherwise make
// every rating feel laggy mid-conversation.
//
// Idempotency. The §D partial unique index `uq_feedback_turn_source` means
// a network retry that lands twice produces one row. The widget doesn't
// need its own Idempotency-Key — the UPSERT is the contract.
// =============================================================================
"use client";

import { useId, useState } from "react";
import { toast } from "sonner";
import { PencilIcon, ThumbsUpIcon, ThumbsDownIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { FEEDBACK_TAGS } from "@/lib/validators";

// -----------------------------------------------------------------------------
// Public types
// -----------------------------------------------------------------------------

/** Rating values pinned by BIBLE §D `turn_feedback.rating` CHECK constraint. */
export type FeedbackRating = -1 | 0 | 1;

/** The §D `turn_feedback.tag` enum (mirror of `FEEDBACK_TAGS` in validators). */
export type FeedbackTag = (typeof FEEDBACK_TAGS)[number];

/** Subset of the §D row that the parent can pass in to pre-fill the widget.
 *
 * Only the fields the widget actually renders are typed here — the wider
 * row carries `source`, `reviewer_id`, timestamps that this component
 * never reads. */
export interface TurnFeedback {
  rating: FeedbackRating | null;
  corrected_text: string | null;
  tag: FeedbackTag | null;
  note: string | null;
}

export interface FeedbackWidgetProps {
  /** UUID of the turn being rated (the bubble's `turn_id`). */
  turnId: string;
  /** Defaults to `'tester'`; Stage 6.3 admin pages pass `'admin'`. */
  mode?: "tester" | "admin";
  /** Existing row to pre-fill — used in admin mode (Stage 6.3). */
  existing?: TurnFeedback;
  /**
   * Override the upsert call — defaults to a fetch against `/api/v1/feedback`.
   * Exists so the unit suite can pin the optimistic-rollback behaviour
   * without spinning up a server. Admin mode (Stage 6.3) will inject a
   * variant that posts to `/api/v1/admin/feedback` instead.
   */
  submit?: (payload: FeedbackSubmitPayload) => Promise<void>;
}

export interface FeedbackSubmitPayload {
  turn_id: string;
  rating: FeedbackRating | null;
  corrected_text: string | null;
  tag: FeedbackTag | null;
  note: string | null;
}

// -----------------------------------------------------------------------------
// Default submit — POSTs to the tester BFF.
// -----------------------------------------------------------------------------

interface ErrorEnvelope {
  error?: { message?: string };
}

export async function submitTesterFeedback(
  payload: FeedbackSubmitPayload,
): Promise<void> {
  await postFeedback("/api/v1/feedback", payload);
}

/**
 * Admin-mode submit — posts to the admin BFF route (Phase 6.3). The BFF
 * verifies the HMAC cookie, injects ``source='admin'`` + ``reviewer_id``
 * server-side, and forwards to the agent admin port. The browser cannot
 * forge the source: it doesn't have the cookie subject, and the admin
 * route would reject any ``source`` key in the body via Zod ``.strict()``.
 */
export async function submitAdminFeedback(
  payload: FeedbackSubmitPayload,
): Promise<void> {
  await postFeedback("/api/v1/admin/feedback", payload);
}

async function postFeedback(
  url: string,
  payload: FeedbackSubmitPayload,
): Promise<void> {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(stripNulls(payload)),
  });
  if (!res.ok) {
    let message = `${res.status} ${res.statusText || "request failed"}`;
    try {
      const body = (await res.json()) as ErrorEnvelope;
      if (body?.error?.message) message = body.error.message;
    } catch {
      /* leave default */
    }
    throw new Error(message);
  }
}

// Server schema is `.strict()` — sending `tag: null` or `corrected_text: null`
// would be rejected because the Zod object doesn't list them as nullable. We
// drop null/undefined keys so the body matches the schema while preserving
// `rating: 0` (a legal §D value).
function stripNulls(o: FeedbackSubmitPayload): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(o)) {
    if (v !== null && v !== undefined) out[k] = v;
  }
  return out;
}

// -----------------------------------------------------------------------------
// Component
// -----------------------------------------------------------------------------

const EMPTY_TURN_FEEDBACK: TurnFeedback = {
  rating: null,
  corrected_text: null,
  tag: null,
  note: null,
};

export function FeedbackWidget({
  turnId,
  mode = "tester",
  existing,
  submit = submitTesterFeedback,
}: FeedbackWidgetProps) {
  const initial: TurnFeedback = existing ?? EMPTY_TURN_FEEDBACK;

  // The committed (server-truthful) state. We snap back to this on error.
  const [persisted, setPersisted] = useState<TurnFeedback>(initial);

  // The optimistic state — what the user sees. Equal to `persisted` between
  // submits; flips ahead during the POST.
  const [optimistic, setOptimistic] = useState<TurnFeedback>(initial);

  const [submitting, setSubmitting] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [draftCorrection, setDraftCorrection] = useState(
    initial.corrected_text ?? "",
  );
  const [draftNote, setDraftNote] = useState(initial.note ?? "");
  const [draftTag, setDraftTag] = useState<FeedbackTag | null>(initial.tag);

  const correctionId = useId();
  const noteId = useId();
  const tagId = useId();

  const isAdmin = mode === "admin";

  // -- Shared post helper --------------------------------------------------

  async function commit(next: TurnFeedback): Promise<void> {
    setSubmitting(true);
    setOptimistic(next);
    try {
      await submit({
        turn_id: turnId,
        rating: next.rating,
        corrected_text: next.corrected_text,
        tag: next.tag,
        note: next.note,
      });
      setPersisted(next);
    } catch (err) {
      // Rollback to the last server-truthful state and surface the error.
      setOptimistic(persisted);
      toast.error(
        err instanceof Error ? err.message : "Could not save feedback.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  // -- Tester-mode handlers (inline chips) --------------------------------

  function onRate(rating: FeedbackRating): void {
    if (submitting) return;
    // Re-clicking the same rating clears it (so a misclick can be undone).
    const next: TurnFeedback = {
      ...optimistic,
      rating: optimistic.rating === rating ? null : rating,
    };
    void commit(next);
  }

  function openCorrectionDialog(): void {
    // Reset drafts from current state every time we open — closing the
    // dialog without saving keeps the previous drafts visible on the next
    // open, which is the muscle memory most users expect.
    setDraftCorrection(optimistic.corrected_text ?? "");
    setDraftNote(optimistic.note ?? "");
    setDraftTag(optimistic.tag);
    setDialogOpen(true);
  }

  async function saveCorrection(): Promise<void> {
    const trimmedCorrection = draftCorrection.trim();
    const trimmedNote = draftNote.trim();
    if (!trimmedCorrection && !trimmedNote && draftTag === null) {
      toast.error(
        "Add a correction, a note, or pick a tag before saving.",
      );
      return;
    }
    const next: TurnFeedback = {
      ...optimistic,
      // §D allows a correction-only row; rating may be untouched (null) when
      // the user only wants to leave a textual correction. We don't force
      // 👎 here — the rating chip is a separate signal.
      corrected_text: trimmedCorrection || null,
      note: trimmedNote || null,
      tag: draftTag,
    };
    setDialogOpen(false);
    await commit(next);
  }

  // -- Admin-mode handlers (always-visible tag + correction) ---------------

  async function saveAdminInline(): Promise<void> {
    const trimmedCorrection = draftCorrection.trim();
    const trimmedNote = draftNote.trim();
    if (
      optimistic.rating === null &&
      !trimmedCorrection &&
      draftTag === null
    ) {
      toast.error("Provide at least a rating, a tag, or a correction.");
      return;
    }
    const next: TurnFeedback = {
      rating: optimistic.rating,
      corrected_text: trimmedCorrection || null,
      note: trimmedNote || null,
      tag: draftTag,
    };
    await commit(next);
  }

  // -- Render --------------------------------------------------------------

  return (
    <div
      data-testid="feedback-widget"
      data-mode={mode}
      data-submitting={submitting ? "true" : "false"}
      className={cn(
        "flex flex-col gap-2",
        isAdmin ? "w-full" : "items-end",
      )}
    >
      <div className="flex items-center gap-1" role="group" aria-label="Rate this turn">
        <RatingChip
          variant="up"
          selected={optimistic.rating === 1}
          disabled={submitting}
          onClick={() => onRate(1)}
        />
        <RatingChip
          variant="down"
          selected={optimistic.rating === -1}
          disabled={submitting}
          onClick={() => onRate(-1)}
        />
        {!isAdmin && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={
              optimistic.corrected_text || optimistic.tag
                ? "Edit correction"
                : "Add correction"
            }
            aria-pressed={Boolean(
              optimistic.corrected_text || optimistic.tag,
            )}
            disabled={submitting}
            onClick={openCorrectionDialog}
            data-testid="feedback-correct"
          >
            <PencilIcon />
          </Button>
        )}
      </div>

      {isAdmin && (
        <div className="bg-muted/30 flex flex-col gap-3 rounded-md p-3 ring-1 ring-foreground/5">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={tagId} className="text-xs">
              Tag
            </Label>
            <Select
              value={draftTag ?? ""}
              onValueChange={(v) =>
                setDraftTag(v ? (v as FeedbackTag) : null)
              }
              disabled={submitting}
            >
              <SelectTrigger id={tagId} className="w-full" size="sm">
                <SelectValue placeholder="No tag" />
              </SelectTrigger>
              <SelectContent>
                {FEEDBACK_TAGS.map((t) => (
                  <SelectItem key={t} value={t}>
                    {t}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={correctionId} className="text-xs">
              Correction
            </Label>
            <Textarea
              id={correctionId}
              value={draftCorrection}
              onChange={(e) => setDraftCorrection(e.target.value)}
              placeholder="Re-write the assistant's reply…"
              rows={3}
              maxLength={8192}
              disabled={submitting}
              data-testid="feedback-admin-correction"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={noteId} className="text-xs">
              Note
            </Label>
            <Textarea
              id={noteId}
              value={draftNote}
              onChange={(e) => setDraftNote(e.target.value)}
              placeholder="Internal note (optional)"
              rows={2}
              maxLength={2048}
              disabled={submitting}
            />
          </div>
          <Button
            type="button"
            onClick={() => {
              void saveAdminInline();
            }}
            disabled={submitting}
            size="sm"
            className="self-end"
          >
            {submitting ? "Saving…" : "Save"}
          </Button>
        </div>
      )}

      {!isAdmin && (
        <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Suggest a correction</DialogTitle>
              <DialogDescription>
                What should the agent have said instead? This becomes part of
                the training set after admin review.
              </DialogDescription>
            </DialogHeader>
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={`${correctionId}-tester`}>
                  Correction
                </Label>
                <Textarea
                  id={`${correctionId}-tester`}
                  value={draftCorrection}
                  onChange={(e) => setDraftCorrection(e.target.value)}
                  placeholder="Re-write the assistant's reply…"
                  rows={4}
                  maxLength={8192}
                  data-testid="feedback-correction-input"
                  autoFocus
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={`${noteId}-tester`}>
                  Note (optional)
                </Label>
                <Textarea
                  id={`${noteId}-tester`}
                  value={draftNote}
                  onChange={(e) => setDraftNote(e.target.value)}
                  placeholder="Anything else worth flagging?"
                  rows={2}
                  maxLength={2048}
                />
              </div>
            </div>
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => setDialogOpen(false)}
              >
                Cancel
              </Button>
              <Button
                type="button"
                onClick={() => {
                  void saveCorrection();
                }}
                disabled={submitting}
                data-testid="feedback-correction-save"
              >
                {submitting ? "Saving…" : "Save correction"}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}

// -----------------------------------------------------------------------------
// Small chip button — keeps the icon-only styling and selected state in one place.
// -----------------------------------------------------------------------------

interface RatingChipProps {
  variant: "up" | "down";
  selected: boolean;
  disabled: boolean;
  onClick: () => void;
}

function RatingChip({ variant, selected, disabled, onClick }: RatingChipProps) {
  const Icon = variant === "up" ? ThumbsUpIcon : ThumbsDownIcon;
  const label = variant === "up" ? "Good response" : "Bad response";
  return (
    <Button
      type="button"
      variant={selected ? (variant === "up" ? "default" : "destructive") : "ghost"}
      size="icon-sm"
      onClick={onClick}
      disabled={disabled}
      aria-label={label}
      aria-pressed={selected}
      data-testid={`feedback-${variant}`}
    >
      <Icon />
    </Button>
  );
}
