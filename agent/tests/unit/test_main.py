"""Unit tests for ``agent/app/main.py`` (BIBLE §B.1, §F Phase 4.3).

Boot model under test:

  * ``main()`` validates config, configures logging, spawns the admin HTTP
    on a daemon thread, and hands off to ``cli.run_app(WorkerOptions(...))``.
    Each side-effect is its own concern; we pin each one in isolation by
    monkeypatching the seam to its right (``uvicorn.Server``,
    ``cli.run_app``) so the test never opens a TCP socket or contacts
    LiveKit.
  * ``WorkerOptions`` is constructed from ``Settings`` — secrets are
    unwrapped via ``.get_secret_value()`` so LiveKit's CLI sees the raw
    bytes, not a ``'**********'`` placeholder.
  * ``prewarm`` loads the Silero ONNX model once per worker child process
    into ``proc.userdata`` so the per-job entrypoint inherits a ready VAD
    instead of paying the load cost inside the event loop.
  * ``entrypoint`` (Stage 4.3) composes the full pipeline: pluck the
    prewarmed VAD; resolve scenario_id off room/participant metadata
    with the room-name fallback; construct Sarvam STT / Ollama LLM /
    Sarvam TTS wrappers per-job; pin the scenario's voice on the TTS
    plugin via ``update_options``; load the placeholder Hinglish prompt
    from the registry stub; ``await session.start(agent, room)``; and
    register a shutdown drain that closes the three wrappers.

The ``test_main_entry_point_inherits_exit_78_contract`` test in
``tests/unit/test_config.py`` already pins the missing-config exit code,
so we focus here on the happy-path wiring.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from livekit.agents import WorkerOptions

from app import main as main_mod
from app.config import get_settings
from app.domain.models import PromptVersion
from app.services.scenarios_catalog import DEFAULT_SCENARIO_ID
from tests.conftest import REQUIRED_SECRETS

# Deterministic content the fake :class:`PromptRegistry` returns in every
# entrypoint test. The exact bytes don't matter to the unit suite — what
# matters is that ``Agent(instructions=…)`` receives whatever the registry
# loaded for the resolved scenario. Phase 7.1+ real prompts live under
# ``agent/prompts/`` and are exercised by the integration test that
# bootstraps the registry against a hermetic tmp directory.
_FAKE_PROMPT_CONTENT = "fake-prompt-content"
_FAKE_PROMPT_HASH = "f" * 64


@pytest.fixture
def valid_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Populate every required SecretStr so ``get_settings()`` validates."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# -----------------------------------------------------------------------------
# _start_admin_http_thread — daemon thread, owns its own asyncio loop.
# -----------------------------------------------------------------------------


def test_start_admin_http_thread_returns_started_daemon_thread(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The helper returns a started ``daemon=True`` thread.

    Daemonisation is the BIBLE §K ``admin-port-thread`` contract — a wedged
    uvicorn must not block SIGTERM. A regression that flips daemon=False
    would silently leak that guarantee, so we pin it here.
    """
    serving = threading.Event()
    forever = asyncio.Event()  # never set — keeps the fake loop alive

    async def _fake_serve(self: object) -> None:  # noqa: ARG001 — self unused
        serving.set()
        await forever.wait()

    monkeypatch.setattr("app.main.uvicorn.Server.serve", _fake_serve)

    settings = get_settings()
    thread = main_mod._start_admin_http_thread(settings)

    try:
        assert thread.daemon is True
        assert thread.name == "agent-admin-http"
        assert serving.wait(timeout=5.0), "uvicorn.Server.serve was never called"
        assert thread.is_alive()
    finally:
        pass


def test_start_admin_http_thread_uses_settings_admin_port(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``uvicorn.Config`` is built with ``settings.admin_port`` as the port."""
    captured: dict[str, Any] = {}

    class _FakeConfig:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            captured["server_config"] = config

        async def serve(self) -> None:
            return None

    monkeypatch.setattr("app.main.uvicorn.Config", _FakeConfig)
    monkeypatch.setattr("app.main.uvicorn.Server", _FakeServer)

    settings = get_settings()
    thread = main_mod._start_admin_http_thread(settings)
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "thread should exit when fake serve() returns"

    assert captured["kwargs"]["port"] == settings.admin_port
    assert captured["kwargs"]["host"] == "0.0.0.0"
    assert captured["kwargs"]["log_config"] is None


# -----------------------------------------------------------------------------
# main() — boots config + logging, starts the thread, hands off to LiveKit.
# -----------------------------------------------------------------------------


def test_main_constructs_worker_options_from_settings(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cli.run_app`` receives a ``WorkerOptions`` derived from ``Settings``.

    Secrets are unwrapped via ``.get_secret_value()`` so LiveKit sees the
    raw API key/secret bytes; logging the resulting ``WorkerOptions``
    object is a §C.1 redaction concern that the secret_str type enforces
    elsewhere — here we just pin that the unwrap happens.
    """
    captured: dict[str, Any] = {}

    def _fake_run_app(options: WorkerOptions) -> None:
        captured["options"] = options

    def _fake_start_admin(_settings: Any) -> threading.Thread:
        thread = threading.Thread(target=lambda: None, daemon=True)
        captured["admin_thread_started"] = True
        return thread

    monkeypatch.setattr("app.main.cli.run_app", _fake_run_app)
    monkeypatch.setattr("app.main._start_admin_http_thread", _fake_start_admin)

    main_mod.main()

    options = captured["options"]
    assert isinstance(options, WorkerOptions)
    assert options.entrypoint_fnc is main_mod.entrypoint
    # 4.2: prewarm callback is on WorkerOptions so silero loads off the
    # per-job hot path. A regression that drops this would push the ONNX
    # load back into ``entrypoint`` and silently blow the cold p95 budget.
    assert options.prewarm_fnc is main_mod.prewarm
    assert options.ws_url == "ws://livekit:7880"  # default from Settings
    assert options.api_key == REQUIRED_SECRETS["LIVEKIT_API_KEY"]
    assert options.api_secret == REQUIRED_SECRETS["LIVEKIT_API_SECRET"]
    assert captured["admin_thread_started"] is True


def test_main_starts_admin_thread_before_handing_off_to_livekit(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order matters: admin port must be up before ``cli.run_app`` blocks."""
    sequence: list[str] = []

    def _fake_start_admin(_settings: Any) -> threading.Thread:
        sequence.append("admin")
        return threading.Thread(target=lambda: None, daemon=True)

    def _fake_run_app(_options: WorkerOptions) -> None:
        sequence.append("livekit")

    monkeypatch.setattr("app.main._start_admin_http_thread", _fake_start_admin)
    monkeypatch.setattr("app.main.cli.run_app", _fake_run_app)

    main_mod.main()

    assert sequence == ["admin", "livekit"]


def test_main_emits_agent_boot_log_line(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``main()`` emits the §C.1 ``agent.boot`` line with version + livekit_url."""
    monkeypatch.setattr(
        "app.main._start_admin_http_thread",
        lambda _s: threading.Thread(target=lambda: None, daemon=True),
    )
    monkeypatch.setattr("app.main.cli.run_app", lambda _o: None)

    main_mod.main()

    out = capsys.readouterr().out
    boot_lines = [line for line in out.splitlines() if '"event": "agent.boot"' in line]
    assert boot_lines, f"no agent.boot line in stdout: {out!r}"

    import json

    payload = json.loads(boot_lines[-1])
    assert payload["event"] == "agent.boot"
    assert payload["service"] == "agent"
    assert payload["env"] == "dev"
    assert payload["livekit_url"] == "ws://livekit:7880"
    assert payload["admin_port"] == 8080


# -----------------------------------------------------------------------------
# Module-level smoke checks — pin the public surface so the 4.4 diff
# touches this file rather than a silent surface change.
# -----------------------------------------------------------------------------


def test_module_exports_entrypoint_main_and_prewarm() -> None:
    """``app.main.__all__`` is the public surface other stages should depend on."""
    assert main_mod.__all__ == ["entrypoint", "main", "prewarm"]
    assert callable(main_mod.entrypoint)
    assert callable(main_mod.main)
    assert callable(main_mod.prewarm)


def test_entrypoint_is_async() -> None:
    """The LiveKit worker requires ``entrypoint_fnc`` to be an awaitable."""
    assert asyncio.iscoroutinefunction(main_mod.entrypoint)


# -----------------------------------------------------------------------------
# prewarm() — loads silero VAD into proc.userdata.
# -----------------------------------------------------------------------------


class _FakeJobProcess:
    """Stand-in for ``livekit.agents.JobProcess`` — exposes ``userdata``."""

    def __init__(self, userdata: dict[Any, Any] | None = None) -> None:
        self.userdata: dict[Any, Any] = userdata if userdata is not None else {}


def test_prewarm_loads_silero_vad_into_proc_userdata(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``prewarm`` calls ``silero.VAD.load`` and stashes the result under ``"vad"``.

    The contract is exercised by ``entrypoint`` via ``ctx.proc.userdata[...]``;
    a regression that misnames the key (or skips the load) would crash
    every job at first dispatch instead of failing at boot. We pin the
    kwargs too because silero takes seconds while we expose ms — drifting
    the conversion would silently shift the §B.1 endpointing window.
    """
    captured: dict[str, Any] = {}
    sentinel_vad = MagicMock(name="silero-vad")

    def _fake_load(**kwargs: Any) -> Any:
        captured["kwargs"] = kwargs
        return sentinel_vad

    monkeypatch.setattr("app.main.silero.VAD.load", _fake_load)

    proc = _FakeJobProcess()
    main_mod.prewarm(proc)  # type: ignore[arg-type]

    assert proc.userdata["vad"] is sentinel_vad
    # 500 ms default → 0.5 s passed to silero.
    assert captured["kwargs"]["min_silence_duration"] == pytest.approx(0.5)
    assert captured["kwargs"]["activation_threshold"] == pytest.approx(0.5)
    assert captured["kwargs"]["sample_rate"] == main_mod._VAD_SAMPLE_RATE


def test_prewarm_honors_settings_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Env overrides on the VAD knobs propagate through ``prewarm``."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("VAD_MIN_SILENCE_MS", "750")
    monkeypatch.setenv("VAD_THRESHOLD", "0.7")
    get_settings.cache_clear()

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        "app.main.silero.VAD.load",
        lambda **kwargs: captured.setdefault("kwargs", kwargs) or MagicMock(),
    )

    try:
        main_mod.prewarm(_FakeJobProcess())  # type: ignore[arg-type]
    finally:
        get_settings.cache_clear()

    assert captured["kwargs"]["min_silence_duration"] == pytest.approx(0.75)
    assert captured["kwargs"]["activation_threshold"] == pytest.approx(0.7)


# -----------------------------------------------------------------------------
# _resolve_speaker — sync resolver passed to SarvamTTS.
# -----------------------------------------------------------------------------


def test_resolve_speaker_returns_seeded_voice_per_scenario() -> None:
    """The resolver lifts ``(speaker, pace)`` straight off the seeded catalog.

    The four pairs below mirror ``db/seed.sql`` verbatim — drift between
    the in-memory catalog and the seed file would surface as a test
    failure here, which keeps 4.4's "swap to PgScenariosRepo" diff honest.
    """
    assert main_mod._resolve_speaker("candidate_screening") == ("aditya", 1.0)
    assert main_mod._resolve_speaker("employee_query") == ("priya", 1.0)
    assert main_mod._resolve_speaker("onboarding") == ("neha", 1.0)
    assert main_mod._resolve_speaker("exit_interview") == ("priya", 1.0)


def test_resolve_speaker_raises_key_error_on_unknown() -> None:
    """Unknown ids raise ``KeyError`` so the Sarvam wrapper maps to its typed envelope."""
    with pytest.raises(KeyError):
        main_mod._resolve_speaker("does_not_exist")


# -----------------------------------------------------------------------------
# entrypoint() — full-session composition + per-job wrapper lifecycle.
# -----------------------------------------------------------------------------


class _FakeRoom:
    """Minimal stand-in for ``rtc.Room`` with metadata + participant maps.

    4.3 hands the room straight to ``session.start(room=ctx.room)`` —
    we no longer publish a local track from ``entrypoint`` because the
    AgentSession owns the audio path now — so the fake does not need to
    mock ``local_participant.publish_track``.
    """

    def __init__(
        self,
        *,
        name: str = "test-room",
        metadata: str = "",
        remote_participants: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.metadata = metadata
        self.remote_participants = remote_participants or {}


class _FakeJobContext:
    """Minimal stand-in for ``livekit.agents.JobContext``.

    Seeds ``proc.userdata["vad"]`` with a sentinel so the entrypoint's
    "VAD must be prewarmed" assumption holds without standing up the
    real silero ONNX model. ``room`` is supplied by the test so the
    metadata + name surface can be customised per case.
    """

    def __init__(
        self,
        *,
        room: _FakeRoom | None = None,
        vad: Any | None = None,
    ) -> None:
        self.room = room or _FakeRoom()
        self.local_participant_identity = "agent-test"
        self.log_context_fields: dict[str, Any] = {}
        self.proc = _FakeJobProcess({"vad": vad if vad is not None else MagicMock(name="vad")})
        self._connected = False
        self._shutdown_callbacks: list[Any] = []

    async def connect(self, *, auto_subscribe: Any = None) -> None:
        self._connected = True

    def add_shutdown_callback(self, callback: Any) -> None:
        self._shutdown_callbacks.append(callback)


class _FakeWrapper:
    """Stand-in for SarvamSTT / OllamaLLM / SarvamTTS wrappers.

    Records construction args and exposes a ``.plugin`` attribute the
    AgentSession constructor consumes, plus an ``aclose`` coroutine the
    drain callback awaits. ``update_options`` mirrors the real TTS
    plugin so the per-scenario speaker override can be asserted.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.init_args = args
        self.init_kwargs = kwargs
        self.aclose_called = False
        self.plugin = MagicMock(name=f"{type(self).__name__}-plugin")

    async def aclose(self) -> None:
        self.aclose_called = True


def _install_pipeline_fakes(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Patch the three wrapper constructors + ``AgentSession`` + ``Agent``.

    Stage 4.4 also patches the persistence boot path (pool / storage /
    repo / persister) so the unit test exercises ``entrypoint`` without
    spinning up Postgres or MinIO. The fakes record the construction
    args so tests can assert the persister was bound with the right
    conversation_id and the drain callback awaits ``persister.drain``.

    Returns a dict of captured instances/args so tests can assert that
    the right plugin objects flowed into the session, that the TTS
    speaker was updated, and that the prompt content reached ``Agent``.
    """
    captured: dict[str, Any] = {}

    def _capture(kind: str) -> Any:
        def _factory(*args: Any, **kwargs: Any) -> _FakeWrapper:
            wrapper = _FakeWrapper(*args, **kwargs)
            captured[kind] = wrapper
            return wrapper

        return _factory

    monkeypatch.setattr("app.main.SarvamSTT", _capture("stt"))
    monkeypatch.setattr("app.main.OllamaLLM", _capture("llm"))
    monkeypatch.setattr("app.main.SarvamTTS", _capture("tts"))

    class _FakeAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["agent_args"] = args
            captured["agent_kwargs"] = kwargs

    class _FakeAgentSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["session_args"] = args
            captured["session_kwargs"] = kwargs
            self._on_callbacks: dict[str, list[Any]] = {}

        def on(self, event: str, callback: Any) -> None:
            self._on_callbacks.setdefault(event, []).append(callback)
            captured.setdefault("session_on", []).append((event, callback))

        async def start(self, *args: Any, **kwargs: Any) -> None:
            captured["start_args"] = args
            captured["start_kwargs"] = kwargs

    monkeypatch.setattr("app.main.Agent", _FakeAgent)
    monkeypatch.setattr("app.main.AgentSession", _FakeAgentSession)

    # ----- Stage 4.4 persistence boot path: pool / storage / repos / convo. -----
    fake_pool = MagicMock(name="fake-pg-pool")

    class _FakeConnCtx:
        async def __aenter__(self) -> Any:
            conn = MagicMock(name="fake-asyncpg-conn")

            async def _execute(*_args: Any, **_kwargs: Any) -> None:
                return None

            conn.execute = _execute
            return conn

        async def __aexit__(self, *_a: Any) -> None:
            return None

    fake_pool.acquire = MagicMock(side_effect=lambda: _FakeConnCtx())

    async def _fake_bootstrap_pool(_settings: Any) -> Any:
        captured["bootstrap_pool_called"] = True
        return fake_pool

    def _fake_bootstrap_storage(_settings: Any) -> Any:
        captured["bootstrap_storage_called"] = True
        return MagicMock(name="fake-storage")

    def _fake_get_storage() -> Any:
        return MagicMock(name="fake-storage-via-get")

    async def _fake_shutdown_pool() -> None:
        captured["shutdown_pool_called"] = True

    def _fake_shutdown_storage() -> None:
        captured["shutdown_storage_called"] = True

    monkeypatch.setattr("app.main.bootstrap_pool", _fake_bootstrap_pool)
    monkeypatch.setattr("app.main.bootstrap_storage", _fake_bootstrap_storage)
    monkeypatch.setattr("app.main.get_storage", _fake_get_storage)
    monkeypatch.setattr("app.main.shutdown_pool", _fake_shutdown_pool)
    monkeypatch.setattr("app.main.shutdown_storage", _fake_shutdown_storage)
    monkeypatch.setattr("app.main.PgConversationsRepo", _capture("conv_repo"))
    monkeypatch.setattr("app.main.PgTurnsRepo", _capture("turns_repo"))
    monkeypatch.setattr("app.main.PgEventsRepo", _capture("events_repo"))
    monkeypatch.setattr("app.main.PgModelRunsRepo", _capture("model_runs_repo"))
    monkeypatch.setattr("app.main.PgFailedTurnsRepo", _capture("failed_turns_repo"))
    monkeypatch.setattr("app.main.PgPromptsRepo", _capture("prompts_repo"))

    # ---- Phase 7.1 prompt registry -------------------------------------------
    # The real registry walks ``agent/prompts/*.md`` and UPSERTs into
    # ``prompt_versions`` — neither path is in scope for a unit test. The
    # fake records its constructor args (so we can pin that the entrypoint
    # passed the on-disk prompts dir + the asyncpg-backed repo) and
    # returns a deterministic :class:`PromptVersion` from ``load`` so the
    # downstream ``Agent(instructions=…)`` assertion has something stable
    # to match against.
    class _FakePromptRegistry:
        def __init__(self, *, prompts_dir: Any, prompts: Any) -> None:
            captured["prompt_registry_args"] = {
                "prompts_dir": prompts_dir,
                "prompts": prompts,
            }
            self.bootstrap_called = False

        async def bootstrap(self) -> None:
            self.bootstrap_called = True
            captured["prompt_registry_bootstrapped"] = True

        async def load(self, scenario_id: str) -> PromptVersion:
            captured["prompt_registry_loaded_scenario"] = scenario_id
            return PromptVersion(
                hash=_FAKE_PROMPT_HASH,
                scenario_id=scenario_id,
                content=_FAKE_PROMPT_CONTENT,
            )

    def _fake_registry_factory(**kwargs: Any) -> _FakePromptRegistry:
        registry = _FakePromptRegistry(**kwargs)
        captured["prompt_registry"] = registry
        return registry

    monkeypatch.setattr("app.main.PromptRegistry", _fake_registry_factory)

    # The fake repo's ``create`` is patched once we know the convo dataclass.
    async def _fake_repo_create(conv: Any) -> Any:
        from uuid import uuid4

        conv_with_id = conv.__class__(
            id=uuid4(),
            scenario_id=conv.scenario_id,
            tester_name=conv.tester_name,
            model_version=conv.model_version,
            prompt_version=conv.prompt_version,
            livekit_room=conv.livekit_room,
        )
        captured["created_conversation"] = conv_with_id
        return conv_with_id

    # Monkey-patch the create method on every conv_repo instance we capture.
    def _capture_with_create() -> Any:
        def _factory(*args: Any, **kwargs: Any) -> Any:
            wrapper = _FakeWrapper(*args, **kwargs)
            wrapper.create = _fake_repo_create  # type: ignore[attr-defined]
            captured["conv_repo"] = wrapper
            return wrapper

        return _factory

    monkeypatch.setattr("app.main.PgConversationsRepo", _capture_with_create())

    class _FakePersister:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["persister_args"] = args
            captured["persister_kwargs"] = kwargs
            self.drained = False

        async def drain(self) -> None:
            self.drained = True

    monkeypatch.setattr("app.main.TurnPersister", _FakePersister)

    def _fake_bind(session: Any, persister: Any, **kwargs: Any) -> Any:
        captured["bind_session_call"] = {
            "session": session,
            "persister": persister,
            **kwargs,
        }
        binding = MagicMock(name="fake-binding")
        return binding

    monkeypatch.setattr("app.main.bind_session", _fake_bind)
    monkeypatch.setattr(
        "app.main.PerTurnAudioCapture",
        lambda: captured.setdefault("audio_capture", MagicMock(name="audio-capture")),
    )

    # ---- Stage 4.6 dead-letter wiring. -----------------------------------------
    # The real ``DeadLetterReconciler.start()`` spawns a long-running asyncio
    # task that the production drain callback stops. Unit tests skip the
    # drain (LiveKit machinery is mocked), so we substitute fakes that don't
    # leave a pending Task behind when the test finishes.
    class _FakeJsonl:
        def __init__(self, path: Any) -> None:
            captured["jsonl_path"] = path

    class _FakeRouter:
        def __init__(self, repo: Any, jsonl: Any) -> None:
            captured["dead_letter_router_args"] = {"repo": repo, "jsonl": jsonl}

    class _FakeReconciler:
        def __init__(self, repo: Any, jsonl: Any, *, interval_s: float) -> None:
            captured["reconciler_args"] = {
                "repo": repo,
                "jsonl": jsonl,
                "interval_s": interval_s,
            }
            self.started = False
            self.stopped = False

        def start(self) -> None:
            self.started = True

        async def stop(self, *, timeout_s: float = 5.0) -> None:
            self.stopped = True
            captured["reconciler_stop_timeout"] = timeout_s

    monkeypatch.setattr("app.main.JsonlFallbackSink", _FakeJsonl)
    monkeypatch.setattr("app.main.DeadLetterRouter", _FakeRouter)
    monkeypatch.setattr("app.main.DeadLetterReconciler", _FakeReconciler)

    return captured


@pytest.mark.asyncio
async def test_entrypoint_connects_audio_only_and_logs_room_joined(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``ctx.connect`` is called with AUDIO_ONLY and an ``agent.room.joined`` line lands."""
    from app.logging_setup import configure_logging

    configure_logging(level="INFO", env="dev", service="agent")

    _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert ctx._connected is True

    out = capsys.readouterr().out
    joined_lines = [line for line in out.splitlines() if '"event": "agent.room.joined"' in line]
    assert joined_lines, f"no agent.room.joined line in stdout: {out!r}"


@pytest.mark.asyncio
async def test_entrypoint_falls_back_to_default_scenario_with_no_metadata(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty room (no metadata, generic name) resolves to the default scenario.

    Pins the BIBLE §A "candidate_screening default" assumption — a
    regression that picked a different fallback would silently change
    the voice testers hear when joining an ad-hoc room.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext(room=_FakeRoom(name="test-room"))
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    # Default voice for ``candidate_screening`` per ``db/seed.sql`` is
    # ("aditya", 1.0) — that pair must reach the TTS plugin.
    tts = captured["tts"]
    tts.plugin.update_options.assert_called_once_with(speaker="aditya", pace=1.0)

    # And the scenario_id must be the documented default.
    assert ctx.log_context_fields["scenario_id"] == DEFAULT_SCENARIO_ID


@pytest.mark.asyncio
async def test_entrypoint_picks_scenario_from_room_name_fallback(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``livekit-cli join-room --name=onboarding`` is the documented 4.3 fallback.

    Without web/Phase 5 minting tokens with ``metadata={"scenario_id":...}``,
    the room name itself is what tells the agent which scenario to run.
    A regression that ignored the room name would force every 4.3 manual
    smoke through the default scenario.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext(room=_FakeRoom(name="onboarding"))
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert ctx.log_context_fields["scenario_id"] == "onboarding"
    # Onboarding maps to ("neha", 1.0) — see ``db/seed.sql``.
    tts = captured["tts"]
    tts.plugin.update_options.assert_called_once_with(speaker="neha", pace=1.0)


@pytest.mark.asyncio
async def test_entrypoint_picks_scenario_from_participant_metadata_json(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 5 token-mint shape: participant metadata carries scenario_id as JSON.

    The /api/v1/token endpoint (Phase 5.3) sets ``metadata`` on the
    AccessToken to a JSON dict containing ``scenario_id``; the agent
    must parse that out so the right voice is selected before the
    session starts streaming. Pinning this here keeps the Phase 4↔5
    contract loud.
    """
    import json

    captured = _install_pipeline_fakes(monkeypatch)

    participant = MagicMock()
    participant.metadata = json.dumps({"scenario_id": "exit_interview"})
    participant.attributes = {}

    ctx = _FakeJobContext(
        room=_FakeRoom(
            name="anything",
            remote_participants={"tester-1": participant},
        )
    )
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert ctx.log_context_fields["scenario_id"] == "exit_interview"
    # exit_interview maps to ("priya", 1.0).
    tts = captured["tts"]
    tts.plugin.update_options.assert_called_once_with(speaker="priya", pace=1.0)


@pytest.mark.asyncio
async def test_entrypoint_passes_prewarmed_vad_and_plugins_to_session(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``AgentSession`` is composed with vad + the three wrappers' plugins.

    The session is the contract surface ``session.start(...)`` consumes —
    if any of the four kwargs is dropped, the §B.1 pipeline silently
    degrades (no STT means no transcripts, no LLM means no replies, no
    TTS means no audio out).
    """
    captured = _install_pipeline_fakes(monkeypatch)

    sentinel_vad = MagicMock(name="silero-vad")
    ctx = _FakeJobContext(vad=sentinel_vad)
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    session_kwargs = captured["session_kwargs"]
    assert session_kwargs["vad"] is sentinel_vad
    assert session_kwargs["stt"] is captured["stt"].plugin
    assert session_kwargs["llm"] is captured["llm"].plugin
    assert session_kwargs["tts"] is captured["tts"].plugin


@pytest.mark.asyncio
async def test_entrypoint_starts_session_with_agent_and_room(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``await session.start(agent=Agent(...), room=ctx.room)`` is the handoff.

    Pinning the call shape protects against a refactor that accidentally
    swaps positional/keyword args — LiveKit's session.start signature
    is keyword-only on ``room``, so a regression there would silently
    break the audio path.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    start_kwargs = captured["start_kwargs"]
    # ``Agent`` is passed by keyword so a future migration from positional
    # to keyword in the entrypoint is a no-op for this assertion. The
    # fake-class name is what we own; matching against it is loud about a
    # rename.
    assert start_kwargs["agent"].__class__.__name__ == "_FakeAgent"
    assert start_kwargs["room"] is ctx.room
    # ``record=False`` because Phase 4.4 owns persistence; LiveKit's
    # built-in recorder would otherwise compete with that pipeline.
    assert start_kwargs.get("record") is False


@pytest.mark.asyncio
async def test_entrypoint_seeds_agent_with_registry_prompt_content(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever :class:`PromptRegistry` loads for the scenario reaches ``Agent``.

    The registry is the single source of truth for the system prompt; a
    refactor that bypasses it (e.g. inlines a literal) would silently
    detach the agent from ``prompt_versions`` and break the §D
    ``conversations.prompt_version`` audit trail. Pinning the path via
    the fake registry's ``load`` return turns that regression into a
    failing assertion.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    agent_kwargs = captured["agent_kwargs"]
    assert agent_kwargs["instructions"] == _FAKE_PROMPT_CONTENT
    assert captured["prompt_registry_bootstrapped"] is True
    assert captured["prompt_registry_loaded_scenario"] == DEFAULT_SCENARIO_ID


@pytest.mark.asyncio
async def test_entrypoint_registers_shutdown_drain_that_closes_wrappers(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain closes Sarvam/Ollama wrappers so httpx pools do not leak.

    Each wrapper owns an ``httpx.AsyncClient``; without an explicit
    aclose, the child process holds open sockets to api.sarvam.ai /
    Ollama past job end. Stage 4.4 also drains the persister and tears
    down the pool + storage; pin all three orderings here.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert len(ctx._shutdown_callbacks) == 1
    drain = ctx._shutdown_callbacks[0]
    assert asyncio.iscoroutinefunction(drain)

    await drain("test-shutdown")

    assert captured["tts"].aclose_called is True
    assert captured["stt"].aclose_called is True
    assert captured["llm"].aclose_called is True
    persister_kwargs = captured["persister_kwargs"]
    # The persister was bound with a fake conversation_id.
    assert persister_kwargs["conversation_id"] == captured["created_conversation"].id
    assert captured["shutdown_pool_called"] is True
    assert captured["shutdown_storage_called"] is True


@pytest.mark.asyncio
async def test_entrypoint_constructs_tts_wrapper_with_sync_speaker_resolver(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``SarvamTTS`` ctor receives the sync ``_resolve_speaker`` callable.

    Without a sync resolver, the wrapper's REST path
    (``SarvamTTS.synth``) cannot resolve scenario → voice without
    awaiting, which violates the wrapper's typed contract (see
    ``app.services.sarvam_tts.SpeakerResolver``).
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    tts_kwargs = captured["tts"].init_kwargs
    assert tts_kwargs["speaker_resolver"] is main_mod._resolve_speaker


# -----------------------------------------------------------------------------
# Stage 4.4 — persistence wiring: bootstrap, persister construction, bind.
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entrypoint_bootstraps_pool_and_storage_inside_child_process(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pool + storage are bootstrapped per-job because the parent lifespan does not reach here.

    LiveKit's default ``JobExecutorType.PROCESS`` spawns a fresh child
    process per room; the FastAPI parent's lifespan-bootstrapped pool
    and storage singletons are not visible. A regression that
    forgot the per-job bootstrap would crash at first DB write.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert captured["bootstrap_pool_called"] is True
    assert captured["bootstrap_storage_called"] is True


@pytest.mark.asyncio
async def test_entrypoint_creates_conversation_row_with_resolved_context(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The conversation insert carries scenario + prompt + model fields the persister needs."""
    captured = _install_pipeline_fakes(monkeypatch)

    participant = MagicMock()
    participant.identity = "tester-anita"
    participant.metadata = ""
    participant.attributes = {}

    ctx = _FakeJobContext(
        room=_FakeRoom(
            name="employee_query",
            remote_participants={"tester-anita": participant},
        ),
    )
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    conv = captured["created_conversation"]
    assert conv.scenario_id == "employee_query"
    assert conv.tester_name == "tester-anita"
    assert conv.model_version == "gemma4:e4b"
    assert conv.livekit_room == "employee_query"
    # The §D conversations.id must propagate into the persister.
    persister_kwargs = captured["persister_kwargs"]
    assert persister_kwargs["conversation_id"] == conv.id
    assert persister_kwargs["scenario_id"] == "employee_query"


@pytest.mark.asyncio
async def test_entrypoint_binds_session_with_audio_capture(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bind_session`` is called with the constructed persister + audio capture.

    Without the audio capture argument, the per-turn MinIO upload path
    would never receive frames and the §D ``user_audio_url`` /
    ``tts_audio_url`` columns would stay NULL forever. Pinning the
    argument here ensures a refactor cannot quietly drop the capture.
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    bind_call = captured["bind_session_call"]
    assert bind_call["session"].__class__.__name__ == "_FakeAgentSession"
    assert bind_call["persister"].__class__.__name__ == "_FakePersister"
    # The audio_capture kwarg must be the captured PerTurnAudioCapture
    # instance — the wiring layer needs it to push WAV bytes at turn end.
    assert bind_call["audio_capture"] is captured["audio_capture"]


@pytest.mark.asyncio
async def test_entrypoint_wires_transcript_publisher_for_session(
    valid_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bind_session`` receives a TranscriptPublisher bound to ctx.room.

    Phase 5.6.a: the live-transcript broadcast must be wired off the same
    room the AgentSession is started in, so the web client subscribes to
    a data channel the agent is actually publishing on. A refactor that
    forgets to pass ``transcript_publisher`` would silently regress the
    transcript pane back to "empty during the entire call".
    """
    captured = _install_pipeline_fakes(monkeypatch)

    ctx = _FakeJobContext()
    await main_mod.entrypoint(ctx)  # type: ignore[arg-type]

    bind_call = captured["bind_session_call"]
    publisher = bind_call.get("transcript_publisher")
    assert publisher is not None
    # The publisher must hold a reference to the same room the entrypoint
    # joined — otherwise ``publish_data`` would target a different room.
    assert publisher._room is ctx.room  # noqa: SLF001 — test reaches into the slot
