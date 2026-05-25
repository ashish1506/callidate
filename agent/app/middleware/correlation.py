"""Correlation-ID middleware (BIBLE §C.5).

Every response carries an ``x-request-id`` header — either the value the
caller sent or a freshly minted UUIDv4. The same identifier is bound to
``structlog.contextvars`` for the duration of the request so every log line
emitted by the handler chain inherits the §C.1 ``request_id`` field
automatically (no explicit kwarg required at the call site).

Why a fresh UUID by default. The §C.5 contract says *both* runtimes (agent
admin port + web BFF) generate a UUIDv4 when the header is missing, so a
direct ``curl`` against the agent — with no proxy in front — still produces
a correlated log trail. Accepting *any* caller-supplied value is deliberate:
the only consumer with the authority to set it is the web BFF, and that
sits on the same docker-compose network with no public ingress (BIBLE
§B.1).

Implementation notes:

  * Header lookup is case-insensitive — ``Request.headers`` already
    lower-cases incoming names, so we ask for ``x-request-id``.
  * The bound value lives on ``structlog.contextvars`` which is *task-local*
    (asyncio context-vars are copied per task at task creation). FastAPI
    runs each request in its own task, so a binding from request A cannot
    leak into request B's logger context. We still ``unbind_contextvars``
    on exit to keep the picture tidy in long-running test tasks that
    construct multiple requests on the same task.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from structlog.contextvars import bind_contextvars, unbind_contextvars

__all__ = ["CorrelationIdMiddleware", "REQUEST_ID_HEADER"]

# Canonical wire spelling. Starlette normalises to lower-case on read, but the
# response header we set echoes back in this exact form so a log/CDN
# downstream can grep for it consistently.
REQUEST_ID_HEADER = "x-request-id"


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Bind a request_id, propagate it to structlog, echo on the response."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or str(uuid.uuid4())

        # Stash on request.state so downstream handlers (e.g. the exception
        # renderer in http_app) can read it without re-parsing headers.
        request.state.request_id = request_id

        # Bind to structlog so every log line in this request inherits the
        # §C.1 request_id field. We unbind on exit even though contextvars
        # are task-local — defensive cleanup keeps tests that drive multiple
        # requests on a shared task from showing stale bindings.
        bind_contextvars(request_id=request_id)
        try:
            response = await call_next(request)
        finally:
            unbind_contextvars("request_id")

        response.headers[REQUEST_ID_HEADER] = request_id
        return response
