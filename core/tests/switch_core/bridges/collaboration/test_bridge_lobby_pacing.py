"""How often the bridge answers people whose message went nowhere: the notice
in the app's direct chat ("lobby"), and that the bridge is at a limit.

Each sender is told at most once in the adapter's `lobby_notice_every_seconds`.
In the lobby the bridge also keeps to the adapter's daily cap
(`lobby_notices_per_day`, counted in this process's memory) and to whom the
adapter spares (`may_greet`): on Signal each greeting to a new contact counts
against the number.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.inbound_limits import BridgeLimitReached
from switch_core.bridges.collaboration.models import InboundCommand, InboundMessage
from switch_core.clients.admin_messages import AdminMessageType
from tests.switch_core.bridges.collaboration.lobby_pacing import with_lobby_pacing

_DAY = 86400.0


def _bridge(
    *,
    every_seconds: float = 600.0,
    per_day: int | None = None,
    spared: frozenset[str] = frozenset(),
    linked: frozenset[str] = frozenset(),
) -> Any:
    async def may_greet(external_user_id: str) -> bool:
        return external_user_id not in spared

    async def is_linked_member(external_user_id: str) -> bool:
        return external_user_id in linked

    adapter = SimpleNamespace(
        lobby_notice_every_seconds=every_seconds,
        lobby_notices_per_day=per_day,
        may_greet=may_greet,
        supports_directory_search=False,
        admin_message=AsyncMock(return_value="D1:9"),
        answer_command=AsyncMock(),
    )
    adapter.lobby_notice = lambda command: PlatformAdapter.lobby_notice(
        adapter,  # type: ignore[arg-type]
        command,
    )
    bridge = with_lobby_pacing(
        SimpleNamespace(
            _adapter=adapter,
            _bridge_type="signal",
            _channel_to_room={},
            _post_sender_notice=AsyncMock(),
            _is_linked_member=is_linked_member,
        )
    )
    bridge._buddy_room_for_command = CollaborationCore._buddy_room_for_command.__get__(
        bridge
    )
    return bridge


def _ago(bridge: Any, seconds: float) -> None:
    """Move everything the bridge has noted `seconds` into the past."""
    for sender in bridge._lobby_notice_sent:
        bridge._lobby_notice_sent[sender] -= seconds
    for key in bridge._limit_notice_sent:
        bridge._limit_notice_sent[key] -= seconds
    sent = bridge._lobby_notices_today_in_this_process
    for index in range(len(sent)):
        sent[index] -= seconds
    if bridge._lobby_cap_said_at is not None:
        bridge._lobby_cap_said_at -= seconds
    for answered in bridge._account_refusals.values():
        for index in range(len(answered)):
            answered[index] -= seconds


async def test_a_sender_is_told_once_in_the_adapters_interval() -> None:
    bridge = _bridge(every_seconds=30.0)

    assert await bridge._lobby_notice_due("U1") is True
    assert await bridge._lobby_notice_due("U1") is False
    assert await bridge._lobby_notice_due("U2") is True
    _ago(bridge, 29.0)
    assert await bridge._lobby_notice_due("U1") is False
    _ago(bridge, 2.0)
    assert await bridge._lobby_notice_due("U1") is True


async def test_the_daily_cap_stops_notices_and_is_said_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _bridge(every_seconds=1.0, per_day=2)

    with caplog.at_level(logging.WARNING):
        told = [await bridge._lobby_notice_due(f"U{n}") for n in range(5)]

    assert told == [True, True, False, False, False]
    capped = [r for r in caplog.records if "lobby notices for the day" in r.message]
    assert len(capped) == 1
    # Someone refused by the cap was not told, so is told once there is room.
    _ago(bridge, _DAY)
    assert await bridge._lobby_notice_due("U2") is True


async def test_no_cap_by_default() -> None:
    bridge = _bridge(every_seconds=1.0)

    assert all([await bridge._lobby_notice_due(f"U{n}") for n in range(50)])
    assert len(bridge._lobby_notices_today_in_this_process) == 0


async def test_someone_the_adapter_spares_is_not_greeted_and_costs_nothing() -> None:
    bridge = _bridge(per_day=1, spared=frozenset({"friend"}))

    assert await bridge._lobby_notice_due("friend") is False
    assert await bridge._lobby_notice_due("friend") is False
    assert await bridge._lobby_notice_due("stranger") is True


def _lobby_command(sender_id: str, command: str = "list-agents") -> InboundCommand:
    return InboundCommand(
        channel_id="D1",
        channel_type="lobby",
        sender_id=sender_id,
        sender_name="someone",
        command=command,
        args="",
        message_ref="D1:1",
    )


async def test_a_lobby_command_is_answered_each_time_without_a_cap() -> None:
    bridge = _bridge(spared=frozenset({"friend"}))

    for sender in ("U1", "U1", "friend", "U2"):
        assert await bridge._buddy_room_for_command(_lobby_command(sender)) is None

    answered = [call.args[0] for call in bridge._adapter.admin_message.await_args_list]
    # U1 twice (a command is run on purpose), the spared friend not at all.
    assert answered == ["D1", "D1", "D1"]


async def test_one_sender_cannot_spend_the_days_cap_with_commands() -> None:
    bridge = _bridge(every_seconds=_DAY, per_day=2, spared=frozenset({"friend"}))

    for sender in ("U1", "U1", "U1", "friend", "U2", "U3"):
        command = _lobby_command(sender).model_copy(
            update={"message_ref": f"D1:{sender}"}
        )
        assert await bridge._buddy_room_for_command(command) is None

    told = [call.args[2] for call in bridge._adapter.admin_message.await_args_list]
    # U1 once however often they type, the spared friend not at all, U2 with
    # what U1 left of the day's two, and U3 not.
    assert told == ["D1:U1", "D1:U2"]


def _message(channel_type: str, sender_id: str) -> InboundMessage:
    return InboundMessage(
        channel_id="C1",
        channel_type=channel_type,  # type: ignore[arg-type]
        sender_id=sender_id,
        sender_name="someone",
        content="hello",
        message_ref="C1:1",
    )


def _command(channel_type: str, sender_id: str) -> InboundCommand:
    return InboundCommand(
        channel_id="C1",
        channel_type=channel_type,  # type: ignore[arg-type]
        sender_id=sender_id,
        sender_name="someone",
        command="list-agents",
        args="",
        message_ref="C1:2",
    )


async def test_one_sender_is_refused_a_few_times_a_day_and_each_counts() -> None:
    bridge = _bridge(every_seconds=_DAY, per_day=20)

    assert [await bridge._account_refusal_allowed("U1") for _ in range(5)] == [
        True,
        True,
        True,
        False,
        False,
    ]
    assert len(bridge._lobby_notices_today_in_this_process) == 3
    assert await bridge._account_refusal_allowed("U2") is True

    _ago(bridge, _DAY)
    assert await bridge._account_refusal_allowed("U1") is True


async def test_refusals_keep_to_the_days_cap_and_whom_the_adapter_spares() -> None:
    bridge = _bridge(every_seconds=_DAY, per_day=2, spared=frozenset({"friend"}))

    assert await bridge._account_refusal_allowed("friend") is False
    assert await bridge._account_refusal_allowed("U1") is True
    assert await bridge._account_refusal_allowed("U2") is True
    assert await bridge._account_refusal_allowed("U3") is False


async def test_a_limit_is_told_to_each_sender_once_in_the_interval() -> None:
    bridge = _bridge(every_seconds=30.0)
    reached = BridgeLimitReached("at the limit")

    for sender in ("U1", "U1", "U2"):
        await CollaborationCore._tell_limit_reached(
            bridge, _message("channel_public", sender), reached
        )
        await CollaborationCore._tell_command_limit_reached(
            bridge, _command("channel_public", sender), reached
        )

    # A message and a command are one conversation: U1 is told once, by
    # whichever came first, and U2 once.
    told = [
        call.args[0].sender_id for call in bridge._post_sender_notice.await_args_list
    ]
    assert told == ["U1", "U2"]
    assert bridge._adapter.answer_command.await_count == 0
    _ago(bridge, 31.0)
    await CollaborationCore._tell_command_limit_reached(
        bridge, _command("channel_public", "U1"), reached
    )
    assert bridge._adapter.answer_command.await_count == 1


async def test_a_limit_in_the_lobby_keeps_to_the_cap_and_whom_the_adapter_spares() -> (
    None
):
    bridge = _bridge(per_day=1, spared=frozenset({"friend"}))
    reached = BridgeLimitReached("at the limit")

    for sender in ("friend", "U1", "U2"):
        await CollaborationCore._tell_command_limit_reached(
            bridge, _command("lobby", sender), reached
        )

    answered = [
        call.args[0].sender_id
        for call in bridge._adapter.answer_command.await_args_list
    ]
    assert answered == ["U1"]


async def test_a_linked_member_is_told_whatever_the_cap_and_whoever_is_spared() -> None:
    """The cap and whom the adapter spares are for strangers: a linked
    member is someone the bridge serves, told what became of their message
    without spending the strangers' count."""
    bridge = _bridge(
        per_day=1,
        spared=frozenset({"teammate"}),
        linked=frozenset({"teammate", "member"}),
    )

    assert await bridge._lobby_notice_due("U1") is True
    assert await bridge._lobby_notice_due("U2") is False
    assert await bridge._lobby_notice_due("teammate") is True
    assert await bridge._lobby_notice_due("member") is True
    assert await bridge._account_refusal_allowed("member") is True
    assert len(bridge._lobby_notices_today_in_this_process) == 1


async def test_lobby_and_channel_limit_notices_keep_their_own_time() -> None:
    """The hello in the direct chat does not silence a channel's limit
    notice, one channel's limit notice does not silence another's, and none
    of them silences the hello."""
    bridge = _bridge(every_seconds=600.0)
    reached = BridgeLimitReached("at the limit")
    in_c2 = _message("channel_public", "U1").model_copy(update={"channel_id": "C2"})

    assert await bridge._lobby_notice_due("U1") is True
    for msg in (
        _message("channel_public", "U1"),
        in_c2,
        _message("channel_public", "U1"),
    ):
        await CollaborationCore._tell_limit_reached(bridge, msg, reached)
    await CollaborationCore._tell_limit_reached(
        bridge, _message("channel_public", "U2"), reached
    )

    told = [
        (call.args[0].sender_id, call.args[0].channel_id)
        for call in bridge._post_sender_notice.await_args_list
    ]
    assert told == [("U1", "C1"), ("U1", "C2"), ("U2", "C1")]
    assert await bridge._lobby_notice_due("U2") is True


def _capped_direct_message_bridge(linked: frozenset[str]) -> Any:
    """A bridge on an app like Signal: private notices go by direct
    message, and messages to new contacts are kept to a daily cap."""

    async def is_linked_member(external_user_id: str) -> bool:
        return external_user_id in linked

    async def answer_thread(channel_id: str, ref: str | None) -> str | None:
        return ref

    adapter = SimpleNamespace(
        lobby_notice_every_seconds=_DAY,
        lobby_notices_per_day=20,
        private_notice_delivery="direct_message",
        platform_name="Signal",
        unlinkable_account_reason=lambda sender_id: None,
        notify_privately=AsyncMock(),
        admin_message=AsyncMock(return_value="C1:9"),
        answer_thread=answer_thread,
        answer_command=AsyncMock(),
    )
    bridge = with_lobby_pacing(
        SimpleNamespace(
            _adapter=adapter,
            _bridge_type="signal",
            _bridge_display_name="Signal",
            _channel_to_room={},
            _is_linked_member=is_linked_member,
        )
    )
    bridge._post_sender_notice = CollaborationCore._post_sender_notice.__get__(bridge)
    bridge._say_in_channel = CollaborationCore._say_in_channel.__get__(bridge)
    return bridge


async def test_a_notice_about_a_group_message_reaches_a_stranger_in_the_group() -> None:
    """A direct message to someone who isn't linked would be a message to a
    new contact, outside the day's cap and whom the adapter spares: in a
    group their notice goes in the group. A linked member still hears it
    privately."""
    bridge = _capped_direct_message_bridge(linked=frozenset({"member"}))
    adapter = bridge._adapter
    reached = BridgeLimitReached("at the limit")

    for sender in ("stranger", "member"):
        await CollaborationCore._tell_limit_reached(
            bridge, _message("channel_private", sender), reached
        )
    await CollaborationCore._tell_command_limit_reached(
        bridge, _command("channel_private", "another"), reached
    )
    await CollaborationCore._tell_command_limit_reached(
        bridge,
        _command("channel_private", "member").model_copy(update={"channel_id": "C2"}),
        reached,
    )

    assert [c.kwargs["user_id"] for c in adapter.notify_privately.await_args_list] == [
        "member"
    ]
    assert [c.args[0].sender_id for c in adapter.answer_command.await_args_list] == [
        "member"
    ]
    assert [(c.args[0], c.args[2]) for c in adapter.admin_message.await_args_list] == [
        ("C1", "C1:1"),
        ("C1", "C1:2"),
    ]
    assert len(bridge._lobby_notices_today_in_this_process) == 0


async def test_a_notice_whose_sender_cant_be_looked_up_goes_in_the_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whether the sender is a linked member is a database read: a blip
    there posts the notice in the channel, with a warning, and never takes
    the message it is about down with it."""
    bridge = _capped_direct_message_bridge(linked=frozenset())

    async def database_down(external_user_id: str) -> bool:
        raise ConnectionError("database failing over")

    bridge._is_linked_member = database_down

    with caplog.at_level(logging.INFO):
        await CollaborationCore._post_sender_notice(
            bridge,
            _message("channel_private", "someone"),
            "Switch Trust redacted part of your message.",
            AdminMessageType.TRUST_REDACTED,
        )

    adapter = bridge._adapter
    assert adapter.notify_privately.await_count == 0
    assert [c.args[0] for c in adapter.admin_message.await_args_list] == ["C1"]
    assert "Could not tell whether someone is a linked member" in caplog.text
    assert "aren't a linked member" not in caplog.text


async def test_a_notice_to_a_stranger_in_a_group_says_why_it_goes_in_the_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _capped_direct_message_bridge(linked=frozenset())

    with caplog.at_level(logging.INFO):
        await CollaborationCore._post_sender_notice(
            bridge,
            _message("channel_private", "stranger"),
            "Switch Trust redacted part of your message.",
            AdminMessageType.TRUST_REDACTED,
        )

    assert bridge._adapter.notify_privately.await_count == 0
    assert "they aren't a linked member" in caplog.text
    assert "Could not tell whether" not in caplog.text
