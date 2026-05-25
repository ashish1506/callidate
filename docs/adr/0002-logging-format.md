# ADR-0002: Logging Format

- **Status:** Accepted
- **Date:** 2026-05-21
- **Deciders:** ashish2010sharma@gmail.com (+ Callidate engineering)
- **Tags:** `observability`, `backend`, `frontend`, `security`

---

## Context

Callidate runs as two coordinated processes — the Python LiveKit worker
(`agent/`) and the Next.js web app (`web/`) — that together orchestrate every
HR voice conversation. Each turn flows through STT, LLM, TTS, persistence,
and signed-URL minting; correlating "what happened in turn _T_ of
conversation _C_" across both processes (and the four external dependencies:
Sarvam, Ollama, Postgres, MinIO) requires that **every** log line carries
a small set of identifiers and that those identifiers are queryable without
parsing prose.

Three constraints shape this decision:

1. **Correlation is mandatory, not optional.** BIBLE §C.5 calls for
   `correlation_id` middleware on both runtimes that propagates a UUID via
   `X-Request-Id` end-to-end (browser → web → agent → Sarvam) so a single
   field can pivot the entire turn timeline. Plain-text logs can carry this,
   but only JSON survives `jq`-style queries reliably.
2. **Redaction is enforced, not advisory.** BIBLE §C.1 lists exact
   drop/hash/truncate rules: drop `Authorization`, hash `tester_name`,
   truncate >512 chars, never log raw audio. A central processor on each
   runtime is the only place we can guarantee this — every ad-hoc `print`
   or `console.log` is a leak waiting to happen.
3. **Aggregator-friendly today, OTLP-friendly tomorrow.** Phase 0 ships
   `docker compose logs` only (the only "log shipper" is the terminal);
   Phase 9.4 adds a real observability stack (ADR-0007). JSON-to-stdout
   works for both — Docker captures, a future Loki/Promtail or Vector pipe
   parses each line natively without a regex grammar.

The choice is which JSON-logging library on each side. We pick the two that
are idiomatic in their ecosystem (`structlog` for Python, `pino` for Node)
and lock both to a shared field contract so the two runtimes can be
correlated by ID without dialect translation.

## Decision

> We will use **`structlog` (Python, agent) + `pino` (Node, web)** with a
> JSON-only renderer, never plain-text logs, and a **shared processor
> chain** that enforces the BIBLE §C.1 mandatory-field set, redaction, and
> truncation on every emit.

Concretely:

- Both libraries emit one JSON object per line on stdout. Docker captures.
- Both runtimes bind `request_id` / `correlation_id` from a request-scoped
  middleware before any application handler runs, and propagate them via
  `X-Request-Id` on every outbound HTTP call (Sarvam, Ollama, LiveKit data).
- Both runtimes share a single processor contract — drop, hash, truncate —
  implemented as a `structlog` processor (Python) and a `pino` `redact`
  list + `formatters.log` hook (Node) that target the *same* field names.

## Options Considered

| Option | Pros | Cons |
|---|---|---|
| **A. structlog + pino, JSON-only, shared processor** (chosen) | Idiomatic on each side; cheap; JSON survives `jq`; redaction is enforceable centrally; trivially shipped to Loki/Vector later | Two libraries to keep in field-parity; processor contract must be documented in BIBLE §C.1 (already is) |
| B. Plain-text logs + grep | Zero infrastructure, easy local-dev reading | No correlation across processes without prose conventions; redaction is per-call-site (will leak); future log shipping requires a custom parser grammar |
| C. OpenTelemetry logs SDK on both sides from Phase 0 | Standardizes on OTLP; one wire format; logs/traces/metrics share context | Adds a collector dependency (`otel-collector`) for v1-local; SDK churn; overkill before Phase 9.4 — premature lock-in |
| D. `loguru` (Python) + `winston` (Node) | Both are easy to start with | loguru's JSON support is via a sink, less first-class than structlog's processor pipeline; winston's transports add weight pino skips by being log-only |
| E. Single shared logger via a sidecar (rsyslog, fluent-bit) | One wire format; one redaction rule set | Adds a sidecar to every dev's compose stack; overcomplicates v1-local |

Option **A** wins because it is the **minimum** shape that gets us JSON,
correlation, and enforceable redaction on both sides, while staying ≤ 2
dependencies per runtime and not pre-committing to a Phase-9 observability
stack we haven't picked yet (ADR-0007).

## Consequences

### Positive

- **Every log line is grep-and-jq friendly.** `docker compose logs agent |
  jq 'select(.event=="stt.completed") | .stt_latency_ms'` works from day
  one.
- **Correlation is one query.** Every line carries `request_id` and
  `correlation_id`; one of those two will match across browser, web, agent,
  and Sarvam (which echoes back `request_id`), so a full turn timeline is a
  single `jq -c 'select(.correlation_id=="…")'` per service.
- **Redaction has one place to fail.** The processor is the choke point;
  adding a new sensitive field is one line in two files, not an audit of
  every call site.
- **No code change to add log shipping.** When Phase 9.4 picks Loki / Vector
  / Datadog, stdout JSON is already the input format; the Phase-0 contract
  doesn't move.
- **Boot fails loud on misconfiguration.** `structlog` is configured at
  process start; `pino` is configured in `lib/logger.ts`. A missing
  mandatory field makes the processor refuse to emit (drops to a single
  `logger.bootstrap_failed` line, then `sys.exit(78)`), keeping silent
  drift out of production.

### Negative / Tradeoffs

- **Two libraries means two enforcement paths.** A field added on the
  Python side must also be added on the Node side and vice versa.
  Mitigated by listing the mandatory set in BIBLE §C.1 (single source of
  truth) and by a Phase-5 contract test (`web/tests/logger-parity.test.ts`)
  that asserts every BIBLE-listed field appears in a sample emit on both
  sides.
- **JSON is not human-eyeball-friendly.** Local-dev tailing wants
  pretty-printed lines; `docker compose logs agent | jq .` is workable but
  verbose. We accept this — `jq` (and `pino-pretty` for the rare Node-side
  hand-debug) are one pipe away. We will **not** add a "dev mode plaintext"
  toggle: that creates a second log format and the temptation to debug
  using only it.
- **`structlog` boot ordering matters.** Logs emitted *before* the
  processor chain is wired are non-redacted. Mitigated by configuring
  `structlog` as the *first* statement in `agent/app/main.py` (Phase 2.3)
  and by a unit test that imports the entrypoint and asserts the first
  emitted line is JSON.
- **`pino` redaction uses `[Redacted]` not omission by default.** We
  override to `remove: true` for the fields BIBLE §C.1 lists as "drop
  entirely" so that the offending key never appears in the log at all —
  presence-of-key can itself be a leak signal for someone diffing logs.

### Neutral / Notes

- **Log levels follow BIBLE §C.1**: DEBUG (off in dev by default) / INFO
  (turn-level events) / WARN (degradations) / ERROR (typed errors with
  `error_code` + `error_class`). Levels are part of the contract — adding a
  new one requires an ADR superseding this.
- **`trace_id` is reserved.** Both processors emit `trace_id` when present
  on the bound context but do not enforce its presence. Phase 9.4 may bind
  it via OTLP propagation; until then it's `null` and clients should treat
  it as optional.
- **Event-name discipline.** Every log line carries an `event` field
  whose value is `<component>.<verb>` (e.g. `stt.completed`,
  `db.connected`). The event vocabulary is a living dictionary in
  `agent/app/observability/events.py` (Phase 2.7).

## Mandatory field set (per BIBLE §C.1, restated for action)

Every emitted line carries:

| Field | Always present? | Source |
|---|---|---|
| `ts` | yes | ISO-8601 UTC, set by the processor (not the caller) |
| `level` | yes | logger method invoked |
| `service` | yes | `agent`, `web`, or `worker`; set by processor from env |
| `env` | yes | `dev`, `staging`, `prod`; set by processor from `CALLIDATE_ENV` |
| `request_id` | yes | bound by correlation-ID middleware on each request |
| `correlation_id` | yes | mirrors `request_id` for top-of-stack, may differ if propagated |
| `conversation_id` | when bound | bound by per-room context |
| `turn_id` | when bound | bound by per-turn context |
| `trace_id` | when bound | OTLP propagation; reserved for Phase 9.4 (ADR-0007) |
| `event` | yes | dotted verb, e.g. `stt.completed` |

Missing a "yes" field is a bug in the processor; the processor adds an
audit line (`logger.field_missing field=… caller=…`) and emits anyway —
silent drop would hide the bug.

## Implementation Notes

Files this ADR commits us to creating in later phases:

- **`agent/app/logging_setup.py`** (Phase 2.3) — `configure_logging()` that
  installs `structlog` processors in this order:
  1. `merge_contextvars` (binds `request_id` / `correlation_id`).
  2. `add_log_level`.
  3. `TimeStamper(fmt="iso", utc=True, key="ts")`.
  4. A custom `add_service_env_processor` that injects `service` + `env`
     from settings.
  5. A custom `redact_processor` implementing the BIBLE §C.1 drop / hash /
     truncate rules. Drop list is keyed on lowercased field name.
  6. `JSONRenderer(sort_keys=False)`.
  Stdlib `logging` is also rerouted via `structlog.stdlib.ProcessorFormatter`
  so third-party libraries (uvicorn, asyncpg) emit JSON too.

- **`web/lib/logger.ts`** (Phase 5.2) — `pino` configured with:
  - `level` from `LOG_LEVEL` env.
  - `formatters.level` returning `{ level: label }` (string, not number).
  - `formatters.log` injecting `service: 'web'`, `env`, `ts` (ISO).
  - `redact: { paths: [...drop list...], remove: true }`.
  - `messageKey: 'event'`.
  The middleware in `web/middleware.ts` binds `request_id` /
  `correlation_id` via `child(logger.bindings())` per request.

- **Unit tests** (Phase 2.3 / 5.2):
  - First emitted line on boot is JSON and contains all mandatory fields.
  - `Authorization: Bearer …` never appears in a log line, no matter how
    it's passed (header dict, kwarg, nested context).
  - `tester_name = "Asha"` appears only as a SHA-256-12 hash.
  - A 2000-char string becomes `<truncated:len=2000>`.
  - A line with `event=audit.something` is emitted at INFO and never
    truncated (audit lines have a higher size cap of 4096 — documented
    here, enforced in the processor).

- **Sample emit shape** (per BIBLE §C.1, copy preserved here for grep):
  ```json
  {"ts":"2026-05-20T11:32:14.502Z","level":"info","service":"agent","env":"dev","request_id":"7e2c…","conversation_id":"…","turn_id":"…","event":"stt.completed","stt_latency_ms":612,"sarvam_request_id":"sr_abc…","language_code":"hi-IN"}
  ```

## Open Questions

- **Field-parity test scope.** Should the Phase-5 contract test diff the
  *full* mandatory-field set on both sides, or only assert a hand-picked
  smoke subset? Lean toward full; if the test gets flaky, narrow it then
  amend this ADR.
- **DEBUG-level discipline.** BIBLE §C.1 says DEBUG is "local-only chatter,
  off by default in dev". Do we still gate DEBUG behind a per-module
  enablement (`LOG_LEVEL_MODULE_X=DEBUG`), or one global flag? Defer to
  Phase 2.3 — if one global flag is too noisy we'll add per-module later.
- **Structured exception serialization.** When an exception is logged, do
  we emit the full chained `cause` traceback, or a flattened one-level
  `error_code` + `error_class` + `message`? Currently planned: flatten by
  default, attach the full traceback only at DEBUG. Pinned by ADR-0003
  (error envelope) which already standardizes the shape.

## Rollback / Exit Strategy

- The processor chain is additive; reverting to "no redaction" is two
  lines (remove the `redact_processor` from both setups). We would do this
  only with an ADR superseding §C.1 — and we won't.
- The JSON-renderer can be swapped for `ConsoleRenderer` (structlog) /
  `pino-pretty` (Node) **only for local dev** via an env flag, but doing so
  forfeits the contract above. We have explicitly not built that toggle in
  Phase 0; the cost of being able to easily downgrade outweighs the dev
  convenience.
- If we later adopt OpenTelemetry logs SDK (ADR-0007), this ADR is
  superseded by an OTLP-pipeline one and the processor chain becomes a thin
  OTLP exporter. The mandatory-field contract carries over unchanged.

## References

- BIBLE.md §C.1 — Structured logging (mandatory fields, levels, redaction rules, sample shape).
- BIBLE.md §C.4 — Security baseline (no live audio bytes; Sarvam request body redaction).
- BIBLE.md §C.5 — Correlation ID middleware.
- ADR-0001 — Env / profile strategy (`CALLIDATE_ENV` → `env` field).
- ADR-0003 — Error envelope shape (typed errors → log `error_code` + `error_class`).
- ADR-0007 (Proposed) — Observability stack; will subsume the "log shipping" decision in Phase 9.4.
- [structlog docs — processor chains](https://www.structlog.org/en/stable/processors.html)
- [pino docs — redaction and formatters](https://getpino.io/#/docs/redaction)
- [Twelve-Factor App — XI. Logs](https://12factor.net/logs)
