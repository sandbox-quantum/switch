"""Delivering one activity update to a viewer checks access to that one room
and reads only the step that moved, whatever the viewer's number of rooms or
the turn's length; a viewer taken out of the room gets nothing more, and an
announcement from before steps were named still delivers."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete

from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ClientRoom,
    Room,
    RoomAdmin,
    TenantMember,
    User,
)
from switch_core.gateway.chats import _activity_frames
from switch_core.session_activity.listener import Change
from switch_core.session_activity.visibility import AGENT_ACTIVITY_KEY
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_chats_routes import _step, _turn_change
from tests.switch_core.statement_counts import StatementCounts

TENANT = "00000000-0000-0000-0000-000000000000"


def _step_change(agent: Agent, room_id: str, item_id: str, revision: int) -> Change:
    return replace(
        _turn_change(agent, room_id, "t1"), item_id=item_id, revision=revision
    )


async def _long_turn_in_one_of_many_rooms(chats: _Harness) -> tuple[Agent, str]:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c0")
    for index in range(1, 20):
        await chats.new_chat(chats.alice, agent, f"c{index}")
    await _step(chats, agent, room_id, "t1", "turn", 1)
    for index in range(50):
        await _step(chats, agent, room_id, "t1", f"tool-{index}", 1)
    return agent, room_id


async def test_one_update_reads_one_room_and_one_step(
    chats: _Harness, statement_counts: StatementCounts
) -> None:
    agent, room_id = await _long_turn_in_one_of_many_rooms(chats)
    sent: dict[tuple[str, str, str, str], int] = {}

    with statement_counts.scope("step") as step:
        frames = await _activity_frames(
            chats.service,
            TENANT,
            chats.alice,
            None,
            _step_change(agent, room_id, "tool-7", 1),
            sent,
        )
    assert frames is not None and len(frames) == 1
    # The tenant binding, the access check for this room, the one step, and
    # the room, for what it lets the viewer see of it.
    assert (step.count, step.rows) == (4, 4)

    # The same revision again, as a burst of announcements delivers it: no read.
    with statement_counts.scope("again") as again:
        frames = await _activity_frames(
            chats.service,
            TENANT,
            chats.alice,
            None,
            _step_change(agent, room_id, "tool-7", 1),
            sent,
        )
    assert frames == [] and again.count == 0

    # Without a step named (an older announcement): the turn is reread.
    with statement_counts.scope("turn") as turn:
        frames = await _activity_frames(
            chats.service,
            TENANT,
            chats.alice,
            None,
            _turn_change(agent, room_id, "t1"),
            sent,
        )
    assert frames is not None and len(frames) == 50
    assert turn.count == 4


async def test_a_viewer_taken_out_of_the_room_gets_nothing_more(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    await _step(chats, agent, room_id, "t1", "turn", 1)
    sent: dict[tuple[str, str, str, str], int] = {}
    first = await _activity_frames(
        chats.service,
        TENANT,
        chats.bob,
        None,
        _step_change(agent, room_id, "turn", 1),
        sent,
    )
    assert first is not None and len(first) == 1

    async with chats.factory() as session:
        client = await chats.service.member_client(session, chats.bob.id)
        assert client is not None
        await session.execute(
            delete(ClientRoom).where(
                ClientRoom.client_id == client.id, ClientRoom.room_id == room_id
            )
        )
        await session.commit()
    await _step(chats, agent, room_id, "t1", "turn", 2)
    assert (
        await _activity_frames(
            chats.service,
            TENANT,
            chats.bob,
            None,
            _step_change(agent, room_id, "turn", 2),
            sent,
        )
        == []
    )

    async with chats.factory() as session:
        await session.execute(
            delete(TenantMember).where(TenantMember.user_id == chats.bob.id)
        )
        await session.commit()
    assert (
        await _activity_frames(
            chats.service,
            TENANT,
            chats.bob,
            None,
            _step_change(agent, room_id, "turn", 3),
            sent,
        )
        is None
    )


# ── Who sees which rows ──────────────────────────────────────────────────────


async def _row(
    chats: _Harness,
    agent: Agent,
    room_id: str,
    item_id: str,
    *,
    kind: str,
    title: str,
    text: str = "",
    target_room_id: str | None = None,
    subagent: bool = False,
    turn_id: str = "t1",
) -> None:
    async with chats.factory() as session:
        await session.merge(
            AgentSessionActivityItem(
                tenant_id=TENANT,
                agent_id=agent.id,
                session_id="s1",
                turn_id=turn_id,
                item_id=item_id,
                kind=kind,
                subagent=subagent,
                revision=1,
                status="running" if kind == "turn" else "in-progress",
                title=title,
                text=text,
                room_id=room_id,
                target_room_id=target_room_id,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


_SHOWN = ("itemId", "kind", "title", "text", "subagent", "targetRoomId", "blanked")


def _shown(items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(tuple(item[key] for key in _SHOWN) for item in items)


async def _both_paths(
    chats: _Harness, user: User, agent: Agent, room_id: str
) -> list[tuple[Any, ...]]:
    """What `user` gets of the room's turn from the snapshot, asserted to be
    exactly what the live stream sends them for the same turn."""
    response = await chats.client.get(
        f"/chats/{room_id}/activity", headers=chats.as_user(user)
    )
    assert response.status_code == 200, response.text
    snapshot = _shown(response.json()["items"])
    frames = await _activity_frames(
        chats.service, TENANT, user, None, _turn_change(agent, room_id, "t1"), {}
    )
    assert frames is not None
    streamed = []
    for frame in frames:
        event, data = frame.decode().strip().split("\n", 1)
        assert event == "event: activity"
        streamed.append(json.loads(data.removeprefix("data: ")))
    assert _shown(streamed) == snapshot
    return snapshot


async def _buyer_and_internal_rooms(chats: _Harness) -> tuple[Agent, str, str]:
    """Alice (the AE) in a buyer room with Bob (the buyer) and in an internal
    room of her own; her agent answers in the buyer room and posts into the
    internal one on the way."""
    agent = await chats.agent("plan", owner=chats.alice)
    buyer = await chats.new_chat(chats.alice, agent, "buyer")
    internal = await chats.new_chat(chats.alice, agent, "internal")
    assert (await chats.invite(chats.alice, buyer, chats.bob)).status_code == 200
    await _row(chats, agent, buyer, "turn", kind="turn", title="")
    await _row(chats, agent, buyer, "asked", kind="user-message", title="Bob")
    await _row(chats, agent, buyer, "crm", kind="tool-activity", title="salesforce: sf")
    await _row(
        chats,
        agent,
        buyer,
        "here",
        kind="tool-activity",
        title="mcp__switch__post_message",
        target_room_id=buyer,
    )
    await _row(
        chats,
        agent,
        buyer,
        "there",
        kind="tool-activity",
        title="mcp__switch__post_message",
        text="Deal desk: discount approved",
        target_room_id=internal,
    )
    await _row(
        chats,
        agent,
        buyer,
        "nowhere",
        kind="tool-activity",
        title="mcp__switch__post_message",
        target_room_id="",
        # Its own turn: a failed post to a room nobody is in withholds its
        # turn's text from everyone.
        turn_id="t2",
    )
    await _row(
        chats, agent, buyer, "said", kind="assistant-message", title="", text="Hi"
    )
    await _row(
        chats,
        agent,
        buyer,
        "child",
        kind="tool-activity",
        title="Research pricing",
        subagent=True,
    )
    return agent, buyer, internal


async def test_a_post_in_another_room_reaches_only_that_rooms_members(
    chats: _Harness,
) -> None:
    agent, buyer, internal = await _buyer_and_internal_rooms(chats)

    seen_by_buyer = {
        row[0] for row in await _both_paths(chats, chats.bob, agent, buyer)
    }
    # The agent's own text in that turn says what it posted and where, so it
    # goes with the post.
    assert seen_by_buyer == {"turn", "asked", "crm", "here", "child"}

    seen_by_ae = await _both_paths(chats, chats.alice, agent, buyer)
    assert {row[0] for row in seen_by_ae} == seen_by_buyer | {"there", "said"}
    there = next(row for row in seen_by_ae if row[0] == "there")
    assert there[5] == internal and there[6] is False


async def test_the_agents_word_of_a_post_elsewhere_does_not_reach_the_buyer(
    chats: _Harness,
) -> None:
    """The walk: the agent posts in the internal room while answering in the
    buyer room, then says so. Neither the post nor what it says about it
    reaches the buyer, by the snapshot or by the stream, whether the stream
    rereads the turn or is told of the one step."""
    agent = await chats.agent("plan", owner=chats.alice)
    buyer = await chats.new_chat(chats.alice, agent, "walk-buyer")
    internal = await chats.new_chat(chats.alice, agent, "walk-internal")
    assert (await chats.invite(chats.alice, buyer, chats.bob)).status_code == 200
    await _row(chats, agent, buyer, "turn", kind="turn", title="")
    await _row(
        chats,
        agent,
        buyer,
        "post",
        kind="tool-activity",
        title="mcp__switch__post_message",
        target_room_id=internal,
    )
    await _row(
        chats,
        agent,
        buyer,
        "said",
        kind="assistant-message",
        title="",
        text='I posted "Buyer asked about the security review timeline" '
        "in walk-internal.",
    )

    assert [row[0] for row in await _both_paths(chats, chats.bob, agent, buyer)] == [
        "turn"
    ]
    assert (
        await _activity_frames(
            chats.service,
            TENANT,
            chats.bob,
            None,
            _step_change(agent, buyer, "said", 1),
            {},
        )
        == []
    )

    assert {row[0] for row in await _both_paths(chats, chats.alice, agent, buyer)} == {
        "turn",
        "post",
        "said",
    }
    frames = await _activity_frames(
        chats.service,
        TENANT,
        chats.alice,
        None,
        _step_change(agent, buyer, "said", 1),
        {},
    )
    assert frames is not None and len(frames) == 1


async def test_the_agents_text_written_before_its_post_does_not_reach_the_buyer(
    chats: _Harness,
) -> None:
    """The agent says what it is about to post before it posts: when the text
    is sent, nothing in the turn yet names the internal room, so only the
    room's managers are sent the agent's text at all."""
    agent = await chats.agent("plan", owner=chats.alice)
    buyer = await chats.new_chat(chats.alice, agent, "walk-buyer")
    internal = await chats.new_chat(chats.alice, agent, "walk-internal")
    assert (await chats.invite(chats.alice, buyer, chats.bob)).status_code == 200
    await _row(chats, agent, buyer, "turn", kind="turn", title="")
    await _row(
        chats,
        agent,
        buyer,
        "said",
        kind="assistant-message",
        title="",
        text="Telling the deal desk the buyer asked about the security review.",
    )

    for frames in (
        await _activity_frames(
            chats.service,
            TENANT,
            chats.bob,
            None,
            _step_change(agent, buyer, "said", 1),
            {},
        ),
        await _activity_frames(
            chats.service, TENANT, chats.bob, None, _turn_change(agent, buyer, "t1"), {}
        ),
    ):
        assert frames is not None
        assert all(b'"said"' not in frame for frame in frames)
    assert [row[0] for row in await _both_paths(chats, chats.bob, agent, buyer)] == [
        "turn"
    ]
    owner_frames = await _activity_frames(
        chats.service,
        TENANT,
        chats.alice,
        None,
        _step_change(agent, buyer, "said", 1),
        {},
    )
    assert owner_frames is not None and len(owner_frames) == 1

    await _row(
        chats,
        agent,
        buyer,
        "post",
        kind="tool-activity",
        title="mcp__switch__post_message",
        target_room_id=internal,
    )
    assert [row[0] for row in await _both_paths(chats, chats.bob, agent, buyer)] == [
        "turn"
    ]


async def test_what_the_agent_read_in_another_room_shows_only_to_its_members(
    chats: _Harness,
) -> None:
    """A `read_context` of the internal room: blank for the buyer, in full for
    the AE, the same by the snapshot and the stream. A tool that reads across
    rooms (`list_rooms`) is blank for the buyer too; a call in the buyer room
    itself is not, whether the host recorded the room or predates doing so."""
    agent = await chats.agent("plan", owner=chats.alice)
    buyer = await chats.new_chat(chats.alice, agent, "walk-buyer")
    internal = await chats.new_chat(chats.alice, agent, "walk-internal")
    assert (await chats.invite(chats.alice, buyer, chats.bob)).status_code == 200
    await _row(chats, agent, buyer, "turn", kind="turn", title="")
    await _row(
        chats,
        agent,
        buyer,
        "read",
        kind="tool-activity",
        title="mcp__switch__read_context",
        text="Marcus: the security review lands in Q3, keep it quiet",
        target_room_id=internal,
    )
    await _row(
        chats,
        agent,
        buyer,
        "rooms",
        kind="tool-activity",
        title="mcp__switch__list_rooms",
        text="walk-internal, walk-buyer",
    )
    await _row(
        chats,
        agent,
        buyer,
        "here",
        kind="tool-activity",
        title="mcp__switch__read_context",
        text="Rui: when is the security review?",
        target_room_id=buyer,
    )
    # A host that predates recording the room: an in-room read and its reply.
    await _row(
        chats,
        agent,
        buyer,
        "old-read",
        kind="tool-activity",
        title="mcp__switch__read_context",
        text="Rui: and the pricing?",
    )
    await _row(
        chats,
        agent,
        buyer,
        "old-reply",
        kind="tool-activity",
        title="mcp__switch__post_message",
    )

    assert await _both_paths(chats, chats.bob, agent, buyer) == sorted(
        [
            ("turn", "turn", "", "", False, None, False),
            ("read", "tool-activity", "Working…", "", False, None, True),
            ("rooms", "tool-activity", "Working…", "", False, None, True),
            (
                "here",
                "tool-activity",
                "mcp__switch__read_context",
                "Rui: when is the security review?",
                False,
                buyer,
                False,
            ),
            (
                "old-read",
                "tool-activity",
                "mcp__switch__read_context",
                "Rui: and the pricing?",
                False,
                None,
                False,
            ),
            (
                "old-reply",
                "tool-activity",
                "mcp__switch__post_message",
                "",
                False,
                None,
                False,
            ),
        ]
    )
    ae = await _both_paths(chats, chats.alice, agent, buyer)
    assert not any(row[6] for row in ae)
    assert (
        "read",
        "tool-activity",
        "mcp__switch__read_context",
        "Marcus: the security review lands in Q3, keep it quiet",
        False,
        internal,
        False,
    ) in ae


async def test_a_status_room_shows_people_who_do_not_manage_it_only_working(
    chats: _Harness,
) -> None:
    agent, buyer, _internal = await _buyer_and_internal_rooms(chats)
    async with chats.factory() as session:
        room = await session.get(Room, buyer)
        assert room is not None
        room.metadata_ = {**(room.metadata_ or {}), AGENT_ACTIVITY_KEY: "status"}
        await session.commit()

    assert await _both_paths(chats, chats.bob, agent, buyer) == sorted(
        [
            ("asked", "user-message", "Bob", "", False, None, False),
            ("child", "tool-activity", "Working…", "", False, None, True),
            ("crm", "tool-activity", "Working…", "", False, None, True),
            ("here", "tool-activity", "Working…", "", False, None, True),
            ("turn", "turn", "", "", False, None, True),
        ]
    )

    # The room's owner sees every row, as in any room.
    owner_sees = await _both_paths(chats, chats.alice, agent, buyer)
    assert {row[0] for row in owner_sees} == {
        "turn",
        "asked",
        "crm",
        "here",
        "there",
        "said",
        "child",
    }
    assert not any(row[6] for row in owner_sees)
    assert ("crm", "tool-activity", "salesforce: sf", "", False, None, False) in (
        owner_sees
    )

    # So does a room admin.
    async with chats.factory() as session:
        session.add(RoomAdmin(tenant_id=TENANT, room_id=buyer, user_id=chats.bob.id))
        await session.commit()
    admin_sees = await _both_paths(chats, chats.bob, agent, buyer)
    assert not any(row[6] for row in admin_sees)
    assert "crm" in {row[0] for row in admin_sees}
    # An admin of the buyer room is still not in the internal one.
    assert "there" not in {row[0] for row in admin_sees}
