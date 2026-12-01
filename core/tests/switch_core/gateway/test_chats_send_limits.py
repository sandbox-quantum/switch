"""A Console chat holds a person to the same limits as every other path: a
message too long is refused with 422, one sent too fast with 429, before
Switch Trust or the router sees it, and nothing is posted."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from switch_core.db.models import Message
from switch_core.delivery.send_ceilings import SendCeilings
from switch_core.delivery.send_limits import SendLimits
from switch_core.events import COMMAND_EVENT_TYPE
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_chats_controls import _commands, _control
from tests.switch_core.gateway.test_chats_trust import _chat


def _limits(chats: _Harness, *, max_message_chars: int, burst: int) -> None:
    chats.service._router.send_limits = SendLimits(
        max_message_chars=max_message_chars,
        burst=burst,
        per_second=0.001,
        clock=lambda: 0.0,
    )


async def test_a_message_over_the_limit_is_refused_before_trust(
    chats: _Harness,
) -> None:
    room_id, trust = await _chat(chats)
    _limits(chats, max_message_chars=50, burst=100)

    sent = await chats.send(chats.alice, room_id, "s1", "x" * 51)

    assert sent.status_code == 422
    detail = sent.json()["detail"]
    assert detail["code"] == "MESSAGE_TOO_LONG"
    assert "51 characters long" in detail["message"]
    assert "at most 50" in detail["message"]
    assert trust.checked == []
    assert await chats.message_rows(room_id) == []


async def test_what_switch_trust_adds_to_a_message_is_not_counted_against_it(
    chats: _Harness,
) -> None:
    """A pasted log just under the limit is checked by Switch Trust only in
    part, and the note saying so takes the stored message past the limit:
    the person kept to it, so it is posted."""
    room_id, trust = await _chat(chats)
    _limits(chats, max_message_chars=65_536, burst=100)
    body = "x" * 65_496

    sent = await chats.send(chats.alice, room_id, "s1", body)

    assert sent.status_code == 200, sent.text
    [row] = await chats.message_rows(room_id)
    assert row.body.startswith(body + "\n\n")
    assert "checked only the first 20,000 characters" in row.body
    assert len(row.body) == 65_599
    assert [len(content) for _, content in trust.checked] == [20_000]


async def test_a_flag_note_on_a_message_at_the_limit_does_not_refuse_it(
    chats: _Harness,
) -> None:
    room_id, _trust = await _chat(chats)
    body = "a FLAG here"
    _limits(chats, max_message_chars=len(body), burst=100)

    sent = await chats.send(chats.alice, room_id, "s1", body)

    assert sent.status_code == 200, sent.text
    [row] = await chats.message_rows(room_id)
    assert row.body.startswith(body + "\n\n")
    assert "Switch Trust flagged this message" in row.body


async def test_a_person_sending_too_fast_is_refused_and_others_are_not(
    chats: _Harness,
) -> None:
    room_id, trust = await _chat(chats)
    agent = await chats.agent("other-helper", owner=chats.bob)
    bobs_room = await chats.new_chat(chats.bob, agent, "c2")
    _limits(chats, max_message_chars=1000, burst=2)

    assert (await chats.send(chats.alice, room_id, "s1", "one")).status_code == 200
    assert (await chats.send(chats.alice, room_id, "s2", "two")).status_code == 200
    refused = await chats.send(chats.alice, room_id, "s3", "three")

    assert refused.status_code == 429
    detail = refused.json()["detail"]
    assert detail["code"] == "RATE_LIMITED"
    assert "2 at once" in detail["message"]
    assert [content for _, content in trust.checked] == ["one", "two"]
    assert [row.body for row in await chats.message_rows(room_id)] == ["one", "two"]
    assert (await chats.send(chats.bob, bobs_room, "s1", "mine")).status_code == 200


async def test_the_mention_console_adds_to_a_message_at_the_limit_does_not_refuse_it(
    chats: _Harness,
) -> None:
    """An agent picked in the composer is written into the message as its
    `@name` when the text does not name it, which is Switch's, not the
    person's, to count."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    body = "y" * 40
    _limits(chats, max_message_chars=len(body), burst=100)

    sent = await chats.send(
        chats.alice, room_id, "s1", body, mentionAgentIds=[agent.id]
    )

    assert sent.status_code == 200, sent.text
    assert [row.body for row in await chats.message_rows(room_id)] == [
        f"@helper {body}"
    ]


async def test_a_typed_command_takes_a_turn_and_interrupt_never_waits(
    chats: _Harness,
) -> None:
    """A room command typed in a chat draws on the person's allowance as a
    message does, except one that stops an agent: stopping always works."""
    room_id, _trust = await _chat(chats)
    _limits(chats, max_message_chars=1000, burst=1)

    assert (await chats.send(chats.alice, room_id, "s1", "one")).status_code == 200
    refused = await chats.send(chats.alice, room_id, "s2", "!invite-agent @helper")
    stopped = await chats.send(chats.alice, room_id, "s3", "!interrupt @helper")

    assert refused.status_code == 429
    assert refused.json()["detail"]["code"] == "RATE_LIMITED"
    assert stopped.status_code == 200, stopped.text
    async with chats.factory() as session:
        commands = await session.scalars(
            select(Message.content).where(
                Message.room_id == room_id,
                Message.event_type == COMMAND_EVENT_TYPE,
            )
        )
        assert [content["command"] for content in commands] == ["interrupt"]


async def test_a_retry_of_a_message_already_posted_is_answered_not_refused(
    chats: _Harness,
) -> None:
    """The first attempt used the turn; its retry, after the answer was lost,
    gets what was posted rather than a 429."""
    room_id, trust = await _chat(chats)
    _limits(chats, max_message_chars=1000, burst=1)

    first = await chats.send(chats.alice, room_id, "s1", "one")
    again = await chats.send(chats.alice, room_id, "s1", "one")

    assert first.status_code == again.status_code == 200, again.text
    assert first.json() == again.json()
    assert [content for _, content in trust.checked] == ["one"]
    assert [row.body for row in await chats.message_rows(room_id)] == ["one"]
    refused = await chats.send(chats.alice, room_id, "s2", "two")
    assert refused.status_code == 429


@pytest.mark.parametrize("command", ["reset", "compact"])
async def test_a_console_control_takes_a_turn_as_the_typed_command_does(
    chats: _Harness, command: str
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    _limits(chats, max_message_chars=1000, burst=1)

    assert (await chats.send(chats.alice, room_id, "s1", "one")).status_code == 200
    refused = await _control(chats, chats.alice, room_id, agent, "k1", command)

    assert refused.status_code == 429
    assert refused.json()["detail"]["code"] == "RATE_LIMITED"
    assert await _commands(chats, room_id) == []


async def test_a_console_control_retried_is_not_charged_again(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    _limits(chats, max_message_chars=1000, burst=1)

    first = await _control(chats, chats.alice, room_id, agent, "k1", "reset")
    again = await _control(chats, chats.alice, room_id, agent, "k1", "reset")

    assert first.status_code == again.status_code == 202, again.text
    assert len(await _commands(chats, room_id)) == 1


async def test_people_together_are_held_to_the_rooms_ceiling(
    chats: _Harness,
) -> None:
    """Each person within their own allowance, the room past its ceiling:
    the next message is refused 429, whoever sends it, and not posted."""
    room_id, trust = await _chat(chats)
    _limits(chats, max_message_chars=1000, burst=100)
    chats.service._router.use_ceilings(
        SendCeilings(
            room_burst=2,
            room_per_minute=0.06,
            workspace_burst=100,
            workspace_per_minute=60.0,
            processes=1,
            clock=lambda: 0.0,
        )
    )

    assert (await chats.send(chats.alice, room_id, "s1", "one")).status_code == 200
    assert (await chats.send(chats.alice, room_id, "s2", "two")).status_code == 200
    refused = await chats.send(chats.alice, room_id, "s3", "three")

    assert refused.status_code == 429
    detail = refused.json()["detail"]
    assert detail["code"] == "RATE_LIMITED"
    assert "This room is taking messages faster" in detail["message"]
    assert [content for _, content in trust.checked] == ["one", "two"]
    assert [row.body for row in await chats.message_rows(room_id)] == ["one", "two"]
