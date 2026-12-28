"""`/chats`: membership as the only read authority, retryable creates and
sends, and the live event stream — against real Postgres.

The routes run behind a real `ChatService`, `RoomService` and Postgres
provisioning. Only the running-client registry is faked (no agent consumer
runs here) and the message listener, whose wake-ups the stream tests ring by
hand so a missed notification can be staged. The stream tests across
processes add a second chat service on the same database, each process with
its own signal bus on the real `NOTIFY` channel.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, update

from switch_core.addressing import owner_only_policy
from switch_core.agent_runs import TRACE_OPENING
from switch_core.bridges.agent.agent_change_requests import CONFIRM_COMMAND
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
    APPROVER_MENTION_KEY,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
)
from switch_core.clients.consumer import Consumer
from switch_core.db.models import (
    Agent,
    AgentEventRow,
    AgentSessionActivityItem,
    ApprovalRequest,
    ChatOperation,
    ChatOwnerGrant,
    Client,
    ClientRoom,
    CollaborationBridge,
    Message,
    Room,
    TenantMember,
    User,
    room_agents,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.delivery.media_limits import MediaLimits
from switch_core.events import CommandEvent
from switch_core.gateway import chats as chats_module
from switch_core.gateway.auth import session_is_current
from switch_core.gateway.chats import (
    chat_activity_events,
    chat_events,
)
from switch_core.logging_context import structured_fields
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.quotas import UNLIMITED
from switch_core.security_events import LOGGER_NAME as SECURITY_LOGGER_NAME
from switch_core.session_activity.listener import Change
from switch_core.transport import RoomRef
from switch_core.transport.observer import ParticipantMessage
from switch_core.transport.stored import to_inbound
from tests.switch_core.gateway.conftest import (
    STAGED_UPLOAD_MAX_BYTES,
    STAGED_UPLOAD_MAX_FILES,
    _Harness,
    _Process,
)
from tests.telemetry_records import recording_telemetry


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


# ── Access ───────────────────────────────────────────────────────────────────


async def test_public_room_is_not_readable_without_membership(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    async with chats.factory() as session:
        room = Room(
            transport_room_id="!public:test",
            name="public",
            description="",
            owner_id=chats.alice.id,
            read_visibility="public",
            write_visibility="public",
        )
        session.add(room)
        await session.flush()
        await session.execute(
            room_agents.insert().values(room_id=room.id, agent_id=agent.id)
        )
        await session.commit()

    response = await chats.client.get(
        f"/chats/{room.id}/messages", headers=chats.as_user(chats.bob)
    )
    assert response.status_code == 403
    assert _code(response) == "NOT_A_MEMBER"

    sent = await chats.send(chats.bob, room.id, "r1", "hello")
    assert sent.status_code == 403
    assert await chats.message_rows(room.id) == []

    missing = await chats.client.get(
        "/chats/no-such-room/messages", headers=chats.as_user(chats.bob)
    )
    assert missing.status_code == 404


async def test_a_member_who_does_not_manage_cannot_join_or_invite(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    # A private chat they are not in is not there for them, whatever they
    # ask of it: it answers as an unknown id does.
    self_join = await chats.invite(chats.bob, room_id, chats.bob)
    assert self_join.status_code == 404
    assert _code(self_join) == "ROOM_NOT_FOUND"

    read = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    assert read.status_code == 404
    assert _code(read) == "ROOM_NOT_FOUND"


async def test_a_manager_invites_tenant_members(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    invited = await chats.invite(chats.alice, room_id, chats.bob)
    assert invited.status_code == 200, invited.text
    assert {m["userId"] for m in invited.json()["members"]} == {
        chats.alice.id,
        chats.bob.id,
    }
    read = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    assert read.status_code == 200

    outsider = await chats.invite(chats.alice, room_id, chats.carol)
    assert outsider.status_code == 422
    assert _code(outsider) == "NOT_A_TENANT_MEMBER"

    # A chat is its people's: administering the workspace manages nobody
    # else's, so an admin may not add themselves to it, or read it, and is
    # not told it is there.
    joined = await chats.invite(chats.admin, room_id, chats.admin)
    assert joined.status_code == 404
    assert _code(joined) == "ROOM_NOT_FOUND"
    unread = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.admin)
    )
    assert unread.status_code == 404


async def test_losing_the_tenant_role_revokes_access(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    async with chats.factory() as session:
        await session.execute(
            delete(TenantMember).where(TenantMember.user_id == chats.bob.id)
        )
        await session.commit()

    read = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    assert read.status_code == 404
    listed = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert listed.json() == {"chats": [], "nextCursor": None}


async def test_removing_a_member_and_leaving(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    assert (await chats.invite(chats.alice, room_id, chats.admin)).status_code == 200

    refused = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.admin.id}", headers=chats.as_user(chats.bob)
    )
    assert refused.status_code == 403

    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.bob.id}", headers=chats.as_user(chats.alice)
    )
    assert removed.status_code == 204
    read = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    assert read.status_code == 404

    left = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.admin.id}", headers=chats.as_user(chats.admin)
    )
    assert left.status_code == 204
    members = await chats.client.get(
        f"/chats/{room_id}/members", headers=chats.as_user(chats.alice)
    )
    assert [m["userId"] for m in members.json()["members"]] == [chats.alice.id]


# ── Creating a chat ──────────────────────────────────────────────────────────


async def test_a_new_chat_is_a_private_direct_room_owned_by_its_creator(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    response = await chats.create_chat(chats.alice, agent, "c1")
    assert response.status_code == 200, response.text
    chat = response.json()["chat"]
    assert chat["channelType"] == "direct"
    assert chat["bridgeType"] is None
    assert chat["canManage"] is True
    assert [a["id"] for a in chat["agents"]] == [agent.id]
    assert chat["lastMessage"] is None

    async with chats.factory() as session:
        room = await session.get(Room, chat["roomId"])
        assert room is not None
        assert room.bridge_id is None
        assert room.read_visibility == "private"
        assert room.write_visibility == "private"
        assert room.owner_id == chats.alice.id
        assert room.created_by == chats.alice.id
        members = set(
            (
                await session.execute(
                    select(ClientRoom.client_id).where(ClientRoom.room_id == room.id)
                )
            ).scalars()
        )
        member = await chats.service.member_client(session, chats.alice.id)
        assert member is not None
        assert {member.id, agent.client_id} <= members

    listed = await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    assert [c["roomId"] for c in listed.json()["chats"]] == [chat["roomId"]]


async def test_a_registered_agent_reports_its_provider(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    async with chats.factory() as session:
        row = await session.get(Agent, agent.id)
        assert row is not None
        row.metadata_ = {"known_agent_type": "claude-code"}
        await session.commit()
    other = await chats.agent("plain", owner=chats.alice)

    first = await chats.create_chat(chats.alice, agent, "c1")
    second = await chats.create_chat(chats.alice, other, "c2")
    assert first.json()["chat"]["agents"][0]["provider"] == "claude"
    assert second.json()["chat"]["agents"][0]["provider"] is None


async def test_an_owner_only_agent_refuses_a_chat_from_anyone_else(
    chats: _Harness,
) -> None:
    agent = await chats.agent(
        "private", owner=chats.alice, policy=owner_only_policy([]).model_dump()
    )
    refused = await chats.create_chat(chats.bob, agent, "c1")
    assert refused.status_code == 403
    assert _code(refused) == "AGENT_NOT_ALLOWED"
    async with chats.factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 0

    allowed = await chats.create_chat(chats.alice, agent, "c1")
    assert allowed.status_code == 200


async def test_creating_twice_with_one_request_id_creates_one_chat(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)
    first = await chats.new_chat(chats.alice, agent, "c1")
    second = await chats.new_chat(chats.alice, agent, "c1")
    assert first == second

    reused = await chats.create_chat(chats.alice, other, "c1")
    assert reused.status_code == 409
    assert _code(reused) == "REQUEST_REUSED"
    async with chats.factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 1


async def test_several_agents_make_a_private_channel_with_all_of_them(
    chats: _Harness,
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)
    response = await chats.client.post(
        "/chats",
        json={"agentIds": [helper.id, other.id, helper.id], "requestId": "c1"},
        headers=chats.as_user(chats.alice),
    )
    assert response.status_code == 200, response.text
    chat = response.json()["chat"]
    assert chat["channelType"] == "channel_private"
    assert chat["bridgeType"] is None
    assert sorted(a["id"] for a in chat["agents"]) == sorted([helper.id, other.id])
    assert chat["name"] == "New Chat"

    async with chats.factory() as session:
        clients = set(await RoomStore().get_client_ids(session, chat["roomId"]))
        member = await chats.service.member_client(session, chats.alice.id)
        assert member is not None
        assert {member.id, helper.client_id, other.client_id} <= clients

    sent = await chats.send(
        chats.alice, chat["roomId"], "s1", "your turn", mentionAgentId=other.id
    )
    assert sent.json()["messages"][0]["body"] == "@other your turn"


async def test_a_chat_with_several_agents_needs_every_one_allowed(
    chats: _Harness,
) -> None:
    open_agent = await chats.agent("helper", owner=chats.alice)
    private = await chats.agent(
        "private", owner=chats.alice, policy=owner_only_policy([]).model_dump()
    )
    refused = await chats.client.post(
        "/chats",
        json={"agentIds": [open_agent.id, private.id], "requestId": "c1"},
        headers=chats.as_user(chats.bob),
    )
    assert refused.status_code == 403
    assert _code(refused) == "AGENT_NOT_ALLOWED"
    async with chats.factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 0


async def test_the_agents_are_part_of_a_create_request(chats: _Harness) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)

    def create(agent_ids: list[str]) -> Any:
        return chats.client.post(
            "/chats",
            json={"agentIds": agent_ids, "requestId": "c1"},
            headers=chats.as_user(chats.alice),
        )

    first = await create([helper.id, other.id])
    assert first.status_code == 200, first.text
    again = await create([helper.id, other.id])
    assert again.json()["chat"]["roomId"] == first.json()["chat"]["roomId"]
    changed = await create([helper.id])
    assert changed.status_code == 409
    assert _code(changed) == "REQUEST_REUSED"


async def test_a_create_names_its_agents_one_way(chats: _Harness) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    for body in (
        {"requestId": "c1"},
        {"requestId": "c3", "agentId": helper.id, "agentIds": [helper.id]},
    ):
        response = await chats.client.post(
            "/chats", json=body, headers=chats.as_user(chats.alice)
        )
        assert response.status_code == 422, body
        assert _code(response) == "AGENTS_REQUIRED"


async def test_a_create_that_stopped_after_the_room_committed_is_repaired(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)

    async def crash(*_args: object) -> None:
        raise RuntimeError("process died")

    with monkeypatch.context() as patch:
        patch.setattr(chats.room_service, "_invite_clients", crash)
        with pytest.raises(RuntimeError):
            await chats.create_chat(chats.alice, agent, "c1")

    async with chats.factory() as session:
        operation = await session.get(
            ChatOperation,
            ("00000000-0000-0000-0000-000000000000", chats.alice.id, "c1"),
        )
        assert operation is not None and operation.state == "pending"
        rooms = list((await session.execute(select(Room))).scalars())
        assert len(rooms) == 1
        assert await RoomStore().get_client_ids(session, rooms[0].id) == []

    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert room_id == rooms[0].id
    async with chats.factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 1
        clients = set(await RoomStore().get_client_ids(session, room_id))
        assert agent.client_id in clients
        member = await chats.service.member_client(session, chats.alice.id)
        assert member is not None and member.id in clients


# ── Sending ──────────────────────────────────────────────────────────────────


async def test_a_sent_message_reads_back_as_the_console_member(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    sent = await chats.send(chats.alice, room_id, "s1", "hello **there**")
    assert sent.status_code == 200, sent.text
    [message] = sent.json()["messages"]
    assert message["source"] == "console"
    assert message["sender"]["kind"] == "human"
    assert message["sender"]["userId"] == chats.alice.id
    assert message["sender"]["name"] == "alice"
    assert message["clientTxn"] == "s1:0"
    assert message["format"] == "org.matrix.custom.html"
    assert message["threadRootId"] is None

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    body = page.json()
    assert [m["messageId"] for m in body["messages"]] == [message["messageId"]]
    assert body["headSeq"] >= message["seq"]
    assert body["hasMore"] is False


async def test_a_sent_message_is_an_event_of_the_agent_in_the_chat(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    sent = await chats.send(chats.alice, room_id, "s1", "hello")
    assert sent.status_code == 200, sent.text
    [message] = sent.json()["messages"]

    assert (room_id, message["seq"]) in await _events_of(chats, agent)


async def test_a_plain_sent_message_carries_no_html(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    sent = await chats.send(chats.alice, room_id, "s1", "just a plain line\nand a < b")
    assert sent.status_code == 200, sent.text
    [message] = sent.json()["messages"]
    assert message["format"] is None
    assert message["body"] == "just a plain line\nand a < b"


async def test_paging_walks_back_by_seq(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    for i in range(3):
        assert (
            await chats.send(chats.alice, room_id, f"s{i}", f"m{i}")
        ).status_code == 200

    newest = await chats.client.get(
        f"/chats/{room_id}/messages?limit=2", headers=chats.as_user(chats.alice)
    )
    page = newest.json()
    assert [m["body"] for m in page["messages"]] == ["m1", "m2"]
    assert page["hasMore"] is True
    older = await chats.client.get(
        f"/chats/{room_id}/messages?limit=2&beforeSeq={page['messages'][0]['seq']}",
        headers=chats.as_user(chats.alice),
    )
    assert [m["body"] for m in older.json()["messages"]] == ["m0"]
    assert older.json()["hasMore"] is False


async def test_a_send_that_failed_before_commit_posts_once_on_retry(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    for upload_id in ("u1", "u2", "u3"):
        staged = await chats.upload(
            chats.alice, room_id, upload_id, b"png", f"{upload_id}.png"
        )
        assert staged.status_code == 200, staged.text

    original = MessageStore.create
    calls = 0

    async def fail_on_second(self: MessageStore, *args: Any, **kwargs: Any) -> Message:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("database went away")
        return await original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(MessageStore, "create", fail_on_second)
        with pytest.raises(RuntimeError):
            await chats.send(
                chats.alice, room_id, "s1", "three files", uploadIds=["u1", "u2", "u3"]
            )
    assert await chats.message_rows(room_id) == []

    retried = await chats.send(
        chats.alice, room_id, "s1", "three files", uploadIds=["u1", "u2", "u3"]
    )
    assert retried.status_code == 200, retried.text
    parts = retried.json()["messages"]
    assert [p["clientTxn"] for p in parts] == ["s1:0", "s1:1", "s1:2"]
    assert parts[0]["body"] == "three files"
    assert [p["attachments"][0]["filename"] for p in parts] == [
        "u1.png",
        "u2.png",
        "u3.png",
    ]

    again = await chats.send(
        chats.alice, room_id, "s1", "three files", uploadIds=["u1", "u2", "u3"]
    )
    assert [p["messageId"] for p in again.json()["messages"]] == [
        p["messageId"] for p in parts
    ]
    rows = await chats.message_rows(room_id)
    assert len(rows) == 3
    groups = {row.content["com.switch.attachment_group"]["id"] for row in rows}
    assert len(groups) == 1


async def test_an_observer_that_raises_does_not_fail_the_send(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The post is committed before the observer hears of it, so a failure
    there must not answer the send with an error: the retry would be told
    nothing was sent. Counted instead."""

    class _Broken:
        def observe(self, message: ParticipantMessage) -> None:
            raise RuntimeError("observer bug")

    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    registry = MetricsRegistry()
    install(registry)
    monkeypatch.setattr(chats.service, "_message_observer", _Broken())
    try:
        sent = await chats.send(chats.alice, room_id, "s1", "still sent")
        failures = next(
            p
            for p in registry.collect()
            if p.name == "switch.messages.observer_failures"
        )
    finally:
        uninstall()

    assert sent.status_code == 200, sent.text
    assert [m.body for m in await chats.message_rows(room_id)] == ["still sent"]
    assert failures.numbers[0].value == 1.0


async def test_a_chat_is_reported_as_a_console_chat_when_made(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(chats.room_service, "_telemetry", telemetry)
    agent = await chats.agent("helper", owner=chats.alice)

    await chats.new_chat(chats.alice, agent, "c1")

    [created] = sink.events("room_created")
    assert created["console_chat"] is True


async def test_one_request_id_from_two_users_is_two_sends(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    from_alice = await chats.send(chats.alice, room_id, "same", "from alice")
    from_bob = await chats.send(chats.bob, room_id, "same", "from bob")
    assert from_alice.status_code == 200 and from_bob.status_code == 200
    assert [m.body for m in await chats.message_rows(room_id)] == [
        "from alice",
        "from bob",
    ]


async def test_reusing_a_request_id_for_another_room_is_refused(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    first = await chats.new_chat(chats.alice, agent, "c1")
    second = await chats.new_chat(chats.alice, agent, "c2")
    assert (await chats.send(chats.alice, first, "s1", "hi")).status_code == 200

    reused = await chats.send(chats.alice, second, "s1", "hi")
    assert reused.status_code == 409
    assert _code(reused) == "REQUEST_REUSED"
    assert await chats.message_rows(second) == []


async def test_concurrent_duplicate_sends_post_once(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    results = await asyncio.gather(
        *(chats.send(chats.alice, room_id, "s1", "only once") for _ in range(4))
    )
    assert {r.status_code for r in results} == {200}
    assert len({r.json()["messages"][0]["messageId"] for r in results}) == 1
    assert len(await chats.message_rows(room_id)) == 1


async def test_a_reply_goes_into_the_thread_of_its_root(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    root = (await chats.send(chats.alice, room_id, "s1", "root")).json()["messages"][0]

    reply = await chats.send(
        chats.alice, room_id, "s2", "reply", threadRootId=root["messageId"]
    )
    assert reply.json()["messages"][0]["threadRootId"] == root["messageId"]
    nested = await chats.send(
        chats.alice,
        room_id,
        "s3",
        "reply to reply",
        threadRootId=reply.json()["messages"][0]["messageId"],
    )
    assert nested.json()["messages"][0]["threadRootId"] == root["messageId"]
    [row] = [r for r in await chats.message_rows(room_id) if r.body == "reply to reply"]
    assert row.content["m.relates_to"] == {
        "rel_type": "m.thread",
        "event_id": root["messageId"],
    }

    unknown = await chats.send(chats.alice, room_id, "s4", "x", threadRootId="sw_nope")
    assert unknown.status_code == 422


async def test_mentioning_an_agent_prefixes_its_name_once(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    plain = await chats.send(
        chats.alice, room_id, "s1", "do it", mentionAgentId=agent.id
    )
    assert plain.json()["messages"][0]["body"] == "@helper do it"
    tagged = await chats.send(
        chats.alice, room_id, "s2", "ask @helper now", mentionAgentId=agent.id
    )
    assert tagged.json()["messages"][0]["body"] == "ask @helper now"


async def test_uploads_are_idempotent_and_media_is_scoped_to_the_room(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    other_room = await chats.new_chat(chats.alice, agent, "c2")

    staged = await chats.upload(chats.alice, room_id, "u1", b"bytes", "a.png")
    again = await chats.upload(chats.alice, room_id, "u1", b"bytes", "a.png")
    assert staged.json() == again.json()
    conflict = await chats.upload(chats.alice, room_id, "u1", b"other", "a.png")
    assert conflict.status_code == 409
    too_big = await chats.upload(chats.alice, room_id, "u2", b"x" * 2048, "b.png")
    assert too_big.status_code == 422

    uri = staged.json()["uri"]
    unsent = await chats.client.get(
        f"/chats/{room_id}/media",
        params={"uri": uri},
        headers=chats.as_user(chats.alice),
    )
    assert unsent.status_code == 404

    wrong_room = await chats.send(chats.alice, other_room, "s0", "", uploadIds=["u1"])
    assert wrong_room.status_code == 422
    sent = await chats.send(chats.alice, room_id, "s1", "", uploadIds=["u1"])
    [part] = sent.json()["messages"]
    assert part["attachments"] == [
        {
            "uri": uri,
            "filename": "a.png",
            "mimetype": "image/png",
            "size": 5,
            "msgtype": "m.image",
        }
    ]

    media = await chats.client.get(
        f"/chats/{room_id}/media",
        params={"uri": uri},
        headers=chats.as_user(chats.alice),
    )
    assert media.status_code == 200
    assert media.content == b"bytes"
    assert media.headers["content-type"] == "image/png"
    elsewhere = await chats.client.get(
        f"/chats/{other_room}/media",
        params={"uri": uri},
        headers=chats.as_user(chats.alice),
    )
    assert elsewhere.status_code == 404
    stranger = await chats.client.get(
        f"/chats/{room_id}/media", params={"uri": uri}, headers=chats.as_user(chats.bob)
    )
    assert stranger.status_code == 404


async def test_an_upload_at_the_size_limit_is_staged_and_one_byte_more_is_not(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    at_limit = await chats.upload(chats.alice, room_id, "u1", b"x" * 1024, "a.bin")
    over = await chats.upload(chats.alice, room_id, "u2", b"x" * 1025, "b.bin")

    assert at_limit.status_code == 200
    assert at_limit.json()["size"] == 1024
    assert over.status_code == 422
    assert _code(over) == "ATTACHMENT_REFUSED"
    assert "'b.bin' is over the 1024-byte limit" in over.text


async def test_an_upload_and_a_download_are_security_events_of_the_person(
    chats: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    staged = await chats.upload(chats.alice, room_id, "u1", b"bytes", "secret.png")
    uri = staged.json()["uri"]
    await chats.send(chats.alice, room_id, "s1", "", uploadIds=["u1"])
    media = await chats.client.get(
        f"/chats/{room_id}/media",
        params={"uri": uri},
        headers=chats.as_user(chats.alice),
    )
    assert media.status_code == 200

    events = [
        structured_fields(record)
        for record in caplog.records
        if record.name == SECURITY_LOGGER_NAME
        and structured_fields(record)["switch"]["event"].startswith(
            "security.attachment."
        )
    ]
    assert [e["switch"]["event"] for e in events] == [
        "security.attachment.uploaded",
        "security.attachment.downloaded",
    ]
    for event in events:
        assert event["switch"]["actor_user_id"] == chats.alice.id
        assert event["switch"]["room_id"] == room_id
        assert event["switch"]["agent_id"] is None
        assert event["security_details"] == {"media_uri": uri, "size": 5}


async def test_a_send_of_more_files_than_a_post_takes_is_refused(
    chats: _Harness,
) -> None:
    chats.service._router.media_limits = MediaLimits(
        files_per_post=1,
        bytes_per_post=10_000,
        sender_bytes_burst=10_000,
        sender_bytes_per_second=1.0,
        workspace_quota_bytes=10_000,
        clock=time.monotonic,
    )
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    for upload_id in ("u1", "u2"):
        staged = await chats.upload(chats.alice, room_id, upload_id, b"x", "a.png")
        assert staged.status_code == 200

    refused = await chats.send(chats.alice, room_id, "s1", "", uploadIds=["u1", "u2"])

    assert refused.status_code == 422
    assert _code(refused) == "ATTACHMENT_REFUSED"
    assert "at most 1 in one post" in refused.text


async def test_staging_a_file_past_the_workspace_quota_is_refused(
    chats: _Harness,
) -> None:
    chats.service._router.media_limits = MediaLimits(
        files_per_post=10,
        bytes_per_post=10_000,
        sender_bytes_burst=10_000,
        sender_bytes_per_second=1.0,
        workspace_quota_bytes=1_000,
        clock=time.monotonic,
    )
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (
        await chats.upload(chats.alice, room_id, "u1", b"x" * 900, "a.png")
    ).status_code == 200

    refused = await chats.upload(chats.alice, room_id, "u2", b"x" * 200, "b.png")

    assert refused.status_code == 422
    assert _code(refused) == "MEDIA_QUOTA_FULL"
    assert "WORKSPACE_MEDIA_QUOTA_BYTES" in refused.text


@pytest.mark.parametrize(
    ("name", "content_type", "data", "disposition"),
    [
        (
            "report.html",
            "text/html",
            b"<html><script>alert(document.cookie)</script></html>",
            "attachment",
        ),
        (
            "logo.svg",
            "image/svg+xml",
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
            "attachment",
        ),
        ("shot.png", "image/png", b"\x89PNG\r\n\x1a\n", "inline"),
    ],
)
async def test_chat_files_are_served_so_they_cannot_run_as_switch_web(
    chats: _Harness, name: str, content_type: str, data: bytes, disposition: str
) -> None:
    """A file in a chat is on Switch's own origin. HTML and SVG are downloads,
    never rendered inline; only safe images show inline. Every file gets
    `nosniff` and a CSP with no script or origin. The bytes and declared type
    are unchanged, because Console reads both."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    staged = await chats.client.post(
        f"/chats/{room_id}/attachments",
        data={"uploadId": "u1"},
        files={"file": (name, data, content_type)},
        headers=chats.as_user(chats.alice),
    )
    assert staged.status_code == 200, staged.text
    uri = staged.json()["uri"]
    assert (
        await chats.send(chats.alice, room_id, "s1", "", uploadIds=["u1"])
    ).status_code == 200

    media = await chats.client.get(
        f"/chats/{room_id}/media",
        params={"uri": uri},
        headers=chats.as_user(chats.alice),
    )
    assert media.status_code == 200
    assert media.content == data
    assert media.headers["content-type"].startswith(content_type)
    assert media.headers["content-disposition"].startswith(
        f'{disposition}; filename="{name}";'
    )
    assert media.headers["x-content-type-options"] == "nosniff"
    assert media.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert media.headers["cache-control"] == "private, no-store"


async def test_a_member_removed_after_a_failed_send_cannot_retry_it(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    async def fail(self: MessageStore, *args: Any, **kwargs: Any) -> Message:
        raise RuntimeError("database went away")

    with monkeypatch.context() as patch:
        patch.setattr(MessageStore, "create", fail)
        with pytest.raises(RuntimeError):
            await chats.send(chats.bob, room_id, "s1", "hi")

    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.bob.id}", headers=chats.as_user(chats.alice)
    )
    assert removed.status_code == 204
    retried = await chats.send(chats.bob, room_id, "s1", "hi")
    assert retried.status_code == 404
    assert await chats.message_rows(room_id) == []


# ── Hiding and archiving ─────────────────────────────────────────────────────


async def test_a_hidden_chat_returns_when_something_new_is_said(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    assert (await chats.send(chats.alice, room_id, "s1", "before")).status_code == 200

    hidden = await chats.client.put(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.alice)
    )
    assert hidden.status_code == 204
    listed = await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    assert listed.json()["chats"] == []
    still_bobs = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert len(still_bobs.json()["chats"]) == 1

    assert (await chats.send(chats.bob, room_id, "s2", "news")).status_code == 200
    back = await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    [chat] = back.json()["chats"]
    assert chat["lastMessage"]["preview"] == "news"
    assert chat["lastMessage"]["senderName"] == "bob"

    await chats.client.put(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.alice)
    )
    shown = await chats.client.delete(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.alice)
    )
    assert shown.status_code == 204
    again = await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    assert len(again.json()["chats"]) == 1


async def test_only_a_manager_archives_a_chat(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    refused = await chats.client.post(
        f"/chats/{room_id}/archive", headers=chats.as_user(chats.bob)
    )
    assert refused.status_code == 403
    assert _code(refused) == "NOT_A_MANAGER"

    archived = await chats.client.post(
        f"/chats/{room_id}/archive", headers=chats.as_user(chats.alice)
    )
    assert archived.status_code == 204
    listed = await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    assert listed.json()["chats"] == []


async def _archived(chats: _Harness, user: User) -> dict[str, dict[str, Any]]:
    response = await chats.client.get("/chats/archived", headers=chats.as_user(user))
    assert response.status_code == 200, response.text
    return {chat["roomId"]: chat for chat in response.json()["chats"]}


async def _archive(chats: _Harness, user: User, room_id: str) -> None:
    response = await chats.client.post(
        f"/chats/{room_id}/archive", headers=chats.as_user(user)
    )
    assert response.status_code == 204, response.text


async def test_archived_chats_are_listed_only_to_their_members(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    shared = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, shared, chats.bob)).status_code == 200
    assert (await chats.send(chats.alice, shared, "s1", "kept")).status_code == 200
    bobs_agent = await chats.agent("bobs", owner=chats.bob)
    private = await chats.new_chat(chats.bob, bobs_agent, "c2")
    others = await _room(chats, [agent], owner=chats.alice, archived=True)
    await _archive(chats, chats.alice, shared)
    await _archive(chats, chats.bob, private)

    assert shared not in await _listed(chats, chats.alice)
    assert set(await _archived(chats, chats.alice)) == {shared}
    assert set(await _archived(chats, chats.bob)) == {shared, private}
    assert others not in await _archived(chats, chats.admin)
    assert await _archived(chats, chats.carol) == {}

    page = await chats.client.get(
        f"/chats/{shared}/messages", headers=chats.as_user(chats.bob)
    )
    assert page.status_code == 200
    assert [m["body"] for m in page.json()["messages"]][-1] == "kept"
    assert await _reads(chats, chats.alice, private) == 404


async def test_only_a_manager_unarchives_a_chat(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    await _archive(chats, chats.alice, room_id)

    refused = await chats.client.post(
        f"/chats/{room_id}/unarchive", headers=chats.as_user(chats.bob)
    )
    assert refused.status_code == 403
    assert _code(refused) == "NOT_A_MANAGER"

    restored = await chats.client.post(
        f"/chats/{room_id}/unarchive", headers=chats.as_user(chats.alice)
    )
    assert restored.status_code == 204
    assert room_id in await _listed(chats, chats.bob)
    assert await _archived(chats, chats.bob) == {}


async def test_a_managers_message_unarchives_the_chat_once(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    await _archive(chats, chats.alice, room_id)

    sent = await chats.send(chats.alice, room_id, "s1", "back again")
    assert sent.status_code == 200, sent.text
    retried = await chats.send(chats.alice, room_id, "s1", "back again")
    assert retried.status_code == 200
    assert retried.json() == sent.json()

    assert room_id in await _listed(chats, chats.alice)
    assert await _archived(chats, chats.alice) == {}
    assert [m.content["body"] for m in await chats.message_rows(room_id)] == [
        "back again"
    ]


async def test_a_member_who_cannot_unarchive_cannot_send_to_an_archived_chat(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    await _archive(chats, chats.alice, room_id)

    refused = await chats.send(chats.bob, room_id, "s1", "hello?")
    assert refused.status_code == 403
    assert _code(refused) == "NOT_A_MANAGER"
    assert await chats.message_rows(room_id) == []
    assert room_id in await _archived(chats, chats.bob)


async def test_a_chat_is_not_brought_back_past_the_workspace_room_quota(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    await _archive(chats, chats.alice, room_id)
    await chats.new_chat(chats.alice, agent, "c2")
    chats.room_service.use_quotas(replace(UNLIMITED, rooms_per_workspace=1))

    refused = await chats.client.post(
        f"/chats/{room_id}/unarchive", headers=chats.as_user(chats.alice)
    )
    assert refused.status_code == 422
    assert _code(refused) == "CHAT_NOT_UNARCHIVED"
    assert "QUOTA_ROOMS_PER_WORKSPACE=1" in refused.json()["detail"]["message"]

    # Writing in it is how a manager brings it back, and is refused the same
    # way, before the message is stored.
    sent = await chats.send(chats.alice, room_id, "s1", "back again")
    assert sent.status_code == 422
    assert _code(sent) == "CHAT_NOT_UNARCHIVED"
    assert "QUOTA_ROOMS_PER_WORKSPACE=1" in sent.json()["detail"]["message"]
    assert await chats.message_rows(room_id) == []
    assert room_id in await _archived(chats, chats.alice)


# ── Live updates ─────────────────────────────────────────────────────────────


class _Events:
    """Reads one stream's frames as `(event, data)` pairs, skipping pings."""

    def __init__(self, stream: AsyncIterator[bytes]) -> None:
        self.stream = stream

    async def next(self, timeout: float = 3.0) -> tuple[str, Any]:
        while True:
            frame = (await asyncio.wait_for(anext(self.stream), timeout)).decode()
            if frame.startswith(":"):
                continue
            event_line, data_line = frame.strip().split("\n")
            return event_line.removeprefix("event: "), json.loads(
                data_line.removeprefix("data: ")
            )

    async def until(self, event: str) -> Any:
        while True:
            name, data = await self.next()
            if name == event:
                return data


async def _always_current() -> bool:
    return True


def _session_of(chats: _Harness, user: User) -> Callable[[], Awaitable[bool]]:
    """The check a route hands its stream: the session the stream was opened
    with, against the account as it is now."""
    session_version = user.session_version

    async def current() -> bool:
        # No identity session, so no connection is consulted.
        return await session_is_current(
            None,  # type: ignore[arg-type]
            chats.factory,
            UserStore(),
            user.id,
            session_version,
            "stream-session",
            None,
        )

    return current


async def _end_sessions(chats: _Harness, user: User) -> None:
    async with chats.factory() as session:
        await UserStore().end_sessions(session, user.id)
        await session.commit()


async def test_the_stream_ends_at_its_next_re_read_once_the_sessions_are_ended(
    chats: _Harness,
) -> None:
    events = _Events(
        chat_events(
            chats.service,
            TENANT,
            chats.alice,
            {},
            room_kind=None,
            ping_seconds=60.0,
            recheck_seconds=0.05,
            reread_seconds=0.05,
            session_current=_session_of(chats, chats.alice),
        )
    )
    assert (await events.next())[0] == "ready"

    await _end_sessions(chats, chats.alice)

    with pytest.raises(StopAsyncIteration):
        await events.next()


async def test_the_activity_stream_ends_once_the_sessions_are_ended(
    chats: _Harness,
) -> None:
    events = _Events(
        chat_activity_events(
            chats.service,
            TENANT,
            chats.alice,
            room_kind=None,
            ping_seconds=60.0,
            recheck_seconds=0.05,
            reread_seconds=0.05,
            queue_max=64,
            session_current=_session_of(chats, chats.alice),
        )
    )
    assert (await events.next())[0] == "ready"

    await _end_sessions(chats, chats.alice)

    with pytest.raises(StopAsyncIteration):
        await events.next()


def _stream(
    chats: _Harness, user: User, after: dict[str, int], recheck: float
) -> _Events:
    return _Events(
        chat_events(
            chats.service,
            "00000000-0000-0000-0000-000000000000",
            user,
            after,
            room_kind=None,
            ping_seconds=60.0,
            recheck_seconds=recheck,
            reread_seconds=recheck,
            session_current=_always_current,
        )
    )


async def test_the_stream_catches_up_then_says_ready_then_pushes(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    first = (await chats.send(chats.alice, room_id, "s1", "one")).json()["messages"][0]
    assert (await chats.send(chats.alice, room_id, "s2", "two")).status_code == 200

    second = await _read_back(chats, room_id, "two")

    events = _stream(chats, chats.alice, {room_id: first["seq"]}, recheck=60.0)
    assert await events.next() == ("message", second)
    assert (await events.next())[0] == "ready"

    assert (await chats.send(chats.alice, room_id, "s3", "three")).status_code == 200
    await chats.listener.ring(room_id)
    name, data = await events.next()
    assert name == "message" and data["body"] == "three"
    await events.stream.aclose()  # type: ignore[attr-defined]
    assert all(not wakers for wakers in chats.listener.wakers.values())


async def _read_back(chats: _Harness, room_id: str, body: str) -> dict[str, Any]:
    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    [message] = [m for m in page.json()["messages"] if m["body"] == body]
    return message  # type: ignore[no-any-return]


async def test_the_stream_announces_new_chats_and_removals(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    events = _stream(chats, chats.bob, {"gone-room": 3}, recheck=60.0)
    assert await events.next() == (
        "chat.removed",
        {"roomId": "gone-room", "reason": "access"},
    )
    assert (await events.next())[0] == "ready"

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id

    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.bob.id}", headers=chats.as_user(chats.alice)
    )
    assert removed.status_code == 204
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )

    # Nothing more about the room reaches someone no longer in it.
    assert (await chats.send(chats.alice, room_id, "s1", "secret")).status_code == 200
    await chats.listener.ring(room_id)
    with pytest.raises(TimeoutError):
        await events.next(timeout=0.3)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_stream_ends_when_the_tenant_role_is_gone(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    async with chats.factory() as session:
        await session.execute(
            delete(TenantMember).where(TenantMember.user_id == chats.bob.id)
        )
        await session.commit()
    await chats.listener.ring(room_id)
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )
    with pytest.raises(StopAsyncIteration):
        await anext(events.stream)


async def test_an_invited_member_keeps_a_chat_that_loses_its_last_agent(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.bob)
    room_id = await _room(chats, [agent], owner=chats.alice, bridge="slack")
    assert room_id not in await _listed(chats, chats.bob)
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=0.2)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )
    assert await _reads(chats, chats.bob, room_id) == 200
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_unlisted_room_still_delivers_messages_to_invited_member(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _room(chats, [agent], owner=chats.alice, bridge="slack")
    assert (await chats.invite(chats.alice, room_id, chats.alice)).status_code == 200
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )

    assert (
        await chats.send(chats.alice, room_id, "s1", "hello after unlisted")
    ).status_code == 200
    await chats.listener.ring(room_id)
    name, data = await events.next()
    assert name == "message" and data["body"] == "hello after unlisted"
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_unlisted_then_revoked_room_emits_access_removal(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _room(chats, [agent], owner=chats.alice, bridge="slack")
    assert (await chats.invite(chats.alice, room_id, chats.alice)).status_code == 200
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )

    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.bob.id}", headers=chats.as_user(chats.alice)
    )
    assert removed.status_code == 204
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )

    assert (await chats.send(chats.alice, room_id, "s1", "secret")).status_code == 200
    await chats.listener.ring(room_id)
    with pytest.raises(TimeoutError):
        await events.next(timeout=0.3)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_an_unlisted_chat_is_announced_again_when_an_agent_returns(
    chats: _Harness,
) -> None:
    # A bridge that is not running here: nothing to add the agent to.
    chats.room_service._collab_lifecycle = SimpleNamespace(get=lambda _id: None)  # type: ignore[assignment]
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _room(chats, [agent], owner=chats.alice, bridge="slack")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )

    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    assert room_id in await _listed(chats, chats.bob)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_periodic_recheck_announces_a_chat_that_regains_an_agent(
    chats: _Harness,
) -> None:
    # A bridge that is not running here: nothing to add the agent to.
    chats.room_service._collab_lifecycle = SimpleNamespace(get=lambda _id: None)  # type: ignore[assignment]
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _room(chats, [agent], owner=chats.alice, bridge="slack")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    async with chats.factory() as session:
        await session.execute(
            delete(room_agents).where(room_agents.c.room_id == room_id)
        )
        await session.commit()

    events = _stream(chats, chats.bob, {room_id: 0}, recheck=0.2)
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )
    assert (await events.next())[0] == "ready"

    # Written straight to the table: no hook runs and no signal is sent, as
    # when another process's signal is missed.
    async with chats.factory() as session:
        await session.execute(
            room_agents.insert().values(room_id=room_id, agent_id=agent.id)
        )
        await session.commit()
    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_an_owner_only_member_loses_access_with_the_last_agent(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.bob)
    room_id = await _left_chat(chats, chats.bob)
    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    assert room_id in await _listed(chats, chats.bob)

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )
    assert await _reads(chats, chats.bob, room_id) == 403
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_archiving_a_chat_unlists_it_until_a_message_restores_it(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=0.2)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    archived = await chats.client.post(
        f"/chats/{room_id}/archive", headers=chats.as_user(chats.alice)
    )
    assert archived.status_code == 204
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "unlisted"},
    )

    assert (await chats.send(chats.alice, room_id, "s1", "back")).status_code == 200
    seen = {(await events.next())[0], (await events.next())[0]}
    assert seen == {"chat", "message"}
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_periodic_recheck_recovers_a_missed_notification(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    events = _stream(chats, chats.alice, {room_id: 0}, recheck=0.2)
    assert (await events.next())[0] == "ready"

    # Written without ringing the listener: the notification never arrives.
    assert (
        await chats.send(chats.alice, room_id, "s1", "unannounced")
    ).status_code == 200
    name, data = await events.next()
    assert name == "message" and data["body"] == "unannounced"
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_a_changed_agent_resends_the_chats_it_is_in(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _stream(chats, chats.bob, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    async with chats.factory() as session:
        await AgentStore().update(
            session,
            agent.id,
            icon_url="https://example.com/new.png",
            display_name="Helper",
        )
        await session.commit()
    await chats.service.agent_changed(TENANT, agent.id)

    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    assert summary["agents"][0]["iconUrl"] == "https://example.com/new.png"
    assert summary["agents"][0]["displayName"] == "Helper"
    await events.stream.aclose()  # type: ignore[attr-defined]


def _stream_on(process: _Process, user: User) -> _Events:
    """A stream held by `process` that re-reads on its own only after an hour,
    so whatever it says before then, something woke it to say."""
    return _Events(
        chat_events(
            process.service,
            TENANT,
            user,
            {},
            room_kind=None,
            ping_seconds=60.0,
            recheck_seconds=3600.0,
            reread_seconds=3600.0,
            session_current=_always_current,
        )
    )


async def _eventually(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(10.0):
        while not check():
            await asyncio.sleep(0.02)


async def _join_unannounced(chats: _Harness, user: User, room_id: str) -> None:
    """Put the user in the room without waking any stream or sending any
    signal, as a change whose signal was lost."""
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
    await chats.service._join(
        TENANT, room, await chats.service.member_actor(TENANT, user)
    )


async def test_a_change_through_another_process_reaches_the_stream_at_once(
    chats: _Harness, two_processes: tuple[_Process, _Process]
) -> None:
    """Bob's Console streams from one process while Alice invites him through
    the other: his stream announces the chat at once, not at its re-read."""
    _, there = two_processes
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    events = _stream_on(there, chats.bob)
    assert (await events.next())[0] == "ready"

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_every_stream_re_reads_when_its_signal_connection_comes_back(
    chats: _Harness, two_processes: tuple[_Process, _Process]
) -> None:
    """A signal sent while a process's signal connection is down never reaches
    it, so once the connection is back every stream it holds re-reads."""
    _, there = two_processes
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    events = _stream_on(there, chats.bob)
    assert (await events.next())[0] == "ready"

    await there.bus.stop()
    await _join_unannounced(chats, chats.bob, room_id)
    await there.bus.start()

    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_a_change_concerning_more_people_than_one_signal_holds_reaches_them_all(
    two_processes: tuple[_Process, _Process],
) -> None:
    """The people a change concerns are split over as many signals as it takes
    to stay under the `NOTIFY` limit, and each one's streams are woken."""
    here, there = two_processes
    user_ids = [str(uuid.uuid4()) for _ in range(500)]
    woken: list[str] = []
    for user_id in user_ids:
        there.service.watch_memberships(
            TENANT, user_id, lambda _rooms, user_id=user_id: woken.append(user_id)
        )

    here.signals.memberships_changed(TENANT, user_ids, [])

    await _eventually(lambda: len(woken) == len(user_ids))
    assert sorted(woken) == sorted(user_ids)


async def test_a_change_naming_more_rooms_than_one_signal_holds_reaches_them_all(
    two_processes: tuple[_Process, _Process],
) -> None:
    """An agent in hundreds of rooms changes every one of them at once: the
    room ids are split over signals too, and every room reaches the stream."""
    here, there = two_processes
    user_id = str(uuid.uuid4())
    room_ids = [str(uuid.uuid4()) for _ in range(500)]
    woken: list[str] = []
    there.service.watch_memberships(
        TENANT, user_id, lambda rooms: woken.extend(rooms or [])
    )

    here.signals.memberships_changed(TENANT, [user_id], room_ids)

    await _eventually(lambda: len(woken) == len(room_ids))
    assert sorted(woken) == sorted(room_ids)


# ── Agent owners ─────────────────────────────────────────────────────────────

TENANT = "00000000-0000-0000-0000-000000000000"


async def _room(
    chats: _Harness,
    agents: list[Agent],
    *,
    name: str = "room",
    owner: User | None = None,
    bridge: str | None = None,
    channel_type: str = "channel_public",
    archived: bool = False,
) -> str:
    """A room someone else set up, holding `agents`, with no member clients."""
    async with chats.factory() as session:
        bridge_id: str | None = None
        if bridge is not None:
            bridge_client = Client(
                transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:switch.test",
                display_name="bridge",
                type="bridge",
            )
            session.add(bridge_client)
            await session.flush()
            row = CollaborationBridge(
                type=bridge,
                display_name="Acme",
                client_id=bridge_client.id,
                status="active",
            )
            session.add(row)
            await session.flush()
            bridge_id = row.id
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name=f"Acme: {name}" if bridge is not None else name,
            description="",
            owner_id=(owner or chats.bob).id,
            read_visibility="private",
            write_visibility="private",
            bridge_id=bridge_id,
            external_channel_id=f"C{uuid.uuid4().hex[:6]}" if bridge else None,
            channel_type=channel_type,
            archived_at=datetime.now(UTC) if archived else None,
        )
        session.add(room)
        await session.flush()
        for agent in agents:
            await session.execute(
                room_agents.insert().values(room_id=room.id, agent_id=agent.id)
            )
        await session.commit()
        return room.id


async def _listed(chats: _Harness, user: User) -> dict[str, dict[str, Any]]:
    response = await chats.client.get("/chats", headers=chats.as_user(user))
    assert response.status_code == 200, response.text
    return {chat["roomId"]: chat for chat in response.json()["chats"]}


async def _reads(chats: _Harness, user: User, room_id: str) -> int:
    response = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(user)
    )
    return response.status_code


async def _left_chat(chats: _Harness, user: User) -> str:
    """A chat `user` started with someone else's agent, then left."""
    guest = await chats.agent(f"guest-{uuid.uuid4().hex[:8]}", owner=chats.admin)
    room_id = await chats.new_chat(user, guest, uuid.uuid4().hex)
    left = await chats.client.delete(
        f"/chats/{room_id}/members/{user.id}", headers=chats.as_user(user)
    )
    assert left.status_code == 204, left.text
    return room_id


async def _grants(chats: _Harness) -> int:
    async with chats.factory() as session:
        return int(
            await session.scalar(select(func.count()).select_from(ChatOwnerGrant)) or 0
        )


async def test_an_agent_owner_is_not_joined_to_bridged_rooms_holding_their_agent(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    channel = await _room(chats, [agent], name="general", bridge="slack")
    dm = await _room(chats, [agent], name="dm", bridge="discord", channel_type="direct")

    assert await _reads(chats, chats.alice, channel) == 403
    assert await _reads(chats, chats.alice, dm) == 403
    assert await _listed(chats, chats.alice) == {}
    await chats.room_service.room_agents_changed(TENANT, [channel])
    assert await _listed(chats, chats.alice) == {}
    assert await _grants(chats) == 0


async def _grant_as_before(chats: _Harness, user: User, room_id: str) -> None:
    """An owner membership made by the earlier, wider rule."""
    client = await chats.service.member_actor(TENANT, user)
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        session.add(ChatOwnerGrant(tenant_id=TENANT, user_id=user.id, room_id=room_id))
        await session.commit()
    await chats.service._join(TENANT, room, client)


async def _in_room(chats: _Harness, user: User, room_id: str) -> bool:
    async with chats.factory() as session:
        client = await chats.service.member_client(session, user.id)
        assert client is not None
        return await chats.service._is_in_room(session, client.id, room_id)


async def test_an_owner_grant_on_a_bridged_room_is_taken_back(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    channel = await _room(chats, [agent], name="general", bridge="slack")
    await _grant_as_before(chats, chats.alice, channel)
    assert await _in_room(chats, chats.alice, channel)

    assert await _listed(chats, chats.alice) == {}
    assert not await _in_room(chats, chats.alice, channel)
    assert await _reads(chats, chats.alice, channel) == 403
    assert await _grants(chats) == 0


async def test_an_agent_owner_is_not_joined_to_someone_elses_chat(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.bob, agent, "c1")

    assert room_id not in await _listed(chats, chats.alice)
    assert await _reads(chats, chats.alice, room_id) == 403
    assert await _grants(chats) == 0

    assert (await chats.invite(chats.bob, room_id, chats.alice)).status_code == 200
    assert room_id in await _listed(chats, chats.alice)
    left = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.alice.id}",
        headers=chats.as_user(chats.alice),
    )
    assert left.status_code == 204


async def test_an_agent_owner_rejoins_a_chat_they_started_when_their_agent_arrives(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)
    assert await _reads(chats, chats.alice, room_id) == 403

    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    listed = await _listed(chats, chats.alice)
    assert set(listed) == {room_id}
    assert listed[room_id]["ownsAgent"] is True
    assert await _reads(chats, chats.alice, room_id) == 200
    assert await _grants(chats) == 1


async def test_owning_an_agent_in_an_archived_room_grants_nothing(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _room(chats, [agent], archived=True)

    assert await _listed(chats, chats.alice) == {}
    assert await _reads(chats, chats.alice, room_id) == 403


async def test_owner_membership_is_granted_once(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)
    async with chats.factory() as session:
        await session.execute(
            room_agents.insert().values(room_id=room_id, agent_id=agent.id)
        )
        await session.commit()

    for _ in range(3):
        assert set(await _listed(chats, chats.alice)) == {room_id}
    assert await _reads(chats, chats.alice, room_id) == 200

    async with chats.factory() as session:
        client = await chats.service.member_client(session, chats.alice.id)
        assert client is not None
        memberships = await session.scalar(
            select(func.count())
            .select_from(ClientRoom)
            .where(ClientRoom.client_id == client.id)
        )
        membership_rows = (
            await session.scalars(
                select(Message.content).where(
                    Message.room_id == room_id,
                    Message.sender_client_id == client.id,
                    Message.event_type == "m.room.member",
                )
            )
        ).all()
        # Departures are membership rows too; only arrivals are counted here.
        arrivals = sum(
            1
            for content in membership_rows
            if (content or {}).get("membership") != "leave"
        )
    # One arrival from starting the chat, one from the owner rejoin.
    assert (memberships, arrivals, await _grants(chats)) == (1, 2, 1)


async def test_a_room_that_gains_the_owners_agent_is_announced_at_once(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)

    events = _stream(chats, chats.alice, {}, recheck=60.0)
    assert (await events.next())[0] == "ready"

    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    assert await _reads(chats, chats.alice, room_id) == 200

    await chats.room_service.remove_agents_from_room(room_id, [agent.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )
    assert await _reads(chats, chats.alice, room_id) == 403
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_periodic_recheck_finds_a_chat_the_agent_joined_elsewhere(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)

    events = _stream(chats, chats.alice, {}, recheck=0.2)
    assert (await events.next())[0] == "ready"

    # Written straight to the table: no hook runs and no signal is sent, as
    # when another process's signal is missed.
    async with chats.factory() as session:
        await session.execute(
            room_agents.insert().values(room_id=room_id, agent_id=agent.id)
        )
        await session.commit()
    name, summary = await events.next()
    assert name == "chat" and summary["roomId"] == room_id
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_an_agent_owner_cannot_leave_or_be_removed(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await _listed(chats, chats.alice))[room_id]["ownsAgent"] is True

    # Someone who may manage the chat besides its owner: the operator.
    async with chats.factory() as session:
        await session.execute(
            update(User).where(User.id == chats.admin.id).values(role="admin")
        )
        await session.commit()
    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.alice.id}",
        headers=chats.as_user(chats.admin),
    )
    assert removed.status_code == 409
    assert _code(removed) == "AGENT_OWNER"
    left = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.alice.id}",
        headers=chats.as_user(chats.alice),
    )
    assert left.status_code == 409
    assert _code(left) == "AGENT_OWNER"
    assert "remove it from your list" in left.json()["detail"]["message"]

    hidden = await chats.client.put(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.alice)
    )
    assert hidden.status_code == 204
    assert room_id not in await _listed(chats, chats.alice)
    assert await _reads(chats, chats.alice, room_id) == 200


async def test_losing_the_last_owned_agent_ends_the_owners_access(
    chats: _Harness,
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)
    await chats.room_service.add_agents_to_room(
        room_id, agent_ids=[helper.id, other.id]
    )
    assert room_id in await _listed(chats, chats.alice)

    events = _stream(chats, chats.alice, {}, recheck=60.0)
    assert (await events.next())[0] == "chat"
    assert (await events.next())[0] == "ready"

    # One of two owned agents gone: still a member, and nothing is announced.
    await chats.room_service.remove_agents_from_room(room_id, [helper.id])
    assert await _reads(chats, chats.alice, room_id) == 200

    await chats.room_service.remove_agents_from_room(room_id, [other.id])
    assert await events.next() == (
        "chat.removed",
        {"roomId": room_id, "reason": "access"},
    )
    assert await _reads(chats, chats.alice, room_id) == 403
    assert await _listed(chats, chats.alice) == {}
    assert await _grants(chats) == 0
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_handing_an_agent_to_someone_else_ends_the_owners_access(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)
    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    assert room_id in await _listed(chats, chats.alice)

    async with chats.factory() as session:
        row = await session.get(Agent, agent.id)
        assert row is not None
        row.owner_id = chats.bob.id
        await session.commit()

    assert await _listed(chats, chats.alice) == {}
    assert await _reads(chats, chats.alice, room_id) == 403
    # Not a chat Bob started, so the new owner is not joined either.
    assert await _listed(chats, chats.bob) == {}
    assert await _reads(chats, chats.bob, room_id) == 403


async def test_a_deleted_agent_takes_its_owners_access_with_it(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _left_chat(chats, chats.alice)
    await chats.room_service.add_agents_to_room(room_id, agent_ids=[agent.id])
    assert room_id in await _listed(chats, chats.alice)

    async with chats.factory() as session:
        await AgentStore().delete(session, agent.id)
        await session.commit()
    await chats.room_service.room_agents_changed(TENANT, [room_id])

    assert await _reads(chats, chats.alice, room_id) == 403


async def test_an_owner_who_created_the_chat_keeps_it_when_the_agent_goes(
    chats: _Harness,
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.bob)
    room_id = await chats.new_chat(chats.alice, helper, "c1")
    await chats.room_service.add_agents_to_room(room_id, agent_ids=[other.id])
    await chats.room_service.remove_agents_from_room(room_id, [helper.id])

    assert await _reads(chats, chats.alice, room_id) == 200


# ── Turn activity and approval requests ──────────────────────────────────────


async def _step(
    chats: _Harness,
    agent: Agent,
    room_id: str,
    turn_id: str,
    item_id: str,
    rev: int,
    *,
    subagent: bool = False,
) -> None:
    async with chats.factory() as session:
        await session.merge(
            AgentSessionActivityItem(
                tenant_id="00000000-0000-0000-0000-000000000000",
                agent_id=agent.id,
                session_id="s1",
                turn_id=turn_id,
                item_id=item_id,
                kind="turn" if item_id == "turn" else "tool-activity",
                subagent=subagent,
                revision=rev,
                status="running" if item_id == "turn" else "in-progress",
                title=f"{item_id} r{rev}",
                text="",
                room_id=room_id,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def _request(
    chats: _Harness, agent: Agent, room_id: str, request_id: str, state: str
) -> None:
    async with chats.factory() as session:
        session.add(
            ApprovalRequest(
                tenant_id="00000000-0000-0000-0000-000000000000",
                agent_id=agent.id,
                session_id="s1",
                request_id=request_id,
                turn_id="t1",
                kind="approval",
                room_id=room_id,
                title="Run it?",
                options=[{"id": "y", "label": "Yes", "decision": "accept"}],
                questions=[],
                state=state,
                answer="y" if state == "answered" else None,
            )
        )
        await session.commit()


def _turn_change(agent: Agent, room_id: str, turn_id: str) -> Change:
    return Change(
        kind="activity",
        tenant_id="00000000-0000-0000-0000-000000000000",
        agent_id=agent.id,
        session_id="s1",
        key=turn_id,
        room_id=room_id,
        row=None,
    )


def _activity_stream(
    chats: _Harness,
    user: User,
    queue_max: int = 64,
    ping_seconds: float = 60.0,
    recheck_seconds: float = 60.0,
) -> _Events:
    return _Events(
        chat_activity_events(
            chats.service,
            "00000000-0000-0000-0000-000000000000",
            user,
            room_kind=None,
            ping_seconds=ping_seconds,
            recheck_seconds=recheck_seconds,
            reread_seconds=recheck_seconds,
            queue_max=queue_max,
            session_current=_always_current,
        )
    )


async def _silently_leave(chats: _Harness, user: User, room_id: str) -> None:
    """Take the user out of the room without telling any stream."""
    async with chats.factory() as session:
        client = await chats.service.member_client(session, user.id)
        assert client is not None
        await session.execute(
            delete(ClientRoom).where(
                ClientRoom.client_id == client.id, ClientRoom.room_id == room_id
            )
        )
        await session.commit()


async def test_room_activity_is_the_rooms_steps_and_requests_in_every_state(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    mine = await chats.new_chat(chats.alice, agent, "c1")
    other_agent = await chats.agent("other", owner=chats.bob)
    other = await chats.new_chat(chats.bob, other_agent, "c2")
    await _step(chats, agent, mine, "t1", "turn", 1)
    await _step(chats, agent, mine, "t1", "tool-1", 2, subagent=True)
    await _step(chats, other_agent, other, "t9", "turn", 1)
    await _request(chats, agent, mine, "r-open", "open")
    await _request(chats, agent, mine, "r-done", "answered")
    await _request(chats, other_agent, other, "r-other", "open")

    response = await chats.client.get(
        f"/chats/{mine}/activity", headers=chats.as_user(chats.alice)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [(i["turnId"], i["itemId"], i["revision"]) for i in body["items"]] == [
        ("t1", "turn", 1),
        ("t1", "tool-1", 2),
    ]
    child = next(i for i in body["items"] if i["itemId"] == "tool-1")
    assert child["kind"] == "tool-activity"
    assert child["subagent"] is True
    assert {(a["requestId"], a["state"]) for a in body["approvals"]} == {
        ("r-open", "open"),
        ("r-done", "answered"),
    }

    refused = await chats.client.get(
        f"/chats/{mine}/activity", headers=chats.as_user(chats.bob)
    )
    assert refused.status_code == 404


async def test_room_activity_keeps_open_requests_past_retention(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    await _request(chats, agent, room_id, "r-old-open", "open")
    await _request(chats, agent, room_id, "r-old-done", "answered")
    async with chats.factory() as session:
        await session.execute(
            update(ApprovalRequest).values(
                updated_at=datetime.now(UTC) - timedelta(days=8)
            )
        )
        await session.commit()

    response = await chats.client.get(
        f"/chats/{room_id}/activity", headers=chats.as_user(chats.alice)
    )
    assert response.status_code == 200, response.text
    assert [a["requestId"] for a in response.json()["approvals"]] == ["r-old-open"]


async def test_the_activity_stream_sends_only_readable_rooms_and_moved_steps(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    other_agent = await chats.agent("other", owner=chats.alice)
    hidden = await chats.new_chat(chats.alice, other_agent, "c2")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    events = _activity_stream(chats, chats.bob)
    assert (await events.next())[0] == "ready"

    await _step(chats, agent, room_id, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    name, item = await events.next()
    assert name == "activity" and item["roomId"] == room_id and item["revision"] == 1

    # A reread of the turn resends only the step that moved.
    await _step(chats, agent, room_id, "t1", "tool-1", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    name, item = await events.next()
    assert (name, item["itemId"]) == ("activity", "tool-1")

    # A room the reader is not in is never sent: the next frame is the request.
    await _step(chats, other_agent, hidden, "t2", "turn", 1)
    await chats.activity.change(_turn_change(other_agent, hidden, "t2"))
    await _request(chats, agent, room_id, "r1", "answered")
    await chats.activity.change(
        Change(
            kind="approval.answered",
            tenant_id="00000000-0000-0000-0000-000000000000",
            agent_id=agent.id,
            session_id="s1",
            key="r1",
            room_id=room_id,
            row=None,
        )
    )
    name, request = await events.next()
    assert (name, request["requestId"], request["state"]) == (
        "approval",
        "r1",
        "answered",
    )

    [subscription] = chats.activity.room_subscriptions
    removed = await chats.client.delete(
        f"/chats/{room_id}/members/{chats.bob.id}", headers=chats.as_user(chats.alice)
    )
    assert removed.status_code == 204
    await _step(chats, agent, room_id, "t1", "turn", 2)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    with pytest.raises(TimeoutError):
        await events.next(timeout=0.3)
    assert room_id not in subscription.rooms
    await events.stream.aclose()  # type: ignore[attr-defined]
    assert chats.activity.room_subscriptions == []


async def test_the_activity_stream_says_resync_when_changes_may_be_lost(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    await _step(chats, agent, room_id, "t1", "turn", 1)

    events = _activity_stream(chats, chats.alice, queue_max=2)
    assert (await events.next())[0] == "ready"

    await chats.activity.resync()
    assert await events.next() == ("resync", {})

    # Falling behind drops what was queued and asks for a reload instead.
    for _ in range(3):
        await chats.activity.change(_turn_change(agent, room_id, "t1"))
    assert await events.next() == ("resync", {})
    with pytest.raises(TimeoutError):
        await events.next(timeout=0.3)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_activity_stream_rereads_its_rooms_on_a_resync(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    events = _activity_stream(chats, chats.bob)
    assert (await events.next())[0] == "ready"
    [subscription] = chats.activity.room_subscriptions
    assert subscription.rooms == {room_id}

    await _silently_leave(chats, chats.bob, room_id)
    await chats.activity.resync()
    assert await events.next() == ("resync", {})
    assert subscription.rooms == set()
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_activity_stream_wakes_only_for_the_readers_rooms(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    other_agent = await chats.agent("other", owner=chats.bob)
    unrelated = await chats.new_chat(chats.bob, other_agent, "c2")
    events = _activity_stream(chats, chats.alice)
    assert (await events.next())[0] == "ready"
    [subscription] = chats.activity.room_subscriptions

    wakes: list[str] = []
    turn_reads: list[str] = []
    frames_of = chats_module._activity_frames
    turn_items = chats.service.turn_items

    async def counted_frames(*args: Any) -> Any:
        wakes.append(args[4].key)
        return await frames_of(*args)

    async def counted_turn_items(*args: Any) -> Any:
        turn_reads.append(args[3])
        return await turn_items(*args)

    monkeypatch.setattr(chats_module, "_activity_frames", counted_frames)
    monkeypatch.setattr(chats.service, "turn_items", counted_turn_items)

    await _step(chats, other_agent, unrelated, "t9", "turn", 1)
    await chats.activity.change(_turn_change(other_agent, unrelated, "t9"))
    assert subscription.delivered == 0

    await _step(chats, agent, room_id, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    name, item = await events.next()
    assert (name, item["turnId"]) == ("activity", "t1")
    assert subscription.delivered == 1
    assert wakes == ["t1"]
    assert turn_reads == ["t1"]
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_activity_stream_follows_a_room_the_reader_joins(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    events = _activity_stream(chats, chats.bob)
    assert (await events.next())[0] == "ready"

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    assert await events.next() == ("resync", {})
    await _step(chats, agent, room_id, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    name, item = await events.next()
    assert (name, item["roomId"]) == ("activity", room_id)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_a_room_joined_while_the_stream_reads_its_rooms_is_not_missed(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    readable_rooms = chats.service.readable_rooms
    joined: list[bool] = []

    async def join_after_reading(*args: Any) -> Any:
        rooms = await readable_rooms(*args)
        if not joined:
            joined.append(True)
            invited = await chats.invite(chats.alice, room_id, chats.bob)
            assert invited.status_code == 200
        return rooms

    monkeypatch.setattr(chats.service, "readable_rooms", join_after_reading)
    events = _activity_stream(chats, chats.bob)
    assert (await events.next())[0] == "ready"
    assert room_id not in chats.activity.room_subscriptions[0].rooms

    assert await events.next() == ("resync", {})
    await _step(chats, agent, room_id, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    name, item = await events.next()
    assert (name, item["roomId"]) == ("activity", room_id)
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_a_stale_room_index_sends_nothing_from_a_room_left(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    left = await chats.new_chat(chats.alice, agent, "c1")
    kept = await chats.new_chat(chats.alice, agent, "c2")
    for room_id in (left, kept):
        assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    events = _activity_stream(chats, chats.bob)
    assert (await events.next())[0] == "ready"
    [subscription] = chats.activity.room_subscriptions

    await _silently_leave(chats, chats.bob, left)
    await _step(chats, agent, left, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, left, "t1"))
    await _step(chats, agent, kept, "t2", "turn", 1)
    await chats.activity.change(_turn_change(agent, kept, "t2"))
    name, item = await events.next()
    assert (name, item["roomId"]) == ("activity", kept)
    assert subscription.delivered == 2
    await events.stream.aclose()  # type: ignore[attr-defined]


async def test_the_activity_stream_rechecks_its_rooms_under_steady_traffic(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    events = _activity_stream(chats, chats.bob, recheck_seconds=0.2)
    assert (await events.next())[0] == "ready"
    [subscription] = chats.activity.room_subscriptions

    await _silently_leave(chats, chats.bob, room_id)
    reading = asyncio.create_task(events.next(timeout=10))
    deadline = asyncio.get_running_loop().time() + 5
    while room_id in subscription.rooms:
        assert asyncio.get_running_loop().time() < deadline
        await chats.activity.change(_turn_change(agent, room_id, "t1"))
        await asyncio.sleep(0.01)
    assert subscription.delivered > 5
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert chats.activity.room_subscriptions == []


async def _drop_tenant_role(chats: _Harness, user: User) -> None:
    async with chats.factory() as session:
        await session.execute(
            delete(TenantMember).where(TenantMember.user_id == user.id)
        )
        await session.commit()


async def test_the_activity_stream_ends_when_the_tenant_role_is_gone(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    on_change = _activity_stream(chats, chats.bob)
    assert (await on_change.next())[0] == "ready"
    on_recheck = _activity_stream(chats, chats.bob, recheck_seconds=0.05)
    assert (await on_recheck.next())[0] == "ready"

    await _drop_tenant_role(chats, chats.bob)
    await _step(chats, agent, room_id, "t1", "turn", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    with pytest.raises(StopAsyncIteration):
        await on_change.next()
    with pytest.raises(StopAsyncIteration):
        await on_recheck.next()
    assert chats.activity.room_subscriptions == []


async def test_the_activity_stream_forgets_revisions_past_its_cap(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chats_module, "_ACTIVITY_SENT_MAX", 1)
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    events = _activity_stream(chats, chats.alice)
    assert (await events.next())[0] == "ready"

    await _step(chats, agent, room_id, "t1", "turn", 1)
    await _step(chats, agent, room_id, "t1", "tool-1", 1)
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    assert [(await events.next())[1]["itemId"] for _ in range(2)] == ["turn", "tool-1"]

    # Over the cap, the next reread starts from nothing and resends the turn.
    await chats.activity.change(_turn_change(agent, room_id, "t1"))
    assert [(await events.next())[1]["itemId"] for _ in range(2)] == ["turn", "tool-1"]
    await events.stream.aclose()  # type: ignore[attr-defined]


async def _events_of(chats: _Harness, agent: Agent) -> list[tuple[str, int]]:
    """The rows stored as the agent's own events, by room and place."""
    async with chats.factory() as session:
        rows = await session.execute(
            select(AgentEventRow.room_id, AgentEventRow.room_seq).where(
                AgentEventRow.agent_id == agent.id
            )
        )
        return [(room_id, room_seq) for room_id, room_seq in rows.all()]


# ── Activity across processes ────────────────────────────────────────────────


def _activity_stream_on(process: _Process, user: User) -> _Events:
    return _Events(
        chat_activity_events(
            process.service,
            TENANT,
            user,
            room_kind=None,
            ping_seconds=60.0,
            recheck_seconds=3600.0,
            reread_seconds=3600.0,
            queue_max=64,
            session_current=_always_current,
        )
    )


async def test_a_step_reaches_the_activity_streams_of_every_process(
    chats: _Harness, listening_processes: tuple[_Process, _Process]
) -> None:
    """A step is written by whichever process its agent reports to, and the
    Console streams showing its room are held by any process: each one hears
    of the step from the database, not from the process that wrote it."""
    here, there = listening_processes
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    other_agent = await chats.agent("other", owner=chats.bob)
    hidden = await chats.new_chat(chats.bob, other_agent, "c2")
    streams = [
        _activity_stream_on(here, chats.alice),
        _activity_stream_on(there, chats.alice),
    ]
    for events in streams:
        assert (await events.next())[0] == "ready"

    # A room Alice is not in reaches neither stream: the next frame is hers.
    await _step(chats, other_agent, hidden, "t9", "turn", 1)
    await _step(chats, agent, room_id, "t1", "turn", 1)

    for events in streams:
        name, item = await events.next()
        assert (name, item["roomId"], item["turnId"]) == ("activity", room_id, "t1")
        await events.stream.aclose()  # type: ignore[attr-defined]


async def test_a_kickoff_reads_back_as_the_agent_that_ran_the_template(
    chats: _Harness,
) -> None:
    """Switch posts a template's kickoff for whoever ran it. Switch Console is
    told whose it is, and gets the run history for the agents apart from the
    request, so it can show the request as theirs and fold the history away."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    sent_ids = []
    for txn, text in (("s1", "Kickoff from switch-buddy"), ("s2", "request")):
        sent = await chats.send(chats.alice, room_id, txn, text)
        assert sent.status_code == 200, sent.text
        sent_ids.append(sent.json()["messages"][0]["messageId"])

    buddy = await chats.agent("switch-buddy", owner=chats.alice)
    async with chats.factory() as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == buddy.id)
            .values(
                display_name="Switch Buddy", icon_url="https://example.test/buddy.png"
            )
        )
        await session.commit()
    on_behalf_of = {
        "user_id": chats.alice.id,
        "name": "switch-buddy",
        "agent_id": buddy.id,
    }
    request = f"Sprint room is live.\n\n{TRACE_OPENING}Welcome. So far: ..."
    async with chats.factory() as session:
        rows = {
            row.transport_event_id: row
            for row in (
                await session.execute(
                    select(Message).where(Message.transport_event_id.in_(sent_ids))
                )
            ).scalars()
        }
        headline, kickoff = (rows[i] for i in sent_ids)
        # As the platform posts them: no sender client, the marker in content.
        headline.sender_client_id = None
        headline.content = {"com.switch.platform": {"on_behalf_of": on_behalf_of}}
        kickoff.sender_client_id = None
        kickoff.body = request
        kickoff.content = {
            "com.switch.platform": {
                "on_behalf_of": on_behalf_of,
                "reply_in_channel": True,
            }
        }
        await session.commit()

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    by_id = {m["messageId"]: m for m in page.json()["messages"]}
    first, second = (by_id[i] for i in sent_ids)
    assert first["sender"]["kind"] == "system"
    assert first["kickoff"] is None
    assert second["sender"]["kind"] == "system"
    assert second["body"] == "Sprint room is live."
    assert second["kickoff"] == {
        "name": "switch-buddy",
        "agentId": buddy.id,
        "userId": chats.alice.id,
        "agentNote": f"{TRACE_OPENING}Welcome. So far: ...",
        # Its own look, though it is not in the room.
        "displayName": "Switch Buddy",
        "iconUrl": "https://example.test/buddy.png",
    }


async def test_a_scheduled_post_reads_back_naming_whom_it_speaks_for(
    chats: _Harness,
) -> None:
    """A room schedule's post is the platform's message on behalf of the agent
    or person who set the schedule up. The chat names them, as the bridges do
    ("On behalf of …"), and the mention spans still point at the mentions.
    A thread reply, and a text that already names them, get no byline."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    posts = {
        "by-agent": "@helper Daily check-in: anything blocked?",
        "by-person": "@helper Standup notes, please.",
        "names-them": "@helper alice let this run continue.",
        "reply": "@helper In the thread.",
    }
    sent_ids = {}
    for txn, text in posts.items():
        sent = await chats.send(chats.alice, room_id, txn, text)
        assert sent.status_code == 200, sent.text
        sent_ids[txn] = sent.json()["messages"][0]["messageId"]
    by_agent = {"user_id": chats.alice.id, "name": "helper", "agent_id": agent.id}
    by_person = {"user_id": chats.alice.id, "name": "alice"}
    spoken_for = {
        "by-agent": by_agent,
        "by-person": by_person,
        "names-them": by_person,
        "reply": by_person,
    }
    async with chats.factory() as session:
        for txn, message_id in sent_ids.items():
            row = (
                await session.execute(
                    select(Message).where(Message.transport_event_id == message_id)
                )
            ).scalar_one()
            row.sender_client_id = None
            row.content = {
                "com.switch.platform": {"on_behalf_of": spoken_for[txn]},
                "com.switch.mentions": {
                    "spans": [
                        {"kind": "agent", "id": agent.id, "offset": 0, "length": 7}
                    ]
                },
            }
            if txn == "reply":
                row.thread_root_event_id = sent_ids["by-person"]
        await session.commit()

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    by_id = {m["messageId"]: m for m in page.json()["messages"]}
    got = {txn: by_id[message_id] for txn, message_id in sent_ids.items()}
    assert got["by-agent"]["sender"]["kind"] == "system"
    assert got["by-agent"]["body"] == f"On behalf of helper:\n\n{posts['by-agent']}"
    assert got["by-person"]["body"] == f"On behalf of alice:\n\n{posts['by-person']}"
    shift = len("On behalf of helper:\n\n")
    assert got["by-agent"]["mentions"] == [
        {"kind": "agent", "id": agent.id, "offset": shift, "length": 7}
    ]
    assert got["by-agent"]["body"][shift : shift + 7] == "@helper"
    assert got["names-them"]["body"] == posts["names-them"]
    assert got["reply"]["body"] == posts["reply"]
    assert got["reply"]["mentions"][0]["offset"] == 0


async def test_an_agent_change_notice_and_its_answer_read_back_for_the_buttons(
    chats: _Harness,
) -> None:
    """Switch Console draws Approve and Drop under the notice asking an owner
    to confirm a change, and puts how it ended in their place once Switch's
    answer names it. Only Switch's own messages carry either."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    sent_ids = []
    for txn, text in (("s1", "notice"), ("s2", "answer"), ("s3", "look-alike")):
        sent = await chats.send(chats.alice, room_id, txn, text)
        assert sent.status_code == 200, sent.text
        sent_ids.append(sent.json()["messages"][0]["messageId"])
    change = {
        "agent": "builder",
        "nonce": "n-1",
        "owner_id": chats.alice.id,
        "owner": "alice",
        "text": "🛠️ helper wants to change builder\n\nOnly alice can approve",
        "expires_at": 1_800_000_600,
    }
    settled = {
        "agent": "builder",
        "nonce": "n-1",
        "notice_event_id": sent_ids[0],
        "state": "waiting",
        "text": "🛠️ helper wants to change builder\n\nOnly alice can approve",
        "expires_at": 1_800_001_200,
    }
    async with chats.factory() as session:
        rows = {
            row.transport_event_id: row
            for row in (
                await session.execute(
                    select(Message).where(Message.transport_event_id.in_(sent_ids))
                )
            ).scalars()
        }
        notice, answer, look_alike = (rows[i] for i in sent_ids)
        admin = {ADMIN_MARKER: {"type": "agent_lifecycle"}}
        notice.sender_client_id = None
        notice.content = {**admin, AGENT_CHANGE_KEY: change}
        answer.sender_client_id = None
        answer.content = {**admin, AGENT_CHANGE_SETTLED_KEY: settled}
        # The person's own message, whatever it carries, draws no buttons.
        look_alike.content = {**admin, AGENT_CHANGE_KEY: change}
        await session.commit()

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    by_id = {m["messageId"]: m for m in page.json()["messages"]}
    shown_notice, shown_answer, shown_look_alike = (by_id[i] for i in sent_ids)
    assert shown_notice["agentChange"] == {
        "agentName": "builder",
        "nonce": "n-1",
        "text": change["text"],
        "ownerName": "alice",
        "ownerId": chats.alice.id,
        "expiresAt": 1_800_000_600,
    }
    assert shown_notice["agentChangeSettled"] is None
    assert shown_answer["agentChange"] is None
    assert shown_answer["agentChangeSettled"] == {
        "noticeId": sent_ids[0],
        "state": "waiting",
        "text": settled["text"],
        "expiresAt": 1_800_001_200,
    }
    assert shown_look_alike["sender"]["kind"] == "human"
    assert shown_look_alike["agentChange"] is None


async def test_an_approver_tagged_on_a_platform_reads_back_by_name(
    chats: _Harness,
) -> None:
    """A request tags its approver by their account on the room's platform;
    the chat shows the person's name in its place, in the body and in the
    notice drawn with buttons, and leaves a word that only starts the same."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    sent = await chats.send(chats.alice, room_id, "s1", "notice")
    assert sent.status_code == 200, sent.text
    notice_id = sent.json()["messages"][0]["messageId"]
    async with chats.factory() as session:
        notice = await session.scalar(
            select(Message).where(Message.transport_event_id == notice_id)
        )
        assert notice is not None
        notice.sender_client_id = None
        notice.body = (
            "🛠️ helper wants to change builder\n\n@alice.mm can reply "
            "`!agent-change builder confirm` (cc @alice.mmx)"
        )
        notice.content = {
            ADMIN_MARKER: {"type": "agent_lifecycle"},
            AGENT_CHANGE_KEY: {
                "agent": "builder",
                "nonce": "n-1",
                "owner_id": chats.alice.id,
                "owner": "alice",
                "text": "🛠️ helper wants to change builder\n\nOnly @alice.mm can approve",
                "expires_at": 1_800_000_600,
            },
            APPROVER_MENTION_KEY: {"handle": "alice.mm", "name": "Alice Smith"},
        }
        await session.commit()

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    [shown] = [m for m in page.json()["messages"] if m["messageId"] == notice_id]
    assert shown["body"] == (
        "🛠️ helper wants to change builder\n\nAlice Smith can reply "
        "`!agent-change builder confirm` (cc @alice.mmx)"
    )
    assert shown["agentChange"]["text"].endswith("Only Alice Smith can approve")


async def test_a_secret_request_and_its_answer_read_back_for_the_form(
    chats: _Harness,
) -> None:
    """Switch Console draws the owner's form under the notice that an agent
    asked for a secret, and its outcome once Switch's answer names it. A
    notice from before Switch said which agent asked still names the request."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    sent_ids = []
    for txn in ("s1", "s2", "s3", "s4"):
        sent = await chats.send(chats.alice, room_id, txn, txn)
        assert sent.status_code == 200, sent.text
        sent_ids.append(sent.json()["messages"][0]["messageId"])
    asked = {
        "request_id": "r-1",
        "agent_id": agent.id,
        "state": "asked",
        "expires_at": "2030-01-01T00:00:00+00:00",
    }
    async with chats.factory() as session:
        rows = {
            row.transport_event_id: row
            for row in (
                await session.execute(
                    select(Message).where(Message.transport_event_id.in_(sent_ids))
                )
            ).scalars()
        }
        notice, answer, older, look_alike = (rows[i] for i in sent_ids)
        admin = {ADMIN_MARKER: {"type": "agent_secret_request"}}
        notice.sender_client_id = None
        notice.content = {
            **admin,
            SECRET_REQUEST_KEY: "r-1",
            SECRET_REQUEST_STATE_KEY: asked,
        }
        answer.sender_client_id = None
        answer.content = {
            **admin,
            SECRET_REQUEST_STATE_KEY: {
                "request_id": "r-1",
                "agent_id": agent.id,
                "state": "granted",
            },
        }
        older.sender_client_id = None
        older.content = {**admin, SECRET_REQUEST_KEY: "r-0"}
        # The person's own message, whatever it carries, draws no form.
        look_alike.content = {**admin, SECRET_REQUEST_STATE_KEY: asked}
        await session.commit()

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    by_id = {m["messageId"]: m for m in page.json()["messages"]}
    shown = [by_id[i]["secretRequest"] for i in sent_ids]
    assert shown == [
        {
            "requestId": "r-1",
            "agentId": agent.id,
            "state": "asked",
            "expiresAt": "2030-01-01T00:00:00+00:00",
        },
        {
            "requestId": "r-1",
            "agentId": agent.id,
            "state": "granted",
            "expiresAt": None,
        },
        {"requestId": "r-0", "agentId": None, "state": "asked", "expiresAt": None},
        None,
    ]


async def test_a_typed_room_command_is_run_as_one(chats: _Harness) -> None:
    """`!set-alias` typed in Console is the command event a platform bridge
    writes for it, so the room's command handling runs it; the agents do not
    read it as a message."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    sent = await chats.send(chats.alice, room_id, "s1", "  !set-alias @helper @h ")
    assert sent.status_code == 200, sent.text
    [shown] = sent.json()["messages"]
    # Shown as the person's, as on the platform they could have typed it on.
    assert shown["sender"]["kind"] == "human"
    assert shown["sender"]["name"] == "alice"
    assert shown["body"] == "!set-alias @helper @h"

    assert await chats.message_rows(room_id) == []
    async with chats.factory() as session:
        row = (
            await session.execute(
                select(Message).where(Message.transport_event_id == shown["messageId"])
            )
        ).scalar_one()
    assert row.event_type == "com.switch.command"

    # What a room's command handling receives from that row: the command and
    # its arguments, from alice, the same event a bridge's typed one makes.
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
    assert room is not None
    received: list[CommandEvent] = []

    async def on_command(_room: RoomRef, event: CommandEvent) -> None:
        received.append(event)

    consumer = SimpleNamespace(
        _EVENT_DISPATCH=Consumer._EVENT_DISPATCH,
        _should_ignore=lambda _room, _event: False,
        on_command=on_command,
    )
    await Consumer._handle_custom_event(
        consumer,  # type: ignore[arg-type]
        RoomRef(room.transport_room_id),
        to_inbound(row, [], transport_room_id=room.transport_room_id),
    )
    [event] = received
    assert (event.command, event.args, event.user_name) == (
        "set-alias",
        "@helper @h",
        "alice",
    )


async def test_a_press_on_an_agent_change_notice_reads_as_what_it_did(
    chats: _Harness,
) -> None:
    """The notice's Approve, Drop and Ask again send `!agent-change <agent>
    <action> <nonce>`, which Switch runs as the typed command. The chat shows
    the press as the person's, saying what it did, without the nonce. Typed
    without one, the command reads as it was typed."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    shown = {}
    for txn, text in (
        ("s1", "!agent-change builder confirm 3f9c2a"),
        ("s2", "!agent-change builder drop 3f9c2a"),
        ("s3", "!agent-change builder again 3f9c2a"),
        ("s4", "!agent-change builder confirm"),
    ):
        sent = await chats.send(chats.alice, room_id, txn, text)
        assert sent.status_code == 200, sent.text
        [shown[txn]] = sent.json()["messages"]

    assert {txn: message["body"] for txn, message in shown.items()} == {
        "s1": "Approved the change to builder",
        "s2": "Dropped the change to builder",
        "s3": "Asked again for the change to builder",
        "s4": "!agent-change builder confirm",
    }
    assert all(message["sender"]["kind"] == "human" for message in shown.values())
    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    assert "3f9c2a" not in page.text
    async with chats.factory() as session:
        row = (
            await session.execute(
                select(Message).where(
                    Message.transport_event_id == shown["s1"]["messageId"]
                )
            )
        ).scalar_one()
    # Still the command Switch checks, nonce and all.
    assert (row.event_type, row.content["command"], row.content["args"]) == (
        "com.switch.command",
        CONFIRM_COMMAND,
        "builder confirm 3f9c2a",
    )


async def test_only_the_owner_may_press_an_agent_change_notice(
    chats: _Harness,
) -> None:
    """A press on the notice's buttons by anyone but the owner it names is
    refused privately, as a press on a card naming its pressers is: nothing
    is posted, so the nonce never shows in the room. The owner's press goes
    through, and a nonce no notice here carries is left to the command."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    invited = await chats.invite(chats.alice, room_id, chats.bob)
    assert invited.status_code == 200, invited.text
    sent = await chats.send(chats.alice, room_id, "n1", "notice")
    assert sent.status_code == 200, sent.text
    notice_id = sent.json()["messages"][0]["messageId"]
    async with chats.factory() as session:
        row = (
            await session.execute(
                select(Message).where(Message.transport_event_id == notice_id)
            )
        ).scalar_one()
        # As Switch posts it: the admin marker, and the request's owner.
        row.sender_client_id = None
        row.content = {
            ADMIN_MARKER: {"type": "agent_change"},
            AGENT_CHANGE_KEY: {
                "agent": "builder",
                "nonce": "3f9c2a",
                "owner_id": chats.alice.id,
                "owner": "alice",
                "text": "helper wants to change builder\n\nOnly alice can approve",
                "expires_at": 1_800_000_600,
            },
        }
        await session.commit()

    async def row_count() -> int:
        async with chats.factory() as session:
            return int(
                await session.scalar(
                    select(func.count()).where(Message.room_id == room_id)
                )
                or 0
            )

    before = await row_count()

    for txn, action in (("b1", "confirm"), ("b2", "drop"), ("b3", "again")):
        pressed = await chats.send(
            chats.bob, room_id, txn, f"!agent-change builder {action} 3f9c2a"
        )
        assert pressed.status_code == 403, pressed.text
        assert _code(pressed) == "CARD_PRESSER_NOT_ALLOWED"
    assert pressed.json()["detail"]["message"] == "Only alice can ask again for this."

    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.alice)
    )
    assert "3f9c2a" not in json.dumps(
        [m for m in page.json()["messages"] if m["messageId"] != notice_id]
    )
    assert await row_count() == before
    [shown] = [m for m in page.json()["messages"] if m["messageId"] == notice_id]
    assert shown["agentChange"]["ownerId"] == chats.alice.id

    owner = await chats.send(
        chats.alice, room_id, "a1", "!agent-change builder confirm 3f9c2a"
    )
    assert owner.status_code == 200, owner.text
    assert owner.json()["messages"][0]["body"] == "Approved the change to builder"
    stale = await chats.send(
        chats.bob, room_id, "b4", "!agent-change builder confirm other"
    )
    assert stale.status_code == 200, stale.text


async def test_a_message_that_only_starts_with_a_bang_stays_a_message(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")

    sent = await chats.send(chats.alice, room_id, "s1", "!important: read this")
    assert sent.status_code == 200, sent.text
    [row] = await chats.message_rows(room_id)
    assert row.body == "!important: read this"


async def test_a_person_added_after_the_room_exists_finds_it_in_their_list(
    chats: _Harness,
) -> None:
    """Someone added to a room already under way sees it among their chats,
    which is the list Switch Console's sidebar is built from."""
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.send(chats.alice, room_id, "s1", "hello")).status_code == 200

    before = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert room_id not in {c["roomId"] for c in before.json()["chats"]}

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    after = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert room_id in {c["roomId"] for c in after.json()["chats"]}


# ── Staged uploads ───────────────────────────────────────────────────────────


async def test_a_person_may_have_only_so_many_files_staged_and_unsent(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    for n in range(STAGED_UPLOAD_MAX_FILES):
        staged = await chats.upload(chats.alice, room_id, f"u{n}", b"x", f"{n}.png")
        assert staged.status_code == 200, staged.text

    over = await chats.upload(chats.alice, room_id, "over", b"x", "over.png")
    assert over.status_code == 422
    assert _code(over) == "ATTACHMENT_REFUSED"
    assert "not sent" in over.json()["detail"]["message"]
    assert "1 day after it was uploaded" in over.json()["detail"]["message"]
    # A retry of one already staged is answered as before.
    again = await chats.upload(chats.alice, room_id, "u0", b"x", "0.png")
    assert again.status_code == 200
    # It is each person's own allowance.
    await chats.invite(chats.alice, room_id, chats.bob)
    theirs = await chats.upload(chats.bob, room_id, "b0", b"x", "b.png")
    assert theirs.status_code == 200, theirs.text

    # Sending some frees their places.
    sent = await chats.send(chats.alice, room_id, "s1", "", uploadIds=["u0", "u1"])
    assert sent.status_code == 200, sent.text
    after = await chats.upload(chats.alice, room_id, "over", b"x", "over.png")
    assert after.status_code == 200, after.text


async def test_a_person_may_have_only_so_many_bytes_staged_and_unsent(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    file = b"x" * 1024
    for n in range(STAGED_UPLOAD_MAX_BYTES // len(file)):
        staged = await chats.upload(chats.alice, room_id, f"u{n}", file, f"{n}.png")
        assert staged.status_code == 200, staged.text

    over = await chats.upload(chats.alice, room_id, "over", b"x", "over.png")

    assert over.status_code == 422
    assert _code(over) == "ATTACHMENT_REFUSED"
    assert f"{STAGED_UPLOAD_MAX_BYTES}-byte limit" in over.json()["detail"]["message"]


async def test_an_over_long_upload_or_request_id_is_refused(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    longest, too_long = "u" * 128, "u" * 129

    assert (
        await chats.upload(chats.alice, room_id, longest, b"x", "a.png")
    ).status_code == 200
    upload = await chats.upload(chats.alice, room_id, too_long, b"x", "a.png")
    assert (upload.status_code, _code(upload)) == (422, "ID_TOO_LONG")
    assert "uploadId is 129 characters long" in upload.json()["detail"]["message"]

    send = await chats.send(chats.alice, room_id, too_long, "hello")
    assert (send.status_code, _code(send)) == (422, "ID_TOO_LONG")
    naming = await chats.send(chats.alice, room_id, "s1", "", uploadIds=[too_long])
    assert (naming.status_code, _code(naming)) == (422, "ID_TOO_LONG")
    chat = await chats.create_chat(chats.alice, agent, too_long)
    assert (chat.status_code, _code(chat)) == (422, "ID_TOO_LONG")
    assert (await chats.send(chats.alice, room_id, longest, "hello")).status_code == 200
