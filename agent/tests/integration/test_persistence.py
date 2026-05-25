"""Stage 4.4 DoD: 3-turn smoke against testcontainers (BIBLE §G).

End-to-end assertion of the §4.4 acceptance line:

    "3-turn conversation → ``psql`` shows 3 turns + 3 model_runs +
     ≥ 18 events + 6 MinIO objects."

We drive the :class:`TurnPersister` directly with synthetic event
sequences and assert the on-disk row counts via the real asyncpg pool
+ MinIO admin client. The LiveKit pipeline itself is exercised by the
unit suite in :mod:`tests.unit.test_persistence`; this file is the
integration counterpart that pins the DoD numbers.

Stage 4.5 extends the same 3-turn smoke with a /metrics integration
check: the same flush path that inserts the row also populates the
``callidate_turn_latency_ms`` histogram, so we read ``generate_latest()``
after the drain and assert the per-component buckets carry the 3
samples we expect (BIBLE §C.5 ``component`` cardinality contract).

Hermeticity. One :class:`PostgresContainer` + one :class:`MinioContainer`
per module, both yielded by module-scoped fixtures so the 30-second
container spin-up is amortised across every test in the file. The
schema is created via Alembic and the convo + prompt FK targets are
seeded once before any test runs.

Why a per-test conversation. Each test boots a fresh ``conversations``
row so a future test that asserts "exactly N rows" doesn't have to
truncate ``conversations`` (the §D ON DELETE CASCADE chain would
otherwise wipe seed scenarios out, which the next test would then
fail on). The trade-off: tests are not order-dependent.
"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator, Iterator
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import boto3
import pytest
import pytest_asyncio
from testcontainers.minio import MinioContainer
from testcontainers.postgres import PostgresContainer

from app.config import get_settings
from app.domain.models import Conversation
from app.domain.persistence import AudioBuffer, TurnPersister
from app.repositories.conversations import PgConversationsRepo
from app.repositories.events import PgEventsRepo
from app.repositories.failed_turns import PgFailedTurnsRepo
from app.repositories.model_runs import PgModelRunsRepo
from app.repositories.pg import PgPool, bootstrap_pool, shutdown_pool
from app.repositories.turns import PgTurnsRepo
from app.services.storage import StorageService
from tests.conftest import REQUIRED_SECRETS

# Image pins mirror the unit-level integration tests (BIBLE §C.7).
_PG_IMAGE = "postgres:16"
_MINIO_IMAGE = "minio/minio:edge"
_BUCKET = "hr-voice-recordings"

_SEED_PROMPT_HASH = sha256(b"hello prompt").hexdigest()


# =============================================================================
# Settings env — required so ``get_settings()`` resolves before bootstrap.
# =============================================================================


@pytest.fixture(scope="module")
def monkeypatch_module() -> Iterator[pytest.MonkeyPatch]:
    """Module-scoped ``MonkeyPatch`` — the pytest built-in is function-scoped."""
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def valid_env_module(monkeypatch_module: pytest.MonkeyPatch) -> None:
    """Set the six required secrets at module scope; container DSN overwrites later."""
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch_module.setenv(key, value)
    get_settings.cache_clear()


# =============================================================================
# Postgres + Alembic — same shape as ``test_repositories.py``.
# =============================================================================


def _run_alembic_upgrade(dsn_sa: str) -> None:
    """Run ``alembic upgrade head`` against the testcontainer."""
    from alembic import command
    from alembic.config import Config

    agent_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(agent_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(agent_root / "migrations"))
    os.environ["DATABASE_URL"] = dsn_sa
    command.upgrade(cfg, "head")


async def _seed_scenario_and_prompt(pool: PgPool) -> None:
    """Insert one scenario + one prompt — the FK targets for Conversation."""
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
    """Bootstrap the ``PgPool`` against the already-migrated container."""
    pool = await bootstrap_pool(get_settings())
    await _seed_scenario_and_prompt(pool)
    try:
        yield pool
    finally:
        await shutdown_pool()
        get_settings.cache_clear()


# =============================================================================
# MinIO — fresh container per module; bucket created up-front.
# =============================================================================


@pytest.fixture(scope="module")
def minio_endpoint() -> Iterator[dict[str, str]]:
    """Spin up MinIO + create the bucket the agent expects to find."""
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
    """A fresh :class:`StorageService` per test — keeps CB / retry hermetic."""
    return StorageService(
        endpoint=minio_endpoint["endpoint"],
        access_key=minio_endpoint["access_key"],
        secret_key=minio_endpoint["secret_key"],
        bucket=_BUCKET,
    )


@pytest.fixture
def admin_minio_client(minio_endpoint: dict[str, str]) -> boto3.client:
    """Out-of-band boto3 client for asserting object counts after a test."""
    return boto3.client(
        "s3",
        endpoint_url=minio_endpoint["endpoint"],
        aws_access_key_id=minio_endpoint["access_key"],
        aws_secret_access_key=minio_endpoint["secret_key"],
        region_name="us-east-1",
    )


# =============================================================================
# Per-test conversation — fresh row per test so order doesn't matter.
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


# =============================================================================
# DoD smoke test.
# =============================================================================


def _list_audio_keys(client: boto3.client, conversation_id: UUID) -> list[str]:
    """Return every MinIO key under ``audio/{conversation_id}/``."""
    prefix = f"audio/{conversation_id}/"
    response = client.list_objects_v2(Bucket=_BUCKET, Prefix=prefix)
    return [obj["Key"] for obj in response.get("Contents", [])]


@pytest.mark.asyncio(loop_scope="module")
async def test_three_turn_smoke_meets_dod_row_and_object_counts(
    pg_pool: PgPool,
    storage: StorageService,
    admin_minio_client: boto3.client,
    conversation: Conversation,
) -> None:
    """DoD §4.4: 3 turns → 3 turns + 3 model_runs + ≥ 18 events + 6 MinIO objects.

    Drives the persister directly with synthetic event sequences (no
    LiveKit; the unit suite covers the wiring) and asserts the on-disk
    row counts via SQL queries + an ``ls`` against the MinIO bucket.
    """
    persister = TurnPersister(
        pool=pg_pool,
        turns=PgTurnsRepo(pg_pool),
        events=PgEventsRepo(pg_pool),
        model_runs=PgModelRunsRepo(pg_pool),
        failed_turns=PgFailedTurnsRepo(pg_pool),
        storage=storage,
        conversation_id=conversation.id,
        prompt_hash=_SEED_PROMPT_HASH,
        model_name="gemma4:e4b",
        tester_name=conversation.tester_name,
        scenario_id="candidate_screening",
        temperature=0.6,
        top_p=0.9,
    )

    # 256 bytes of "audio" per side — Sarvam's contract test (Stage 3.2)
    # asserts ≥ 5 KB on a real cassette, but the §D ``user_audio_url``
    # column does not enforce a size; we keep this small so the test
    # stays under a couple of seconds even on a cold CI runner.
    fake_user_wav = b"\x52\x49\x46\x46" + b"\x00" * 252  # "RIFF" + padding
    fake_tts_wav = b"\x52\x49\x46\x46" + b"\xff" * 252

    for i in range(3):
        persister.on_turn_started()
        persister.on_stt_completed(
            transcript=f"turn-{i}-namaste",
            latency_ms=300 + i * 10,
            request_id=f"stt-{i}",
        )
        persister.on_llm_first_token(first_token_ms=180, request_id=f"llm-{i}")
        persister.on_llm_completed(
            response=f"turn-{i}-namaste-back",
            latency_ms=850 + i * 5,
            input_tokens=40 + i,
            output_tokens=12 + i,
            model_revision="gemma4:e4b@test-digest",
            request_id=f"llm-{i}",
        )
        persister.on_tts_first_byte(first_byte_ms=110, request_id=f"tts-{i}")
        persister.on_tts_completed(latency_ms=400 + i * 5, request_id=f"tts-{i}")
        persister.attach_user_audio(AudioBuffer(data=fake_user_wav, content_type="audio/wav"))
        persister.attach_assistant_audio(
            AudioBuffer(data=fake_tts_wav, content_type="audio/wav"),
        )
        persister.on_turn_completed()

    # Wait for the fire-and-forget flush tasks to land.
    await persister.drain(timeout_s=10.0)

    # -------------------------- Assertions: Postgres -------------------------
    async with pg_pool.acquire() as conn:
        turn_count = await conn.fetchval(
            "SELECT count(*) FROM turns WHERE conversation_id = $1",
            conversation.id,
        )
        model_run_count = await conn.fetchval(
            "SELECT count(*) FROM model_runs WHERE turn_id IN ("
            "SELECT id FROM turns WHERE conversation_id = $1)",
            conversation.id,
        )
        event_count = await conn.fetchval(
            "SELECT count(*) FROM events WHERE conversation_id = $1",
            conversation.id,
        )
        event_types = await conn.fetch(
            "SELECT type, count(*) AS n FROM events "
            "WHERE conversation_id = $1 GROUP BY type ORDER BY type",
            conversation.id,
        )
        # The §D `turns.user_audio_url` shape — pin one row for sanity.
        sample_turn = await conn.fetchrow(
            "SELECT user_audio_url, tts_audio_url, user_transcript, llm_response, "
            "stt_latency_ms, llm_latency_ms, tts_latency_ms, total_latency_ms "
            "FROM turns WHERE conversation_id = $1 ORDER BY turn_index LIMIT 1",
            conversation.id,
        )

    assert turn_count == 3, f"expected 3 turns, got {turn_count}"
    assert model_run_count == 3, f"expected 3 model_runs, got {model_run_count}"
    assert event_count >= 18, f"expected ≥ 18 events, got {event_count}"

    # Each canonical event type fires 3× (once per turn).
    event_count_by_type = {row["type"]: row["n"] for row in event_types}
    for ev_type in (
        "stt.started",
        "stt.completed",
        "llm.first_token",
        "llm.completed",
        "tts.first_byte",
        "tts.completed",
        "turn.completed",
    ):
        assert (
            event_count_by_type.get(ev_type, 0) == 3
        ), f"expected 3× {ev_type}, got {event_count_by_type.get(ev_type, 0)}"

    # Row contents are sane on at least one turn.
    assert sample_turn is not None
    assert sample_turn["user_transcript"] == "turn-0-namaste"
    assert sample_turn["llm_response"] == "turn-0-namaste-back"
    assert sample_turn["stt_latency_ms"] == 300
    assert sample_turn["llm_latency_ms"] == 850
    assert sample_turn["tts_latency_ms"] == 400
    assert sample_turn["total_latency_ms"] is not None
    assert sample_turn["user_audio_url"] == f"audio/{conversation.id}/0/user.wav"
    assert sample_turn["tts_audio_url"] == f"audio/{conversation.id}/0/assistant.wav"

    # -------------------------- Assertions: MinIO ----------------------------
    keys = sorted(_list_audio_keys(admin_minio_client, conversation.id))
    assert len(keys) == 6, f"expected 6 MinIO objects, got {len(keys)}: {keys}"
    expected = sorted(
        [
            f"audio/{conversation.id}/{i}/{side}.wav"
            for i in range(3)
            for side in ("user", "assistant")
        ],
    )
    assert keys == expected

    # -------------------------- Assertions: /metrics -------------------------
    # Phase 4.5 — the same flush path also pushes samples into the
    # ``callidate_turn_latency_ms`` histogram for each of the 4
    # components named in BIBLE §C.5. Reading ``generate_latest()`` is
    # the same code path ``/metrics`` serves to the Prometheus scraper,
    # so this assertion exercises the exposition + the persister wiring
    # in one shot. Buckets are cumulative; the ``+Inf`` count is the
    # total sample count for the label set.
    #
    # Prometheus exposition orders labels alphabetically (``component,
    # le, scenario``) — we parse the label string into a dict rather
    # than rely on positional matching so a reorder doesn't break the
    # gate.
    from prometheus_client import generate_latest

    metrics_text = generate_latest().decode("utf-8")
    line_re = re.compile(
        r"^callidate_turn_latency_ms_bucket\{(?P<labels>[^}]*)\}\s+(?P<count>[\d.eE+\-]+)\s*$",
        re.MULTILINE,
    )
    label_re = re.compile(r'(\w+)="([^"]*)"')
    for component in ("stt", "llm", "tts", "total"):
        observed = 0.0
        for m in line_re.finditer(metrics_text):
            labels = dict(label_re.findall(m.group("labels")))
            if (
                labels.get("component") == component
                and labels.get("scenario") == "candidate_screening"
                and labels.get("le") == "+Inf"
            ):
                observed = float(m.group("count"))
                break
        assert observed >= 3, (
            f"expected ≥ 3 {component} samples for scenario=candidate_screening, " f"got {observed}"
        )
