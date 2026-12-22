"""Switch's own notices with buttons on Zulip: the notice, then a poll from
the Switch bot whose vote presses the button its option stands for, by the
button's own action and value, however the notice is drawn again."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter
from switch_core.invite_offers import InviteOffer, invite_card, pressed_offer
from switch_core.ui_spec import UISpec, parse_ui_spec, pressed_button

from .zulip_fakes import (
    FakeZulip,
    Heard,
    error,
    form,
    listened_before,
    make_adapter,
    start,
    until,
)

PERSON = 9
NONCE = "n0nce"
OFFERS = [
    InviteOffer(agent_id="agent-atlas", agent_label="Atlas", message_id="m1"),
    InviteOffer(agent_id="agent-quill", agent_label="Quill", message_id="m1"),
]
EXPIRES = datetime(2026, 12, 18, 12, 30, tzinfo=UTC)


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    return fake


async def _listening(
    zulip: FakeZulip, state: dict[str, object]
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(state, listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


def _invites(in_room: frozenset[str] = frozenset()) -> UISpec:
    spec = invite_card(OFFERS, in_room)
    assert spec is not None
    return spec


async def _notice(
    zulip: FakeZulip,
    adapter: ZulipAdapter,
    spec: UISpec,
    *,
    expires_at: datetime | None = None,
) -> tuple[int, str]:
    ops = zulip.add_stream("ops")
    root = zulip.post(PERSON, ops, "deploys", "can Atlas look?")
    ref = await adapter.admin_card(
        str(ops),
        "Atlas isn't in this room.",
        spec,
        str(root),
        fallback="Atlas isn't in this room. Type `!invite-agent Atlas`.",
        expires_at=expires_at,
    )
    assert ref is not None
    return ops, ref


def _poll_of(adapter: ZulipAdapter, card_ref: str) -> str:
    (poll_ref,) = [
        ref
        for ref, poll in adapter._poll_records.items()
        if poll.get("card_ref") == card_ref and not poll.get("settled")
    ]
    return poll_ref


def _retitles(zulip: FakeZulip) -> list[tuple[str, str]]:
    return [
        (form(r)["message_id"], json.loads(form(r)["content"])["question"])
        for r in zulip.sent("POST", "/api/v1/submessage")
    ]


async def test_an_invite_notice_is_its_words_then_a_poll_of_its_buttons(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    assert adapter.draws_admin_cards()
    ops, ref = await _notice(zulip, adapter, _invites())
    await adapter.stop()
    notice, poll = zulip.posted()
    assert "Atlas isn't in this room." in notice["content"]
    assert "invite-agent" not in notice["content"]
    assert poll["content"] == "/poll Choose one\nInvite Atlas\nInvite Quill"
    assert notice["topic"] == poll["topic"] == "deploys"
    assert zulip.messages[int(ref)]["content"] == notice["content"]
    poll_ref = _poll_of(adapter, ref)
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict)
    assert stored[poll_ref]["presses"] == [
        ["switch.ui:invite-0", "agent-atlas"],
        ["switch.ui:invite-1", "agent-quill"],
    ]


async def test_a_vote_on_an_invite_poll_names_the_agent_it_offers(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, ref = await _notice(zulip, adapter, _invites())
    zulip.vote(PERSON, int(_poll_of(adapter, ref)), 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    pressed = heard.interactions[0]
    assert pressed.message_ref == ref
    assert pressed.channel_id == str(ops)
    assert pressed.sender_id == str(PERSON)
    assert pressed_offer(OFFERS, pressed.action_id, pressed.value) == OFFERS[1]


async def test_a_vote_still_names_its_agent_after_a_restart(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, ref = await _notice(zulip, adapter, _invites())
    poll_ref = _poll_of(adapter, ref)
    await adapter.stop()
    restarted, again = await _listening(zulip, heard.saved[-1])
    zulip.vote(PERSON, int(poll_ref), 0)
    await until(lambda: len(again.interactions) == 1)
    await restarted.stop()
    pressed = again.interactions[0]
    assert pressed_offer(OFFERS, pressed.action_id, pressed.value) == OFFERS[0]


async def test_an_agent_change_notice_says_when_it_expires_and_a_vote_approves(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    spec = parse_ui_spec(notice_card(NONCE))
    ops, ref = await _notice(zulip, adapter, spec, expires_at=EXPIRES)
    zulip.vote(PERSON, int(_poll_of(adapter, ref)), 0)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    notice, poll = zulip.posted()
    assert notice["content"].endswith("\n*Expires <time:2026-12-18T12:30:00Z>.*")
    assert poll["content"] == "/poll Choose one\nApprove\nDrop"
    pressed = heard.interactions[0]
    button = pressed_button(spec, pressed.action_id, pressed.value)
    assert button is not None and button.label == "Approve"
    assert pressed.value == NONCE


async def test_a_notice_with_fewer_buttons_keeps_its_poll(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, ref = await _notice(zulip, adapter, _invites())
    poll_ref = _poll_of(adapter, ref)
    await adapter.update_admin_card(
        str(ops),
        ref,
        "Atlas isn't in this room.\n\n✅ Atlas is in the room",
        _invites(frozenset({"agent-atlas"})),
        None,
    )
    zulip.vote(PERSON, int(poll_ref), 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    assert "✅ Atlas is in the room" in zulip.messages[int(ref)]["content"]
    assert _retitles(zulip) == []
    assert len(zulip.posted()) == 2
    assert _poll_of(adapter, ref) == poll_ref
    pressed = heard.interactions[0]
    assert pressed_offer(OFFERS, pressed.action_id, pressed.value) == OFFERS[1]


async def test_a_notice_left_with_no_buttons_closes_its_poll(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    spec = parse_ui_spec(notice_card(NONCE))
    ops, ref = await _notice(zulip, adapter, spec, expires_at=EXPIRES)
    poll_ref = _poll_of(adapter, ref)
    await adapter.update_admin_card(
        str(ops), ref, "✅ Approved by Test Person", None, None
    )
    await adapter.stop()
    content = zulip.messages[int(ref)]["content"]
    assert content.endswith("✅ Approved by Test Person")
    assert "Expires" not in content
    assert _retitles(zulip) == [(poll_ref, "Choose one · closed")]
    assert adapter._poll_records[poll_ref]["settled"] is True
    assert len(zulip.posted()) == 2


async def test_an_expired_notice_closes_its_poll_and_offers_ask_again(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, ref = await _notice(
        zulip, adapter, parse_ui_spec(notice_card(NONCE)), expires_at=EXPIRES
    )
    first = _poll_of(adapter, ref)
    again = parse_ui_spec(again_card(NONCE))
    await adapter.update_admin_card(str(ops), ref, "⌛ Expired", again, None)
    second = _poll_of(adapter, ref)
    zulip.vote(PERSON, int(second), 0)
    zulip.vote(PERSON, int(first), 0)
    await until(lambda: len(heard.interactions) == 2)
    await adapter.stop()
    assert _retitles(zulip) == [(first, "Choose one · closed")]
    asked = zulip.posted()[-1]
    assert asked["content"] == "/poll Choose one\nAsk again"
    assert asked["topic"] == "deploys"
    assert second != first
    asking, late = heard.interactions
    button = pressed_button(again, asking.action_id, asking.value)
    assert button is not None and button.label == "Ask again"
    assert asking.message_ref == late.message_ref == ref
    assert (late.action_id, late.value) == ("switch.ui:confirm", NONCE)


async def test_buttons_that_dont_fit_a_poll_post_the_typed_text(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    twins = [
        InviteOffer(agent_id="a", agent_label="Atlas", message_id="m1"),
        InviteOffer(agent_id="b", agent_label="Atlas", message_id="m1"),
    ]
    spec = invite_card(twins, ())
    assert spec is not None
    ops, ref = await _notice(zulip, adapter, spec)
    await adapter.stop()
    (notice,) = zulip.posted()
    assert "!invite-agent Atlas" in notice["content"]
    assert adapter._poll_records == {}


async def test_a_refused_poll_leaves_the_notice_saying_what_to_type(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())

    async def refuse_polls(request: httpx.Request) -> httpx.Response:
        if form(request).get("content", "").startswith("/poll"):
            return error("BAD_REQUEST", "Widgets are disabled")
        return await zulip._route(request)

    zulip.on("POST", "/api/v1/messages", refuse_polls)
    with caplog.at_level(logging.ERROR):
        ops, ref = await _notice(zulip, adapter, _invites())
    await adapter.stop()
    assert "!invite-agent Atlas" in zulip.messages[int(ref)]["content"]
    assert adapter._poll_records == {}
    assert "Widgets are disabled" in caplog.text


async def test_a_notice_whose_poll_another_process_posted_keeps_its_buttons(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, heard = await _listening(zulip, listened_before())
    ops, ref = await _notice(zulip, adapter, _invites())
    await adapter.stop()
    fresh, _ = await _listening(zulip, listened_before())
    with caplog.at_level(logging.WARNING):
        await fresh.update_admin_card(
            str(ops), ref, "Atlas isn't in this room.", _invites(), None
        )
    await fresh.stop()
    assert len(zulip.posted()) == 2
    assert _retitles(zulip) == []
    assert "is not remembered" in caplog.text
