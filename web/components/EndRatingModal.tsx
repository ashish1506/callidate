// =============================================================================
// Callidate web — EndRatingModal (BIBLE §A / PROMPTS Phase 5.8).
//
// Pops up after the tester clicks "End Conversation" in VoiceRoom. Collects
// a 1-5 star rating + an optional note, then hands the result back to the
// parent which PATCHes /api/v1/conversations/[id].
//
// API. Fully controlled — the parent owns `open` and decides what to do
// when the modal resolves. Two outcomes:
//
//   * `onSubmit({ rating, notes })` — user picked a rating and clicked
//     Submit. `notes` is `null` when the textarea is blank so the parent
//     doesn't ship empty strings to the API.
//   * `onSkip()` — user closed the modal without submitting (Skip button,
//     Escape, backdrop click, or the X close button on the dialog frame).
//     The parent still wants to stamp `ended_at` on the row, just without
//     a rating.
//
// Submit is disabled until a star is picked so we never POST `rating: 0`.
//
// Keyboard / a11y. Stars render as a `radiogroup` of buttons so screen
// readers announce "1 star, 2 stars…" rather than five anonymous icons.
// The hover/focus state previews the rating without committing — a click
// or Space/Enter on a focused star locks it in.
// =============================================================================
"use client";

import { useId, useState } from "react";
import { StarIcon } from "lucide-react";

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
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";

export interface EndRatingPayload {
  /** 1..5 — matches the §D `ck_conversations_overall_rating_range` CHECK. */
  rating: number;
  /** Trimmed note, or `null` when the textarea is empty. */
  notes: string | null;
}

export interface EndRatingModalProps {
  open: boolean;
  submitting?: boolean;
  onSubmit: (payload: EndRatingPayload) => void;
  onSkip: () => void;
}

// Adjective labels under the stars. Index 0 = 1 star.
const RATING_LABELS = ["Poor", "Fair", "Good", "Great", "Excellent"] as const;

export function EndRatingModal({
  open,
  submitting = false,
  onSubmit,
  onSkip,
}: EndRatingModalProps) {
  const [rating, setRating] = useState<number>(0);
  // `hover` is the *preview* rating; `rating` is the *committed* one. The
  // visible fill uses `hover || rating` so the row "previews" under the
  // cursor and snaps back to the committed value when the cursor leaves.
  const [hover, setHover] = useState<number>(0);
  const [notes, setNotes] = useState<string>("");
  const notesId = useId();

  const display = hover || rating;

  function handleSubmit(): void {
    if (rating === 0 || submitting) return;
    const trimmed = notes.trim();
    onSubmit({ rating, notes: trimmed.length > 0 ? trimmed : null });
  }

  // Base UI's Dialog fires `onOpenChange(false)` for Escape, backdrop click,
  // and the X close-icon — funnelling them all into onSkip keeps the parent
  // logic to one branch. Ignore `next === true` (the parent controls open).
  function handleOpenChange(next: boolean): void {
    if (next) return;
    if (submitting) return;
    onSkip();
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>How did that go?</DialogTitle>
          <DialogDescription>
            Rate the conversation and (optionally) leave a note for the team.
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-2">
          <div
            role="radiogroup"
            aria-label="Overall rating"
            className="flex items-center gap-1"
            data-testid="end-rating-stars"
          >
            {[1, 2, 3, 4, 5].map((n) => {
              const filled = n <= display;
              return (
                <button
                  key={n}
                  type="button"
                  role="radio"
                  aria-checked={rating === n}
                  aria-label={`${n} star${n === 1 ? "" : "s"}`}
                  disabled={submitting}
                  onClick={() => setRating(n)}
                  onMouseEnter={() => setHover(n)}
                  onMouseLeave={() => setHover(0)}
                  onFocus={() => setHover(n)}
                  onBlur={() => setHover(0)}
                  className={cn(
                    "rounded-md p-1 outline-none transition-colors",
                    "focus-visible:ring-3 focus-visible:ring-ring/50",
                    "disabled:cursor-not-allowed disabled:opacity-50",
                  )}
                  data-testid={`end-rating-star-${n}`}
                >
                  <StarIcon
                    className={cn(
                      "size-8 transition-colors",
                      filled
                        ? "fill-amber-400 text-amber-400"
                        : "text-muted-foreground/40",
                    )}
                  />
                </button>
              );
            })}
          </div>
          <p
            className="text-muted-foreground text-xs"
            aria-live="polite"
            data-testid="end-rating-label"
          >
            {display > 0 ? RATING_LABELS[display - 1] : "Pick a rating to continue"}
          </p>
        </div>

        <div className="flex flex-col gap-1.5">
          <Label htmlFor={notesId}>Notes (optional)</Label>
          <Textarea
            id={notesId}
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder="Anything you'd like to flag…"
            rows={3}
            maxLength={8192}
            disabled={submitting}
            data-testid="end-rating-notes"
          />
        </div>

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={onSkip}
            disabled={submitting}
          >
            Skip
          </Button>
          <Button
            type="button"
            onClick={handleSubmit}
            disabled={submitting || rating === 0}
            data-testid="end-rating-submit"
          >
            {submitting ? "Saving…" : "Submit rating"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
