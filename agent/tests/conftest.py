"""Shared test fixtures for the agent suite.

Two utilities live here today:

  * ``REQUIRED_SECRETS`` — the six ``SecretStr`` env vars the agent's
    config layer marks as required (BIBLE §C.3). Mirrors the same constant
    in ``tests/unit/test_config.py`` so tests that need a valid
    ``get_settings()`` don't have to redeclare it.
  * ``valid_env`` — an opt-in fixture that populates those secrets and
    clears the ``get_settings`` LRU cache so ``app.http_app.create_app``
    can resolve a real ``Settings`` instance. Not autouse — tests that
    intentionally probe missing-key behaviour (``test_config.py``) need to
    keep their hermetic-scrub fixture in charge.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.config import get_settings

REQUIRED_SECRETS: dict[str, str] = {
    "SARVAM_API_KEY": "sk_test_sarvam_aaaaaaaaaaaaaaaa",
    "LIVEKIT_API_KEY": "lk_devkey_abc123",
    "LIVEKIT_API_SECRET": "lk_devsecret_xyz789",
    "DATABASE_URL": "postgresql+asyncpg://callidate:p@db:5432/callidate",
    "MINIO_ACCESS_KEY": "minio-access-key",
    "MINIO_SECRET_KEY": "minio-secret-key",
}


@pytest.fixture
def valid_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Populate required secrets + clear the settings cache for the test."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
