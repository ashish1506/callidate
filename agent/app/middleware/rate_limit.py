"""Token-bucket rate limiter for the agent admin port (BIBLE §C.4, §C.5).

Scope: per ``(client_ip, route_path)`` bucket. The §C.4 policy is **no-op
in dev**, **token-bucket per-IP** in prod — this middleware encodes both
behaviors and selects via the ``env`` constructor kwarg so the call site
(``http_app.create_app``) is the single decision point.

Algorithm. Standard token bucket:

  * Capacity = burst (30 tokens by default).
  * Refill rate = ``rate_per_s`` (10 tokens/s by default).
  * On each request, refill the bucket by ``elapsed * rate_per_s`` (capped
    at capacity) and consume one token. Empty bucket → 429.

The bucket store is an in-process dict guarded by a single ``asyncio.Lock``.
Two reasons we don't reach for a Redis-backed limiter here:

  * v1-local runs a single agent worker (BIBLE §B.1). A multi-worker prod
    deployment in Phase 9 will swap this implementation for a shared
    backend; the public surface (`RateLimitMiddleware(env=…)`) stays.
  * The dev profile is a no-op, so the in-memory store is only ever
    exercised in prod tests + the eventual Phase 9 prod stack.

Identity. The client IP comes from ``Request.client.host``. We do *not*
trust ``X-Forwarded-For`` — there is no reverse proxy in front of the
agent admin port today (it's an internal compose service), and lying
about an X-Forwarded-For header is a trivial bypass.

Headers. On a 429 we set ``Retry-After`` to the integer seconds until the
next token is available, rounded up. That is the canonical RFC 6585
contract and gives a client polling for capacity an immediate hint.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

__all__ = ["RateLimitMiddleware", "TokenBucket"]


_log = structlog.get_logger("app.http.rate_limit")

# §C.4 — "10 req/s sustained, burst 30" for /api/v1/feedback and /api/v1/token.
# Applied uniformly per (IP, route) until per-route overrides are introduced
# alongside the real routes in Phase 5.
_DEFAULT_RATE_PER_S = 10.0
_DEFAULT_BURST = 30
_ENV_PROD = "prod"


@dataclass
class TokenBucket:
    """Single token bucket — capacity, refill rate, last refill timestamp.

    State is mutated under the middleware's ``asyncio.Lock`` so concurrent
    requests on the same key serialize cleanly. Splitting the lock per
    bucket would be a memory liability for high-cardinality (IP, route)
    spaces; one global lock is fine at v1-local scale.
    """

    capacity: float
    rate_per_s: float
    tokens: float
    last_refill: float

    def take(self, now: float) -> tuple[bool, float]:
        """Try to consume one token; return ``(allowed, retry_after_s)``.

        ``retry_after_s`` is meaningful only when ``allowed is False``: it
        is the wall-clock time until the bucket will hold at least one
        token again, so callers can echo it as the ``Retry-After`` header.
        """
        elapsed = max(0.0, now - self.last_refill)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_s)
        self.last_refill = now

        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True, 0.0

        deficit = 1.0 - self.tokens
        retry_after = deficit / self.rate_per_s if self.rate_per_s > 0 else float("inf")
        return False, retry_after


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Token-bucket limiter; no-op outside prod (BIBLE §C.4)."""

    def __init__(
        self,
        app: object,
        *,
        env: str,
        rate_per_s: float = _DEFAULT_RATE_PER_S,
        burst: int = _DEFAULT_BURST,
    ) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._enabled = env == _ENV_PROD
        self._rate_per_s = rate_per_s
        self._burst = burst
        self._buckets: dict[tuple[str, str], TokenBucket] = {}
        self._lock = asyncio.Lock()

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if not self._enabled:
            return await call_next(request)

        # ``request.client`` can be None when the ASGI scope lacks the
        # client tuple (TestClient does this in some configs). Fall back
        # to a sentinel so the bucket key stays well-defined.
        client_ip = request.client.host if request.client else "unknown"
        key = (client_ip, request.url.path)

        async with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = TokenBucket(
                    capacity=float(self._burst),
                    rate_per_s=self._rate_per_s,
                    # New buckets start full so the first ``burst`` requests
                    # always succeed — that is the canonical token-bucket
                    # warm-start behaviour and matches users' expectations.
                    tokens=float(self._burst),
                    last_refill=time.monotonic(),
                )
                self._buckets[key] = bucket
            allowed, retry_after_s = bucket.take(time.monotonic())

        if not allowed:
            _log.warning(
                "http.rate_limited",
                method=request.method,
                path=request.url.path,
                client_ip=client_ip,
                retry_after_s=math.ceil(retry_after_s),
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "rate_limited",
                        "message": "Too Many Requests",
                        "request_id": getattr(request.state, "request_id", ""),
                        "details": {"retry_after_s": math.ceil(retry_after_s)},
                    },
                },
                headers={"Retry-After": str(math.ceil(retry_after_s))},
            )

        return await call_next(request)
