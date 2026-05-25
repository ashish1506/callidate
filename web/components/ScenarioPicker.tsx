// =============================================================================
// Callidate web — Scenario picker (BIBLE §A / Phase 5.4).
//
// Two controlled inputs (tester name + scenario) feed a POST to
// /api/v1/token. On success the LiveKit token, room, and conversation_id are
// passed via the URL to /room — the VoiceRoom component lands in Phase 5.5
// and will read them via `useSearchParams`.
//
// The token is a short-lived LiveKit JWT and ends up in browser history. In
// the local prototype this is acceptable per BIBLE §A non-goals (no real auth
// before Phase 8); Phase 8.3 can flip to a Set-Cookie + redirect handoff if
// the threat model tightens.
// =============================================================================
"use client";

import { useEffect, useId, useState } from "react";
import type { FormEvent } from "react";
import { useRouter } from "next/navigation";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

interface ScenarioOption {
  id: string;
  name: string;
  description: string | null;
}

interface ScenariosResponse {
  scenarios: ScenarioOption[];
}

interface TokenResponse {
  token: string;
  room: string;
  conversation_id: string;
  livekit_url: string;
}

interface ErrorEnvelope {
  error: {
    code: string;
    message: string;
    request_id?: string;
  };
}

// Exported for unit testing — keeps the URL construction one place and lets a
// test assert the encoding without spinning up the whole component tree.
export function buildRoomHref(input: {
  token: string;
  room: string;
  conv: string;
}): string {
  const params = new URLSearchParams({
    token: input.token,
    room: input.room,
    conv: input.conv,
  });
  return `/room?${params.toString()}`;
}

// Pure validation predicate — mirrors the disabled-button state. Trimmed name
// (whitespace-only is "empty" for our purposes) + a non-null scenario.
export function canStartConversation(
  name: string,
  scenario: string | null,
): boolean {
  return name.trim().length > 0 && !!scenario && scenario.length > 0;
}

async function readEnvelopeMessage(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as ErrorEnvelope;
    if (body?.error?.message) return body.error.message;
  } catch {
    // fall through to status-line fallback
  }
  return `${res.status} ${res.statusText || "request failed"}`;
}

async function fetchScenarios(signal: AbortSignal): Promise<ScenarioOption[]> {
  const res = await fetch("/api/v1/scenarios", { signal });
  if (!res.ok) throw new Error(await readEnvelopeMessage(res));
  const body = (await res.json()) as ScenariosResponse;
  return body.scenarios;
}

async function mintToken(input: {
  testerName: string;
  scenarioId: string;
}): Promise<TokenResponse> {
  const res = await fetch("/api/v1/token", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      tester_name: input.testerName,
      scenario_id: input.scenarioId,
    }),
  });
  if (!res.ok) throw new Error(await readEnvelopeMessage(res));
  return (await res.json()) as TokenResponse;
}

export function ScenarioPicker() {
  const router = useRouter();
  const nameInputId = useId();
  const scenarioInputId = useId();
  const errorRegionId = useId();

  const [name, setName] = useState("");
  const [scenario, setScenario] = useState<string | null>(null);
  const [scenarios, setScenarios] = useState<ScenarioOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    // Initial state already has `loading: true` / `loadError: null`, so the
    // effect body just kicks off the async work. Skipping the upfront
    // setState avoids the cascading-render warning from react-hooks/
    // set-state-in-effect (Phase 5.1 ESLint config) and is a no-op
    // semantically because remounts re-initialize useState anyway.
    const controller = new AbortController();
    fetchScenarios(controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return;
        setScenarios(rows);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setLoadError(
          err instanceof Error ? err.message : "Could not load scenarios.",
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, []);

  const canSubmit =
    canStartConversation(name, scenario) && !submitting && !loading;
  const errorMsg = submitError ?? loadError;

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || scenario === null) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const mint = await mintToken({
        testerName: name.trim(),
        scenarioId: scenario,
      });
      router.push(
        buildRoomHref({
          token: mint.token,
          room: mint.room,
          conv: mint.conversation_id,
        }),
      );
      // Leave `submitting=true` until the navigation transition resolves —
      // resetting here would re-enable the button while the route is still
      // changing, inviting an accidental second submit.
    } catch (err: unknown) {
      setSubmitting(false);
      setSubmitError(
        err instanceof Error
          ? err.message
          : "Could not start the conversation.",
      );
    }
  }

  return (
    <form
      onSubmit={onSubmit}
      noValidate
      aria-busy={loading || submitting}
      className="flex w-full max-w-md flex-col gap-4"
    >
      <div className="flex flex-col gap-1.5">
        <Label htmlFor={nameInputId}>Your name</Label>
        <Input
          id={nameInputId}
          type="text"
          autoComplete="name"
          required
          maxLength={64}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. Priya Sharma"
          aria-invalid={submitError ? true : undefined}
          aria-describedby={errorMsg ? errorRegionId : undefined}
          disabled={submitting}
        />
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor={scenarioInputId}>Scenario</Label>
        <Select
          value={scenario}
          onValueChange={(v) => setScenario(v)}
          disabled={submitting}
        >
          <SelectTrigger
            id={scenarioInputId}
            className="w-full"
            disabled={loading || scenarios.length === 0 || submitting}
            aria-describedby={errorMsg ? errorRegionId : undefined}
          >
            <SelectValue
              placeholder={loading ? "Loading scenarios…" : "Pick a scenario"}
            />
          </SelectTrigger>
          <SelectContent>
            {scenarios.map((s) => (
              <SelectItem key={s.id} value={s.id}>
                {s.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {errorMsg ? (
        <div
          id={errorRegionId}
          role="alert"
          aria-live="polite"
          className="text-destructive text-sm"
        >
          {errorMsg}
        </div>
      ) : null}

      <Button type="submit" disabled={!canSubmit} className="w-full">
        {submitting ? "Starting…" : "Start Conversation"}
      </Button>
    </form>
  );
}
