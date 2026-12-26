"""Running a plug-in's action, through the gateway and as an agent, against
real Postgres: the design playground's `new-design` (`playground.json`)
makes a design room with its designer and people, messages that name nobody
routed to the designer, the design placed, the people let in on the
runner's agents and the brief posted; and a room of kind `design` comes from
no other path.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select, update

from switch_core.addressing import AddressingRule, can_address, parse_policy
from switch_core.agent_exposure import others_can_address
from switch_core.bridges.agent.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations.definitions import (
    _room_plugin,
    create_room_from_yaml,
    list_plugins,
    run_plugin_action,
)
from switch_core.bridges.agent.turn_asker import acts_with_owner_rights
from switch_core.chats import room_kind_of
from switch_core.db.models import Agent, Message, Plugin, Room
from switch_core.db.stores.plugin_store import RoomItemStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.decision.routing import RoomRouting, RoutingMode
from switch_core.plugins.bundle import PluginManifest
from switch_core.plugins.manifest import PluginError
from tests.switch_core.plugins.conftest import World, playground_manifest

BRIEF = "A landing page for a bakery, warm colours."


async def _as_agent(world: World, operation: Any, **kwargs: Any) -> Any:
    token = set_call_context(
        CallContext(agent_id=world.buddy.id, session_key=None, session=None)
    )
    try:
        return await operation(**kwargs)
    finally:
        reset_call_context(token)


async def _room(world: World, room_id: str) -> Room:
    async with world.factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return room


async def _routing(world: World, room_id: str) -> RoomRouting | None:
    async with world.factory() as session:
        return await RoomStore().routing_choice(session, room_id)


async def _items(world: World, room_id: str) -> list[tuple[str, str, str]]:
    async with world.factory() as session:
        return [
            (plugin.slug, item.type, item.title)
            for item, plugin in await RoomItemStore().list_for_room(session, room_id)
        ]


async def _designer_rules(world: World) -> list[AddressingRule]:
    return await _rules(world, world.designer)


async def _rules(world: World, agent: Agent) -> list[AddressingRule]:
    async with world.factory() as session:
        stored = await session.get(Agent, agent.id)
        assert stored is not None
        return parse_policy(stored.addressing_policy).rules


async def _person_may_address(
    world: World, agent: Agent, room_id: str, user_id: str
) -> bool:
    async with world.factory() as session:
        stored = await session.get(Agent, agent.id)
        assert stored is not None
        return can_address(
            parse_policy(stored.addressing_policy),
            room_id=room_id,
            group_id=None,
            sender_kind="user",
            sender_id=user_id,
            sender_user_ids=[user_id],
            sender_owner_user_id=None,
            owner_user_id=stored.owner_id,
        )


async def _keeps_owner_rights(world: World, agent: Agent) -> bool:
    """Whether the agent may still change the room with its owner's rights on
    a request that is not its owner's: room schedules and the room's
    documents (`room_policy` "configure")."""
    async with world.factory() as session:
        stored = await session.get(Agent, agent.id)
        assert stored is not None
        return not await others_can_address(
            session, stored
        ) and await acts_with_owner_rights(
            session, stored, stored.owner_id, "configure"
        )


async def _posted(world: World, room_id: str) -> list[tuple[str | None, str | None]]:
    """Each message in the room, with who sent it (a member client's id)."""
    async with world.factory() as session:
        rows = await session.execute(
            select(Message.sender_client_id, Message.body)
            .where(Message.room_id == room_id, Message.event_type == "m.room.message")
            .order_by(Message.seq)
        )
        return [(sender, body) for sender, body in rows.tuples()]


async def _member_client_id(world: World, user_id: str) -> str:
    async with world.factory() as session:
        client = await world.chats.member_client(session, user_id)
        assert client is not None
        return client.id


async def _listed(world: World, user_id: str) -> list[str]:
    response = await world.client.get(
        "/chats", params={"roomKind": "design"}, headers={"x-user": user_id}
    )
    assert response.status_code == 200, response.text
    return [chat["roomId"] for chat in response.json()["chats"]]


def _let_in(room_id: str, user_id: str) -> AddressingRule:
    return AddressingRule(
        rooms=[room_id], room_groups="*", users=[user_id], agents=[], owner=False
    )


async def _room_count(world: World) -> int:
    async with world.factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Room)) or 0)


# ── A person, through the gateway ────────────────────────────────────────────


async def test_new_design_makes_a_design_room_set_up_as_the_playground_needs(
    world: World,
) -> None:
    rules_before = await _designer_rules(world)

    response = await world.run(
        world.alice,
        {
            "name": "Bakery",
            "designer": "designer",
            "people": [world.bob.id],
            "brief": BRIEF,
        },
    )

    assert response.status_code == 201, response.text
    [summary] = response.json()["rooms"]
    room_id = summary["roomId"]
    assert (summary["name"], summary["roomKind"]) == ("Bakery", "design")
    assert room_kind_of(await _room(world, room_id)) == "design"
    assert await _routing(world, room_id) == RoomRouting(
        RoutingMode.ONE_AGENT, world.designer.id
    )
    assert await _items(world, room_id) == [("playground", "design", "Home")]
    assert await _designer_rules(world) == [
        *rules_before,
        _let_in(room_id, world.bob.id),
    ]
    assert await _posted(world, room_id) == [
        (await _member_client_id(world, world.alice.id), BRIEF)
    ]
    assert await _listed(world, world.alice.id) == [room_id]
    assert await _listed(world, world.bob.id) == [room_id]


async def test_let_people_in_true_opens_every_agent_of_the_runner_s(
    world: World,
) -> None:
    """`let_people_in: true`, as the playground's template has it: each of
    the room's people may address every one of the runner's agents in it, a
    keeper that only its owner and her agents could address included, which
    then no longer acts with her rights."""
    keeper_before = await _rules(world, world.keeper)

    response = await world.run(
        world.alice,
        {
            "name": "Bakery",
            "designer": "designer",
            "other_agents": ["keeper"],
            "people": [world.bob.id],
        },
    )

    assert response.status_code == 201, response.text
    [summary] = response.json()["rooms"]
    room_id = summary["roomId"]
    assert _let_in(room_id, world.bob.id) in await _designer_rules(world)
    assert await _rules(world, world.keeper) == [
        *keeper_before,
        _let_in(room_id, world.bob.id),
    ]
    assert await _person_may_address(world, world.keeper, room_id, world.bob.id)
    assert not await _keeps_owner_rights(world, world.keeper)


async def test_let_people_in_as_a_list_opens_only_the_agents_it_names(
    world: World,
) -> None:
    """`let_people_in: [designer]` opens the designer to the room's people
    and leaves the keeper as its own addressing says: bob may not address
    it, and it keeps its owner's rights over the room's schedules and
    documents."""
    keeper_before = await _rules(world, world.keeper)
    document = (
        "room:\n"
        "  name: Desk\n"
        "  description: d\n"
        "  bridge: Switch Console\n"
        "  agents: [designer, keeper]\n"
        f"  people: [{world.bob.id}]\n"
        "  let_people_in: [designer]\n"
    )

    result = await _as_agent(world, create_room_from_yaml, yaml=document)

    room_id = result["room_id"]
    assert _let_in(room_id, world.bob.id) in await _designer_rules(world)
    assert await _person_may_address(world, world.designer, room_id, world.bob.id)
    assert await _rules(world, world.keeper) == keeper_before
    assert not await _person_may_address(world, world.keeper, room_id, world.bob.id)
    assert await _keeps_owner_rights(world, world.keeper)


async def test_let_people_in_lists_only_the_room_s_own_agents(world: World) -> None:
    document = (
        "room:\n"
        "  name: Desk\n"
        "  description: d\n"
        "  bridge: Switch Console\n"
        "  agents: [designer]\n"
        f"  people: [{world.bob.id}]\n"
        "  let_people_in: [keeper]\n"
    )

    with pytest.raises(ValueError, match="keeper, which is not among the room"):
        await _as_agent(world, create_room_from_yaml, yaml=document)

    assert await _room_count(world) == 0


async def test_without_routing_to_the_designer_only_a_mention_reaches_an_agent(
    world: World,
) -> None:
    rules_before = await _designer_rules(world)

    response = await world.run(
        world.alice,
        {"name": "Quiet", "designer": "designer", "route_to_designer": False},
    )

    assert response.status_code == 201, response.text
    [summary] = response.json()["rooms"]
    room_id = summary["roomId"]
    assert await _routing(world, room_id) == RoomRouting(
        RoutingMode.MENTIONS_ONLY, None
    )
    assert await _items(world, room_id) == [("playground", "design", "Home")]
    assert await _designer_rules(world) == rules_before
    assert await _posted(world, room_id) == []
    assert await _listed(world, world.bob.id) == []


async def test_a_missing_param_makes_nothing(world: World) -> None:
    response = await world.run(world.alice, {"name": "No designer"})

    assert response.status_code == 400, response.text
    assert "designer" in response.json()["detail"]
    assert await _room_count(world) == 0


async def test_a_room_that_cannot_be_set_up_is_deleted_again(world: World) -> None:
    """Its design cannot be placed: the plug-in no longer keeps designs."""
    async with world.factory() as session:
        await session.execute(
            update(Plugin).where(Plugin.slug == "playground").values(item_types=[])
        )
        await session.commit()

    response = await world.run(
        world.alice, {"name": "Doomed", "designer": "designer", "brief": BRIEF}
    )

    assert response.status_code == 400, response.text
    assert "setting it up failed" in response.json()["detail"]
    assert await _room_count(world) == 0


async def test_an_unknown_action_is_refused(world: World) -> None:
    response = await world.client.post(
        "/plugins/playground/actions/no-such-action",
        json={"params": {}},
        headers=world.as_user(world.alice),
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "NO_SUCH_ACTION"


# ── An agent ─────────────────────────────────────────────────────────────────


async def test_an_agent_runs_new_design_with_its_owner_in_the_room(
    world: World,
) -> None:
    result = await _as_agent(
        world,
        run_plugin_action,
        plugin="playground",
        action="new-design",
        params={
            "name": "From buddy",
            "designer": "designer",
            "people": [world.bob.id],
            "brief": BRIEF,
        },
    )

    room_id = result["room_id"]
    assert room_kind_of(await _room(world, room_id)) == "design"
    assert await _routing(world, room_id) == RoomRouting(
        RoutingMode.ONE_AGENT, world.designer.id
    )
    assert await _items(world, room_id) == [("playground", "design", "Home")]
    assert _let_in(room_id, world.bob.id) in await _designer_rules(world)
    assert await _listed(world, world.alice.id) == [room_id]
    assert await _listed(world, world.bob.id) == [room_id]
    [headline, kickoff] = world.kickoffs.sent
    assert kickoff["body"].startswith(BRIEF)
    assert {headline["on_behalf_of"].agent_id, kickoff["on_behalf_of"].agent_id} == {
        world.buddy.id
    }
    assert result["failed_attachments"] == []


async def test_an_action_people_run_is_refused_to_an_agent(world: World) -> None:
    manifest = {
        "slug": "people-only",
        "name": "People only",
        "rooms": {
            "kinds": ["review"],
            "actions": [
                {
                    "name": "start",
                    "title": "Start",
                    "agentsMayRun": False,
                    "template": {
                        "version": 2,
                        "resources": {
                            "review": {
                                "type": "room",
                                "name": "Review",
                                "description": "A review",
                                "bridge": "Switch Console",
                                "kind": "review",
                            }
                        },
                    },
                }
            ],
        },
    }
    async with world.factory() as session:
        await world.plugins.install(
            session,
            PluginManifest.model_validate(manifest),
            created_by=world.admin.id,
        )
        await session.commit()

    with pytest.raises(PluginError) as refused:
        await _as_agent(
            world,
            run_plugin_action,
            plugin="people-only",
            action="start",
            params={},
        )

    assert refused.value.code == "ACTION_NOT_FOR_AGENTS"
    assert await _room_count(world) == 0


async def test_an_agent_learns_the_plugins_and_what_a_room_of_a_kind_belongs_to(
    world: World,
) -> None:
    [plugin] = await _as_agent(world, list_plugins)

    manifest = playground_manifest()
    assert (plugin["slug"], plugin["description"], plugin["room_kinds"]) == (
        "playground",
        manifest["description"],
        ["design"],
    )
    assert plugin["item_types"] == [{"name": "design", "accesses": ["read", "write"]}]
    assert plugin["agents"] == [
        {"key": "designer", "description": manifest["agents"][0]["description"]}
    ]
    assert plugin["settings"] == {"designerAgent": "designer"}
    [action] = plugin["actions"]
    assert (action["name"], action["agents_may_run"]) == ("new-design", True)
    params = {p["name"]: p for p in action["params"]}
    assert (params["people"]["type"], params["people"]["multiple"]) == (
        "person",
        True,
    )
    assert params["route_to_designer"]["default"] is True
    assert params["name"]["required"] is True
    assert await _room_plugin("design") == {
        "plugin": "playground",
        "plugin_actions": ["new-design"],
    }
    assert await _room_plugin(None) == {"plugin": None, "plugin_actions": []}


# ── No other path ────────────────────────────────────────────────────────────


async def test_no_other_path_makes_a_room_of_kind_design(world: World) -> None:
    chat = await world.client.post(
        "/chats",
        json={"agentIds": [world.designer.id], "requestId": "c1", "roomKind": "design"},
        headers=world.as_user(world.alice),
    )
    assert chat.status_code == 409, chat.text
    assert "new-design" in chat.json()["detail"]["message"]

    document = (
        "room:\n"
        "  name: Sneaky\n"
        "  description: d\n"
        "  bridge: Switch Console\n"
        "  kind: design\n"
        "  agents: [designer]\n"
    )
    with pytest.raises(ValueError, match="made only by an action"):
        await _as_agent(world, create_room_from_yaml, yaml=document)

    assert await _room_count(world) == 0
