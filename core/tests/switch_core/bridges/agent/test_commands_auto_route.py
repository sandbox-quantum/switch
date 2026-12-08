"""`!auto-route`: an alias setting a room's routing to Auto-route or
Follow-ups, and the room's triage agent, against real Postgres."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import (
    COMMANDS_BY_NAME,
    _cmd_auto_route,
    _cmd_help,
)
from switch_core.bridges.collaboration.own_app_setup import slack_manifest
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    DecisionSettings,
    Room,
    TenantMember,
    User,
    room_agents,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.room_store import AUTO_ROUTE_FALLBACK_KEY, RoomStore
from switch_core.decision.routing import (
    AUTO_ROUTE_ON_KEY,
    ROUTING_KEY,
    RoomRouting,
    RoutingMode,
    room_routing_in,
)
from switch_core.decision.settings import DecisionAvailability, ServerDefault
from switch_core.delivery.addressing import SenderPrincipal
from switch_core.transport import RoomRef


async def _older_releases_none(
    store: DecisionSettingsStore, session: AsyncSession, tenant_id: str
) -> DecisionSettings:
    """A workspace an older release turned auto-route off in (AI agent) (`none`), as
    the store reads it before the migration rewrites it: the CHECK keeps the
    value out of this schema."""
    return DecisionSettings(tenant_id=tenant_id, backend="none")


async def _user(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    role: str,
    *,
    operator: bool = False,
) -> str:
    async with session_factory() as session:
        user = User(
            name=name,
            email=f"{name}-{uuid.uuid4().hex[:6]}@example.invalid",
            role="admin" if operator else "user",
        )
        session.add(user)
        await session.flush()
        session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role=role))
        await session.commit()
        return user.id


async def _room(session_factory: async_sessionmaker[AsyncSession]) -> str:
    owner_id = await _user(session_factory, "room-owner", "member")
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="room",
            description="d",
            owner_id=owner_id,
            metadata_={"created_by_kind": "user"},
        )
        session.add(room)
        await session.commit()
        return room.id


def _host(
    session_factory: async_sessionmaker[AsyncSession],
    room_id: str,
    *,
    endpoint: bool = True,
    default_routing: RoutingMode = RoutingMode.FOLLOW_UPS,
    sender: str | None = None,
) -> tuple[SimpleNamespace, list[str]]:
    """A command host for `room_id`. The command's sender is the Switch user
    `sender`, or the room's owner when it is None. `host.types` is each
    reply's message type."""
    posted: list[str] = []
    types: list[object] = []

    async def _resolve_sender(
        session: AsyncSession, _transport_user_id: str
    ) -> SenderPrincipal:
        user_id = sender
        if user_id is None:
            room = await session.get(Room, room_id)
            assert room is not None and room.owner_id is not None
            user_id = room.owner_id
        return SenderPrincipal("user", "ext-sender", [user_id], None)

    async def _resolve_room_meta(_transport_room_id: str) -> SimpleNamespace:
        return SimpleNamespace(room_id=room_id, name="room")

    async def _reply_command(_room_id: str, body: str, **kw: object) -> None:
        posted.append(body)
        types.append(kw.get("message_type", AdminMessageType.COMMAND_RESULT))

    host = SimpleNamespace(
        types=types,
        session_factory=session_factory,
        _resolve_room_meta=_resolve_room_meta,
        reply_command=_reply_command,
        _room_store=RoomStore(),
        _agent_store=AgentStore(),
        # Not `_addressing`: the Switch app's command consumer has no
        # resolver of its own, so the command builds one from its stores
        # (AI agent) (`_command_resolver`, stubbed below to resolve to `sender`).
        _fake_resolve_sender=_resolve_sender,
        _decision_availability=DecisionAvailability(
            server=ServerDefault(
                endpoint_url="http://decision.test/decide" if endpoint else None,
                api_key=None,
                endpoint_allowed=True,
            ),
            store=DecisionSettingsStore(),
            default_routing=default_routing,
        ),
    )
    return host, posted


@pytest.fixture(autouse=True)
def _resolve_through_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        commands,
        "_command_resolver",
        lambda host: SimpleNamespace(resolve_sender=host._fake_resolve_sender),
        raising=False,
    )


async def _run(host: SimpleNamespace, args: str) -> None:
    event = SimpleNamespace(
        command="auto-route", args=args, thread_id=None, user_id="@sender:test"
    )
    await _cmd_auto_route(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]


async def _choice(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> RoomRouting | None:
    async with session_factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return room_routing_in(room.metadata_)


async def _on(session_factory: async_sessionmaker[AsyncSession], room_id: str) -> bool:
    choice = await _choice(session_factory, room_id)
    return choice is not None and choice.mode is RoutingMode.AUTO_ROUTE


def test_is_a_room_command_the_switch_app_runs() -> None:
    command = COMMANDS_BY_NAME["auto-route"]
    assert command.admin_owned
    assert [a.name for a in command.args_spec] == ["state"]


def test_the_slack_manifest_lists_it() -> None:
    manifest = slack_manifest({})
    commands = {c["command"]: c for c in manifest["features"]["slash_commands"]}

    assert "/auto-route" in commands
    assert commands["/auto-route"]["usage_hint"] == "<state>"


async def test_help_lists_it() -> None:
    posted: list[str] = []

    async def _reply_command(_room_id: str, body: str, **_kw: object) -> None:
        posted.append(body)

    host = SimpleNamespace(feature_flags={}, reply_command=_reply_command)
    event = SimpleNamespace(command="help", args="", thread_id=None)

    await _cmd_help(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]

    assert "`!auto-route`" in posted[-1]


class TestAutoRouteCommand:
    async def test_shows_the_room_s_routing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "")

        assert posted[-1].startswith(
            "Routing here is **Follow-ups** (the server default)"
        )
        assert not await _on(session_factory, room_id)

    async def test_on_then_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "on")
        assert posted[-1].startswith(
            "Routing here is now **Auto-route** (this room's own choice)"
        )
        assert await _on(session_factory, room_id)
        async with session_factory() as session:
            room = await RoomStore().get(session, room_id)
            assert room is not None
            assert room.metadata_ == {
                "created_by_kind": "user",
                ROUTING_KEY: {"mode": "auto_route", "agent_id": None},
                AUTO_ROUTE_ON_KEY: True,
            }

        await _run(host, "")
        assert posted[-1].startswith("Routing here is **Auto-route**")

        await _run(host, "OFF")
        assert posted[-1].startswith("Routing here is now **Follow-ups**")
        assert await _choice(session_factory, room_id) == RoomRouting(
            RoutingMode.FOLLOW_UPS, None
        )

    async def test_auto_route_by_default_where_the_server_says_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(
            session_factory, room_id, default_routing=RoutingMode.AUTO_ROUTE
        )

        await _run(host, "")

        assert posted[-1].startswith(
            "Routing here is **Auto-route** (the server default)"
        )
        assert await _choice(session_factory, room_id) is None

    async def test_off_holds_against_the_server_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(
            session_factory, room_id, default_routing=RoutingMode.AUTO_ROUTE
        )

        await _run(host, "off")
        assert posted[-1].startswith("Routing here is now **Follow-ups**")

        await _run(host, "")
        assert posted[-1].startswith(
            "Routing here is **Follow-ups** (this room's own choice)"
        )

    async def test_anything_else_gets_the_usage(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "maybe")

        assert posted[-1].startswith("Usage: `!auto-route on`")
        assert not await _on(session_factory, room_id)

    async def test_on_without_a_decision_service_says_who_can_fix_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id, endpoint=False)

        await _run(host, "on")

        assert posted[-1].startswith("Auto-route needs a decision service.")
        assert "Switch Console → Settings → Message routing" in posted[-1]
        assert "Nothing was changed" in posted[-1]
        assert not await _on(session_factory, room_id)

    async def test_on_where_the_workspace_chose_none_is_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        room_id = await _room(session_factory)
        monkeypatch.setattr(DecisionSettingsStore, "get", _older_releases_none)
        host, posted = _host(session_factory, room_id)

        await _run(host, "on")

        assert "turned auto-route off" in posted[-1]
        assert not await _on(session_factory, room_id)

    async def test_on_and_unavailable_since_says_it_cannot_act(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)
        await _run(host, "on")
        unavailable, posted = _host(session_factory, room_id, endpoint=False)

        await _run(unavailable, "")
        assert posted[-1].startswith("Routing here is **Auto-route**")
        assert (
            "can't act here right now, so the room works as Follow-ups: "
            "Auto-route needs a decision service" in posted[-1]
        )

        await _run(unavailable, "off")
        assert posted[-1].startswith("Routing here is now **Follow-ups**")
        assert not await _on(session_factory, room_id)


async def _agents(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict[str, Agent]:
    """Two agents in the room, `triage` and `helper`."""
    agents: dict[str, Agent] = {}
    async with session_factory() as session:
        owner = User(name="owner", email="owner@example.invalid", role="user")
        session.add(owner)
        await session.flush()
        for name in ("triage", "helper"):
            client = Client(
                transport_user_id=f"@{name}-{uuid.uuid4().hex[:6]}:test",
                display_name=name,
                type="agent",
            )
            key = ApiKey(
                user_id=owner.id,
                key_hash=f"hash-{uuid.uuid4().hex}",
                encrypted_key="enc",
                label=name,
                type="agent",
            )
            session.add_all([client, key])
            await session.flush()
            agent = Agent(
                name=name,
                description="d",
                agent_type="session_addressable",
                connector_type="claude_code",
                integration_profile={"connection_model": "session_addressable"},
                client_id=client.id,
                api_key_id=key.id,
                owner_id=owner.id,
            )
            session.add(agent)
            await session.flush()
            await session.execute(
                room_agents.insert().values(room_id=room_id, agent_id=agent.id)
            )
            agents[name] = agent
        await session.commit()
    return agents


async def _fallback(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> str | None:
    async with session_factory() as session:
        return await RoomStore().auto_route_fallback(session, room_id)


class TestTheTriageAgent:
    async def test_naming_showing_and_clearing_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        host, posted = _host(session_factory, room_id)

        await _run(host, "fallback")
        assert "This room has no triage agent" in posted[-1]

        await _run(host, "fallback @Triage")
        assert "is now this room's triage agent" in posted[-1]
        assert await _fallback(session_factory, room_id) == agents["triage"].id
        async with session_factory() as session:
            room = await RoomStore().get(session, room_id)
            assert room is not None
            assert room.metadata_[AUTO_ROUTE_FALLBACK_KEY] == agents["triage"].id

        await _run(host, "fallback")
        assert "go to **triage (AI agent)**" in posted[-1]
        await _run(host, "on")
        assert "the room's triage agent" in posted[-1]

        await _run(host, "fallback off")
        assert "no longer has a triage agent" in posted[-1]
        assert await _fallback(session_factory, room_id) is None

    async def test_a_member_cannot_turn_it_on_or_off_but_may_see_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        member = await _user(session_factory, "member", "member")
        host, posted = _host(session_factory, room_id, sender=member)

        await _run(host, "on")
        assert posted[-1] == (
            "Only the room's owner or a room admin can change "
            "this room's settings. Nothing was changed."
        )
        assert not await _on(session_factory, room_id)

        await _run(host, "")
        assert posted[-1].startswith("Routing here is **Follow-ups**")

    async def test_a_member_cannot_name_or_clear_it_but_may_see_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        member = await _user(session_factory, "member", "member")
        host, posted = _host(session_factory, room_id, sender=member)

        await _run(host, "fallback @triage")
        assert posted[-1].startswith("Only the room's owner or a room admin can change")
        assert "Nothing was changed" in posted[-1]
        assert await _fallback(session_factory, room_id) is None

        owner, _ = _host(session_factory, room_id)
        await _run(owner, "fallback @triage")
        await _run(host, "fallback off")
        assert posted[-1].startswith("Only the room's owner or a room admin")
        assert await _fallback(session_factory, room_id) == agents["triage"].id

        await _run(host, "fallback")
        assert "go to **triage (AI agent)**" in posted[-1]

    async def test_the_operator_may_name_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        operator = await _user(session_factory, "operator", "member", operator=True)
        host, posted = _host(session_factory, room_id, sender=operator)

        await _run(host, "fallback @triage")

        assert "is now this room's triage agent" in posted[-1]
        assert await _fallback(session_factory, room_id) == agents["triage"].id

    async def test_a_workspace_admin_may_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        admin = await _user(session_factory, "admin", "admin")
        host, posted = _host(session_factory, room_id, sender=admin)

        await _run(host, "fallback @triage")

        assert "Only the room's owner or a room admin" in posted[-1]
        assert await _fallback(session_factory, room_id) is None

    async def test_an_agent_not_in_the_room_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        host, posted = _host(session_factory, room_id)

        await _run(host, "fallback @nobody")

        assert "No agent named `nobody` in this room" in posted[-1]
        assert await _fallback(session_factory, room_id) is None

    async def test_the_one_agent_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        async with session_factory() as session:
            await RoomStore().set_routing(
                session,
                room_id,
                RoomRouting(RoutingMode.ONE_AGENT, agents["helper"].id),
            )
            await session.commit()
        host, posted = _host(session_factory, room_id)

        await _run(host, "fallback @helper")

        assert "this room's one agent" in posted[-1]
        assert "Nothing was changed" in posted[-1]
        assert await _fallback(session_factory, room_id) is None

    @pytest.mark.parametrize("args", ["on off", "fallback @a @b", "maybe"])
    async def test_anything_else_gets_the_usage(
        self, session_factory: async_sessionmaker[AsyncSession], args: str
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, args)

        assert posted[-1].startswith("Usage: `!auto-route on`")
        assert "`!auto-route fallback @agent`" in posted[-1]


class TestOneAgentOrAutoRoute:
    """A room has one mode: Auto-route replaces One agent, and a room left
    with both older switches set from before reads as One agent."""

    async def test_on_replaces_the_one_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        async with session_factory() as session:
            await RoomStore().set_routing(
                session,
                room_id,
                RoomRouting(RoutingMode.ONE_AGENT, agents["helper"].id),
            )
            await session.commit()
        host, posted = _host(session_factory, room_id)

        await _run(host, "on")

        assert posted[-1].startswith("Routing here is now **Auto-route**")
        assert await _choice(session_factory, room_id) == RoomRouting(
            RoutingMode.AUTO_ROUTE, None
        )

    async def test_a_room_with_both_older_switches_reads_as_one_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        agents = await _agents(session_factory, room_id)
        async with session_factory() as session:
            room = await session.get(Room, room_id)
            assert room is not None
            room.metadata_ = {
                "auto_route_on": True,
                "main_agent_id": agents["helper"].id,
            }
            await session.commit()
        host, posted = _host(session_factory, room_id)

        await _run(host, "")
        assert posted[-1].startswith("Routing here is **One agent (helper)**")

        await _run(host, "off")
        assert posted[-1].startswith("Routing here is now **Follow-ups**")
        assert not await _on(session_factory, room_id)


class TestMarksTheRoomChange:
    """A platform that answered the command privately (Teams' `/` menu) tells
    the room who made a change, so the result says whether it made one."""

    async def test_on_and_off_are_room_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _run(host, "on")
        await _run(host, "off")

        assert host.types == [AdminMessageType.ROOM_CHANGE] * 2

    async def test_on_where_it_is_on_already_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "on")
        await _run(host, "on")

        assert posted[-1].startswith(
            "Routing here is **Auto-route** (this room's own choice)."
        )
        assert host.types == [
            AdminMessageType.ROOM_CHANGE,
            AdminMessageType.COMMAND_RESULT,
        ]

    @pytest.mark.parametrize("args", ["", "maybe"])
    async def test_shown_or_usage_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession], args: str
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _run(host, args)

        assert host.types == [AdminMessageType.COMMAND_RESULT]

    async def test_on_without_a_decision_service_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id, endpoint=False)

        await _run(host, "on")

        assert host.types == [AdminMessageType.COMMAND_RESULT]
        assert not await _on(session_factory, room_id)

    async def test_a_member_refused_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        member = await _user(session_factory, "member", "member")
        host, _ = _host(session_factory, room_id, sender=member)

        await _run(host, "on")

        assert host.types == [AdminMessageType.COMMAND_RESULT]
        assert not await _on(session_factory, room_id)

    async def test_naming_and_clearing_the_triage_agent_are_room_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        host, _ = _host(session_factory, room_id)

        await _run(host, "fallback @triage")
        await _run(host, "fallback off")

        assert host.types == [AdminMessageType.ROOM_CHANGE] * 2

    async def test_naming_the_triage_agent_it_has_already_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        host, posted = _host(session_factory, room_id)

        await _run(host, "fallback @triage")
        await _run(host, "fallback @triage")
        await _run(host, "fallback off")
        await _run(host, "fallback off")

        assert "is this room's triage agent already" in posted[1]
        assert posted[3] == "This room has no triage agent already."
        assert host.types == [
            AdminMessageType.ROOM_CHANGE,
            AdminMessageType.COMMAND_RESULT,
            AdminMessageType.ROOM_CHANGE,
            AdminMessageType.COMMAND_RESULT,
        ]
