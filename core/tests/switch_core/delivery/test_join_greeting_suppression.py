from __future__ import annotations

from types import SimpleNamespace

import pytest

from switch_core.bridges.agent.commands import AGENT_GREETING_KEY
from switch_core.clients.admin_messages import SAID_FOR_AGENT_FLAG
from switch_core.delivery.conversation import UntaggedReach
from switch_core.delivery.recipient import AgentRecipient, opening_message_for

_TAG = UntaggedReach.WHEN_TAGGED


class _Recorder:
    """Captures send_message calls so we can assert whether a greeting fired."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def __call__(self, room_id: str, body: str, **kwargs: object) -> str:
        self.calls.append({"room_id": room_id, "body": body, **kwargs})
        return "$sent"


def _fake_self(
    send_message: _Recorder,
    *,
    is_direct: bool = False,
    agent_greetings_enabled: bool = True,
    agent_greeting: dict[str, str] | None = None,
    console_chat: bool = False,
) -> SimpleNamespace:
    """The agent arriving in a room, as the router hands it its arrival."""
    return SimpleNamespace(
        agent=SimpleNamespace(id="agent-1", name="cc-bug-fixing"),
        _meta=SimpleNamespace(
            room_id="room-uuid",
            name="Some Room",
            bridge_id="bridge-1",
            agent_greetings_enabled=agent_greetings_enabled,
            channel_type="direct" if is_direct else "channel_private",
            agent_greeting=agent_greeting,
            console_chat=console_chat,
        ),
        _room=_ROOM,
        actor=SimpleNamespace(send_message=send_message),
    )


_ROOM = SimpleNamespace(room_id="!matrix:server")


@pytest.mark.asyncio
async def test_self_join_greeting_suppressed_when_disabled() -> None:
    # CHOO-617: when the room's bridge has agent greetings toggled off, the
    # per-agent self-join greeting is suppressed.
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message, agent_greetings_enabled=False), _TAG
    )  # type: ignore[arg-type]
    assert send_message.calls == []


@pytest.mark.asyncio
async def test_self_join_greeting_sent_when_enabled() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message, agent_greetings_enabled=True), _TAG
    )  # type: ignore[arg-type]
    assert len(send_message.calls) == 1


@pytest.mark.asyncio
async def test_direct_greeting_suppressed_when_disabled() -> None:
    # The toggle also covers the 1:1 "Hi! I'm …" greeting — it's an agent
    # greeting too.
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message, is_direct=True, agent_greetings_enabled=False),  # type: ignore[arg-type]
        _TAG,
    )
    assert send_message.calls == []


@pytest.mark.asyncio
async def test_direct_greeting_sent_when_enabled() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message, is_direct=True, agent_greetings_enabled=True),  # type: ignore[arg-type]
        _TAG,
    )
    assert len(send_message.calls) == 1
    assert send_message.calls[0]["body"].startswith("Hi! I'm cc-bug-fixing")


@pytest.mark.asyncio
async def test_a_greeting_written_for_the_agent_replaces_its_line() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(  # type: ignore[arg-type]
            send_message,
            is_direct=True,
            agent_greeting={
                "agent_id": "agent-1",
                "body": "Welcome, I'm here to help.",
            },
        ),
        _TAG,
    )
    assert [call["body"] for call in send_message.calls] == [
        "Welcome, I'm here to help."
    ]


@pytest.mark.asyncio
async def test_a_greeting_written_for_another_agent_is_not_said() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(  # type: ignore[arg-type]
            send_message,
            is_direct=True,
            agent_greeting={"agent_id": "someone-else", "body": "Not mine."},
        ),
        _TAG,
    )
    assert send_message.calls[0]["body"].startswith("Hi! I'm cc-bug-fixing")


@pytest.mark.asyncio
async def test_a_console_chat_gets_no_join_line() -> None:
    for is_direct in (True, False):
        send_message = _Recorder()
        await AgentRecipient.greet(
            _fake_self(send_message, is_direct=is_direct, console_chat=True),  # type: ignore[arg-type]
            _TAG,
        )
        assert send_message.calls == []


@pytest.mark.asyncio
async def test_a_console_chat_still_opens_with_its_written_greeting() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(  # type: ignore[arg-type]
            send_message,
            is_direct=True,
            console_chat=True,
            agent_greeting={"agent_id": "agent-1", "body": "Welcome!"},
        ),
        _TAG,
    )
    assert [call["body"] for call in send_message.calls] == ["Welcome!"]


def test_the_opening_message_is_told_only_to_the_agent_it_was_written_for() -> None:
    meta = SimpleNamespace(agent_greeting={"agent_id": "agent-1", "body": "Welcome!"})
    assert opening_message_for(meta, "agent-1") == "Welcome!"  # type: ignore[arg-type]
    assert opening_message_for(meta, "agent-2") is None  # type: ignore[arg-type]
    assert opening_message_for(SimpleNamespace(agent_greeting=None), "agent-1") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_usual_join_line_is_marked_so_a_bridge_can_say_how_to_reach_the_agent() -> (
    None
):
    # A Telegram group the bot sees only replies and commands in can't take
    # "tag @agent"; the bridge rewrites the line it can recognise.
    for reach in UntaggedReach:
        send_message = _Recorder()
        await AgentRecipient.greet(_fake_self(send_message), reach)  # type: ignore[arg-type]
        assert send_message.calls[0]["extra_content"] == {
            AGENT_GREETING_KEY: True,
            SAID_FOR_AGENT_FLAG: True,
        }


@pytest.mark.asyncio
async def test_a_written_or_direct_greeting_is_not_marked_as_the_usual_line() -> None:
    """Each is still marked as Switch's, not the agent's: usage telemetry does
    not count a greeting as the agent talking."""
    written = _Recorder()
    await AgentRecipient.greet(
        _fake_self(written, agent_greeting={"agent_id": "agent-1", "body": "Welcome!"}),  # type: ignore[arg-type]
        UntaggedReach.WHILE_ONE_TO_ONE,
    )
    direct = _Recorder()
    await AgentRecipient.greet(
        _fake_self(direct, is_direct=True),  # type: ignore[arg-type]
        UntaggedReach.WHILE_ONE_TO_ONE,
    )
    assert written.calls[0]["extra_content"] == {SAID_FOR_AGENT_FLAG: True}
    assert direct.calls[0]["extra_content"] == {SAID_FOR_AGENT_FLAG: True}


@pytest.mark.asyncio
async def test_the_only_agent_with_one_person_says_there_is_no_need_to_tag_it() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message),  # type: ignore[arg-type]
        UntaggedReach.WHILE_ONE_TO_ONE,
    )
    assert send_message.calls[0]["body"] == (
        "Hi! I'm cc-bug-fixing. While it's just you and me here, write here and "
        "I'll answer, no need to tag me. Once others join, tag @cc-bug-fixing."
    )


@pytest.mark.asyncio
async def test_the_one_agent_says_every_untagged_message_comes_to_it() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(
        _fake_self(send_message),  # type: ignore[arg-type]
        UntaggedReach.EVERY_MESSAGE,
    )
    assert send_message.calls[0]["body"] == (
        "Hi! I'm cc-bug-fixing. Every message here that tags nobody comes to "
        "me, so there's no need to tag me."
    )


@pytest.mark.asyncio
async def test_otherwise_the_line_says_to_tag_it() -> None:
    send_message = _Recorder()
    await AgentRecipient.greet(_fake_self(send_message), _TAG)  # type: ignore[arg-type]
    body = send_message.calls[0]["body"]
    assert "@cc-bug-fixing" in body
    assert "no need to tag" not in body
