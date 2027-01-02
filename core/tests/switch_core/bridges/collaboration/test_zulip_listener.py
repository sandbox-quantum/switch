"""The Zulip adapter's listener: registering, catching up, resuming, holding
the bridge, and what it relays, against `FakeZulip`."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from sqlalchemy import exc as sa_exc

from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.models import InboundMessage, PendingFile
from switch_core.bridges.collaboration.zulip import adapter as zulip_adapter
from switch_core.bridges.collaboration.zulip.adapter import EVENT_TYPES, ZulipAdapter
from switch_core.bridges.collaboration.zulip.text import UPLOAD_PATH
from switch_core.outbound import OutboundHostUnresolved

from .zulip_fakes import (
    BOT_ID,
    CLAIM,
    NOTIFICATION_BOT_ID,
    SERVER,
    FakeZulip,
    Heard,
    error,
    form,
    html,
    listened_before,
    make_adapter,
    ok,
    rate_limited,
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


async def _listening(
    zulip: FakeZulip, state: dict[str, object] | None
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(state, listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


def _content(heard: Heard) -> list[str]:
    return [m.content for m in heard.messages]


def _dropped() -> httpx.Response:
    raise httpx.ConnectError("the connection to Zulip dropped")


def _unresolved() -> httpx.Response:
    raise OutboundHostUnresolved("zulip.example.com does not resolve")


# ── Registering ──────────────────────────────────────────────────────────────


async def test_a_queue_asks_for_every_event_a_room_needs(zulip: FakeZulip) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    await adapter.stop()
    registered = zulip.registrations[0]
    assert json.loads(registered["event_types"]) == list(EVENT_TYPES)
    assert set(json.loads(registered["fetch_event_types"])) >= {
        "realm",
        "realm_user",
        "subscription",
        "message",
    }
    assert json.loads(registered["client_capabilities"])["notification_settings_null"]
    assert registered["apply_markdown"] == "false"
    assert registered["idle_queue_timeout"] == "3600"


async def test_an_older_server_is_not_asked_for_a_longer_queue(
    zulip: FakeZulip,
) -> None:
    zulip.feature_level = 450
    adapter, _ = await _listening(zulip, listened_before())
    await adapter.stop()
    assert "idle_queue_timeout" not in zulip.registrations[0]


async def test_the_organizations_limits_are_used(zulip: FakeZulip) -> None:
    zulip.realm.update(max_message_length=5000, max_topic_length=40)
    adapter, _ = await _listening(zulip, listened_before())
    await adapter.stop()
    assert adapter.rich_fallback_limit() == 5000 - 200
    assert adapter._topic_limit == 40


# ── Catching up ──────────────────────────────────────────────────────────────


async def test_the_first_start_relays_the_last_day_and_marks_older_unread_read(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "old", "two days ago", age_seconds=2 * 86400)
    zulip.post(PERSON, ops, "recent", "an hour ago", age_seconds=3600)
    with caplog.at_level(logging.WARNING):
        adapter, heard = await _listening(zulip, None)
    zulip.post(PERSON, ops, "new", "after")
    await until(lambda: _content(heard) == ["an hour ago", "after"])
    await adapter.stop()
    assert zulip.unread == set()
    assert heard.saved[-1]["bot"] == CLAIM
    assert "first start: 1 unread messages older than 24 hours" in caplog.text


async def test_a_first_start_whose_position_was_never_saved_still_relays_later(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(None, listening=True)

    async def refused(state: dict[str, object]) -> None:
        raise RuntimeError("the database is down")

    adapter.set_adapter_state_persister(refused)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    zulip.expire_queues()
    zulip.post(PERSON, ops, "deploys", "while the queue was gone")
    await until(lambda: _content(heard) == ["while the queue was gone"])
    await adapter.stop()
    assert len(zulip.registrations) == 2


async def test_state_kept_for_another_bot_is_dropped_and_the_start_is_a_first(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    queue = zulip.open_queue()
    zulip.post(PERSON, ops, "old", "two days ago", age_seconds=2 * 86400)
    zulip.post(PERSON, ops, "recent", "an hour ago", age_seconds=3600)
    moved = {
        "bot": f"Zulip bot old-bot@zulip.example.com on {SERVER}",
        "queue_id": queue,
        "last_event_id": -1,
        "polls": {"77": {"channel": str(ops), "options": 2, "seen": []}},
    }
    with caplog.at_level(logging.WARNING):
        adapter, heard = await _listening(zulip, moved)
    await adapter.stop()
    assert _content(heard) == ["an hour ago"]
    assert adapter._queue_id != queue
    assert len(zulip.registrations) == 1
    assert adapter._poll_records == {}
    assert heard.saved[-1]["bot"] == CLAIM
    assert "what it kept about the bot it connected before is dropped" in caplog.text


async def test_what_arrived_while_away_is_relayed_oldest_first_and_marked_read(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    for n in range(3):
        zulip.post(PERSON, ops, "deploys", f"message {n}")
    adapter, heard = await _listening(zulip, listened_before())
    await adapter.stop()
    assert _content(heard) == ["message 0", "message 1", "message 2"]
    assert zulip.unread == set()


async def test_a_general_chat_message_that_arrived_while_away_roots_its_own_thread(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    asked = zulip.post(PERSON, ops, "", "anyone around?")
    adapter, heard = await _listening(zulip, listened_before())
    await adapter.stop()
    assert _content(heard) == ["anyone around?"]
    assert heard.messages[0].message_ref == str(asked)
    assert heard.messages[0].root_id is None


async def test_catch_up_stops_at_seven_days(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "deploys", "ancient", age_seconds=8 * 86400)
    zulip.post(PERSON, ops, "deploys", "two days old", age_seconds=2 * 86400)
    zulip.post(PERSON, ops, "deploys", "recent", age_seconds=3600)
    with caplog.at_level(logging.WARNING):
        adapter, heard = await _listening(zulip, listened_before())
    await adapter.stop()
    assert _content(heard) == ["two days old", "recent"]
    assert zulip.unread == set()
    assert "1 unread Zulip messages older than 7 days" in caplog.text


async def test_catch_up_reads_on_page_after_page(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(zulip_adapter, "_UNREAD_PAGE", 3)
    ops = zulip.add_stream("ops")
    posted = [zulip.post(PERSON, ops, "deploys", f"message {n}") for n in range(8)]
    # The first page is the oldest unread and the three after it, so the
    # fourth message is the anchor the second page starts after.
    poison = posted[3]
    adapter, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def hear(message: InboundMessage) -> None:
        nonlocal tries
        if message.message_ref == str(poison):
            tries += 1
            raise ValueError("this message breaks the bridge")
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)
    await until(lambda: zulip.unread == set())
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert _content(heard) == [f"message {n}" for n in range(8) if n != 3]
    assert tries == 3
    unread_pages = [
        r
        for r in zulip.sent("GET", "/api/v1/messages")
        if "unread" in r.url.params.get("narrow", "")
    ]
    # Three pages the first time, then one for each walk that reads the
    # message again.
    assert len(unread_pages) == 5


async def test_every_call_catch_up_makes_is_paced(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = zulip.add_stream("ops")
    for n in range(3):
        zulip.post(PERSON, ops, f"topic {n}", f"message {n}")
    adapter, heard = make_adapter(listened_before(), listening=True)
    paced = 0
    pace = adapter._pace

    async def counted() -> None:
        nonlocal paced
        paced += 1
        await pace()

    monkeypatch.setattr(adapter, "_pace", counted)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    paths = [r.url.path for r in zulip.requests]
    registered = paths.index("/api/v1/register")
    polled = paths.index("/api/v1/events", registered)
    assert len(heard.messages) == 3
    assert paced == polled - registered - 1 > 3


@pytest.mark.parametrize(
    ("feature_level", "warned"),
    [(450, True), (530, False)],
    ids=["zulip's own queue lifetime", "a queue lifetime asked for"],
)
async def test_a_catch_up_that_outlived_its_queue_says_what_was_lost(
    zulip: FakeZulip,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    feature_level: int,
    warned: bool,
) -> None:
    monkeypatch.setattr(zulip_adapter, "_DEFAULT_QUEUE_TIMEOUT_SECONDS", 0)
    zulip.feature_level = feature_level
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "deploys", "waiting")
    with caplog.at_level(logging.WARNING):
        adapter, heard = await _listening(zulip, listened_before())
    await adapter.stop()
    assert _content(heard) == ["waiting"]
    assert ("longer than Zulip keeps a queue nobody polls" in caplog.text) is warned


async def _start_hearing(
    zulip: FakeZulip, hear: object, heard: Heard, adapter: ZulipAdapter
) -> None:
    async def ignore(item: object) -> None:
        return None

    await adapter.start(hear, ignore, ignore, ignore, ignore)  # type: ignore[arg-type]
    await until(lambda: adapter._queue_id in zulip.queues)


async def test_a_message_that_fails_is_left_unread_and_the_rest_are_relayed(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "deploys", "fine")
    poison = zulip.post(PERSON, ops, "deploys", "poison")
    zulip.post(PERSON, ops, "deploys", "also fine")
    adapter, heard = make_adapter(listened_before(), listening=True)
    adapter.relay_retry_seconds = 60.0

    async def hear(message: InboundMessage) -> None:
        if message.content == "poison":
            raise ValueError("this message breaks the bridge")
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)
    await adapter.stop()
    assert _content(heard) == ["fine", "also fine"]
    assert zulip.unread == {poison}


@pytest.mark.parametrize("live", [True, False], ids=["from the queue", "catch-up"])
async def test_a_message_that_failed_once_is_read_again_and_relayed(
    zulip: FakeZulip, live: bool
) -> None:
    ops = zulip.add_stream("ops")
    if not live:
        zulip.post(PERSON, ops, "deploys", "flaky")
    adapter, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def hear(message: InboundMessage) -> None:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise ValueError("this message breaks the bridge, once")
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)
    if live:
        zulip.post(PERSON, ops, "deploys", "flaky")
    await until(lambda: _content(heard) == ["flaky"] and zulip.unread == set())
    await adapter.stop()
    assert tries == 2


async def test_reading_unread_again_is_tried_again_when_it_fails(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def hear(message: InboundMessage) -> None:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise ValueError("this message breaks the bridge, once")
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)
    zulip.fail(
        "GET",
        "/api/v1/messages",
        lambda: error("BAD_REQUEST", "Zulip refused this once"),
        when=lambda r: "unread" in r.url.params.get("narrow", ""),
    )
    zulip.post(PERSON, ops, "deploys", "flaky")
    await until(lambda: _content(heard) == ["flaky"] and zulip.unread == set())
    await adapter.stop()
    assert not zulip.failures


async def test_a_message_that_keeps_failing_is_marked_read_after_three_tries(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def hear(message: InboundMessage) -> None:
        nonlocal tries
        tries += 1
        raise ValueError("this message breaks the bridge")

    await _start_hearing(zulip, hear, heard, adapter)
    with caplog.at_level(logging.ERROR):
        poison = zulip.post(PERSON, ops, "deploys", "poison")
        await until(lambda: zulip.unread == set())
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert tries == 3
    assert f"Zulip message {poison} could not be relayed in 3 tries" in caplog.text


async def test_whoever_resumes_the_queue_reads_a_failed_message_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = make_adapter(listened_before(), listening=True)
    first.relay_retry_seconds = 60.0

    async def refuse(message: InboundMessage) -> None:
        raise ValueError("this message breaks the bridge, here")

    await _start_hearing(zulip, refuse, heard, first)
    flaky = zulip.post(PERSON, ops, "deploys", "flaky")
    await until(lambda: first._relay_failures.get(flaky) == 1)
    await until(lambda: heard.saved[-1]["last_event_id"] == first._last_event_id)
    stored = dict(heard.saved[-1])
    await first.stop()
    second, heard_again = await _listening(zulip, stored)
    await until(lambda: _content(heard_again) == ["flaky"] and zulip.unread == set())
    await second.stop()
    assert len(zulip.registrations) == 1


async def test_a_message_that_keeps_failing_runs_out_of_tries_across_holders(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = make_adapter(listened_before(), listening=True)
    first.relay_retry_seconds = 60.0
    tries = 0

    async def refuse(message: InboundMessage) -> None:
        nonlocal tries
        tries += 1
        raise ValueError("this message breaks the bridge")

    await _start_hearing(zulip, refuse, heard, first)
    poison = zulip.post(PERSON, ops, "deploys", "poison")
    await until(lambda: tries == 1)
    await until(lambda: heard.saved[-1]["last_event_id"] == first._last_event_id)
    stored = dict(heard.saved[-1])
    await first.stop()
    second, heard_again = make_adapter(stored, listening=True)
    with caplog.at_level(logging.ERROR):
        await _start_hearing(zulip, refuse, heard_again, second)
        await until(lambda: zulip.unread == set())
    await asyncio.sleep(0.1)
    await second.stop()
    assert tries == 3
    assert f"Zulip message {poison} could not be relayed in 3 tries" in caplog.text


def _walking_again(request: httpx.Request) -> bool:
    return "unread" in request.url.params.get("narrow", "")


@pytest.mark.parametrize("graceful", [True, False], ids=["handed over", "lost"])
async def test_a_save_while_reading_unread_again_still_leaves_them_to_read(
    zulip: FakeZulip, graceful: bool
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = make_adapter(listened_before(), listening=True)

    async def refuse(message: InboundMessage) -> None:
        raise ValueError("this message breaks the bridge, here")

    await _start_hearing(zulip, refuse, heard, first)
    flaky = zulip.post(PERSON, ops, "deploys", "flaky")

    async def save_then_let_go_mid_walk(request: httpx.Request) -> httpx.Response:
        if (
            _walking_again(request)
            and heard.holds
            and first._relay_failures.get(flaky) == 1
        ):
            # Another task saves meanwhile, as one posting a request card does.
            await asyncio.create_task(first._save_state())
            heard.holds = False
            heard.handing_over = graceful
        return await zulip._route(request)

    zulip.on("GET", "/api/v1/messages", save_then_let_go_mid_walk)
    await until(lambda: not heard.holds)
    await first.stop()
    zulip.overrides.clear()
    second, heard_again = await _listening(zulip, dict(heard.saved[-1]))
    await until(lambda: _content(heard_again) == ["flaky"] and zulip.unread == set())
    await second.stop()


async def test_a_stop_while_reading_unread_again_leaves_them_to_read(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = make_adapter(listened_before(), listening=True)
    first.relay_retry_seconds = 0.0

    async def refuse(message: InboundMessage) -> None:
        raise ValueError("this message breaks the bridge, here")

    await _start_hearing(zulip, refuse, heard, first)
    first.position_save_seconds = 3600.0
    walking = asyncio.Event()

    async def stall_the_walk(request: httpx.Request) -> httpx.Response:
        if _walking_again(request):
            walking.set()
            await asyncio.sleep(3600)
        return await zulip._route(request)

    zulip.on("GET", "/api/v1/messages", stall_the_walk)
    zulip.post(PERSON, ops, "deploys", "flaky")
    await asyncio.wait_for(walking.wait(), 3.0)
    await first.stop()
    zulip.overrides.clear()
    second, heard_again = await _listening(zulip, dict(heard.saved[-1]))
    await until(lambda: _content(heard_again) == ["flaky"] and zulip.unread == set())
    await second.stop()


async def test_tries_counted_while_reading_unread_again_are_saved_as_it_stops(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(zulip_adapter, "_UNREAD_PAGE", 1)
    ops = zulip.add_stream("ops")
    first, heard = make_adapter(listened_before(), listening=True)
    tries = 0

    async def refuse_poison(message: InboundMessage) -> None:
        nonlocal tries
        if message.content != "poison":
            heard.messages.append(message)
            return
        tries += 1
        if tries == 2:
            # Lost between pages of the walk, after the second try counted.
            heard.holds = False
            heard.handing_over = True
        raise ValueError("this message breaks the bridge")

    await _start_hearing(zulip, refuse_poison, heard, first)
    zulip.post(PERSON, ops, "deploys", "poison")
    zulip.post(PERSON, ops, "deploys", "fine")
    await until(lambda: not heard.holds)
    await first.stop()
    second, heard_again = make_adapter(dict(heard.saved[-1]), listening=True)
    await _start_hearing(zulip, refuse_poison, heard_again, second)
    await until(lambda: zulip.unread == set())
    await asyncio.sleep(0.1)
    await second.stop()
    assert tries == 3


@pytest.mark.parametrize(
    "failure",
    [
        sa_exc.OperationalError("SELECT 1", {}, Exception("connection refused")),
        sa_exc.TimeoutError("QueuePool limit reached"),
        TimeoutError("the statement timed out"),
    ],
    ids=["operational error", "pool timeout", "timeout"],
)
@pytest.mark.parametrize("live", [True, False], ids=["from the queue", "catch-up"])
async def test_switchs_database_failing_is_waited_out_not_counted(
    zulip: FakeZulip, failure: Exception, live: bool
) -> None:
    ops = zulip.add_stream("ops")
    if not live:
        zulip.post(PERSON, ops, "deploys", "hello")
    adapter, heard = make_adapter(listened_before(), listening=True)
    adapter.relay_retry_seconds = 60.0
    tries = 0

    async def hear(message: InboundMessage) -> None:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise failure
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)
    if live:
        zulip.post(PERSON, ops, "deploys", "hello")
    await until(lambda: _content(heard) == ["hello"] and zulip.unread == set())
    await adapter.stop()
    assert adapter._rewalk_at is None


async def test_a_failure_zulip_may_not_repeat_is_waited_out_without_starting_over(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    for n in range(3):
        zulip.post(PERSON, ops, f"topic {n}", f"message {n}")
    topic_lookups = 0

    async def flaky_topics(request: httpx.Request) -> httpx.Response:
        nonlocal topic_lookups
        if '"topic"' in request.url.params.get("narrow", ""):
            topic_lookups += 1
            if topic_lookups == 2:
                return html(502)
        return await zulip._route(request)

    zulip.on("GET", "/api/v1/messages", flaky_topics)
    adapter, heard = await _listening(zulip, listened_before())
    await adapter.stop()
    assert _content(heard) == ["message 0", "message 1", "message 2"]
    assert topic_lookups == 4
    unread_pages = [
        r
        for r in zulip.sent("GET", "/api/v1/messages")
        if "unread" in r.url.params.get("narrow", "")
    ]
    assert len(unread_pages) == 1
    assert len(zulip.registrations) == 1


async def test_a_message_deleted_before_its_read_mark_counts_as_done(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)

    async def hear(message: InboundMessage) -> None:
        heard.messages.append(message)
        zulip.delete(int(message.message_ref))

    async def ignore(item: object) -> None:
        return None

    await adapter.start(hear, ignore, ignore, ignore, ignore)
    await until(lambda: adapter._queue_id in zulip.queues)
    zulip.post(PERSON, ops, "deploys", "gone soon")
    zulip.post(PERSON, ops, "deploys", "stays")
    await until(lambda: len(heard.messages) == 2)
    await until(lambda: zulip.unread == set())
    await adapter.stop()
    assert adapter._unmarked == []


async def test_a_refused_read_mark_is_retried_one_by_one(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    marked_before = len(zulip.sent("POST", "/api/v1/messages/flags"))
    good = zulip.post(PERSON, ops, "deploys", "one")
    bad = zulip.post(PERSON, ops, "deploys", "two")
    zulip.fail(
        "POST",
        "/api/v1/messages/flags",
        lambda: error("BAD_REQUEST", "Invalid message flag operation"),
        times=10,
        when=lambda r: str(bad) in form(r).get("messages", ""),
    )
    await until(lambda: len(heard.messages) == 2 and good not in zulip.unread)
    await asyncio.sleep(0.05)
    await adapter.stop()
    marks = [
        json.loads(form(r)["messages"])
        for r in zulip.sent("POST", "/api/v1/messages/flags")[marked_before:]
    ]
    assert marks == [[good, bad], [good], [bad]]
    assert bad in zulip.unread


async def test_a_read_mark_zulip_could_not_take_goes_with_the_next(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.fail("POST", "/api/v1/messages/flags", lambda: html(503))
    first = zulip.post(PERSON, ops, "deploys", "one")
    await until(lambda: adapter._unmarked == [first])
    zulip.post(PERSON, ops, "deploys", "two")
    await until(lambda: zulip.unread == set())
    await adapter.stop()
    assert _content(heard) == ["one", "two"]


# ── The queue ────────────────────────────────────────────────────────────────


async def test_a_new_holder_resumes_the_stored_queue(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    first, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "before the hand-over")
    await until(lambda: len(heard.messages) == 1)
    await until(lambda: heard.saved[-1].get("last_event_id") == first._last_event_id)
    stored = dict(heard.saved[-1])
    await first.stop()
    zulip.post(PERSON, ops, "deploys", "during the hand-over")
    second, heard_again = await _listening(zulip, stored)
    await until(lambda: _content(heard_again) == ["during the hand-over"])
    await second.stop()
    assert len(zulip.registrations) == 1


async def test_a_resume_that_could_not_load_the_bots_channels_is_tried_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    elsewhere = zulip.add_stream("elsewhere", bot_in=False)
    queue = zulip.open_queue()
    zulip.fail("GET", "/api/v1/users/me/subscriptions", lambda: html(502))
    state = {"bot": CLAIM, "queue_id": queue, "last_event_id": -1}
    adapter, heard = await _listening(zulip, state)
    zulip.subscribe(PERSON, elsewhere)
    zulip.subscribe(PERSON, ops)
    await until(lambda: len(heard.user_joins) == 1)
    await asyncio.sleep(0.03)
    await adapter.stop()
    assert [j.channel_id for j in heard.user_joins] == [str(ops)]
    assert zulip.registrations == []
    assert len(zulip.sent("GET", "/api/v1/users/me/subscriptions")) == 2


async def test_zulip_is_told_only_of_the_position_saved(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    adapter.position_save_seconds = 3600.0
    for n in range(3):
        zulip.post(PERSON, ops, "deploys", f"message {n}")
        await until(lambda: len(heard.messages) == n + 1)
    await adapter.stop()
    saved = {-1} | {int(state["last_event_id"]) for state in heard.saved}  # type: ignore[call-overload]
    acknowledged = {
        int(r.url.params["last_event_id"]) for r in zulip.sent("GET", "/api/v1/events")
    }
    assert acknowledged <= saved, f"told Zulip of {acknowledged}, saved {saved}"


def _refusing_saves(adapter: ZulipAdapter, heard: Heard, times: int) -> None:
    """Refuse the next `times` saves of the bridge's state, as a database out
    of reach would, and keep the ones after."""
    left = [times]

    async def persist(saved: dict[str, object]) -> None:
        if left[0] > 0:
            left[0] -= 1
            raise RuntimeError("the database is out of reach")
        heard.saved.append(saved)

    adapter.set_adapter_state_persister(persist)


async def test_a_new_queue_is_told_of_nothing_before_its_position_is_saved(
    zulip: FakeZulip,
) -> None:
    """What happened while the queue was registered is in what Zulip answered
    with, but Zulip is told of it only once the queue's position is saved."""
    zulip.events_while_registering = 3
    adapter, heard = make_adapter(listened_before(), listening=True)
    _refusing_saves(adapter, heard, times=1)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues and bool(heard.saved))
    await adapter.stop()
    polls = [
        int(r.url.params["last_event_id"])
        for r in zulip.sent("GET", "/api/v1/events")
        if r.url.params["queue_id"] == adapter._queue_id
    ]
    assert polls[0] == -1
    assert heard.saved[0]["queue_id"] == adapter._queue_id
    assert heard.saved[0]["last_event_id"] == 2


async def test_a_position_that_failed_to_save_is_saved_at_the_next_chance(
    zulip: FakeZulip,
) -> None:
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    # Longer than the host has been up, so a first save the throttle held
    # back on a freshly booted host shows here.
    adapter.position_save_seconds = time.monotonic() + 3600.0
    _refusing_saves(adapter, heard, times=1)
    adapter._queue_id = "queue-read"
    adapter._last_event_id = 7
    with pytest.raises(zulip_adapter._StateNotSaved):
        await adapter._save_position(force=False)
    adapter._last_event_id = 8
    await adapter._save_position(force=False)
    assert [(s["queue_id"], s["last_event_id"]) for s in heard.saved] == [
        ("queue-read", 8)
    ]
    await adapter.stop()


async def test_a_holder_that_lost_the_bridge_unsaved_leaves_the_queue_resumable(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = await _listening(zulip, listened_before())
    first.position_save_seconds = 3600.0
    zulip.post(PERSON, ops, "deploys", "one")
    zulip.post(PERSON, ops, "deploys", "two")
    await until(lambda: len(heard.messages) == 2)
    heard.holds = False
    stored = dict(heard.saved[-1])
    await first.stop()
    zulip.post(PERSON, ops, "deploys", "three")
    second, heard_again = await _listening(zulip, stored)
    await until(lambda: "three" in _content(heard_again))
    await second.stop()
    assert len(zulip.registrations) == 1


async def test_a_queue_that_let_go_of_the_stored_position_is_made_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    queue = zulip.open_queue()
    zulip.queues[queue].newest_pruned_id = 5
    zulip.queues[queue].next_id = 6
    zulip.post(PERSON, ops, "deploys", "after the last save")
    state = {"bot": CLAIM, "queue_id": queue, "last_event_id": 2}
    adapter, heard = await _listening(zulip, state)
    await until(lambda: _content(heard) == ["after the last save"])
    await adapter.stop()
    assert len(zulip.registrations) == 1
    assert adapter._queue_id != queue


async def test_a_queue_that_could_not_be_caught_up_on_is_deleted(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    zulip.post(PERSON, ops, "deploys", "waiting")
    zulip.fail(
        "GET",
        "/api/v1/messages",
        lambda: error("BAD_REQUEST", "Zulip refused this once"),
        when=lambda r: "unread" in r.url.params.get("narrow", ""),
    )
    adapter, heard = await _listening(zulip, listened_before())
    await until(lambda: _content(heard) == ["waiting"])
    await adapter.stop()
    assert len(zulip.registrations) == 2
    deleted = [r.url.params["queue_id"] for r in zulip.sent("DELETE", "/api/v1/events")]
    assert len(deleted) == 1 and deleted[0] != adapter._queue_id
    assert list(zulip.queues) == [adapter._queue_id]


async def test_stopping_saves_the_position_reached(zulip: FakeZulip) -> None:
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    adapter._queue_id = "queue-read"
    adapter._last_event_id = 7
    await adapter.stop()
    assert heard.saved[-1]["queue_id"] == "queue-read"
    assert heard.saved[-1]["last_event_id"] == 7


async def test_a_graceful_hand_over_still_saves_the_position_reached(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)
    adapter.position_save_seconds = 3600.0

    async def hand_over_mid_message(message: InboundMessage) -> None:
        heard.messages.append(message)
        heard.holds = False
        heard.handing_over = True

    await _start_hearing(zulip, hand_over_mid_message, heard, adapter)
    in_hand = zulip.post(PERSON, ops, "deploys", "in hand at the hand-over")
    await until(lambda: in_hand not in zulip.unread)
    await adapter.stop()
    assert heard.saved[-1]["queue_id"] == adapter._queue_id
    assert heard.saved[-1]["last_event_id"] == adapter._last_event_id


async def test_stopping_without_the_hold_says_the_position_was_not_saved(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    adapter._queue_id = "queue-read"
    adapter._last_event_id = 7
    heard.holds = False
    with caplog.at_level(logging.WARNING):
        await adapter.stop()
    assert heard.saved == []
    assert "position reached was not saved as the bridge stopped" in caplog.text


async def test_a_queue_zulip_dropped_is_made_again_and_what_it_missed_caught_up(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.expire_queues()
    zulip.post(PERSON, ops, "deploys", "while the queue was gone")
    await until(lambda: _content(heard) == ["while the queue was gone"])
    await adapter.stop()
    assert len(zulip.registrations) == 2


async def test_a_message_zulip_could_not_answer_for_is_asked_for_again(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.fail("GET", f"/api/v1/streams/{ops}", lambda: html(502))
    zulip.post(PERSON, ops, "deploys", "hello")
    await until(lambda: _content(heard) == ["hello"])
    await adapter.stop()
    assert len(zulip.registrations) == 1


async def test_the_listener_waits_as_long_as_zulips_rate_limit_asks(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    zulip.fail("GET", "/api/v1/events", lambda: rate_limited(0.2))
    polls_before = len(zulip.sent("GET", "/api/v1/events"))
    await asyncio.sleep(0.1)
    polled = len(zulip.sent("GET", "/api/v1/events")) - polls_before
    await adapter.stop()
    assert polled == 1


async def test_nothing_is_polled_or_relayed_once_the_hold_is_lost(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    heard.holds = False
    await asyncio.sleep(0.05)
    polls = len(zulip.sent("GET", "/api/v1/events"))
    message = zulip.post(PERSON, ops, "deploys", "for the next holder")
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert heard.messages == []
    assert message in zulip.unread
    assert len(zulip.sent("GET", "/api/v1/events")) <= polls + 1


async def test_stop_closes_the_client_whatever_the_listener_was_doing(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    http = adapter._http
    await adapter.stop()
    assert http is not None and http.is_closed


# ── What is wrong with the bot ───────────────────────────────────────────────


async def test_a_deactivated_bot_becomes_an_attention_and_recovers(
    zulip: FakeZulip,
) -> None:
    """Zulip refuses a deactivated bot's poll as it refuses every credential
    it won't take: UNAUTHORIZED, the reason in its words."""
    adapter, _ = await _listening(zulip, listened_before())
    zulip.fail(
        "GET",
        "/api/v1/events",
        lambda: error("UNAUTHORIZED", "Account is deactivated", status=401),
    )
    await until(lambda: adapter._dead is not None)
    attention = await adapter.attention()
    assert attention is not None
    assert attention.startswith("The Zulip bot is deactivated")
    await until(lambda: adapter._dead is None)
    await adapter.stop()


async def test_a_dead_bot_attention_clears_once_a_new_queue_is_registered(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = make_adapter(listened_before(), listening=True)
    catching_up = asyncio.Event()
    release = asyncio.Event()

    async def hear(message: InboundMessage) -> None:
        catching_up.set()
        await release.wait()
        heard.messages.append(message)

    await _start_hearing(zulip, hear, heard, adapter)

    def deactivated() -> httpx.Response:
        zulip.expire_queues()
        zulip.post(PERSON, ops, "deploys", "while it was deactivated")
        return error(
            "REALM_DEACTIVATED", "This organization has been deactivated", status=401
        )

    zulip.fail("GET", "/api/v1/events", deactivated)
    await until(catching_up.is_set)
    attention = await adapter.attention()
    release.set()
    await until(lambda: _content(heard) == ["while it was deactivated"])
    await adapter.stop()
    assert len(zulip.registrations) == 2
    assert attention is None


@pytest.mark.parametrize(
    ("path", "respond"),
    [
        ("/api/v1/users/me", lambda: html(502)),
        ("/api/v1/users/me", _dropped),
        ("/api/v1/users/me", _unresolved),
        ("/api/v1/server_settings", lambda: html(502)),
    ],
    ids=[
        "the bot, a bad gateway",
        "the bot, no connection",
        "the bot, its name not resolving",
        "the server, a bad gateway",
    ],
)
async def test_a_zulip_out_of_reach_as_the_bridge_starts_is_asked_again(
    zulip: FakeZulip, path: str, respond: Callable[[], httpx.Response]
) -> None:
    zulip.fail("GET", path, respond)
    adapter, heard = make_adapter(listened_before(), listening=True)
    await start(adapter, heard)
    attention = await adapter.attention()
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert attention is None
    assert len(zulip.sent("GET", "/api/v1/server_settings")) == (
        2 if path == "/api/v1/server_settings" else 1
    )


@pytest.mark.parametrize("status", [302, 400, 421])
async def test_a_page_instead_of_the_api_is_an_attention(
    zulip: FakeZulip, status: int
) -> None:
    """A sign-in page, a proxy asking for a client certificate (nginx's 400),
    or another site's: the bridge starts, and says what it found."""
    zulip.fail("GET", "/api/v1/users/me", lambda: html(status))
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    attention = await adapter.attention()
    await adapter.stop()
    assert attention is not None and "web page instead of its API" in attention
    assert f"(HTTP {status})" in attention


async def test_a_quiet_copy_finds_the_bot_working_again_without_being_asked(
    zulip: FakeZulip,
) -> None:
    zulip.fail(
        "GET",
        "/api/v1/users/me",
        lambda: error("UNAUTHORIZED", "Account is deactivated", status=401),
    )
    adapter, heard = make_adapter(listened_before(), listening=False)
    adapter.quiet_check_seconds = 0.02
    await start(adapter, heard)
    calls = len(zulip.requests)
    attention = await adapter.attention()
    asked = len(zulip.requests) - calls
    await until(lambda: adapter._dead is None)
    assert await adapter.attention() is None
    await adapter.stop()
    assert attention is not None
    assert attention.startswith("The Zulip bot is deactivated")
    assert asked == 0


async def test_a_quiet_copy_finds_a_regenerated_key(zulip: FakeZulip) -> None:
    adapter, heard = make_adapter(listened_before(), listening=False)
    adapter.quiet_check_seconds = 0.02
    await start(adapter, heard)
    assert await adapter.attention() is None
    zulip.fail(
        "GET",
        "/api/v1/users/me",
        lambda: error("UNAUTHORIZED", "Invalid API key", status=401),
        times=1000,
    )
    await until(lambda: adapter._dead is not None)
    attention = await adapter.attention()
    await adapter.stop()
    assert attention is not None
    assert attention.startswith("Zulip no longer accepts the bot's API key")


async def test_a_quiet_copy_finds_its_zulip_upgraded(zulip: FakeZulip) -> None:
    zulip.feature_level = 300
    zulip.version = "10.4"
    adapter, heard = make_adapter(listened_before(), listening=False)
    adapter.quiet_check_seconds = 0.02
    await start(adapter, heard)
    paused = await adapter.attention()
    zulip.feature_level = 530
    zulip.version = "12.0"
    await until(lambda: adapter._version_pause is None)
    attention = await adapter.attention()
    await adapter.stop()
    assert paused is not None and "10.4" in paused
    assert attention is None


async def test_an_older_zulip_starts_paused_and_resumes_once_upgraded(
    zulip: FakeZulip,
) -> None:
    zulip.feature_level = 300
    zulip.version = "10.4"
    adapter, heard = make_adapter(listened_before(), listening=True)
    await start(adapter, heard)
    attention = await adapter.attention()
    assert attention is not None and "10.4" in attention and "11.0" in attention
    await asyncio.sleep(0.05)
    assert zulip.registrations == []
    zulip.feature_level = 530
    await until(lambda: adapter._queue_id in zulip.queues)
    assert await adapter.attention() is None
    await adapter.stop()


# ── Turn mode ────────────────────────────────────────────────────────────────


async def test_turns_are_drawn_in_place_only_where_editing_has_no_limit(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    assert adapter.edits_messages
    assert heard.saved[-1]["live_turns"] is True
    zulip.set_realm(message_content_edit_limit_seconds=600)
    await until(lambda: not adapter.edits_messages)
    await until(lambda: heard.saved[-1]["live_turns"] is False)
    zulip.set_realm(message_content_edit_limit_seconds=None)
    await until(lambda: adapter.edits_messages)
    zulip.set_realm(allow_message_editing=False)
    await until(lambda: not adapter.edits_messages)
    await adapter.stop()


async def test_a_resumed_queue_keeps_the_turn_mode_through_one_changed_setting(
    zulip: FakeZulip,
) -> None:
    queue = zulip.open_queue()
    state = {
        "bot": CLAIM,
        "queue_id": queue,
        "last_event_id": -1,
        "live_turns": True,
        "editing_allowed": True,
        "edit_limit_seconds": None,
    }
    adapter, heard = await _listening(zulip, state)
    zulip.set_realm(topics_policy="allow_empty_topic")
    zulip.set_realm(allow_message_editing=True)
    await until(lambda: adapter._last_event_id >= 1)
    await adapter.stop()
    assert zulip.registrations == []
    assert adapter.edits_messages
    assert heard.saved[-1]["live_turns"] is True
    assert heard.saved[-1]["edit_limit_seconds"] is None
    assert heard.saved[-1]["editing_allowed"] is True


async def test_a_quiet_copy_draws_turns_as_the_holder_last_learned(
    zulip: FakeZulip,
) -> None:
    adapter, heard = make_adapter({"bot": CLAIM, "live_turns": True}, listening=False)
    await start(adapter, heard)
    assert adapter.edits_messages
    await adapter.stop()
    fresh, heard = make_adapter(None, listening=False)
    await start(fresh, heard)
    assert not fresh.edits_messages
    await fresh.stop()


# ── What is relayed ──────────────────────────────────────────────────────────


async def test_a_reply_in_a_topic_is_relayed_under_the_topics_first_message(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    root = zulip.post(PERSON, ops, "deploys", "first")
    zulip.post(OTHER, ops, "Deploys", "second")
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    first, second = heard.messages
    assert first.root_id is None and second.root_id == str(root)
    assert second.channel_id == str(ops) and second.channel_type == "channel_public"
    assert second.channel_name == "ops"


async def test_each_general_chat_message_is_its_own_conversation(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "", "one thing")
    zulip.post(OTHER, ops, "", "another thing")
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    assert [m.root_id for m in heard.messages] == [None, None]


async def test_a_quote_reply_in_general_chat_continues_the_quoted_conversation(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    asked = zulip.post(PERSON, ops, "", "can you deploy?")
    await until(lambda: len(heard.messages) == 1)
    answer = await adapter.send_message(
        str(ops), "deployer", "which branch?", str(asked)
    )
    quote = (
        f"@_**deployer|{BOT_ID}** [said]({SERVER}/#narrow/channel/{ops}-ops/topic//near/{answer}):\n"
        "```quote\nwhich branch?\n```\nmain"
    )
    zulip.post(PERSON, ops, "", quote)
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    assert heard.messages[1].root_id == str(asked)


async def test_tagging_the_bot_is_reported_by_its_name(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "@**Switch** hello")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].self_mention_token == "Switch"
    assert heard.messages[0].content == "@Switch hello"


async def test_a_mention_of_a_name_with_a_bar_reads_as_that_name(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "@**Ops | Oncall** and @_**Ann|12**, look")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].content == "@Ops | Oncall and @Ann, look"


async def test_the_bot_renamed_is_tagged_by_its_new_name(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.rename_user(BOT_ID, "Switch Agents")
    zulip.post(PERSON, ops, "deploys", "@**Switch Agents** hello")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].self_mention_token == "Switch Agents"


async def test_a_bang_command_is_relayed_as_a_command(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "!status now")
    await until(lambda: len(heard.commands) == 1)
    await adapter.stop()
    assert (heard.commands[0].command, heard.commands[0].args) == ("status", "now")


async def test_the_bots_own_and_notification_bots_messages_are_not_relayed(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    await adapter.send_message(str(ops), "deployer", "mine", None)
    zulip.post(
        NOTIFICATION_BOT_ID,
        ops,
        "deploys",
        "@_**Test Person|9** has marked this topic as resolved.",
    )
    zulip.post(PERSON, ops, "deploys", "a person")
    await until(lambda: len(heard.messages) == 1)
    await asyncio.sleep(0.05)
    await adapter.stop()
    assert _content(heard) == ["a person"]


async def test_notification_bot_stays_known_to_whoever_resumes_the_queue(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops")
    first, heard = await _listening(zulip, listened_before())
    await until(lambda: heard.saved[-1].get("queue_id") == first._queue_id)
    stored = dict(heard.saved[-1])
    await first.stop()
    with caplog.at_level(logging.ERROR):
        second, heard_again = await _listening(zulip, stored)
        zulip.post(
            NOTIFICATION_BOT_ID,
            ops,
            "deploys",
            "@_**Test Person|9** has marked this topic as resolved.",
        )
        zulip.post(PERSON, ops, "deploys", "a person")
        await until(lambda: len(heard_again.messages) == 1)
        await asyncio.sleep(0.05)
    await second.stop()
    assert _content(heard_again) == ["a person"]
    assert len(zulip.registrations) == 1
    assert not zulip.sent("GET", f"/api/v1/users/{NOTIFICATION_BOT_ID}")
    assert "could not be relayed" not in caplog.text


async def test_another_bots_channel_message_is_relayed_as_an_apps(
    zulip: FakeZulip,
) -> None:
    zulip.add_user(12, "CI Bot", is_bot=True, bot_type=1)
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(12, ops, "builds", "build passed")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].sender_is_app


def _upload(path: str) -> PendingFile:
    return PendingFile(
        filename=path.rsplit("/", 1)[-1],
        mimetype="application/octet-stream",
        size=None,
        source=path,
    )


def _upload_calls(zulip: FakeZulip) -> list[httpx.Request]:
    return [r for r in zulip.requests if "user_uploads" in r.url.path]


async def test_a_linked_upload_is_relayed(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    zulip.uploads["2/ab/cd/log.txt"] = (b"log body", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "see [log.txt](/user_uploads/2/ab/cd/log.txt)")
    await until(lambda: len(heard.messages) == 1)
    pending = heard.messages[0].pending_files
    try:
        assert [(f.filename, f.source) for f in pending] == [
            ("log.txt", "2/ab/cd/log.txt")
        ]
        downloaded = await adapter.download_inbound_file(pending[0])
    finally:
        await adapter.stop()
    assert (downloaded.filename, downloaded.mimetype, downloaded.data) == (
        "log.txt",
        "text/plain",
        b"log body",
    )
    assert heard.messages[0].content == "see log.txt"


async def test_a_quoted_upload_is_not_relayed_nor_one_linked_beside_it(
    zulip: FakeZulip,
) -> None:
    """A quoted upload is the quoted message's, so it is never fetched; and
    Zulip attaches it to the quoting message too, so the link beside it
    can't be vouched for."""
    ops = zulip.add_stream("ops")
    zulip.uploads["2/ab/cd/log.txt"] = (b"log body", "text/plain")
    zulip.uploads["2/ab/cd/old.txt"] = (b"old body", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(
        PERSON,
        ops,
        "deploys",
        "see [log.txt](/user_uploads/2/ab/cd/log.txt)\n```quote\n[old.txt](/user_uploads/2/ab/cd/old.txt)\n```\n`[x](/user_uploads/2/ab/cd/old.txt)`",
    )
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.pending_files == []
    assert [(f.filename, f.reason) for f in message.attachment_failures] == [
        ("log.txt", zulip_adapter._SEVERAL_UPLOADS)
    ]
    assert message.content == (
        "see log.txt\n```quote\n[old.txt](/user_uploads/2/ab/cd/old.txt)\n```\n"
        "`[x](/user_uploads/2/ab/cd/old.txt)`"
    )
    assert _upload_calls(zulip) == []


async def test_a_message_names_its_upload_once_and_fetches_none_itself(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    zulip.uploads["2/ab/cd/big.bin"] = (b"x" * 64, "application/octet-stream")
    adapter, heard = await _listening(zulip, listened_before())
    big = "[big.bin](/user_uploads/2/ab/cd/big.bin) "
    zulip.post(PERSON, ops, "deploys", big * 50)
    zulip.dm(PERSON, big * 50)
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    in_channel, in_dm = heard.messages
    assert [f.source for f in in_channel.pending_files] == ["2/ab/cd/big.bin"]
    assert [f.source for f in in_dm.pending_files] == ["2/ab/cd/big.bin"]
    assert in_channel.attachments == [] and in_dm.attachments == []
    assert _upload_calls(zulip) == []


async def test_uploads_of_which_zulip_attached_some_are_none_of_them_fetched(
    zulip: FakeZulip,
) -> None:
    """Zulip says only whether it attached any of a message's uploads, so it
    can't vouch for one the sender can't open linked beside one they can."""
    ops = zulip.add_stream("ops")
    zulip.uploads["2/ab/cd/mine.txt"] = (b"mine", "text/plain")
    zulip.uploads["2/ab/cd/secret.txt"] = (b"secret", "text/plain")
    zulip.withheld_uploads.add("2/ab/cd/secret.txt")
    adapter, heard = await _listening(zulip, listened_before())
    posted = zulip.post(
        PERSON,
        ops,
        "deploys",
        "[mine.txt](/user_uploads/2/ab/cd/mine.txt) "
        "[secret.txt](/user_uploads/2/ab/cd/secret.txt)",
    )
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert posted in zulip.attached
    assert message.pending_files == [] and message.attachments == []
    assert [(f.filename, f.reason) for f in message.attachment_failures] == [
        ("mine.txt", zulip_adapter._SEVERAL_UPLOADS),
        ("secret.txt", zulip_adapter._SEVERAL_UPLOADS),
    ]
    assert _upload_calls(zulip) == []


async def test_links_to_uploads_zulip_attached_none_of_are_not_fetched(
    zulip: FakeZulip,
) -> None:
    zulip.uploads["2/ab/cd/secret.txt"] = (b"secret", "text/plain")
    zulip.withheld_uploads.add("2/ab/cd/secret.txt")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.dm(PERSON, "[secret.txt](/user_uploads/2/ab/cd/secret.txt)")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.pending_files == [] and message.attachments == []
    assert [f.filename for f in message.attachment_failures] == ["secret.txt"]
    assert "didn't attach it" in message.attachment_failures[0].reason
    assert _upload_calls(zulip) == []


def _asks_if_attached(request: httpx.Request) -> bool:
    return '"attachment"' in request.url.params.get("narrow", "")


@pytest.mark.parametrize(
    "beside",
    [
        "\n```quote\n[mine.txt](/user_uploads/2/ab/cd/mine.txt)\n```",
        "\n> [mine.txt](/user_uploads/2/ab/cd/mine.txt)",
        " https://zulip.example.com/user_uploads/2/ab/cd/mine.txt?x",
        " [m](/user_uploads/2/ab/cd/mine.txt?x)",
        " `user_uploads/2/ab/cd/mine.txt`",
    ],
    ids=["a quote", "a quoted line", "a whole address", "a query", "code"],
)
async def test_an_upload_named_beside_another_the_sender_can_open_is_not_fetched(
    zulip: FakeZulip, beside: str
) -> None:
    """Zulip attaches whatever upload the sender can open, wherever the
    message names it, so one the bridge would not take as a file still
    stands beside the link it would."""
    ops = zulip.add_stream("ops")
    zulip.uploads["2/ab/cd/mine.txt"] = (b"mine", "text/plain")
    zulip.uploads["2/ab/cd/secret.txt"] = (b"secret", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    posted = zulip.post(
        PERSON,
        ops,
        "deploys",
        "see [secret.txt](/user_uploads/2/ab/cd/secret.txt)" + beside,
    )
    zulip.attached.add(posted)
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.pending_files == []
    assert [(f.filename, f.reason) for f in message.attachment_failures][-1] == (
        "secret.txt",
        zulip_adapter._SEVERAL_UPLOADS,
    )
    assert _upload_calls(zulip) == []


async def test_an_upload_edited_out_before_zulip_is_asked_is_not_fetched(
    zulip: FakeZulip,
) -> None:
    """Zulip judges the message as it reads when it is asked, so what it
    says vouches only for what the message names then."""
    zulip.uploads["2/ab/cd/secret.txt"] = (b"secret", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    message_id = zulip.dm(PERSON, "[secret.txt](/user_uploads/2/ab/cd/secret.txt)")
    edited = {
        **zulip.messages[message_id],
        "content": "[m](/user_uploads/2/ab/cd/mine.txt)",
    }
    zulip.fail(
        "GET", "/api/v1/messages", lambda: ok(messages=[edited]), when=_asks_if_attached
    )
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.pending_files == []
    assert [(f.filename, f.reason) for f in message.attachment_failures] == [
        ("secret.txt", "the message was edited and no longer links it")
    ]
    assert _upload_calls(zulip) == []


@pytest.mark.parametrize(
    "answer",
    [
        lambda: error("BAD_REQUEST", "Invalid narrow operator: unknown operator"),
        lambda: httpx.Response(200, text="<html>Welcome</html>"),
    ],
    ids=["a refusal", "a page"],
)
async def test_a_message_whose_uploads_zulip_would_not_vouch_for_comes_through(
    zulip: FakeZulip, answer: Callable[[], httpx.Response]
) -> None:
    """Without Zulip's word that it attached them, no upload is fetched; the
    message comes through all the same, saying which files it is missing."""
    zulip.uploads["2/ab/cd/log.txt"] = (b"log body", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.fail("GET", "/api/v1/messages", answer, times=10, when=_asks_if_attached)
    zulip.dm(PERSON, "the log: [log.txt](/user_uploads/2/ab/cd/log.txt)")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert message.content == "the log: log.txt"
    assert message.pending_files == []
    assert [(f.filename, f.reason) for f in message.attachment_failures] == [
        ("log.txt", "Switch couldn't ask Zulip whether the sender can open it")
    ]
    assert _upload_calls(zulip) == []


async def test_a_check_of_uploads_zulip_could_not_answer_is_asked_again(
    zulip: FakeZulip,
) -> None:
    zulip.uploads["2/ab/cd/log.txt"] = (b"log body", "text/plain")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.fail("GET", "/api/v1/messages", lambda: html(502), when=_asks_if_attached)
    zulip.dm(PERSON, "the log: [log.txt](/user_uploads/2/ab/cd/log.txt)")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    message = heard.messages[0]
    assert [f.source for f in message.pending_files] == ["2/ab/cd/log.txt"]
    assert message.attachment_failures == []


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "streamed"])
async def test_an_upload_over_the_size_limit_is_too_large(
    zulip: FakeZulip, declared: bool
) -> None:
    zulip.uploads["2/ab/cd/big.bin"] = (b"x" * 64, "application/octet-stream")

    async def body() -> AsyncIterator[bytes]:
        assert not declared, "a file declared too large was read"
        for _ in range(8):
            yield b"x" * 8

    headers = {"content-length": str(10**9)} if declared else {}
    zulip.on(
        "GET",
        "/user_uploads/temporary/2/ab/cd/big.bin",
        lambda request: httpx.Response(200, headers=headers, content=body()),
    )
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    adapter.set_max_attachment_bytes(16)
    try:
        with pytest.raises(FileTooLarge):
            await adapter.download_inbound_file(_upload("2/ab/cd/big.bin"))
    finally:
        await adapter.stop()


async def test_a_slow_download_is_given_up_not_waited_on(zulip: FakeZulip) -> None:
    zulip.uploads["2/ab/cd/slow.bin"] = (b"x", "application/octet-stream")

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return await zulip._route(request)

    zulip.on("GET", "/user_uploads/temporary/2/ab/cd/slow.bin", slow)
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    adapter.download_seconds = 0.05
    try:
        with pytest.raises(TimeoutError, match="slow.bin took over 0.05s"):
            await adapter.download_inbound_file(_upload("2/ab/cd/slow.bin"))
    finally:
        await adapter.stop()


async def test_a_link_that_is_not_a_zulip_upload_is_reported_and_not_fetched(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "[x](/user_uploads/1/../../etc/passwd)")
    await until(lambda: len(heard.messages) == 1)
    try:
        with pytest.raises(ValueError):
            await adapter.download_inbound_file(_upload("1/../../etc/passwd"))
    finally:
        await adapter.stop()
    assert (
        heard.messages[0].attachment_failures[0].reason
        == "its link is not a Zulip upload"
    )
    assert heard.messages[0].pending_files == []
    assert not [r for r in zulip.requests if "passwd" in str(r.url)]


@pytest.mark.parametrize("name", ["résumé.pdf", "日本.png"])
async def test_an_upload_named_in_any_script_is_relayed(
    zulip: FakeZulip, name: str
) -> None:
    ops = zulip.add_stream("ops")
    zulip.uploads[f"2/ab/cd/{name}"] = (b"body", "application/octet-stream")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", f"[{name}](/user_uploads/2/ab/cd/{name})")
    await until(lambda: len(heard.messages) == 1)
    try:
        assert heard.messages[0].attachment_failures == []
        downloaded = await adapter.download_inbound_file(
            heard.messages[0].pending_files[0]
        )
    finally:
        await adapter.stop()
    assert (downloaded.filename, downloaded.data) == (name, b"body")


@pytest.mark.parametrize(
    "path",
    [
        "2/ab/..",
        "2/ab/%2e%2e",
        "2/ab/a\\b",
        "2/ab/a\uff0fb",
        "2/ab/a\u2215b",
        "2/ab/a\x00b",
    ],
    ids=[
        "dot-dot",
        "encoded dots",
        "backslash",
        "fullwidth slash",
        "division slash",
        "nul",
    ],
)
def test_an_upload_path_that_could_step_out_is_refused(path: str) -> None:
    assert UPLOAD_PATH.fullmatch(path) is None


async def test_the_position_is_saved_as_events_are_handled(zulip: FakeZulip) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip, listened_before())
    zulip.post(PERSON, ops, "deploys", "one")
    await until(lambda: len(heard.messages) == 1)
    await until(lambda: heard.saved[-1]["last_event_id"] == adapter._last_event_id)
    await adapter.stop()
    assert heard.saved[-1]["queue_id"] == adapter._queue_id
    assert form(zulip.sent("POST", "/api/v1/messages/flags")[-1])["flag"] == "read"
