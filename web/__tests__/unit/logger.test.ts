// Vitest — BIBLE §C.1 redaction contract for the web logger.
//
// Builds a logger that writes JSON lines into an in-memory array (pino accepts
// any object with a `write(line)` method as its destination), exercises the
// redaction list end-to-end, and asserts each sensitive path collapses to the
// censor token. If the runtime instance ever drifts from the asserted
// behaviour, this case fails before a deploy can ship leaking logs.

import { describe, expect, it } from "vitest";
import {
  REDACT_PATHS,
  createLogger,
  withLogger,
  getRequestLogger,
} from "@/lib/logger";

type CapturedLine = Record<string, unknown>;

function makeCapturingLogger() {
  const lines: CapturedLine[] = [];
  const stream = {
    write(chunk: string) {
      lines.push(JSON.parse(chunk) as CapturedLine);
    },
  };
  const log = createLogger(stream);
  return { log, lines };
}

describe("logger redaction (BIBLE §C.1)", () => {
  it("exposes the documented redact paths", () => {
    expect(REDACT_PATHS).toEqual([
      "req.headers.authorization",
      "req.headers.cookie",
      "*.password",
      "*.note",
      "*.corrected_text",
    ]);
  });

  it("redacts Authorization and Cookie from req.headers", () => {
    const { log, lines } = makeCapturingLogger();

    log.info(
      {
        req: {
          method: "POST",
          headers: {
            authorization: "Bearer secret-token",
            cookie: "session=abc123",
            "user-agent": "vitest",
          },
        },
      },
      "http.request",
    );

    const entry = lines[0];
    const headers = (entry.req as { headers: Record<string, unknown> }).headers;
    expect(headers.authorization).toBe("[redacted]");
    expect(headers.cookie).toBe("[redacted]");
    // Non-sensitive headers must survive the pass intact.
    expect(headers["user-agent"]).toBe("vitest");
  });

  it("redacts one-level-deep password / note / corrected_text", () => {
    const { log, lines } = makeCapturingLogger();

    log.info(
      {
        user: { password: "hunter2", id: "u-1" },
        feedback: {
          note: "free-text tester input",
          corrected_text: "edited transcript",
          rating: 1,
        },
      },
      "feedback.submitted",
    );

    const entry = lines[0];
    const user = entry.user as Record<string, unknown>;
    const feedback = entry.feedback as Record<string, unknown>;
    expect(user.password).toBe("[redacted]");
    expect(user.id).toBe("u-1");
    expect(feedback.note).toBe("[redacted]");
    expect(feedback.corrected_text).toBe("[redacted]");
    expect(feedback.rating).toBe(1);
  });

  it("emits ts / level / service / env on every line", () => {
    const { log, lines } = makeCapturingLogger();
    log.info("boot");

    const entry = lines[0];
    expect(entry.level).toBe("info");
    expect(entry.service).toBe("web");
    expect(typeof entry.env).toBe("string");
    expect(typeof entry.ts).toBe("string");
    expect(() => new Date(entry.ts as string).toISOString()).not.toThrow();
  });
});

describe("withLogger binds request_id", () => {
  it("creates a child logger carrying the incoming x-request-id", async () => {
    const handler = withLogger(async () => {
      const child = getRequestLogger();
      // pino exposes the bound bindings via `.bindings()`.
      return new Response(JSON.stringify(child.bindings()), { status: 200 });
    });

    const req = new Request("http://localhost/", {
      headers: { "x-request-id": "req-fixed-123" },
    });
    const res = await handler(req);
    const body = (await res.json()) as { request_id?: string };
    expect(body.request_id).toBe("req-fixed-123");
  });

  it("mints a UUIDv4 when x-request-id is missing", async () => {
    const handler = withLogger(async () => {
      const bindings = getRequestLogger().bindings();
      return new Response(JSON.stringify(bindings), { status: 200 });
    });

    const req = new Request("http://localhost/");
    const res = await handler(req);
    const body = (await res.json()) as { request_id?: string };
    expect(body.request_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
    );
  });
});
