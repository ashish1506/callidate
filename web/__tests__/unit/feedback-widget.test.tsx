// =============================================================================
// Vitest + RTL — FeedbackWidget (Phase 5.7).
//
// Scope mirrors `scenario-picker.test.tsx`: pin the inline-chip behaviour
// (the parts that work cleanly inside jsdom) and skip the base-ui Dialog
// portal interactions (the brief's manual smoke covers ✎ correction).
//
// What we cover here:
//   * Default render — both rating chips, no chip selected.
//   * Clicking 👎 fires the submit with `rating=-1` (server fills `source`).
//   * Optimistic UI rolls back to the prior state when the submit rejects.
//   * Submit payload omits `null` keys so the BFF Zod `.strict()` accepts it.
//   * `existing` prop pre-fills the rating chip.
//   * `mode='admin'` exposes the always-visible textarea+tag UI.
// =============================================================================

import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  act,
} from "@testing-library/react";

import {
  FeedbackWidget,
  submitAdminFeedback,
  submitTesterFeedback,
  type FeedbackSubmitPayload,
} from "@/components/FeedbackWidget";

// `sonner.toast` writes to a document-level region in real browsers; in jsdom
// we just spy on it so the rollback assertion can confirm the user got
// notified.
const toastError = vi.fn();
vi.mock("sonner", () => ({
  toast: {
    error: (msg: string) => toastError(msg),
    success: vi.fn(),
  },
}));

const TURN_ID = "00000000-0000-4000-8000-000000000001";

beforeEach(() => {
  cleanup();
  toastError.mockReset();
});

describe("FeedbackWidget — inline rating chips (tester mode)", () => {
  it("renders both rating chips unpressed by default", () => {
    render(<FeedbackWidget turnId={TURN_ID} submit={vi.fn().mockResolvedValue(undefined)} />);

    const up = screen.getByTestId("feedback-up") as HTMLButtonElement;
    const down = screen.getByTestId("feedback-down") as HTMLButtonElement;
    expect(up.getAttribute("aria-pressed")).toBe("false");
    expect(down.getAttribute("aria-pressed")).toBe("false");
  });

  it("clicking 👎 submits rating=-1 and flips the chip", async () => {
    const submit = vi.fn<(payload: FeedbackSubmitPayload) => Promise<void>>().mockResolvedValue(undefined);
    render(<FeedbackWidget turnId={TURN_ID} submit={submit} />);

    const down = screen.getByTestId("feedback-down");
    fireEvent.click(down);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit).toHaveBeenCalledWith({
      turn_id: TURN_ID,
      rating: -1,
      corrected_text: null,
      tag: null,
      note: null,
    });

    // Optimistic UI: the chip is pressed even before the promise settles,
    // and stays pressed because the submit resolved successfully.
    expect((screen.getByTestId("feedback-down") as HTMLButtonElement).getAttribute("aria-pressed")).toBe("true");
  });

  it("clicking the same chip twice clears the rating", async () => {
    const submit = vi.fn<(payload: FeedbackSubmitPayload) => Promise<void>>().mockResolvedValue(undefined);
    render(<FeedbackWidget turnId={TURN_ID} submit={submit} />);
    fireEvent.click(screen.getByTestId("feedback-up"));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId("feedback-up"));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    // Second call carries `rating: null` — a clear.
    expect(submit.mock.calls[1][0].rating).toBeNull();
  });

  it("rolls back the optimistic UI and surfaces a toast on submit failure", async () => {
    const submit = vi.fn().mockRejectedValue(new Error("upstream down"));
    render(<FeedbackWidget turnId={TURN_ID} submit={submit} />);

    fireEvent.click(screen.getByTestId("feedback-down"));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("upstream down"),
    );
    // After the rejection settles the chip snaps back to unpressed.
    expect((screen.getByTestId("feedback-down") as HTMLButtonElement).getAttribute("aria-pressed")).toBe("false");
  });

  it("respects the existing prop for pre-filling the rating", () => {
    render(
      <FeedbackWidget
        turnId={TURN_ID}
        existing={{ rating: 1, corrected_text: null, tag: null, note: null }}
        submit={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    expect((screen.getByTestId("feedback-up") as HTMLButtonElement).getAttribute("aria-pressed")).toBe("true");
  });

  it("renders the inline correction button in tester mode (not admin)", () => {
    const { rerender } = render(
      <FeedbackWidget turnId={TURN_ID} submit={vi.fn().mockResolvedValue(undefined)} />,
    );
    expect(screen.getByTestId("feedback-correct")).toBeTruthy();
    rerender(
      <FeedbackWidget
        turnId={TURN_ID}
        mode="admin"
        submit={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    // Admin mode replaces the dialog trigger with the always-visible textarea.
    expect(screen.queryByTestId("feedback-correct")).toBeNull();
    expect(screen.getByTestId("feedback-admin-correction")).toBeTruthy();
  });
});

describe("submitTesterFeedback — wire format", () => {
  it("POSTs to /api/v1/feedback with null keys stripped", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({}), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await submitTesterFeedback({
      turn_id: TURN_ID,
      rating: -1,
      corrected_text: null,
      tag: null,
      note: null,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ];
    expect(call[0]).toBe("/api/v1/feedback");
    expect(call[1].method).toBe("POST");

    const body = JSON.parse(call[1].body as string);
    // Zod `.strict()` on the BFF rejects unknown keys; `null` would land as
    // "unknown" because the schema's `corrected_text` is `z.string().optional()`,
    // not nullable. `stripNulls` must drop the null entries before fetch.
    expect(body).toEqual({ turn_id: TURN_ID, rating: -1 });

    vi.unstubAllGlobals();
  });

  it("preserves rating=0 (a legal §D value, not falsey-drop)", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({}), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await submitTesterFeedback({
      turn_id: TURN_ID,
      rating: 0,
      corrected_text: null,
      tag: null,
      note: null,
    });

    const init = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1];
    const body = JSON.parse(init.body as string);
    expect(body.rating).toBe(0);

    vi.unstubAllGlobals();
  });

  it("throws with the envelope message on non-2xx", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "VALIDATION_ERROR",
            message: "boom",
            request_id: "r",
          },
        }),
        { status: 400 },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      submitTesterFeedback({
        turn_id: TURN_ID,
        rating: -1,
        corrected_text: null,
        tag: null,
        note: null,
      }),
    ).rejects.toThrow("boom");

    vi.unstubAllGlobals();
  });
});

describe("submitAdminFeedback — admin wire format (Phase 6.3)", () => {
  it("POSTs to /api/v1/admin/feedback with null keys stripped", async () => {
    const fetchMock = vi.fn(
      async () => new Response(JSON.stringify({}), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await submitAdminFeedback({
      turn_id: TURN_ID,
      rating: -1,
      corrected_text: "fixed",
      tag: "factual",
      note: null,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(call[0]).toBe("/api/v1/admin/feedback");
    expect(call[1].method).toBe("POST");
    const body = JSON.parse(call[1].body as string);
    // null keys dropped; source + reviewer_id are NEVER in the body —
    // the BFF injects them server-side.
    expect(body).toEqual({
      turn_id: TURN_ID,
      rating: -1,
      corrected_text: "fixed",
      tag: "factual",
    });
    expect("source" in body).toBe(false);
    expect("reviewer_id" in body).toBe(false);

    vi.unstubAllGlobals();
  });

  it("throws with the envelope message on non-2xx", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "VALIDATION_ERROR",
              message: "agent rejected",
              request_id: "r",
            },
          }),
          { status: 400 },
        ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      submitAdminFeedback({
        turn_id: TURN_ID,
        rating: -1,
        corrected_text: null,
        tag: null,
        note: null,
      }),
    ).rejects.toThrow("agent rejected");

    vi.unstubAllGlobals();
  });
});

describe("FeedbackWidget — submit ordering", () => {
  // Hold the promise so we can assert the chip is "pressed" while in flight.
  it("flips the chip before the submit promise settles (optimistic)", async () => {
    let resolve!: () => void;
    const promise = new Promise<void>((r) => {
      resolve = r;
    });
    const submit = vi.fn(() => promise);

    render(<FeedbackWidget turnId={TURN_ID} submit={submit} />);
    fireEvent.click(screen.getByTestId("feedback-up"));

    // Immediately after the click — before resolve fires — the chip is
    // already showing as pressed.
    expect(
      (screen.getByTestId("feedback-up") as HTMLButtonElement).getAttribute("aria-pressed"),
    ).toBe("true");
    // ... and is disabled while the request is in flight.
    expect((screen.getByTestId("feedback-up") as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      resolve();
      await promise;
    });

    expect(
      (screen.getByTestId("feedback-up") as HTMLButtonElement).disabled,
    ).toBe(false);
  });
});
