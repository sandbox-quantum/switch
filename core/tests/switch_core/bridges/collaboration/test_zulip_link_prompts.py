"""A link prompt on Zulip: its words by direct message from the Switch bot,
then a poll whose vote is the tap. Whichever process sent it, the one that
hears the vote reads the poll back from Zulip, and the press names the
prompt by the numbers it offered."""

from __future__ import annotations

import json

import pytest

from switch_core.account_links import prompt_offer_in, prompt_offer_value
from switch_core.bridges.collaboration.link_prompts import compose_prompt
from switch_core.bridges.collaboration.models import (
    DirectMessageUnavailable,
    DirectPrompt,
)
from switch_core.bridges.collaboration.session.renderers import (
    parse_answer_position,
)
from switch_core.bridges.collaboration.zulip import polls
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter

from .zulip_fakes import (
    FakeZulip,
    Heard,
    form,
    listened_before,
    make_adapter,
    start,
    until,
)

PERSON = 9
OTHER = 11
CHOICES = [17, 42, 83]


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    fake.add_user(OTHER, "Other Person")
    return fake


def _prompt() -> DirectPrompt:
    return compose_prompt(
        platform="Zulip", choices=CHOICES, token="lnk.secret", way_back=None
    )


async def _listening(zulip: FakeZulip) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(listened_before(), listening=True)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


async def _sent_elsewhere(zulip: FakeZulip) -> int:
    """A prompt sent by a process that doesn't hold the bridge, as a request
    reaching another replica sends one."""
    quiet = await _quiet()
    try:
        return int(await quiet.send_direct_prompt(str(PERSON), _prompt()))
    finally:
        await quiet.stop()


async def _quiet() -> ZulipAdapter:
    adapter, heard = make_adapter(listened_before(), listening=False)
    await start(adapter, heard)
    return adapter


async def test_the_prompt_is_its_words_then_a_poll_by_direct_message(
    zulip: FakeZulip,
) -> None:
    adapter = await _quiet()
    assert adapter.direct_prompt_unavailable() is None
    ref = await adapter.send_direct_prompt(str(PERSON), _prompt())
    await adapter.stop()
    words, poll = [form(r) for r in zulip.sent("POST", "/api/v1/messages")]
    assert words["type"] == poll["type"] == "direct"
    assert json.loads(words["to"]) == json.loads(poll["to"]) == [PERSON]
    assert "tap the number Switch is showing you" in words["content"]
    assert "lnk.secret" not in words["content"] + poll["content"]
    assert poll["content"] == (
        "/poll Which number is Switch showing you?\n17\n42\n83\nNot me"
    )
    assert zulip.messages[int(ref)]["content"] == poll["content"]
    link = adapter.direct_prompt_link(ref)
    assert link is not None and link.endswith(f"/#narrow/dm/{PERSON}/near/{ref}")


async def test_a_vote_on_a_prompt_another_process_sent_presses_its_number(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip)
    poll = await _sent_elsewhere(zulip)
    vote = zulip.vote(PERSON, poll, 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    pressed = heard.interactions[0]
    assert parse_answer_position(pressed.action_id) == 2
    assert prompt_offer_in(pressed.value) == CHOICES
    assert pressed.value == prompt_offer_value(CHOICES)
    assert pressed.sender_id == str(PERSON)
    assert pressed.channel_id == f"dm:{PERSON}"
    assert pressed.message_ref == str(poll)
    assert pressed.interaction_id == str(vote)
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict) and stored[str(poll)]["offer"] == CHOICES


async def test_not_me_is_the_option_after_the_numbers(zulip: FakeZulip) -> None:
    adapter, heard = await _listening(zulip)
    poll = await _sent_elsewhere(zulip)
    zulip.vote(PERSON, poll, 3)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.stop()
    assert parse_answer_position(heard.interactions[0].action_id) == 4


async def test_a_poll_is_read_back_once_and_votes_on_other_polls_press_nothing(
    zulip: FakeZulip,
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _listening(zulip)
    theirs = zulip.post(
        PERSON, ops, "lunch", "/poll Which number is Switch showing you?\n1\n2"
    )
    own_dm = zulip.dm(PERSON, "/poll Which number is Switch showing you?\n1\n2")
    zulip.vote(OTHER, theirs, 0)
    zulip.vote(PERSON, theirs, 1)
    zulip.vote(PERSON, own_dm, 0)
    poll = await _sent_elsewhere(zulip)
    zulip.vote(PERSON, poll, 0)
    zulip.vote(PERSON, poll, 2)
    await until(lambda: len(heard.interactions) == 2)
    await adapter.stop()
    assert {i.message_ref for i in heard.interactions} == {str(poll)}
    fetched = [
        r.url.path
        for r in zulip.requests
        if r.method == "GET" and r.url.path.startswith("/api/v1/messages/")
    ]
    assert sorted(fetched) == sorted(
        f"/api/v1/messages/{m}" for m in (theirs, own_dm, poll)
    )


async def test_settling_retitles_the_poll_and_says_what_happened_under_it(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _listening(zulip)
    poll = await _sent_elsewhere(zulip)
    zulip.vote(PERSON, poll, 1)
    await until(lambda: len(heard.interactions) == 1)
    await adapter.settle_direct_prompt(str(poll), "**Linked** to Switch.")
    zulip.vote(PERSON, poll, 0)
    await until(lambda: len(heard.interactions) == 2)
    await adapter.stop()
    retitle = form(zulip.sent("POST", "/api/v1/submessage")[0])
    assert json.loads(retitle["content"]) == {
        "type": "question",
        "question": f"{polls.PROMPT_QUESTION} · answered",
    }
    told = form(zulip.sent("POST", "/api/v1/messages")[-1])
    assert json.loads(told["to"]) == [PERSON] and "Linked" in told["content"]
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict) and stored[str(poll)]["settled"] is True


async def test_a_person_zulip_wont_message_gets_the_code_with_zulips_words(
    zulip: FakeZulip,
) -> None:
    zulip.users[PERSON]["is_active"] = False
    adapter = await _quiet()
    with pytest.raises(DirectMessageUnavailable, match="no longer using Zulip"):
        await adapter.send_direct_prompt(str(PERSON), _prompt())
    await adapter.stop()


def test_a_bot_that_isnt_working_sends_no_prompt() -> None:
    adapter, _ = make_adapter(listened_before(), listening=False)
    adapter._dead = "Zulip refused the bot's key."
    reason = adapter.direct_prompt_unavailable()
    assert reason is not None and "use the code" in reason
