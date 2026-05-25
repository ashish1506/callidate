// =============================================================================
// Callidate web — /admin conversation list (Phase 6.2; BIBLE §C.9, §D).
//
// Server-rendered table + filter bar + cursor pagination. The /admin layout
// gates access (Phase 6.1), so this page assumes the caller has a verified
// `callidate_admin` cookie — we read the subject directly so the `audit_log`
// row carries the right actor. Loading the page triggers exactly one
// `list_conversations` audit row, the same way a `curl` against the API
// route would (the helper is shared).
//
// URL state. Filters and cursor live in `searchParams`. The form submits via
// `method="GET"` so a filter change updates the URL (and unsets the cursor)
// without any JS. "Load more" is a plain anchor whose href carries the next
// cursor; clicking it server-renders the next page with the same filters.
// This is the simplest pattern that keeps the page bookmarkable and works
// without client-side state — Phase 7+ can layer in a richer client UX once
// the curation flow demands it.
//
// Rendering. Times render in IST (Asia/Kolkata) — the team is in India, the
// data is for an Indian-product evaluation harness. ISO is the wire format;
// localized strings live only in the UI.
// =============================================================================

import Link from "next/link";
import { cookies } from "next/headers";
import { headers } from "next/headers";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  ADMIN_COOKIE_NAME,
  verifyAdminCookieValue,
} from "@/lib/auth";
import {
  listAdminConversations,
  type AdminConversationsListItem,
} from "@/lib/admin-conversations";
import { listScenarios, type ScenarioRow } from "@/lib/db";
import { ListConversationsQuery } from "@/lib/validators";

export const dynamic = "force-dynamic";

interface AdminPageSearchParams {
  cursor?: string | string[];
  limit?: string | string[];
  scenario_id?: string | string[];
  min_rating?: string | string[];
  has_corrections?: string | string[];
  tester_name?: string | string[];
  from?: string | string[];
  to?: string | string[];
}

interface AdminPageProps {
  searchParams: Promise<AdminPageSearchParams>;
}

// First-value helper — `searchParams` can carry repeated keys as arrays.
// None of the filter keys are repeatable, so we collapse to the first
// occurrence (matches the API route's `queryFromUrl` behaviour).
function pickFirst(value: string | string[] | undefined): string | undefined {
  if (value === undefined) return undefined;
  if (Array.isArray(value)) return value[0];
  return value;
}

const IST_FORMATTER = new Intl.DateTimeFormat("en-IN", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "Asia/Kolkata",
});

function formatTimestamp(iso: string | null): string {
  if (iso === null) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return IST_FORMATTER.format(d);
}

function formatRating(value: number | null): string {
  if (value === null) return "—";
  return `${value}★`;
}

// Build the href for "Load more" (or any nav link that carries forward the
// current filter set). The cursor is the only field we override; everything
// else stays the same so the same page-of-results experience persists across
// pages.
function pageHref(
  base: AdminPageSearchParams,
  override: { cursor: string | null },
): string {
  const params = new URLSearchParams();
  const carryKeys: Array<keyof AdminPageSearchParams> = [
    "limit",
    "scenario_id",
    "min_rating",
    "has_corrections",
    "tester_name",
    "from",
    "to",
  ];
  for (const key of carryKeys) {
    const v = pickFirst(base[key]);
    if (v !== undefined && v !== "") params.set(key, v);
  }
  if (override.cursor !== null) params.set("cursor", override.cursor);
  const qs = params.toString();
  return qs.length > 0 ? `/admin?${qs}` : "/admin";
}

// `<input type="datetime-local">` posts values like `2026-05-22T14:30` — no
// timezone suffix, no seconds. Zod's `.iso.datetime({offset: true})` rejects
// those, so we promote a bare local datetime to an offset-bearing ISO string
// (interpreted as the browser's local time, which `new Date()` resolves to
// the host's offset). When the value already carries `Z` or `+HH:MM`, we
// pass it through unchanged.
const LOCAL_DATETIME_RE =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/;

function normalizeDatetime(value: string): string {
  if (!LOCAL_DATETIME_RE.test(value)) return value;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toISOString();
}

// Coerce the raw searchParams object into the shape `ListConversationsQuery`
// can parse. We drop empty strings so `?scenario_id=` collapses to "absent"
// rather than failing the min-length check, and we promote `from` / `to`
// from `datetime-local` form values to offset-bearing ISO strings.
function toQueryObject(
  raw: AdminPageSearchParams,
): Record<string, string> {
  const out: Record<string, string> = {};
  const keys: Array<keyof AdminPageSearchParams> = [
    "cursor",
    "limit",
    "scenario_id",
    "min_rating",
    "has_corrections",
    "tester_name",
    "from",
    "to",
  ];
  for (const key of keys) {
    const v = pickFirst(raw[key]);
    if (v === undefined || v === "") continue;
    out[key] = key === "from" || key === "to" ? normalizeDatetime(v) : v;
  }
  return out;
}

interface ConversationTableProps {
  items: AdminConversationsListItem[];
  scenarios: ReadonlyArray<ScenarioRow>;
}

function ConversationTable({ items, scenarios }: ConversationTableProps) {
  // Fallback scenario name from the scenarios catalog when the LEFT JOIN
  // returns null (e.g. a scenario was soft-deleted but conversation rows
  // referencing it remain). Cheap because the catalog is < 10 rows.
  const scenarioNameById = new Map(scenarios.map((s) => [s.id, s.name]));
  if (items.length === 0) {
    return (
      <p className="text-muted-foreground rounded-lg border border-dashed border-foreground/10 p-6 text-sm">
        No conversations match these filters.
      </p>
    );
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-foreground/10">
      <table className="w-full text-sm">
        <thead className="bg-muted/50 text-muted-foreground text-xs uppercase tracking-wide">
          <tr>
            <th className="px-3 py-2 text-left font-medium">Started (IST)</th>
            <th className="px-3 py-2 text-left font-medium">Scenario</th>
            <th className="px-3 py-2 text-left font-medium">Tester</th>
            <th className="px-3 py-2 text-left font-medium">Rating</th>
            <th className="px-3 py-2 text-left font-medium">Corrections</th>
            <th className="px-3 py-2 text-left font-medium">Ended</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-foreground/10">
          {items.map((c) => {
            const scenarioLabel =
              c.scenario_name ?? scenarioNameById.get(c.scenario_id) ?? c.scenario_id;
            return (
              <tr key={c.id} className="hover:bg-muted/30">
                <td className="px-3 py-2 align-top whitespace-nowrap">
                  {formatTimestamp(c.started_at)}
                </td>
                <td className="px-3 py-2 align-top">
                  <span className="font-medium">{scenarioLabel}</span>
                  <span className="text-muted-foreground ml-1 text-xs">
                    ({c.scenario_id})
                  </span>
                </td>
                <td className="px-3 py-2 align-top">{c.tester_name}</td>
                <td className="px-3 py-2 align-top whitespace-nowrap">
                  {formatRating(c.overall_rating)}
                </td>
                <td className="px-3 py-2 align-top">
                  {c.has_corrections ? (
                    <Badge variant="secondary">corrected</Badge>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  )}
                </td>
                <td className="px-3 py-2 align-top whitespace-nowrap">
                  {formatTimestamp(c.ended_at)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// One unified GET form. Native `<select>` / `<input>` so the page works with
// JS off; submitting refreshes the URL with the new filter values (cursor is
// deliberately omitted from the carryKeys so a filter change always resets
// pagination — the previous cursor pointed into a different result set).
interface FilterBarProps {
  scenarios: ReadonlyArray<ScenarioRow>;
  current: AdminPageSearchParams;
}

function FilterBar({ scenarios, current }: FilterBarProps) {
  const scenarioId = pickFirst(current.scenario_id) ?? "";
  const minRating = pickFirst(current.min_rating) ?? "";
  const hasCorrections = pickFirst(current.has_corrections) ?? "";
  const testerName = pickFirst(current.tester_name) ?? "";
  const from = pickFirst(current.from) ?? "";
  const to = pickFirst(current.to) ?? "";
  return (
    <form
      method="GET"
      action="/admin"
      className="bg-card text-card-foreground grid grid-cols-1 gap-3 rounded-lg border border-foreground/10 p-4 md:grid-cols-3 lg:grid-cols-6"
    >
      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-scenario">Scenario</Label>
        <select
          id="filter-scenario"
          name="scenario_id"
          defaultValue={scenarioId}
          className="border-input bg-transparent dark:bg-input/30 h-8 rounded-lg border px-2 text-sm"
        >
          <option value="">All</option>
          {scenarios.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </select>
      </div>

      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-min-rating">Min rating</Label>
        <select
          id="filter-min-rating"
          name="min_rating"
          defaultValue={minRating}
          className="border-input bg-transparent dark:bg-input/30 h-8 rounded-lg border px-2 text-sm"
        >
          <option value="">Any</option>
          <option value="1">≥ 1★</option>
          <option value="2">≥ 2★</option>
          <option value="3">≥ 3★</option>
          <option value="4">≥ 4★</option>
          <option value="5">= 5★</option>
        </select>
      </div>

      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-corrections">Corrections</Label>
        <select
          id="filter-corrections"
          name="has_corrections"
          defaultValue={hasCorrections}
          className="border-input bg-transparent dark:bg-input/30 h-8 rounded-lg border px-2 text-sm"
        >
          <option value="">Any</option>
          <option value="true">With corrections</option>
          <option value="false">Without</option>
        </select>
      </div>

      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-tester">Tester name</Label>
        <Input
          id="filter-tester"
          name="tester_name"
          type="text"
          defaultValue={testerName}
          placeholder="exact match"
          maxLength={64}
        />
      </div>

      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-from">From</Label>
        <Input
          id="filter-from"
          name="from"
          type="datetime-local"
          defaultValue={from}
        />
      </div>

      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-to">To</Label>
        <Input
          id="filter-to"
          name="to"
          type="datetime-local"
          defaultValue={to}
        />
      </div>

      <div className="col-span-full flex flex-wrap items-center gap-2">
        <Button type="submit">Apply filters</Button>
        <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
          Reset
        </Button>
      </div>
    </form>
  );
}

// Errors lifted from the helper map back to a banner — the page itself is
// trusted to render (the layout already verified the cookie), but a bad
// cursor or a transient DB error should surface inline rather than as a
// thrown server-component error.
interface PageErrorProps {
  message: string;
}
function PageError({ message }: PageErrorProps) {
  return (
    <div
      role="alert"
      className="rounded-lg border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive"
    >
      {message}
    </div>
  );
}

export default async function AdminHomePage(props: AdminPageProps) {
  const raw = await props.searchParams;
  const h = await headers();
  const requestId = h.get("x-request-id");

  // The layout already gated access, but we need the subject for the audit
  // log entry. Reading the cookie here costs nothing — Next caches the cookie
  // store per request, so the layout's earlier read is the same call.
  const cookieStore = await cookies();
  const cookieValue = cookieStore.get(ADMIN_COOKIE_NAME)?.value;
  const verified = verifyAdminCookieValue(cookieValue);

  // Defensive — the layout should have already redirected. If we somehow
  // render without a verified cookie, surface an inline error rather than
  // appending a bogus audit_log entry under an unknown actor.
  if (!verified) {
    return (
      <main className="flex flex-1 flex-col gap-6 p-6">
        <PageError message="Session expired. Please sign in again." />
      </main>
    );
  }

  // Catalog used both by the filter <select> and the row scenario fallback.
  // Cheap (<10 rows) so we don't bother memoizing.
  let scenarios: ScenarioRow[] = [];
  try {
    scenarios = await listScenarios();
  } catch {
    // Falls back to scenario_id in the row when the lookup fails — keeps
    // the page renderable even if the scenarios table is briefly unavailable.
  }

  const queryObject = toQueryObject(raw);
  const parsed = ListConversationsQuery.safeParse(queryObject);

  if (!parsed.success) {
    return (
      <main className="flex flex-1 flex-col gap-6 p-6">
        <header className="flex items-baseline justify-between gap-3">
          <h1 className="text-2xl font-semibold tracking-tight">Conversations</h1>
          <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
            Reset filters
          </Button>
        </header>
        <FilterBar scenarios={scenarios} current={raw} />
        <PageError message="One or more filters were invalid. Use Reset to start over." />
      </main>
    );
  }

  let result: Awaited<ReturnType<typeof listAdminConversations>>;
  try {
    result = await listAdminConversations({
      filters: parsed.data,
      actor: verified.sub,
      requestId,
    });
  } catch (err) {
    const message =
      err instanceof Error && err.name === "InvalidCursorError"
        ? "The pagination cursor was invalid. Showing first page instead."
        : "Could not load conversations. Please retry.";
    return (
      <main className="flex flex-1 flex-col gap-6 p-6">
        <header className="flex items-baseline justify-between gap-3">
          <h1 className="text-2xl font-semibold tracking-tight">Conversations</h1>
          <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
            Reset filters
          </Button>
        </header>
        <FilterBar scenarios={scenarios} current={raw} />
        <PageError message={message} />
      </main>
    );
  }

  const nextHref =
    result.next_cursor !== null
      ? pageHref(raw, { cursor: result.next_cursor })
      : null;

  return (
    <main className="flex flex-1 flex-col gap-6 p-6">
      <header className="flex flex-wrap items-baseline justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight">Conversations</h1>
          <p className="text-muted-foreground text-sm">
            {result.items.length} shown · signed in as {verified.sub}
          </p>
        </div>
        <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
          Reset filters
        </Button>
      </header>

      <FilterBar scenarios={scenarios} current={raw} />

      <ConversationTable items={result.items} scenarios={scenarios} />

      <div className="flex items-center justify-end">
        {nextHref !== null ? (
          <Button nativeButton={false} render={<Link href={nextHref} />}>Load more</Button>
        ) : (
          <span className="text-muted-foreground text-sm">End of results</span>
        )}
      </div>
    </main>
  );
}
