"""Per-request access log middleware (BIBLE §C.5).

Each request produces two structured log lines:

  * ``http.request`` — emitted before the handler runs, with method + path.
    Cheap, but lets us see *that* a request landed even if the handler
    hangs or 5xxs before completion.
  * ``http.response`` — emitted after the handler returns (or the
    middleware chain raises), with the same method/path plus status code
    and ``duration_ms``. ``duration_ms`` uses ``time.perf_counter()`` for
    monotonicity so a wall-clock jump never produces a negative latency.

The middleware runs *inside* the correlation-id middleware (Starlette
wraps in registration order; see ``http_app.create_app``), so the §C.1
``request_id`` is already on ``contextvars`` and every line above
inherits it automatically. We deliberately do not include query strings
in the log — admin endpoints don't carry sensitive query data today, but
the redaction surface would grow unbounded if we did.

If the handler raises, we still emit ``http.response`` with status=500
and re-raise. That keeps the request log honest even when an unhandled
exception propagates past the app's exception handlers — which can
happen for middleware-level failures higher in the stack.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

__all__ = ["RequestLogMiddleware"]


_log = structlog.get_logger("app.http")


class RequestLogMiddleware(BaseHTTPMiddleware):
    """Log ``http.request`` + ``http.response`` with method/path/status/duration."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        method = request.method
        path = request.url.path

        _log.info("http.request", method=method, path=path)

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # The exception will be turned into a 500 by FastAPI's outer
            # handler; pin a synthetic status here so the access log stays
            # complete even when the response object never materialised.
            duration_ms = int((time.perf_counter() - start) * 1000)
            _log.exception(
                "http.response",
                method=method,
                path=path,
                status=500,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = int((time.perf_counter() - start) * 1000)
        _log.info(
            "http.response",
            method=method,
            path=path,
            status=response.status_code,
            duration_ms=duration_ms,
        )
        return response
