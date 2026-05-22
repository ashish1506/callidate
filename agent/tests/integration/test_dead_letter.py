"""Stage 4.6 DoD: forced-Postgres-unavailability round-trip (BIBLE §C.2, §H.3).

End-to-end assertion of the §4.6 acceptance line:

    "Forced Postgres unavailability mid-turn → JSONL has entry →
     restore DB → reconciler inserts → JSONL empty."

We drive one full turn through the :class:`TurnPersister` against a real
Postgres (testcontainers) + a flaky :class:`FailedTurnsRepo` wrapper that
simulates the §H.3 connection-drop failure mode. The persister's storage
upload is forced to fail (the same hook the Stage 4.4 unit test uses for
the "storage failure → dead-letter" path), which routes the turn into the
:class:`DeadLetterRouter`. The router's DB sink raises (DB "unavailable");
the JSONL fallback at the tmpdir path captures the line.

We then flip the wrapper back to healthy and call
:meth:`DeadLetterReconciler.reconcile_once` — the line round-trips out of
JSONL into ``failed_turns``, and the on-disk queue becomes empty.

The forced-failure model (a wrapper that toggles on/off) is hermetic:
faster than `pg.stop()`-style container manipulation and deterministic on
CI runners where docker-pause is unreliable. The §H.3 failure modes that
the router catches are uniformly broad (``InterfaceError``,
``PostgresError``, ``OSError``, ``TimeoutError``); a wrapper that raises
:class:`RepositoryError` exercises the same router branch.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import boto3
import pytest
import pytest_asyncio
from testcontainers.minio import MinioContainer
from testcontainers.postgres import PostgresContainer

from app.config import get_settings
from app.domain.dead_letter import (
    DeadLetterReconciler,
    DeadLetterRouter,
    JsonlFallbackSink,
)
from app.domain.models import Conversation, FailedTurn
from app.domain.persistence import AudioBuffer, TurnPersister
from app.errors import RepositoryError
from app.repositories.conversations import PgConversationsRepo
from app.repositories.events import PgEventsRepo
from app.repositories.failed_turns import PgFailedTurnsRepo
from app.repositories.model_runs import PgModelRunsRepo
from app.repositories.pg import PgPool, bootstrap_pool, shutdown_pool
from app.repositories.turns import PgTurnsRepo
from app.services.storage import StorageService
from tests.conftest import REQUIRED_SECRETS

_PG_IMAGE = "postgres:16"
_MINIO_IMAGE = "minio/minio:edge"
_BUCKET = "hr-voice-recordings"

_SEED_PROMPT_HASH = sha256(b"hello prompt").hexdigest()


# =============================================================================
# Settings + Postgres + MinIO — same shape as ``test_persistence.py`` so the
# two integration suites can share container caches on CI when run together.
# =============================================================================


@pytest.fixture(scope="module")
def monkeypatch_module() -> Iterator[pytest.MonkeyPatch]:
    """Module-scoped ``MonkeyPatch`` — pytest's built-in is function-scoped."""
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def valid_env_module(monkeypatch_module: pytest.MonkeyPatch) -> None:
    """Populate the six required secrets so ``get_settings()`` resolves."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch_module.setenv(key, value)
    get_settings.cache_clear()


def _run_alembic_upgrade(dsn_sa: str) -> None:
    """Run ``alembic upgrade head`` against the testcontainer DSN."""
    from alembic import command
    from alembic.config import Config

    agent_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(agent_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(agent_root / "migrations"))
    os.environ["DATABASE_URL"] = dsn_sa
    command.upgrade(cfg, "head")


async def _seed_scenario_and_prompt(pool: PgPool) -> None:
    """Seed one scenario + one prompt so the §D FKs resolve."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO scenarios (id, name, prompt_path) "
            "VALUES ($1, $2, $3) ON CONFLICT (id) DO NOTHING",
            "candidate_screening",
            "Candidate screening",
            "prompts/candidate_screening.md",
        )
        await conn.execute(
            "INSERT INTO prompt_versions (hash, scenario_id, content) "
            "VALUES ($1, $2, $3) ON CONFLICT (hash) DO NOTHING",
            _SEED_PROMPT_HASH,
            "candidate_screening",
            "hello prompt",
        )


@pytest.fixture(scope="module")
def postgres_container(valid_env_module: None) -> Iterator[str]:  # noqa: ARG001
    """Boot Postgres 16 + run Alembic upgrade; yield the SQLAlchemy DSN."""
    with PostgresContainer(_PG_IMAGE, driver="asyncpg") as pg:
        dsn_sa = pg.get_connection_url()
        os.environ["DATABASE_URL"] = dsn_sa
        get_settings.cache_clear()
        _run_alembic_upgrade(dsn_sa)
        yield dsn_sa


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pg_pool(postgres_container: str) -> AsyncIterator[PgPool]:  # noqa: ARG001
    """Bootstrap the ``PgPool`` against the migrated container."""
    pool = await bootstrap_pool(get_settings())
    await _seed_scenario_and_prompt(pool)
    try:
        yield pool
    finally:
        await shutdown_pool()
        get_settings.cache_clear()


@pytest.fixture(scope="module")
def minio_endpoint() -> Iterator[dict[str, str]]:
    """MinIO + bucket — same setup as ``test_persistence.py``."""
    with MinioContainer(image=_MINIO_IMAGE) as minio:
        cfg = minio.get_config()
        endpoint = f"http://{cfg['endpoint']}"
        access_key = cfg["access_key"]
        secret_key = cfg["secret_key"]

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
    """Fresh :class:`StorageService` per test (clean CB / retry state)."""
    return StorageService(
        endpoint=minio_endpoint["endpoint"],
        access_key=minio_endpoint["access_key"],
        secret_key=minio_endpoint["secret_key"],
        bucket=_BUCKET,
    )


# =============================================================================
# Per-test conversation + JSONL path.
# =============================================================================


@pytest_asyncio.fixture(loop_scope="module")
async def conversation(pg_pool: PgPool) -> Conversation:
    """Insert one fresh ``Conversation`` row + return the hydrated dataclass."""
    repo = PgConversationsRepo(pg_pool)
    return await repo.create(
        Conversation(
            id=UUID(int=0),
            scenario_id="candidate_screening",
            tester_name=f"tester-{uuid4().hex[:8]}",
            model_version="gemma4:e4b",
            prompt_version=_SEED_PROMPT_HASH,
        ),
    )


@pytest.fixture
def jsonl_path(tmp_path: Path) -> Path:
    """Per-test JSONL path under ``tmp_path`` — keeps tests hermetic."""
    return tmp_path / "failed_turns.jsonl"


# =============================================================================
# Toggleable repo + failing storage — the two knobs the test flips to force
# the §H.3 "DB unreachable" + the upstream "row write must dead-letter" paths.
# =============================================================================


class _ToggleableFailedTurnsRepo:
    """Wraps :class:`PgFailedTurnsRepo`; raises RepositoryError when ``unavailable``.

    The §C.2 router catches *any* exception from its underlying repo and
    routes to the JSONL fallback. Raising :class:`RepositoryError` here
    exercises the same branch the §H.3 ``InterfaceError`` /
    ``PostgresError`` would land on in prod — see the broad except in
    :meth:`DeadLetterRouter.append`.

    Toggle order matters: flip ``unavailable=True`` *before* the
    dead-letter call so the very first ``append`` raises; flip back to
    ``False`` before calling the reconciler so it can drain JSONL into
    the live table.
    """

    def __init__(self, real: PgFailedTurnsRepo) -> None:
        self._real = real
        self.unavailable = False
        # Counts router and reconciler attempts independently so a test
        # can assert "the wrapper saw the second call" without trusting
        # the JSONL file state alone.
        self.append_calls = 0

    async def append(self, failed: FailedTurn) -> FailedTurn:
        self.append_calls += 1
        if self.unavailable:
            raise RepositoryError(
                "simulated Postgres outage (BIBLE §H.3)",
                code="postgres_unavailable",
            )
        return await self._real.append(failed)

    async def list_recent(self, *, limit: int = 50) -> list[FailedTurn]:
        return await self._real.list_recent(limit=limit)


class _FailingStorage:
    """Storage stub that raises :class:`MinIOError` on every ``put_audio``.

    The persister's flush path uploads audio first; a deterministic
    storage failure routes the turn into the dead-letter producer
    without us having to also break Postgres for the turns/model_runs
    insert. The matching production failure mode is BIBLE §H.4 (PUT
    fails → dead-letter).
    """

    async def put_audio(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        tester_name: str,
        request_id: str,
        scenario_id: str,
    ) -> str:
        from app.errors import MinIOError

        raise MinIOError(
            "simulated upload failure",
            code="minio_unavailable",
            context={
                "key": key,
                "bytes": len(data),
                "content_type": content_type,
                "tester_name": tester_name,
                "request_id": request_id,
                "scenario_id": scenario_id,
            },
        )


# =============================================================================
# The DoD test.
# =============================================================================


async def _drive_one_turn(persister: TurnPersister) -> None:
    """Fire one full turn's worth of events through the persister."""
    persister.on_turn_started()
    persister.on_stt_completed(
        transcript="namaste",
        latency_ms=300,
        request_id="stt-1",
    )
    persister.on_llm_first_token(first_token_ms=180, request_id="llm-1")
    persister.on_llm_completed(
        response="namaste, kaise hain?",
        latency_ms=850,
        input_tokens=42,
        output_tokens=15,
        model_revision="gemma4:e4b@test-digest",
        request_id="llm-1",
    )
    persister.on_tts_first_byte(first_byte_ms=110, request_id="tts-1")
    persister.on_tts_completed(latency_ms=400, request_id="tts-1")
    # ``RIFF`` + padding so the AudioBuffer is non-empty and triggers the
    # storage upload path (which we force to fail below).
    persister.attach_user_audio(
        AudioBuffer(data=b"\x52\x49\x46\x46" + b"\x00" * 252, content_type="audio/wav"),
    )
    persister.attach_assistant_audio(
        AudioBuffer(data=b"\x52\x49\x46\x46" + b"\xff" * 252, content_type="audio/wav"),
    )
    persister.on_turn_completed()
    await persister.drain(timeout_s=5.0)


@pytest.mark.asyncio(loop_scope="module")
async def test_forced_pg_unavailable_writes_jsonl_then_reconciler_drains_to_db(
    pg_pool: PgPool,
    conversation: Conversation,
    jsonl_path: Path,
) -> None:
    """DoD §4.6: forced DB outage → JSONL line → restore → reconciler → DB row.

    Full pipeline:

      1. Persister flush path triggers because ``_FailingStorage``
         raises on the user-audio upload (BIBLE §H.4).
      2. ``_dead_letter`` calls the router with a stage="storage"
         ``FailedTurn``.
      3. Router tries the toggleable repo — flipped ``unavailable=True``
         — which raises :class:`RepositoryError`. Router falls back to
         JSONL at ``jsonl_path``.
      4. ``FAILED_TURNS`` counter ticks once (BIBLE §C.5).
      5. We flip ``unavailable=False`` (DB recovered) and call
         :meth:`DeadLetterReconciler.reconcile_once` — the queued line
         lands in ``failed_turns`` and the JSONL becomes empty.
    """
    real_repo = PgFailedTurnsRepo(pg_pool)
    toggleable = _ToggleableFailedTurnsRepo(real_repo)
    sink = JsonlFallbackSink(jsonl_path)
    router = DeadLetterRouter(toggleable, sink)

    # Force "Postgres unavailable" before the persister fires.
    toggleable.unavailable = True

    persister = TurnPersister(
        pool=pg_pool,
        turns=PgTurnsRepo(pg_pool),
        events=PgEventsRepo(pg_pool),
        model_runs=PgModelRunsRepo(pg_pool),
        failed_turns=router,
        # Bypass real MinIO; force the §H.4 storage failure path so the
        # turn routes into the dead-letter producer.
        storage=_FailingStorage(),  # type: ignore[arg-type]
        conversation_id=conversation.id,
        prompt_hash=_SEED_PROMPT_HASH,
        model_name="gemma4:e4b",
        tester_name=conversation.tester_name,
        scenario_id="candidate_screening",
        temperature=0.6,
        top_p=0.9,
    )

    # Snapshot the counter so we can assert the +1 increment regardless
    # of any other test in the suite having dead-lettered earlier.
    from app.observability import FAILED_TURNS

    before_count = FAILED_TURNS._value.get()  # type: ignore[attr-defined]

    await _drive_one_turn(persister)

    # ---- Phase 1: JSONL has the entry; nothing in failed_turns yet. -----------
    assert jsonl_path.exists(), "JSONL fallback file must exist after forced outage"
    raw_lines = jsonl_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(raw_lines) == 1, (
        f"expected 1 JSONL line for the dead-lettered turn, got {len(raw_lines)}: {raw_lines!r}"
    )

    import json

    line = json.loads(raw_lines[0])
    assert line["stage"] == "storage"
    assert line["conversation_id"] == str(conversation.id)
    assert line["turn_index"] == 0
    assert line["error_code"] == "minio_unavailable"

    # Live ``failed_turns`` table has NOT been populated — toggleable was
    # ``unavailable``, so the router's DB write raised.
    async with pg_pool.acquire() as conn:
        live_count = await conn.fetchval(
            "SELECT count(*) FROM failed_turns WHERE conversation_id = $1",
            conversation.id,
        )
    assert live_count == 0, f"failed_turns table must be empty before reconcile, got {live_count}"

    # FAILED_TURNS counter ticked once for the dead-lettered turn.
    after_count = FAILED_TURNS._value.get()  # type: ignore[attr-defined]
    assert after_count - before_count == 1, (
        f"FAILED_TURNS must tick by exactly 1, ticked by {after_count - before_count}"
    )

    # ---- Phase 2: restore DB; reconcile drains JSONL → failed_turns. ----------
    toggleable.unavailable = False
    reconciler = DeadLetterReconciler(toggleable, sink, interval_s=60.0)

    result = await reconciler.reconcile_once()
    assert result.inserted == 1, f"expected reconciler to insert 1 row, got {result}"
    assert result.remaining == 0, (
        f"expected JSONL empty after reconcile, got remaining={result.remaining}"
    )

    # JSONL on-disk state — both the live file and the .processing sidecar
    # are gone (or empty) — so a future reconcile tick is a no-op.
    assert await sink.is_empty(), (
        f"JSONL must be empty after successful reconcile; "
        f"path={jsonl_path}, exists={jsonl_path.exists()}, "
        f"size={jsonl_path.stat().st_size if jsonl_path.exists() else 0}"
    )

    # ---- Phase 3: the §D.8 row landed; columns match the original failure. ----
    async with pg_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT conversation_id, turn_index, stage, error_code, error_message, "
            "raw_payload, request_id, retry_count "
            "FROM failed_turns WHERE conversation_id = $1",
            conversation.id,
        )
    assert row is not None, "reconciler must have inserted the failed_turns row"
    assert row["conversation_id"] == conversation.id
    assert row["turn_index"] == 0
    assert row["stage"] == "storage"
    assert row["error_code"] == "minio_unavailable"
    assert row["retry_count"] == 0
    payload: Any = row["raw_payload"]
    assert payload["scenario_id"] == "candidate_screening"
    assert payload["user_transcript"] == "namaste"
    assert payload["llm_response"] == "namaste, kaise hain?"
    # The router stamped the failure time inside ``raw_payload`` so
    # reconciled rows preserve the original failure moment even though
    # ``created_at`` is auto-set by Postgres at insert time.
    assert "__dead_letter_failed_at" in payload


# =============================================================================
# JSONL crash-recovery — orphaned ``.processing`` file from a prior tick is
# folded back into the queue on the next reconcile.
# =============================================================================


@pytest.mark.asyncio(loop_scope="module")
async def test_reconciler_recovers_orphan_processing_sidecar(
    pg_pool: PgPool,
    conversation: Conversation,
    jsonl_path: Path,
) -> None:
    """Crash-mid-reconcile leaves a ``.processing`` file; next tick recovers it.

    Simulates a process crash between "rotate live → .processing" and
    "insert into DB" — the sidecar contains lines that the next
    reconcile must pick up. Without recovery, those lines would stay
    orphaned on disk forever and the §C.2 "never lose a turn" contract
    would be broken.
    """
    sink = JsonlFallbackSink(jsonl_path)
    real_repo = PgFailedTurnsRepo(pg_pool)
    toggleable = _ToggleableFailedTurnsRepo(real_repo)

    # Hand-write a ``.processing`` sidecar as if a prior reconcile crashed.
    processing = jsonl_path.with_suffix(jsonl_path.suffix + ".processing")
    processing.parent.mkdir(parents=True, exist_ok=True)
    orphan_payload = {
        "id": None,
        "tenant_id": "00000000-0000-0000-0000-000000000000",
        "conversation_id": str(conversation.id),
        "turn_index": 99,
        "stage": "persist",
        "raw_payload": {
            "scenario_id": "candidate_screening",
            "note": "orphan from a crashed reconcile tick",
            "__dead_letter_failed_at": "2025-01-01T00:00:00+00:00",
        },
        "error_code": "orphan_recovery_test",
        "error_message": "left behind by a previous reconcile",
        "request_id": "req-orphan",
        "retry_count": 0,
        "last_retry_at": None,
    }
    import json

    processing.write_text(json.dumps(orphan_payload) + "\n", encoding="utf-8")

    reconciler = DeadLetterReconciler(toggleable, sink, interval_s=60.0)
    result = await reconciler.reconcile_once()

    assert result.inserted == 1
    assert result.remaining == 0
    assert await sink.is_empty()

    async with pg_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT turn_index, stage, error_code FROM failed_turns "
            "WHERE conversation_id = $1 AND turn_index = $2",
            conversation.id,
            99,
        )
    assert row is not None
    assert row["stage"] == "persist"
    assert row["error_code"] == "orphan_recovery_test"
