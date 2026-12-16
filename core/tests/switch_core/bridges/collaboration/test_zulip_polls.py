"""Cards as Zulip polls: the detail first, then the poll as the card's
post; a vote on a poll's own option presses that option, token-less."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
)
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    RequestReference,
)
from switch_core.bridges.collaboration.zulip import adapter as zulip_adapter
from switch_core.bridges.collaboration.zulip import polls
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter
from switch_core.sessions.contract import ApprovalOption, SnapshotRequest
from switch_core.ui_spec import (
    UI_POSITION_PREFIX,
    UISpec,
    parse_ui_spec,
    pressed_button,
)

from .session_fixtures import open_request
from .zulip_fakes import (
    BOT_ID,
    FakeZulip,
    Heard,
    error,
    form,
    listened_before,
    make_adapter,
    rate_limited,
    start,
    until,
)

PERSON = 9
OTHER = 11
REFERENCE = RequestReference(token="tok-1", handle="R7")


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    fake.add_user(OTHER, "Other Person")
    return fake


async def _listening(
    zulip: FakeZulip, state: dict[str, object]
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(state, listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


def _with_labels(*labels: str) -> SnapshotRequest:
    request = open_request()
    options = [
        ApprovalOption(option_id=f"o{n}", label=label, decision="accept")
        for n, label in enumerate(labels)
    ]
    return request.model_copy(
        update={"content": request.content.model_copy(update={"options": options})}
    )


def _closed(request: SnapshotRequest) -> SnapshotRequest:
    return request.model_copy(update={"state": "closed"})


def _titled(request: SnapshotRequest, title: str) -> SnapshotRequest:
    return request.model_copy(
        update={"content": request.content.model_copy(update={"title": title})}
    )


def _dropped() -> httpx.Response:
    raise httpx.ConnectError("the connection to Zulip dropped")


def _outcomes(zulip: FakeZulip) -> list[dict[str, object]]:
    """The outcome replies Zulip holds."""
    return [
        m
        for m in zulip.messages.values()
        if "Closed" in m["content"] and not m["content"].startswith("/poll")
    ]


async def _card(
    zulip: FakeZulip, adapter: ZulipAdapter, request: SnapshotRequest
) -> tuple[int, int, str]:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "please run the tests")
    ref = await adapter.post_rich(
        str(ops), "deployer", RequestCard(request, REFERENCE), str(root)
    )
    return ops, root, ref


async def test_a_card_is_its_detail_then_its_poll_in_the_same_topic(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    await adapter.stop()
    detail, poll = zulip.posted()
    assert detail["content"].startswith("**deployer:**") and "R7" in detail["content"]
    assert (
        poll["content"] == "/poll deployer: Run project tests\n1. Allow once\n2. Deny"
    )
    assert detail["topic"] == poll["topic"] == "deploys"
    assert zulip.messages[int(ref)]["content"] == poll["content"]
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict)
    assert stored[ref] == {
        "channel": str(ops),
        "thread": str(root),
        "options": 2,
        "question": "deployer: Run project tests",
        "settled": False,
        "seen": [],
    }


async def test_a_vote_presses_its_option_token_less(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    vote = zulip.vote(PERSON, int(ref), 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    pressed = heard.interactions[0]
    assert pressed.action_id == PICKS_ACTION
    assert pressed.value == ""
    assert pressed.picked == ["2"]
    assert pressed.message_ref == ref
    assert pressed.thread_ref == str(root)
    assert pressed.channel_id == str(ops)
    assert pressed.interaction_id == str(vote)
    assert pressed.sender_id == str(PERSON) and pressed.sender_name == "Test Person"


async def test_votes_taken_back_on_added_options_or_by_bots_are_ignored(
    zulip: FakeZulip,
) -> None:
    zulip.add_user(12, "CI Bot", is_bot=True, bot_type=1)
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    zulip.vote(PERSON, int(ref), 0, vote=-1)
    zulip.add_option(PERSON, int(ref), "Maybe")
    zulip._submessage(PERSON, int(ref), {"type": "vote", "key": "9,1", "vote": 1})
    zulip.vote(PERSON, int(ref), 5)
    zulip.vote(BOT_ID, int(ref), 0)
    zulip.vote(12, int(ref), 0)
    last = zulip.vote(PERSON, int(ref), 0)
    await until(lambda: last in adapter._poll_records[ref]["seen"])
    await adapter.stop()
    assert [i.picked for i in heard.interactions] == [["1"]]


@pytest.mark.parametrize(
    "key", ["canned,\u00b2", "canned,01", "canned,\u0661", "canned," + "1" * 4301]
)
def test_a_vote_key_naming_no_option_anyone_sees_is_no_vote(key: str) -> None:
    def vote(key: str) -> dict[str, object]:
        content = json.dumps({"type": "vote", "key": key, "vote": 1})
        return {"msg_type": "widget", "content": content, "sender_id": PERSON}

    assert polls.vote_in(vote("canned,1"), 2) is not None
    assert polls.vote_in(vote(key), 2) is None


def test_a_vote_zulip_takes_but_its_clients_count_nowhere_is_no_vote() -> None:
    content = json.dumps({"type": "vote", "key": "canned,1", "vote": True})
    submessage = {"msg_type": "widget", "content": content, "sender_id": PERSON}
    assert polls.vote_in(submessage, 2) is None


@pytest.mark.parametrize(
    "line_break",
    ["\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
)
async def test_labels_zulip_would_split_or_change_keep_the_card_text(
    zulip: FakeZulip, line_break: str
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    await _card(zulip, adapter, _with_labels(f"Allow{line_break}once", "Deny"))
    await adapter.stop()
    assert [p["content"].startswith("/poll") for p in zulip.posted()] == [False]


@pytest.mark.parametrize("line_break", ["\x0b", "\x1c", "\x85", "\u2028"])
async def test_a_question_with_a_line_break_is_still_one_poll_line(
    zulip: FakeZulip, line_break: str
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    request = open_request()
    request = request.model_copy(
        update={
            "content": request.content.model_copy(
                update={"title": f"Run{line_break}project tests"}
            )
        }
    )
    await _card(zulip, adapter, request)
    await adapter.stop()
    poll = zulip.posted()[-1]["content"]
    assert poll.splitlines()[0] == "/poll deployer: Run project tests"
    assert len(poll.splitlines()) == 3


async def test_a_polls_question_shows_code_without_backticks(zulip: FakeZulip) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    await _card(
        zulip,
        adapter,
        _titled(open_request(), "Run `deploy --env staging` (`` a`b ``)"),
    )
    await adapter.stop()
    poll = zulip.posted()[-1]["content"]
    assert poll.splitlines()[0] == "/poll deployer: Run deploy --env staging (a`b)"


async def test_mentions_in_a_polls_question_and_options_notify_nobody(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    adapter.prime_mention_targets({"Test Person": str(PERSON)})
    request = _titled(
        _with_labels(
            "Ask @**Test Person**",
            "@**all** of us",
            "Ask @Test Person",
            f"@**|{OTHER}**",
        ),
        f"Tell @*ops* or @Test Person or @**|{PERSON}**?",
    )
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "please run the tests")
    await adapter.post_rich(
        str(ops),
        "deployer",
        RequestCard(request, REFERENCE, notify_external_id=str(OTHER)),
        str(root),
    )
    await adapter.stop()
    detail, poll = zulip.posted()
    assert detail["content"].startswith(f"**deployer:** @**|{OTHER}**")
    assert poll["content"] == (
        f"/poll deployer: Tell @\u200b*ops* or @Test Person or @\u200b**|{PERSON}**?\n"
        "1. Ask @\u200b**Test Person**\n"
        "2. @\u200ball of us\n"
        "3. Ask @Test Person\n"
        f"4. @\u200b**|{OTHER}**"
    )


async def test_a_poll_zulip_refuses_leaves_the_detail_as_the_card(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    calls = 0

    async def refuse_polls(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if form(request)["content"].startswith("/poll"):
            calls += 1
            return error("BAD_REQUEST", "Widgets are disabled")
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", refuse_polls)
    _, _, ref = await _card(zulip, adapter, open_request())
    await adapter.stop()
    assert calls == 1
    assert "R7" in zulip.messages[int(ref)]["content"]


async def test_a_poll_follows_its_detail_when_the_thread_root_is_gone(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "please run the tests")
    zulip.delete(root)
    adapter, _ = await _listening(zulip, listened_before())
    await adapter.post_rich(
        str(ops), "deployer", RequestCard(open_request(), REFERENCE), str(root)
    )
    await adapter.stop()
    detail, poll = zulip.posted()
    assert poll["content"].startswith("/poll")
    assert poll["topic"] == detail["topic"]


async def test_a_settled_card_retitles_its_poll_and_says_so_once(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    assert adapter.edits_messages
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    await adapter.stop()
    retitles = [
        json.loads(form(r)["content"]) for r in zulip.sent("POST", "/api/v1/submessage")
    ]
    assert len(retitles) == 1 and retitles[0]["type"] == "question"
    assert retitles[0]["question"].startswith("deployer: Run project tests · Closed")
    replies = [p for p in zulip.posted() if "Closed" in p["content"]]
    assert len(replies) == 1 and replies[0]["topic"] == "deploys"
    assert not zulip.sent("PATCH", f"/api/v1/messages/{ref}")


async def test_in_reactions_mode_the_outcome_also_retitles_the_poll(
    zulip: FakeZulip,
) -> None:
    zulip.realm["message_content_edit_limit_seconds"] = 600
    adapter, _ = await _listening(zulip, listened_before())
    assert not adapter.edits_messages
    ops, root, ref = await _card(zulip, adapter, open_request())
    await adapter.post_request_outcome(
        str(ops),
        "deployer",
        RequestCard(_closed(open_request()), REFERENCE),
        ref,
        str(root),
    )
    await adapter.stop()
    assert len(zulip.sent("POST", "/api/v1/submessage")) == 1
    assert "Closed" in zulip.posted()[-1]["content"]


async def test_an_outcome_said_in_place_is_not_said_again_once_editing_is_limited(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    zulip.set_realm(message_content_edit_limit_seconds=600)
    await until(lambda: not adapter.edits_messages)
    await adapter.post_request_outcome(str(ops), "deployer", settled, ref, str(root))
    await adapter.stop()
    assert len(_outcomes(zulip)) == 1


async def test_a_restart_just_after_a_polls_outcome_does_not_say_it_again(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    stored_as_it_went: list[dict[str, object]] = []

    async def note_what_is_stored(request: httpx.Request) -> httpx.Response:
        if "Closed" in form(request)["content"]:
            stored_as_it_went.append(heard.saved[-1])
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", note_what_is_stored)
    settled = RequestCard(_closed(open_request()), REFERENCE)
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    await adapter.stop()
    again, _ = await _listening(
        zulip, {**stored_as_it_went[0], "queue_id": "queue-gone"}
    )
    await again.update_rich(str(ops), "deployer", ref, settled, str(root))
    await again.stop()
    assert len(_outcomes(zulip)) == 1


async def test_an_outcome_zulip_refuses_is_said_on_the_next_try(
    zulip: FakeZulip,
) -> None:
    zulip.realm["message_content_edit_limit_seconds"] = 600
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error("BAD_REQUEST", "Not now"),
        when=lambda request: request.url.path == "/api/v1/messages",
    )
    with pytest.raises(RichContentFailed):
        await adapter.post_request_outcome(
            str(ops), "deployer", settled, ref, str(root)
        )
    assert heard.saved[-1]["polls"][ref]["settled"] is False  # type: ignore[index]
    await adapter.post_request_outcome(str(ops), "deployer", settled, ref, str(root))
    await adapter.stop()
    assert len(_outcomes(zulip)) == 1


async def test_a_settled_mark_that_cannot_be_stored_is_no_card_that_failed_to_show(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    refusing = True

    async def persist(state: dict[str, object]) -> None:
        if refusing:
            raise RuntimeError("the database pool timed out")
        heard.saved.append(state)

    adapter.set_adapter_state_persister(persist)
    with pytest.raises(Exception) as unsaved:
        await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    assert not isinstance(unsaved.value, RichContentFailed)
    assert ZulipAdapter.classify_refusal(unsaved.value) == "transient"
    with pytest.raises(RichContentFailed):
        await adapter.post_request_outcome(
            str(ops), "deployer", settled, ref, str(root)
        )
    assert _outcomes(zulip) == []
    refusing = False
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    await adapter.stop()
    assert len(_outcomes(zulip)) == 1
    assert len(zulip.sent("POST", "/api/v1/submessage")) == 1


async def test_a_rate_limited_retitle_names_the_outcome_and_is_tried_again(
    zulip: FakeZulip,
) -> None:
    zulip.realm["message_content_edit_limit_seconds"] = 600
    adapter, _ = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    zulip.fail("POST", "/api/v1/submessage", lambda: rate_limited(2.0))
    with pytest.raises(RichContentThrottled) as limited:
        await adapter.post_request_outcome(
            str(ops), "deployer", settled, ref, str(root)
        )
    assert "Closed" in limited.value.text and "R7" in limited.value.text
    await adapter.post_request_outcome(str(ops), "deployer", settled, ref, str(root))
    await adapter.stop()
    assert len(zulip.sent("POST", "/api/v1/submessage")) == 2
    assert len(_outcomes(zulip)) == 1


async def test_a_retitle_that_never_arrives_still_says_the_outcome(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    zulip.realm["message_content_edit_limit_seconds"] = 600
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    zulip.fail("POST", "/api/v1/submessage", _dropped)
    with caplog.at_level(logging.WARNING):
        await adapter.post_request_outcome(
            str(ops),
            "deployer",
            RequestCard(_closed(open_request()), REFERENCE),
            ref,
            str(root),
        )
    await adapter.stop()
    assert len(_outcomes(zulip)) == 1
    assert heard.saved[-1]["polls"][ref]["settled"] is True  # type: ignore[index]
    assert f"Zulip would not retitle poll {ref}" in caplog.text


async def test_a_long_question_keeps_its_outcome_when_the_poll_is_retitled(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    request = _titled(open_request(), "Run " + "every test " * 40)
    ops, root, ref = await _card(zulip, adapter, request)
    settled = RequestCard(_closed(request), REFERENCE)
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    await adapter.stop()
    retitle = json.loads(form(zulip.sent("POST", "/api/v1/submessage")[-1])["content"])
    assert len(retitle["question"]) <= polls.QUESTION_LIMIT
    assert "… · Closed" in retitle["question"]


async def test_a_vote_that_arrives_after_a_newer_one_is_still_heard(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    vote = {"type": "vote", "key": "canned,0", "vote": 1}
    earlier = zulip._add_submessage(PERSON, int(ref), vote, emit=False)
    zulip.vote(OTHER, int(ref), 1)
    zulip._emit(
        "submessage",
        {
            "submessage_id": earlier,
            "message_id": int(ref),
            "sender_id": PERSON,
            "msg_type": "widget",
            "content": json.dumps(vote),
        },
    )
    await until(lambda: len(heard.interactions) == 2)
    await adapter.stop()
    assert {(i.sender_id, i.picked[0]) for i in heard.interactions} == {
        (str(PERSON), "1"),
        (str(OTHER), "2"),
    }


async def test_a_vote_handled_before_a_restart_is_not_handled_again(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    vote = zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(heard.interactions) == 1)
    await until(lambda: vote in heard.saved[-1]["polls"][ref]["seen"])  # type: ignore[index]
    stored = {**heard.saved[-1], "queue_id": "queue-gone"}
    await adapter.stop()
    again, heard_again = await _listening(zulip, stored)
    await asyncio.sleep(0.05)
    await again.stop()
    assert len(zulip.registrations) == 2
    assert heard_again.interactions == []


async def test_saves_made_at_once_store_the_newest_last(zulip: FakeZulip) -> None:
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    landed: list[dict[str, object]] = []

    async def slow_at_first(state: dict[str, object]) -> None:
        if not landed and not heard.saved:
            heard.saved.append(state)
            await asyncio.sleep(0.05)
        landed.append(state)

    adapter.set_adapter_state_persister(slow_at_first)
    adapter._poll_records["1"] = {"seen": []}
    first = asyncio.create_task(adapter._save_state())
    await asyncio.sleep(0)
    adapter._poll_records["2"] = {"seen": []}
    second = asyncio.create_task(adapter._save_state())
    await asyncio.gather(first, second)
    await adapter.stop()
    assert set(landed[-1]["polls"]) == {"1", "2"}  # type: ignore[call-overload]


async def test_a_poll_posted_without_the_hold_is_named_in_a_warning(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    heard.holds = False
    with caplog.at_level(logging.WARNING):
        _, _, ref = await _card(zulip, adapter, open_request())
    await adapter.stop()
    assert f"Zulip poll {ref} for request R7 could not be saved" in caplog.text


async def test_an_open_poll_outlasts_settled_ones_past_the_number_kept(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _ = make_adapter(listened_before(), listening=False)
    await start(adapter, Heard())

    def record(*, settled: bool) -> dict[str, object]:
        return {"channel": "1", "options": 2, "settled": settled, "seen": []}

    await adapter._remember_poll("1", record(settled=False), "R1")
    for n in range(2, 202):
        await adapter._remember_poll(str(n), record(settled=True), f"R{n}")
    assert "1" in adapter._poll_records and "2" not in adapter._poll_records
    for n in range(202, 401):
        await adapter._remember_poll(str(n), record(settled=False), f"R{n}")
    assert "1" in adapter._poll_records
    with caplog.at_level(logging.WARNING):
        await adapter._remember_poll("401", record(settled=False), "R401")
    await adapter.stop()
    assert "1" not in adapter._poll_records
    assert len(adapter._poll_records) == 200
    assert "so it forgets poll 1, the oldest" in caplog.text


async def test_a_settled_poll_whose_record_is_let_go_is_still_never_edited(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _card(zulip, adapter, open_request())
    settled = RequestCard(_closed(open_request()), REFERENCE)
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    for n in range(1, 201):
        await adapter._remember_poll(
            str(10_000 + n),
            {"channel": str(ops), "options": 2, "settled": False, "seen": []},
            f"card {n}",
        )
    assert ref not in adapter._poll_records
    await adapter.update_rich(str(ops), "deployer", ref, settled, str(root))
    stored = {**heard.saved[-1], "queue_id": "queue-gone"}
    await adapter.stop()
    again, _ = await _listening(zulip, stored)
    await again.update_rich(str(ops), "deployer", ref, settled, str(root))
    zulip.set_realm(message_content_edit_limit_seconds=600)
    await until(lambda: not again.edits_messages)
    await again.post_request_outcome(str(ops), "deployer", settled, ref, str(root))
    await again.stop()
    assert not zulip.sent("PATCH", f"/api/v1/messages/{ref}")
    assert len(_outcomes(zulip)) == 1


async def test_a_vote_while_no_queue_was_open_is_replayed_once(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    zulip.expire_queues()
    zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(zulip.registrations) == 2)
    await until(lambda: len(heard.interactions) == 1)
    zulip.expire_queues()
    await until(lambda: len(zulip.registrations) == 3)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert [i.picked for i in heard.interactions] == [["1"]]


async def test_votes_past_the_number_remembered_are_not_replayed_on_a_new_queue(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(zulip_adapter, "_VOTES_REMEMBERED", 2)
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    votes = [zulip.vote(PERSON, int(ref), n % 2) for n in range(5)]
    await until(lambda: len(heard.interactions) == 5)
    zulip.expire_queues()
    await until(lambda: len(zulip.registrations) == 2)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert [i.interaction_id for i in heard.interactions] == [str(v) for v in votes]


async def test_a_vote_that_fails_to_answer_is_not_tried_on_every_new_queue(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    pressed: list[InboundInteraction] = []

    async def fail_to_answer(interaction: InboundInteraction) -> None:
        pressed.append(interaction)
        raise RuntimeError("the card's request is gone")

    adapter.set_interaction_handler(fail_to_answer)
    zulip.expire_queues()
    vote = zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(zulip.registrations) == 2)
    await until(lambda: adapter._queue_id in zulip.queues)
    zulip.expire_queues()
    await until(lambda: len(zulip.registrations) == 3)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert len(pressed) == 1
    assert vote in heard.saved[-1]["polls"][ref]["seen"]  # type: ignore[index]
    assert f"Could not answer vote {vote} on Zulip poll {ref}" in caplog.text


async def test_a_vote_that_cannot_be_read_does_not_hold_up_the_next_queue(
    zulip: FakeZulip,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())

    def unreadable(submessage: dict[str, object], options: int) -> polls.Vote | None:
        raise ValueError("Exceeds the limit for integer string conversion")

    monkeypatch.setattr(polls, "vote_in", unreadable)
    zulip.expire_queues()
    vote = zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(zulip.registrations) == 2)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert heard.interactions == []
    assert vote in heard.saved[-1]["polls"][ref]["seen"]  # type: ignore[index]
    assert f"Could not read vote {vote} on Zulip poll {ref}" in caplog.text


async def test_a_vote_is_pressed_only_once_it_is_stored_as_handled(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    refusing = True

    async def persist(state: dict[str, object]) -> None:
        if refusing:
            raise RuntimeError("this process no longer holds the bridge")
        heard.saved.append(state)

    adapter.set_adapter_state_persister(persist)
    zulip.vote(PERSON, int(ref), 0)
    await until(lambda: "Could not handle a Zulip submessage event" in caplog.text)
    assert heard.interactions == []
    refusing = False
    zulip.expire_queues()
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    assert [i.picked for i in heard.interactions] == [["1"]]


async def test_a_vote_whose_press_a_stop_cuts_off_is_not_pressed_again(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    pressed: list[InboundInteraction] = []

    async def press_until_stopped(interaction: InboundInteraction) -> None:
        pressed.append(interaction)
        await asyncio.Event().wait()

    adapter.set_interaction_handler(press_until_stopped)
    vote = zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(pressed) == 1)
    with caplog.at_level(logging.WARNING):
        await adapter.stop()
    again, heard_again = await _listening(zulip, heard.saved[-1])
    zulip.vote(OTHER, int(ref), 1)
    await until(lambda: len(heard_again.interactions) == 1)
    await again.stop()
    assert len(zulip.registrations) == 1
    assert [i.sender_id for i in heard_again.interactions] == [str(OTHER)]
    assert f"while vote {vote} on poll {ref} was being answered" in caplog.text


def _reads_votes(request: httpx.Request) -> bool:
    """A read of what was voted on a poll, by its id or with others."""
    return request.method == "GET" and (
        request.url.path != "/api/v1/messages" or "message_ids" in request.url.params
    )


async def test_a_rate_limit_while_votes_are_replayed_is_waited_out_on_that_queue(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    _, _, ref = await _card(zulip, adapter, open_request())
    zulip.fail("GET", "/api/v1/messages", lambda: rate_limited(0.01), when=_reads_votes)
    zulip.expire_queues()
    zulip.vote(PERSON, int(ref), 0)
    await until(lambda: len(heard.interactions) == 1)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert len(zulip.registrations) == 2


async def test_a_poll_zulip_no_longer_has_is_forgotten_and_the_rest_replayed(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, gone = await _card(zulip, adapter, open_request())
    kept = await adapter.post_rich(
        str(ops), "deployer", RequestCard(open_request(), REFERENCE), str(root)
    )
    zulip.delete(int(gone))
    zulip.expire_queues()
    zulip.vote(PERSON, int(kept), 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    assert heard.interactions[0].message_ref == kept
    assert set(heard.saved[-1]["polls"]) == {kept}  # type: ignore[call-overload]


async def test_a_poll_in_a_private_channel_the_bot_left_is_not_forgotten(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    secret = zulip.add_stream("secret", private=True, members=(PERSON,))
    root = zulip.post(PERSON, secret, "deploys", "please run the tests")
    ref = await adapter.post_rich(
        str(secret), "deployer", RequestCard(open_request(), REFERENCE), str(root)
    )
    zulip.unsubscribe(BOT_ID, secret)
    zulip.expire_queues()
    await until(lambda: len(zulip.registrations) == 2)
    await until(lambda: adapter._queue_id in zulip.queues)
    await adapter.stop()
    assert ref in adapter._poll_records
    assert "no longer gives back" not in caplog.text


# ── An agent's card with buttons ─────────────────────────────────────────────


def _ui_card(*labels: str) -> UISpec:
    buttons = {
        f"b{n}": {
            "type": "Button",
            "props": {"id": f"pick-{n}", "label": label},
            "children": [],
        }
        for n, label in enumerate(labels)
    }
    return parse_ui_spec(
        {
            "root": "card",
            "elements": {
                "card": {
                    "type": "Card",
                    "props": {"title": "Pick a fruit"},
                    "children": ["t", "img", "a"],
                },
                "t": {
                    "type": "Text",
                    "props": {"content": "One, please."},
                    "children": [],
                },
                "img": {
                    "type": "Image",
                    "props": {"url": "https://example.com/f.png", "alt": "fruit"},
                    "children": [],
                },
                "a": {
                    "type": "Actions",
                    "props": {},
                    "children": [*buttons, "docs"],
                },
                **buttons,
                "docs": {
                    "type": "LinkButton",
                    "props": {"label": "Docs", "url": "https://example.com/docs"},
                    "children": [],
                },
            },
        }
    )


async def _ui_posted(
    zulip: FakeZulip, adapter: ZulipAdapter, spec: UISpec
) -> tuple[int, int, str | None]:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "fruit", "which fruit?")
    ref = await adapter.send_ui_message(
        str(ops), "deployer", spec, "fallback", str(root), room_wide_mention=False
    )
    return ops, root, ref


async def test_a_cards_buttons_are_a_poll_under_its_markdown(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _ui_posted(zulip, adapter, _ui_card("Apple", "Banana"))
    await adapter.stop()
    card, poll = zulip.posted()
    assert card["content"] == (
        "**deployer:** **Pick a fruit**\nOne, please.\n"
        "[fruit](https://example.com/f.png)\n[Docs](https://example.com/docs)"
    )
    assert poll["content"] == "/poll deployer: Pick a fruit\nApple\nBanana"
    assert card["topic"] == poll["topic"] == "fruit"
    assert ref is not None and zulip.messages[int(ref)]["content"] == card["content"]
    poll_ref = next(iter(adapter._poll_records))
    assert adapter._poll_records[poll_ref]["card_ref"] == ref
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict) and stored[poll_ref]["card_ref"] == ref


async def test_mentions_in_a_cards_buttons_notify_nobody(zulip: FakeZulip) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    adapter.prime_mention_targets({"Test Person": str(PERSON)})
    await _ui_posted(
        zulip,
        adapter,
        _ui_card(
            "@**all** Apple", "Ask @*fruit*", "Ask @Test Person", f"@**|{PERSON}**"
        ),
    )
    await adapter.stop()
    assert zulip.posted()[-1]["content"] == (
        "/poll deployer: Pick a fruit\n@\u200ball Apple\nAsk @\u200b*fruit*\n"
        f"Ask @Test Person\n@\u200b**|{PERSON}**"
    )


async def test_a_cards_poll_follows_the_card_when_the_thread_root_is_gone(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "fruit", "which fruit?")
    zulip.delete(root)
    adapter, _ = await _listening(zulip, listened_before())
    await adapter.send_ui_message(
        str(ops),
        "deployer",
        _ui_card("Apple", "Banana"),
        "fallback",
        str(root),
        room_wide_mention=False,
    )
    await adapter.stop()
    card, poll = zulip.posted()
    assert poll["content"].startswith("/poll")
    assert poll["topic"] == card["topic"]


async def test_the_buttons_of_a_poll_zulip_refuses_are_listed_under_the_card(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _listening(zulip, listened_before())

    async def refuse_polls(request: httpx.Request) -> httpx.Response:
        if form(request)["content"].startswith("/poll"):
            return error("BAD_REQUEST", "Widgets are disabled")
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", refuse_polls)
    await _ui_posted(zulip, adapter, _ui_card("Apple", "Banana"))
    await adapter.stop()
    card, notice = [p for p in zulip.posted() if not p["content"].startswith("/poll")]
    assert notice["topic"] == card["topic"] == "fruit"
    assert notice["content"].endswith("Reply with one instead:*\n[Apple]\n[Banana]")
    assert adapter._poll_records == {}


async def test_a_vote_on_a_cards_poll_presses_that_button_on_the_card(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _ui_posted(zulip, adapter, _ui_card("Apple", "Banana"))
    poll_ref = next(iter(adapter._poll_records))
    zulip.vote(PERSON, int(poll_ref), 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    pressed = heard.interactions[0]
    assert pressed.message_ref == ref
    assert pressed.picked == []
    spec = _ui_card("Apple", "Banana")
    button = pressed_button(spec, pressed.action_id, pressed.value)
    assert button is not None and button.label == "Banana"


async def test_a_pressed_cards_poll_is_retitled_with_who_chose_what(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, root, ref = await _ui_posted(zulip, adapter, _ui_card("Apple", "Banana"))
    poll_ref = next(iter(adapter._poll_records))
    await adapter.settle_card_press(
        InboundInteraction(
            channel_id=str(ops),
            sender_id=str(PERSON),
            sender_name="Test Person",
            sender_display_name="Test Person",
            action_id=f"{UI_POSITION_PREFIX}2",
            value="",
            message_ref=ref,
        ),
        "Banana",
        author="deployer",
        spec=_ui_card("Apple", "Banana"),
        body="fallback",
    )
    await adapter.stop()
    retitle = json.loads(form(zulip.sent("POST", "/api/v1/submessage")[-1])["content"])
    assert retitle == {
        "type": "question",
        "question": "deployer: Pick a fruit · Banana · chosen by Test Person",
    }
    assert adapter._poll_records[poll_ref]["settled"] is True


async def test_a_press_whose_retitle_never_arrives_still_settles_the_poll(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _ = await _listening(zulip, listened_before())
    ops, _, ref = await _ui_posted(zulip, adapter, _ui_card("Apple", "Banana"))
    poll_ref = next(iter(adapter._poll_records))
    zulip.fail("POST", "/api/v1/submessage", _dropped)
    with caplog.at_level(logging.WARNING):
        await adapter.settle_card_press(
            InboundInteraction(
                channel_id=str(ops),
                sender_id=str(PERSON),
                sender_name="Test Person",
                sender_display_name="Test Person",
                action_id=f"{UI_POSITION_PREFIX}1",
                value="",
                message_ref=ref,
            ),
            "Apple",
            author="deployer",
            spec=_ui_card("Apple", "Banana"),
            body="fallback",
        )
    await adapter.stop()
    assert adapter._poll_records[poll_ref]["settled"] is True
    assert f"Zulip would not retitle poll {poll_ref}" in caplog.text


@pytest.mark.parametrize("labels", [("Apple", "Apple"), ("- Apple", "Banana")])
async def test_buttons_a_poll_would_change_are_listed_in_the_card_instead(
    zulip: FakeZulip, labels: tuple[str, ...]
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    await _ui_posted(zulip, adapter, _ui_card(*labels))
    await adapter.stop()
    (card,) = zulip.posted()
    assert all(f"[{label}]" in card["content"] for label in labels)
    assert adapter._poll_records == {}


def test_button_labels_the_same_once_cut_are_no_poll() -> None:
    long = "Deploy " + "x" * polls.LABEL_LIMIT
    assert polls.button_labels([f"{long} to staging", f"{long} to prod"]) is None
