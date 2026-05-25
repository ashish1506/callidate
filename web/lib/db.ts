// =============================================================================
// Callidate web — Postgres pool + minimal repository helpers (BIBLE §C.6,
// §D, §C.9).
//
// The web tier touches the same database as the agent (asyncpg from Python,
// `pg` from Node). DSN handling mirrors `agent/app/repositories/pg.py`: the
// canonical config form is the SQLAlchemy-style
// `postgresql+asyncpg://user:pass@host:port/db` so Alembic can read it
// untouched; the web's `pg` driver rejects the `+asyncpg` tag, so we strip
// it once at boot. Keeping a single DSN string in env (instead of two) means
// the §C.3 four-file env cascade only has to think about one secret.
//
// Scope (5.3):
//   * `pool()` — process-wide singleton (`pg.Pool`).
//   * `createConversation(...)` — used by /api/v1/token to mint a row before
//     the LiveKit token is issued.
//   * `listScenarios()` — used by /api/v1/scenarios.
//
// The prompt_versions FK is NOT NULL in BIBLE §D, but the prompt registry
// (Phase 7.1) hasn't shipped yet. The brief says "pass empty for now,
// filled in 7.1" — we honour that by upserting a per-scenario placeholder
// hash (`pending-<scenario_id>`) inside the same transaction as the
// conversation insert. Phase 7.1 will start writing the real sha256 hash
// alongside; old rows can either be back-filled or left pinned to the
// placeholder.
// =============================================================================

import { Pool, type PoolConfig, type QueryResultRow } from "pg";

import { getRequestLogger } from "@/lib/logger";

// ---------- DSN -------------------------------------------------------------

// Dev convenience: when no DATABASE_URL is set we fall back to the compose
// defaults but with `localhost` (web `pnpm dev` runs on the host Mac, not
// inside the docker network where the hostname `postgres` would resolve).
// Production deployment MUST set DATABASE_URL explicitly — see env.example.
const DEV_DEFAULT_DSN =
  "postgresql://callidate:callidate_dev_password@localhost:5432/callidate";

const CALLIDATE_ENV = process.env.CALLIDATE_ENV ?? "";
const IS_PROD =
  CALLIDATE_ENV === "prod" || process.env.NODE_ENV === "production";

function normalizeDsn(raw: string): string {
  // The Python side stores the URL as `postgresql+asyncpg://…`. `pg`'s URL
  // parser does not recognise the `+asyncpg` driver tag; strip it (the
  // agent does the same — `app/repositories/pg.py::_to_asyncpg`).
  return raw.replace(/^postgresql\+asyncpg:\/\//, "postgresql://");
}

function resolveDsn(): string {
  const raw = process.env.DATABASE_URL?.trim();
  if (raw) return normalizeDsn(raw);
  if (IS_PROD) {
    throw new Error(
      "DATABASE_URL is required in production (CALLIDATE_ENV=prod).",
    );
  }
  return DEV_DEFAULT_DSN;
}

// ---------- Pool singleton --------------------------------------------------

// BIBLE §C.6 pool sizing. Defaults match the agent's asyncpg pool (`DB_POOL_MIN`
// / `DB_POOL_MAX`); we re-read the same env vars so a single profile knob
// scales both runtimes.
const POOL_MIN = Number(process.env.DB_POOL_MIN ?? 2);
const POOL_MAX = Number(process.env.DB_POOL_MAX ?? 10);

// Postgres statement_timeout — mirrors the agent (BIBLE §C.2, 5s server-side
// cap). A runaway query is cancelled by the server before the token route
// can blow through its turn budget.
const STATEMENT_TIMEOUT_MS = 5000;

let _pool: Pool | undefined;

export function pool(): Pool {
  if (_pool) return _pool;
  const config: PoolConfig = {
    connectionString: resolveDsn(),
    min: POOL_MIN,
    max: POOL_MAX,
    statement_timeout: STATEMENT_TIMEOUT_MS,
    application_name: "callidate-web",
  };
  _pool = new Pool(config);
  _pool.on("error", (err) => {
    // Idle-client errors surface here (e.g. server killed the connection).
    // We log and let the next checkout reconnect — pg handles that transparently.
    getRequestLogger().error({ err }, "pg.pool.idle_client_error");
  });
  return _pool;
}

// Convenience wrapper that types the rowset and routes a query through the
// pool. Route handlers pass `pool().query(...)` directly in most places, but
// the typed form is useful for the few helpers below.
async function q<R extends QueryResultRow>(
  sql: string,
  params: ReadonlyArray<unknown> = [],
): Promise<R[]> {
  const result = await pool().query<R>(sql, params as unknown[]);
  return result.rows;
}

// ---------- Domain types ----------------------------------------------------

export interface ScenarioRow {
  id: string;
  name: string;
  description: string | null;
  default_speaker: string | null;
  default_pace: string; // pg numeric returns as string
}

export interface ConversationRow {
  id: string;
  scenario_id: string;
  tester_name: string;
  model_version: string;
  prompt_version: string;
  livekit_room: string;
  started_at: string;
}

// ---------- Queries ---------------------------------------------------------

// `default_pace` is `numeric(3,2)` in BIBLE §D — `pg` returns numeric as a
// string by default (no JS-precision loss). UI converts to number where it
// matters.
const SCENARIO_COLUMNS =
  "id, name, description, default_speaker, default_pace::text AS default_pace";

export async function listScenarios(): Promise<ScenarioRow[]> {
  return q<ScenarioRow>(
    `SELECT ${SCENARIO_COLUMNS}
       FROM scenarios
      WHERE deleted_at IS NULL
      ORDER BY id ASC`,
  );
}

export async function getScenario(id: string): Promise<ScenarioRow | null> {
  const rows = await q<ScenarioRow>(
    `SELECT ${SCENARIO_COLUMNS}
       FROM scenarios
      WHERE id = $1 AND deleted_at IS NULL
      LIMIT 1`,
    [id],
  );
  return rows[0] ?? null;
}

// `pending-<scenario_id>` is the placeholder hash used until Phase 7.1
// stands up the real prompt registry. Exposed so the route handler logs
// it and tests can assert on it.
export function placeholderPromptHash(scenarioId: string): string {
  return `pending-${scenarioId}`;
}

const PLACEHOLDER_PROMPT_CONTENT =
  "(placeholder; filled in by Phase 7.1 prompt registry)";

export interface CreateConversationInput {
  /** Caller-supplied UUID for the new row. We accept it (rather than relying
   *  on the column's `uuid_generate_v4()` default) so the route handler can
   *  derive `livekit_room = "room_<id>"` and pass them in one shot — keeps
   *  the room name on the conversations row and the room name on the
   *  LiveKit grant strictly equal. */
  id: string;
  scenarioId: string;
  testerName: string;
  modelVersion: string; // `process.env.OLLAMA_MODEL`
  livekitRoom: string;
}

// Create a conversations row + ensure the placeholder prompt_version exists,
// in one transaction so a failure halfway through doesn't leave a dangling
// prompt_versions row. Returns the inserted Conversation.
export async function createConversation(
  input: CreateConversationInput,
): Promise<ConversationRow> {
  const promptHash = placeholderPromptHash(input.scenarioId);
  const client = await pool().connect();
  try {
    await client.query("BEGIN");

    // 7.1 will write the real sha256 hash; for now ensure a placeholder
    // exists so the FK below succeeds. ON CONFLICT keeps this idempotent
    // — concurrent inserts of the same scenario are safe.
    await client.query(
      `INSERT INTO prompt_versions (hash, scenario_id, content)
       VALUES ($1, $2, $3)
       ON CONFLICT (hash) DO NOTHING`,
      [promptHash, input.scenarioId, PLACEHOLDER_PROMPT_CONTENT],
    );

    const inserted = await client.query<ConversationRow>(
      `INSERT INTO conversations (
         id, scenario_id, tester_name, model_version, prompt_version, livekit_room
       )
       VALUES ($1, $2, $3, $4, $5, $6)
       RETURNING id, scenario_id, tester_name, model_version, prompt_version,
                 livekit_room, started_at`,
      [
        input.id,
        input.scenarioId,
        input.testerName,
        input.modelVersion,
        promptHash,
        input.livekitRoom,
      ],
    );

    await client.query("COMMIT");
    return inserted.rows[0];
  } catch (err) {
    await client.query("ROLLBACK").catch(() => {});
    throw err;
  } finally {
    client.release();
  }
}

// PATCH /api/v1/conversations/[id] payload. All fields optional; the route
// handler enforces "at least one" via Zod before this layer ever sees the
// body. `endedAt` is an ISO datetime string — pg's `timestamptz` parser
// reads ISO strings transparently, so we pass it through as-is.
export interface UpdateConversationInput {
  id: string;
  endedAt?: string;
  overallRating?: number;
  notes?: string;
}

export interface UpdateConversationRow {
  id: string;
  ended_at: string | null;
  overall_rating: number | null;
  notes: string | null;
  updated_at: string;
}

// Race semantics — `ended_at` uses `COALESCE(ended_at, $...)` so the FIRST
// close stamp wins. Scenario: tester hits End → modal opens (no PATCH yet)
// → tester closes tab → beacon PATCHes `ended_at`. Later, if the modal
// somehow flushes too, the existing `ended_at` is preserved. Rating and
// notes use `COALESCE($..., col)` so an explicit value overrides and a
// missing one is left untouched (standard PATCH-merge semantics).
//
// `deleted_at IS NULL` keeps a soft-deleted conversation immutable; the
// admin tools (Phase 6) flip that bit when a tester withdraws consent.
// Returning the updated row lets the route confirm what landed without a
// second SELECT.
export async function updateConversation(
  input: UpdateConversationInput,
): Promise<UpdateConversationRow | null> {
  const rows = await q<UpdateConversationRow>(
    `UPDATE conversations
        SET ended_at       = COALESCE(ended_at, $2::timestamptz),
            overall_rating = COALESCE($3::smallint, overall_rating),
            notes          = COALESCE($4::text, notes),
            updated_at     = NOW()
      WHERE id = $1
        AND deleted_at IS NULL
      RETURNING id, ended_at, overall_rating, notes, updated_at`,
    [
      input.id,
      input.endedAt ?? null,
      input.overallRating ?? null,
      input.notes ?? null,
    ],
  );
  return rows[0] ?? null;
}

// Test-only escape hatch — vitest fixtures need to wipe the pool between
// runs so a stale singleton doesn't leak across modules. Not exported from
// any production code path.
export async function __closePoolForTests(): Promise<void> {
  if (_pool) {
    await _pool.end();
    _pool = undefined;
  }
}
