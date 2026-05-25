// =============================================================================
// Vitest + RTL — ScenarioPicker (Phase 5.4).
//
// Scope kept tight on purpose: we exercise the two pure helpers
// (`canStartConversation`, `buildRoomHref`) and the component-level guard
// rails — initial render, button-disabled gating, scenarios fetched on
// mount, error envelope surfaced. The base-ui select dropdown opens via a
// portal and is interaction-heavy in jsdom; the brief's manual Validate
// step covers that path.
// =============================================================================

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import {
  ScenarioPicker,
  buildRoomHref,
  canStartConversation,
} from "@/components/ScenarioPicker";

// next/navigation is server-aware; we replace useRouter so router.push is a
// spy the assertions below can read.
const routerPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: routerPush,
    replace: vi.fn(),
    prefetch: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    refresh: vi.fn(),
  }),
}));

const SCENARIOS = [
  { id: "candidate_screening", name: "Candidate Screening", description: null },
  { id: "exit_interview", name: "Exit Interview", description: null },
];

function jsonResponse(body: unknown, init?: { status?: number }): Response {
  return new Response(JSON.stringify(body), {
    status: init?.status ?? 200,
    headers: { "Content-Type": "application/json" },
  });
}

function mockFetchOnce(handler: (url: string, init?: RequestInit) => Response) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    return handler(url, init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

beforeEach(() => {
  cleanup();
  routerPush.mockReset();
  vi.unstubAllGlobals();
});

describe("canStartConversation", () => {
  it("requires a non-empty trimmed name and a scenario", () => {
    expect(canStartConversation("", "candidate_screening")).toBe(false);
    expect(canStartConversation("   ", "candidate_screening")).toBe(false);
    expect(canStartConversation("Priya", null)).toBe(false);
    expect(canStartConversation("Priya", "")).toBe(false);
    expect(canStartConversation("Priya", "candidate_screening")).toBe(true);
  });
});

describe("buildRoomHref", () => {
  it("URL-encodes each component", () => {
    const href = buildRoomHref({
      token: "abc.xyz",
      room: "room_uuid with space",
      conv: "00000000-0000-4000-8000-000000000001",
    });
    // URLSearchParams encodes spaces as `+`, which the browser decodes
    // identically. The `.` in tokens is reserved-safe, so we leave it raw.
    expect(href).toBe(
      "/room?token=abc.xyz&room=room_uuid+with+space&conv=00000000-0000-4000-8000-000000000001",
    );
  });
});

describe("ScenarioPicker (smoke)", () => {
  it("renders both labeled inputs and a disabled Start button", async () => {
    mockFetchOnce(() => jsonResponse({ scenarios: SCENARIOS }));

    render(<ScenarioPicker />);

    const nameInput = await screen.findByLabelText("Your name");
    expect(nameInput.tagName).toBe("INPUT");

    // The scenario field is labeled even before the network resolves.
    expect(screen.getByText("Scenario")).toBeTruthy();

    const button = screen.getByRole("button", { name: /Start Conversation/i });
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("fetches scenarios on mount", async () => {
    const fetchMock = mockFetchOnce(() =>
      jsonResponse({ scenarios: SCENARIOS }),
    );
    render(<ScenarioPicker />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const firstUrl = fetchMock.mock.calls[0][0];
    expect(String(firstUrl)).toBe("/api/v1/scenarios");
  });

  it("keeps Start disabled while only the name is filled", async () => {
    mockFetchOnce(() => jsonResponse({ scenarios: SCENARIOS }));
    render(<ScenarioPicker />);

    const nameInput = await screen.findByLabelText<HTMLInputElement>(
      "Your name",
    );
    fireEvent.change(nameInput, { target: { value: "Priya Sharma" } });

    const button = screen.getByRole("button", { name: /Start Conversation/i });
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("surfaces the envelope message when the scenarios fetch errors", async () => {
    mockFetchOnce(() =>
      jsonResponse(
        {
          error: {
            code: "INTERNAL_ERROR",
            message: "Could not list scenarios.",
            request_id: "req-1",
          },
        },
        { status: 500 },
      ),
    );

    render(<ScenarioPicker />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Could not list scenarios.");
  });
});
