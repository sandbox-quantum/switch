"""A direct message to the Zulip bot is that person's buddy chat, and
what the bot says to one person goes by DM, against `FakeZulip`."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from sqlalchemy import exc as sa_exc

from switch_core.bridges.collaboration.adapter import (
    ChannelNotBindable,
    PrivateNoticeRefused,
)
from switch_core.bridges.collaboration.models import InboundAppJoin, InboundCommand
from switch_core.bridges.collaboration.zulip.adapter import (
    GROUP_DM_POINTER,
    ZulipAdapter,
    ZulipConnectionConfig,
)

from .zulip_fakes import (
    BOT_EMAIL,
    BOT_ID,
    CONFIG,
    FakeZulip,
    Heard,
    error,
    form,
    html,
    listened_before,
    make_adapter,
    start,
    until,
)

PERSON = 9
OTHER = 11


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    fake.add_user(OTHER, "Other Person")
    return fake


async def _listening(zulip: FakeZulip) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(listened_before(), listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


def _dms(zulip: FakeZulip) -> list[dict[str, str]]:
    return [p for p in zulip.posted() if p["type"] == "direct"]


async def test_a_direct_message_is_the_senders_buddy_chat(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip)
    zulip.dm(PERSON, "hello buddy")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.channel_id == f"dm:{PERSON}"
    assert message.channel_type == "lobby"
    assert message.root_id is None
    assert message.channel_name == "Test Person"


async def test_a_command_in_the_buddy_chat_is_a_lobby_command(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip)
    zulip.dm(PERSON, "!link-account ABC123")
    await until(lambda: len(heard.commands) == 1)
    await adapter.stop()
    command = heard.commands[0]
    assert (command.channel_id, command.channel_type) == (f"dm:{PERSON}", "lobby")
    assert (command.command, command.args) == ("link-account", "ABC123")


async def test_a_direct_message_from_another_bot_is_ignored(zulip: FakeZulip) -> None:
    zulip.add_user(12, "CI Bot", is_bot=True, bot_type=1)
    adapter, heard = await _listening(zulip)
    zulip.dm(12, "ping")
    zulip.dm(PERSON, "after")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert [m.content for m in heard.messages] == ["after"]
    assert _dms(zulip) == []


async def test_a_group_dm_gets_one_pointer_per_conversation_in_a_while(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip)
    zulip.dm(PERSON, "hi all", others=(OTHER,))
    zulip.dm(OTHER, "hello?", others=(PERSON,))
    zulip.dm(PERSON, "now just us")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    pointers = [p for p in _dms(zulip) if p["content"] == GROUP_DM_POINTER]
    assert len(pointers) == 1
    assert json.loads(pointers[0]["to"]) == [PERSON, OTHER]
    assert [m.content for m in heard.messages] == ["now just us"]


async def test_one_person_opening_group_dms_gets_one_pointer_in_a_while(
    zulip: FakeZulip,
) -> None:
    zulip.add_user(12, "Third Person")
    zulip.add_user(13, "Fourth Person")
    adapter, heard = await _listening(zulip)
    zulip.dm(PERSON, "one", others=(OTHER,))
    zulip.dm(PERSON, "two", others=(12,))
    zulip.dm(PERSON, "three", others=(13,))
    zulip.dm(OTHER, "four", others=(12,))
    zulip.dm(PERSON, "now just us")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    pointed = [
        json.loads(p["to"]) for p in _dms(zulip) if p["content"] == GROUP_DM_POINTER
    ]
    assert pointed == [[PERSON, OTHER], [OTHER, 12]]


@pytest.mark.parametrize(
    "answer",
    [lambda: html(502), lambda: error("BAD_REQUEST", "Something went wrong")],
    ids=["an outage", "a refusal"],
)
async def test_a_pointer_zulip_did_not_take_is_said_when_the_message_is_retried(
    zulip: FakeZulip, answer: Any
) -> None:
    ops = zulip.add_stream("ops", bot_in=False, members=(PERSON,))
    for said in (GROUP_DM_POINTER, "isn't in that channel"):
        zulip.fail(
            "POST",
            "/api/v1/messages",
            answer,
            when=lambda request, said=said: said in form(request)["content"],
        )
    adapter, _ = await _listening(zulip)
    zulip.dm(PERSON, "hi all", others=(OTHER,))
    zulip.post(PERSON, ops, "deploys", "@**Switch** come help")
    await until(lambda: not zulip.failures and len(_dms(zulip)) == 4)
    await asyncio.sleep(0.05)
    await adapter.stop()
    contents = [p["content"] for p in _dms(zulip)]
    assert contents.count(GROUP_DM_POINTER) == 2
    assert sum("isn't in that channel" in c for c in contents) == 2


async def test_a_post_to_the_buddy_chat_is_a_direct_message(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip)
    try:
        await adapter.send_message(f"dm:{PERSON}", "switch-buddy", "hi", "123")
        assert await adapter.get_channel_type(f"dm:{PERSON}") == "lobby"
        await adapter.send_typing(f"dm:{PERSON}", "switch-buddy", True)
        await adapter.send_typing("6", "switch-buddy", True)
    finally:
        await adapter.stop()
    sent = _dms(zulip)[-1]
    assert json.loads(sent["to"]) == [PERSON]
    assert sent["content"] == "**switch-buddy:** hi"
    assert zulip.typing == [
        {"op": "start", "type": "direct", "to": json.dumps([PERSON])}
    ]
    assert not zulip.sent("GET", f"/api/v1/streams/dm:{PERSON}")


async def test_typing_zulip_refuses_is_logged_as_a_warning(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    zulip.fail("POST", "/api/v1/typing", lambda: error("BAD_REQUEST", "Invalid user"))
    try:
        await adapter.notify_working(f"dm:{PERSON}", "switch-buddy", None)
    finally:
        await adapter.stop()
    assert [r.levelno for r in caplog.records if "show typing" in r.message] == [
        logging.WARNING
    ]


async def test_a_room_can_never_be_bound_to_a_direct_message(zulip: FakeZulip) -> None:
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    try:
        with pytest.raises(ChannelNotBindable):
            await adapter.require_bindable_channel(f"dm:{PERSON}")
        await adapter.require_bindable_channel("6")
    finally:
        await adapter.stop()


async def test_a_private_notice_names_and_links_the_conversation(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    try:
        await adapter.notify_privately(
            channel_id=str(ops),
            channel_name="ops",
            user_id=str(PERSON),
            content="That room is read-only.",
            thread_root_id="321",
        )
        await adapter.notify_privately(
            channel_id=f"dm:{PERSON}",
            channel_name=None,
            user_id=str(PERSON),
            content="Linked.",
            thread_root_id=None,
        )
    finally:
        await adapter.stop()
    about_channel, in_chat = _dms(zulip)
    assert about_channel["content"].startswith("About your message in #**ops**")
    assert f"/#narrow/channel/{ops}/near/321" in about_channel["content"]
    assert in_chat["content"] == "Linked."


async def test_zulips_refusal_to_reach_someone_is_a_private_notice_refusal(
    zulip: FakeZulip,
) -> None:
    zulip.users[PERSON]["is_active"] = False
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    try:
        with pytest.raises(PrivateNoticeRefused):
            await adapter.notify_privately(
                channel_id="6",
                channel_name="ops",
                user_id=str(PERSON),
                content="hi",
                thread_root_id=None,
            )
    finally:
        await adapter.stop()


async def test_an_answer_that_did_not_land_is_told_by_dm_and_in_the_thread_otherwise(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "go")
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    try:
        await adapter.tell_actor(
            str(ops), str(PERSON), "Test Person", str(root), "Already answered."
        )
        assert "Already answered." in _dms(zulip)[-1]["content"]
        zulip.fail(
            "POST",
            "/api/v1/messages",
            lambda: error("BAD_REQUEST", "'9' is no longer using Zulip."),
        )
        await adapter.tell_actor(
            str(ops), str(PERSON), "Test Person", str(root), "Not allowed."
        )
    finally:
        await adapter.stop()
    in_thread = zulip.posted()[-1]
    assert in_thread["type"] == "stream" and in_thread["topic"] == "deploys"
    assert "Test Person: Not allowed." in in_thread["content"]


async def test_a_channel_zulip_will_not_name_is_called_so_and_logged(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    zulip.fail(
        "GET",
        f"/api/v1/streams/{ops}",
        lambda: error("BAD_REQUEST", "Invalid channel ID"),
    )
    try:
        await adapter.tell_actor(str(ops), str(PERSON), "Test Person", None, "Late.")
    finally:
        await adapter.stop()
    assert _dms(zulip)[-1]["content"].startswith(
        "About your message in a channel Switch is in"
    )
    named = [r for r in caplog.records if f"name Zulip channel {ops}" in r.message]
    assert [r.levelno for r in named] == [logging.WARNING]


async def test_a_command_answer_in_a_channel_goes_by_dm(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    try:
        await adapter.answer_command(
            InboundCommand(
                channel_id=str(ops),
                channel_type="channel_public",
                sender_id=str(PERSON),
                sender_name="Test Person",
                command="whoami",
                args="",
                channel_name="ops",
            ),
            "You are Test Person.",
        )
    finally:
        await adapter.stop()
    assert "You are Test Person." in _dms(zulip)[-1]["content"]


def test_a_dm_is_a_direct_chat_and_a_channel_is_not() -> None:
    """A vote on a poll no card is kept for is answered for the chat it was
    cast in, which asks the adapter whether that chat is a direct one."""
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    assert adapter.is_direct_chat(f"dm:{PERSON}")
    assert not adapter.is_direct_chat("42")


def test_the_buddy_hello_and_link_instructions_point_at_the_dm() -> None:
    adapter = ZulipAdapter(config=ZulipConnectionConfig.model_validate(CONFIG))
    assert "switch-buddy" in adapter.lobby_notice("start")
    instructions = ZulipAdapter.link_code_instructions("ABC123", CONFIG)
    assert "`!link-account ABC123`" in instructions
    assert BOT_EMAIL in instructions and "direct message" in instructions
    assert "API" not in instructions and str(CONFIG["api_key"]) not in instructions
    assert "direct message" in ZulipAdapter.unlink_account_instructions("ana", CONFIG)


async def test_a_linked_members_mention_in_a_public_channel_brings_the_bot_in(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", bot_in=False, members=(PERSON,))
    adapter, heard = await _listening(zulip)
    heard.linked.add(str(PERSON))
    zulip.post(PERSON, ops, "deploys", "@**Switch** come help")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert BOT_ID in zulip.streams[ops]["subscribers"]
    assert [j.channel_id for j in heard.app_joins] == [str(ops)]
    assert heard.app_joins[0].added_by_external_user_id == str(PERSON)


async def test_a_mention_brings_the_bot_into_a_channel_renamed_since_it_was_read(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", bot_in=False, members=(PERSON,))
    adapter, heard = await _listening(zulip)
    heard.linked.add(str(PERSON))
    await adapter._stream(ops)
    zulip.streams[ops]["name"] = "operations"
    zulip.post(PERSON, ops, "deploys", "@**Switch** come help")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert BOT_ID in zulip.streams[ops]["subscribers"]
    assert [s["name"] for s in zulip.streams.values()] == ["operations"]


async def test_a_mention_that_brought_the_bot_in_joins_again_if_switch_was_out(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", bot_in=False, members=(PERSON,))
    adapter, heard = make_adapter(listened_before(), listening=True)
    heard.linked.add(str(PERSON))
    tries = 0

    async def joined(join: InboundAppJoin) -> None:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise sa_exc.OperationalError("SELECT 1", {}, Exception("refused"))
        heard.app_joins.append(join)

    async def into(items: list[Any], item: Any) -> None:
        items.append(item)

    async def ignore(item: object) -> None:
        return None

    await adapter.start(
        lambda m: into(heard.messages, m), ignore, ignore, ignore, joined
    )
    await until(lambda: adapter._queue_id in zulip.queues)
    zulip.post(PERSON, ops, "deploys", "@**Switch** come help")
    await until(lambda: len(heard.messages) == 1)
    await asyncio.sleep(0.05)
    await adapter.stop()
    assert [j.added_by_external_user_id for j in heard.app_joins] == [str(PERSON)]


async def test_anyone_elses_mention_where_the_bot_isnt_is_answered_by_dm_once(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", bot_in=False, members=(PERSON,))
    adapter, heard = await _listening(zulip)
    zulip.post(PERSON, ops, "deploys", "@**Switch** come help")
    zulip.post(PERSON, ops, "deploys", "@**Switch** hello?")
    zulip.post(PERSON, ops, "deploys", "unrelated, no mention")
    await until(lambda: len(_dms(zulip)) == 1)
    await asyncio.sleep(0.05)
    await adapter.stop()
    assert heard.messages == []
    assert "isn't in that channel" in _dms(zulip)[0]["content"]
    assert BOT_ID not in zulip.streams[ops]["subscribers"]
    assert form(zulip.sent("POST", "/api/v1/messages")[0])["to"] == json.dumps([PERSON])


@pytest.mark.parametrize("linked", [False, True], ids=["anyone", "a linked member"])
async def test_a_mention_in_a_private_channel_the_bot_isnt_in_is_answered_by_dm(
    zulip: FakeZulip, linked: bool, caplog: pytest.LogCaptureFixture
) -> None:
    secret = zulip.add_stream("secret", private=True, bot_in=False, members=(PERSON,))
    adapter, heard = await _listening(zulip)
    if linked:
        heard.linked.add(str(PERSON))
    with caplog.at_level(logging.ERROR):
        mention = zulip.post(PERSON, secret, "ops", "@**Switch** help")
        await until(lambda: len(_dms(zulip)) == 1 and mention not in zulip.unread)
        await asyncio.sleep(0.1)
    await adapter.stop()
    assert heard.messages == [] and heard.app_joins == []
    dm = _dms(zulip)[0]
    assert json.loads(dm["to"]) == [PERSON]
    assert "#**secret**" in dm["content"] and "isn't in that channel" in dm["content"]
    assert BOT_ID not in zulip.streams[secret]["subscribers"]
    assert "could not be relayed" not in caplog.text
