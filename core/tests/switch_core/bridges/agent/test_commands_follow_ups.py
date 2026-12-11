"""`!routing`, and `!follow-ups`, `!assign-agent` and `!unassign-agent` as
its aliases: a room's routing mode, against real Postgres."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import (
    COMMANDS_BY_NAME,
    _cmd_assign_agent,
    _cmd_follow_ups,
    _cmd_routing,
    _cmd_unassign_agent,
)
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Agent, ApiKey, Client, Room, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.decision.routing import (
    AUTO_ROUTE_ON_KEY,
    FOLLOW_UPS_OFF_KEY,
    MAIN_AGENT_KEY,
    ROUTING_KEY,
    RoomRouting,
    RoutingMode,
)
from switch_core.decision.settings import DecisionAvailability, ServerDefault
from switch_core.room_policy import RoomDecision
from switch_core.transport import RoomRef


@pytest.fixture(autouse=True)
def _room_policy_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Who may change a room is `test_commands_room_permissions`'s; these
    test what the command does once it may."""

    async def allowed(*_args: object, **_kwargs: object) -> RoomDecision:
        return RoomDecision(True, None)

    monkeypatch.setattr(commands, "_room_decision", allowed)


async def _room(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="room",
            description="d",
            metadata_={"created_by_kind": "user"},
        )
        session.add(room)
        await session.commit()
        return room.id


def _host(
    session_factory: async_sessionmaker[AsyncSession],
    room_id: str,
    *,
    default_routing: RoutingMode = RoutingMode.FOLLOW_UPS,
    server_url: str | None = "http://decision.test/decide",
) -> tuple[SimpleNamespace, list[str]]:
    """A command host for `room_id`, and the replies it posts. `host.types`
    is each reply's message type."""
    posted: list[str] = []
    types: list[object] = []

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
        send_message=_reply_command,
        _room_store=RoomStore(),
        _agent_store=AgentStore(),
        _room_role_store=RoomRoleStore(),
        _external_user_store=ExternalUserStore(),
        client_store=ClientStore(),
        _connections=SimpleNamespace(live_connection_ids=lambda: set()),
        _decision_availability=DecisionAvailability(
            server=ServerDefault(
                endpoint_url=server_url,
                api_key=None,
                endpoint_allowed=True,
            ),
            store=DecisionSettingsStore(),
            default_routing=default_routing,
        ),
    )
    return host, posted


async def _run(host: SimpleNamespace, args: str) -> None:
    event = SimpleNamespace(command="follow-ups", args=args, thread_id=None)
    await _cmd_follow_ups(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]


async def _assign(host: SimpleNamespace, args: str, sender: str) -> None:
    event = SimpleNamespace(
        command="assign-agent", args=args, thread_id=None, user_id=sender
    )
    await _cmd_assign_agent(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]


async def _routing(host: SimpleNamespace, args: str, sender: str) -> None:
    event = SimpleNamespace(
        command="routing", args=args, thread_id=None, user_id=sender
    )
    await _cmd_routing(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]


async def _metadata(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict[str, object]:
    async with session_factory() as session:
        room = await RoomStore().get(session, room_id)
        assert room is not None
        return dict(room.metadata_ or {})


async def _unassign(host: SimpleNamespace, sender: str) -> None:
    event = SimpleNamespace(
        command="unassign-agent", args="", thread_id=None, user_id=sender
    )
    await _cmd_unassign_agent(host, RoomRef(room_id="!t:test"), event, False)  # type: ignore[arg-type]


def test_are_room_commands_the_switch_app_runs() -> None:
    for name in ("routing", "follow-ups", "assign-agent", "unassign-agent"):
        assert COMMANDS_BY_NAME[name].admin_owned
    assert [a.name for a in COMMANDS_BY_NAME["routing"].args_spec] == [
        "mode",
        "agent",
    ]
    assert COMMANDS_BY_NAME["routing"].flag is None


class TestRoutingCommand:
    async def test_shows_the_default_until_the_room_chooses(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, "", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is **Follow-ups** (the server default)"
        )

    @pytest.mark.parametrize(
        ("word", "mode", "label"),
        [
            ("auto", RoutingMode.AUTO_ROUTE, "Auto-route"),
            ("follow-ups", RoutingMode.FOLLOW_UPS, "Follow-ups"),
            ("MENTIONS", RoutingMode.MENTIONS_ONLY, "Mentions only"),
            ("mentions_only", RoutingMode.MENTIONS_ONLY, "Mentions only"),
        ],
    )
    async def test_sets_each_mode_and_names_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        word: str,
        mode: RoutingMode,
        label: str,
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, word, "@someone:test")

        assert posted[-1].startswith(
            f"Routing here is now **{label}** (this room's own choice)."
        )
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) == RoomRouting(
                mode, None
            )

    async def test_one_agent_then_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        host, posted = _host(session_factory, room_id)

        await _routing(host, f"one-agent @{manager}", "@someone:test")

        assert posted[-1].startswith(f"Routing here is now **One agent ({manager})**")
        assert f"@{manager}" not in posted[-1]  # names it without mentioning it
        assert await _metadata(session_factory, room_id) == {
            "created_by_kind": "user",
            ROUTING_KEY: {"mode": "one_agent", "agent_id": ids[manager]},
            AUTO_ROUTE_ON_KEY: False,
            MAIN_AGENT_KEY: ids[manager],
        }

        await _routing(host, "default", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is now **Follow-ups** (the server default)"
        )
        # The rest of the room's metadata is left alone.
        assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}

    async def test_the_workspace_default_is_named(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        async with session_factory() as session:
            room = await RoomStore().get(session, room_id)
            assert room is not None
            await DecisionSettingsStore().set_default_routing(
                session, room.tenant_id, RoutingMode.MENTIONS_ONLY
            )
            await session.commit()
        host, posted = _host(session_factory, room_id)

        await _routing(host, "", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is **Mentions only** (the workspace default)"
        )

    async def test_auto_route_says_when_it_cannot_act(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        # No decision service: neither the server's nor the workspace's own.
        host, posted = _host(
            session_factory,
            room_id,
            default_routing=RoutingMode.AUTO_ROUTE,
            server_url=None,
        )

        await _routing(host, "", "@someone:test")
        shown = posted[-1]
        await _routing(host, "auto", "@someone:test")

        assert shown.startswith("Routing here is **Auto-route** (the server default)")
        assert "can't act here right now, so the room works as Follow-ups" in shown
        assert posted[-1].endswith("Nothing was changed.")
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) is None

    @pytest.mark.parametrize(
        "args", ["maybe", "follow-ups now", "default please", "one-agent"]
    )
    async def test_anything_else_shows_usage_and_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], args: str
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, args, "@someone:test")

        assert posted[-1].startswith(("Usage: `!routing`", "Name the agent"))
        assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}


class TestFollowUpsAlias:
    async def test_off_is_mentions_only_and_on_is_follow_ups(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "off")
        assert posted[-1].startswith("Routing here is now **Mentions only**")
        assert await _metadata(session_factory, room_id) == {
            "created_by_kind": "user",
            ROUTING_KEY: {"mode": "mentions_only", "agent_id": None},
            AUTO_ROUTE_ON_KEY: False,
            FOLLOW_UPS_OFF_KEY: True,
        }

        await _run(host, " ON ")
        assert posted[-1].startswith("Routing here is now **Follow-ups**")
        assert await _metadata(session_factory, room_id) == {
            "created_by_kind": "user",
            ROUTING_KEY: {"mode": "follow_ups", "agent_id": None},
            AUTO_ROUTE_ON_KEY: False,
        }

    async def test_without_a_word_it_shows_the_routing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "")

        assert posted[-1].startswith("Routing here is **Follow-ups**")

    async def test_anything_else_shows_usage_and_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _run(host, "maybe")

        assert posted[-1].startswith("Usage: `!follow-ups on`")
        assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}


class TestStore:
    async def test_a_missing_room_has_no_choice(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, "no-such-room") is None

    async def test_setting_a_missing_room_is_an_error(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            with pytest.raises(ValueError, match="does not exist"):
                await RoomStore().set_routing(
                    session, "no-such-room", RoomRouting(RoutingMode.FOLLOW_UPS, None)
                )


async def _agents(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict[str, str]:
    """Two agents in the room: `manager` (anyone may instruct it) and
    `private` (owner only). Returns name → id."""
    tag = uuid.uuid4().hex[:8]
    ids: dict[str, str] = {}
    async with session_factory() as session:
        owner = User(name="o", email=f"o-{tag}@test", role="user", password_hash="x")
        session.add(owner)
        await session.flush()
        for name in ("manager", "private"):
            key = ApiKey(
                user_id=owner.id,
                key_hash=f"h-{name}-{tag}",
                encrypted_key="e",
                label=name,
                type="agent",
            )
            client = Client(
                transport_user_id=f"@{name}-{tag}:test", display_name=name, type="agent"
            )
            session.add_all([key, client])
            await session.flush()
            agent = Agent(
                name=f"{name}-{tag}",
                description="d",
                agent_type="session_addressable",
                connector_type="claude_code",
                integration_profile={"connection_model": "session_addressable"},
                client_id=client.id,
                api_key_id=key.id,
                owner_id=owner.id,
                addressing_policy=(
                    owner_only_policy([]).model_dump(mode="json")
                    if name == "private"
                    else None
                ),
            )
            session.add(agent)
            await session.flush()
            ids[agent.name] = agent.id
        await RoomStore().add_agents(session, room_id, list(ids.values()))
        await session.commit()
    return ids


class TestAssignAgentAlias:
    async def test_assign_then_show_then_unassign(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        host, posted = _host(session_factory, room_id)

        await _assign(host, f"@{manager}", "@someone:test")
        assert posted[-1].startswith(f"Routing here is now **One agent ({manager})**")
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) == RoomRouting(
                RoutingMode.ONE_AGENT, ids[manager]
            )

        await _assign(host, "", "@someone:test")
        assert posted[-1].startswith(f"Routing here is **One agent ({manager})**")

        await _unassign(host, "@someone:test")
        assert posted[-1].startswith(
            "Routing here is now **Follow-ups** (the server default)"
        )
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) is None

        await _unassign(host, "@someone:test")
        assert posted[-1].startswith("No agent is assigned in this room.")

    async def test_assigning_replaces_auto_route_and_keeps_the_triage_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        private = next(n for n in ids if n.startswith("private"))
        async with session_factory() as session:
            await RoomStore().set_routing(
                session, room_id, RoomRouting(RoutingMode.AUTO_ROUTE, None)
            )
            await RoomStore().set_auto_route_fallback(session, room_id, ids[private])
            await session.commit()
        host, posted = _host(session_factory, room_id)

        await _assign(host, f"@{manager}", "@someone:test")

        assert posted[-1].startswith(f"Routing here is now **One agent ({manager})**")
        metadata = await _metadata(session_factory, room_id)
        assert metadata[AUTO_ROUTE_ON_KEY] is False
        async with session_factory() as session:
            # The triage agent is kept for when auto-route comes back.
            assert (
                await RoomStore().auto_route_fallback(session, room_id)
                == (ids[private])
            )

    async def test_unassign_leaves_another_mode_alone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)
        await _routing(host, "mentions", "@someone:test")

        await _unassign(host, "@someone:test")

        assert posted[-1].startswith("No agent is assigned in this room.")
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) == RoomRouting(
                RoutingMode.MENTIONS_ONLY, None
            )

    async def test_by_alias(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        async with session_factory() as session:
            await RoomStore().set_alias(session, room_id, ids[manager], "boss")
            await session.commit()
        host, _posted = _host(session_factory, room_id)

        await _assign(host, "@boss", "@someone:test")

        async with session_factory() as session:
            choice = await RoomStore().routing_choice(session, room_id)
        assert choice == RoomRouting(RoutingMode.ONE_AGENT, ids[manager])

    async def test_an_agent_not_in_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        host, posted = _host(session_factory, room_id)

        await _assign(host, "@nobody-here", "@someone:test")

        assert posted[-1].startswith("No agent named `nobody-here`")
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) is None

    async def test_only_an_agent_that_takes_your_instructions(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        private = next(n for n in ids if n.startswith("private"))
        host, posted = _host(session_factory, room_id)

        await _assign(host, f"@{private}", "@someone-unknown:test")

        assert posted[-1].startswith("You can't send every message to")
        async with session_factory() as session:
            assert await RoomStore().routing_choice(session, room_id) is None


_CHANGE = AdminMessageType.ROOM_CHANGE
_RESULT = AdminMessageType.COMMAND_RESULT


class TestRoutingMarksTheRoomChange:
    """A platform that answered the command privately (Teams' `/` menu) tells
    the room who made a change, so the result says whether it made one."""

    async def test_a_mode_set_is_a_room_change(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _routing(host, "mentions", "@someone:test")

        assert host.types == [_CHANGE]

    async def test_the_mode_the_room_has_already_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, "mentions", "@someone:test")
        await _routing(host, "MENTIONS", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is **Mentions only** (this room's own choice)."
        )
        assert host.types == [_CHANGE, _RESULT]

    async def test_choosing_the_mode_the_room_follows_by_default_is_a_room_change(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The room keeps it when the default changes."""
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, "follow-ups", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is now **Follow-ups** (this room's own choice)."
        )
        assert host.types == [_CHANGE]

    async def test_back_to_the_default_is_a_room_change_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, "mentions", "@someone:test")
        await _routing(host, "default", "@someone:test")
        await _routing(host, "default", "@someone:test")

        assert posted[-1].startswith(
            "Routing here is **Follow-ups** (the server default)."
        )
        assert host.types == [_CHANGE, _CHANGE, _RESULT]

    async def test_the_one_agent_named_again_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        host, _ = _host(session_factory, room_id)

        await _routing(host, f"one-agent @{manager}", "@someone:test")
        await _assign(host, f"@{manager}", "@someone:test")

        assert host.types == [_CHANGE, _RESULT]

    @pytest.mark.parametrize(
        "args", ["", "maybe", "one-agent", "one-agent @nobody-here"]
    )
    async def test_showing_it_or_changing_nothing_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession], args: str
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _routing(host, args, "@someone:test")

        assert host.types == [_RESULT]
        assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}

    async def test_auto_route_refused_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id, server_url=None)

        await _routing(host, "auto", "@someone:test")

        assert posted[-1].endswith("Nothing was changed.")
        assert host.types == [_RESULT]

    async def test_an_agent_that_takes_no_instructions_from_you_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        private = next(n for n in ids if n.startswith("private"))
        host, posted = _host(session_factory, room_id)

        await _routing(host, f"one-agent @{private}", "@someone-unknown:test")

        assert posted[-1].startswith("You can't send every message to")
        assert host.types == [_RESULT]

    async def test_a_sender_the_room_policy_refuses_is_an_ordinary_command_result(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def refused(*_args: object, **_kwargs: object) -> RoomDecision:
            return RoomDecision(False, "Only the room's owner can do that.")

        monkeypatch.setattr(commands, "_room_decision", refused)
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _routing(host, "mentions", "@someone:test")

        assert posted[-1].endswith("Nothing was changed.")
        assert host.types == [_RESULT]
        assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}


class TestRoutingAliasesMarkTheRoomChange:
    async def test_follow_ups_on_and_off_are_room_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _run(host, "off")
        await _run(host, "on")

        assert host.types == [_CHANGE, _CHANGE]

    @pytest.mark.parametrize("args", ["", "maybe"])
    async def test_follow_ups_shown_or_usage_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession], args: str
    ) -> None:
        room_id = await _room(session_factory)
        host, _ = _host(session_factory, room_id)

        await _run(host, args)

        assert host.types == [_RESULT]

    async def test_assigning_and_unassigning_are_room_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        ids = await _agents(session_factory, room_id)
        manager = next(n for n in ids if n.startswith("manager"))
        host, _ = _host(session_factory, room_id)

        await _assign(host, f"@{manager}", "@someone:test")
        await _unassign(host, "@someone:test")

        assert host.types == [_CHANGE, _CHANGE]

    async def test_assign_shown_or_refused_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        await _agents(session_factory, room_id)
        host, _ = _host(session_factory, room_id)

        await _assign(host, "", "@someone:test")
        await _assign(host, "@nobody-here", "@someone:test")

        assert host.types == [_RESULT, _RESULT]

    async def test_unassigning_with_nobody_assigned_is_an_ordinary_command_result(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        room_id = await _room(session_factory)
        host, posted = _host(session_factory, room_id)

        await _unassign(host, "@someone:test")

        assert posted[-1].startswith("No agent is assigned in this room.")
        assert host.types == [_RESULT]
