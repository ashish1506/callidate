"""Pydantic-settings configuration for the Callidate agent.

Loads from a single committed `.env` at the repo root. SecretStr fields
resolve to ``'**********'`` under ``str()`` / ``repr()``; callers fetch the
raw value via ``.get_secret_value()`` at the boundary that needs it.

Missing required keys emit a ``config.invalid`` JSON line on stderr and exit
``78`` (``EX_CONFIG`` from sysexits.h).
"""

from __future__ import annotations

import json
import sys
from functools import lru_cache

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

_EX_CONFIG = 78


class Settings(BaseSettings):
    """Typed view of every env var the agent reads."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    callidate_env: str = "dev"

    # ---- Sarvam (STT + TTS) -------------------------------------------------
    sarvam_api_key: SecretStr
    sarvam_stt_model: str = "saaras:v3"
    sarvam_stt_mode: str = "codemix"
    sarvam_tts_model: str = "bulbul:v3"
    sarvam_language_code: str = "hi-IN"

    # ---- Sarvam cost-estimate knobs (BIBLE §D.4 — turns.sarvam_*_cost_inr) --
    # Defaults are the public sarvam.ai rate card as of 2026-05-25; verify on
    # the dashboard usage tab before relying. Floats here, widened to Decimal
    # inside :mod:`app.services.sarvam_cost` so the persisted INR value
    # round-trips losslessly into the ``NUMERIC(10,4)`` column.
    sarvam_stt_rate_inr_per_min: float = 0.50
    sarvam_tts_rate_inr_per_1k_chars: float = 1.00

    # ---- Ollama LLM ---------------------------------------------------------
    ollama_base_url: str = "http://host.docker.internal:11434"
    ollama_model: str = "gemma4:e4b"
    ollama_temperature: float = 0.6
    ollama_top_p: float = 0.9
    ollama_keep_alive: str = "10m"

    # ---- LiveKit ------------------------------------------------------------
    livekit_url: str = "ws://livekit:7880"
    livekit_api_key: SecretStr
    livekit_api_secret: SecretStr

    # ---- Postgres -----------------------------------------------------------
    database_url: SecretStr
    db_pool_min: int = 2
    db_pool_max: int = 10

    # ---- MinIO --------------------------------------------------------------
    minio_endpoint: str = "http://minio:9000"
    minio_access_key: SecretStr
    minio_secret_key: SecretStr
    minio_bucket: str = "hr-voice-recordings"
    signed_url_expiry_s: int = 900

    # ---- Silero VAD (BIBLE §B.1) --------------------------------------------
    # Surfaced in ms (matching the §C.2 ``*_timeout_ms`` knobs) even though
    # the silero plugin takes seconds — ``main.py`` divides by 1000 at the
    # call site so the env-var shape stays consistent for ops dashboards.
    vad_min_silence_ms: int = 500
    vad_threshold: float = 0.5

    # ---- Latency budgets (ms; BIBLE §C.2) -----------------------------------
    stt_timeout_ms: int = 8000
    llm_first_token_timeout_ms: int = 8000
    llm_total_timeout_ms: int = 15000
    tts_timeout_ms: int = 6000
    total_turn_budget_ms: int = 1800

    # ---- Dead-letter (BIBLE §C.2, §H.3) -------------------------------------
    # JSONL fallback file path + periodic reconcile interval. Defaults match
    # PROMPTS §4.6: write under ``/var/log/callidate/`` (Docker volume mount
    # in compose) and try to migrate JSONL → ``failed_turns`` every 60 s once
    # the DB is reachable again. Tests override the path to a tmpdir; ops can
    # tighten the cadence via env without a redeploy.
    failed_turns_jsonl_path: str = "/var/log/callidate/failed_turns.jsonl"
    dead_letter_reconcile_interval_s: float = 60.0

    # ---- OpenTelemetry tracing (LATENCY_BUDGET.md §P0) ----------------------
    # Off by default so unit tests + the prod boot path are unaffected. Flip
    # ``OTEL_ENABLED=true`` in ``.env.dev.local`` to ship spans to the Tempo
    # service under the compose ``observability`` profile (see
    # ``infra/compose/docker-compose.yml``). Endpoint is OTLP/HTTP because the
    # ``opentelemetry-exporter-otlp-proto-http`` package ships only the HTTP
    # transport — keeping the gRPC port (4317) unused for now.
    otel_enabled: bool = False
    otel_endpoint: str = "http://tempo:4318"
    otel_service_name: str = "callidate-agent"
    # 1.0 = sample every turn (dev default); ops can dial down for prod soak.
    otel_sample_ratio: float = 1.0

    # ---- Misc ---------------------------------------------------------------
    log_level: str = "INFO"
    admin_port: int = 8080


def _emit_config_invalid(exc: ValidationError) -> None:
    """Write a single ``config.invalid`` JSON line to stderr.

    Pre-dates the stage 2.3 structlog wiring; the field set mirrors the
    ``mandatory fields`` contract from BIBLE §C.1 (``level``, ``event``) plus
    the pydantic error list, with URLs stripped to keep the line short and to
    avoid leaking the pydantic.dev URL into ops logs.
    """
    sys.stderr.write(
        json.dumps(
            {
                "level": "error",
                "event": "config.invalid",
                "errors": exc.errors(include_url=False),
            },
            separators=(",", ":"),
        )
        + "\n",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide ``Settings`` singleton; exit ``78`` on bad config.

    Boot gate: every code path that needs configuration goes through this
    function so the validation contract has exactly one enforcement site.
    Tests that want the raw ``ValidationError`` can build ``Settings()``
    directly with ``_env_file=None``; tests that exercise the boot path can
    expect ``SystemExit(78)`` from this function.
    """
    try:
        # Mypy can't see that pydantic-settings populates SecretStr fields
        # from the env-file cascade — to its eyes, six required kwargs are
        # missing. We pin the ignore to the precise error code so an unrelated
        # call-site mistake (typo, wrong type) still trips the type checker.
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        _emit_config_invalid(exc)
        sys.exit(_EX_CONFIG)
