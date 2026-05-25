// =============================================================================
// Vitest — VoiceRoom helpers (Phase 5.5).
//
// The component itself is interaction-heavy (`getUserMedia`, LiveKit's React
// context, browser autoplay) and is covered by the brief's manual smoke step.
// What we pin here are the two pure functions: browser family detection (so
// the reset instructions stay in sync with the table in §H.6) and the
// disconnect-reason → toast-copy switch (silent for CLIENT_INITIATED, all
// other reasons reach the user).
// =============================================================================

import { describe, expect, it } from "vitest";
import { DisconnectReason } from "livekit-client";

import {
  describeDisconnect,
  detectBrowserFamily,
  micResetInstructions,
} from "@/components/VoiceRoom";

describe("detectBrowserFamily", () => {
  it("returns 'firefox' for a Firefox UA", () => {
    expect(
      detectBrowserFamily(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:127.0) Gecko/20100101 Firefox/127.0",
      ),
    ).toBe("firefox");
  });

  it("returns 'chromium' for Chrome and Edge", () => {
    expect(
      detectBrowserFamily(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
      ),
    ).toBe("chromium");
    expect(
      detectBrowserFamily(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
      ),
    ).toBe("chromium");
  });

  it("returns 'safari' for Safari on macOS / iOS (no Chrome marker)", () => {
    expect(
      detectBrowserFamily(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
      ),
    ).toBe("safari");
  });

  it("returns 'other' when nothing matches", () => {
    expect(detectBrowserFamily("CallidateTestRunner/1.0")).toBe("other");
    expect(detectBrowserFamily("")).toBe("other");
  });
});

describe("micResetInstructions", () => {
  it.each([
    ["chromium", "address bar"],
    ["firefox", "padlock icon"],
    ["safari", "Settings for This Website"],
    ["other", "site permissions"],
  ] as const)("mentions the %s anchor cue", (family, needle) => {
    expect(micResetInstructions(family)).toContain(needle);
  });
});

describe("describeDisconnect", () => {
  it("returns null for the client-initiated disconnect (silent End button)", () => {
    expect(describeDisconnect(DisconnectReason.CLIENT_INITIATED)).toBeNull();
    expect(describeDisconnect(undefined)).toBeNull();
  });

  it("maps the multi-tab case so §H.6 'Multi-tab same tester' surfaces", () => {
    const msg = describeDisconnect(DisconnectReason.DUPLICATE_IDENTITY);
    expect(msg).not.toBeNull();
    expect(msg).toMatch(/another tab/i);
  });

  it("falls back to a generic 'lost connection' string for unmapped reasons", () => {
    const msg = describeDisconnect(DisconnectReason.UNKNOWN_REASON);
    expect(msg).toMatch(/lost connection/i);
  });
});
