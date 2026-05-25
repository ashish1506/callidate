// =============================================================================
// Callidate web — pino logger + per-request binding helper (BIBLE §C.1, §C.5).
//
// One process-wide pino instance emits JSON to stdout. Levels are emitted as
// names (`"level":"info"`) to match the §C.1 wire shape; the agent's
// structlog setup produces the same shape so a log shipper can parse both
// runtimes identically.
//
// Redaction is anchored on BIBLE §C.1 / task brief: drop Authorization +
// Cookie headers, plus any one-level-deep `password`, `note`, or
// `corrected_text` field. pino's redact engine handles this declaratively;
// nothing further is needed at call sites.
//
// `withLogger(handler)` binds a child logger with the request's `x-request-id`
// (minted by `web/proxy.ts` if absent) onto an AsyncLocalStorage cell, so
// the wrapped route handler — and any function it awaits — can call
// `getRequestLogger()` to pick up a logger that already carries
// `request_id` without threading it through every signature.
// =============================================================================

import { AsyncLocalStorage } from "node:async_hooks";
import pino from "pino";
import type { Logger, LoggerOptions } from "pino";

const REQUEST_ID_HEADER = "x-request-id";

const CALLIDATE_ENV = process.env.CALLIDATE_ENV ?? "";
const IS_PROD =
  CALLIDATE_ENV === "prod" || process.env.NODE_ENV === "production";
const ENV_LABEL = CALLIDATE_ENV || (IS_PROD ? "prod" : "dev");

// Single source of truth for the redaction list — re-exported so the
// vitest case asserts against the exact paths the runtime instance uses.
export const REDACT_PATHS: readonly string[] = [
  "req.headers.authorization",
  "req.headers.cookie",
  "*.password",
  "*.note",
  "*.corrected_text",
];

const CENSOR = "[redacted]";

// `transport: pino-pretty` would spin up a worker thread; that conflicts
// with the Next.js dev runtime's loader. Default is JSON-to-stdout in both
// dev and prod (still readable while developing); set LOGGER_PRETTY=1 in a
// plain Node process (e.g. a script) to get colour-formatted output.
const usePrettyTransport = !IS_PROD && process.env.LOGGER_PRETTY === "1";

const baseOptions: LoggerOptions = {
  level: (process.env.LOG_LEVEL ?? (IS_PROD ? "info" : "debug")).toLowerCase(),
  base: { service: "web", env: ENV_LABEL },
  // §C.1 mandates ISO-8601 on the `ts` key. pino's default is `time:<ms>`;
  // we override both the key and the format.
  timestamp: () => `,"ts":"${new Date().toISOString()}"`,
  formatters: {
    // Emit the level *name* (`"level":"info"`) rather than the numeric.
    level: (label) => ({ level: label }),
  },
  redact: { paths: [...REDACT_PATHS], censor: CENSOR },
};

export function createLogger(
  destination?: pino.DestinationStream,
  optionsOverride: LoggerOptions = {},
): Logger {
  const opts: LoggerOptions = { ...baseOptions, ...optionsOverride };
  if (usePrettyTransport && !destination) {
    return pino({
      ...opts,
      transport: {
        target: "pino-pretty",
        options: { translateTime: "SYS:standard" },
      },
    });
  }
  return destination ? pino(opts, destination) : pino(opts);
}

export const logger: Logger = createLogger();

const loggerStore = new AsyncLocalStorage<Logger>();

export function getRequestLogger(): Logger {
  return loggerStore.getStore() ?? logger;
}

// Loose request shape — both NextRequest and the standard fetch Request have
// `.headers.get`, so the wrapper accepts either without dragging in the
// Next types here. Generic Req preserves the caller's request type (TS
// parameter positions are contravariant; without the generic, a handler
// typed `(req: NextRequest) => ...` would not be assignable to a
// `(req: HeaderBearing) => ...` signature).
export type HeaderBearing = {
  headers: { get(name: string): string | null };
};

export type LoggedRouteHandler<
  Req extends HeaderBearing = HeaderBearing,
  Ctx = unknown,
> = (request: Req, ctx?: Ctx) => Response | Promise<Response>;

export function withLogger<Req extends HeaderBearing, Ctx = unknown>(
  handler: LoggedRouteHandler<Req, Ctx>,
): LoggedRouteHandler<Req, Ctx> {
  return (request, ctx) => {
    const requestId =
      request.headers.get(REQUEST_ID_HEADER) ?? crypto.randomUUID();
    const child = logger.child({ request_id: requestId });
    return loggerStore.run(child, () => handler(request, ctx));
  };
}
