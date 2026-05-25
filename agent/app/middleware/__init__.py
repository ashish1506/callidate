"""HTTP middleware for the agent's admin port (BIBLE §C.5, §C.4).

Three middlewares wrap every request that lands on the FastAPI app from the
outside in:

  1. ``CorrelationIdMiddleware`` — reads/generates ``x-request-id``, binds it
     to ``structlog.contextvars`` so every downstream log line carries the
     §C.1 ``request_id`` field, and echoes it back on the response header.
  2. ``RequestLogMiddleware`` — logs ``http.request`` + ``http.response`` with
     method, path, status, ``duration_ms`` (BIBLE §C.5 observability).
  3. ``RateLimitMiddleware`` — no-op outside prod; in prod a token-bucket
     (10 rps / burst 30) per ``(IP, route)`` per §C.4 / §C.5.

``app.http_app.create_app`` is the single mounting site (registration order
matters — Starlette wraps middleware *inside-out*, so the registration order
is the reverse of the execution order; the factory documents the trick).
"""

from app.middleware.correlation import CorrelationIdMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_log import RequestLogMiddleware

__all__ = [
    "CorrelationIdMiddleware",
    "RateLimitMiddleware",
    "RequestLogMiddleware",
]
