"""Dead-letter routing: DB first, JSONL fallback, periodic reconciler (Stage 4.6).

BIBLE §C.2 closes the persistence story with one sentence — *"Never lose a
turn."* The §C.2 dead-letter pipeline therefore has two sinks layered in
priority order, and a janitor that drains the second back into the first:

  1. **Primary sink — ``failed_turns`` table** (BIBLE §D.8). The standard
     write path for a turn that exhausted retries on STT / LLM / TTS /
     persist. The :class:`PgFailedTurnsRepo` insert is the same row shape
     the admin dashboard reads from in Phase 6.

  2. **Fallback sink — append-only JSONL** at
     ``/var/log/callidate/failed_turns.jsonl`` (BIBLE §H.3 — the
     Postgres "disk full / connection drop / pool exhausted" play). One
     row per line, the same field set as ``failed_turns``. Mounted as a
     Docker volume so a container restart doesn't drop the queue.

  3. **Reconciler** — :class:`DeadLetterReconciler`. Every
     ``dead_letter_reconcile_interval_s`` seconds, drain the JSONL file
     and try to insert each line into the DB. Successes vanish from
     disk; failures (DB still down) are re-written so the next tick
     retries them. Order is preserved best-effort but not guaranteed —
     dead-letter is forensic telemetry, not a FIFO queue.

Design notes:

  * **The router implements the same ``append`` shape as
    :class:`FailedTurnsRepo`** so the :class:`TurnPersister` doesn't have
    to know there's a fallback — call sites that already invoke
    ``failed_turns.append(...)`` keep working unchanged. The router
    catches *any* exception from the underlying repo (BIBLE §H.3's
    failure modes are broad: ``InterfaceError`` for pool drops,
    ``PostgresError`` for server errors, ``OSError`` for sockets,
    ``TimeoutError`` for statement timeouts). A broad catch is the right
    blast radius for "DB sink is unreachable, write to disk instead".

  * **JSONL writes use ``asyncio.to_thread`` under an ``asyncio.Lock``**
    so two coroutines can't interleave their appends and corrupt a
    line. The lock is *not* a process-level lock — multiple agent
    processes writing to the same volume would still race, but the
    BIBLE §B.1 v1-local topology has exactly one agent container
    sharing the volume so that race is OOS for this stage.

  * **Crash-safe rotate**. Reconciler atomically renames
    ``failed_turns.jsonl`` → ``failed_turns.jsonl.processing``, then
    drains. A crash mid-reconcile leaves the ``.processing`` sidecar
    intact; the next tick reads it back, so lines are never lost.

Citations:
    * BIBLE §C.2  — dead-letter contract ("never lose a turn").
    * BIBLE §C.5  — FAILED_TURNS counter incremented per dead-lettered turn.
    * BIBLE §D.8  — ``failed_turns`` schema (the row shape JSONL mirrors).
    * BIBLE §H.3  — Postgres failure modes the fallback insulates against.
    * PROMPTS §4.6 — task spec (JSONL path, 60 s reconciler, integration test).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog

from app.domain.models import DEFAULT_TENANT_ID, FailedTurn

__all__ = [
    "DEFAULT_JSONL_PATH",
    "DeadLetterReconciler",
    "DeadLetterRouter",
    "JsonlFallbackSink",
    "ReconcileResult",
    "failed_turn_from_jsonl",
    "failed_turn_to_jsonl",
]


_log = structlog.get_logger("app.domain.dead_letter")

# BIBLE §C.2 + PROMPTS §4.6 — the canonical on-disk fallback path. The Docker
# Compose ``agent`` service mounts a named volume here so a container restart
# survives the queue.
DEFAULT_JSONL_PATH = Path("/var/log/callidate/failed_turns.jsonl")

# Suffix for the rotated sidecar during a reconcile tick. Keeping the suffix
# as a sibling of the live file (same parent dir) means a partial drain after
# a crash is recoverable by the next tick — see ``_rotate_to_processing``.
_PROCESSING_SUFFIX = ".processing"

# Sentinel key inside ``raw_payload`` that preserves the original failure
# timestamp through the JSONL → DB round-trip. The §D.8 ``created_at`` column
# is auto-set by Postgres on insert; without this echo the reconciled row
# would carry the *reconcile* time, not the *failure* time. Phase 6's admin
# dashboard reads from here.
_RAW_PAYLOAD_FAILED_AT_KEY = "__dead_letter_failed_at"


# =============================================================================
# JSONL serialization — same field set as the §D.8 ``failed_turns`` row.
# =============================================================================


def failed_turn_to_jsonl(
    failed: FailedTurn, *, failed_at: datetime | None = None
) -> dict[str, Any]:
    """Serialize one :class:`FailedTurn` to a JSONL-safe dict.

    The shape mirrors §D.8 column-for-column, with two normalizations:

      * UUIDs and datetimes are rendered as ISO strings so a future
        consumer reading JSONL with plain ``json.load`` doesn't need a
        custom decoder.
      * ``failed_at`` is stamped inside ``raw_payload`` under the sentinel
        key so the reconciler can round-trip it; the §D.8 schema does not
        expose ``created_at`` as a write column, so we smuggle the original
        failure time through the JSONB blob rather than mutate the schema.

    The ``id`` is omitted when the caller passes the all-zeros sentinel
    so the reconciler lets Postgres generate one — matches the
    :class:`PgFailedTurnsRepo.append` convention.
    """
    raw_payload = dict(failed.raw_payload)
    stamp = failed_at or datetime.now().astimezone()
    raw_payload.setdefault(_RAW_PAYLOAD_FAILED_AT_KEY, stamp.isoformat())
    return {
        "id": str(failed.id) if failed.id != UUID(int=0) else None,
        "tenant_id": str(failed.tenant_id),
        "conversation_id": (
            str(failed.conversation_id) if failed.conversation_id is not None else None
        ),
        "turn_index": failed.turn_index,
        "stage": failed.stage,
        "raw_payload": raw_payload,
        "error_code": failed.error_code,
        "error_message": failed.error_message,
        "request_id": failed.request_id,
        "retry_count": failed.retry_count,
        "last_retry_at": (
            failed.last_retry_at.isoformat() if failed.last_retry_at is not None else None
        ),
    }


def failed_turn_from_jsonl(payload: dict[str, Any]) -> FailedTurn:
    """Inverse of :func:`failed_turn_to_jsonl`.

    Tolerant about missing keys so a future field-set bump doesn't break
    older lines that an old agent wrote before the schema rev — the
    JSONL is on-disk telemetry, not a wire protocol, but the "never
    lose a turn" contract means we accept and forward anything parseable.
    """
    id_str = payload.get("id")
    tenant_str = payload.get("tenant_id") or str(DEFAULT_TENANT_ID)
    conv_str = payload.get("conversation_id")
    last_retry = payload.get("last_retry_at")
    return FailedTurn(
        id=UUID(id_str) if id_str else UUID(int=0),
        tenant_id=UUID(tenant_str),
        conversation_id=UUID(conv_str) if conv_str else None,
        turn_index=payload.get("turn_index"),
        stage=str(payload.get("stage") or "unknown"),
        raw_payload=dict(payload.get("raw_payload") or {}),
        error_code=payload.get("error_code"),
        error_message=payload.get("error_message"),
        request_id=payload.get("request_id"),
        retry_count=int(payload.get("retry_count") or 0),
        last_retry_at=datetime.fromisoformat(last_retry) if last_retry else None,
    )


# =============================================================================
# JSONL fallback sink.
# =============================================================================


class JsonlFallbackSink:
    """Append-only JSONL sink + crash-safe rotate-and-drain.

    File operations are blocking; we route them through
    :func:`asyncio.to_thread` so the event loop is never stalled by a
    slow filesystem (e.g. a remote-mounted volume on prod). The
    ``asyncio.Lock`` serialises appends + rotation so two concurrent
    coroutines can't interleave half-written lines or race the rename.
    """

    def __init__(self, path: Path = DEFAULT_JSONL_PATH) -> None:
        self._path = path
        self._processing_path = path.with_suffix(path.suffix + _PROCESSING_SUFFIX)
        self._lock = asyncio.Lock()

    @property
    def path(self) -> Path:
        """The on-disk JSONL location — used by tests + ops dashboards."""
        return self._path

    async def append(self, line: dict[str, Any]) -> None:
        """Append one JSONL line under the lock.

        Creates the parent directory on first write so the operator
        doesn't have to pre-`mkdir` the path inside the container — the
        compose volume mounts an empty directory, the agent populates it
        on first dead-letter.
        """
        async with self._lock:
            await asyncio.to_thread(self._append_sync, line)

    def _append_sync(self, line: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, default=str) + "\n")

    async def is_empty(self) -> bool:
        """Return True if neither the live JSONL nor the ``.processing`` sidecar exists.

        Used by integration tests to assert the "JSONL empty after recovery"
        DoD bullet without race-prone file-size reads.
        """
        async with self._lock:
            return await asyncio.to_thread(self._is_empty_sync)

    def _is_empty_sync(self) -> bool:
        live_empty = (not self._path.exists()) or self._path.stat().st_size == 0
        processing_empty = (
            not self._processing_path.exists() or self._processing_path.stat().st_size == 0
        )
        return live_empty and processing_empty

    async def reconcile(
        self,
        insert_fn: Callable[[FailedTurn], Awaitable[None]],
    ) -> ReconcileResult:
        """Drain the JSONL into ``insert_fn``; re-queue any failures.

        Lifecycle (lock held only while files are touched, *not* while
        ``insert_fn`` runs — so concurrent ``append()`` calls during a
        long DB write are not blocked):

          1. Lock → rotate ``failed_turns.jsonl`` → ``.processing``
             (merging any orphan ``.processing`` from a prior crash).
             Unlock.
          2. Walk the rotated lines and call ``insert_fn`` per line.
             Lines that raise stay in a ``failures`` list.
          3. Lock → write the failures back to the live file → delete
             ``.processing``. Unlock.

        Returns a :class:`ReconcileResult` with the per-tick counts so
        ops can log progress and verify the DoD assertion.
        """
        async with self._lock:
            lines = await asyncio.to_thread(self._rotate_to_processing)

        if not lines:
            return ReconcileResult(inserted=0, remaining=0)

        failures: list[dict[str, Any]] = []
        inserted = 0
        for raw in lines:
            try:
                failed = failed_turn_from_jsonl(raw)
            except Exception as exc:  # noqa: BLE001 — broad: any parse failure → re-queue
                _log.warning(
                    "dead_letter.reconcile.parse_failed",
                    error_class=type(exc).__name__,
                    error=str(exc)[:512],
                )
                failures.append(raw)
                continue
            try:
                await insert_fn(failed)
                inserted += 1
            except Exception as exc:  # noqa: BLE001 — broad: any DB failure → re-queue
                _log.warning(
                    "dead_letter.reconcile.insert_failed",
                    stage=failed.stage,
                    error_class=type(exc).__name__,
                    error=str(exc)[:512],
                )
                failures.append(raw)

        async with self._lock:
            await asyncio.to_thread(self._finalize, failures)

        return ReconcileResult(inserted=inserted, remaining=len(failures))

    def _rotate_to_processing(self) -> list[dict[str, Any]]:
        """Move live → .processing, merging any orphan .processing first.

        Crash recovery: a prior reconcile that died between steps 1 and
        3 leaves a ``.processing`` file on disk. We read it back here so
        its lines re-enter the queue alongside whatever the live file
        accumulated since.
        """
        lines: list[dict[str, Any]] = []
        self._path.parent.mkdir(parents=True, exist_ok=True)

        if self._processing_path.exists():
            lines.extend(self._read_jsonl_lines(self._processing_path))
            self._processing_path.unlink()

        if self._path.exists():
            self._path.rename(self._processing_path)
            lines.extend(self._read_jsonl_lines(self._processing_path))

        return lines

    def _finalize(self, failures: list[dict[str, Any]]) -> None:
        """Persist remaining failures back to the live file; remove sidecar."""
        if failures:
            with self._path.open("a", encoding="utf-8") as f:
                for line in failures:
                    f.write(json.dumps(line, default=str) + "\n")
        if self._processing_path.exists():
            self._processing_path.unlink()

    @staticmethod
    def _read_jsonl_lines(path: Path) -> list[dict[str, Any]]:
        """Parse a JSONL file → list of dicts; silently skip malformed lines.

        Malformed lines are logged at WARN level and dropped — they're
        almost certainly half-flushed records from a crash mid-write
        (the lock prevents this under normal operation, so any malformed
        line in the wild already indicates corruption that we can't
        meaningfully recover anyway).
        """
        out: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as f:
            for raw_line in f:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    out.append(json.loads(stripped))
                except json.JSONDecodeError as exc:
                    _log.warning(
                        "dead_letter.reconcile.line_unparseable",
                        path=str(path),
                        error=str(exc)[:256],
                    )
        return out


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """Per-tick reconciliation outcome — used by tests + ops logs."""

    inserted: int
    remaining: int


# =============================================================================
# Router — DB first, JSONL on any failure. Drop-in for ``FailedTurnsRepo``.
# =============================================================================


class DeadLetterRouter:
    """Try ``failed_turns`` first; fall back to JSONL on any DB failure.

    Implements the :class:`FailedTurnsRepo` ``append`` shape so the
    :class:`TurnPersister` doesn't need to know about the fallback —
    pass an instance as the ``failed_turns=`` constructor arg and the
    persister's existing call site just works.

    The fallback branch increments :data:`FAILED_TURNS` and emits a
    structured log so dashboards (BIBLE §C.5) see the JSONL backlog
    growing. The DB-success branch also increments the counter — the
    semantic is "one ``FAILED_TURNS`` tick per dead-lettered turn",
    regardless of sink.
    """

    def __init__(self, repo: Any, jsonl: JsonlFallbackSink) -> None:
        # ``repo`` is duck-typed to :class:`FailedTurnsRepo` so tests can
        # inject a fake. Annotating as ``Any`` keeps mypy honest at the
        # call site without forcing a Protocol import cycle here.
        self._repo = repo
        self._jsonl = jsonl
        self._log = _log.bind(component="dead_letter_router")

    async def append(self, failed: FailedTurn) -> FailedTurn:
        """Write to DB; on any failure, append to JSONL and return ``failed``.

        Why a broad ``except``: BIBLE §H.3 lists four ways Postgres can
        be unreachable (pool exhausted, connection drop, statement
        timeout, disk full); the matching asyncpg exception classes are
        ``TooManyConnectionsError``, ``InterfaceError``,
        ``PostgresError``, and ``OSError`` respectively. The dead-letter
        sink's job is to be a safety net for *any* of those — and for
        any future failure mode that lands in this code path. So we
        catch everything and route to the on-disk queue.

        The :data:`FAILED_TURNS` counter is incremented by the caller
        (:meth:`TurnPersister._dead_letter`) so the metric ticks once per
        dead-lettered turn regardless of which sink received it.
        """
        try:
            result: FailedTurn = await self._repo.append(failed)
            return result
        except Exception as exc:  # noqa: BLE001 — see docstring; route any DB failure to JSONL
            line = failed_turn_to_jsonl(failed)
            self._log.warning(
                "dead_letter.jsonl_fallback",
                stage=failed.stage,
                conversation_id=(
                    str(failed.conversation_id) if failed.conversation_id is not None else None
                ),
                turn_index=failed.turn_index,
                error_class=type(exc).__name__,
                error=str(exc)[:512],
            )
            try:
                await self._jsonl.append(line)
            except Exception as nested:  # noqa: BLE001 — last-resort: log + drop
                # If even the disk write fails (read-only FS, disk full,
                # permissions), there is nowhere else for the row to go.
                # Log at ERROR level so the §C.5 dashboard sees the gap;
                # the §C.2 "never lose a turn" contract is best-effort
                # past this branch.
                self._log.error(
                    "dead_letter.fallback_write_failed",
                    stage=failed.stage,
                    error_class=type(nested).__name__,
                    error=str(nested)[:512],
                    jsonl_path=str(self._jsonl.path),
                )
            return failed

    async def list_recent(self, *, limit: int = 50) -> Any:
        """Delegate reads to the underlying repo — no fallback for queries."""
        return await self._repo.list_recent(limit=limit)


# =============================================================================
# Periodic reconciler — drains JSONL into DB once it's reachable again.
# =============================================================================


class DeadLetterReconciler:
    """Background asyncio task that drains JSONL → ``failed_turns`` every N s.

    Lifecycle:

      * :meth:`start` — kick off the background task. Idempotent.
      * :meth:`stop`  — set the stop event, wait for the loop to exit
        gracefully (cancellation is the fallback).
      * :meth:`reconcile_once` — single-shot drain, exposed for tests
        so they don't have to wait the full interval.

    The default interval is 60 s (PROMPTS §4.6). The constructor takes
    the value so tests can pin it to a small number; production reads
    the §C.3 ``dead_letter_reconcile_interval_s`` setting.
    """

    def __init__(
        self,
        repo: Any,
        jsonl: JsonlFallbackSink,
        *,
        interval_s: float = 60.0,
    ) -> None:
        self._repo = repo
        self._jsonl = jsonl
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._log = _log.bind(component="dead_letter_reconciler")

    @property
    def running(self) -> bool:
        """True between :meth:`start` and :meth:`stop`."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Schedule the periodic reconcile loop on the current event loop."""
        if self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(
            self._run_loop(),
            name="dead_letter_reconciler",
        )
        self._log.info("dead_letter.reconciler.started", interval_s=self._interval_s)

    async def stop(self, *, timeout_s: float = 5.0) -> None:
        """Signal the loop to exit; cancel as a fallback if it doesn't."""
        if self._task is None:
            return
        self._stopping.set()
        try:
            await asyncio.wait_for(self._task, timeout=timeout_s)
        except TimeoutError:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        finally:
            self._log.info("dead_letter.reconciler.stopped")
            self._task = None

    async def reconcile_once(self) -> ReconcileResult:
        """Single-shot drain; used by tests and by the loop's body."""
        return await self._jsonl.reconcile(self._insert_one)

    async def _insert_one(self, failed: FailedTurn) -> None:
        """Insert one queued :class:`FailedTurn` via the underlying repo."""
        await self._repo.append(failed)

    async def _run_loop(self) -> None:
        """Sleep for the interval, then reconcile; stop on the event."""
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(
                    self._stopping.wait(),
                    timeout=self._interval_s,
                )
                return
            except TimeoutError:
                pass
            try:
                result = await self.reconcile_once()
            except Exception as exc:  # noqa: BLE001 — defensive: never crash the loop
                # ``reconcile`` already catches per-line failures and
                # routes them back into the JSONL; any exception that
                # escapes is a programmer bug, not a runtime condition.
                # Log + continue so the next tick still tries.
                self._log.error(
                    "dead_letter.reconciler.tick_failed",
                    error_class=type(exc).__name__,
                    error=str(exc)[:512],
                )
                continue
            if result.inserted or result.remaining:
                self._log.info(
                    "dead_letter.reconciler.tick",
                    inserted=result.inserted,
                    remaining=result.remaining,
                )
