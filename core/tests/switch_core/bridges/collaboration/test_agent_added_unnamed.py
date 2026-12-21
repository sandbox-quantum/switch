"""An agent's own account added to a bridged channel by someone the platform
doesn't name (Zulip says only that the bot was subscribed). The room judges
it as an invite from a chat account nobody linked: an agent anyone may
address there comes in; any other stays out, and the room is offered an
Invite for it, which someone it takes requests from can press."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import Any

from switch_core.addressing import AddressingPolicy, AddressingRule, owner_only_policy
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundAgentJoin
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.invite_offers import invite_offers_in

ROOM = "room-1"
CHANNEL = "chan-1"


def _agent(name: str, policy: AddressingPolicy | None) -> Any:
    return SimpleNamespace(
        id=f"agent-{name}",
        name=name,
        display_name=name.title(),
        owner_id="owner-1",
        addressing_policy=policy.model_dump() if policy is not None else None,
    )


OPEN = _agent("open", None)
OWNERS = _agent("owners", owner_only_policy([]))
ANYONE_HERE = _agent(
    "here", AddressingPolicy(rules=[AddressingRule(rooms=[ROOM], agents=[])])
)
ANYONE_ELSEWHERE = _agent(
    "elsewhere", AddressingPolicy(rules=[AddressingRule(rooms=["room-2"], agents=[])])
)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


def _bridge(
    agent: Any,
    *,
    in_room: bool = False,
    mapped: bool = True,
    frozen: bool = False,
    admin: bool = True,
) -> Any:
    added: list[dict[str, Any]] = []
    noticed: list[tuple[Any, ...]] = []
    posted: list[tuple[Any, ...]] = []
    created: list[dict[str, Any]] = []

    async def get_by_name(session: Any, name: str) -> Any:
        assert name == agent.name
        return agent

    async def get_room(session: Any, room_id: str) -> Any:
        assert room_id == ROOM
        return SimpleNamespace(
            id=ROOM,
            group_id=None,
            frozen_at="2026-12-18T00:00:00Z" if frozen else None,
            archived_at=None,
        )

    async def get_agent_ids(session: Any, room_id: str) -> list[str]:
        return [agent.id] if in_room else []

    async def add_agents_to_room(room_id: str, **kwargs: Any) -> None:
        added.append({"room_id": room_id, **kwargs})

    async def group_of(session: Any, room_id: str) -> None:
        return None

    async def send_admin(*args: Any, **kwargs: Any) -> None:
        noticed.append((args, kwargs))

    async def admin_message(*args: Any, **kwargs: Any) -> None:
        posted.append((args, kwargs))

    async def room_tenant(room_id: str) -> str:
        return "tenant-1"

    async def create_room_for_channel(**kwargs: Any) -> None:
        created.append(kwargs)

    bridge = SimpleNamespace(
        _agent_store=SimpleNamespace(get_by_name=get_by_name),
        _room_store=SimpleNamespace(get=get_room, get_agent_ids=get_agent_ids),
        _session_factory=_Session,
        _bridge_tenant_id="tenant-1",
        _channel_to_room={CHANNEL: (ROOM, "!room:switch.local")} if mapped else {},
        _room_service=SimpleNamespace(add_agents_to_room=add_agents_to_room),
        _adapter=SimpleNamespace(platform_name="Zulip", admin_message=admin_message),
        _invite_resolver=lambda: SimpleNamespace(group_of=group_of),
        _room_tenant=room_tenant,
        _admin_actor=lambda tenant_id: (
            SimpleNamespace(send_admin=send_admin) if admin else None
        ),
        _create_room_for_channel=create_room_for_channel,
        added=added,
        noticed=noticed,
        posted=posted,
        created=created,
    )
    bridge._takes_unnamed_add = partial(CollaborationCore._takes_unnamed_add, bridge)
    return bridge


def _joined(bridge: Any, agent: Any, *, adder_unknown: bool = True) -> None:
    asyncio.run(
        CollaborationCore._handle_agent_joined_channel_locked(
            bridge,
            InboundAgentJoin(
                channel_id=CHANNEL,
                channel_type="channel_public",
                agent_name=agent.name,
                adder_unknown=adder_unknown,
                channel_name="ops",
            ),
        )
    )


def test_an_agent_anyone_may_address_comes_in() -> None:
    bridge = _bridge(OPEN)
    _joined(bridge, OPEN)
    assert bridge.added == [
        {"room_id": ROOM, "agent_names": ["open"], "added_by_kind": "system"}
    ]
    assert bridge.noticed == bridge.posted == []


def test_an_agent_anyone_may_address_in_this_room_comes_in() -> None:
    bridge = _bridge(ANYONE_HERE)
    _joined(bridge, ANYONE_HERE)
    assert [a["agent_names"] for a in bridge.added] == [["here"]]


def test_a_restricted_agent_stays_out_and_the_room_is_offered_an_invite() -> None:
    bridge = _bridge(OWNERS)
    _joined(bridge, OWNERS)
    assert bridge.added == []
    ((args, kwargs),) = bridge.noticed
    transport_room, text = args
    assert transport_room == "!room:switch.local"
    assert "was added to this channel in Zulip" in text
    assert "doesn't say by whom" in text
    assert "@" not in text
    assert kwargs["message_type"] == AdminMessageType.ABSENT_AGENT
    assert kwargs["thread_root_id"] is None
    (offer,) = invite_offers_in(kwargs["extra_content"])
    assert (offer.agent_id, offer.agent_label, offer.message_id) == (
        OWNERS.id,
        "Owners",
        None,
    )


def test_an_agent_open_only_in_another_room_stays_out() -> None:
    bridge = _bridge(ANYONE_ELSEWHERE)
    _joined(bridge, ANYONE_ELSEWHERE)
    assert bridge.added == []
    assert len(bridge.noticed) == 1


def test_an_agent_already_in_the_room_changes_nothing() -> None:
    for agent in (OPEN, OWNERS):
        bridge = _bridge(agent, in_room=True)
        _joined(bridge, agent)
        assert bridge.added == bridge.noticed == bridge.posted == []


def test_a_room_that_takes_no_posts_takes_no_agent_and_says_nothing() -> None:
    for agent in (OPEN, OWNERS):
        bridge = _bridge(agent, frozen=True)
        _joined(bridge, agent)
        assert bridge.added == bridge.noticed == bridge.posted == []


def test_a_channel_with_no_room_gets_none_from_an_unnamed_add() -> None:
    bridge = _bridge(OPEN, mapped=False)
    _joined(bridge, OPEN)
    assert bridge.created == bridge.added == []


def test_without_an_admin_client_the_channel_is_still_told() -> None:
    bridge = _bridge(OWNERS, admin=False)
    _joined(bridge, OWNERS)
    ((args, kwargs),) = bridge.posted
    assert args[0] == CHANNEL and "doesn't say by whom" in args[1]
    assert kwargs == {"message_type": AdminMessageType.ABSENT_AGENT}
    assert bridge.added == []


def test_a_platform_that_names_who_may_add_still_adds_any_agent() -> None:
    bridge = _bridge(OWNERS)
    _joined(bridge, OWNERS, adder_unknown=False)
    assert [a["agent_names"] for a in bridge.added] == [["owners"]]
    assert bridge.noticed == []
