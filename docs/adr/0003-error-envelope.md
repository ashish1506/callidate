# ADR-0003: Error Envelope Shape

- **Status:** Accepted
- **Date:** 2026-05-21
- **Deciders:** ashish2010sharma@gmail.com (+ Callidate engineering)
- **Tags:** `api`, `backend`, `frontend`, `security`

---

## Context

Callidate exposes HTTP surfaces in two places: the Next.js web app under
`/api/v1/*` (BIBLE §C.9) and the Python agent's admin port at `:8080`
(BIBLE §C.5). Both runtimes will, in steady state, return errors for
predictable reasons — validation failures, expired signed URLs, Sarvam
upstream timeouts, rate-limit rejections, dead-letter persistence — and
they need to do so in a shape that:

1. **The browser / admin UI can switch on programmatically.** A toast that
   says "service unavailable" is fine; a UI that retries on
   `SARVAM_STT_TIMEOUT` but bails on `SARVAM_BAD_KEY` is better. That
   requires a stable, machine-readable identifier per error class — not the
   `message` (which is for humans and may be translated).
2. **Carries the request_id that ties it to logs and traces.** When a
   tester reports "I clicked End and saw an error", the support flow is
   "ask for the request_id, paste into `jq` of the agent's logs". The
   envelope must surface that ID even when the underlying HTTP request
   never reached application code (a middleware rejection has the ID too).
3. **Cannot leak secrets.** BIBLE §C.4 forbids secrets in error messages.
   The envelope's shape must make it structurally awkward to attach raw
   exception text or unbounded `repr()` output.

The Python typed-error hierarchy and TypeScript mirror are already pinned
in BIBLE §C.2; this ADR pins the **serialized wire shape** that both sides
emit and consume, the **status-code mapping**, and the **`details` field
discipline**.

## Decision

> We will return **every** HTTP error response — from both the agent's
> admin port and the web app — using the envelope
>
> ```json
> { "error": { "code": "...", "message": "...", "request_id": "...", "details": { ... } } }
> ```
>
> with `code` a stable `UPPER_SNAKE_CASE` identifier, `message` a
> human-readable string scrubbed of secrets, `request_id` matching the
> response header `X-Request-Id` and the structured-log
> `request_id`/`correlation_id`, and `details` an optional object for
> validator output and per-field issues.

The HTTP status code conveys the *class* of failure; the envelope conveys
the *specific* failure within that class. The two are independent: every
4xx/5xx response is enveloped; envelopes never appear on 2xx/3xx.

## Options Considered

| Option | Pros | Cons |
|---|---|---|
| **A. Compact envelope `{error: {code, message, request_id, details?}}`** (chosen) | Minimal surface; one shape from day one; trivial to switch on in TS; pairs naturally with the §C.2 Python exception hierarchy; secrets-safe by construction (no `cause`/`repr` field) | Not a recognized IETF standard; consumers who already speak RFC 7807 need a tiny adapter |
| B. RFC 7807 Problem Details (`{type, title, status, detail, instance, ...}`) | IETF-standard; widely tooled (Spring Boot, ASP.NET emit this by default) | `type` URI is rarely useful for a 1-process-pair app; "title" vs "detail" string fields create ambiguity vs `code` discipline; extension members aren't a tight enough contract for the things we actually want (`request_id`, `details`) |
| C. GraphQL-style `{errors: [{message, extensions: {code, ...}}, ...]}` | Familiar shape if we ever move to GraphQL | Forces an array even for the 99% case of one error; nesting `code` under `extensions` makes client switches less ergonomic; we have no GraphQL plans |
| D. Plain text body + HTTP status only | Smallest possible payload | No machine code → branches on `message` text or status only; brittle as soon as a status maps to >1 specific reason; impossible to convey `request_id` without polluting `message` |
| E. Pydantic / Zod default error shapes (different per runtime) | Zero work upfront | Two shapes; the web has to translate before logging or rendering; cross-process correlation fails on a typo |

Option **A** wins on three counts: smallest schema that captures what we
actually need, structurally hard to leak through (no free-form `cause`
field), and one shape end-to-end. RFC 7807 (B) was the strongest
alternative — we'd adopt it if we already had downstream consumers using
it, but we don't, and its extra fields would mostly be ignored.

## Field semantics

| Field | Type | Required | Notes |
|---|---|---|---|
| `code` | `string` | yes | `UPPER_SNAKE_CASE`, stable identifier from a closed vocabulary maintained in `agent/app/errors.py` and mirrored in `web/lib/errors.ts`. Examples: `VALIDATION_ERROR`, `SARVAM_STT_TIMEOUT`, `RATE_LIMITED`, `IDEMPOTENCY_KEY_CONFLICT`, `INTERNAL_ERROR`. Adding a new code touches both files in the same PR. |
| `message` | `string` | yes | Human-readable. ≤ 280 chars (truncated by the envelope serializer with `…` if longer). **MUST** be free of secrets, raw exception text, SQL fragments, or filesystem paths. Default messages live alongside `code` in the registry; route handlers may override with a more specific phrasing but cannot inject upstream-response text. |
| `request_id` | `string` | yes | UUIDv4. Mirrors the response header `X-Request-Id` and the `request_id` / `correlation_id` field of the structured-log line emitted for this failure. If the middleware fired before the application set an ID, the envelope still carries one — generated at envelope time. |
| `details` | `object` | optional | Per-code free-form payload. Two well-known shapes: (a) Pydantic / Zod issues list under `details.issues` — `[{path, code, message}, ...]` for `VALIDATION_ERROR`; (b) per-resource pointers under `details.resource_id` for 404s. **MUST NOT** include nested envelopes, raw upstream bodies, or anything matching a redaction rule from ADR-0002. |

The envelope is **closed**: any field other than `error` at the top level
or any key other than the four above inside `error.*` is a serializer bug,
not a feature.

## Status-code mapping

A subset of the typed hierarchy (BIBLE §C.2) maps to HTTP status as
follows. The full table lives in `agent/app/errors.py`'s
`STATUS_BY_EXCEPTION` dict; this ADR captures the contract.

| Exception (Python) | HTTP status | Default `code` |
|---|---|---|
| `ValidationError` | `400` | `VALIDATION_ERROR` |
| (auth, Phase 8) | `401` | `UNAUTHENTICATED` |
| (authz, Phase 8) | `403` | `FORBIDDEN` |
| `RepositoryError` (`NotFound`) | `404` | `NOT_FOUND` |
| `IdempotencyConflict` | `409` | `IDEMPOTENCY_KEY_CONFLICT` |
| (rate limit, Phase 2.5 / 5.2) | `429` | `RATE_LIMITED` |
| `SarvamSTTError` / `SarvamTTSError` (timeout) | `504` | `SARVAM_STT_TIMEOUT` / `SARVAM_TTS_TIMEOUT` |
| `OllamaError` (timeout) | `504` | `LLM_TIMEOUT` |
| `ExternalServiceError` (other) | `502` | `UPSTREAM_ERROR` |
| `CallidateError` (uncaught subclass) | `500` | `INTERNAL_ERROR` |
| Any non-`CallidateError` exception | `500` | `INTERNAL_ERROR` |

`ConfigError` is **not** in this table — it fires at boot, before the HTTP
server is up, and exits 78 instead of returning an envelope (ADR-0001).

## Consequences

### Positive

- **Clients switch on `code`, not status.** The web's fetch wrapper and
  the admin UI's API client both have one helper (`async function call(...)`)
  whose error path looks like:
  ```ts
  if (res.ok) return res.json();
  const env = (await res.json()).error;
  throw new ApiError(env.code, env.message, env.request_id, env.details);
  ```
  Components then `instanceof ApiError` + `switch (err.code)` — no string
  parsing.
- **Support is one paste.** "Send me the `request_id` from the toast" →
  paste into `docker compose logs agent | jq 'select(.request_id=="…")'`
  → full timeline. Works because the envelope `request_id` always equals
  the response header and the log field.
- **Secrets cannot leak via `repr()`.** The envelope serializer reads
  registered (`code`, `message`) tuples, never `str(exc)`. Adding a new
  upstream error means adding a code to the registry — there's no
  "default to `str(exc)`" path that bypasses redaction.
- **`details` makes validation usable.** A 400 with
  `details.issues = [{path: ["body","tester_name"], code: "too_short"}, ...]`
  lets the UI render per-field errors immediately, with no second round-trip.
- **Both runtimes share one shape.** Web's route handler can rethrow an
  upstream agent envelope verbatim (status + body) and the browser doesn't
  see two different shapes.

### Negative / Tradeoffs

- **Code registry must stay aligned.** Every new exception class wants a
  code; the temptation to skip the registry and pass an ad-hoc string is
  real. Mitigated by: (a) a unit test that asserts every concrete subclass
  of `CallidateError` has an entry in `STATUS_BY_EXCEPTION`; (b) a parallel
  `web/lib/errors.ts` test that the TS union of codes equals the Python
  set (Phase 5.2 — yes, the same parity-test approach as ADR-0002).
- **Not RFC 7807.** Any future consumer that expects Problem Details will
  need an adapter. The adapter is ~10 lines and we'll write it when there's
  a real consumer; speculative compatibility costs more than it saves.
- **Adds one allocation per error.** The envelope is materialized even
  when no client is reading the body (e.g. `HEAD` requests). Negligible at
  v1-local scale; revisit if Phase 9 latency budget tightens.
- **`details` is a foot-gun.** A handler that dumps an upstream Sarvam
  error body into `details.raw` would defeat the whole secret-safety
  argument. Mitigated by ADR-0002's redaction processor *also* running on
  the envelope body before serialization (configured in
  `agent/app/http_app.py` exception handler).

### Neutral / Notes

- **Per-route override is allowed but rare.** A handler can return a
  specific `code` other than the exception's default (e.g.
  `Idempotency-Key` mismatch returning `IDEMPOTENCY_KEY_CONFLICT` rather
  than the generic `VALIDATION_ERROR` it derives from). The override is one
  argument to `to_envelope(exc, code="…")`.
- **`message` is i18n-eligible but not i18n-implemented.** v1-local is
  Hinglish-only on user surfaces and English-only on admin/error surfaces.
  The envelope reserves `message` as the human string; if i18n is added
  later, lookup by `code` is the migration path — `message` becomes a
  client-side concern.
- **`request_id` and `correlation_id`.** Some Phase 4 server-initiated
  flows (LiveKit data-channel callbacks) propagate a `correlation_id` that
  diverges from the per-request `request_id`. The envelope carries
  `request_id` because that's the value matching the response header; the
  log line carries both.

## Implementation Notes

Wired in subsequent stages — pinned here so the contract is one ADR away:

- **`agent/app/errors.py`** (Phase 2.4) — owns the
  `STATUS_BY_EXCEPTION: dict[type[CallidateError], tuple[int, str]]` map
  plus a `to_envelope(exc: BaseException, *, request_id: str, code: str | None = None) -> dict` helper that:
  1. Looks up status + default code from the registry; falls back to
     `(500, "INTERNAL_ERROR")` for unknown exceptions.
  2. Reads the `message` from the registry default (or
     `getattr(exc, "user_message", None)` for hand-thrown user-facing
     messages — never `str(exc)`).
  3. Embeds the `request_id` from the bound context.
  4. Merges `getattr(exc, "details", None)` if it is a dict and contains
     no banned keys (regex-checked against the BIBLE §C.1 redaction list).

- **`agent/app/http_app.py`** (Phase 2.5) — single
  `@app.exception_handler(Exception)` that calls `to_envelope` and returns
  `JSONResponse(status_code=status, content={"error": env})` with
  `X-Request-Id` header echoed.

- **`web/lib/errors.ts`** (Phase 5.2) — mirrors the registry; exports an
  `ApiError` class and a `parseErrorEnvelope(res)` helper for fetch
  consumers. Server routes call `errorEnvelope(req, code, message,
  details?)` to build the response.

- **`web/middleware.ts`** (Phase 5.2) — synthesizes a `request_id` if the
  incoming `X-Request-Id` header is absent and echoes it on every response,
  including error responses generated by Next.js itself
  (404 page, 500 page) which wrap the default rendering in the envelope
  shape so the contract holds even for framework-emitted errors.

- **Unit tests** (Phase 2.4 / 5.2):
  - `to_envelope(SarvamSTTError(...), request_id="…")` returns
    `{code: "SARVAM_STT_TIMEOUT", message: ..., request_id: "…"}` and
    status `504`.
  - The envelope serializer rejects (in test) any `details` payload
    containing a redaction-listed key (`Authorization`, `password`, …)
    and falls back to a `details: null` envelope plus a `WARN` log line.
  - Every concrete `CallidateError` subclass has an entry in
    `STATUS_BY_EXCEPTION`.
  - TS / Python code-set parity test (Phase 5.2).

- **Sample shapes** for reference:

  Validation (400):
  ```json
  {
    "error": {
      "code": "VALIDATION_ERROR",
      "message": "Request body failed validation.",
      "request_id": "7e2c0c4e-…",
      "details": {
        "issues": [
          { "path": ["body", "tester_name"], "code": "too_short", "message": "must be ≥ 2 chars" }
        ]
      }
    }
  }
  ```

  Upstream timeout (504):
  ```json
  {
    "error": {
      "code": "SARVAM_STT_TIMEOUT",
      "message": "Speech-to-text timed out; please try again.",
      "request_id": "7e2c0c4e-…"
    }
  }
  ```

  Unknown failure (500):
  ```json
  {
    "error": {
      "code": "INTERNAL_ERROR",
      "message": "An unexpected error occurred.",
      "request_id": "7e2c0c4e-…"
    }
  }
  ```

## Open Questions

- **`Retry-After` header.** For `RATE_LIMITED` (429), do we include a
  retry hint? Leaning yes (HTTP standard), as a header alongside the
  envelope — the envelope itself stays minimal. Pin in Phase 2.5.
- **Per-error documentation pages.** Should every `code` resolve to a
  human-readable doc URL (à la `https://docs.callidate.dev/errors/SARVAM_STT_TIMEOUT`)?
  Useful but premature; revisit when docs hosting is decided in Phase 9.
- **Streaming response errors.** SSE / chunked-encoding errors mid-stream
  cannot be conveyed via the envelope (status code already 200). For Phase
  4.5 (`/api/v1/transcript/stream`, if added) we'd emit a final
  `event: error` SSE frame whose `data` is the envelope. Defer the
  decision to Phase 5.6 (live transcript) — no need to commit now.

## Rollback / Exit Strategy

- The envelope is a strict subset of RFC 7807, so a migration path exists:
  serialize `code` as `type`, `message` as `title`, `details` as
  extension members. Two-line change in the serializer; no schema
  migration needed.
- Dropping `details` (if it ever becomes a leak vector despite the
  guards) is a one-line config flip — clients tolerate it being absent by
  design.
- Reverting to "no envelope, just text" is theoretically a config flip but
  practically impossible: every client surface assumes the envelope shape
  after Phase 5. Requires a superseding ADR.

## References

- BIBLE.md §C.2 — Error handling (typed hierarchy, HTTP error envelope, timeouts).
- BIBLE.md §C.5 — Observability (correlation ID middleware, `X-Request-Id` propagation).
- BIBLE.md §C.9 — API conventions (`/api/v1/...`, version pinning).
- ADR-0001 — Env / profile strategy (`ConfigError` → exit 78, NOT an envelope).
- ADR-0002 — Logging format (redaction processor reused by the envelope serializer).
- [RFC 7807 — Problem Details for HTTP APIs](https://datatracker.ietf.org/doc/html/rfc7807) — strongest "Option B" comparison.
- [FastAPI exception handlers](https://fastapi.tiangolo.com/tutorial/handling-errors/) — the agent-side implementation pattern.
- [Next.js route handlers — Response](https://nextjs.org/docs/app/api-reference/file-conventions/route#response) — the web-side implementation pattern.
