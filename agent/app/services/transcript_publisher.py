"""Live-transcript broadcaster — Phase 5.6.a (BIBLE §B.1).

The web client renders a rolling chat-style transcript pane via
``components/TranscriptLive.tsx`` (Phase 5.6.b). This module is the
agent-side mirror: every time the session-binding observes a
``stt.completed`` or ``llm.completed`` event, it asks
:class:`TranscriptPublisher` to push a JSON message onto the LiveKit
data channel so the browser can update within ~100 ms of the underlying
pipeline event (the §5.6 DoD).

Wire format (one JSON object per message)::

    {
      "type": "transcript",
      "role": "user" | "assistant",
      "text": "...",
      "turn_id": "<uuid>"
    }

``topic="transcript"`` is stamped on the data message so the web client's
``useDataChannel('transcript')`` call can narrow on it; any future
topic (e.g. agent-state breadcrumbs, feedback echo) flows the same
data channel without leaking into the transcript pane.

Why fire-and-forget. ``Room.local_participant.publish_data`` is async
(an ffi round-trip), but the SessionBinding hooks that drive us are
sync (LiveKit Agents 1.5 invokes ``on(event, callback)`` callbacks
synchronously). We schedule the publish as an ``asyncio.create_task``
and discard the reference; failures are logged but never raised. The
persistence path (BIBLE §D) and the live broadcast are independent —
a dropped data-channel message must not corrupt the per-turn row.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal, Protocol

import structlog

__all__ = [
    "TRANSCRIPT_TOPIC",
    "TranscriptPublisher",
    "TranscriptRole",
]


# Topic stamped on every data-channel message. Mirrored by the web
# client's ``useDataChannel(TRANSCRIPT_TOPIC, ...)`` call so a future
# topic (e.g. "presence", "feedback-echo") on the same data channel
# does not silently flow into the transcript pane.
TRANSCRIPT_TOPIC = "transcript"


TranscriptRole = Literal["user", "assistant"]


class _LocalParticipantProto(Protocol):
    """Subset of ``rtc.LocalParticipant`` the publisher actually touches.

    Typing against a Protocol keeps the SessionBinding test surface
    decoupled from the (heavy) livekit ``rtc.Room`` import — tests can
    pass a small fake without importing the runtime.
    """

    async def publish_data(
        self,
        payload: bytes | str,
        *,
        reliable: bool = ...,
        topic: str = ...,
    ) -> None: ...


class _RoomProto(Protocol):
    """The slice of ``rtc.Room`` we need — just ``local_participant``."""

    @property
    def local_participant(self) -> _LocalParticipantProto: ...


_log = structlog.get_logger("app.services.transcript_publisher")


class TranscriptPublisher:
    """Fire-and-forget transcript broadcaster over the LiveKit data channel.

    One instance per LiveKit job (the room is per-room). The publisher
    holds the room reference and a structlog binder so every failure log
    has the conversation_id pre-bound; no other state is kept.
    Sequencing / dedup is the web client's job — the agent emits one
    message per (turn, role) and never replays.
    """

    __slots__ = ("_log", "_room")

    def __init__(self, room: _RoomProto) -> None:
        self._room = room
        self._log = _log

    def publish(
        self,
        *,
        role: TranscriptRole,
        text: str,
        turn_id: str,
    ) -> None:
        """Schedule a transcript broadcast on the data channel.

        Sync surface (returns immediately) — the SessionBinding callbacks
        the LiveKit runtime invokes are synchronous. The actual
        ``publish_data`` runs as a fire-and-forget task on the running
        event loop; a done-callback retrieves the exception (if any) so
        Python does not log "Task exception was never retrieved" and the
        failure surfaces in dashboards.

        Called from outside an event loop (e.g. a unit test driving the
        binding synchronously) the publisher logs at debug and returns —
        we do not raise into the binding, since the broadcast is
        best-effort by §B.1 design.
        """
        payload = json.dumps(
            {
                "type": "transcript",
                "role": role,
                "text": text,
                "turn_id": turn_id,
            },
            ensure_ascii=False,
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._log.debug(
                "transcript.publish.skipped_no_loop",
                role=role,
                turn_id=turn_id,
            )
            return

        task = loop.create_task(
            self._publish_async(payload=payload, role=role, turn_id=turn_id),
        )
        task.add_done_callback(self._on_publish_done)

    async def _publish_async(
        self,
        *,
        payload: str,
        role: TranscriptRole,
        turn_id: str,
    ) -> None:
        try:
            await self._room.local_participant.publish_data(
                payload,
                reliable=True,
                topic=TRANSCRIPT_TOPIC,
            )
        except Exception as exc:  # noqa: BLE001 — broadcast must not raise
            self._log.warning(
                "transcript.publish.failed",
                role=role,
                turn_id=turn_id,
                error_class=type(exc).__name__,
                error=str(exc)[:512],
            )

    def _on_publish_done(self, task: Any) -> None:
        """Retrieve the task's exception so the runtime does not warn."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # ``_publish_async`` already logged via the try/except above;
            # this is the belt-and-braces for an unhandled raise (e.g. a
            # ``CancelledError`` propagating out of the inner await).
            self._log.warning(
                "transcript.publish.callback_unhandled",
                error_class=type(exc).__name__,
                error=str(exc)[:512],
            )
