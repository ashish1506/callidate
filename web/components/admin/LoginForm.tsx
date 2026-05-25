// =============================================================================
// Callidate web — Admin login form (Phase 6.1).
//
// One controlled input (password) feeds a POST to /api/v1/admin/login. On
// success the API sets the `callidate_admin` cookie via Set-Cookie; the
// browser stores it and the subsequent navigation to /admin passes the
// /admin/layout.tsx gate.
//
// The form deliberately does NOT pre-fill or persist the password, and uses
// `autoComplete="current-password"` so password managers handle it the same
// way as any other login screen.
// =============================================================================
"use client";

import { useId, useState } from "react";
import type { FormEvent } from "react";
import { useRouter } from "next/navigation";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

interface ErrorEnvelope {
  error?: { code?: string; message?: string };
}

async function readEnvelopeMessage(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as ErrorEnvelope;
    if (body?.error?.message) return body.error.message;
  } catch {
    // fall through
  }
  return `${res.status} ${res.statusText || "request failed"}`;
}

export function AdminLoginForm() {
  const passwordId = useId();
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    setError(null);

    try {
      const res = await fetch("/api/v1/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
        // Cookies are set on the response; with same-origin (default) the
        // browser stores them automatically. `credentials: "same-origin"` is
        // explicit so a future cross-origin admin client doesn't silently
        // drop the cookie.
        credentials: "same-origin",
      });

      if (res.ok) {
        // `router.refresh()` flushes the RSC cache so the layout re-runs
        // with the now-set cookie; the push lands us at /admin afterwards.
        router.refresh();
        router.push("/admin");
        return;
      }

      setError(await readEnvelopeMessage(res));
    } catch (err) {
      const detail = err instanceof Error ? err.message : "unknown error";
      setError(`Network error: ${detail}`);
    } finally {
      setSubmitting(false);
    }
  }

  const canSubmit = password.length > 0 && !submitting;

  return (
    <form
      onSubmit={handleSubmit}
      className="bg-card text-card-foreground flex w-full max-w-sm flex-col gap-4 rounded-xl p-6 ring-1 ring-foreground/10"
      noValidate
    >
      <div className="flex flex-col gap-2">
        <Label htmlFor={passwordId}>Password</Label>
        <Input
          id={passwordId}
          name="password"
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          disabled={submitting}
          aria-invalid={error !== null}
        />
      </div>

      {error !== null && (
        <p role="alert" className="text-destructive text-sm">
          {error}
        </p>
      )}

      <Button type="submit" disabled={!canSubmit}>
        {submitting ? "Signing in…" : "Sign in"}
      </Button>
    </form>
  );
}
