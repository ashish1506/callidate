"""Repository roundtrip + soft-delete + cursor pagination (BIBLE §C.7).

A single hermetic ``PostgresContainer`` per module hosts every test below.
The module fixture:

  1. boots Postgres 16,
  2. runs the Alembic baseline (``0001_initial.py``) against it,
  3. bootstraps the ``PgPool``,
  4. seeds one scenario + one prompt (FK targets for ``conversations``),
  5. yields the pool to the test body,
  6. tears down both the pool and the container.

Hermeticity: every test truncates the convo + telemetry sub-trees before
it runs so order is irrelevant. Truncation cascades into ``turns`` /
``turn_feedback`` / ``events`` via the §D ``ON DELETE CASCADE`` FK chain,
so a single truncate on ``conversations`` is sufficient for that sub-tree;
``scenarios`` and ``prompt_versions`` are preserved across tests as the
seed targets.

DoD covered:

  * roundtrip: create a Conversation, read it back, fields equal.
  * soft-delete: flip ``deleted_at``, ``get_by_id`` now returns None.
  * cursor pagination: 5 conversations, page size 2 → three keyset pages
    with stable order and a clean terminator.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from testcontainers.postgres import PostgresContainer

from app.config import get_settings
from app.domain.models import (
    Conversation,
    Event,
    Feedback,
    PromptVersion,
    Scenario,
    Turn,
)
from app.repositories.conversations import PgConversationsRepo
from app.repositories.events import PgEventsRepo
from app.repositories.feedback import PgFeedbackRepo
from app.repositories.pg import (
    PgPool,
    bootstrap_pool,
    shutdown_pool,
)
from app.repositories.prompts import PgPromptsRepo
from app.repositories.scenarios import PgScenariosRepo
from app.repositories.turns import PgTurnsRepo
from tests.conftest import REQUIRED_SECRETS

# Image pin — same major as BIBLE §B.1 (Postgres 16). Bumping major in
# tests without a matching prod bump would silently mask compat issues.
_PG_IMAGE = "postgres:16"

# Convo sub-tree gets truncated between tests; ``scenarios`` and
# ``prompt_versions`` are kept (seed-style) so the FKs always resolve.
_TABLES_TO_TRUNCATE = (
    "events",
    "model_runs",
    "turn_feedback",
    "turns",
    "conversations",
    "failed_turns",
    "audit_log",
)


# =============================================================================
# Module-scoped env setup — runs before the container fixture so
# ``get_settings()`` resolves the moment the pool is bootstrapped.
# =============================================================================


@pytest.fixture(scope="module")
def monkeypatch_module() -> Iterator[pytest.MonkeyPatch]:
    """Module-scoped ``MonkeyPatch`` — the pytest built-in is function-scoped.

    Hand-rolled so the env vars set by ``valid_env_module`` survive
    across every test in the module.
    """
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def valid_env_module(monkeypatch_module: pytest.MonkeyPatch) -> None:
    """Module-scoped sibling of the function-scoped ``valid_env`` in conftest.

    Sets the same six required secrets so ``get_settings()`` resolves; the
    DSN is overwritten by ``pg_pool`` below once the container is up.
    """
    for key, value in REQUIRED_SECRETS.items():
        monkeypatch_module.setenv(key, value)
    get_settings.cache_clear()


# =============================================================================
# Container + pool — one per module.
# =============================================================================


def _run_alembic_upgrade(dsn_sa: str) -> None:
    """Run ``alembic upgrade head`` against the testcontainer.

    Resolves ``alembic.ini`` relative to the ``agent/`` package root so
    the test passes whether pytest is launched from ``agent/`` or the
    repo root. ``DATABASE_URL`` is set so ``migrations/env.py`` picks
    up the container's DSN.
    """
    from alembic import command
    from alembic.config import Config

    # __file__ is …/agent/tests/integration/test_repositories.py
    agent_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(agent_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(agent_root / "migrations"))
    os.environ["DATABASE_URL"] = dsn_sa
    command.upgrade(cfg, "head")


_SEED_PROMPT_HASH = sha256(b"hello prompt").hexdigest()


async def _seed_scenario_and_prompt(pool: PgPool) -> None:
    """Insert the four seeded scenarios + one prompt — the FK targets for Conversation.

    All four ``scenarios.id`` rows from ``db/seed.sql`` are populated so a
    new test can pin a prompt to any scenario without inventing a fresh
    seed each time. ``candidate_screening`` keeps the historical name
    ("Candidate screening" — note the casing) so the
    ``test_scenarios_repo_returns_seeded_row`` assertion that already pins
    that exact string continues to hold.
    """
    async with pool.acquire() as conn:
        for scenario_id, name in (
            ("candidate_screening", "Candidate screening"),
            ("employee_query", "Employee query"),
            ("onboarding", "Onboarding"),
            ("exit_interview", "Exit interview"),
        ):
            await conn.execute(
                "INSERT INTO scenarios (id, name, prompt_path) "
                "VALUES ($1, $2, $3) ON CONFLICT (id) DO NOTHING",
                scenario_id,
                name,
                f"prompts/{scenario_id}.md",
            )
        await conn.execute(
            "INSERT INTO prompt_versions (hash, scenario_id, content) "
            "VALUES ($1, $2, $3) ON CONFLICT (hash) DO NOTHING",
            _SEED_PROMPT_HASH,
            "candidate_screening",
            "hello prompt",
        )


@pytest.fixture(scope="module")
def postgres_container(valid_env_module: None) -> Iterator[str]:
    """Boot Postgres 16 + run Alembic upgrade; yield the SQLAlchemy DSN.

    Sync on purpose: Alembic's ``env.py`` calls ``asyncio.run`` to drive
    the migration, and ``asyncio.run`` refuses to nest inside a running
    event loop. Running this fixture *before* the async pool fixture
    means the migration spins up its own short-lived loop while no
    outer one is active.

    ``driver="asyncpg"`` makes ``get_connection_url`` emit a SQLAlchemy
    DSN with the ``+asyncpg`` driver tag — that's exactly what the
    production config layer hands ``bootstrap_pool``, so the test
    exercises the same DSN-stripping path.
    """
    with PostgresContainer(_PG_IMAGE, driver="asyncpg") as pg:
        dsn_sa = pg.get_connection_url()
        os.environ["DATABASE_URL"] = dsn_sa
        get_settings.cache_clear()
        _run_alembic_upgrade(dsn_sa)
        yield dsn_sa


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pg_pool(postgres_container: str) -> AsyncIterator[PgPool]:
    """Bootstrap the ``PgPool`` against the already-migrated container."""
    pool = await bootstrap_pool(get_settings())
    await _seed_scenario_and_prompt(pool)
    try:
        yield pool
    finally:
        await shutdown_pool()
        get_settings.cache_clear()


@pytest_asyncio.fixture(loop_scope="module")
async def clean_tables(pg_pool: PgPool) -> None:
    """Truncate the convo + telemetry sub-trees before every test."""
    async with pg_pool.acquire() as conn:
        await conn.execute(
            "TRUNCATE TABLE " + ", ".join(_TABLES_TO_TRUNCATE) + " RESTART IDENTITY CASCADE"
        )


# =============================================================================
# Sample-row helpers.
# =============================================================================


def _new_conversation(
    *,
    tester_name: str = "alice",
    scenario_id: str = "candidate_screening",
) -> Conversation:
    """Build a fresh ``Conversation`` with the all-zeros ``id`` sentinel.

    ``PgConversationsRepo.create`` interprets ``UUID(int=0)`` as "let the
    DB pick the UUID", which is the production path; the alternative
    (passing a generated UUID) is exercised by the idempotency test in
    Phase 5, not here.
    """
    return Conversation(
        id=UUID(int=0),
        scenario_id=scenario_id,
        tester_name=tester_name,
        model_version="gemma4:e4b",
        prompt_version=_SEED_PROMPT_HASH,
    )


# =============================================================================
# Tests — every async test pins ``loop_scope="module"`` so they share the
# pool fixture's event loop.
# =============================================================================


@pytest.mark.asyncio(loop_scope="module")
async def test_conversation_roundtrip_returns_inserted_row(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """DoD: insert a Conversation → read by id → fields match.

    The §D defaults (``id``, ``started_at``, ``include_in_training``)
    are filled by the DB; we assert they came back in the read.
    """
    repo = PgConversationsRepo(pg_pool)

    created = await repo.create(_new_conversation(tester_name="alice"))
    assert created.id != UUID(int=0), "DB must populate uuid_generate_v4"
    assert created.started_at is not None, "DB default NOW() must populate"

    fetched = await repo.get_by_id(created.id)
    assert fetched is not None
    assert fetched.id == created.id
    assert fetched.tester_name == "alice"
    assert fetched.scenario_id == "candidate_screening"
    assert fetched.model_version == "gemma4:e4b"
    assert fetched.prompt_version == _SEED_PROMPT_HASH
    assert fetched.include_in_training is True
    # tenant_id falls back to the §D default tenant.
    assert fetched.tenant_id == UUID("00000000-0000-0000-0000-000000000000")


@pytest.mark.asyncio(loop_scope="module")
async def test_conversation_soft_delete_hides_row_from_get(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """``soft_delete`` flips ``deleted_at``; subsequent ``get_by_id`` is None.

    DoD: soft-delete + cursor pagination must respect ``deleted_at IS NULL``.
    """
    repo = PgConversationsRepo(pg_pool)
    created = await repo.create(_new_conversation(tester_name="bob"))

    ok = await repo.soft_delete(created.id)
    assert ok is True

    fetched = await repo.get_by_id(created.id)
    assert fetched is None, "soft-deleted row must be invisible to get_by_id"

    # Calling soft_delete again on the already-deleted row returns False.
    ok_again = await repo.soft_delete(created.id)
    assert ok_again is False


@pytest.mark.asyncio(loop_scope="module")
async def test_conversation_cursor_pagination_returns_stable_keyset_pages(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """DoD: cursor pagination walks 5 rows in 3 pages of size 2 cleanly.

    Insertion order is the natural ``started_at`` order (each insert
    bumps NOW); the repo sorts ``DESC`` so the *last inserted* row comes
    out first.
    """
    repo = PgConversationsRepo(pg_pool)
    created_ids = []
    for i in range(5):
        created = await repo.create(_new_conversation(tester_name=f"t{i}"))
        created_ids.append(created.id)

    expected_order = list(reversed(created_ids))

    page1, cursor1 = await repo.list_cursor(None, limit=2)
    page2, cursor2 = await repo.list_cursor(cursor1, limit=2)
    page3, cursor3 = await repo.list_cursor(cursor2, limit=2)

    assert [c.id for c in page1] == expected_order[0:2]
    assert [c.id for c in page2] == expected_order[2:4]
    assert [c.id for c in page3] == expected_order[4:5]
    assert cursor1 is not None
    assert cursor2 is not None
    assert cursor3 is None, "Last page must signal completion with cursor=None"


@pytest.mark.asyncio(loop_scope="module")
async def test_conversation_cursor_pagination_filters_soft_deleted_rows(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """A soft-deleted conversation must not appear in any page."""
    repo = PgConversationsRepo(pg_pool)
    keep = await repo.create(_new_conversation(tester_name="keep"))
    drop = await repo.create(_new_conversation(tester_name="drop"))

    await repo.soft_delete(drop.id)

    page, cursor = await repo.list_cursor(None, limit=10)
    ids = [c.id for c in page]
    assert keep.id in ids
    assert drop.id not in ids
    assert cursor is None


@pytest.mark.asyncio(loop_scope="module")
async def test_conversation_cursor_pagination_applies_filter(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """``filters={'tester_name': 'alice'}`` keeps only Alice's rows."""
    repo = PgConversationsRepo(pg_pool)
    await repo.create(_new_conversation(tester_name="alice"))
    await repo.create(_new_conversation(tester_name="bob"))
    await repo.create(_new_conversation(tester_name="alice"))

    page, _ = await repo.list_cursor(
        None,
        limit=10,
        filters={"tester_name": "alice"},
    )
    assert len(page) == 2
    assert all(c.tester_name == "alice" for c in page)


# -----------------------------------------------------------------------------
# Sibling-repo roundtrips — one terse check each so a future schema drift
# (renamed column, dropped FK) trips one of these long before it hits prod.
# -----------------------------------------------------------------------------


@pytest.mark.asyncio(loop_scope="module")
async def test_scenarios_repo_returns_seeded_row(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    repo = PgScenariosRepo(pg_pool)
    scenario = await repo.get_by_id("candidate_screening")
    assert scenario is not None
    assert isinstance(scenario, Scenario)
    assert scenario.name == "Candidate screening"


@pytest.mark.asyncio(loop_scope="module")
async def test_prompts_repo_upsert_is_idempotent_on_hash(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    repo = PgPromptsRepo(pg_pool)
    h = sha256(b"new prompt").hexdigest()
    pv = PromptVersion(hash=h, scenario_id="candidate_screening", content="new prompt")

    first = await repo.upsert(pv)
    second = await repo.upsert(pv)

    assert first.hash == second.hash == h
    assert first.created_at == second.created_at


@pytest.mark.asyncio(loop_scope="module")
async def test_turns_repo_roundtrip_links_to_conversation(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    conv_repo = PgConversationsRepo(pg_pool)
    turns_repo = PgTurnsRepo(pg_pool)

    convo = await conv_repo.create(_new_conversation())
    turn = await turns_repo.create(
        Turn(
            id=UUID(int=0),
            conversation_id=convo.id,
            turn_index=0,
            user_transcript="namaste",
        )
    )
    assert turn.id != UUID(int=0)

    fetched_turns = await turns_repo.list_for_conversation(convo.id)
    assert len(fetched_turns) == 1
    assert fetched_turns[0].user_transcript == "namaste"


@pytest.mark.asyncio(loop_scope="module")
async def test_feedback_repo_upsert_overwrites_same_source(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    conv_repo = PgConversationsRepo(pg_pool)
    turns_repo = PgTurnsRepo(pg_pool)
    fb_repo = PgFeedbackRepo(pg_pool)

    convo = await conv_repo.create(_new_conversation())
    turn = await turns_repo.create(Turn(id=UUID(int=0), conversation_id=convo.id, turn_index=0))

    first = await fb_repo.upsert_for_source(
        Feedback(id=UUID(int=0), turn_id=turn.id, source="tester", rating=1)
    )
    second = await fb_repo.upsert_for_source(
        Feedback(id=UUID(int=0), turn_id=turn.id, source="tester", rating=-1)
    )

    # Same id (UPSERT, not insert) but rating changed.
    assert first.id == second.id
    assert second.rating == -1


@pytest.mark.asyncio(loop_scope="module")
async def test_upsert_feedback_kwarg_variant_keeps_cardinality_at_one(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """PROMPTS 5.7 DoD: resubmitting tester feedback on the same turn UPDATEs
    the row in place — count stays 1, ``updated_at`` advances, and a tester
    + admin pair on the same turn lives as two distinct rows.

    Pins the loose-kwarg ``upsert_feedback`` surface used by the new
    ``/api/v1/admin/feedback`` handler — not the dataclass variant which
    is already covered above.
    """
    conv_repo = PgConversationsRepo(pg_pool)
    turns_repo = PgTurnsRepo(pg_pool)
    fb_repo = PgFeedbackRepo(pg_pool)

    convo = await conv_repo.create(_new_conversation())
    turn = await turns_repo.create(Turn(id=UUID(int=0), conversation_id=convo.id, turn_index=0))

    first = await fb_repo.upsert_feedback(
        turn_id=turn.id,
        source="tester",
        rating=-1,
        corrected_text="original correction",
    )
    second = await fb_repo.upsert_feedback(
        turn_id=turn.id,
        source="tester",
        rating=-1,
        corrected_text="updated correction",
    )

    assert first.id == second.id  # same row, UPSERT-on-update path
    assert second.corrected_text == "updated correction"
    assert second.updated_at is not None
    assert first.updated_at is not None
    assert second.updated_at >= first.updated_at

    # Only one live tester row exists for this turn.
    tester_rows = await fb_repo.get_for_turn(turn.id, source="tester")
    assert len(tester_rows) == 1

    # Admin-source row coexists alongside the tester row — different
    # values of the partial unique index ``(turn_id, source)``.
    admin_row = await fb_repo.upsert_feedback(
        turn_id=turn.id,
        source="admin",
        reviewer_id="user-42",
        rating=1,
        tag="good",
    )
    assert admin_row.id != first.id
    both = await fb_repo.get_for_turn(turn.id)
    assert {r.source for r in both} == {"tester", "admin"}
    assert len(both) == 2


@pytest.mark.asyncio(loop_scope="module")
async def test_events_repo_jsonb_payload_roundtrips_as_dict(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """The connection-init JSONB codec means ``payload`` is a Python dict
    on the way in and on the way out — no manual ``json.dumps`` at the
    call site."""
    conv_repo = PgConversationsRepo(pg_pool)
    events_repo = PgEventsRepo(pg_pool)
    convo = await conv_repo.create(_new_conversation())

    payload = {"latency_ms": 123, "nested": {"k": "v"}}
    event = await events_repo.append(
        Event(
            id=UUID(int=0),
            type="stt.completed",
            conversation_id=convo.id,
            payload=payload,
        )
    )
    assert event.payload == payload

    events = await events_repo.list_for_conversation(convo.id)
    assert len(events) == 1
    assert events[0].payload == payload


@pytest.mark.asyncio(loop_scope="module")
async def test_get_by_id_returns_none_for_missing_uuid(
    pg_pool: PgPool,
    clean_tables: None,
) -> None:
    """Missing rows surface as ``None``, not exceptions (BIBLE §C.2 envelope
    decisions live at the API boundary)."""
    repo = PgConversationsRepo(pg_pool)
    assert await repo.get_by_id(uuid4()) is None


# =============================================================================
# Phase 7.1 — PromptRegistry: edit a prompt file → restart → new hash row.
# =============================================================================


@pytest.mark.asyncio(loop_scope="module")
async def test_prompt_registry_bootstrap_writes_row_per_on_disk_prompt(
    pg_pool: PgPool,
    clean_tables: None,
    tmp_path: Path,
) -> None:
    """A fresh ``bootstrap`` upserts one ``prompt_versions`` row per ``*.md`` file.

    The registry walks ``prompts_dir/*.md`` and content-addresses every
    file by sha256. Pinning the per-file row + the sha256 shape protects
    against a regression that started hashing the *filename* (no content
    change → unchanged hash → silent prompt rot in production).
    """
    from app.services.prompt_registry import PromptRegistry

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "candidate_screening.md").write_text(
        "screening v1\n",
        encoding="utf-8",
    )
    (prompts_dir / "exit_interview.md").write_text(
        "exit v1\n",
        encoding="utf-8",
    )

    repo = PgPromptsRepo(pg_pool)
    registry = PromptRegistry(prompts_dir=prompts_dir, prompts=repo)
    await registry.bootstrap()

    screening = await registry.load("candidate_screening")
    assert screening.content == "screening v1\n"
    assert screening.hash == sha256(b"screening v1\n").hexdigest()
    assert screening.scenario_id == "candidate_screening"

    exit_interview = await registry.load("exit_interview")
    assert exit_interview.content == "exit v1\n"
    assert exit_interview.scenario_id == "exit_interview"

    # Both rows are queryable by hash — that's the §D FK target the
    # ``conversations.prompt_version`` column refers to.
    by_hash = await repo.get_by_hash(screening.hash)
    assert by_hash is not None
    assert by_hash.content == "screening v1\n"


@pytest.mark.asyncio(loop_scope="module")
async def test_prompt_registry_reseed_after_edit_keeps_old_hash_resolvable(
    pg_pool: PgPool,
    clean_tables: None,
    tmp_path: Path,
) -> None:
    """DoD: edit a prompt → re-bootstrap → new row, old hash still resolves.

    Drives the §F Phase 7.1 acceptance line: after editing a prompt file
    and "restarting the agent" (a second ``await registry.bootstrap()``
    inside the test), ``SELECT count(*) FROM prompt_versions WHERE
    scenario_id='exit_interview'`` must increment — *and* the original
    hash must remain queryable through ``get_by_hash`` so a conversation
    that pinned the old hash can still resolve its system prompt
    verbatim.
    """
    from app.services.prompt_registry import PromptRegistry

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    prompt_file = prompts_dir / "exit_interview.md"
    prompt_file.write_text("v1 content\n", encoding="utf-8")

    repo = PgPromptsRepo(pg_pool)
    registry = PromptRegistry(prompts_dir=prompts_dir, prompts=repo)
    await registry.bootstrap()

    first = await registry.load("exit_interview")
    v1_hash = sha256(b"v1 content\n").hexdigest()
    assert first.hash == v1_hash

    # Baseline row count for this scenario. ``prompt_versions`` is *not*
    # in ``_TABLES_TO_TRUNCATE`` (it's seed-style data) so a prior test
    # may already have inserted other ``exit_interview`` rows. Pinning
    # the *delta* (``after == before + 1``) sidesteps that ordering
    # dependence while still proving the §F Phase 7.1 DoD assertion.
    async with pg_pool.acquire() as conn:
        before = await conn.fetchval(
            "SELECT count(*) FROM prompt_versions WHERE scenario_id = $1",
            "exit_interview",
        )
    assert before >= 1, "first bootstrap must have inserted at least one row"

    # Edit the prompt and re-bootstrap (the "agent restart" half of the
    # DoD). A fresh registry instance also covers the cache-swap path
    # exercised by the production boot, not just the same instance's
    # in-memory map.
    prompt_file.write_text("v2 content\n", encoding="utf-8")
    registry_two = PromptRegistry(prompts_dir=prompts_dir, prompts=repo)
    await registry_two.bootstrap()

    second = await registry_two.load("exit_interview")
    v2_hash = sha256(b"v2 content\n").hexdigest()
    assert second.hash == v2_hash
    assert second.hash != first.hash
    assert second.content == "v2 content\n"

    # Row count incremented for this scenario.
    async with pg_pool.acquire() as conn:
        after = await conn.fetchval(
            "SELECT count(*) FROM prompt_versions WHERE scenario_id = $1",
            "exit_interview",
        )
    assert after == before + 1

    # The old hash is *still* in the table — a prior ``conversations``
    # row pinned to ``v1_hash`` would resolve its original content
    # through the §D FK, which is the property that lets us replay old
    # conversations verbatim.
    old = await repo.get_by_hash(v1_hash)
    assert old is not None
    assert old.content == "v1 content\n"

    new = await repo.get_by_hash(v2_hash)
    assert new is not None
    assert new.content == "v2 content\n"


@pytest.mark.asyncio(loop_scope="module")
async def test_prompt_registry_load_raises_for_unknown_scenario(
    pg_pool: PgPool,
    clean_tables: None,
    tmp_path: Path,
) -> None:
    """``load`` on an id with no ``*.md`` raises rather than returning ``None``.

    A missing prompt file is a boot-time configuration error — silently
    falling back to None would let the agent reach ``Agent(instructions=
    None)`` and run with an unconfigured system prompt, which is the
    failure mode this raise prevents.
    """
    from app.services.prompt_registry import PromptRegistry, PromptRegistryError

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "candidate_screening.md").write_text("only one", encoding="utf-8")

    repo = PgPromptsRepo(pg_pool)
    registry = PromptRegistry(prompts_dir=prompts_dir, prompts=repo)
    await registry.bootstrap()

    with pytest.raises(PromptRegistryError):
        await registry.load("does_not_exist")
