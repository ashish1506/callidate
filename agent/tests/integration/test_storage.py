"""StorageService roundtrip + forensic-metadata + expiry contract (BIBLE §C.4, §H.4).

Hermetic test: spins up a fresh ``minio:edge`` container per module (BIBLE
§C.7 names that exact image), creates the same bucket the compose
``minio-init`` job creates, then exercises the full §C.2 surface end-to-end:

  * Roundtrip — ``put_audio`` PCM bytes, fetch via short-lived signed URL,
    compare bytes (DoD §3.4).
  * Forensic metadata — the §C.4 trio (``tester-name-hash`` / ``request-id``
    / ``scenario``) round-trips on ``head_object``.
  * Signed-URL expiry — ``X-Amz-Expires`` is in the query string and an
    expired URL returns 403 (DoD §3.4).
  * Private bucket — anonymous GET on a nonexistent object is denied (BIBLE
    §C.4 — the bucket policy must short-circuit BEFORE the object lookup,
    so missing keys still surface as access-denied).
  * Terminal 4xx mapping — uploading against a bucket that doesn't exist
    raises :class:`MinIOError` with ``code == "minio_4xx"`` (BIBLE §C.2).

The signed URL is fetched over plain HTTP and the bytes are compared
against the payload — that proves both halves of the contract in one shot.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator

import boto3
import pytest
from testcontainers.minio import MinioContainer

from app.errors import MinIOError
from app.services.storage import StorageService

# Mirror infra/compose/docker-compose.yml (MINIO_BUCKET default) so the test
# behaves identically whether driven against the container or the dev stack.
_BUCKET = "hr-voice-recordings"
_IMAGE = "minio/minio:edge"


@pytest.fixture(scope="module")
def minio_endpoint() -> Iterator[dict[str, str]]:
    """Spin up MinIO + create the bucket the agent expects to find."""
    with MinioContainer(image=_IMAGE) as minio:
        cfg = minio.get_config()
        endpoint = f"http://{cfg['endpoint']}"
        access_key = cfg["access_key"]
        secret_key = cfg["secret_key"]

        # Bucket creation is the compose `minio-init` job's responsibility in
        # the real stack; the test mimics that contract so StorageService can
        # assume the bucket exists.
        admin = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
        )
        admin.create_bucket(Bucket=_BUCKET)

        yield {
            "endpoint": endpoint,
            "access_key": access_key,
            "secret_key": secret_key,
        }


@pytest.fixture
def storage(minio_endpoint: dict[str, str]) -> StorageService:
    """A fresh :class:`StorageService` per test — keeps CB / retry state hermetic."""
    return StorageService(
        endpoint=minio_endpoint["endpoint"],
        access_key=minio_endpoint["access_key"],
        secret_key=minio_endpoint["secret_key"],
        bucket=_BUCKET,
    )


@pytest.fixture
def admin_client(minio_endpoint: dict[str, str]) -> boto3.client:
    """Out-of-band boto3 client for ``head_object`` style metadata assertions.

    Using the same credentials as :class:`StorageService` would pollute its
    state; constructing a separate client keeps the assertions a black-box
    probe against the live MinIO rather than a re-read of our own buffer.
    """
    return boto3.client(
        "s3",
        endpoint_url=minio_endpoint["endpoint"],
        aws_access_key_id=minio_endpoint["access_key"],
        aws_secret_access_key=minio_endpoint["secret_key"],
        region_name="us-east-1",
    )


# =============================================================================
# Roundtrip + forensic metadata.
# =============================================================================


async def test_put_audio_then_fetch_via_signed_url(
    storage: StorageService,
    minio_endpoint: dict[str, str],
) -> None:
    """1 KB PCM upload → signed URL → HTTP GET → bytes match (DoD §3.4)."""
    key = "smoke/1kib.pcm"
    # 1 KiB of synthetic int16 mono PCM — alternating sample values so a
    # truncation bug downstream would show up as a length mismatch *and* a
    # byte mismatch instead of silently passing on a buffer of zeros.
    payload = bytes(range(256)) * 4  # 1024 bytes
    assert len(payload) == 1024

    stored_key = await storage.put_audio(
        key,
        payload,
        content_type="audio/pcm",
        tester_name="Priya Sharma",
        request_id="req-1234567890abcdef",
        scenario_id="scn_demo_01",
    )
    assert stored_key == key

    url = await storage.get_signed_url(key)
    assert url.startswith(minio_endpoint["endpoint"])
    # SigV4 — see StorageService.__init__ for the signing config.
    assert "X-Amz-Signature=" in url

    with urllib.request.urlopen(url) as resp:
        fetched = resp.read()

    assert len(fetched) == 1024
    assert fetched == payload


async def test_put_audio_attaches_forensic_metadata(
    storage: StorageService,
    admin_client: boto3.client,
) -> None:
    """The §C.4 trio rides on every upload as S3 user metadata."""
    key = "forensic/metadata.pcm"
    payload = b"\x00\x01" * 32  # 64 bytes — content is irrelevant to this assertion

    await storage.put_audio(
        key,
        payload,
        content_type="audio/pcm",
        tester_name="Asha Verma",
        request_id="req-aaaabbbbccccdddd",
        scenario_id="scn_demo_42",
    )

    head = admin_client.head_object(Bucket=_BUCKET, Key=key)
    metadata = head["Metadata"]
    # boto3 lower-cases the user-metadata keys it returns on GET/HEAD because
    # S3 stores them as ``x-amz-meta-<key>`` headers; we wrote them with the
    # kebab-case keys the §C.4 spec calls out.
    assert metadata["tester-name-hash"] == "f3a1ffc98b5a"  # sha256("Asha Verma")[:12]
    assert metadata["request-id"] == "req-aaaabbbbccccdddd"
    assert metadata["scenario"] == "scn_demo_42"


# =============================================================================
# Signed-URL expiry contract.
# =============================================================================


async def test_signed_url_carries_expiry_in_query_params(
    storage: StorageService,
) -> None:
    """SigV4 puts ``X-Amz-Expires`` in the query string; assert it matches the TTL."""
    key = "expiry/with-ttl.pcm"
    await storage.put_audio(
        key,
        b"\x00" * 16,
        content_type="audio/pcm",
        tester_name="Tester",
        request_id="req-0000",
        scenario_id="scn_0",
    )

    url = await storage.get_signed_url(key, expires_s=42)
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert query["X-Amz-Expires"] == ["42"]
    # Sanity — the rest of the SigV4 envelope is also present.
    assert "X-Amz-Signature" in query
    assert "X-Amz-Date" in query


async def test_expired_signed_url_returns_403(
    storage: StorageService,
) -> None:
    """A signed URL past its ``X-Amz-Expires`` window returns 403 (DoD §3.4).

    SigV4 enforces ``X-Amz-Expires`` server-side; MinIO mirrors AWS S3's
    behaviour and returns 403 (not 401 or 410) once the timestamp window
    elapses. We pick a 1-second TTL (the SigV4 minimum) and sleep two
    seconds to land squarely past the cutoff without making the test
    flake under CI load.
    """
    key = "expiry/should-expire.pcm"
    await storage.put_audio(
        key,
        b"\x00" * 16,
        content_type="audio/pcm",
        tester_name="Tester",
        request_id="req-0001",
        scenario_id="scn_0",
    )

    url = await storage.get_signed_url(key, expires_s=1)
    time.sleep(2)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(url)
    assert exc_info.value.code == 403


# =============================================================================
# Private bucket — preserved from Stage 1.3 so the §C.4 invariant stays asserted.
# =============================================================================


def test_anonymous_get_on_nonexistent_object_is_denied(
    minio_endpoint: dict[str, str],
) -> None:
    """Bucket is private — unauthenticated GET returns 403, not 404.

    Mirrors the DoD curl check (BIBLE §C.4): the default deny-all policy
    must short-circuit the request before the object lookup happens, so
    nonexistent keys still surface as access-denied.
    """
    url = f"{minio_endpoint['endpoint']}/{_BUCKET}/nonexistent"
    request = urllib.request.Request(url, method="GET")
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(request)
    assert exc_info.value.code == 403


# =============================================================================
# Terminal-error mapping — 4xx → MinIOError(code="minio_4xx"). The retry
# predicate must NOT have retried; the BIBLE §C.2 envelope must carry a
# recognizable code so dashboards can dispatch on the failure mode.
# =============================================================================


async def test_put_audio_to_missing_bucket_raises_minio_4xx(
    minio_endpoint: dict[str, str],
) -> None:
    """A 4xx from MinIO (``NoSuchBucket``) surfaces as ``MinIOError(code="minio_4xx")``."""
    misconfigured = StorageService(
        endpoint=minio_endpoint["endpoint"],
        access_key=minio_endpoint["access_key"],
        secret_key=minio_endpoint["secret_key"],
        bucket="this-bucket-does-not-exist",
    )

    with pytest.raises(MinIOError) as exc_info:
        await misconfigured.put_audio(
            "any/key.pcm",
            b"\x00" * 4,
            content_type="audio/pcm",
            tester_name="Tester",
            request_id="req-4xx",
            scenario_id="scn_4xx",
        )

    assert exc_info.value.code == "minio_4xx"
    assert exc_info.value.context["op"] == "put_audio"
    assert exc_info.value.context["status_code"] == 404
