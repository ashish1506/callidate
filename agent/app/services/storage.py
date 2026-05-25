"""MinIO/S3 storage helper for audio recordings.

Source-of-truth refs: BIBLE §C.4 (bucket private from day one; playback always
via short-lived signed URLs), §C.2 (per-call budgets: PUT 10 s, signed-URL
gen 2 s; retry-with-jitter 3 attempts; one CB per external service), §H.4
(PUT failure → retry 3x then dead-letter), §B.1 (MinIO sits inside the
compose network), and ``infra/compose/docker-compose.yml`` (the matching
``minio-init`` bootstrap creates the bucket, enables versioning, and
applies the noncurrent-version lifecycle rule).

Stage 1.3 implemented just enough of this facade to round-trip a payload via
a presigned GET URL. Stage 2.7 (BIBLE §C.5) added ``head_bucket`` and the
module-singleton lifecycle. Stage 3.4 (BIBLE §C.4 + §H.4) promotes
:meth:`StorageService.put_audio` and :meth:`StorageService.get_signed_url`
to the §C.2 plumbing — async surface (sync boto3 wrapped in
``asyncio.to_thread``), tenacity retry on transient errors only, hand-rolled
circuit breaker, typed :class:`MinIOError` on every terminal failure — and
attaches the §C.4 forensic metadata (``tester-name-hash`` / ``request-id`` /
``scenario``) to every upload.

``head_bucket`` stays synchronous on purpose: ``app.api.health.check_minio``
already wraps it in ``asyncio.to_thread`` + ``asyncio.wait_for`` so the
/readyz handler is cancellable, and the §C.5 1-second probe budget is
shorter than the §C.2 per-call PUT budget we widened the client read
timeout to support.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any, cast

import boto3
import botocore.exceptions
import structlog
from botocore.config import Config
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.config import Settings
from app.errors import MinIOError
from app.services._circuit_breaker import AsyncCircuitBreaker, CircuitOpenError

__all__ = [
    "StorageService",
    "bootstrap_storage",
    "get_storage",
    "shutdown_storage",
]

_log = structlog.get_logger("app.services.storage")

# Default presigned URL TTL — 15 minutes (BIBLE §C.4). Callers may pass a
# shorter or longer window per-call via ``get_signed_url(expires_s=…)``.
_DEFAULT_SIGNED_URL_EXPIRY_S = 900

# Per-call socket timeouts on the underlying botocore client. ``read_timeout``
# is the BIBLE §C.2 MinIO PUT ceiling (10 s) — tenacity wraps the call in
# retries, so each attempt gets the full per-call budget rather than a
# global one. The connect timeout stays short because MinIO is on the
# compose network: a slow TCP handshake is always a real problem worth
# failing fast on.
#
# ``head_bucket`` (§C.5 readyz probe) is cancellable from the call site
# via ``asyncio.wait_for`` at 1 s, so the long read timeout below does not
# starve the readiness probe — the worst case is one orphaned worker
# thread that completes in the background and is GC'd after the §C.5 10 s
# probe interval.
#
# ``max_attempts`` is 1 (the initial attempt only) so the tenacity layer is
# the single source of retries (BIBLE §C.2 — one retry policy per call).
_BOTO_CONNECT_TIMEOUT_S = 2
_BOTO_READ_TIMEOUT_S = 10
_BOTO_MAX_ATTEMPTS = 1

# §C.2 retry policy verbatim — 3 attempts, expo + jitter (initial 0.1 s,
# factor 2.0, jitter ±0.2, cap 2 s). Tenacity's ``wait_exponential_jitter``
# accepts these knobs directly.
_RETRY_INITIAL_S = 0.1
_RETRY_CAP_S = 2.0
_RETRY_EXP_BASE = 2.0
_RETRY_JITTER_S = 0.2
_RETRY_ATTEMPTS = 3

# §C.2 generate-presigned-URL budget. The call is local crypto (no network),
# so this is a guardrail against pathological clock skew or future async
# resolver work, not a real per-request deadline.
_SIGN_TIMEOUT_S = 2.0


def _hash_tester_name(tester_name: str) -> str:
    """SHA-256(tester_name).hexdigest()[:12] — the §C.1 redaction recipe.

    The same 12-char prefix the structlog redactor stamps onto every
    log line for ``tester_name``; using the same fingerprint here means
    a forensic trace from object-metadata back to logs is a string-equal
    join rather than a re-hash.
    """
    return hashlib.sha256(tester_name.encode("utf-8")).hexdigest()[:12]


def _client_error_status(exc: botocore.exceptions.ClientError) -> int | None:
    """Extract the HTTP status code from a botocore ``ClientError``.

    ``ClientError.response`` is a free-form dict — defensively probe for
    the well-known shape ``{"ResponseMetadata": {"HTTPStatusCode": int}}``
    and return ``None`` if anything is missing rather than blowing up the
    retry predicate over a malformed response.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    meta = response.get("ResponseMetadata")
    if not isinstance(meta, dict):
        return None
    status = meta.get("HTTPStatusCode")
    return status if isinstance(status, int) else None


def _is_retryable(exc: BaseException) -> bool:
    """Tenacity predicate — retry only transient transport + 5xx (BIBLE §C.2).

    ``BotoCoreError`` covers every transport-level failure botocore raises
    before the response is parsed (``EndpointConnectionError``,
    ``ConnectTimeoutError``, ``ReadTimeoutError``, ``ConnectionClosedError``,
    …). ``ClientError`` is the post-response service error — we dispatch on
    the HTTP status code so 5xx retries and 4xx (auth, bucket missing,
    bad key, body too large) goes straight to the typed terminal arm.
    """
    if isinstance(exc, botocore.exceptions.BotoCoreError):
        return True
    if isinstance(exc, botocore.exceptions.ClientError):
        status = _client_error_status(exc)
        return status is not None and 500 <= status < 600
    return False


class StorageService:
    """Async S3-style facade over MinIO with §C.2 timeout/retry/CB plumbing.

    The constructor wires a single boto3 S3 client; the instance is safe to
    share across threads (botocore clients are thread-safe). The bucket is
    assumed to exist — creation is the responsibility of the compose
    ``minio-init`` bootstrap, not the runtime path.

    The async surface (:meth:`put_audio`, :meth:`get_signed_url`) wraps the
    sync boto3 calls in ``asyncio.to_thread`` and runs them under a
    tenacity retry policy + a hand-rolled circuit breaker. Terminal
    failures surface as :class:`MinIOError` with a machine-readable
    ``code`` so dashboards can dispatch on the failure mode (BIBLE §C.2).
    """

    def __init__(
        self,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        signed_url_expiry_s: int = _DEFAULT_SIGNED_URL_EXPIRY_S,
        *,
        breaker: AsyncCircuitBreaker | None = None,
        max_retry_attempts: int = _RETRY_ATTEMPTS,
    ) -> None:
        self._bucket = bucket
        self._default_expiry_s = signed_url_expiry_s
        self._max_retry_attempts = max_retry_attempts
        # SigV4 is mandatory for MinIO presigned URLs. ``region_name`` is a
        # boto3 requirement for the signing process; MinIO itself ignores
        # the region but the SDK refuses to sign without one.
        #
        # ``retries.max_attempts = 1`` disables boto's internal retry layer
        # so tenacity (and only tenacity) governs the §C.2 retry budget.
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
            config=Config(
                signature_version="s3v4",
                connect_timeout=_BOTO_CONNECT_TIMEOUT_S,
                read_timeout=_BOTO_READ_TIMEOUT_S,
                retries={"max_attempts": _BOTO_MAX_ATTEMPTS, "mode": "standard"},
            ),
        )

        # Hand-rolled breaker — see app.services._circuit_breaker. Defaults
        # match BIBLE §C.2 verbatim (5 failures / 30 s → OPEN 60 s →
        # HALF_OPEN). Tests can pass a tighter config.
        self._breaker = breaker or AsyncCircuitBreaker(
            failure_threshold=5,
            failure_window_s=30.0,
            open_duration_s=60.0,
            name="minio",
        )

    @property
    def bucket(self) -> str:
        """Configured bucket name (read-only)."""
        return self._bucket

    @property
    def breaker(self) -> AsyncCircuitBreaker:
        """Expose the breaker for ``/metrics`` and structured-log enrichment."""
        return self._breaker

    # -------------------------------------------------------------------------
    # Operational surface — async, retry-wrapped, CB-guarded.
    # -------------------------------------------------------------------------

    async def put_audio(
        self,
        key: str,
        data: bytes,
        content_type: str,
        *,
        tester_name: str,
        request_id: str,
        scenario_id: str,
    ) -> str:
        """Upload ``data`` under ``key`` and return the stored object key.

        The §C.4 forensic-trail metadata is attached to every object so an
        operator can join an audit log row to its audio recording without
        ever logging the raw ``tester_name`` (BIBLE §C.1 redaction):

          * ``tester-name-hash`` — SHA-256(tester_name) first 12 chars,
            matching the structlog redactor fingerprint.
          * ``request-id`` — the correlation ID for the turn (BIBLE §C.5).
          * ``scenario`` — the scenario ULID for the conversation (BIBLE §D).

        The caller asks for a signed URL when needed via
        :meth:`get_signed_url` — we never return a public URL here because
        the bucket is private (BIBLE §C.4).

        Retries transient transport / 5xx failures up to
        ``max_retry_attempts`` times with §C.2 expo+jitter. The circuit
        breaker is checked *before* the retry loop so an OPEN breaker
        short-circuits without burning the retry budget.

        :raises MinIOError: every terminal failure (4xx, CB open, retries
            exhausted, raw botocore surprise) surfaces with a typed code
            so dashboards can dispatch on the failure mode.
        """
        metadata = {
            "tester-name-hash": _hash_tester_name(tester_name),
            "request-id": request_id,
            "scenario": scenario_id,
        }

        async def _put_once() -> None:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                Metadata=metadata,
            )

        await self._guarded_call(
            _put_once,
            op="put_audio",
            context={
                "bucket": self._bucket,
                "key": key,
                "size_bytes": len(data),
                "content_type": content_type,
            },
        )
        return key

    async def get_signed_url(self, key: str, expires_s: int | None = None) -> str:
        """Return a time-limited GET URL for ``key`` (default TTL: 15 min, §C.4).

        ``generate_presigned_url`` is local crypto (no network round-trip)
        but we still route it through the §C.2 plumbing so a
        misconfigured signer (bad region, expired creds, …) surfaces as a
        typed :class:`MinIOError` with a recognizable code. The
        ``asyncio.timeout`` wrapper exists to guard against future async
        resolver work and pathological clock skew; in practice the call
        returns in microseconds.
        """
        ttl = expires_s if expires_s is not None else self._default_expiry_s

        async def _sign_once() -> str:
            async with asyncio.timeout(_SIGN_TIMEOUT_S):
                return cast(
                    str,
                    await asyncio.to_thread(
                        self._client.generate_presigned_url,
                        "get_object",
                        Params={"Bucket": self._bucket, "Key": key},
                        ExpiresIn=ttl,
                    ),
                )

        return cast(
            str,
            await self._guarded_call(
                _sign_once,
                op="get_signed_url",
                context={"bucket": self._bucket, "key": key, "expires_s": ttl},
            ),
        )

    def head_bucket(self) -> None:
        """Issue ``HEAD <bucket>`` — the §C.5 ``/readyz`` reachability probe.

        Raises whatever botocore raises (typically ``ClientError`` for
        404/403 or ``EndpointConnectionError`` for an unreachable MinIO).
        The caller (``app.api.health.check_minio``) wraps the call in
        ``asyncio.to_thread`` + ``asyncio.wait_for`` so synchronous
        boto3 calls are still cancellable from the async health-check
        handler — and the §C.5 1-second per-dep budget kills a hung MinIO
        well before the §C.2 10-second client read timeout could fire.
        """
        self._client.head_bucket(Bucket=self._bucket)

    # -------------------------------------------------------------------------
    # Inner machinery — breaker + retry envelope shared by put_audio + get_signed_url.
    # -------------------------------------------------------------------------

    async def _guarded_call(
        self,
        op_fn: Any,
        *,
        op: str,
        context: dict[str, Any],
    ) -> Any:
        """Run ``op_fn`` under (CB → retry → typed-error) so terminal failures
        surface as :class:`MinIOError` with a recognizable ``code``.

        ``op_fn`` is an async callable that issues one logical request; the
        retry loop calls it 1..N times. Sub-callables raise the
        botocore-native exception types; this method catches them and
        emits the BIBLE §C.2 envelope.

        ``context`` is forwarded onto the :class:`MinIOError` ``context``
        dict so the §C.2 envelope can echo it to the caller without
        forcing every call site to assemble the same fields by hand.
        """
        # Outer breaker check — short-circuit BEFORE we touch MinIO. Mirrors
        # the pattern in :mod:`app.services.sarvam_stt` so all four external
        # services dispatch ``cb_open`` the same way.
        try:
            await self._breaker.allow()
        except CircuitOpenError as exc:
            raise MinIOError(
                f"minio circuit breaker is OPEN — short-circuiting ({op})",
                code="cb_open",
                cause=exc,
                context={"breaker": self._breaker.name, "op": op, **context},
            ) from exc

        started = time.monotonic()
        try:
            result = await self._call_with_retry(op_fn)
        except botocore.exceptions.ClientError as exc:
            # Post-response service error. 5xx is exhausted-retries (the
            # predicate let them retry); 4xx is straight terminal.
            await self._breaker.record_failure()
            status = _client_error_status(exc)
            code = (
                "minio_5xx"
                if status is not None and 500 <= status < 600
                else "minio_4xx"
                if status is not None and 400 <= status < 500
                else "minio_client_error"
            )
            raise MinIOError(
                f"minio {op} client error ({status}): {exc}",
                code=code,
                cause=exc,
                context={"op": op, "status_code": status, **context},
            ) from exc
        except botocore.exceptions.BotoCoreError as exc:
            # Transport-level (network, DNS, SSL, …) exhausted retries.
            await self._breaker.record_failure()
            raise MinIOError(
                f"minio {op} transport failure: {exc}",
                code="minio_transport",
                cause=exc,
                context={"op": op, **context},
            ) from exc
        except TimeoutError as exc:
            # The signed-URL ``asyncio.timeout`` fired (or a future
            # asyncio.timeout we wrap upload in). Map onto its own code so
            # operators can distinguish "stalled signing" from generic
            # transport failure.
            await self._breaker.record_failure()
            raise MinIOError(
                f"minio {op} timed out",
                code="minio_timeout",
                cause=exc,
                context={"op": op, **context},
            ) from exc
        except RetryError as exc:
            # Defensive — tenacity exhausted attempts but the underlying
            # exception type fell outside the matrix above. Should not
            # normally hit (the predicate only retries types we unwrap),
            # but keeps the "never raises raw botocore" invariant tight.
            await self._breaker.record_failure()
            last_attempt = exc.last_attempt.exception() if exc.last_attempt else None
            cause_exc: Exception = last_attempt if isinstance(last_attempt, Exception) else exc
            raise MinIOError(
                f"minio {op} failed after retries",
                code="minio_unknown",
                cause=cause_exc,
                context={"op": op, **context},
            ) from exc

        # Success path — breaker bookkeeping + structured log.
        await self._breaker.record_success()
        _log.debug(
            "minio.op.ok",
            op=op,
            latency_ms=int((time.monotonic() - started) * 1000),
            **context,
        )
        return result

    async def _call_with_retry(self, op_fn: Any) -> Any:
        """Run ``op_fn`` under the §C.2 tenacity policy.

        ``reraise=True`` makes tenacity surface the last exception verbatim
        rather than wrapping in ``RetryError``. We catch the original
        types one level up so the envelope's ``cause`` is the upstream
        botocore exception, not a tenacity wrapper.
        """
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._max_retry_attempts),
            wait=wait_exponential_jitter(
                initial=_RETRY_INITIAL_S,
                max=_RETRY_CAP_S,
                exp_base=_RETRY_EXP_BASE,
                jitter=_RETRY_JITTER_S,
            ),
            retry=retry_if_exception(_is_retryable),
            reraise=True,
        ):
            with attempt:
                return await op_fn()
        # AsyncRetrying either returns from the ``with`` block or raises —
        # this line is unreachable. Returning explicitly keeps mypy quiet
        # without a ``# type: ignore`` escape hatch.
        raise RuntimeError("unreachable")  # pragma: no cover


# =============================================================================
# Module-level singleton — bootstrapped from the FastAPI lifespan; mirrors the
# pattern in ``app.repositories.pg`` so all boot resources live in one
# composition root.
# =============================================================================


_INSTANCE: StorageService | None = None


def bootstrap_storage(settings: Settings) -> StorageService:
    """Construct the process-wide ``StorageService`` and stash it module-level.

    Idempotent: a second call returns the existing instance untouched, so
    test fixtures that boot the app twice (or boot it and then call
    ``bootstrap_storage`` directly) don't end up with two boto3 clients
    against the same MinIO endpoint.

    boto3 client construction does not perform network I/O (it builds the
    signing context lazily), so we deliberately do not wrap this call with a
    health probe — the first real probe is ``/readyz`` (BIBLE §C.5).
    """
    global _INSTANCE
    if _INSTANCE is not None:
        return _INSTANCE

    _INSTANCE = StorageService(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key.get_secret_value(),
        secret_key=settings.minio_secret_key.get_secret_value(),
        bucket=settings.minio_bucket,
        signed_url_expiry_s=settings.signed_url_expiry_s,
    )
    return _INSTANCE


def get_storage() -> StorageService:
    """Return the singleton ``StorageService``; raise if bootstrap never ran.

    Mirrors ``app.repositories.pg.get_pool`` — a missing bootstrap means the
    FastAPI lifespan didn't fire (programmer error, not a runtime condition),
    so we raise a typed ``MinIOError`` rather than None-fall-through into
    AttributeError noise downstream.
    """
    if _INSTANCE is None:
        raise MinIOError(
            "storage service is not bootstrapped — call bootstrap_storage() "
            "from the FastAPI lifespan before serving requests",
            code="storage_not_initialised",
        )
    return _INSTANCE


def shutdown_storage() -> None:
    """Clear the singleton slot. Safe to call when no storage was bootstrapped.

    boto3 clients have no explicit close — they hold a ``urllib3`` connection
    pool that is GC'd alongside the client object. Clearing the module slot
    is enough to let the GC reclaim it.
    """
    global _INSTANCE
    _INSTANCE = None
