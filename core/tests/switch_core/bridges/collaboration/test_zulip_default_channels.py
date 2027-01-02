"""The Switch bot joining the organization's default channels when it first
connects, against `FakeZulip`: each becomes a room as a channel the bot is
added to does, and nothing else is joined."""

from __future__ import annotations

import logging

import pytest

from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter

from .zulip_fakes import (
    BOT_ID,
    FakeZulip,
    Heard,
    error,
    listened_before,
    make_adapter,
    start,
    until,
)

PERSON = 9


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    return fake


async def _listening(
    zulip: FakeZulip, state: dict[str, object] | None
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(state, listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


async def _settled(zulip: FakeZulip, heard: Heard, stream_id: int) -> None:
    """Until the bridge relays a message posted now: it listens only once
    whatever its first connect does is done."""
    zulip.post(PERSON, stream_id, "check", "listening")
    await until(lambda: "listening" in [m.content for m in heard.messages])


def _joined(zulip: FakeZulip) -> set[str]:
    return {s["name"] for s in zulip.streams.values() if BOT_ID in s["subscribers"]}


async def test_a_first_connect_joins_the_public_default_channels_as_rooms(
    zulip: FakeZulip,
) -> None:
    general = zulip.add_stream("general", members=(PERSON,), bot_in=False)
    welcome = zulip.add_stream("welcome", members=(PERSON,), bot_in=False)
    secret = zulip.add_stream("secret", private=True, members=(PERSON,), bot_in=False)
    old = zulip.add_stream("old", bot_in=False)
    zulip.streams[old]["is_archived"] = True
    zulip.add_stream("random", members=(PERSON,), bot_in=False)
    zulip.default_streams = [general, welcome, secret, old]

    adapter, heard = await _listening(zulip, None)
    await until(lambda: len(heard.app_joins) == 2)
    await adapter.stop()

    assert _joined(zulip) == {"general", "welcome"}
    assert sorted(j.channel_id for j in heard.app_joins) == sorted(
        [str(general), str(welcome)]
    )
    assert {j.channel_type for j in heard.app_joins} == {"channel_public"}
    assert [
        j.channel_name for j in heard.app_joins if j.channel_id == str(general)
    ] == ["general"]


async def test_a_bot_that_is_an_admin_still_leaves_a_private_default_channel_out(
    zulip: FakeZulip,
) -> None:
    """An admin may see and join any channel, but a private one is for the
    people its members let in."""
    zulip.bot_is_admin = True
    general = zulip.add_stream("general", members=(PERSON,), bot_in=False)
    secret = zulip.add_stream("secret", private=True, members=(PERSON,), bot_in=False)
    zulip.default_streams = [secret, general]

    adapter, heard = await _listening(zulip, None)
    await until(lambda: len(heard.app_joins) == 1)
    await adapter.stop()

    assert _joined(zulip) == {"general"}


async def test_a_bridge_that_listened_before_joins_nothing(zulip: FakeZulip) -> None:
    """Joined once, when first connected: a default channel someone took the
    bot out of since stays as they left it."""
    general = zulip.add_stream("general", members=(PERSON,), bot_in=False)
    ops = zulip.add_stream("ops", members=(PERSON,))
    zulip.default_streams = [general]

    adapter, heard = await _listening(zulip, listened_before())
    await _settled(zulip, heard, ops)
    await adapter.stop()

    assert _joined(zulip) == {"ops"}
    assert zulip.sent("POST", "/api/v1/users/me/subscriptions") == []
    assert heard.app_joins == []


async def test_a_default_channel_the_bot_is_in_already_is_left_as_it_is(
    zulip: FakeZulip,
) -> None:
    general = zulip.add_stream("general", members=(PERSON,))
    zulip.default_streams = [general]

    adapter, heard = await _listening(zulip, None)
    await _settled(zulip, heard, general)
    await adapter.stop()

    assert zulip.sent("POST", "/api/v1/users/me/subscriptions") == []
    assert heard.app_joins == []


async def test_a_refused_join_is_said_and_the_bridge_listens_all_the_same(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    general = zulip.add_stream("general", members=(PERSON,), bot_in=False)
    ops = zulip.add_stream("ops", members=(PERSON,))
    zulip.default_streams = [general]
    zulip.fail(
        "POST",
        "/api/v1/users/me/subscriptions",
        lambda: error("BAD_REQUEST", "Insufficient permission"),
    )

    with caplog.at_level(logging.WARNING):
        adapter, heard = await _listening(zulip, None)
        await until(lambda: "default channels (general)" in caplog.text)
    zulip.post(PERSON, ops, "deploys", "still heard")
    await until(lambda: [m.content for m in heard.messages] == ["still heard"])
    await adapter.stop()

    assert _joined(zulip) == {"ops"}
    assert heard.app_joins == []


async def test_a_first_position_that_fails_to_save_still_joins_them(
    zulip: FakeZulip,
) -> None:
    """Once a position is saved the bot has connected before, so a first
    connect whose save failed would otherwise never join them."""
    general = zulip.add_stream("general", members=(PERSON,), bot_in=False)
    zulip.default_streams = [general]
    adapter, heard = make_adapter(None, listening=True)
    left = [1]

    async def persist(saved: dict[str, object]) -> None:
        if left[0] > 0:
            left[0] -= 1
            raise RuntimeError("the database is out of reach")
        heard.saved.append(saved)

    adapter.set_adapter_state_persister(persist)
    await start(adapter, heard)
    await until(lambda: len(heard.app_joins) == 1)
    await _settled(zulip, heard, general)
    await until(lambda: bool(heard.saved))
    await adapter.stop()

    assert left == [0]
    assert _joined(zulip) == {"general"}
