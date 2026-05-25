"""Unit tests for ``agent/app/logging_setup.py`` (BIBLE §C.1).

Two layers:

  * **Pure-function tests** exercise each processor in isolation — the
    smallest unit of behavior we ship. They prove that the §C.1 redaction
    set, the ``tester_name`` hash, the truncation threshold, and the static
    ``service``/``env`` stamp each enforce the contract independently of the
    rest of the structlog pipeline.
  * **End-to-end tests** drive ``configure_logging`` and assert on the JSON
    captured from stdout. They pin the boot-line shape so a later refactor
    that drops a §C.1 mandatory field is loud.

The ``_reset_logging`` fixture restores both structlog state and the stdlib
root logger between tests; without it, the cached ``BoundLogger`` and the
stdlib handler from one test would bleed into the next and capsys would
silently lose output.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from app.logging_setup import (
    configure_logging,
    inject_static_fields,
    redact_processor,
    truncate_long_strings,
)


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """Restore structlog + stdlib root-logger state between tests.

    structlog caches the bound logger after first use; stdlib's root logger
    keeps any handler we install. Resetting both sides keeps tests
    deterministic regardless of import order.
    """
    structlog.reset_defaults()
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    try:
        yield
    finally:
        structlog.reset_defaults()
        root.handlers = saved_handlers
        root.level = saved_level


# -----------------------------------------------------------------------------
# redact_processor — drop sensitive keys (one rule per parametrize entry).
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "Authorization",
        "api-subscription-key",
        "Cookie",
        "Set-Cookie",
        "password",
        "note",
        "corrected_text",
    ],
)
def test_redact_drops_sensitive_key(key: str) -> None:
    """Each of the seven §C.1 drop keys vanishes from the event_dict."""
    event_dict = {"event": "test", key: "secret_value_xyz"}
    result = redact_processor(None, "info", event_dict)
    assert key not in result
    # Sanity-check the value didn't sneak through under a sibling key.
    assert "secret_value_xyz" not in json.dumps(result)


@pytest.mark.parametrize("variant", ["authorization", "AUTHORIZATION", "Authorization"])
def test_redact_is_case_insensitive(variant: str) -> None:
    """HTTP middleware emits any case — redaction catches all variants."""
    event_dict = {"event": "test", variant: "Bearer xyz"}
    result = redact_processor(None, "info", event_dict)
    assert variant not in result


def test_redact_preserves_non_sensitive_keys() -> None:
    """Only listed keys are dropped; neighbouring fields survive intact."""
    event_dict = {
        "event": "test",
        "Authorization": "Bearer xyz",
        "request_id": "req_abc",
        "user_agent": "curl/8",
    }
    result = redact_processor(None, "info", event_dict)
    assert result == {
        "event": "test",
        "request_id": "req_abc",
        "user_agent": "curl/8",
    }


# -----------------------------------------------------------------------------
# redact_processor — hash tester_name
# -----------------------------------------------------------------------------


def test_redact_hashes_tester_name_to_12_hex_chars() -> None:
    """``tester_name="Alice"`` → first 12 hex chars of SHA-256 (BIBLE §C.1)."""
    expected = hashlib.sha256(b"Alice").hexdigest()[:12]

    result = redact_processor(None, "info", {"tester_name": "Alice"})

    assert result["tester_name"] == expected
    assert len(result["tester_name"]) == 12
    int(result["tester_name"], 16)  # parses as hex — would raise otherwise.


def test_redact_hashes_tester_name_deterministically() -> None:
    """Same input → same hash (session correlation survives redaction)."""
    a = redact_processor(None, "info", {"tester_name": "Alice"})
    b = redact_processor(None, "info", {"tester_name": "Alice"})
    assert a["tester_name"] == b["tester_name"]


def test_redact_does_not_hash_non_string_tester_name() -> None:
    """Non-string ``tester_name`` (None, int, …) passes through unchanged.

    Defensive guard — upstream code may bind a sentinel before resolving
    the actual identity; the hash only kicks in once a string is in hand.
    """
    result = redact_processor(None, "info", {"tester_name": None})
    assert result["tester_name"] is None


# -----------------------------------------------------------------------------
# truncate_long_strings
# -----------------------------------------------------------------------------


def test_truncate_replaces_value_over_512_chars() -> None:
    """1000-char string → ends in ``<truncated:len=1000>`` per BIBLE §C.1."""
    long_value = "x" * 1000
    result = truncate_long_strings(None, "info", {"message": long_value})

    truncated = result["message"]
    assert isinstance(truncated, str)
    assert truncated.endswith("<truncated:len=1000>")
    assert long_value not in truncated


def test_truncate_leaves_512_char_value_untouched() -> None:
    """Exactly 512 chars is the boundary — passes through unchanged."""
    value = "x" * 512
    result = truncate_long_strings(None, "info", {"message": value})
    assert result["message"] == value


def test_truncate_skips_non_string_values() -> None:
    """Numbers, lists, dicts pass through — only strings have a length cap."""
    payload = {"count": 99999, "values": list(range(1000))}
    result = truncate_long_strings(None, "info", payload)
    assert result["count"] == 99999
    assert result["values"] == list(range(1000))


# -----------------------------------------------------------------------------
# inject_static_fields
# -----------------------------------------------------------------------------


def test_inject_static_fields_adds_service_and_env() -> None:
    """The factory closes over (service, env) and stamps every line."""
    processor = inject_static_fields(service="agent", env="dev")

    result = processor(None, "info", {"event": "boot"})

    assert result["service"] == "agent"
    assert result["env"] == "dev"
    assert result["event"] == "boot"


# -----------------------------------------------------------------------------
# configure_logging — end-to-end pipeline checks.
#
# capsys captures stdout. Our stdlib handler reads sys.stdout at install time,
# which happens inside the test — so the capsys-patched stream is what
# receives the rendered JSON.
# -----------------------------------------------------------------------------


def _last_log_line(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """Parse the most recent JSON line captured from stdout."""
    out = capsys.readouterr().out.strip()
    assert out, "no log output captured"
    return json.loads(out.splitlines()[-1])  # type: ignore[no-any-return]


def test_boot_log_line_is_json_with_mandatory_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """DoD: first boot line is JSON with the §C.1 mandatory fields + ``agent.boot``."""
    configure_logging(level="INFO", env="dev", service="agent")
    structlog.get_logger("app.main").info("agent.boot", version="0.1.0")

    payload = _last_log_line(capsys)

    assert payload["event"] == "agent.boot"
    assert payload["level"] == "info"
    assert payload["service"] == "agent"
    assert payload["env"] == "dev"
    assert payload["logger"] == "app.main"
    # ISO-8601 UTC timestamp — ``Z`` suffix or explicit ``+00:00`` offset.
    ts = payload["ts"]
    assert isinstance(ts, str)
    assert ts.endswith("Z") or "+00:00" in ts


def test_boot_log_line_redacts_secrets_end_to_end(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Configured pipeline drops ``api-subscription-key`` at the wire layer."""
    configure_logging(level="INFO", env="dev", service="agent")
    structlog.get_logger("sarvam").info(
        "sarvam.request",
        **{"api-subscription-key": "real_key_should_not_appear"},
    )

    out = capsys.readouterr().out.strip()
    payload = json.loads(out.splitlines()[-1])

    assert "api-subscription-key" not in payload
    assert "real_key_should_not_appear" not in out


def test_boot_log_line_truncates_long_strings_end_to_end(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """1000-char field gets the §C.1 truncation marker in the wire output."""
    configure_logging(level="INFO", env="dev", service="agent")
    long_value = "y" * 1000
    structlog.get_logger("sarvam").info("sarvam.request", message=long_value)

    payload = _last_log_line(capsys)

    assert isinstance(payload["message"], str)
    assert payload["message"].endswith("<truncated:len=1000>")


def test_boot_log_line_hashes_tester_name_end_to_end(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``tester_name`` in a real log call survives as the 12-char hash."""
    configure_logging(level="INFO", env="dev", service="agent")
    structlog.get_logger("admin").info("admin.view", tester_name="Alice")

    payload = _last_log_line(capsys)

    assert payload["tester_name"] == hashlib.sha256(b"Alice").hexdigest()[:12]
    assert "Alice" not in capsys.readouterr().out
