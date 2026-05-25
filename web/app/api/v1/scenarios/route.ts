// =============================================================================
// Callidate web — GET /api/v1/scenarios (BIBLE §D.1 / Phase 5.3).
//
// Returns the four HR scenarios seeded in `db/seed.sql`. The UI's scenario
// picker (Phase 5.4) reads this on mount.
//
// We do not cache the response — scenario rows are small, but `default_speaker`
// or `default_pace` may change post-seed via an admin edit (Phase 8). The
// route is cheap enough that "always live" is the right default.
// =============================================================================

import { withLogger, getRequestLogger } from "@/lib/logger";
import { apiError, apiOk } from "@/lib/errors";
import { listScenarios } from "@/lib/db";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

interface ScenarioApiRow {
  id: string;
  name: string;
  description: string | null;
  default_speaker: string | null;
  default_pace: number;
}

interface ScenariosResponse {
  scenarios: ScenarioApiRow[];
}

export const GET = withLogger(async () => {
  const log = getRequestLogger();
  try {
    const rows = await listScenarios();
    const body: ScenariosResponse = {
      scenarios: rows.map((r) => ({
        id: r.id,
        name: r.name,
        description: r.description,
        default_speaker: r.default_speaker,
        default_pace: Number.parseFloat(r.default_pace),
      })),
    };
    return apiOk(body);
  } catch (err) {
    log.error({ err }, "scenarios.list_failed");
    return apiError({
      code: "INTERNAL_ERROR",
      message: "Could not list scenarios.",
    });
  }
});
