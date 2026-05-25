"""In-memory scenarios catalog for Phase 4.3 (BIBLE §A, §D.1).

Phase 4.4 (per-turn persistence) is the first stage that genuinely needs
asyncpg inside the LiveKit child process — until then, the only scenario
read the agent does is the one-shot "scenario → (speaker, pace, prompt
path)" lookup at session start, against four rows that are *seed data*
written once by ``db/seed.sql``. Bootstrapping an asyncpg pool inside
every job's child process (``JobExecutorType.PROCESS``) just to read four
unchanging rows is wasteful, so 4.3 ships an in-memory catalog whose
contents mirror ``db/seed.sql`` byte-for-byte. The next stage can swap
``ScenariosCatalog`` for :class:`app.repositories.scenarios.PgScenariosRepo`
without touching the entrypoint — the surface (``async get(id)``) is
intentionally identical to the repo's ``get_by_id``.

Drift guard:

  * The four rows below are kept in lock-step with ``db/seed.sql``. If you
    edit one, edit the other in the same commit. A future Phase 4.4 unit
    test can assert the catalog rows match a parsed ``db/seed.sql`` to
    make the drift a CI failure.
  * The fallback resolution order — participant attributes → participant
    metadata (JSON) → room metadata (JSON) → room name match → default —
    lives in :func:`resolve_scenario_id` so the agent and (future) web
    tooling share one parser.

Citations:
    * BIBLE §A           — four HR scenarios + Hinglish posture.
    * BIBLE §D.1         — ``scenarios`` schema (column names + defaults).
    * ``db/seed.sql``    — speaker/pace mapping per scenario.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from livekit import rtc

from app.domain.models import Scenario

__all__ = [
    "DEFAULT_SCENARIO_ID",
    "ScenariosCatalog",
    "resolve_scenario_id",
]


# Default when the room exposes no scenario hint (Phase 4.3 manual-test
# path). Phase 5's web ``/api/v1/token`` always supplies one, so this only
# ever fires for ad-hoc CLI joins (``livekit-cli join-room``).
DEFAULT_SCENARIO_ID = "candidate_screening"


# Mirrors ``db/seed.sql``. Decimal for ``default_pace`` matches the §D.1
# NUMERIC column type so a future PgScenariosRepo swap has bit-identical
# values flowing through the call site.
_SEED_ROWS: tuple[Scenario, ...] = (
    Scenario(
        id="candidate_screening",
        name="Candidate Screening",
        description=(
            "Initial HR conversation with a job candidate — " "competency and culture-fit signals."
        ),
        prompt_path="prompts/candidate_screening.md",
        default_speaker="aditya",
        default_pace=Decimal("1.00"),
    ),
    Scenario(
        id="employee_query",
        name="Employee Query",
        description=("HR helpdesk: policy lookups, payroll questions, " "benefits walk-throughs."),
        prompt_path="prompts/employee_query.md",
        default_speaker="priya",
        default_pace=Decimal("1.00"),
    ),
    Scenario(
        id="onboarding",
        name="Onboarding",
        description="Day-one welcome and orientation for a new joiner.",
        prompt_path="prompts/onboarding.md",
        default_speaker="neha",
        default_pace=Decimal("1.00"),
    ),
    Scenario(
        id="exit_interview",
        name="Exit Interview",
        description=(
            "Structured offboarding conversation capturing leave " "reasons and feedback."
        ),
        prompt_path="prompts/exit_interview.md",
        default_speaker="priya",
        default_pace=Decimal("1.00"),
    ),
)


class ScenariosCatalog:
    """``async get(scenario_id) -> Scenario | None`` over a frozen in-memory map.

    Shape matches :meth:`app.repositories.scenarios.PgScenariosRepo.get_by_id`
    so Phase 4.4 can replace this catalog with the asyncpg-backed repo by
    swapping the constructor — the call site
    (``await catalog.get(scenario_id)``) does not change.

    A sync companion (``get_sync``, ``ids``) is exposed because the
    Sarvam TTS speaker_resolver contract is synchronous; both surfaces
    read the same frozen map, so 4.4's swap-in repo only needs to keep
    the async surface stable (the sync one collapses to a cached lookup
    against the seed list).
    """

    __slots__ = ("_rows",)

    def __init__(self) -> None:
        self._rows: dict[str, Scenario] = {s.id: s for s in _SEED_ROWS}

    async def get(self, scenario_id: str) -> Scenario | None:
        """Return the seeded :class:`Scenario` or ``None`` if id is unknown."""
        return self._rows.get(scenario_id)

    def get_sync(self, scenario_id: str) -> Scenario | None:
        """Synchronous ``get`` — used by sync callbacks (e.g. TTS speaker_resolver)."""
        return self._rows.get(scenario_id)

    @property
    def ids(self) -> frozenset[str]:
        """Frozen set of seeded scenario ids — cheap to use in resolver fallbacks."""
        return frozenset(self._rows.keys())

    async def list_active(self) -> list[Scenario]:
        """Return all seeded scenarios — order matches ``db/seed.sql``."""
        return list(self._rows.values())


# -----------------------------------------------------------------------------
# Scenario-id resolution from a LiveKit room.
# -----------------------------------------------------------------------------


def _parse_json_dict(raw: str | None) -> dict[str, Any] | None:
    """Best-effort decode of ``raw`` as a JSON object.

    Both participant.metadata and room.metadata are free-form ``str`` fields
    on the LiveKit wire — operators sometimes put plain text in them. We
    accept JSON dicts and silently skip anything else so a mis-shaped
    metadata blob does not crash a job.
    """
    if not raw:
        return None
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def resolve_scenario_id(room: rtc.Room, *, known_ids: frozenset[str]) -> str:
    """Pick the scenario id this room is for — falls back to the room name.

    Resolution order (first hit wins):

      1. Any remote participant's ``attributes["scenario_id"]`` — Phase 5's
         ``/api/v1/token`` sets this so the value is typed (``dict[str,str]``)
         and matches LiveKit's recommended path for per-participant context.
      2. Any remote participant's ``metadata`` decoded as a JSON dict
         carrying ``scenario_id`` — the form the PROMPTS §4.3 brief shows.
      3. ``room.metadata`` decoded as a JSON dict carrying ``scenario_id`` —
         a room-level alternative for tooling that mints the room before
         issuing tokens.
      4. ``room.name`` itself if it equals one of the four seed ids — this
         is the Phase 4.3 "room name fallback" the brief calls out, so an
         operator can ``livekit-cli join-room --name=onboarding`` and the
         agent picks the right voice without any metadata wiring.
      5. :data:`DEFAULT_SCENARIO_ID` otherwise.

    ``known_ids`` is supplied by the caller so the fallback never returns a
    scenario id that the catalog will then immediately reject. The set is
    cheap to construct from ``ScenariosCatalog`` at boot.
    """
    for participant in room.remote_participants.values():
        attributes = getattr(participant, "attributes", None)
        if attributes:
            candidate = attributes.get("scenario_id")
            if isinstance(candidate, str) and candidate in known_ids:
                return candidate

        meta = _parse_json_dict(getattr(participant, "metadata", None))
        if meta:
            candidate = meta.get("scenario_id")
            if isinstance(candidate, str) and candidate in known_ids:
                return candidate

    room_meta = _parse_json_dict(getattr(room, "metadata", None))
    if room_meta:
        candidate = room_meta.get("scenario_id")
        if isinstance(candidate, str) and candidate in known_ids:
            return candidate

    room_name = getattr(room, "name", "") or ""
    if room_name in known_ids:
        return room_name

    return DEFAULT_SCENARIO_ID
