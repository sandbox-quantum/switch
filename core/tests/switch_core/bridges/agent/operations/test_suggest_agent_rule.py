"""`suggest_agent_rule` builds a rule link Switch itself reads, from names."""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations.rule_links import suggest_agent_rule
from switch_core.db.models import Agent, Room, RoomGroup, User
from switch_core.deeplinks import parse_console_link
from tests.switch_core.bridges.agent.operations.conftest import _make_agent


async def _suggest(env: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    token = set_call_context(
        CallContext(agent_id=env["agent_id"], session_key=None, session=None)
    )
    try:
        return await suggest_agent_rule(**kwargs)
    finally:
        reset_call_context(token)


async def _agent_id(env: dict[str, Any], name: str) -> str:
    protocol = env["protocol"]
    async with env["session_factory"]() as session:
        (agent,) = await protocol.agent_store.get_by_names(session, [name])
        return agent.id


async def _room(env: dict[str, Any]) -> str:
    async with env["session_factory"]() as session:
        room = Room(
            transport_room_id="!rule:test.local",
            name="rule-room",
            description="",
            channel_type="channel_public",
        )
        session.add(room)
        await session.commit()
        return room.id


async def test_the_link_names_the_agent_the_people_the_agents_and_the_rooms(
    env: dict[str, Any],
) -> None:
    bob = await _agent_id(env, "claude-code.bob")
    room = await _room(env)

    out = await _suggest(
        env,
        agent_name="claude-code.alice",
        user_names=["sam lee"],
        agent_names=["claude-code.bob"],
        room_ids=[room],
    )

    assert out == {
        "agent_id": env["agent_id"],
        "link": (
            f"switchdash://open/agent-rule/{env['agent_id']}"
            f"?allow_username=sam%20lee&allow_agent={bob}&in_room={room}"
        ),
    }
    link = parse_console_link(out["link"])
    assert link is not None
    assert link.page == "agent-rule"


async def test_anyone_in_a_room_group_named_by_its_path(env: dict[str, Any]) -> None:
    async with env["session_factory"]() as session:
        group = RoomGroup(name="Incidents")
        session.add(group)
        await session.commit()
        group_id = group.id

    out = await _suggest(
        env, agent_name="claude-code.alice", anyone=True, room_groups=["Incidents"]
    )

    assert out["link"] == (
        f"switchdash://open/agent-rule/{env['agent_id']}"
        f"?allow_anyone=1&in_group={group_id}"
    )
    assert parse_console_link(out["link"]) is not None


async def test_anyone_in_a_room(env: dict[str, Any]) -> None:
    room = await _room(env)
    out = await _suggest(
        env, agent_name="claude-code.alice", anyone=True, room_ids=[room]
    )
    assert out["link"].endswith(f"?allow_anyone=1&in_room={room}")


async def test_anyone_in_every_room_is_not_a_rule(env: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Anyone setting"):
        await _suggest(env, agent_name="claude-code.alice", anyone=True)


async def test_a_rule_that_names_nobody_has_no_link(env: dict[str, Any]) -> None:
    room = await _room(env)
    with pytest.raises(ValueError, match="names nobody"):
        await _suggest(env, agent_name="claude-code.alice", room_ids=[room])


async def test_an_agent_nobody_has_is_refused_by_name(env: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="No agent is called ghost"):
        await _suggest(env, agent_name="claude-code.alice", agent_names=["ghost"])
    with pytest.raises(ValueError, match="No agent is called ghost"):
        await _suggest(env, agent_name="ghost", user_names=["sam"])


async def test_a_room_that_does_not_exist_is_refused(env: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="No room has the id nope"):
        await _suggest(
            env,
            agent_name="claude-code.alice",
            user_names=["sam"],
            room_ids=["nope"],
        )


async def test_another_agent_needs_can_manage_agents_and_same_owner(
    env: dict[str, Any],
) -> None:
    bob = await _agent_id(env, "claude-code.bob")
    with pytest.raises(PermissionError, match="not allowed to manage agents"):
        await _suggest(env, agent_name="claude-code.bob", user_names=["sam"])

    async with env["session_factory"]() as session:
        other_user = User(name="mallory", email="mallory@example.com", role="member")
        session.add(other_user)
        await session.flush()
        await _make_agent(session, "admin_bot", other_user.id, other_user.id)
        caller = await session.get(Agent, env["agent_id"])
        assert caller is not None
        caller.can_manage_agents = True
        await session.commit()

    with pytest.raises(ValueError, match="Your owner has no agent named 'admin_bot'."):
        await _suggest(env, agent_name="admin_bot", user_names=["sam"])

    out = await _suggest(env, agent_name="claude-code.bob", user_names=["sam"])
    assert out == {
        "agent_id": bob,
        "link": f"switchdash://open/agent-rule/{bob}?allow_username=sam",
    }
