"""Presence for agents run by an agent controller.

A controller-backed agent holds no connection of its own: it is live while its
controller's stream is attached and beating, and every presence reader asks the
controller rather than the connection registry or the heartbeat rows. Switch
knows only whether it is connected and which rooms it is a member of, never
where its sessions are, so it never promises a session for it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_connections import (
    PROTOCOL_VERSION,
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.controller_presence import (
    Binding,
    ControllerTakenOverError,
    StaleGenerationError,
    UnknownControllerConnectionError,
)
from switch_core.bridges.agent.protocol.liveness import HEARTBEAT_TTL_SECONDS
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.bridges.agent.protocol.presence import (
    agents_present_in,
    rooms_occupied,
)
from switch_core.bridges.agent.protocol.statuses import compute_agent_statuses
from switch_core.bridges.agent.protocol.types import AgentStatus
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    RoleLease,
    Room,
    User,
    room_agents,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.recipient import (
    _STARTING_SESSION_MESSAGE,
    AgentRecipient,
    CloudMachineState,
    HeldForWake,
    _GateOutcome,
)
from switch_core.transport import InboundMessage, RoomRef

CONTROLLER = "controller-1"
ROOM = "room-1"
ELSEWHERE = "room-2"


class _NoRows:
    """The heartbeat-row arm. Records every question, answers that nothing is live."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    async def get_live_agent_ids(
        self, _session: Any, agent_ids: list[str], _room_id: str | None
    ) -> set[str]:
        self.asked.append(list(agent_ids))
        return set()

    async def live_agent_ids_by_room(
        self, _session: Any, agent_ids: list[str], _room_ids: list[str]
    ) -> dict[str, set[str]]:
        self.asked.append(list(agent_ids))
        return {}


def _bind(
    registry: AgentConnectionRegistry,
    agent_id: str,
    *,
    running: bool = True,
) -> Binding:
    binding = Binding(
        agent_id=agent_id,
        controller_id=CONTROLLER,
        tenant_id=TENANT_ZERO_ID,
        controller_name="machine",
        running=running,
    )
    registry.controllers.bind(binding)
    return binding


def _go_live(
    registry: AgentConnectionRegistry, *agent_rooms: tuple[str, set[str]]
) -> Any:
    presence = registry.controllers
    conn = presence.open(
        controller_id=CONTROLLER,
        tenant_id=TENANT_ZERO_ID,
        resume_cursors={},
    )
    presence.attach_stream(conn)
    for agent_id, rooms in agent_rooms:
        presence.rooms_read(agent_id, rooms, presence.room_mark())
    return conn


def _lapse(conn: Any) -> None:
    conn.last_beat = time.monotonic() - HEARTBEAT_TTL_SECONDS - 1


def _agent(agent_id: str, connection_model: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=agent_id, integration_profile={"connection_model": connection_model}
    )


@pytest_asyncio.fixture
async def db(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


class TestStatuses:
    async def test_each_connection_model_reads_its_controller(
        self, db: AsyncSession
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "always")
        _bind(registry, "auto")
        _bind(registry, "addressable")
        _bind(registry, "passive")
        rows = _NoRows()
        agents = [
            _agent("always", "always_on"),
            _agent("auto", "auto_session"),
            _agent("addressable", "session_addressable"),
            _agent("passive", "session_passive"),
        ]

        offline = await compute_agent_statuses(db, agents, ROOM, rows, registry)  # type: ignore[arg-type]
        conn = _go_live(
            registry,
            *((agent.id, {ROOM}) for agent in agents),
        )
        online = await compute_agent_statuses(db, agents, ROOM, rows, registry)  # type: ignore[arg-type]
        elsewhere = await compute_agent_statuses(db, agents, ELSEWHERE, rows, registry)  # type: ignore[arg-type]
        _lapse(conn)
        lapsed = await compute_agent_statuses(db, agents, ROOM, rows, registry)  # type: ignore[arg-type]

        assert offline == {
            "always": AgentStatus.DISCONNECTED,
            "auto": AgentStatus.DISCONNECTED,
            "addressable": AgentStatus.DISCONNECTED,
            "passive": AgentStatus.AWAITING_MANUAL_POLL,
        }
        assert online == {
            "always": AgentStatus.LIVE,
            "auto": AgentStatus.LIVE,
            "addressable": AgentStatus.LIVE,
            "passive": AgentStatus.AWAITING_MANUAL_POLL,
        }
        # Connected is connected: no DORMANT or NO_SESSION for any room.
        assert elsewhere == online
        assert lapsed == offline
        # The heartbeat rows were never asked about a controller-backed agent.
        assert all(asked == [] for asked in rows.asked)

    async def test_a_stream_detached_is_not_live_even_while_beating(
        self, db: AsyncSession
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        conn = _go_live(registry, ("auto", {ROOM}))
        registry.controllers.detach_stream(conn, conn.stream_token)

        statuses = await compute_agent_statuses(
            db,
            [_agent("auto", "auto_session")],  # type: ignore[list-item]
            ROOM,
            _NoRows(),  # type: ignore[arg-type]
            registry,
        )
        assert statuses == {"auto": AgentStatus.DISCONNECTED}


class TestTheRegistryAsksTheController:
    def test_presence_questions(self) -> None:
        registry = AgentConnectionRegistry()
        binding = _bind(registry, "agent")
        holder = registry.controllers.holder_id(binding)

        assert not registry.is_live("agent")
        assert not registry.relay_session_command("agent", {"origin": {}})
        assert holder not in registry.live_connection_ids()

        conn = _go_live(registry, ("agent", {ROOM}))

        assert registry.is_live("agent")
        # Switch promises no session for it, wherever it is a member.
        assert not registry.can_spawn_for("agent", ROOM)
        assert not registry.can_spawn_for("agent", ELSEWHERE)
        assert registry.live_in_room("agent", ROOM)
        assert not registry.live_in_room("agent", ELSEWHERE)
        assert registry.live_agent_ids() == {"agent"}
        assert holder in registry.live_connection_ids()
        assert registry.live_connection_count() == 1
        assert rooms_occupied("agent", registry) == {ROOM}
        assert registry.relay_session_command("agent", {"origin": {"roomId": ROOM}})
        assert conn.session_commands == [("agent", {"origin": {"roomId": ROOM}})]

        _lapse(conn)
        assert not registry.is_live("agent")
        assert registry.live_agent_ids() == set()
        assert holder not in registry.live_connection_ids()
        assert rooms_occupied("agent", registry) == set()

    def test_a_move_renames_the_holder_and_owes_the_old_controller_a_detach(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        before = _bind(registry, "agent")
        conn = _go_live(registry, ("agent", {ROOM}))
        moved = Binding(
            agent_id="agent",
            controller_id="controller-2",
            tenant_id=TENANT_ZERO_ID,
            controller_name="machine",
            running=True,
        )
        registry.controllers.bind(moved)

        assert registry.controllers.holder_id(before) != registry.controllers.holder_id(
            moved
        )
        assert conn.detached == {"agent": "unassigned"}
        assert not registry.is_live("agent")

    def test_reopening_fences_the_old_connection(self) -> None:
        registry = AgentConnectionRegistry()
        presence = registry.controllers
        old = presence.open(
            controller_id=CONTROLLER,
            tenant_id=TENANT_ZERO_ID,
            resume_cursors={},
        )
        new = presence.open(
            controller_id=CONTROLLER,
            tenant_id=TENANT_ZERO_ID,
            resume_cursors={},
        )

        assert old.closure is not None and old.closure.code == "taken_over"
        for connection_id, generation, error in (
            (old.id, old.generation, ControllerTakenOverError),
            (new.id, new.generation + 1, StaleGenerationError),
            ("never", 1, UnknownControllerConnectionError),
        ):
            try:
                presence.require(CONTROLLER, connection_id, generation)
            except error:
                continue
            raise AssertionError(f"{connection_id} was not refused with {error}")

    def test_an_unbound_agent_is_the_registrys_as_before(self) -> None:
        registry = AgentConnectionRegistry()
        assert not registry.is_live("direct")
        registry.open(
            agent_id="direct",
            connection_id="c1",
            scope="single",
            delivery_filter="all",
            spawn_capable=False,
            position={OWN_EVENTS: 0},
            declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
            expected_generation=None,
        )
        assert not registry.controllers.is_bound("direct")
        assert registry.is_live("direct")
        assert registry.live_connection_count() == 1


class TestAMachineMoving:
    """A controller whose process shut down reads as connected while it
    reattaches to another (`ControllerPresence.moving`)."""

    async def test_it_is_live_until_its_time_is_up_and_then_told_gone(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "agent")
        presence = registry.controllers
        gone: list[tuple[str, str]] = []
        presence.use_gone_listener(
            lambda tenant, controller: gone.append((tenant, controller))
        )
        presence.held_elsewhere(CONTROLLER, "the-old-process", TENANT_ZERO_ID)
        mark = presence.connection_mark()

        presence.moving(CONTROLLER, TENANT_ZERO_ID, time.monotonic() + 0.2)

        assert presence.connection_changed_since(CONTROLLER, mark)
        assert registry.is_live("agent")
        assert presence.process_holding("agent") is None
        await asyncio.sleep(0.4)
        assert not registry.is_live("agent")
        assert gone == [(TENANT_ZERO_ID, CONTROLLER)]

    async def test_a_reattach_or_a_newer_row_ends_it_and_nothing_is_told(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "agent")
        presence = registry.controllers
        gone: list[tuple[str, str]] = []
        presence.use_gone_listener(
            lambda tenant, controller: gone.append((tenant, controller))
        )

        presence.moving(CONTROLLER, TENANT_ZERO_ID, time.monotonic() + 0.2)
        presence.held_elsewhere(CONTROLLER, "the-new-process", TENANT_ZERO_ID)
        assert registry.is_live("agent")
        presence.moving(CONTROLLER, TENANT_ZERO_ID, time.monotonic() + 0.2)
        # The row says its socket went from where it reattached.
        presence.held_elsewhere(CONTROLLER, None, TENANT_ZERO_ID)
        assert not registry.is_live("agent")

        await asyncio.sleep(0.4)
        assert gone == []


class TestRoleLeases:
    async def test_a_seat_held_by_a_controller_backed_agent_lives_with_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        registry = AgentConnectionRegistry()
        store = RoomRoleStore()
        async with session_factory() as session:
            owner = User(name="lease-owner", email="lease@example.invalid", role="user")
            session.add(owner)
            await session.flush()
            client = Client(
                type="agent", transport_user_id="@lease:test", display_name="lease"
            )
            key = ApiKey(
                type="agent",
                key_hash=uuid.uuid4().hex,
                user_id=owner.id,
                encrypted_key="",
                label="k",
            )
            session.add_all([client, key])
            await session.flush()
            agent = Agent(
                name="lease",
                description="d",
                agent_type="auto_session",
                connector_type="claude_code",
                integration_profile={"connection_model": "auto_session"},
                client_id=client.id,
                api_key_id=key.id,
            )
            room = Room(transport_room_id="!lease:test", name="r", description="d")
            session.add_all([agent, room])
            await session.flush()
            await session.execute(
                insert(room_agents).values(room_id=room.id, agent_id=agent.id)
            )
            role = await store.define_role(
                session, room.id, "reviewer", "review things", exclusive=True
            )
            binding = _bind(registry, agent.id)
            holder = registry.controllers.holder_id(binding)
            conn = _go_live(registry, (agent.id, {room.id}))
            await store.acquire_lease(
                session, role, agent.id, holder, holder, registry.live_connection_ids()
            )
            # Its own renewals have stopped: only its controller keeps it now.
            await session.execute(
                update(RoleLease)
                .where(RoleLease.agent_id == agent.id)
                .values(last_seen_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await session.commit()

            held = await store.get_live_lease(
                session, role.id, registry.live_connection_ids()
            )
            _lapse(conn)
            freed = await store.get_live_lease(
                session, role.id, registry.live_connection_ids()
            )

        assert held is not None and held.agent_id == agent.id
        assert freed is None


@asynccontextmanager
async def _no_session() -> AsyncIterator[object]:
    yield object()


def _client(
    registry: AgentConnectionRegistry,
    agent_id: str,
    cloud_machine: CloudMachineState | None = None,
    host_failure: str | None = None,
    lifted: CloudMachineState | None = None,
    frontend_base_url: str | None = None,
) -> SimpleNamespace:
    async def _unavailable_reply(*_args: Any, **_kwargs: Any) -> str:
        return "offline"

    async def _agent_host_failure(_controller_id: str) -> str | None:
        return host_failure

    woken: list[str] = []
    woken_lifted: list[str] = []

    async def _wake_cloud_machine(controller_id: str) -> CloudMachineState | None:
        woken.append(controller_id)
        return cloud_machine

    async def _wake_lifted_box(controller_id: str) -> CloudMachineState | None:
        # `wake_lifted_machine`: a box only for a lifted pause or turn-off's revoke.
        woken_lifted.append(controller_id)
        return lifted

    async def owner_handle_in(*_args: Any) -> str | None:
        return "owner"

    ns = SimpleNamespace(
        agent=SimpleNamespace(id=agent_id),
        _connections=registry,
        _agent_session_store=_NoRows(),
        _unavailable_reply=_unavailable_reply,
        owner_handle_in=owner_handle_in,
        _wake_cloud_machine=_wake_cloud_machine,
        _wake_lifted_box=_wake_lifted_box,
        _agent_host_failure=_agent_host_failure,
        _cloud_waking_notices=set(),
        woken=woken,
        woken_lifted=woken_lifted,
        tenant_id="t1",
        _frontend_base_url=frontend_base_url,
    )
    ns._agent_settings_url = AgentRecipient._agent_settings_url.__get__(ns)
    ns._is_available = AgentRecipient._is_available.__get__(ns)
    ns._reply_when_unavailable_here = (
        AgentRecipient._reply_when_unavailable_here.__get__(ns)
    )
    ns._controller_unavailable_reply = (
        AgentRecipient._controller_unavailable_reply.__get__(ns)
    )
    ns._controller_host_failed_reply = (
        AgentRecipient._controller_host_failed_reply.__get__(ns)
    )
    return ns


class TestTheAgentClientsReplies:
    async def test_a_stopped_or_offline_agent_is_told_so_before_any_failure_is_read(
        self,
    ) -> None:
        # The owner's switch and the machine come first: a host that gave up
        # on an agent since stopped, or on a machine since gone, says that.
        registry = AgentConnectionRegistry()
        _bind(registry, "auto", running=False)
        _go_live(registry, ("auto", {ROOM}))
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        agent = _agent("auto", "auto_session")
        reply = await _client(
            registry, "auto", host_failure="internal"
        )._reply_when_unavailable_here(object(), agent, meta, "u")
        assert reply is not None and reply.startswith("@owner — you've stopped me")

    async def test_a_connected_agent_is_available_and_no_reply_is_owed(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        conn = _go_live(registry, ("auto", {ROOM}))
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        auto = _client(registry, "auto")
        agent = _agent("auto", "auto_session")

        available = await auto._is_available(object(), agent, ROOM)
        reply = await auto._reply_when_unavailable_here(object(), agent, meta, "@u")
        _lapse(conn)
        lapsed = await auto._reply_when_unavailable_here(object(), agent, meta, "@u")

        assert available is True
        assert reply is None
        assert lapsed is not None
        assert lapsed.startswith(
            "My device, **machine**, is offline or reconnecting to Switch"
        )
        assert "Switch Console" not in lapsed
        assert auto._agent_session_store.asked == []

    async def test_every_session_model_is_available_wherever_it_is_connected(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        models = {
            "always": "always_on",
            "auto": "auto_session",
            "addressable": "session_addressable",
        }
        for agent_id in models:
            _bind(registry, agent_id)
        _go_live(registry, *((agent_id, {ROOM}) for agent_id in models))

        for agent_id, model in models.items():
            client = _client(registry, agent_id)
            agent = _agent(agent_id, model)
            assert await client._is_available(object(), agent, ROOM), agent_id
            assert await client._is_available(object(), agent, ELSEWHERE), agent_id

    async def test_a_passive_agent_is_never_promised_a_session(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "passive")
        _go_live(registry, ("passive", {ROOM}))
        client = _client(registry, "passive")
        agent = _agent("passive", "session_passive")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )

        assert not await client._is_available(object(), agent, ROOM)
        assert (
            await client._reply_when_unavailable_here(object(), agent, meta, "u")
            is None
        )

    async def test_a_stopped_agent_is_told_as_stopped(self, db: AsyncSession) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto", running=False)
        _bind(registry, "always", running=False)
        _go_live(registry, ("auto", {ROOM}), ("always", {ROOM}))
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(registry, "auto")
        agent = _agent("auto", "auto_session")

        available = await client._is_available(object(), agent, ROOM)
        reply = await client._reply_when_unavailable_here(object(), agent, meta, "u")
        statuses = await compute_agent_statuses(
            db,
            [agent, _agent("always", "always_on")],  # type: ignore[list-item]
            ROOM,
            _NoRows(),  # type: ignore[arg-type]
            registry,
        )

        assert available is False
        assert reply is not None
        assert reply.startswith("@owner — you've stopped me")
        assert "and @u needs me" in reply
        assert statuses == {
            "auto": AgentStatus.DISCONNECTED,
            "always": AgentStatus.DISCONNECTED,
        }
        assert not registry.is_live("auto")
        assert rooms_occupied("auto", registry) == set()
        assert not registry.relay_session_command("auto", {"origin": {"roomId": ROOM}})

        registry.controllers.bind(
            Binding(
                agent_id="auto",
                controller_id=CONTROLLER,
                tenant_id=TENANT_ZERO_ID,
                controller_name="machine",
                running=True,
            )
        )
        assert await client._is_available(object(), agent, ROOM)
        assert not registry.can_spawn_for("auto", ROOM)
        assert (
            await client._reply_when_unavailable_here(object(), agent, meta, "u")
            is None
        )

    async def test_a_sleeping_box_says_it_is_back_within_seconds(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        agent = _agent("auto", "auto_session")
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="stopped",
                revision=4,
                owner_stopped=False,
                admin_stopped=False,
                box=True,
            ),
        )

        assert await client._reply_when_unavailable_here(
            object(), agent, meta, "u"
        ) == (
            "My device, **machine**, was asleep and is starting now. I'll pick "
            "this up as soon as it's back, within a few seconds."
        )

    async def test_a_sleeping_cloud_machine_is_woken_and_says_so_once(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        agent = _agent("auto", "auto_session")
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="stopped", revision=4, owner_stopped=False, admin_stopped=False
            ),
        )

        first = await client._reply_when_unavailable_here(object(), agent, meta, "u")
        again = await client._reply_when_unavailable_here(object(), agent, meta, "u")

        assert first == (
            "My device, **machine**, was asleep and is starting now. I'll pick "
            "this up as soon as it's back, usually within a few minutes."
        )
        assert again is None

    async def test_a_cloud_machine_its_owner_stopped_stays_stopped(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="stopped", revision=4, owner_stopped=True, admin_stopped=False
            ),
        )
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply == (
            "My device, **machine**, is stopped, so I can't answer. My owner "
            "(@owner) can start it again in Switch Console."
        )

    async def test_a_hosted_box_switch_cant_reach_says_so_in_the_status_words(
        self,
    ) -> None:
        """The same `cant_reach` words the owner's Console shows, for a hosted
        box only; an agent on its owner's own machine keeps naming its machine."""
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="error",
                revision=4,
                owner_stopped=False,
                admin_stopped=False,
                box=True,
            ),
        )
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply == (
            "I can't reach my cloud right now, and Switch is on it. If I haven't "
            "answered in a few minutes, send this again."
        )

    async def test_a_v1_machine_in_error_keeps_upstreams_offline_line(self) -> None:
        """The box-cluster switch (sweep row 2): with a box cluster too, a v1 machine in error
        reads offline, as before boxes; only a box gets the `cant_reach` words."""
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="error", revision=4, owner_stopped=False, admin_stopped=False
            ),
        )
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply is not None
        assert reply.startswith("My device, **machine**, is offline or reconnecting")

    async def test_a_cloud_machine_an_administrator_stopped_names_them(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry,
            "auto",
            CloudMachineState(
                state="error", revision=4, owner_stopped=False, admin_stopped=True
            ),
        )
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply == (
            "My device, **machine**, was stopped by a server administrator, so "
            "I can't answer until they release it."
        )

    async def test_an_offline_or_removed_machine_is_named_not_console(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(registry, "auto")
        agent = _agent("auto", "auto_session")

        never_connected = await client._reply_when_unavailable_here(
            object(), agent, meta, "u"
        )
        registry.controllers.revoke_controller(CONTROLLER)
        removed = await client._reply_when_unavailable_here(object(), agent, meta, "u")

        assert never_connected == (
            "My device, **machine**, is offline or reconnecting to Switch, so "
            "I can't answer right now. If I haven't answered once it's back, "
            "address me again. If it stays offline, my owner (@owner) needs to "
            "check it."
        )
        assert removed.startswith(
            "@owner — my device, **machine**, has been removed from Switch"
        )
        assert "move me to another device" in removed

    async def test_a_removed_machine_links_to_where_its_device_is_changed(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        registry.controllers.revoke_controller(CONTROLLER)
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry, "auto", frontend_base_url="https://switch.example.com"
        )
        removed = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert removed == (
            "@owner — my device, **machine**, has been removed from Switch, so "
            "nothing runs me. My owner has to [move me to another device]"
            "(https://switch.example.com/agents/auto?workspace=t1&section=settings) "
            "to bring me back."
        )

    async def test_a_lifted_blocks_revoked_box_controller_wakes_the_box(
        self,
    ) -> None:
        """A pause revoked the box's controller; after the resume a message
        wakes the box, which enrols again as a new controller. The revoked one
        stays revoked, and the room hears the waking line once."""
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        registry.controllers.revoke_controller(CONTROLLER)
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        agent = _agent("auto", "auto_session")
        client = _client(
            registry,
            "auto",
            lifted=CloudMachineState(
                state="stopped",
                revision=5,
                owner_stopped=False,
                admin_stopped=False,
                starting=True,
            ),
        )

        first = await client._reply_when_unavailable_here(object(), agent, meta, "u")
        again = await client._reply_when_unavailable_here(object(), agent, meta, "u")

        assert first == (
            "My device, **machine**, was asleep and is starting now. I'll pick "
            "this up as soon as it's back, usually within a few minutes."
        )
        assert again is None
        # Only the lifted-block wake is asked, never the ordinary one.
        assert client.woken_lifted == [CONTROLLER, CONTROLLER]
        assert client.woken == []
        # Nothing brings the revoked controller back: the box enrols a new one.
        assert registry.controllers.is_revoked(CONTROLLER)

    @pytest.mark.parametrize(
        "machine",
        [
            # A paused or turned-off owner: `wake_controller_machine` refuses, the box stays asleep.
            CloudMachineState(
                state="stopped",
                revision=5,
                owner_stopped=False,
                admin_stopped=False,
                starting=False,
            ),
            CloudMachineState(
                state="error",
                revision=5,
                owner_stopped=False,
                admin_stopped=False,
                starting=True,
            ),
            CloudMachineState(
                state="stopped",
                revision=5,
                owner_stopped=True,
                admin_stopped=False,
                starting=False,
            ),
            # Any other revoke (the owner's removal, a replaced or revived controller), an own
            # machine or a removed box: `wake_lifted_machine` gives nothing.
            None,
        ],
    )
    async def test_a_revoked_controller_that_cant_wake_is_still_removed(
        self, machine: CloudMachineState | None
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        registry.controllers.revoke_controller(CONTROLLER)
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(registry, "auto", lifted=machine)
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply is not None and reply.startswith(
            "@owner — my device, **machine**, has been removed from Switch"
        )
        assert client._cloud_waking_notices == set()

    async def test_a_revoked_controllers_box_an_administrator_stopped_names_them(
        self,
    ) -> None:
        """A pause revoked the box's controller and was lifted, but an
        administrator holds the box stopped: the room hears that, not that the
        device was removed."""
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        registry.controllers.revoke_controller(CONTROLLER)
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(
            registry,
            "auto",
            lifted=CloudMachineState(
                state="stopped",
                revision=5,
                owner_stopped=False,
                admin_stopped=True,
                box=True,
            ),
        )
        reply = await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )
        assert reply == (
            "My device, **machine**, was stopped by a server administrator, so "
            "I can't answer until they release it."
        )

    async def test_an_always_on_agent_is_available_while_its_controller_is(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "always")
        client = _client(registry, "always")
        agent = _agent("always", "always_on")

        assert not await client._is_available(object(), agent, ROOM)
        conn = _go_live(registry, ("always", {ROOM}))
        assert await client._is_available(object(), agent, ROOM)
        _lapse(conn)
        assert not await client._is_available(object(), agent, ROOM)


class _Sent:
    def __init__(self) -> None:
        self.bodies: list[str] = []

    async def __call__(self, _room_id: str, body: str, **_kwargs: object) -> str:
        self.bodies.append(body)
        return "$sent"


def _addressing_client(
    registry: AgentConnectionRegistry,
    agent_id: str,
    connection_model: str,
    host_failure: str | None = None,
) -> tuple[SimpleNamespace, _Sent, list[str]]:
    """An agent recipient deciding a message addressed to it in ROOM, its
    availability and replies the real ones over `registry`."""
    meta = SimpleNamespace(
        room_id=ROOM,
        name="Room",
        bridge_id=None,
        channel_type="channel_private",
        agent_greeting=None,
    )
    sent = _Sent()
    enqueued: list[str] = []

    async def _addressed(*_args: Any) -> bool:
        return True

    async def _fresh_agent(_session: object) -> SimpleNamespace:
        return ns.agent

    async def _gate_addressed(*_args: Any) -> _GateOutcome:
        return _GateOutcome(addressed=True, refusal=None)

    ns = _client(registry, agent_id, host_failure=host_failure)
    ns.agent = SimpleNamespace(
        id=agent_id,
        name="reviewer",
        integration_profile={"connection_model": connection_model},
    )
    ns.session_factory = _no_session
    ns._meta = meta
    ns._room = RoomRef(room_id="!room:test")
    ns._addressed_without_lookup = lambda _event, _meta: True
    ns._compute_addressed = _addressed
    ns._fresh_agent = _fresh_agent
    ns._gate_addressed = _gate_addressed

    async def _sender_role(*_args: Any) -> str | None:
        return None

    ns._sender_role = _sender_role
    ns._mid_turn_delivery = lambda: "steer"

    async def _no_notice(*_args: Any) -> None:
        return None

    ns._switch_notice = _no_notice

    async def _still_here(_row: object) -> bool:
        return True  # still a member of ROOM, so its replies are posted

    ns._still_here = _still_here
    ns._report_addressed = lambda *_a, **_k: None
    ns._triggered_by_auto_reply = AgentRecipient._triggered_by_auto_reply
    ns.actor = SimpleNamespace(send_message=sent)

    ns.tenant_id = TENANT_ZERO_ID
    ns.enqueued = enqueued
    ns._sender_handle = AgentRecipient._sender_handle.__get__(ns)
    ns._post_auto_reply = AgentRecipient._post_auto_reply.__get__(ns)
    ns._after_message = AgentRecipient._after_message.__get__(ns)
    ns._unavailable_now = AgentRecipient._unavailable_now.__get__(ns)
    ns._post_unavailable = AgentRecipient._post_unavailable.__get__(ns)
    return ns, sent, enqueued


async def _deliver(client: SimpleNamespace, event: InboundMessage) -> None:
    """Decide the message for the agent as the router does: what is stored
    for it is recorded, and what it is left to say is said."""
    delivery = await AgentRecipient.decide_message(client, None, event)  # type: ignore[arg-type]
    if delivery.own_event is not None:
        client.enqueued.append(delivery.own_event(event).event.payload.message_id)
    if delivery.after is not None:
        await delivery.after(event)


def _addressing(message_id: str) -> InboundMessage:
    return InboundMessage(
        room_id="!room:test",
        event_id=message_id,
        sender="@someone:test",
        timestamp=0,
        content={"sender_name": "someone"},
        body="@reviewer can you look at this",
        sender_name="someone",
        thread_root_id=None,
    )


class TestAddressingAControllerBackedAgent:
    """What the room sees when someone addresses an agent its controller runs."""

    async def test_a_connected_agent_gets_the_message_and_switch_says_nothing(
        self,
    ) -> None:
        for model in ("auto_session", "session_addressable", "always_on"):
            registry = AgentConnectionRegistry()
            _bind(registry, "agent")
            _go_live(registry, ("agent", {ROOM}))
            client, sent, enqueued = _addressing_client(registry, "agent", model)

            await _deliver(client, _addressing("$asked"))

            assert enqueued == ["$asked"], model
            assert sent.bodies == [], model

    async def test_a_connected_agent_whose_host_gave_up_still_tells_the_room(
        self,
    ) -> None:
        # The machine is online, so the agent counts as live, but its
        # controller reports the host failed ("Agent host failed too often; it
        # stays down until restarted", Step 5). The room is told, not left silent.
        for model in ("auto_session", "session_addressable", "always_on"):
            registry = AgentConnectionRegistry()
            _bind(registry, "agent")
            _go_live(registry, ("agent", {ROOM}))
            client, sent, enqueued = _addressing_client(
                registry, "agent", model, host_failure="internal"
            )

            await _deliver(client, _addressing("$asked"))

            assert enqueued == ["$asked"], model
            assert len(sent.bodies) == 1, model
            assert "I stopped after failing to start several times" in sent.bodies[0]
            assert "can restart me from Your Agents in Switch Console" in sent.bodies[0]

    async def test_a_disconnected_agent_gets_the_not_connected_reply(self) -> None:
        cases = {
            "offline": "My device, **machine**, is offline or reconnecting",
            "stopped": "@owner — you've stopped me",
            "removed": "@owner — my device, **machine**, has been removed",
        }
        for case, expected in cases.items():
            registry = AgentConnectionRegistry()
            _bind(registry, "agent", running=case != "stopped")
            if case == "stopped":
                _go_live(registry, ("agent", {ROOM}))
            if case == "removed":
                registry.controllers.revoke_controller(CONTROLLER)
            client, sent, enqueued = _addressing_client(
                registry, "agent", "auto_session"
            )

            await _deliver(client, _addressing("$asked"))

            assert len(sent.bodies) == 1, case
            assert expected in sent.bodies[0], (case, sent.bodies[0])
            assert _STARTING_SESSION_MESSAGE not in sent.bodies[0]
            assert enqueued == ["$asked"], case


class TestMembership:
    """While connected, a controller-backed agent is in every room it belongs to."""

    def test_present_and_occupied_follow_membership_while_live(self) -> None:
        registry = AgentConnectionRegistry()
        presence = registry.controllers
        _bind(registry, "agent")
        _bind(registry, "other")
        _go_live(registry, ("agent", {ROOM, ELSEWHERE}), ("other", {ROOM}))

        assert agents_present_in(["agent", "other"], ROOM, registry) == {
            "agent",
            "other",
        }
        assert agents_present_in(["agent", "other"], ELSEWHERE, registry) == {"agent"}
        assert rooms_occupied("agent", registry) == {ROOM, ELSEWHERE}
        assert rooms_occupied("other", registry) == {ROOM}

        presence.room_left("agent", ELSEWHERE)
        assert rooms_occupied("agent", registry) == {ROOM}
        presence.room_joined("other", ELSEWHERE)
        assert agents_present_in(["other"], ELSEWHERE, registry) == {"other"}
        presence.unbind("agent", "unassigned")
        assert presence.rooms("agent") == set()
        assert presence.live_rooms("agent") == set()

    def test_rooms_read_keep_what_a_join_or_leave_since_made_them(self) -> None:
        """Rooms read from the memberships before a join or a leave here
        are older than it: the room it changed keeps what it made it."""
        registry = AgentConnectionRegistry()
        presence = registry.controllers
        _bind(registry, "agent")
        _go_live(registry, ("agent", {ROOM}))
        mark = presence.room_mark()
        presence.room_left("agent", ROOM)
        presence.room_joined("agent", ELSEWHERE)

        presence.rooms_read("agent", {ROOM, "third"}, mark)

        assert presence.rooms("agent") == {ELSEWHERE, "third"}

    def test_the_read_that_began_last_wins_whichever_finishes_first(
        self,
    ) -> None:
        """Two reads of the agent's memberships: the older found it in the
        room, the newer did not. In either order of finishing, the newer
        read's answer is kept."""
        for older_first in (True, False):
            registry = AgentConnectionRegistry()
            presence = registry.controllers
            _bind(registry, "agent")
            _go_live(registry, ("agent", set()))
            older = presence.room_mark()
            newer = presence.room_mark()
            reads = [(older, True), (newer, False)]
            for mark, member in reads if older_first else reversed(reads):
                presence.room_read("agent", ROOM, member=member, mark=mark)

            assert presence.rooms("agent") == set(), older_first

    def test_a_join_or_leave_while_the_rooms_are_read_at_attach_is_kept(
        self,
    ) -> None:
        """The attach reads the agent's rooms before any are kept for it. A
        join and a leave committed here meanwhile are newer than that read,
        and settle their rooms whether or not the read saw them."""
        registry = AgentConnectionRegistry()
        presence = registry.controllers
        _bind(registry, "agent")
        mark = presence.room_mark()
        presence.room_joined("agent", ROOM)
        presence.room_joined("agent", "unread")
        presence.room_left("agent", ELSEWHERE)

        presence.rooms_read("agent", {ROOM, ELSEWHERE, "third"}, mark)

        assert presence.rooms("agent") == {ROOM, "unread", "third"}

    def test_lapse_detach_and_revoke_take_it_out_of_every_room(self) -> None:
        registry = AgentConnectionRegistry()
        presence = registry.controllers
        _bind(registry, "agent")
        conn = _go_live(registry, ("agent", {ROOM}))

        _lapse(conn)
        assert rooms_occupied("agent", registry) == set()
        assert agents_present_in(["agent"], ROOM, registry) == set()

        conn = _go_live(registry, ("agent", {ROOM}))
        assert rooms_occupied("agent", registry) == {ROOM}
        presence.detach_stream(conn, conn.stream_token)
        assert rooms_occupied("agent", registry) == set()
        presence.attach_stream(conn)
        assert rooms_occupied("agent", registry) == {ROOM}

        presence.revoke_controller(CONTROLLER)
        assert rooms_occupied("agent", registry) == set()
        # Still a member: membership is not presence.
        assert presence.rooms("agent") == {ROOM}

    async def test_a_role_holder_is_here_only_while_connected_and_a_member(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        registry = AgentConnectionRegistry()
        store = RoomRoleStore()
        async with session_factory() as session:
            owner = User(name="holder", email="holder@example.invalid", role="user")
            session.add(owner)
            await session.flush()
            client = Client(
                type="agent", transport_user_id="@holder:test", display_name="holder"
            )
            key = ApiKey(
                type="agent",
                key_hash=uuid.uuid4().hex,
                user_id=owner.id,
                encrypted_key="",
                label="k",
            )
            session.add_all([client, key])
            await session.flush()
            agent = Agent(
                name="holder",
                description="d",
                agent_type="auto_session",
                connector_type="claude_code",
                integration_profile={"connection_model": "auto_session"},
                client_id=client.id,
                api_key_id=key.id,
            )
            here = Room(transport_room_id="!here:test", name="here", description="d")
            there = Room(transport_room_id="!there:test", name="there", description="d")
            session.add_all([agent, here, there])
            await session.flush()
            for room in (here, there):
                await session.execute(
                    insert(room_agents).values(room_id=room.id, agent_id=agent.id)
                )
            role = await store.define_role(
                session, here.id, "reviewer", "review", exclusive=True
            )
            binding = _bind(registry, agent.id)
            holder = registry.controllers.holder_id(binding)
            _go_live(registry, (agent.id, {here.id, there.id}))
            await store.acquire_lease(
                session, role, agent.id, holder, holder, registry.live_connection_ids()
            )
            await session.commit()

            protocol = object.__new__(AgentCore)
            protocol.connections = registry
            protocol.room_role_store = store
            protocol.agent_store = AgentStore()
            protocol.room_store = RoomStore()

            async def holders() -> list[dict[str, Any]]:
                [entry] = await protocol._build_role_entries(
                    session, here.id, agent.id, [role], truncate=True
                )
                return list(entry["held_by"])

            member_here = await holders()
            registry.controllers.room_left(agent.id, here.id)
            left_here = await holders()

        assert member_here == [
            {"name": "holder", "present_here": True, "session_room": None}
        ]
        # Not a member here any more, and where else it works is not known.
        assert left_here == [
            {"name": "holder", "present_here": False, "session_room": None}
        ]


def test_only_a_failed_host_counts_as_given_up_not_a_crashed_one() -> None:
    from switch_core.delivery.recipient import _host_failure_reason

    # The entry the controller sends for the Step 5 failure (status.ts, failure.json).
    gave_up = {
        "agent_id": "auto",
        "process": "failed",
        "attached": False,
        "reason": "internal",
        "detail": "The shared SDK watcher is already running.",
    }
    assert _host_failure_reason(gave_up) == "internal"
    assert (
        _host_failure_reason({**gave_up, "reason": "invalid_credential"})
        == "invalid_credential"
    )
    for process in ("crashed", "running", "starting", "pending", "stopped", "stopping"):
        assert _host_failure_reason({**gave_up, "process": process}) is None
    assert _host_failure_reason(None) is None


class TestWhatIsHeldForAWake:
    """Which unavailable replies hold the message as owed to the agent
    (`wake_deliveries`): only a box that is starting for it. A paused,
    turned-off, stopped or broken box isn't woken, so nothing is held and the
    room gets the line it always did; an agent on its owner's own computer or
    on a v1 machine is as it was."""

    @pytest.mark.parametrize(
        ("machine", "held"),
        [
            (
                CloudMachineState(
                    state="stopped",
                    revision=4,
                    owner_stopped=False,
                    admin_stopped=False,
                    starting=True,
                    box=True,
                    machine_id="m1",
                ),
                True,
            ),
            # Reconnecting: up, but its controller's stream isn't.
            (
                CloudMachineState(
                    state="ready",
                    revision=4,
                    owner_stopped=False,
                    admin_stopped=False,
                    starting=True,
                    box=True,
                    machine_id="m1",
                ),
                True,
            ),
            # A v1 machine: frozen, as before.
            (
                CloudMachineState(
                    state="stopped",
                    revision=4,
                    owner_stopped=False,
                    admin_stopped=False,
                    starting=True,
                    box=False,
                ),
                False,
            ),
            # Its owner stopped it: told so, never woken.
            (
                CloudMachineState(
                    state="stopped",
                    revision=4,
                    owner_stopped=True,
                    admin_stopped=False,
                    box=True,
                ),
                False,
            ),
            # Turned off by an admin: told so, never woken.
            (
                CloudMachineState(
                    state="stopped",
                    revision=4,
                    owner_stopped=False,
                    admin_stopped=True,
                    box=True,
                ),
                False,
            ),
            # Can't be reached: told so.
            (
                CloudMachineState(
                    state="error",
                    revision=4,
                    owner_stopped=False,
                    admin_stopped=False,
                    starting=True,
                    box=True,
                ),
                False,
            ),
            # The owner's own computer.
            (None, False),
        ],
    )
    async def test_only_a_box_starting_for_the_message_holds_it(
        self, machine: CloudMachineState | None, held: bool
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        client = _client(registry, "auto", machine)
        client._held_for_wake = None

        await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )

        if held:
            assert client._held_for_wake == HeldForWake(CONTROLLER, machine)
        else:
            assert client._held_for_wake is None

    async def test_a_box_woken_once_a_pause_is_lifted_holds_it(self) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        registry.controllers.revoke_controller(CONTROLLER)
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        lifted = CloudMachineState(
            state="stopped",
            revision=5,
            owner_stopped=False,
            admin_stopped=False,
            starting=True,
            box=True,
            machine_id="m1",
        )
        client = _client(registry, "auto", lifted=lifted)
        client._held_for_wake = None

        await client._reply_when_unavailable_here(
            object(), _agent("auto", "auto_session"), meta, "u"
        )

        assert client._held_for_wake == HeldForWake(CONTROLLER, lifted)

    async def test_the_second_message_while_it_wakes_is_held_too_but_not_announced(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        _bind(registry, "auto")
        meta = SimpleNamespace(
            room_id=ROOM, name="Room", bridge_id=None, agent_greeting=None
        )
        machine = CloudMachineState(
            state="stopped",
            revision=4,
            owner_stopped=False,
            admin_stopped=False,
            starting=True,
            box=True,
        )
        client = _client(registry, "auto", machine)
        agent = _agent("auto", "auto_session")

        client._held_for_wake = None
        first = await client._reply_when_unavailable_here(object(), agent, meta, "u")
        client._held_for_wake = None
        second = await client._reply_when_unavailable_here(object(), agent, meta, "u")

        assert first is not None and second is None
        assert client._held_for_wake is not None
