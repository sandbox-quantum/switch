"""An agent's card (`ui_spec`) in Switch's own chats: drawn from the message
view, and pressed through `/chats/{room}/cards/{card}/press`, which posts the
press as the presser's message to the agent in the card's thread and takes
one press per card."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from switch_core.db.models import Agent, CardAnswer, Message
from switch_core.ui_spec import UI_CONTENT_KEY, UI_PRESS_KEY
from tests.switch_core.gateway.conftest import _Harness

SPEC: dict[str, Any] = {
    "root": "card",
    "elements": {
        "card": {
            "type": "Card",
            "props": {"title": "Deploy v2?"},
            "children": ["note", "actions"],
        },
        "note": {
            "type": "Text",
            "props": {"content": "All checks **passed**."},
            "children": [],
        },
        "actions": {
            "type": "Actions",
            "props": {},
            "children": ["ship", "hold"],
        },
        "ship": {
            "type": "Button",
            "props": {"id": "ship", "label": "Ship it", "style": "primary"},
            "children": [],
        },
        "hold": {
            "type": "Button",
            "props": {"id": "hold", "label": "Hold", "value": "wait-a-day"},
            "children": [],
        },
    },
}


async def _card(chats: _Harness, agent: Agent, room_id: str, ui: object = SPEC) -> str:
    """A message in the room rewritten as the agent's, carrying `ui`."""
    sent = await chats.send(chats.alice, room_id, "card-source", "Ready to deploy.")
    assert sent.status_code == 200, sent.text
    card_id = str(sent.json()["messages"][0]["messageId"])
    async with chats.factory() as session:
        row = (
            await session.execute(
                select(Message).where(Message.transport_event_id == card_id)
            )
        ).scalar_one()
        row.sender_client_id = agent.client_id
        row.sender_name = agent.name
        row.content = {**row.content, UI_CONTENT_KEY: ui}
        await session.commit()
    return card_id


async def _shown(chats: _Harness, room_id: str) -> dict[str, dict[str, Any]]:
    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    assert page.status_code == 200, page.text
    return {m["messageId"]: m for m in page.json()["messages"]}


async def test_an_agent_card_reads_back_as_its_spec(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    card_id = await _card(chats, agent, room_id)

    shown = (await _shown(chats, room_id))[card_id]

    assert shown["sender"]["kind"] == "agent"
    assert shown["ui"]["root"] == "card"
    assert shown["ui"]["elements"]["ship"]["props"] == {
        "id": "ship",
        "label": "Ship it",
        "style": "primary",
    }
    assert shown["uiAnswer"] is None
    assert shown["uiPress"] is None


async def test_a_card_that_no_longer_parses_is_left_out(
    chats: _Harness, caplog: Any
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    card_id = await _card(chats, agent, room_id, ui={"root": "card", "elements": {}})

    shown = (await _shown(chats, room_id))[card_id]

    assert shown["ui"] is None
    assert shown["body"] == "Ready to deploy."
    assert "no longer parses" in caplog.text


async def test_a_person_s_message_draws_no_card(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    sent = await chats.send(chats.alice, room_id, "s1", "look-alike")
    message_id = sent.json()["messages"][0]["messageId"]
    async with chats.factory() as session:
        row = (
            await session.execute(
                select(Message).where(Message.transport_event_id == message_id)
            )
        ).scalar_one()
        row.content = {**row.content, UI_CONTENT_KEY: SPEC}
        await session.commit()

    assert (await _shown(chats, room_id))[message_id]["ui"] is None


async def test_a_press_posts_the_click_to_the_agent_in_the_card_s_thread(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    card_id = await _card(chats, agent, room_id)

    pressed = await chats.client.post(
        f"/chats/{room_id}/cards/{card_id}/press",
        json={"requestId": "p1", "buttonId": "hold"},
        headers=chats.as_user(chats.alice),
    )

    assert pressed.status_code == 200, pressed.text
    [message] = pressed.json()["messages"]
    assert message["body"] == (
        "@helper Clicked “Hold” (action: hold, value: wait-a-day)"
    )
    assert message["threadRootId"] == card_id
    assert message["sender"]["kind"] == "human"
    assert message["namedAgentIds"] == [agent.id]
    assert message["uiPress"] == {"cardId": card_id, "action": "hold", "label": "Hold"}
    [row] = [
        r
        for r in await chats.message_rows(room_id)
        if r.transport_event_id == message["messageId"]
    ]
    assert row.content[UI_PRESS_KEY] == {
        "action": "hold",
        "value": "wait-a-day",
        "label": "Hold",
        "card_event_id": card_id,
    }
    assert (await _shown(chats, room_id))[card_id]["uiAnswer"] == {
        "by": "alice",
        "label": "Hold",
    }


async def test_a_card_takes_one_press(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    card_id = await _card(chats, agent, room_id)
    path = f"/chats/{room_id}/cards/{card_id}/press"

    first = await chats.client.post(
        path,
        json={"requestId": "p1", "buttonId": "ship"},
        headers=chats.as_user(chats.alice),
    )
    retried = await chats.client.post(
        path,
        json={"requestId": "p1", "buttonId": "ship"},
        headers=chats.as_user(chats.alice),
    )
    second = await chats.client.post(
        path,
        json={"requestId": "p2", "buttonId": "hold"},
        headers=chats.as_user(chats.bob),
    )

    assert first.status_code == 200, first.text
    assert retried.status_code == 200, retried.text
    assert (
        retried.json()["messages"][0]["messageId"]
        == (first.json()["messages"][0]["messageId"])
    )
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "CARD_ANSWERED"
    assert "alice (Ship it)" in second.json()["detail"]["message"]
    async with chats.factory() as session:
        answers = (await session.execute(select(CardAnswer))).scalars().all()
    assert [(a.action, a.answered_by_user_id) for a in answers] == [
        ("ship", chats.alice.id)
    ]


async def test_only_a_member_may_press(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    card_id = await _card(chats, agent, room_id)

    refused = await chats.client.post(
        f"/chats/{room_id}/cards/{card_id}/press",
        json={"requestId": "p1", "buttonId": "ship"},
        headers=chats.as_user(chats.bob),
    )

    assert refused.status_code in (403, 404), refused.text
    async with chats.factory() as session:
        assert (await session.execute(select(CardAnswer))).first() is None


async def test_a_press_names_a_button_the_card_drew(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    card_id = await _card(chats, agent, room_id)
    sent = await chats.send(chats.alice, room_id, "s1", "plain")
    plain_id = sent.json()["messages"][0]["messageId"]

    unknown_button = await chats.client.post(
        f"/chats/{room_id}/cards/{card_id}/press",
        json={"requestId": "p1", "buttonId": "launch"},
        headers=chats.as_user(chats.alice),
    )
    not_a_card = await chats.client.post(
        f"/chats/{room_id}/cards/{plain_id}/press",
        json={"requestId": "p2", "buttonId": "ship"},
        headers=chats.as_user(chats.alice),
    )

    assert unknown_button.status_code == 422, unknown_button.text
    assert unknown_button.json()["detail"]["code"] == "BUTTON_NOT_ON_CARD"
    assert not_a_card.status_code == 404, not_a_card.text
    assert not_a_card.json()["detail"]["code"] == "CARD_NOT_FOUND"
