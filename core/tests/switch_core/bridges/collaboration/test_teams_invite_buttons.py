"""Invite buttons under Switch's own notices on Teams: the notice posted as the
bot's own text with a card of `Action.Execute` buttons under it, a press read
back as the invite it names, and the pressed button taken off once the agent
is in."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.bridges.collaboration.teams.cards import INVITE_VERB
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorRefused,
    BotConnectorThrottled,
)
from switch_core.invite_offers import INVITE_ACTION, InviteOffer

from .test_teams_sdk_only import CHANNEL, CHAT, ROOT, SERVICE_URL, _Connector, _teams

CONVERSATION = f"{CHANNEL};messageid={ROOT}"
HELPER = "0b6f3c1e-0000-4000-8000-000000000001"
REVIEWER = "0b6f3c1e-0000-4000-8000-000000000002"
OFFERS = [
    InviteOffer(agent_id=HELPER, agent_label="Helper", message_id=None),
    InviteOffer(agent_id=REVIEWER, agent_label="Reviewer", message_id="m-1"),
]
NOTICE = "⚠️ @alice **Helper** isn't in this room.\nInvite it below."


def _handled() -> tuple[TeamsAdapter, _Connector, list[InboundInteraction]]:
    adapter, connector = _teams()
    adapter.prime_mention_targets({"alice": "aad-alice"})
    seen: list[InboundInteraction] = []

    async def record(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(record)
    return adapter, connector, seen


async def _ignore(_: InboundInteraction) -> None:
    return None


def _card(activity: dict[str, Any]) -> dict[str, Any]:
    [attachment] = activity["attachments"]
    return dict(attachment["content"])


def _buttons(activity: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        action
        for block in _card(activity)["body"]
        if block["type"] == "ActionSet"
        for action in block["actions"]
    ]


def _press(agent_id: str, *, message: str = "MSG1") -> dict[str, Any]:
    return {
        "type": "invoke",
        "name": "adaptiveCard/action",
        "serviceUrl": SERVICE_URL,
        "conversation": {"id": CONVERSATION, "conversationType": "channel"},
        "channelData": {"channel": {"id": CHANNEL}},
        "replyToId": message,
        "from": {"id": "29:presser", "aadObjectId": "aad-kim", "name": "Kim"},
        "value": {
            "action": {
                "type": "Action.Execute",
                "verb": INVITE_VERB,
                "data": {"switchInvite": {"agent": agent_id}},
            },
            "trigger": "manual",
        },
    }


# What Teams is answered with for a press that left nothing more to say.
TAKEN = {
    "statusCode": 200,
    "type": "application/vnd.microsoft.activity.message",
    "value": "Got it.",
}


async def test_the_notice_is_the_bots_own_text_with_a_button_per_agent() -> None:
    adapter, connector, _ = _handled()
    plain, plain_connector = _teams()
    plain.prime_mention_targets({"alice": "aad-alice"})

    ref = await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )
    await plain.admin_message(CHANNEL, NOTICE, ROOT, message_type="absent_agent")

    assert ref == "MSG1"
    [sent] = connector.sends
    [plain_sent] = plain_connector.sends
    assert sent["conversation_id"] == plain_sent["conversation_id"] == CONVERSATION
    activity = sent["activity"]
    # The notice as `admin_message` draws it, mention entity and all; the
    # buttons are the only thing added.
    assert {k: v for k, v in activity.items() if k != "attachments"} == plain_sent[
        "activity"
    ]
    assert activity["entities"][0]["mentioned"]["id"] == "aad-alice"
    card = _card(activity)
    # The bot speaking, not an agent: no header above the buttons.
    assert [block["type"] for block in card["body"]] == ["ActionSet"]
    assert card["version"] == "1.5"
    assert _buttons(activity) == [
        {
            "type": "Action.Execute",
            "title": "Invite Helper",
            "verb": INVITE_VERB,
            "data": {"switchInvite": {"agent": HELPER}},
            "fallback": "drop",
        },
        {
            "type": "Action.Execute",
            "title": "Invite Reviewer",
            "verb": INVITE_VERB,
            "data": {"switchInvite": {"agent": REVIEWER}},
            "fallback": "drop",
        },
    ]


@pytest.mark.parametrize(
    ("chat", "thread"),
    [
        pytest.param(False, None, id="opens-its-own-post"),
        pytest.param(True, "500", id="a-chat-stays-flat"),
    ],
)
async def test_the_notice_lands_where_admin_message_would(
    chat: bool, thread: str | None
) -> None:
    adapter, connector = _teams(chat=chat)
    adapter.set_interaction_handler(_ignore)
    plain, plain_connector = _teams(chat=chat)
    channel = CHAT if chat else CHANNEL

    ref = await adapter.admin_invite_message(
        channel, "No agents yet.", thread, message_type="no_agents", offers=OFFERS
    )
    plain_ref = await plain.admin_message(
        channel, "No agents yet.", thread, message_type="no_agents"
    )

    assert ref == plain_ref
    assert [t["channel_id"] for t in connector.threads] == [
        t["channel_id"] for t in plain_connector.threads
    ]
    assert [s["conversation_id"] for s in connector.sends] == [
        s["conversation_id"] for s in plain_connector.sends
    ]


async def test_a_bridge_that_takes_no_presses_posts_the_notice_alone() -> None:
    adapter, connector = _teams()

    ref = await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )

    assert ref == "MSG1"
    [sent] = connector.sends
    assert "attachments" not in sent["activity"]


async def test_a_notice_teams_refuses_with_its_buttons_is_posted_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, connector, _ = _handled()
    attempts: list[dict[str, Any]] = []
    send = connector.send_to_conversation

    async def refuse_cards(
        *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        attempts.append(activity)
        if "attachments" in activity:
            raise BotConnectorRefused("bad card", status=400, retry_after=None)
        return await send(
            service_url=service_url,
            conversation_id=conversation_id,
            activity=activity,
        )

    connector.send_to_conversation = refuse_cards  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        ref = await adapter.admin_invite_message(
            CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
        )

    assert ref == "MSG1"
    assert [("attachments" in a) for a in attempts] == [True, False]
    assert "posting the notice alone" in caplog.text
    assert adapter._invite_notices == {}


async def test_a_throttle_is_not_taken_for_refused_buttons() -> None:
    adapter, connector, _ = _handled()
    connector.fail_send = BotConnectorThrottled("slow", status=429, retry_after=3600.0)

    with pytest.raises(BotConnectorThrottled):
        await adapter.admin_invite_message(
            CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
        )


async def test_a_press_reads_back_as_the_invite_naming_the_agent() -> None:
    adapter, _, seen = _handled()
    ref = await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )

    assert await adapter.receive_activity(_press(REVIEWER)) == TAKEN

    [press] = seen
    assert press.action_id == INVITE_ACTION
    assert press.value == REVIEWER
    # The id `admin_invite_message` returned, which core maps to the notice.
    assert press.message_ref == ref
    assert press.channel_id == CHANNEL
    assert press.sender_id == "aad-kim"
    assert press.sender_display_name == "Kim"


async def test_a_press_with_no_agent_is_refused() -> None:
    adapter, _, seen = _handled()

    answer = await adapter.receive_activity(_press(""))

    assert answer is not None and answer["statusCode"] == 400
    assert seen == []


def _settling(adapter: TeamsAdapter, line: str) -> None:
    async def settle(interaction: InboundInteraction) -> None:
        await adapter.settle_invite_press(interaction, line)

    adapter.set_interaction_handler(settle)


async def test_a_settled_press_takes_off_only_its_own_button() -> None:
    adapter, connector, _ = _handled()
    await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )
    posted = connector.sends[0]["activity"]
    _settling(adapter, "✅ Kim added <at>alice</at> @channel")

    assert await adapter.receive_activity(_press(HELPER)) == TAKEN

    [update] = connector.updates
    assert update["activity_id"] == "MSG1"
    assert update["conversation_id"] == CONVERSATION
    assert update["service_url"] == SERVICE_URL
    activity = update["activity"]
    assert activity["text"] == posted["text"]
    assert activity["entities"] == posted["entities"]
    assert [b["data"]["switchInvite"]["agent"] for b in _buttons(activity)] == [
        REVIEWER
    ]
    *_, line = _card(activity)["body"]
    # Escaped: the line names nobody and pages nobody.
    assert line["type"] == "TextBlock"
    assert line["text"] == "✅ Kim added <\u200bat>alice<\u200b/at> @\u200bchannel"


async def test_the_last_button_settled_leaves_only_the_lines() -> None:
    adapter, connector, _ = _handled()
    await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )

    _settling(adapter, "✅ Kim added Helper")
    await adapter.receive_activity(_press(HELPER))
    _settling(adapter, "✅ Kim added Reviewer")
    await adapter.receive_activity(_press(REVIEWER))

    card = _card(connector.updates[-1]["activity"])
    assert [(b["type"], b.get("text")) for b in card["body"]] == [
        ("TextBlock", "✅ Kim added Helper"),
        ("TextBlock", "✅ Kim added Reviewer"),
    ]
    # Nothing left to press needs no newer schema.
    assert card["version"] == "1.4"


async def test_a_settle_teams_refuses_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, connector, _ = _handled()
    await adapter.admin_invite_message(
        CHANNEL, NOTICE, ROOT, message_type="absent_agent", offers=OFFERS
    )
    connector.fail_update = BotConnectorRefused("no", status=400, retry_after=None)
    _settling(adapter, "✅ Kim added Helper")

    with caplog.at_level(logging.WARNING):
        assert await adapter.receive_activity(_press(HELPER)) == TAKEN

    assert connector.updates == []
    assert "stays pressable" in caplog.text
    # Not redrawn, so not remembered as redrawn: the next press starts from
    # what is still showing.
    assert len(adapter._invite_notices["MSG1"].offers) == 2


async def test_a_press_on_a_notice_this_process_did_not_post_leaves_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, connector, _ = _handled()
    _settling(adapter, "✅ Kim added Helper")

    with caplog.at_level(logging.WARNING):
        assert await adapter.receive_activity(_press(HELPER)) == TAKEN

    assert connector.updates == []
    assert "did not post that notice" in caplog.text
