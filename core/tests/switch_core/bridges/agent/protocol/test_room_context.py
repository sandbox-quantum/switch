"""The room's messages handed over with a message an agent is asked, in a room
whose people read its threads as one conversation (`room_context.py`).

On Zulip a person asks in one topic about something settled in another, where
nobody tagged the agent. What the agent is handed with the question is worked
out from the room's log at hand-over, so these read it back the same way: rows
written to `messages`, the agent's own events in `agent_events`, and the
window read through the buffer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer, Reader
from switch_core.bridges.agent.protocol.room_context import (
    CONTEXT_BODY_CHARS,
    CONTEXT_MESSAGES,
    NOTHING_RECORDED,
    PAST_THE_WINDOW,
    RoomContext,
)
from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.db.models import TENANT_ZERO_ID, Message
from tests.db_buffer import (
    db_buffer_on,
    say,
    seed_agent,
    seed_bridge,
    seed_room,
    sender_of,
)

AGENT = "agent-1"
ZULIP = "zulip-room"
SLACK = "slack-room"
NOWHERE = "room-on-no-app"

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
async def _rows(session_factory: SessionFactory) -> None:
    await seed_agent(session_factory, AGENT)
    await seed_room(
        session_factory, ZULIP, bridge_id=await seed_bridge(session_factory, "zulip")
    )
    await seed_room(
        session_factory, SLACK, bridge_id=await seed_bridge(session_factory, "slack")
    )
    await seed_room(session_factory, NOWHERE)


def _own_event(room: str, row: Message, *, addressed: bool) -> AgentEvent:
    return AgentEvent(
        type="message",
        room_id=room,
        payload=MessagePayload(
            addressed=addressed,
            sender=row.sender_id,
            sender_name=row.sender_name or row.sender_id,
            message_id=row.transport_event_id,
            body=row.body or "",
            timestamp=0,
            context=not addressed,
        ),
    )


async def _asked(
    buffer: EventBuffer,
    session_factory: SessionFactory,
    room: str,
    body: str = "@agent what did we decide?",
    **row: object,
) -> Message:
    """A message the agent is asked: the row, and its own event for it."""
    message = await say(session_factory, room, body, **row)  # type: ignore[arg-type]
    await buffer.enqueue(
        TENANT_ZERO_ID,
        AGENT,
        room,
        _own_event(room, message, addressed=True),
        room_seq=message.seq,
        message_key=message.transport_event_id,
    )
    return message


async def _context_at(
    buffer: EventBuffer, room: str, asked: Message
) -> RoomContext | None:
    found = await buffer.room_context(TENANT_ZERO_ID, AGENT, [(room, asked.seq)])
    return found.get((room, asked.seq))


def _bodies(context: RoomContext | None) -> list[str]:
    assert context is not None
    return [message["body"] for message in context.messages]


async def test_a_question_brings_every_thread_since_the_agent_was_last_asked(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    """What was said in other topics since the last question, oldest first,
    each with its thread, and nothing from before that question."""
    await say(session_factory, ZULIP, "before anything was asked")
    await _asked(db_buffer, session_factory, ZULIP, "@agent first question")
    root = await say(session_factory, ZULIP, "deploy topic: we ship Friday")
    await say(
        session_factory,
        ZULIP,
        "Friday works",
        thread_root=root.transport_event_id,
        sender="@bob:test",
        sender_name="Bob",
    )
    await say(session_factory, ZULIP, "in general chat")
    asked = await _asked(db_buffer, session_factory, ZULIP, "@agent when do we ship?")

    context = await _context_at(db_buffer, ZULIP, asked)

    assert context is not None
    assert _bodies(context) == [
        "deploy topic: we ship Friday",
        "Friday works",
        "in general chat",
    ]
    assert [message["thread_id"] for message in context.messages] == [
        None,
        root.transport_event_id,
        None,
    ]
    assert context.messages[1]["sender_name"] == "Bob"
    assert context.earlier == 0
    assert context.reason is None


async def test_consecutive_questions_share_nothing_and_a_hand_over_again_is_the_same(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    """Each window ends where the next begins, and a message handed over again
    (a stream reattached) carries the same context it did the first time."""
    first = await _asked(db_buffer, session_factory, ZULIP)
    await say(session_factory, ZULIP, "between the first and second")
    second = await _asked(db_buffer, session_factory, ZULIP)
    await say(session_factory, ZULIP, "between the second and third")
    third = await _asked(db_buffer, session_factory, ZULIP)

    assert _bodies(await _context_at(db_buffer, ZULIP, second)) == [
        "between the first and second"
    ]
    assert _bodies(await _context_at(db_buffer, ZULIP, third)) == [
        "between the second and third"
    ]
    assert _bodies(await _context_at(db_buffer, ZULIP, second)) == [
        "between the first and second"
    ]
    first_context = await _context_at(db_buffer, ZULIP, first)
    assert first_context is not None and first_context.messages == []


async def test_what_the_agent_already_read_is_not_handed_again(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    """The window starts at the later of the last question and the agent's
    last read of the room."""
    await _asked(db_buffer, session_factory, ZULIP)
    await say(session_factory, ZULIP, "read with read_context")
    head = (await db_buffer.room_heads(TENANT_ZERO_ID, {ZULIP}))[ZULIP]
    await db_buffer.caught_up(
        TENANT_ZERO_ID, AGENT, Reader(id="s", is_session=True), ZULIP, head, None
    )
    await say(session_factory, ZULIP, "said after the read")
    asked = await _asked(db_buffer, session_factory, ZULIP)

    assert _bodies(await _context_at(db_buffer, ZULIP, asked)) == [
        "said after the read"
    ]


async def test_the_agents_own_messages_and_messages_passed_as_context_are_not_bounds(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    """The agent's own posts are left out. A message passed to it as context
    while it worked does not move where the window starts: only a message it
    was asked does, so the next question still hands that message over (the
    host leaves out the ones it already passed in)."""
    me = await sender_of(session_factory, AGENT)
    await _asked(db_buffer, session_factory, ZULIP)
    await say(session_factory, ZULIP, "the agent's own answer", sender=me)
    passed = await say(session_factory, ZULIP, "passed in while it worked")
    await db_buffer.enqueue(
        TENANT_ZERO_ID,
        AGENT,
        ZULIP,
        _own_event(ZULIP, passed, addressed=False),
        room_seq=passed.seq,
        message_key=None,
    )
    asked = await _asked(db_buffer, session_factory, ZULIP)

    assert _bodies(await _context_at(db_buffer, ZULIP, asked)) == [
        "passed in while it worked"
    ]


async def test_only_the_newest_are_handed_over_and_long_ones_are_cut(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    await _asked(db_buffer, session_factory, ZULIP)
    for index in range(CONTEXT_MESSAGES + 5):
        await say(session_factory, ZULIP, f"message {index}")
    await say(session_factory, ZULIP, "x" * (CONTEXT_BODY_CHARS + 10))
    asked = await _asked(db_buffer, session_factory, ZULIP)

    context = await _context_at(db_buffer, ZULIP, asked)

    assert context is not None
    assert len(context.messages) == CONTEXT_MESSAGES
    assert context.earlier == 6
    assert context.messages[0]["body"] == "message 6"
    assert context.messages[-1]["body"] == "x" * CONTEXT_BODY_CHARS
    assert context.messages[-1]["cut"] is True
    assert "cut" not in context.messages[0]


async def test_a_post_of_several_files_is_one_message_and_the_asked_posts_own_are_left_out(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    """Several files posted together are a row each: they count and show as
    one message, and the files of the post the agent is asked in are that
    post, not context."""

    def part(group: str, index: int) -> dict[str, object]:
        return {ATTACHMENT_GROUP_KEY: {"id": group, "index": index, "total": 2}}

    await _asked(db_buffer, session_factory, ZULIP)
    await say(session_factory, ZULIP, "plan.png", content=part("theirs", 0))
    await say(session_factory, ZULIP, "notes.png", content=part("theirs", 1))
    await say(session_factory, ZULIP, "@agent look at these", content=part("mine", 0))
    asked = await _asked(
        db_buffer, session_factory, ZULIP, "second.png", content=part("mine", 1)
    )

    context = await _context_at(db_buffer, ZULIP, asked)

    assert _bodies(context) == ["plan.png"]
    assert context is not None and context.earlier == 0


async def test_with_nothing_recorded_the_window_says_older_messages_may_be_missing(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    await say(session_factory, ZULIP, "said before the agent was ever asked")
    asked = await _asked(db_buffer, session_factory, ZULIP)

    context = await _context_at(db_buffer, ZULIP, asked)

    assert _bodies(context) == ["said before the agent was ever asked"]
    assert context is not None and context.reason == NOTHING_RECORDED


async def test_a_question_asked_longer_ago_than_the_window_reaches_says_so(
    session_factory: SessionFactory,
) -> None:
    """The window starts no earlier than the agent's own events are kept,
    and says when that cut off the room's messages since it was last asked."""
    buffer = db_buffer_on(session_factory, retention_seconds=3600)
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    await _asked(buffer, session_factory, ZULIP, sent_at=long_ago)
    await say(
        session_factory,
        ZULIP,
        "past the window",
        sent_at=long_ago + timedelta(seconds=1),
    )
    await say(session_factory, ZULIP, "inside the window")
    asked = await _asked(buffer, session_factory, ZULIP)

    context = await _context_at(buffer, ZULIP, asked)

    assert _bodies(context) == ["inside the window"]
    assert context is not None and context.reason == PAST_THE_WINDOW


async def test_rooms_whose_threads_are_separate_conversations_get_none(
    db_buffer: EventBuffer, session_factory: SessionFactory
) -> None:
    positions = []
    for room in (SLACK, NOWHERE):
        await say(session_factory, room, "chatter")
        positions.append((room, (await _asked(db_buffer, session_factory, room)).seq))

    assert await db_buffer.room_context(TENANT_ZERO_ID, AGENT, positions) == {}
