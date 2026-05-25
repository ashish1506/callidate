"""Unit tests for ``POST /api/v1/admin/storage/signed-urls`` (PROMPTS 6.3).

The route is a thin facade over :meth:`StorageService.get_signed_url`;
the suite uses an in-memory ``StorageService`` fake so we exercise the
key-deduplication + empty-key filtering invariants without booting MinIO.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.v1.admin.storage import _get_storage
from app.http_app import create_app


class _FakeStorage:
    """Returns a deterministic URL per key — ``signed://<key>``.

    The real ``StorageService`` uses boto3 to mint a presigned URL; the
    output shape is opaque to the BFF (just a string the browser fetches),
    so a sentinel format is enough to assert on.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_signed_url(self, key: str, expires_s: int | None = None) -> str:
        self.calls.append(key)
        return f"signed://{key}?ttl={expires_s or 'default'}"


@pytest.fixture
def fake_storage(valid_env: None) -> _FakeStorage:
    return _FakeStorage()


@pytest.fixture
def client(fake_storage: _FakeStorage) -> TestClient:
    app = create_app(with_db=False)
    app.dependency_overrides[_get_storage] = lambda: fake_storage
    return TestClient(app)


def test_signed_urls_happy_path(
    client: TestClient,
    fake_storage: _FakeStorage,
) -> None:
    response = client.post(
        "/api/v1/admin/storage/signed-urls",
        json={"keys": ["audio/u.wav", "audio/a.wav"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["urls"]["audio/u.wav"].startswith("signed://audio/u.wav")
    assert body["urls"]["audio/a.wav"].startswith("signed://audio/a.wav")
    assert fake_storage.calls == ["audio/u.wav", "audio/a.wav"]


def test_signed_urls_drops_empty_and_whitespace_keys(
    client: TestClient,
    fake_storage: _FakeStorage,
) -> None:
    response = client.post(
        "/api/v1/admin/storage/signed-urls",
        json={"keys": ["audio/u.wav", "", "   ", "audio/a.wav"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body["urls"].keys()) == {"audio/u.wav", "audio/a.wav"}
    # The signer is only invoked for the two real keys.
    assert fake_storage.calls == ["audio/u.wav", "audio/a.wav"]


def test_signed_urls_deduplicates(
    client: TestClient,
    fake_storage: _FakeStorage,
) -> None:
    response = client.post(
        "/api/v1/admin/storage/signed-urls",
        json={"keys": ["audio/u.wav", "audio/u.wav"]},
    )
    assert response.status_code == 200
    # One signing call even though the key appeared twice.
    assert len(fake_storage.calls) == 1


def test_signed_urls_rejects_extra_keys(client: TestClient) -> None:
    response = client.post(
        "/api/v1/admin/storage/signed-urls",
        json={"keys": ["audio/u.wav"], "ttl": 3600},
    )
    assert response.status_code == 422


def test_signed_urls_rejects_oversized_batch(client: TestClient) -> None:
    response = client.post(
        "/api/v1/admin/storage/signed-urls",
        json={"keys": [f"k{i}" for i in range(201)]},
    )
    assert response.status_code == 422
