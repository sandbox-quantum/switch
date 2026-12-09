"""`!rename-agent` and `!delete-agent`: renaming and deleting an agent from a
bridged chat.

Run against real Postgres with real stores for everything that decides who
may act: the sender is a person on a chat platform, known to Switch only
through the Switch users who linked that account. Only the agent's owner, or
the operator, may rename it; its owner or a workspace admin may delete it. The rename and delete
themselves are AgentCore's, covered in their own tests; here they are faked
so each test can say exactly what the command asked for.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import (
    COMMANDS_BY_NAME,
    _cmd_delete_agent,
    _cmd_rename_agent,
    _manage_authority,
)
from switch_core.bridges.agent.protocol.agent_core import (
    AgentDeletionResult,
    AgentExistsError,
    AgentRenameRefused,
    AgentRenameResult,
)
from switch_core.clients.agent_admin import AgentRequests
from switch_core.clients.command_consumer import CommandConsumer
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AuditEvent,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    TenantMember,
    User,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.delivery.addressing import SenderPrincipal
from switch_core.tenant_context import tenant_scope
from tests.switch_core.bridges.agent.protocol.registration_harness import (
    make_service,
    register,
)

_ROOM = SimpleNamespace(room_id="!room:test")
_SWITCH_ROOM_ID = "switch-room-1"


@dataclass
class _FakeCore:
    rename_error: Exception | None = None
    bridge_failures: list[str] = field(default_factory=list)
    templates: list[str] = field(default_factory=list)
    renamed: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    async def rename_agent(
        self, *, agent_id: str, new_name: str, display_name: str | None
    ) -> AgentRenameResult:
        self.renamed.append(
            {"agent_id": agent_id, "new_name": new_name, "display_name": display_name}
        )
        if self.rename_error is not None:
            raise self.rename_error
        return AgentRenameResult(
            agent_id=agent_id,
            old_name="notes-taker",
            new_name=new_name,
            display_name=display_name,
            bridge_failures=self.bridge_failures,
            templates_mentioning_old_name=self.templates,
        )

    async def delete_agent(self, *, agent_id: str) -> AgentDeletionResult:
        self.deleted.append(agent_id)
        return AgentDeletionResult(bridge_failures=self.bridge_failures)


@dataclass
class _World:
    host: CommandConsumer
    core: _FakeCore
    replies: list[str]
    agent_id: str
    owner_chat: str
    stranger_chat: str
    admin_chat: str
    operator_chat: str
    unlinked_chat: str
    agent_chat: str
    owner_console: str
    stranger_console: str
    admin_console: str
    announced: list[tuple[str, str]]
    session_factory: async_sessionmaker[AsyncSession]


async def _bridge(session: AsyncSession) -> str:
    client = Client(
        transport_user_id="@bridge:test", display_name="bridge", type="bridge"
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="mattermost",
        display_name="MM",
        client_id=client.id,
        status="active",
        channel_creation_enabled=True,
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


async def _person(
    session: AsyncSession,
    bridge_id: str,
    name: str,
    *,
    claimed_by: str | None,
) -> str:
    """A person on a chat platform: their client, their platform identity, and
    (optionally) the Switch user who linked it. Returns their transport id."""
    client = Client(
        transport_user_id=f"@chat-{name}:test", display_name=name, type="user"
    )
    session.add(client)
    await session.flush()
    external = ExternalUser(
        bridge_id=bridge_id,
        external_user_id=f"U-{name}",
        external_username=name,
        client_id=client.id,
    )
    session.add(external)
    await session.flush()
    if claimed_by is not None:
        session.add(ExternalUserClaim(external_user_id=external.id, user_id=claimed_by))
    return client.transport_user_id


async def _console_person(session: AsyncSession, name: str, user_id: str) -> str:
    """A person signed in to Switch Console: their member client, tied
    directly to their Switch user. Returns their transport id."""
    client = Client(
        transport_user_id=f"@console-{name}:test",
        display_name=name,
        type="member",
        user_id=user_id,
    )
    session.add(client)
    await session.flush()
    return client.transport_user_id


async def _user(
    session: AsyncSession, name: str, *, role: str | None, operator: bool = False
) -> str:
    user = User(
        name=name,
        email=f"{name}@test",
        role="admin" if operator else "user",
        password_hash="x",
    )
    session.add(user)
    await session.flush()
    if role is not None:
        session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role=role))
    return user.id


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    async with session_factory() as session:
        owner = await _user(session, "owner", role="member")
        stranger = await _user(session, "stranger", role="member")
        admin = await _user(session, "admin", role="admin")
        operator = await _user(session, "operator", role=None, operator=True)
        bridge_id = await _bridge(session)
        owner_chat = await _person(session, bridge_id, "owner", claimed_by=owner)
        stranger_chat = await _person(
            session, bridge_id, "stranger", claimed_by=stranger
        )
        admin_chat = await _person(session, bridge_id, "admin", claimed_by=admin)
        operator_chat = await _person(
            session, bridge_id, "operator", claimed_by=operator
        )
        unlinked_chat = await _person(session, bridge_id, "unlinked", claimed_by=None)
        owner_console = await _console_person(session, "owner", owner)
        stranger_console = await _console_person(session, "stranger", stranger)
        admin_console = await _console_person(session, "admin", admin)
        await session.commit()

    svc = make_service(session_factory)
    agent_id = await register(svc, "notes-taker", owner, display_name="Notes Taker")
    other_agent_id = await register(svc, "helper", owner)
    async with session_factory() as session:
        other = await AgentStore().get(session, other_agent_id)
        assert other is not None
        helper_client = await session.get(Client, other.client_id)
        assert helper_client is not None
        agent_chat = helper_client.transport_user_id

    core = _FakeCore()
    replies: list[str] = []

    async def reply_command(_room_id: str, body: str, **_kw: Any) -> None:
        replies.append(body)

    announced: list[tuple[str, str]] = []

    async def send_admin(room_id: str, body: str, **_kw: Any) -> None:
        announced.append((room_id, body))

    async def resolve_room_meta(_transport_room_id: str) -> Any:
        return SimpleNamespace(room_id=_SWITCH_ROOM_ID)

    host = object.__new__(CommandConsumer)
    host.actor = SimpleNamespace(  # type: ignore[assignment]
        session_factory=session_factory,
        client_store=ClientStore(),
        send_admin=send_admin,
    )
    host._room_store = RoomStore()
    host._room_role_store = SimpleNamespace()  # type: ignore[assignment]
    host._connections = SimpleNamespace(live_connection_ids=lambda: set())  # type: ignore[assignment]
    host._resolve_room_meta = resolve_room_meta  # type: ignore[method-assign]
    host._agent_requests = AgentRequests()
    host._agent_store = AgentStore()
    host._external_user_store = ExternalUserStore()
    host._user_store = UserStore()
    host._agent_admin = SimpleNamespace(core=core)  # type: ignore[assignment]
    host._pending_deletes = {}
    host.reply_command = reply_command  # type: ignore[method-assign]
    return _World(
        host=host,
        core=core,
        replies=replies,
        agent_id=agent_id,
        owner_chat=owner_chat,
        stranger_chat=stranger_chat,
        admin_chat=admin_chat,
        operator_chat=operator_chat,
        unlinked_chat=unlinked_chat,
        agent_chat=agent_chat,
        owner_console=owner_console,
        stranger_console=stranger_console,
        admin_console=admin_console,
        announced=announced,
        session_factory=session_factory,
    )


def _event(command: str, args: str, sender: str) -> Any:
    return SimpleNamespace(
        command=command, args=args, user_id=sender, user_name="someone", thread_id="t1"
    )


async def _rename(world: _World, args: str, sender: str) -> None:
    await _cmd_rename_agent(
        world.host,  # type: ignore[arg-type]
        _ROOM,  # type: ignore[arg-type]
        _event("rename-agent", args, sender),
        False,
    )


async def _delete(world: _World, args: str, sender: str) -> None:
    await _cmd_delete_agent(
        world.host,  # type: ignore[arg-type]
        _ROOM,  # type: ignore[arg-type]
        _event("delete-agent", args, sender),
        False,
    )


class TestRenameCommand:
    async def test_the_owner_renames_and_the_label_follows(self, world: _World) -> None:
        await _rename(world, "@notes-taker meeting-scribe", world.owner_chat)

        assert world.core.renamed == [
            {
                "agent_id": world.agent_id,
                "new_name": "meeting-scribe",
                "display_name": "Meeting Scribe",
            }
        ]
        assert "Renamed `notes-taker`" in world.replies[0]
        assert "Meeting Scribe" in world.replies[0]

    async def test_a_given_display_name_is_used_as_written(self, world: _World) -> None:
        await _rename(
            world, '@notes-taker meeting-scribe "The Scribe"', world.owner_chat
        )

        assert world.core.renamed[0]["display_name"] == "The Scribe"

    async def test_an_unquoted_display_name_with_spaces_works(
        self, world: _World
    ) -> None:
        await _rename(world, "@notes-taker meeting-scribe The Scribe", world.owner_chat)

        assert world.core.renamed[0]["display_name"] == "The Scribe"

    async def test_the_new_name_may_be_written_with_an_at(self, world: _World) -> None:
        """Discord's slash form sends every name argument with a leading `@`."""
        await _rename(world, "@notes-taker @meeting-scribe", world.owner_chat)

        assert world.core.renamed[0]["new_name"] == "meeting-scribe"

    async def test_the_operator_may_rename_someone_elses_agent(
        self, world: _World
    ) -> None:
        await _rename(world, "@notes-taker meeting-scribe", world.operator_chat)

        assert len(world.core.renamed) == 1

    async def test_an_admin_may_not_rename_someone_elses_agent(
        self, world: _World
    ) -> None:
        await _rename(world, "@notes-taker hijacked", world.admin_chat)

        assert world.core.renamed == []
        assert "Only the agent's owner can rename it" in world.replies[0]

    async def test_someone_else_is_refused(self, world: _World) -> None:
        await _rename(world, "@notes-taker hijacked", world.stranger_chat)

        assert world.core.renamed == []
        assert "Only the agent's owner can rename it" in world.replies[0]

    async def test_an_unlinked_chat_account_is_told_how_to_link(
        self, world: _World
    ) -> None:
        await _rename(world, "@notes-taker hijacked", world.unlinked_chat)

        assert world.core.renamed == []
        assert "isn't linked to a Switch user" in world.replies[0]

    async def test_an_agent_cannot_run_it(self, world: _World) -> None:
        await _rename(world, "@notes-taker hijacked", world.agent_chat)

        assert world.core.renamed == []
        assert "Only a person" in world.replies[0]

    async def test_an_unknown_agent(self, world: _World) -> None:
        await _rename(world, "@nobody something", world.owner_chat)

        assert world.core.renamed == []
        assert "No agent named `nobody`" in world.replies[0]

    async def test_missing_arguments_show_usage(self, world: _World) -> None:
        await _rename(world, "@notes-taker", world.owner_chat)

        assert world.core.renamed == []
        assert world.replies[0].startswith("Usage:")

    @pytest.mark.parametrize(
        "error",
        [
            AgentExistsError("Agent already exists: 'helper'."),
            AgentRenameRefused("'manager' is the name of a role in room 'ops'."),
            ValueError("Invalid agent name: 'Bad Name'."),
        ],
    )
    async def test_a_refused_rename_says_why(
        self, world: _World, error: Exception
    ) -> None:
        world.core.rename_error = error

        await _rename(world, "@notes-taker whatever", world.owner_chat)

        assert world.replies[0] == f"⚠️ Not renamed: {error}"

    async def test_platforms_left_behind_and_templates_are_reported(
        self, world: _World
    ) -> None:
        world.core.bridge_failures = ["slack: Slack is down"]
        world.core.templates = ["weekly"]

        await _rename(world, "@notes-taker meeting-scribe", world.owner_chat)

        assert "slack: Slack is down" in world.replies[0]
        assert "`weekly`" in world.replies[0]

    async def test_the_reply_carries_no_live_mention(self, world: _World) -> None:
        """A live `@name` in the result would address the agent it names."""
        await _rename(world, "@notes-taker meeting-scribe", world.owner_chat)

        assert "@meeting-scribe" not in world.replies[0]
        assert "@notes-taker" not in world.replies[0]


class TestDeleteCommand:
    async def test_the_first_ask_only_asks_for_confirmation(
        self, world: _World
    ) -> None:
        await _delete(world, "@notes-taker", world.owner_chat)

        assert world.core.deleted == []
        assert "!delete-agent notes-taker confirm" in world.replies[0]

    async def test_confirming_deletes(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.owner_chat)
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert world.core.deleted == [world.agent_id]
        assert world.replies[1].startswith("Deleted **Notes Taker")

    async def test_confirm_without_asking_first_only_asks(self, world: _World) -> None:
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert world.core.deleted == []
        assert "To go ahead" in world.replies[0]

    async def test_someone_elses_ask_does_not_count(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.admin_chat)
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert world.core.deleted == []

    async def test_a_lapsed_ask_does_not_count(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.owner_chat)
        waiting = world.host._agent_requests._person_deletes
        assert waiting, "the ask was not kept"
        for key in waiting:
            waiting[key] = 0.0
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert world.core.deleted == []

    async def test_a_confirmation_is_used_once(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.owner_chat)
        await _delete(world, "@notes-taker confirm", world.owner_chat)
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert world.core.deleted == [world.agent_id]

    async def test_someone_else_is_refused(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.stranger_chat)
        await _delete(world, "@notes-taker confirm", world.stranger_chat)

        assert world.core.deleted == []
        assert all("Only the agent's owner" in reply for reply in world.replies)

    async def test_a_failed_clean_up_is_reported(self, world: _World) -> None:
        world.core.bridge_failures = ["slack: Slack is down"]

        await _delete(world, "@notes-taker", world.owner_chat)
        await _delete(world, "@notes-taker confirm", world.owner_chat)

        assert "slack: Slack is down" in world.replies[1]


class TestAnAgentsRequest:
    """An agent with "can manage agents" may ask for a deletion; only a person
    can carry it out, by confirming in the same room."""

    async def test_a_person_confirms_what_an_agent_asked(self, world: _World) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.owner_chat)

        assert world.core.deleted == [world.agent_id]
        assert "as helper asked" in world.replies[0]

    async def test_someone_else_cannot_confirm_it(self, world: _World) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.stranger_chat)
        await _delete(world, "notes-taker confirm", world.unlinked_chat)
        await _delete(world, "notes-taker confirm", world.agent_chat)

        assert world.core.deleted == []

    async def test_an_admin_may_confirm_it(self, world: _World) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.admin_chat)

        assert world.core.deleted == [world.agent_id]

    async def test_a_request_from_another_room_does_not_count(
        self, world: _World
    ) -> None:
        world.host._agent_requests.add("another-room", world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.owner_chat)

        assert world.core.deleted == []

    async def test_a_request_is_used_once(self, world: _World) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.owner_chat)
        await _delete(world, "notes-taker confirm", world.owner_chat)

        assert world.core.deleted == [world.agent_id]


class TestAfterADelete:
    async def test_it_is_recorded_in_the_audit_log_with_who_confirmed(
        self, world: _World
    ) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.owner_chat)

        async with world.session_factory() as session:
            events = (
                (
                    await session.execute(
                        select(AuditEvent).where(AuditEvent.action == "agent.deleted")
                    )
                )
                .scalars()
                .all()
            )
        assert len(events) == 1
        assert events[0].target_id == world.agent_id
        assert events[0].actor_user_id is not None
        assert events[0].details["requested_by_agent_name"] == "helper"

    async def test_its_other_rooms_are_told(self, world: _World) -> None:
        async with world.session_factory() as session:
            other = Room(transport_room_id="!other:test", name="ops", description="ops")
            here = Room(
                transport_room_id=_ROOM.room_id, name="here", description="here"
            )
            session.add_all([other, here])
            await session.flush()
            await RoomStore().add_agents(session, other.id, [world.agent_id])
            await RoomStore().add_agents(session, here.id, [world.agent_id])
            await session.commit()

        await _delete(world, "notes-taker", world.owner_chat)
        await _delete(world, "notes-taker confirm", world.owner_chat)

        assert [room for room, _ in world.announced] == ["!other:test"]
        assert "was deleted" in world.announced[0][1]


class TestConsoleChatUsers:
    """Signed-in Switch Console users (member clients) can rename and delete
    agents under the same rules as linked chat accounts."""

    async def test_the_owner_renames_from_console(self, world: _World) -> None:
        await _rename(world, "@notes-taker meeting-scribe", world.owner_console)

        assert world.core.renamed == [
            {
                "agent_id": world.agent_id,
                "new_name": "meeting-scribe",
                "display_name": "Meeting Scribe",
            }
        ]
        assert "Renamed `notes-taker`" in world.replies[0]

    async def test_an_admin_is_refused_rename_from_console(self, world: _World) -> None:
        await _rename(world, "@notes-taker meeting-scribe", world.admin_console)

        assert world.core.renamed == []

    async def test_someone_else_in_console_is_refused_rename(
        self, world: _World
    ) -> None:
        await _rename(world, "@notes-taker hijacked", world.stranger_console)

        assert world.core.renamed == []
        assert "Only the agent's owner can rename it" in world.replies[0]

    async def test_the_owner_deletes_from_console(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.owner_console)
        await _delete(world, "@notes-taker confirm", world.owner_console)

        assert world.core.deleted == [world.agent_id]
        assert world.replies[1].startswith("Deleted **Notes Taker")

    async def test_the_owner_confirms_an_agents_delete_request_from_console(
        self, world: _World
    ) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.owner_console)

        assert world.core.deleted == [world.agent_id]
        assert "as helper asked" in world.replies[0]

    async def test_an_admin_confirms_an_agents_delete_request_from_console(
        self, world: _World
    ) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "notes-taker confirm", world.admin_console)

        assert world.core.deleted == [world.agent_id]

    async def test_someone_else_in_console_cannot_delete_or_confirm(
        self, world: _World
    ) -> None:
        world.host._agent_requests.add(_SWITCH_ROOM_ID, world.agent_id, "helper")

        await _delete(world, "@notes-taker", world.stranger_console)
        await _delete(world, "notes-taker confirm", world.stranger_console)

        assert world.core.deleted == []
        assert all("Only the agent's owner" in reply for reply in world.replies)


class TestRegistration:
    @pytest.mark.parametrize("name", ["rename-agent", "delete-agent"])
    def test_the_admin_client_owns_it(self, name: str) -> None:
        command = COMMANDS_BY_NAME[name]
        assert command.admin_owned
        assert not command.hidden

    def test_rename_declares_its_display_name_as_free_text(self) -> None:
        spec = COMMANDS_BY_NAME["rename-agent"].args_spec
        assert [arg.name for arg in spec] == ["agent", "new_name", "display_name"]
        assert spec[-1].free_text and not spec[-1].required


class TestManageAuthorityWithoutRoleBypass:
    """`_manage_authority` must not grant delete authority to a non-admin
    member merely because `deleting=True`."""

    @staticmethod
    def _setup(
        monkeypatch: pytest.MonkeyPatch,
        *,
        sender_id: str,
        role: str,
        workspace_admin: bool = False,
        owner_id: str = "u-owner",
    ) -> tuple[Any, Any, Any, list[str]]:
        user = SimpleNamespace(id=sender_id, role=role)
        agent = SimpleNamespace(
            id="agent-1",
            name="victim-agent",
            display_name="Victim Agent",
            owner_id=owner_id,
        )
        recorded: list[str] = []

        class _Resolver:
            def __init__(self, **_kw: Any) -> None:
                pass

            async def resolve_sender(
                self, _session: Any, _sender: str
            ) -> SenderPrincipal:
                return SenderPrincipal("user", "ext-1", [sender_id], None)

        async def _get_user(_session: Any, uid: str) -> Any:
            return user if uid == sender_id else None

        async def _administers_by_role(
            _session: Any, _tenant_id: str, uid: str
        ) -> bool:
            return workspace_admin and uid == sender_id

        async def _administers_on_record(
            _session: Any, _factory: Any, _users: Any, u: Any, **_kw: Any
        ) -> bool:
            recorded.append(u.id)
            return True

        monkeypatch.setattr(commands, "AddressingResolver", _Resolver)
        monkeypatch.setattr(commands, "administers_on_record", _administers_on_record)

        host = SimpleNamespace(
            session_factory=None,
            actor=SimpleNamespace(tenant_id=TENANT_ZERO_ID),
            client_store=None,
            _room_store=None,
            _room_role_store=None,
            _agent_store=None,
            _external_user_store=None,
            _connections=SimpleNamespace(live_connection_ids=lambda: set()),
            _user_store=SimpleNamespace(
                get=_get_user, administers_by_role=_administers_by_role
            ),
        )
        session = SimpleNamespace(get=None)
        return host, session, agent, recorded

    @pytest.mark.parametrize("role", ["member", "user"])
    async def test_non_admin_member_cannot_delete_others_agent(
        self, monkeypatch: pytest.MonkeyPatch, role: str
    ) -> None:
        host, session, agent, recorded = self._setup(
            monkeypatch, sender_id="u-member", role=role, workspace_admin=False
        )
        with tenant_scope(TENANT_ZERO_ID):
            authority = await _manage_authority(
                host,
                session,
                _event("delete-agent", "@victim-agent", "@chat-member:test"),
                agent,
                deleting=True,
            )
        assert authority.user_id is None
        assert (
            authority.refusal
            == "Only the agent's owner or a workspace admin can delete it."
        )
        assert recorded == []

    async def test_owner_can_delete_and_rename(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host, session, agent, recorded = self._setup(
            monkeypatch,
            sender_id="u-owner",
            role="member",
            workspace_admin=False,
            owner_id="u-owner",
        )
        with tenant_scope(TENANT_ZERO_ID):
            delete_auth = await _manage_authority(
                host,
                session,
                _event("delete-agent", "@victim-agent", "@chat-owner:test"),
                agent,
                deleting=True,
            )
            rename_auth = await _manage_authority(
                host,
                session,
                _event("rename-agent", "@victim-agent new-name", "@chat-owner:test"),
                agent,
                deleting=False,
            )
        assert (delete_auth.user_id, delete_auth.refusal) == ("u-owner", None)
        assert (rename_auth.user_id, rename_auth.refusal) == ("u-owner", None)
        assert recorded == []

    async def test_workspace_admin_can_delete_but_not_rename(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host, session, agent, recorded = self._setup(
            monkeypatch, sender_id="u-admin", role="user", workspace_admin=True
        )
        with tenant_scope(TENANT_ZERO_ID):
            delete_auth = await _manage_authority(
                host,
                session,
                _event("delete-agent", "@victim-agent", "@chat-admin:test"),
                agent,
                deleting=True,
            )
            rename_auth = await _manage_authority(
                host,
                session,
                _event("rename-agent", "@victim-agent new-name", "@chat-admin:test"),
                agent,
                deleting=False,
            )
        assert (delete_auth.user_id, delete_auth.refusal) == ("u-admin", None)
        assert rename_auth.user_id is None
        assert rename_auth.refusal == "Only the agent's owner can rename it."
        assert recorded == ["u-admin"]

    async def test_operator_can_delete_and_rename(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host, session, agent, recorded = self._setup(
            monkeypatch, sender_id="u-operator", role="admin", workspace_admin=False
        )
        with tenant_scope(TENANT_ZERO_ID):
            delete_auth = await _manage_authority(
                host,
                session,
                _event("delete-agent", "@victim-agent", "@chat-operator:test"),
                agent,
                deleting=True,
            )
            rename_auth = await _manage_authority(
                host,
                session,
                _event("rename-agent", "@victim-agent new-name", "@chat-operator:test"),
                agent,
                deleting=False,
            )
        assert (delete_auth.user_id, delete_auth.refusal) == ("u-operator", None)
        assert (rename_auth.user_id, rename_auth.refusal) == ("u-operator", None)
        assert recorded == ["u-operator", "u-operator"]
