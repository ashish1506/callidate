// =============================================================================
// Vitest + RTL — EndRatingModal (Phase 5.8).
//
// Scope mirrors `feedback-widget.test.tsx`: pin the parts that exercise
// cleanly in jsdom (button enabled-state, submit/skip payloads) and skip
// the portal-rendered backdrop / Escape interactions covered by the
// brief's manual smoke step.
// =============================================================================

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { EndRatingModal } from "@/components/EndRatingModal";

beforeEach(() => {
  cleanup();
});

describe("EndRatingModal — initial render", () => {
  it("renders 5 star radios and a disabled Submit button", () => {
    render(
      <EndRatingModal open onSubmit={vi.fn()} onSkip={vi.fn()} />,
    );
    for (const n of [1, 2, 3, 4, 5]) {
      expect(screen.getByTestId(`end-rating-star-${n}`)).toBeTruthy();
    }
    const submit = screen.getByTestId(
      "end-rating-submit",
    ) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    expect(screen.getByTestId("end-rating-label").textContent).toMatch(
      /pick a rating/i,
    );
  });
});

describe("EndRatingModal — submit payload", () => {
  it("calls onSubmit with the picked rating and trimmed notes", () => {
    const onSubmit = vi.fn();
    render(
      <EndRatingModal open onSubmit={onSubmit} onSkip={vi.fn()} />,
    );
    fireEvent.click(screen.getByTestId("end-rating-star-4"));
    const notes = screen.getByTestId("end-rating-notes") as HTMLTextAreaElement;
    fireEvent.change(notes, { target: { value: "  felt natural  " } });

    const submit = screen.getByTestId(
      "end-rating-submit",
    ) as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith({
      rating: 4,
      notes: "felt natural",
    });
  });

  it("passes notes=null when the textarea is blank or whitespace-only", () => {
    const onSubmit = vi.fn();
    render(
      <EndRatingModal open onSubmit={onSubmit} onSkip={vi.fn()} />,
    );
    fireEvent.click(screen.getByTestId("end-rating-star-5"));
    fireEvent.change(screen.getByTestId("end-rating-notes"), {
      target: { value: "   " },
    });
    fireEvent.click(screen.getByTestId("end-rating-submit"));
    expect(onSubmit).toHaveBeenCalledWith({ rating: 5, notes: null });
  });

  it("does not fire onSubmit when no star is picked", () => {
    const onSubmit = vi.fn();
    render(
      <EndRatingModal open onSubmit={onSubmit} onSkip={vi.fn()} />,
    );
    fireEvent.click(screen.getByTestId("end-rating-submit"));
    expect(onSubmit).not.toHaveBeenCalled();
  });
});

describe("EndRatingModal — skip", () => {
  it("invokes onSkip when the Skip button is clicked", () => {
    const onSkip = vi.fn();
    render(
      <EndRatingModal open onSubmit={vi.fn()} onSkip={onSkip} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(onSkip).toHaveBeenCalledTimes(1);
  });
});

describe("EndRatingModal — submitting", () => {
  it("disables Submit and Skip while a PATCH is in flight", () => {
    render(
      <EndRatingModal
        open
        submitting
        onSubmit={vi.fn()}
        onSkip={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("end-rating-star-3"));
    expect(
      (screen.getByTestId("end-rating-submit") as HTMLButtonElement).disabled,
    ).toBe(true);
    expect(
      (screen.getByRole("button", { name: "Skip" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });
});
