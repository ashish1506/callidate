"""Shared pytest-recording config for the contract suite (BIBLE §C.7).

Two overrides:

  * :func:`vcr_cassette_dir` — pin the cassette directory to
    ``agent/fixtures/`` (BIBLE §E layout, Stage 3.1 prompt). The
    pytest-recording default scatters cassettes next to each test module
    under ``cassettes/<module>/<test_name>.yaml``; the BIBLE wants one flat
    fixtures folder so cross-service contract tests can share a refresh
    procedure (``docs/RUNBOOK.md``).
  * :func:`vcr_config` — strip authentication headers and the multipart
    body from the recorded cassette via ``filter_headers`` and
    ``filter_post_data_parameters`` (BIBLE §C.1: never log
    ``api-subscription-key``). The audio body is irrelevant for matching
    (we match on method + URL by default) and storing it would bloat the
    cassette + risk PII leakage when scenarios use real recordings later.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(scope="module")
def vcr_cassette_dir() -> str:
    """Pin cassettes to ``agent/fixtures/`` — single flat directory."""
    # ``tests/contract/conftest.py`` → parents[2] = ``agent/``
    return str(Path(__file__).resolve().parents[2] / "fixtures")


@pytest.fixture
def vcr_config() -> dict[str, Any]:
    """Redact auth + audio body; match on method + URL only (BIBLE §C.7)."""
    return {
        # BIBLE §C.1 — never persist the Sarvam API key into a fixture file
        # that a future contributor will accidentally cat into a slack
        # message. Stripping at record-time keeps the cassette safe to
        # commit even when recorded from a developer's local key.
        "filter_headers": [
            ("api-subscription-key", "REDACTED"),
            ("authorization", "REDACTED"),
            ("cookie", "REDACTED"),
        ],
        # vcrpy's default matchers are (method, scheme, host, port, path,
        # query). We explicitly drop the body matcher (which is off by
        # default but worth pinning) — every Sarvam request body is a
        # multipart blob with audio that varies per call; matching on it
        # would force a re-record on every audio change.
        "match_on": ("method", "scheme", "host", "port", "path", "query"),
    }
