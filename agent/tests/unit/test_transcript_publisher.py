"""Unit tests for ``app.services.transcript_publisher`` (Stage 5.6.a).

The publisher is a fire-and-forget wrapper around
``Room.local_participant.publish_data``. The tests verify (a) the wire
format the web client's ``TranscriptLive`` pane parses, (b) that the
publish runs as an awaitable task on the running loop, (c) that
upstream failures are swallowed (the live broadcast is best-effort by
BIBLE §B.1), and (d) that calling from a sync context with no event
loop is a no-op debug log rather than an exception.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.services.transcript_publisher import (
    TRANSCRIPT_TOPIC,
    TranscriptPublisher,
)


class _FakeLocalParticipant:
    """Records every ``publish_data`` call so tests can pin the payload."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._fail = fail

    async def publish_data(
        self,
        payload: bytes | str,
        *,
        reliable: bool = True,
        topic: str = "",
    ) -> None:
        # Decode for the assertions — the publisher hands the JSON in as
        # ``str``; the livekit FFI handles the encode internally.
        self.calls.append(
            {
                "payload": payload if isinstance(payload, str) else payload.decode("utf-8"),
                "reliable": reliable,
                "topic": topic,
            },
        )
        if self._fail:
            raise RuntimeError("simulated publish_data failure")


class _FakeRoom:
    """Stand-in for ``rtc.Room`` exposing just ``.local_participant``."""

    def __init__(self, participant: _FakeLocalParticipant) -> None:
        self.local_participant = participant


async def _drain() -> None:
    """Yield control so the publisher's create_task can run to completion."""
    # Two trips through the loop covers (task scheduling → publish_data
    # body → done-callback). The publisher's body is a single ``await``
    # against an in-memory fake, so a single yield is usually enough; the
    # extra hop is cheap insurance against future event-loop changes.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_publish_sends_transcript_message_with_topic_and_payload() -> None:
    """One ``publish`` call → one ``publish_data`` with the §B.1 wire format."""
    participant = _FakeLocalParticipant()
    publisher = TranscriptPublisher(_FakeRoom(participant))

    publisher.publish(role="user", text="namaste", turn_id="turn-uuid-1")
    await _drain()

    assert len(participant.calls) == 1
    call = participant.calls[0]
    assert call["reliable"] is True
    assert call["topic"] == TRANSCRIPT_TOPIC

    # Wire format pins: the web client matches on these exact field names.
    body = json.loads(call["payload"])
    assert body == {
        "type": "transcript",
        "role": "user",
        "text": "namaste",
        "turn_id": "turn-uuid-1",
    }


@pytest.mark.asyncio
async def test_publish_assistant_role_round_trips() -> None:
    """The role discriminator survives the JSON round-trip for both arms."""
    participant = _FakeLocalParticipant()
    publisher = TranscriptPublisher(_FakeRoom(participant))

    publisher.publish(role="assistant", text="kaise hain?", turn_id="turn-uuid-2")
    await _drain()

    body = json.loads(participant.calls[0]["payload"])
    assert body["role"] == "assistant"
    assert body["text"] == "kaise hain?"
    assert body["turn_id"] == "turn-uuid-2"


@pytest.mark.asyncio
async def test_publish_preserves_unicode_text() -> None:
    """Hinglish text round-trips without ``\\uXXXX`` escapes.

    ``ensure_ascii=False`` keeps the wire payload human-readable when
    operators inspect data-channel traffic in the LiveKit dev tools.
    """
    participant = _FakeLocalParticipant()
    publisher = TranscriptPublisher(_FakeRoom(participant))

    publisher.publish(role="user", text="नमस्ते दुनिया", turn_id="t-3")
    await _drain()

    payload = participant.calls[0]["payload"]
    assert "नमस्ते" in payload
    assert json.loads(payload)["text"] == "नमस्ते दुनिया"


@pytest.mark.asyncio
async def test_publish_swallows_upstream_failure() -> None:
    """A failing ``publish_data`` must not raise into the caller.

    Live-broadcast is best-effort by §B.1; the persistence path runs
    independently and a dropped data-channel message must not feed back
    into the per-turn row write.
    """
    participant = _FakeLocalParticipant(fail=True)
    publisher = TranscriptPublisher(_FakeRoom(participant))

    publisher.publish(role="user", text="hello", turn_id="t-4")
    # If the failure propagated, ``await _drain()`` would surface a
    # ``Task exception was never retrieved`` warning rather than passing.
    await _drain()

    # One attempt was still made — the participant fake records the call
    # before raising.
    assert len(participant.calls) == 1


def test_publish_outside_event_loop_is_noop() -> None:
    """Synchronous call with no running loop logs at debug and returns.

    Unit tests sometimes drive the binding synchronously; the publisher
    must not raise ``RuntimeError`` in that path.
    """
    participant = _FakeLocalParticipant()
    publisher = TranscriptPublisher(_FakeRoom(participant))

    # No running loop — the publisher should bail without exception.
    publisher.publish(role="user", text="sync ctx", turn_id="t-5")
    assert participant.calls == []
