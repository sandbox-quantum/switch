"""What the Zulip adapter hears beyond messages: edits, deletions, reactions,
people and the bot joining or leaving channels, and channel changes."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from sqlalchemy import exc as sa_exc

from switch_core.bridges.collaboration.models import (
    InboundAppJoin,
    InboundChannelRemoved,
)
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter

from .zulip_fakes import (
    BOT_ID,
    CLAIM,
    SERVER,
    FakeZulip,
    Heard,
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


async def test_an_edit_reaches_the_room_and_a_rerender_does_not(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    message = zulip.post(PERSON, ops, "deploys", "helo")
    await until(lambda: len(heard.messages) == 1)
    zulip.rerender(message)
    zulip.edit(PERSON, message, "hello @**Switch**")
    await until(lambda: len(heard.edited) == 1)
    await asyncio.sleep(0.03)
    await adapter.stop()
    edited = heard.edited[0]
    assert (edited.channel_id, edited.message_ref) == (str(ops), str(message))
    assert edited.content == "hello @Switch"


async def test_a_deletion_reaches_the_room_in_dms_too(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    in_channel = zulip.post(PERSON, ops, "deploys", "oops")
    in_dm = zulip.dm(PERSON, "oops too")
    await until(lambda: len(heard.messages) == 2)
    zulip.delete(in_channel)
    zulip.delete(in_dm)
    await until(lambda: len(heard.deleted) == 2)
    await adapter.stop()
    assert [(d.channel_id, d.message_ref) for d in heard.deleted] == [
        (str(ops), str(in_channel)),
        (f"dm:{PERSON}", str(in_dm)),
    ]


async def test_a_deleted_topic_root_is_read_again(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    first = zulip.post(PERSON, ops, "deploys", "first")
    second = zulip.post(PERSON, ops, "deploys", "second")
    await until(lambda: len(heard.messages) == 2)
    zulip.delete(first)
    await until(lambda: len(heard.deleted) == 1)
    zulip.post(PERSON, ops, "deploys", "third")
    await until(lambda: len(heard.messages) == 3)
    await adapter.stop()
    assert heard.messages[2].root_id == str(second)


async def test_a_moved_topic_keeps_its_thread(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    root = zulip.post(PERSON, ops, "deploys", "first")
    await until(lambda: len(heard.messages) == 1)
    zulip.move_topic(ops, "deploys", "✔ deploys")
    zulip.post(PERSON, ops, "✔ deploys", "after resolving")
    await until(lambda: len(heard.messages) == 2)
    reply = await adapter.send_message(str(ops), "deployer", "noted", str(root))
    await adapter.stop()
    assert heard.messages[1].root_id == str(root)
    assert reply is not None and zulip.messages[int(reply)]["subject"] == "✔ deploys"


async def test_a_topic_moved_to_another_bridged_channel_stays_in_its_room(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    dev = zulip.add_stream("dev")
    adapter, heard = await _listening(zulip)
    root = zulip.post(PERSON, ops, "deploys", "first")
    second = zulip.post(PERSON, ops, "deploys", "second")
    await until(lambda: len(heard.messages) == 2)
    zulip.move_topic_to_channel(ops, "deploys", dev)
    zulip.edit(PERSON, second, "second, edited")
    zulip.post(PERSON, dev, "deploys", "after the move")
    zulip.post(OTHER, dev, "deploys", "and again")
    await until(lambda: len(heard.messages) == 4 and len(heard.edited) == 1)
    zulip.delete(second)
    await until(lambda: len(heard.deleted) == 1)
    reply = await adapter.send_message(str(ops), "deployer", "noted", str(root))
    await adapter.stop()
    assert (heard.edited[0].channel_id, heard.deleted[0].channel_id) == (
        str(ops),
        str(ops),
    )
    after, again = heard.messages[2:]
    assert after.channel_id == str(dev) and after.root_id is None
    assert again.root_id == after.message_ref
    assert reply is not None
    landed = zulip.messages[int(reply)]
    assert (landed["stream_id"], landed["subject"]) == (ops, "deploys")


async def test_a_topic_moved_in_from_another_room_stays_one_thread_when_resolved(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    dev = zulip.add_stream("dev")
    adapter, heard = await _listening(zulip)
    zulip.post(PERSON, ops, "deploys", "first")
    await until(lambda: len(heard.messages) == 1)
    zulip.move_topic_to_channel(ops, "deploys", dev)
    after = zulip.post(PERSON, dev, "deploys", "after the move")
    await until(lambda: len(heard.messages) == 2)
    zulip.move_topic(dev, "deploys", "✔ deploys")
    zulip.post(OTHER, dev, "✔ deploys", "after resolving")
    await until(lambda: len(heard.messages) == 3)
    await adapter.stop()
    assert heard.messages[1].root_id is None
    assert heard.messages[2].root_id == str(after)


async def _handed_over(adapter: ZulipAdapter, heard: Heard) -> dict[str, object]:
    """The state `adapter` stored, once it has saved the position reached,
    and the adapter stopped."""
    await until(lambda: heard.saved[-1].get("last_event_id") == adapter._last_event_id)
    stored = dict(heard.saved[-1])
    await adapter.stop()
    return stored


async def _resumed(
    zulip: FakeZulip, stored: dict[str, object]
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(stored, listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


async def test_a_topic_moved_after_a_restart_still_reaches_the_room_it_was_relayed_into(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    dev = zulip.add_stream("dev")
    before, heard = await _listening(zulip)
    zulip.post(PERSON, ops, "deploys", "first")
    second = zulip.post(PERSON, ops, "deploys", "second")
    await until(lambda: len(heard.messages) == 2)
    adapter, heard = await _resumed(zulip, await _handed_over(before, heard))
    zulip.move_topic_to_channel(ops, "deploys", dev)
    zulip.edit(PERSON, second, "second, edited")
    zulip.post(PERSON, dev, "deploys", "after the move")
    await until(lambda: len(heard.messages) == 1 and len(heard.edited) == 1)
    zulip.delete(second)
    await until(lambda: len(heard.deleted) == 1)
    await adapter.stop()
    assert (heard.edited[0].channel_id, heard.deleted[0].channel_id) == (
        str(ops),
        str(ops),
    )
    assert heard.messages[0].root_id is None


async def test_a_topic_moved_in_while_switch_was_away_starts_again_in_its_new_room(
    zulip: FakeZulip,
) -> None:
    """The move's event is gone with the queue; the root's edit history, as
    Zulip shows it, still says which channel it was first posted in."""
    ops = zulip.add_stream("ops")
    dev = zulip.add_stream("dev")
    before, heard = await _listening(zulip)
    zulip.post(PERSON, ops, "deploys", "first")
    await until(lambda: len(heard.messages) == 1)
    stored = await _handed_over(before, heard)
    zulip.move_topic_to_channel(ops, "deploys", dev)
    for message in zulip.messages.values():
        if message.get("stream_id") == dev:
            message["edit_history"] = [
                {"user_id": PERSON, "timestamp": 1, "prev_stream": ops, "stream": dev}
            ]
    zulip.expire_queues()
    adapter, heard = await _resumed(zulip, stored)
    zulip.post(PERSON, dev, "deploys", "after the move")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].root_id is None


async def test_a_quote_reply_to_a_message_moved_in_while_away_starts_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    dev = zulip.add_stream("dev")
    before, heard = await _listening(zulip)
    asked = zulip.post(PERSON, ops, "", "can you deploy?")
    await until(lambda: len(heard.messages) == 1)
    stored = await _handed_over(before, heard)
    zulip.move_topic_to_channel(ops, "", dev)
    zulip.messages[asked]["edit_history"] = [
        {"user_id": PERSON, "timestamp": 1, "prev_stream": ops, "stream": dev}
    ]
    zulip.expire_queues()
    adapter, heard = await _resumed(zulip, stored)
    zulip.post(
        OTHER,
        dev,
        "",
        f"@_**Test Person|{PERSON}** [said]({SERVER}/#narrow/channel/{dev}-dev/"
        f"topic//near/{asked}):\n```quote\ncan you deploy?\n```\nyes, main",
    )
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].root_id is None


async def test_peoples_reactions_are_counted_and_the_bots_are_not(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    message = zulip.post(PERSON, ops, "deploys", "nice")
    await until(lambda: len(heard.messages) == 1)
    await adapter.mark_activity(
        str(ops), str(message), agent_name="a", mark="working", on=True
    )
    zulip.react(OTHER, message, "thumbs_up")
    await until(lambda: len(heard.reactions) == 1)
    await asyncio.sleep(0.03)
    await adapter.stop()
    reaction = heard.reactions[0]
    assert (reaction.sender_id, reaction.reaction, reaction.added) == (
        str(OTHER),
        "thumbs_up",
        True,
    )
    assert reaction.channel_id == str(ops) and not reaction.custom


async def test_people_joining_and_leaving_a_channel_join_and_leave_the_room(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    elsewhere = zulip.add_stream("elsewhere", bot_in=False)
    adapter, heard = await _listening(zulip)
    zulip.subscribe(PERSON, ops)
    zulip.subscribe(PERSON, elsewhere)
    zulip.unsubscribe(PERSON, ops)
    await until(lambda: len(heard.leaves) == 1)
    await adapter.stop()
    assert [
        (j.channel_id, j.external_user_id, j.external_username)
        for j in heard.user_joins
    ] == [(str(ops), str(PERSON), "Test Person")]
    assert (heard.leaves[0].channel_id, heard.leaves[0].external_user_id) == (
        str(ops),
        str(PERSON),
    )


async def test_the_bot_added_to_a_channel_bridges_it(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops", bot_in=False)
    adapter, heard = await _listening(zulip)
    zulip.subscribe(BOT_ID, ops)
    await until(lambda: len(heard.app_joins) == 1)
    await adapter.stop()
    assert (heard.app_joins[0].channel_id, heard.app_joins[0].channel_name) == (
        str(ops),
        "ops",
    )


async def test_the_bot_added_is_reported_again_if_switch_was_out_the_first_time(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops", bot_in=False)
    adapter, heard = make_adapter(listened_before(), listening=True)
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
    zulip.subscribe(BOT_ID, ops)
    await until(lambda: len(heard.app_joins) == 1)
    await adapter.stop()
    assert tries == 2


async def test_a_channel_switch_creates_is_not_reported_as_the_bot_added(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip)
    created = await adapter.create_channel("new-room", "")
    zulip.post(PERSON, int(created.id), "t", "hello")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.app_joins == []


async def test_a_channel_being_created_is_not_reported_while_zulip_is_asked_its_id(
    zulip: FakeZulip,
) -> None:
    zulip.clock_offset = -3600.0
    adapter, heard = await _listening(zulip)

    async def after_the_listener_heard(request: httpx.Request) -> httpx.Response:
        made = [sid for sid, s in zulip.streams.items() if s["name"] == "new-room"]
        if made:
            await until(lambda: made[0] in (adapter._subscribed or set()))
        return await zulip._route(request)

    zulip.on("GET", "/api/v1/get_stream_id", after_the_listener_heard)
    created = await adapter.create_channel("new-room", "")
    zulip.post(PERSON, int(created.id), "t", "hello")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.app_joins == []


async def test_a_channel_another_process_creates_is_not_reported_as_the_bot_added(
    zulip: FakeZulip,
) -> None:
    holder, heard = await _listening(zulip)
    quiet, quiet_heard = make_adapter(None, listening=False)
    await start(quiet, quiet_heard)
    try:
        created = await quiet.create_channel("new-room", "")
    finally:
        await quiet.stop()
    zulip.post(PERSON, int(created.id), "t", "hello")
    await until(lambda: len(heard.messages) == 1)
    await holder.stop()
    assert heard.app_joins == []


async def test_the_bot_added_back_to_a_channel_it_made_long_ago_bridges_it(
    zulip: FakeZulip,
) -> None:
    old = zulip.add_stream("old-room", bot_in=False, creator=BOT_ID)
    zulip.streams[old]["date_created"] -= 3600
    adapter, heard = await _listening(zulip)
    zulip.subscribe(BOT_ID, old)
    await until(lambda: len(heard.app_joins) == 1)
    await adapter.stop()
    assert heard.app_joins[0].channel_id == str(old)


async def test_the_bot_added_to_an_archived_channel_does_not_bridge_it(
    zulip: FakeZulip,
) -> None:
    old = zulip.add_stream("old", bot_in=False)
    zulip.streams[old]["is_archived"] = True
    adapter, heard = await _listening(zulip)
    zulip.subscribe(BOT_ID, old)
    await until(lambda: old in (adapter._subscribed or set()))
    await adapter.stop()
    assert heard.app_joins == []


async def test_the_bot_taken_out_unlinks_the_room_and_drops_its_backlog(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    zulip.unread.add(zulip.post(PERSON, ops, "x", "backlog"))
    await until(lambda: len(heard.messages) == 1)
    zulip.unread.add(next(iter(zulip.messages)))
    zulip.unsubscribe(BOT_ID, ops)
    await until(lambda: len(heard.removed) == 1)
    await until(lambda: zulip.unread == set())
    await adapter.stop()
    assert (heard.removed[0].channel_id, heard.removed[0].deleted) == (str(ops), False)


async def test_a_queue_lost_while_listening_lines_channels_up_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    leaving = zulip.add_stream("leaving")
    joining = zulip.add_stream("joining", bot_in=False)
    adapter, heard = make_adapter(listened_before(), listening=True)
    synced: list[list[str]] = []
    adapter.set_member_sync_hooks(
        bridged_channels=lambda: {str(ops), str(leaving), f"dm:{PERSON}"},
        request_sync=synced.append,
    )
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    lost = adapter._queue_id
    zulip.expire_queues()
    zulip.subscribe(PERSON, ops)
    zulip.subscribe(BOT_ID, joining)
    zulip.unsubscribe(BOT_ID, leaving)
    await until(lambda: adapter._queue_id not in (None, lost))
    await adapter.stop()
    assert [j.channel_id for j in heard.app_joins] == [str(joining)]
    assert [r.channel_id for r in heard.removed] == [str(leaving)]
    assert synced == [[str(ops)]]


async def test_a_channel_archived_while_the_queue_was_lost_unlinks_its_room(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    kept = zulip.add_stream("kept")
    old = zulip.add_stream("old")
    zulip.streams[old]["is_archived"] = True
    state = {"bot": CLAIM, "queue_id": zulip.open_queue(), "last_event_id": -1}
    adapter, heard = make_adapter(state, listening=True)
    synced: list[list[str]] = []
    adapter.set_member_sync_hooks(
        bridged_channels=lambda: {str(ops), str(kept)}, request_sync=synced.append
    )
    await start(adapter, heard)
    zulip.post(PERSON, ops, "deploys", "the resumed queue is read")
    await until(lambda: len(heard.messages) == 1)
    lost = adapter._queue_id
    zulip.expire_queues()
    zulip.archive(ops)
    with caplog.at_level(logging.WARNING):
        await until(lambda: adapter._queue_id not in (None, lost))
    await adapter.stop()
    assert len(zulip.registrations) == 1
    assert [(r.channel_id, r.deleted) for r in heard.removed] == [(str(ops), False)]
    assert heard.app_joins == []
    assert synced == [[str(kept)]]
    assert "archived Zulip channel" not in caplog.text


async def test_a_channel_left_while_the_queue_was_lost_is_reported_again_if_switch_was_out(
    zulip: FakeZulip,
) -> None:
    leaving = zulip.add_stream("leaving")
    adapter, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def removed(event: InboundChannelRemoved) -> None:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise sa_exc.OperationalError("SELECT 1", {}, Exception("refused"))
        heard.removed.append(event)

    async def ignore(item: object) -> None:
        return None

    adapter.set_takeback_handlers(
        on_message_deleted=ignore, on_message_edited=ignore, on_channel_removed=removed
    )
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    lost = adapter._queue_id
    zulip.expire_queues()
    zulip.unsubscribe(BOT_ID, leaving)
    await until(lambda: len(heard.removed) == 1)
    await adapter.stop()
    assert tries == 2
    assert [r.channel_id for r in heard.removed] == [str(leaving)]
    assert adapter._queue_id != lost


async def test_a_stored_queue_found_gone_at_start_lines_nothing_up(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)
    synced: list[list[str]] = []
    adapter.set_member_sync_hooks(
        bridged_channels=lambda: {str(ops)}, request_sync=synced.append
    )
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert len(zulip.registrations) == 1
    assert synced == []
    assert heard.app_joins == [] and heard.removed == []


async def test_an_archived_channel_unlinks_its_room_and_keeps_its_history(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    zulip.archive(ops)
    await until(lambda: len(heard.removed) == 1)
    await adapter.stop()
    assert (heard.removed[0].channel_id, heard.removed[0].deleted) == (str(ops), False)


async def test_renames_and_privacy_changes_follow_the_room(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    zulip.rename(ops, "operations")
    zulip.make_private(ops)
    await until(lambda: len(heard.typed) == 1)
    await adapter.stop()
    assert heard.renamed == [(str(ops), "ops", "operations")]
    assert heard.typed == [(str(ops), "channel_private")]
