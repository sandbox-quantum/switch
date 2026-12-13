"""Human emoji reactions in Switch chats: toggling via
`POST /chats/{room}/messages/{message}/reactions`, reading back `senderUserIds`
on `ChatMessage.reactions`, and enforcing membership & read-only checks."""

from __future__ import annotations

from tests.switch_core.gateway.conftest import _Harness


async def test_member_can_toggle_reaction_and_read_sender_user_ids(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "rx-room")
    sent = await chats.send(chats.alice, room_id, "rx-msg-1", "Check this PR please")
    assert sent.status_code == 200, sent.text
    msg_id = str(sent.json()["messages"][0]["messageId"])

    # Add reaction using a shortcode — normalized to Unicode emoji.
    added = await chats.client.post(
        f"/chats/{room_id}/messages/{msg_id}/reactions",
        json={"emoji": ":thumbsup:"},
        headers=chats.as_user(chats.alice),
    )
    assert added.status_code == 200, added.text
    payload = added.json()
    assert payload["messageId"] == msg_id
    assert payload["emoji"] == "👍"
    assert payload["added"] is True
    assert payload["reactions"] == [
        {
            "emoji": "👍",
            "count": 1,
            "senders": [chats.alice.name],
            "senderUserIds": [chats.alice.id],
        }
    ]

    # Reading the timeline returns the aggregated reaction + senderUserIds.
    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    assert page.status_code == 200, page.text
    shown = {m["messageId"]: m for m in page.json()["messages"]}[msg_id]
    assert shown["reactions"] == payload["reactions"]

    # Toggling the same emoji again removes it cleanly.
    removed = await chats.client.post(
        f"/chats/{room_id}/messages/{msg_id}/reactions",
        json={"emoji": "👍"},
        headers=chats.as_user(chats.alice),
    )
    assert removed.status_code == 200, removed.text
    rm_payload = removed.json()
    assert rm_payload["added"] is False
    assert rm_payload["reactions"] == []


async def test_non_member_cannot_react_and_missing_message_404s(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "rx-room-2")
    sent = await chats.send(chats.alice, room_id, "rx-msg-2", "Private note")
    msg_id = str(sent.json()["messages"][0]["messageId"])

    refused = await chats.client.post(
        f"/chats/{room_id}/messages/{msg_id}/reactions",
        json={"emoji": "👀"},
        headers=chats.as_user(chats.bob),
    )
    assert refused.status_code in (403, 404), refused.text

    missing = await chats.client.post(
        f"/chats/{room_id}/messages/no-such-msg/reactions",
        json={"emoji": "👀"},
        headers=chats.as_user(chats.alice),
    )
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
