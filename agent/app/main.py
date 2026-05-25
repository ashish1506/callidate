"""LiveKit worker entry-point + concurrent FastAPI admin port (BIBLE §B.1, §F.4).

Stage 4.3 lights up the full Hinglish voice pipeline. The per-job
``entrypoint`` joins the LiveKit room, resolves which HR scenario the
room is for, loads the matching system prompt, composes a single
``AgentSession`` with Silero VAD + Sarvam STT + Ollama LLM + Sarvam TTS,
and hands the room off to ``session.start(...)``. From that point the
LiveKit Agents runtime owns the audio path end-to-end — there is no
side-channel VAD pump or echo plumbing left over from 4.1/4.2; both were
explicitly described in 4.2 as temporary scaffolding the §G acceptance
line ("vad.speech_start / vad.speech_end on real audio") would lean on
until 4.3's session-bound VAD took over, and that handoff is what this
file now performs.

Boot stays unchanged from 4.2:

  * ``main()`` validates config, configures structlog, starts the
    FastAPI admin port on a daemon thread (BIBLE §K
    ``admin-port-thread``), then hands off to
    ``cli.run_app(WorkerOptions(...))``.
  * ``prewarm`` runs once per worker child process and loads the Silero
    ONNX model so the per-job entrypoint can grab a ready VAD off
    ``proc.userdata`` instead of paying the load cost inside the
    event loop.

Per-job composition (4.3):

  1. ``ctx.connect(AutoSubscribe.AUDIO_ONLY)`` — agent joins; AUDIO_ONLY
     mirrors §B.1 (no video in v1-local).
  2. Resolve scenario id from participant attributes / participant
     metadata / room metadata / room name (Phase 4.3 fallback) — see
     :func:`app.services.scenarios_catalog.resolve_scenario_id`.
  3. Look up the seeded Scenario row (in-memory for 4.3; 4.4 swaps to
     ``PgScenariosRepo``).
  4. Stamp the scenario's voice (speaker + pace) onto the SarvamTTS
     plugin via ``update_options(...)`` — the plugin's defaults would
     otherwise pick "shubh", which is not on §A's per-scenario map.
  5. Load the system prompt via the disk-backed :class:`PromptRegistry`
     — bootstrapped once per child process against ``agent/prompts/*.md``
     and the §D.2 ``prompt_versions`` table.
  6. Compose ``AgentSession(vad, stt.plugin, llm.plugin, tts.plugin)``
     and ``await session.start(agent=Agent(instructions=...), room=...)``.
  7. Register a shutdown callback that closes the three wrappers — each
     owns an ``httpx.AsyncClient`` that would otherwise leak past job end.

Why the wrappers are constructed per-job. LiveKit's default
``JobExecutorType.PROCESS`` spawns a fresh child process per room, so
"singleton" state from the FastAPI parent process is not visible here;
constructing the wrappers in :func:`entrypoint` keeps each child's
lifecycle self-contained. The wrappers' constructors themselves are
zero-I/O — they build httpx clients and a livekit-plugins instance, both
lazy — so the per-job cost is microseconds.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Literal
from uuid import UUID

import structlog
import uvicorn
from livekit.agents import (
    Agent,
    AgentSession,
    AutoSubscribe,
    JobContext,
    JobProcess,
    WorkerOptions,
    cli,
)
from livekit.agents import vad as agents_vad
from livekit.plugins import silero

from app import __version__
from app.config import Settings, get_settings
from app.domain.dead_letter import (
    DeadLetterReconciler,
    DeadLetterRouter,
    JsonlFallbackSink,
)
from app.domain.models import Conversation
from app.domain.persistence import (
    PerTurnAudioCapture,
    SessionBinding,
    TurnPersister,
    bind_session,
)
from app.http_app import create_app
from app.logging_setup import configure_logging
from app.observability import configure_tracing, shutdown_tracing
from app.repositories.conversations import PgConversationsRepo
from app.repositories.events import PgEventsRepo
from app.repositories.failed_turns import PgFailedTurnsRepo
from app.repositories.model_runs import PgModelRunsRepo
from app.repositories.pg import PgPool, bootstrap_pool, shutdown_pool
from app.repositories.prompts import PgPromptsRepo
from app.repositories.turns import PgTurnsRepo
from app.services.ollama_llm import OllamaLLM
from app.services.prompt_registry import DEFAULT_PROMPTS_DIR, PromptRegistry
from app.services.sarvam_stt import SarvamSTT
from app.services.sarvam_tts import SarvamTTS
from app.services.scenarios_catalog import ScenariosCatalog, resolve_scenario_id
from app.services.storage import bootstrap_storage, get_storage, shutdown_storage
from app.services.transcript_publisher import TranscriptPublisher

__all__ = ["entrypoint", "main", "prewarm"]

_log = structlog.get_logger("app.main")


# Silero's ONNX model only supports 8 kHz / 16 kHz inference (the kwarg is
# typed ``Literal[8000, 16000]`` on the plugin). 16 kHz is the same rate
# Sarvam STT expects (§B.1) so the session can hand frames through to STT
# without a second resampler. Annotating the literal preserves the narrow
# type through the ``silero.VAD.load`` call site.
_VAD_SAMPLE_RATE: Literal[16000] = 16_000

# ``proc.userdata`` key under which the prewarmed VAD lives. A constant
# (rather than a string literal at the call sites) keeps the entrypoint /
# prewarm contract auditable in one place — a rename here ripples without
# leaving a stale string behind.
_VAD_USERDATA_KEY = "vad"


# Module-level singleton for the immutable in-memory mirror of
# ``db/seed.sql`` — kept process-wide so the Decimal-conversion cost is
# paid once per child process. The :class:`PromptRegistry` is *not*
# module-level: it needs the asyncpg-backed ``PgPromptsRepo`` to upsert
# rows during bootstrap, and the pool is only available inside
# :func:`entrypoint` (the FastAPI parent's lifespan does not reach the
# LiveKit child process). The registry is therefore constructed per-job
# after :func:`bootstrap_pool` returns; bootstrap itself is idempotent
# across reboots whose on-disk content is unchanged.
_SCENARIOS = ScenariosCatalog()


# -----------------------------------------------------------------------------
# Admin HTTP — daemon thread that owns its own asyncio loop.
# -----------------------------------------------------------------------------


def _start_admin_http_thread(settings: Settings) -> threading.Thread:
    """Spawn the FastAPI admin port on a dedicated daemon thread.

    The thread runs ``uvicorn.Server.serve()`` under its own asyncio loop via
    ``asyncio.run``, which is the supported way to host a uvicorn server in
    a non-main thread. Because the thread is a daemon, it dies with the
    worker process on SIGTERM — a stuck uvicorn is not allowed to keep the
    process alive past LiveKit's shutdown.

    Started *before* ``cli.run_app(...)`` so ``/healthz`` is reachable from
    the Dockerfile HEALTHCHECK as soon as the worker process is alive,
    matching the §C.5 contract.
    """

    def _run() -> None:
        config = uvicorn.Config(
            create_app(),
            host="0.0.0.0",  # noqa: S104 — compose-internal only (BIBLE §B.1)
            port=settings.admin_port,
            log_config=None,  # structlog already owns stdout (BIBLE §C.1)
        )
        server = uvicorn.Server(config)
        asyncio.run(server.serve())

    thread = threading.Thread(target=_run, name="agent-admin-http", daemon=True)
    thread.start()
    return thread


# -----------------------------------------------------------------------------
# Prewarm — load the Silero VAD ONNX model once per worker child process.
# -----------------------------------------------------------------------------


def prewarm(proc: JobProcess) -> None:
    """Load Silero VAD into ``proc.userdata`` once per worker child process.

    ``silero.VAD.load`` is a synchronous, blocking call that fetches the
    ONNX model into memory; LiveKit invokes ``prewarm_fnc`` on a freshly
    spawned child process *before* any job is dispatched to it, so the
    cost is paid off the hot path. Without prewarm, the load would happen
    on first ``entrypoint`` call instead and stall the per-job event loop
    by hundreds of milliseconds, which the PROMPTS §4.3 cold p95 budget
    cannot absorb.

    Knobs (``VAD_MIN_SILENCE_MS`` / ``VAD_THRESHOLD``) are read at prewarm
    time, so a change requires a worker restart — the same operational
    shape as the rest of the §C.3 settings surface.
    """
    settings = get_settings()
    # OTel TracerProvider is process-local, and LiveKit Agents spawns the
    # worker as a *child* process via ``multiprocessing.spawn`` — the
    # provider installed in ``main()`` (parent process) does not propagate.
    # Without this call the binding's ``start_turn_span`` runs on the
    # default no-op tracer, producing ``NonRecordingSpan`` instances that
    # silently drop on close, so Tempo never sees ``turn``/``stt``/``llm``
    # /``tts`` spans even though the rest of the pipeline works.
    # ``configure_tracing`` is idempotent (see ``_CONFIGURED`` flag), so a
    # late call from the parent's lifespan stays safe.
    configure_tracing(settings)
    proc.userdata[_VAD_USERDATA_KEY] = silero.VAD.load(
        # silero takes seconds; we keep the ms-shaped env var to match the
        # §C.2 latency-budget knobs that already live in ``Settings``.
        min_silence_duration=settings.vad_min_silence_ms / 1000.0,
        activation_threshold=settings.vad_threshold,
        sample_rate=_VAD_SAMPLE_RATE,
    )


# -----------------------------------------------------------------------------
# Speaker resolver — closes over the in-memory scenarios catalog. The Sarvam
# TTS wrapper's REST path (``synth(...)``) uses this; the streaming plugin
# path picks up the speaker via ``update_options`` below.
# -----------------------------------------------------------------------------


def _resolve_speaker(scenario_id: str) -> tuple[str, float]:
    """Sync resolver matching ``SarvamTTS.SpeakerResolver``.

    The contract is ``Callable[[str], tuple[str, float]]`` (sync, by
    design — the wrapper calls it inside its own retry loop and does
    not allow awaiting). We probe the catalog's sync surface and raise
    ``KeyError`` on unknown ids; the Sarvam wrapper maps that onto its
    typed ``SarvamTTSError(code="scenario_lookup_failed")`` envelope so
    BIBLE §H.1's "unknown scenario" failure mode reaches the dashboards
    with the right code.
    """
    row = _SCENARIOS.get_sync(scenario_id)
    if row is None or not row.default_speaker:
        raise KeyError(scenario_id)
    return row.default_speaker, float(row.default_pace)


# -----------------------------------------------------------------------------
# LiveKit job entrypoint.
# -----------------------------------------------------------------------------


_TESTER_FROM_ROOM_FALLBACK = "anonymous"


def _resolve_tester_name(ctx: JobContext) -> str:
    """Best-effort lookup of the tester's display name from the room.

    Phase 5's token mint stamps ``participant.identity`` with the tester's
    name; Stage 4.3 manual-smoke joins via ``livekit-cli`` and the identity
    may be a UUID. We probe the first remote participant; a missing
    participant (the agent joined before any user) falls back to
    "anonymous" so the §D ``conversations.tester_name NOT NULL`` constraint
    still inserts. The smoke test will swap the value once Phase 5 lands.
    """
    for participant in ctx.room.remote_participants.values():
        identity = getattr(participant, "identity", None)
        if isinstance(identity, str) and identity:
            return identity
    return _TESTER_FROM_ROOM_FALLBACK


async def entrypoint(ctx: JobContext) -> None:
    """Per-job LiveKit entrypoint — compose & start the full session.

    The pipeline composition follows BIBLE §B.1 verbatim:

        Silero VAD → Sarvam saaras:v3 STT → Ollama gemma4:e4b LLM
                                          → Sarvam bulbul:v3 TTS

    Each component is built from the configured :class:`Settings` so the
    same env cascade governs both the FastAPI admin port (parent
    process) and the per-job pipeline (child processes). The wrappers'
    constructors are zero-I/O; the first network touch happens inside
    ``session.start(...)`` once a remote participant connects.

    Stage 4.4 adds per-turn persistence: the entrypoint bootstraps the
    asyncpg pool + MinIO storage singleton inside the child process (the
    parent's FastAPI lifespan does not reach here under
    ``JobExecutorType.PROCESS``), inserts a ``conversations`` row, and
    binds a :class:`TurnPersister` to the session so each turn flushes
    to Postgres + MinIO.
    """
    settings = get_settings()

    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)
    _log.info(
        "agent.room.joined",
        room=ctx.room.name,
        local_identity=ctx.local_participant_identity,
    )

    # Pluck the prewarmed VAD; a missing key is a programmer error
    # (custom CLI / test harness that skipped prewarm) so the KeyError
    # surfaces fast rather than None-derefing inside session.start.
    vad: agents_vad.VAD = ctx.proc.userdata[_VAD_USERDATA_KEY]

    # Resolve scenario_id from room/participant metadata (Phase 5 mints
    # tokens with ``metadata={"scenario_id": ...}``); 4.3 also accepts
    # the room-name fallback so ``livekit-cli join-room --name=onboarding``
    # works without web in the loop.
    scenario_id = resolve_scenario_id(ctx.room, known_ids=_SCENARIOS.ids)
    scenario = await _SCENARIOS.get(scenario_id)
    if scenario is None:
        # Defensive: ``resolve_scenario_id`` already filters against
        # ``known_ids``, but a future drift between the resolver's set
        # and the catalog's rows would surface as a None here. Crash
        # rather than silently fall back so the drift is loud.
        raise RuntimeError(f"unknown scenario_id resolved: {scenario_id!r}")

    ctx.log_context_fields["scenario_id"] = scenario_id

    # Build the three external-adapter wrappers per-job. Each owns its
    # own httpx client + circuit breaker (BIBLE §C.2 plumbing); they are
    # closed in ``_drain`` so a job-end cleans up upstream connections
    # rather than leaking them across the child process lifetime.
    stt_wrapper = SarvamSTT(settings)
    llm_wrapper = OllamaLLM(settings)
    tts_wrapper = SarvamTTS(settings, speaker_resolver=_resolve_speaker)

    # Pin the scenario's voice onto the streaming TTS plugin. The plugin
    # default speaker is "shubh" (bulbul:v3 default), which is not on
    # §A's per-scenario map; without this call every scenario would
    # speak in the same default voice. ``update_options`` validates the
    # speaker against the model's whitelist (§H.1 contract).
    tts_wrapper.plugin.update_options(
        speaker=scenario.default_speaker,
        pace=float(scenario.default_pace),
    )

    # -------------------------------------------------------------------
    # Stage 4.4 — per-turn persistence wiring.
    #
    # The LiveKit worker spawns one child process per job; the FastAPI
    # parent's lifespan does *not* propagate here, so the persister
    # constructs its own asyncpg pool + storage singleton inside the
    # entrypoint. Both bootstraps are idempotent so a second call
    # (defensive, in case LiveKit re-enters) is a no-op.
    # -------------------------------------------------------------------
    pool = await bootstrap_pool(settings)
    bootstrap_storage(settings)

    # Phase 7.1: walk ``agent/prompts/*.md``, sha256-hash each, UPSERT into
    # ``prompt_versions``. The bootstrap is a no-op as far as row count
    # goes when the on-disk content is unchanged; editing a file then
    # restarting writes a new (hash, scenario_id) row while the previous
    # one stays addressable via FK so prior conversations keep resolving
    # their pinned prompt.
    prompts_repo = PgPromptsRepo(pool)
    prompt_registry = PromptRegistry(
        prompts_dir=DEFAULT_PROMPTS_DIR,
        prompts=prompts_repo,
    )
    await prompt_registry.bootstrap()

    prompt = await prompt_registry.load(scenario_id)
    _log.info(
        "agent.prompt.loaded",
        scenario_id=scenario_id,
        prompt_hash=prompt.hash,
        prompt_chars=len(prompt.content),
    )

    conversation = await _create_conversation_row(
        pool=pool,
        scenario_id=scenario_id,
        prompt_hash=prompt.hash,
        model_name=settings.ollama_model,
        tester_name=_resolve_tester_name(ctx),
        livekit_room=ctx.room.name,
    )
    ctx.log_context_fields["conversation_id"] = str(conversation.id)
    _log.info(
        "agent.conversation.created",
        conversation_id=str(conversation.id),
        scenario_id=scenario_id,
        prompt_hash=prompt.hash,
    )

    # BIBLE §C.2 — wrap the §D.8 ``failed_turns`` repo with the dead-letter
    # router so any DB-unreachable failure (BIBLE §H.3) falls through to the
    # JSONL queue at ``settings.failed_turns_jsonl_path`` instead of dropping
    # the row on the floor. The reconciler started below drains JSONL → DB
    # once Postgres recovers (Stage 4.6).
    jsonl_sink = JsonlFallbackSink(Path(settings.failed_turns_jsonl_path))
    failed_turns_repo = PgFailedTurnsRepo(pool)
    dead_letter_router = DeadLetterRouter(failed_turns_repo, jsonl_sink)
    reconciler = DeadLetterReconciler(
        failed_turns_repo,
        jsonl_sink,
        interval_s=settings.dead_letter_reconcile_interval_s,
    )
    reconciler.start()

    persister = TurnPersister(
        pool=pool,
        turns=PgTurnsRepo(pool),
        events=PgEventsRepo(pool),
        model_runs=PgModelRunsRepo(pool),
        failed_turns=dead_letter_router,
        storage=get_storage(),
        conversation_id=conversation.id,
        prompt_hash=prompt.hash,
        model_name=settings.ollama_model,
        tester_name=conversation.tester_name,
        scenario_id=scenario_id,
        temperature=settings.ollama_temperature,
        top_p=settings.ollama_top_p,
        total_turn_budget_ms=settings.total_turn_budget_ms,
        stt_rate_inr_per_min=settings.sarvam_stt_rate_inr_per_min,
        tts_rate_inr_per_1k_chars=settings.sarvam_tts_rate_inr_per_1k_chars,
    )

    audio_capture = PerTurnAudioCapture()

    agent = Agent(instructions=prompt.content)

    session: AgentSession[None] = AgentSession(
        vad=vad,
        stt=stt_wrapper.plugin,
        llm=llm_wrapper.plugin,
        tts=tts_wrapper.plugin,
    )
    ctx.log_context_fields["agent_id"] = id(agent)
    ctx.log_context_fields["session_id"] = id(session)

    # Phase 5.6.a — broadcast user / assistant text on the LiveKit data
    # channel so the web ``TranscriptLive`` pane updates within ~100 ms
    # of each side completing. Fire-and-forget; a failed publish logs
    # but does not feed back into the persistence path.
    transcript_publisher = TranscriptPublisher(ctx.room)

    binding: SessionBinding = bind_session(
        session,
        persister,
        audio_capture=audio_capture,
        transcript_publisher=transcript_publisher,
    )
    _log.info(
        "agent.persistence.bound",
        conversation_id=str(conversation.id),
        binding_id=id(binding),
    )

    async def _drain(_reason: str) -> None:
        """Close per-job wrappers + flush in-flight turns at job end.

        Order matters: drain the persister first so any final turn is
        flushed *before* we tear down the asyncpg pool. Then stop the
        dead-letter reconciler so it doesn't try to query a closing
        pool. Close the Sarvam/Ollama wrappers (each owns an
        ``httpx.AsyncClient`` that leaks if not closed). Finally release
        the pool + storage singletons so a future job in the same child
        process boots clean.
        """
        await persister.drain()
        await reconciler.stop()
        await tts_wrapper.aclose()
        await stt_wrapper.aclose()
        await llm_wrapper.aclose()
        shutdown_storage()
        await shutdown_pool()
        # Flush any unexported spans before the worker child exits. No-op
        # when tracing was never configured (the default provider has no
        # ``shutdown``); see :func:`app.observability.shutdown_tracing`.
        shutdown_tracing()

    ctx.add_shutdown_callback(_drain)

    # Hand the room over to the AgentSession. From here the LiveKit
    # runtime owns: subscribing remote audio, feeding it through VAD →
    # STT, routing the transcript through LLM, streaming the LLM
    # response through TTS, and publishing the synthesized audio back
    # into the room. ``record=False`` — Phase 4.4 owns audio capture
    # via :class:`PerTurnAudioCapture` and LiveKit's built-in recorder
    # would otherwise compete with that pipeline.
    await session.start(agent=agent, room=ctx.room, record=False)
    _log.info(
        "agent.session.started",
        scenario_id=scenario_id,
        prompt_hash=prompt.hash,
        conversation_id=str(conversation.id),
    )


async def _create_conversation_row(
    *,
    pool: PgPool,
    scenario_id: str,
    prompt_hash: str,
    model_name: str,
    tester_name: str,
    livekit_room: str,
) -> Conversation:
    """Insert the ``conversations`` row that owns this session's turns.

    The §D FK ``conversations.prompt_version`` REFERENCES
    ``prompt_versions(hash)`` is satisfied by :class:`PromptRegistry` —
    the entrypoint runs ``await registry.bootstrap()`` immediately before
    calling this helper, which UPSERTs the on-disk prompt for every
    scenario. Passing the resolved ``prompt_hash`` through here keeps
    that ordering explicit (the helper never invents a hash of its own).
    """
    repo = PgConversationsRepo(pool)
    return await repo.create(
        Conversation(
            id=UUID(int=0),
            scenario_id=scenario_id,
            tester_name=tester_name,
            model_version=model_name,
            prompt_version=prompt_hash,
            livekit_room=livekit_room,
        ),
    )


# -----------------------------------------------------------------------------
# Process entry — boots config + logging + admin port, then hands off to LiveKit.
# -----------------------------------------------------------------------------


def main() -> None:
    """Validate config, configure logging, spawn admin port, run LiveKit worker.

    ``get_settings()`` is the single boot gate; on validation failure it
    emits ``config.invalid`` on stderr and ``sys.exit(78)``-s before
    returning. We rely on that contract here — there is no
    ``try/except ValidationError`` because the unit test
    ``test_main_entry_point_inherits_exit_78_contract`` pins it.
    """
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        env=settings.callidate_env,
        service="agent",
    )
    # Tracing init must precede ``_start_admin_http_thread`` so the FastAPI
    # instrumentation patches the app factory before the first request lands.
    # The call is a no-op when ``OTEL_ENABLED=false`` (the default), so the
    # boot path is unconditional.
    configure_tracing(settings)
    _log.info(
        "agent.boot",
        version=__version__,
        admin_port=settings.admin_port,
        livekit_url=settings.livekit_url,
    )

    _start_admin_http_thread(settings)

    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            # ``prewarm_fnc`` is called once per child process before any
            # job is dispatched (BIBLE §B.1); we use it to load the Silero
            # ONNX model so the per-job ``entrypoint`` can grab a ready
            # VAD instance off ``ctx.proc.userdata`` without paying the
            # ~hundreds-of-ms load cost inside its event loop.
            prewarm_fnc=prewarm,
            ws_url=settings.livekit_url,
            api_key=settings.livekit_api_key.get_secret_value(),
            api_secret=settings.livekit_api_secret.get_secret_value(),
            # Dev-machine cold-spawn of a child process takes ~5 s just to
            # import ``app.main`` (pydantic + livekit-agents + asyncpg +
            # structlog), then prewarm Silero, then IPC-ACK the parent.
            # LiveKit's default 10 s timeout was being missed on a loaded
            # Mac (Docker + pnpm dev + Ollama all contending), killing the
            # child with SIGUSR1 before it could even register. 30 s gives
            # cold spawns generous headroom without hiding a real hang.
            initialize_process_timeout=30.0,
        )
    )


if __name__ == "__main__":
    main()
