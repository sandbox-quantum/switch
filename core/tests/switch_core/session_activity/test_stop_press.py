"""A press on a turn's Stop control, relayed to the session as `!interrupt` would be."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.protocol.agent_connections import (
    PROTOCOL_VERSION,
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.session.renderers import INTERRUPT_ACTION
from switch_core.db.models import Agent
from switch_core.db.stores.agent_store import AgentStore
from switch_core.session_activity.publisher import StopTarget
from switch_core.telemetry.attribution import chat_account_key
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.tenant_context import current_tenant_id
from tests.telemetry_records import recording_telemetry

from .conftest import AGENT, make_room

SESSION = "session-demo"
STATUS_POST = "1700000000.0005"


class Publisher:
    def __init__(self, target: StopTarget | None) -> None:
        self.target = target

    async def stop_target(self, channel_id: str, ref: str) -> StopTarget | None:
        return self.target if ref == STATUS_POST else None


class Platform:
    draws_status_on_posts = False

    def __init__(self) -> None:
        self.told: list[str] = []

    async def tell_actor(self, channel_id, actor_ref, actor_name, thread_ref, text):
        self.told.append(text)

    @classmethod
    def unlinkable_account_reason(cls, external_user_id: str) -> str | None:
        return None


def _watching(registry: AgentConnectionRegistry):
    conn = registry.open(
        agent_id=AGENT,
        connection_id="watcher",
        scope="all",
        delivery_filter="addressed",
        spawn_capable=False,
        position={OWN_EVENTS: 0},
        declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
        expected_generation=None,
    )
    conn.stream_attached = True
    return conn


@pytest.fixture
async def room(session_factory, people) -> str:
    async with session_factory() as db, db.begin():
        return await make_room(db, member=AGENT)


def _bridge(service, registry, target, mxid) -> tuple[CollaborationCore, Platform]:
    bridge = CollaborationCore.__new__(CollaborationCore)
    platform = Platform()
    bridge._bridge_id = "bridge-1"
    bridge._bridge_type = "slack"
    bridge._adapter = platform  # type: ignore[assignment]
    bridge._activity_publisher = Publisher(target)  # type: ignore[assignment]
    bridge._session_activity_service = service
    bridge._connections = registry
    bridge._session_factory = service._sessions
    bridge._bridge_tenant_id = current_tenant_id()
    bridge._agent_store = AgentStore()

    async def identify(_actor) -> str | None:
        return mxid

    bridge._identify_actor = identify  # type: ignore[method-assign]
    return bridge, platform


def _press(turn_id: str = "turn-1", message_ref: str = STATUS_POST):
    return InboundInteraction(
        channel_id="C1",
        sender_id="U1",
        sender_name="person",
        sender_display_name="person",
        action_id=INTERRUPT_ACTION,
        value=turn_id,
        message_ref=message_ref,
    )


def _target(
    room: str, running: str | None = "turn-1", *, can_show: bool = True
) -> StopTarget:
    return StopTarget(
        agent_id=AGENT,
        session_id=SESSION,
        room_id=room,
        thread_id="sw_asked",
        running_turn_id=running,
        status_can_show=can_show,
    )


async def test_a_press_is_relayed_to_the_session_as_an_interrupt(service, people, room):
    registry = AgentConnectionRegistry()
    conn = _watching(registry)
    bridge, platform = _bridge(service, registry, _target(room), people.owner)

    await bridge._handle_inbound_interaction(_press())
    await bridge._handle_inbound_interaction(_press())

    first, again = conn.session_commands
    assert first == again
    assert first["sessionId"] == SESSION
    assert first["epoch"] == "current"
    assert first["body"] == {"type": "turn.interrupt", "turnId": "current"}
    assert first["origin"] == {
        "surface": "slack",
        "actorId": people.owner,
        "roomId": room,
        "threadId": "sw_asked",
        "messageId": None,
    }
    assert "asked the agent to stop" in platform.told[0]


@pytest.mark.parametrize("linked", [True, False])
async def test_a_press_is_counted_as_the_person_who_pressed_it(
    service, people, room, linked
):
    """As the Switch account the presser's chat account is linked to, if one
    is, and always by that chat account, never by its Switch identity."""
    registry = AgentConnectionRegistry()
    _watching(registry)
    bridge, _ = _bridge(service, registry, _target(room), people.owner)
    telemetry, sink = recording_telemetry()
    bridge._telemetry = telemetry

    async def linked_person(external_user_id: str) -> str | None:
        assert external_user_id == "U1"
        return people.owner if linked else None

    bridge._linked_person = linked_person  # type: ignore[method-assign]

    await bridge._handle_inbound_interaction(_press())

    assert sink.events("session_control") == [
        {"action": "interrupt", "via": "room", "all_agents": False}
    ]
    (record,) = sink.sent
    assert record.properties["source"] == "messaging_app"
    pseudonyms = Pseudonyms(bytes(32))
    chat_device = pseudonyms.chat_device_id(chat_account_key("bridge-1", "U1"))
    if linked:
        assert record.identity == {
            "user_id": pseudonyms.of(people.owner).user_id,
            "switch_trust.client_id": chat_device,
        }
    else:
        assert record.identity == {"switch_trust.client_id": chat_device}


async def test_a_press_naming_a_turn_that_is_no_longer_running_is_refused(
    service, people, room
):
    registry = AgentConnectionRegistry()
    conn = _watching(registry)
    bridge, platform = _bridge(service, registry, _target(room, "turn-2"), people.owner)
    await bridge._handle_inbound_interaction(_press("turn-1"))
    assert conn.session_commands == []
    assert platform.told == [
        "The agent had already finished that work, so nothing was stopped."
    ]


async def test_someone_who_may_not_address_the_agent_cannot_stop_it(
    service, session_factory, people, room
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    registry = AgentConnectionRegistry()
    conn = _watching(registry)
    bridge, platform = _bridge(service, registry, _target(room), people.stranger)
    await bridge._handle_inbound_interaction(_press())
    assert conn.session_commands == []
    assert platform.told == [
        "You can't stop this agent: only people allowed to give it "
        "instructions in this room can."
    ]


@pytest.mark.parametrize(
    ("target", "mxid", "said"),
    [
        (None, "@someone:test", "nothing running here to stop"),
        ("room", None, "couldn't match your account to this channel"),
    ],
)
async def test_a_press_nothing_resolves_says_why(service, room, target, mxid, said):
    registry = AgentConnectionRegistry()
    conn = _watching(registry)
    resolved = _target(room) if target == "room" else None
    bridge, platform = _bridge(service, registry, resolved, mxid)
    await bridge._handle_inbound_interaction(_press())
    assert conn.session_commands == []
    assert said in platform.told[0]


async def test_a_press_with_no_controller_attached_says_so(service, people, room):
    bridge, platform = _bridge(
        service, AgentConnectionRegistry(), _target(room), people.owner
    )
    await bridge._handle_inbound_interaction(_press())
    assert platform.told == [
        "The agent isn't connected to Switch right now, so it couldn't be told to stop."
    ]


@pytest.mark.parametrize(
    "said", ["TURN_NOT_RUNNING", "NOT_AUTHORIZED", "session", "controller"]
)
async def test_what_a_refused_press_says_carries_no_internal_terms(
    service, session_factory, people, room, said
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    told: list[str] = []
    for target, mxid, registry in [
        (_target(room, "turn-2"), people.owner, AgentConnectionRegistry()),
        (_target(room), people.stranger, AgentConnectionRegistry()),
        (None, people.owner, AgentConnectionRegistry()),
        (_target(room), None, AgentConnectionRegistry()),
        (_target(room), people.owner, AgentConnectionRegistry()),
    ]:
        bridge, platform = _bridge(service, registry, target, mxid)
        await bridge._handle_inbound_interaction(_press())
        told.extend(platform.told)
    assert len(told) == 5
    assert not any(said in text for text in told)


async def test_where_the_status_is_on_the_agents_posts_a_stop_says_nothing(
    service, people, room
):
    """The status shows the turn stopping, or already over; a private note
    would only repeat it."""
    registry = AgentConnectionRegistry()
    conn = _watching(registry)
    told: list[str] = []
    for target, turn_id in [
        (_target(room), "turn-1"),
        (_target(room, "turn-2"), "turn-1"),
        (None, "turn-1"),
    ]:
        bridge, platform = _bridge(service, registry, target, people.owner)
        platform.draws_status_on_posts = True
        await bridge._handle_inbound_interaction(_press(turn_id))
        told.extend(platform.told)
    assert len(conn.session_commands) == 1
    assert told == []


async def test_where_the_status_is_on_the_agents_posts_a_refusal_is_still_said(
    service, people, room
):
    bridge, platform = _bridge(
        service, AgentConnectionRegistry(), _target(room), people.owner
    )
    platform.draws_status_on_posts = True
    await bridge._handle_inbound_interaction(_press())
    assert platform.told == [
        "The agent isn't connected to Switch right now, so it couldn't be told to stop."
    ]


@pytest.mark.parametrize(
    ("running", "said"),
    [
        ("turn-1", "asked the agent to stop"),
        ("turn-2", "already finished that work"),
    ],
)
async def test_where_the_status_cannot_be_redrawn_a_stop_is_still_said(
    service, people, room, running, said
):
    """Slack holding updates back, or refusing to let the post be edited:
    the status would not change, so without a note the button looks broken."""
    registry = AgentConnectionRegistry()
    _watching(registry)
    bridge, platform = _bridge(
        service, registry, _target(room, running, can_show=False), people.owner
    )
    platform.draws_status_on_posts = True
    await bridge._handle_inbound_interaction(_press())
    [note] = platform.told
    assert said in note
