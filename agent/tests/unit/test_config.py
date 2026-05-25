"""Unit tests for ``agent/app/config.py`` (BIBLE §C.3, ADR-0001).

Four concerns, mapped onto the Stage 2.2 DoD:

  * **Required keys are required.** Missing ``SARVAM_API_KEY`` (and the other
    five SecretStr fields) emits a ``config.invalid`` JSON line and exits
    ``78`` — both via the bare ``get_settings()`` factory and via the
    ``app.main.main()`` entry-point.
  * **Every field resolves.** All 29 keys land either from process env or
    from the per-field default; the values match BIBLE §C.3 verbatim.
  * **Process env wins.** ``CALLIDATE_ENV=staging`` propagates over the
    committed-default ``dev``.
  * **Secret hygiene.** Each ``SecretStr`` field stringifies to
    ``'**********'`` and the value never appears in ``repr(settings)`` —
    that is what makes BIBLE §C.1's redaction rule a property of the type
    rather than a manual log filter.

Tests run with ``cwd = agent/`` (the pytest rootdir). No ``.env`` file lives
there, so pydantic-settings' ``env_file`` resolves to a non-existent path
and is silently skipped — process env is the only source. The autouse
``_isolate_settings`` fixture scrubs every Callidate env key before each
test so a developer's ambient shell exports cannot tilt a run.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from pydantic import SecretStr

from app.config import Settings, get_settings

# -----------------------------------------------------------------------------
# Six required SecretStr fields — Sarvam / LiveKit / DB / MinIO credentials.
# Values are obviously-fake but realistic-shaped so the same fixtures double
# as smoke data for the rest of the suite when it grows in stage 2.5.
# -----------------------------------------------------------------------------
REQUIRED_SECRETS: dict[str, str] = {
    "SARVAM_API_KEY": "sk_test_sarvam_aaaaaaaaaaaaaaaa",
    "LIVEKIT_API_KEY": "lk_devkey_abc123",
    "LIVEKIT_API_SECRET": "lk_devsecret_xyz789",
    "DATABASE_URL": "postgresql+asyncpg://callidate:p@db:5432/callidate",
    "MINIO_ACCESS_KEY": "minio-access-key",
    "MINIO_SECRET_KEY": "minio-secret-key",
}

# Every env var the agent reads (BIBLE §C.3). Used by ``_isolate_settings``
# to scrub state so each test starts from a known-zero baseline regardless
# of the developer's ambient .env files.
ALL_ENV_KEYS: tuple[str, ...] = (
    "CALLIDATE_ENV",
    *REQUIRED_SECRETS,
    "SARVAM_STT_MODEL",
    "SARVAM_STT_MODE",
    "SARVAM_TTS_MODEL",
    "SARVAM_LANGUAGE_CODE",
    "OLLAMA_BASE_URL",
    "OLLAMA_MODEL",
    "OLLAMA_TEMPERATURE",
    "OLLAMA_TOP_P",
    "OLLAMA_KEEP_ALIVE",
    "LIVEKIT_URL",
    "DB_POOL_MIN",
    "DB_POOL_MAX",
    "MINIO_ENDPOINT",
    "MINIO_BUCKET",
    "SIGNED_URL_EXPIRY_S",
    "VAD_MIN_SILENCE_MS",
    "VAD_THRESHOLD",
    "STT_TIMEOUT_MS",
    "LLM_FIRST_TOKEN_TIMEOUT_MS",
    "LLM_TOTAL_TIMEOUT_MS",
    "TTS_TIMEOUT_MS",
    "TOTAL_TURN_BUDGET_MS",
    "LOG_LEVEL",
    "ADMIN_PORT",
    # LATENCY_BUDGET.md §P0 — OpenTelemetry toggle + endpoint.
    "OTEL_ENABLED",
    "OTEL_ENDPOINT",
    "OTEL_SERVICE_NAME",
    "OTEL_SAMPLE_RATIO",
)


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Scrub every Callidate env var + clear the ``get_settings`` LRU cache.

    Without this, a developer who has Callidate keys exported in their shell
    would silently satisfy required fields and the missing-key tests would
    pass for the wrong reason.
    """
    for key in ALL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _populate_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set every required SecretStr so ``Settings()`` validates."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)


# -----------------------------------------------------------------------------
# Missing required → exit 78 (the DoD trigger)
# -----------------------------------------------------------------------------


def test_missing_sarvam_api_key_exits_78(monkeypatch: pytest.MonkeyPatch) -> None:
    """DoD: every other required key set, SARVAM_API_KEY absent → exit 78."""
    for key, value in REQUIRED_SECRETS.items():
        if key == "SARVAM_API_KEY":
            continue
        monkeypatch.setenv(key, value)

    with pytest.raises(SystemExit) as exc_info:
        get_settings()

    assert exc_info.value.code == 78


def test_main_entry_point_inherits_exit_78_contract() -> None:
    """``app.main.main()`` calls ``get_settings()`` first → same exit code."""
    from app.main import main as agent_main

    with pytest.raises(SystemExit) as exc_info:
        agent_main()

    assert exc_info.value.code == 78


def test_config_invalid_line_emitted_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``config.invalid`` JSON lands on stderr before ``sys.exit(78)``.

    Stage 2.3 replaces this stderr write with structlog; this test pins the
    event name + level so the eventual swap is a one-line change.
    """
    with pytest.raises(SystemExit):
        get_settings()

    err = capsys.readouterr().err
    payload = json.loads(err.strip().splitlines()[-1])

    assert payload["event"] == "config.invalid"
    assert payload["level"] == "error"

    missing_fields = {tuple(e["loc"]) for e in payload["errors"]}
    expected_missing = {(key.lower(),) for key in REQUIRED_SECRETS}
    assert missing_fields == expected_missing


# -----------------------------------------------------------------------------
# Valid env → all 29 fields populated
# -----------------------------------------------------------------------------


def test_settings_populates_all_fields_with_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six required secrets in env → all 29 fields land on documented values."""
    _populate_required(monkeypatch)

    settings = Settings(_env_file=None)

    # Profile selector
    assert settings.callidate_env == "dev"

    # Sarvam
    assert settings.sarvam_api_key.get_secret_value() == REQUIRED_SECRETS["SARVAM_API_KEY"]
    assert settings.sarvam_stt_model == "saaras:v3"
    assert settings.sarvam_stt_mode == "codemix"
    assert settings.sarvam_tts_model == "bulbul:v3"
    assert settings.sarvam_language_code == "hi-IN"

    # Ollama
    assert settings.ollama_base_url == "http://host.docker.internal:11434"
    assert settings.ollama_model == "gemma4:e4b"
    assert settings.ollama_temperature == pytest.approx(0.6)
    assert settings.ollama_top_p == pytest.approx(0.9)
    assert settings.ollama_keep_alive == "10m"

    # LiveKit
    assert settings.livekit_url == "ws://livekit:7880"
    assert settings.livekit_api_key.get_secret_value() == REQUIRED_SECRETS["LIVEKIT_API_KEY"]
    assert settings.livekit_api_secret.get_secret_value() == REQUIRED_SECRETS["LIVEKIT_API_SECRET"]

    # Postgres
    assert settings.database_url.get_secret_value() == REQUIRED_SECRETS["DATABASE_URL"]
    assert settings.db_pool_min == 2
    assert settings.db_pool_max == 10

    # MinIO
    assert settings.minio_endpoint == "http://minio:9000"
    assert settings.minio_access_key.get_secret_value() == REQUIRED_SECRETS["MINIO_ACCESS_KEY"]
    assert settings.minio_secret_key.get_secret_value() == REQUIRED_SECRETS["MINIO_SECRET_KEY"]
    assert settings.minio_bucket == "hr-voice-recordings"
    assert settings.signed_url_expiry_s == 900

    # Silero VAD (BIBLE §B.1) — surfaced in ms; main.py divides by 1000 before
    # handing the value to silero.VAD.load (which takes seconds).
    assert settings.vad_min_silence_ms == 500
    assert settings.vad_threshold == pytest.approx(0.5)

    # Latency budgets (BIBLE §C.2)
    assert settings.stt_timeout_ms == 8000
    assert settings.llm_first_token_timeout_ms == 8000
    assert settings.llm_total_timeout_ms == 15000
    assert settings.tts_timeout_ms == 6000
    assert settings.total_turn_budget_ms == 1800

    # LATENCY_BUDGET.md §P0 — OTel defaults: off, in-network Tempo, full
    # sampling. The toggle stays false so unit tests + the prod boot path
    # never accidentally ship spans to a misconfigured collector.
    assert settings.otel_enabled is False
    assert settings.otel_endpoint == "http://tempo:4318"
    assert settings.otel_service_name == "callidate-agent"
    assert settings.otel_sample_ratio == pytest.approx(1.0)

    # Misc
    assert settings.log_level == "INFO"
    assert settings.admin_port == 8080


def test_process_env_overrides_callidate_env_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0001 load order: process env (layer 1) beats the default ``dev``."""
    _populate_required(monkeypatch)
    monkeypatch.setenv("CALLIDATE_ENV", "staging")

    settings = Settings(_env_file=None)

    assert settings.callidate_env == "staging"


# -----------------------------------------------------------------------------
# Secret hygiene — str()/repr() never leak credentials
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field_name",
    [
        "sarvam_api_key",
        "livekit_api_key",
        "livekit_api_secret",
        "database_url",
        "minio_access_key",
        "minio_secret_key",
    ],
)
def test_secret_str_field_stringifies_to_asterisks(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
) -> None:
    """Each of the six SecretStr fields prints as ``'**********'`` (BIBLE §C.1)."""
    _populate_required(monkeypatch)

    settings = Settings(_env_file=None)
    value = getattr(settings, field_name)

    assert isinstance(value, SecretStr)
    assert str(value) == "**********"


def test_settings_repr_does_not_leak_any_secret_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full ``repr(settings)`` dump cannot leak credentials either."""
    _populate_required(monkeypatch)

    settings = Settings(_env_file=None)
    rendered = repr(settings)

    for raw_secret in REQUIRED_SECRETS.values():
        assert raw_secret not in rendered, f"secret leaked into repr(): {raw_secret!r}"
