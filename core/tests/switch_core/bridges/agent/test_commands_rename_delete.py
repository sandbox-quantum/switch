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

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import platform_access
from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import (
    COMMANDS_BY_NAME,
    _cmd_delete_agent,
    _cmd_rename_agent,
    _cmd_tool_details,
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
    AgentSessionActivityItem,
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

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param('@notes-taker meeting-scribe "The Scribe"', id="quoted"),
            pytest.param("@notes-taker meeting-scribe The Scribe", id="unquoted"),
        ],
    )
    async def test_a_given_display_name_is_used_as_written(
        self, world: _World, args: str
    ) -> None:
        await _rename(world, args, world.owner_chat)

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
        assert len(world.replies) == 2
        assert all("Only the agent's owner" in reply for reply in world.replies)

    async def test_a_workspace_admin_deletes(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.admin_chat)
        await _delete(world, "@notes-taker confirm", world.admin_chat)

        assert world.core.deleted == [world.agent_id]
        assert world.replies[1].startswith("Deleted **Notes Taker")

    async def test_the_operator_deletes(self, world: _World) -> None:
        await _delete(world, "@notes-taker", world.operator_chat)
        await _delete(world, "@notes-taker confirm", world.operator_chat)

        assert world.core.deleted == [world.agent_id]
        assert world.replies[1].startswith("Deleted **Notes Taker")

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
        assert len(world.replies) == 2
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


class TestManageAuthority:
    """Unit tests for `_manage_authority`, `_cmd_rename_agent`, and
    `_cmd_delete_agent` authorization enforcement across roles."""

    def _setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        owner_id: str | None = "u-owner",
    ) -> SimpleNamespace:
        users = {
            "u-owner": SimpleNamespace(id="u-owner", role="user"),
            "u-member": SimpleNamespace(id="u-member", role="user"),
            "u-member-legacy": SimpleNamespace(id="u-member-legacy", role="member"),
            "u-admin": SimpleNamespace(id="u-admin", role="user"),
            "u-operator": SimpleNamespace(id="u-operator", role="admin"),
        }
        senders: dict[str, SenderPrincipal | None] = {
            "@owner:test": SenderPrincipal("user", "ext-owner", ["u-owner"], None),
            "@member:test": SenderPrincipal("user", "ext-member", ["u-member"], None),
            "@member-legacy:test": SenderPrincipal(
                "user", "ext-member-legacy", ["u-member-legacy"], None
            ),
            "@admin:test": SenderPrincipal("user", "ext-admin", ["u-admin"], None),
            "@operator:test": SenderPrincipal(
                "user", "ext-operator", ["u-operator"], None
            ),
            "@unlinked:test": SenderPrincipal("user", "ext-unlinked", [], None),
            "@agent:test": SenderPrincipal("agent", "a-other", [], "u-owner"),
        }
        agent = SimpleNamespace(
            id="agent-1",
            name="notes-taker",
            display_name="Notes Taker",
            owner_id=owner_id,
        )
        audit_records: list[dict[str, Any]] = []
        replies: list[str] = []
        core = _FakeCore()

        @asynccontextmanager
        async def _session_factory():  # type: ignore[no-untyped-def]
            async def _commit() -> None:
                return None

            yield SimpleNamespace(commit=_commit)

        @asynccontextmanager
        async def _tenant_session(_factory: Any, _tenant_id: str):  # type: ignore[no-untyped-def]
            async def _commit() -> None:
                return None

            yield SimpleNamespace(commit=_commit)

        async def _record_audit_event(_session: Any, **kw: Any) -> None:
            audit_records.append(kw)

        monkeypatch.setattr(platform_access, "tenant_session", _tenant_session)
        monkeypatch.setattr(platform_access, "record_audit_event", _record_audit_event)
        monkeypatch.setattr(commands, "record_audit_event", _record_audit_event)
        monkeypatch.setattr(
            commands,
            "_command_resolver",
            lambda _host: SimpleNamespace(
                resolve_sender=lambda _session, uid: self._awaitable(senders.get(uid))
            ),
        )

        async def _get_user(_session: Any, user_id: str) -> Any:
            return users.get(user_id)

        async def _administers_by_role(
            _session: Any, _tenant_id: str, user_id: str
        ) -> bool:
            return user_id == "u-admin"

        async def _get_by_name_insensitive(_session: Any, name: str) -> Any:
            return agent if name.lower() == agent.name else None

        async def _get_rooms_for_agent(_session: Any, _agent_id: str) -> list[Any]:
            return []

        async def _reply_command(_room_id: str, body: str, **_kw: Any) -> None:
            replies.append(body)

        async def _resolve_room_meta(_room_id: str) -> Any:
            return SimpleNamespace(room_id=_SWITCH_ROOM_ID)

        host = SimpleNamespace(
            session_factory=_session_factory,
            actor=SimpleNamespace(
                session_factory=_session_factory,
                client_store=SimpleNamespace(),
                send_admin=lambda *_a, **_kw: self._awaitable(None),
            ),
            _user_store=SimpleNamespace(
                get=_get_user,
                administers_by_role=_administers_by_role,
            ),
            _agent_store=SimpleNamespace(
                get_by_name_insensitive=_get_by_name_insensitive,
            ),
            _room_store=SimpleNamespace(
                get_rooms_for_agent=_get_rooms_for_agent,
            ),
            _resolve_room_meta=_resolve_room_meta,
            _agent_requests=AgentRequests(),
            _agent_admin=SimpleNamespace(core=core),
            reply_command=_reply_command,
        )

        return SimpleNamespace(
            host=host,
            agent=agent,
            core=core,
            replies=replies,
            audit_records=audit_records,
        )

    @staticmethod
    async def _awaitable(val: Any) -> Any:
        return val

    @pytest.mark.parametrize("sender", ["@member:test", "@member-legacy:test"])
    async def test_non_admin_member_cannot_delete_or_rename_another_owners_agent(
        self, monkeypatch: pytest.MonkeyPatch, sender: str
    ) -> None:
        env = self._setup(monkeypatch)
        with tenant_scope(TENANT_ZERO_ID):
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", sender),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker confirm", sender),
                False,
            )
            await _cmd_rename_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("rename-agent", "@notes-taker hijacked", sender),
                False,
            )

        assert env.core.deleted == []
        assert env.core.renamed == []
        assert env.audit_records == []
        assert (
            "Only the agent's owner or a workspace admin can delete it."
            in env.replies[0]
        )
        assert (
            "Only the agent's owner or a workspace admin can delete it."
            in env.replies[1]
        )
        assert "Only the agent's owner can rename it." in env.replies[2]

    async def test_workspace_admin_can_delete_but_cannot_rename_another_owners_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = self._setup(monkeypatch)
        with tenant_scope(TENANT_ZERO_ID):
            await _cmd_rename_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("rename-agent", "@notes-taker hijacked", "@admin:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", "@admin:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker confirm", "@admin:test"),
                False,
            )

        assert env.core.renamed == []
        assert "Only the agent's owner can rename it." in env.replies[0]
        assert env.core.deleted == ["agent-1"]
        assert [r["action"] for r in env.audit_records] == ["agent.deleted"]
        assert env.audit_records[0]["actor_user_id"] == "u-admin"

    async def test_operator_can_rename_and_delete_on_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = self._setup(monkeypatch)
        with tenant_scope(TENANT_ZERO_ID):
            await _cmd_rename_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("rename-agent", "@notes-taker renamed", "@operator:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", "@operator:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker confirm", "@operator:test"),
                False,
            )

        assert len(env.core.renamed) == 1
        assert env.core.deleted == ["agent-1"]
        actions = [r["action"] for r in env.audit_records]
        assert "platform.access" in actions
        assert "agent.deleted" in actions

    async def test_owner_can_rename_and_delete_without_platform_access_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = self._setup(monkeypatch)
        with tenant_scope(TENANT_ZERO_ID):
            await _cmd_rename_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("rename-agent", "@notes-taker renamed", "@owner:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", "@owner:test"),
                False,
            )
            await _cmd_delete_agent(
                env.host,
                _ROOM,  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker confirm", "@owner:test"),
                False,
            )

        assert len(env.core.renamed) == 1
        assert env.core.deleted == ["agent-1"]
        assert [r["action"] for r in env.audit_records] == ["agent.deleted"]
        assert env.audit_records[0]["actor_user_id"] == "u-owner"

    async def test_null_owner_agent_is_not_owned_by_regular_member(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = self._setup(monkeypatch, owner_id=None)
        with tenant_scope(TENANT_ZERO_ID):
            del_auth = await _manage_authority(
                env.host,
                SimpleNamespace(),  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", "@member:test"),
                env.agent,
                deleting=True,
            )
            ren_auth = await _manage_authority(
                env.host,
                SimpleNamespace(),  # type: ignore[arg-type]
                _event("rename-agent", "@notes-taker x", "@member:test"),
                env.agent,
                deleting=False,
            )
            admin_del = await _manage_authority(
                env.host,
                SimpleNamespace(),  # type: ignore[arg-type]
                _event("delete-agent", "@notes-taker", "@admin:test"),
                env.agent,
                deleting=True,
            )

        assert del_auth.user_id is None and del_auth.refusal is not None
        assert ren_auth.user_id is None and ren_auth.refusal is not None
        assert admin_del.user_id == "u-admin" and admin_del.refusal is None


async def _tool_details(world: _World, args: str, sender: str) -> None:
    await _cmd_tool_details(
        world.host,  # type: ignore[arg-type]
        _ROOM,  # type: ignore[arg-type]
        _event("tool-details", args, sender),
        False,
    )


async def _agent_setting(world: _World) -> bool | None:
    async with world.session_factory() as session:
        agent = await AgentStore().get(session, world.agent_id)
        assert agent is not None
        return agent.tool_details


class TestToolDetailsForAnAgent:
    async def test_an_agent_starts_with_it_unset(self, world: _World) -> None:
        await _tool_details(world, "@notes-taker", world.stranger_chat)

        assert await _agent_setting(world) is None
        assert "not set" in world.replies[0]

    async def test_the_owner_turns_it_on_and_off(self, world: _World) -> None:
        await _tool_details(world, "@notes-taker on", world.owner_chat)
        assert await _agent_setting(world) is True
        assert "**on**" in world.replies[-1]

        await _tool_details(world, "@notes-taker off", world.owner_chat)
        assert await _agent_setting(world) is False

        await _tool_details(world, "@Notes-Taker default", world.owner_chat)
        assert await _agent_setting(world) is None

    async def test_an_admin_may_set_it_on_someone_elses_agent(
        self, world: _World
    ) -> None:
        await _tool_details(world, "@notes-taker on", world.admin_chat)

        assert await _agent_setting(world) is True

    async def test_someone_else_is_refused_and_nothing_changes(
        self, world: _World
    ) -> None:
        await _tool_details(world, "@notes-taker on", world.stranger_chat)

        assert await _agent_setting(world) is None
        assert "Only the agent's owner or a workspace admin" in world.replies[0]

    async def test_an_unknown_agent(self, world: _World) -> None:
        await _tool_details(world, "@nobody on", world.owner_chat)

        assert "No agent named `nobody`" in world.replies[0]

    async def test_anything_else_shows_usage(self, world: _World) -> None:
        await _tool_details(world, "@notes-taker maybe", world.owner_chat)

        assert world.replies[0].startswith("Usage:")
        assert await _agent_setting(world) is None

    async def test_turning_it_off_empties_what_was_stored_while_it_was_on(
        self, world: _World
    ) -> None:
        await _tool_details(world, "@notes-taker on", world.owner_chat)
        async with world.session_factory() as session:
            session.add(
                AgentSessionActivityItem(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=world.agent_id,
                    session_id="s",
                    turn_id="t",
                    item_id="tool",
                    kind="tool-activity",
                    revision=1,
                    status="completed",
                    title="Ran",
                    text="Output:\nsecret-ish",
                    occurred_at=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
                )
            )
            await session.commit()

        await _tool_details(world, "@notes-taker off", world.owner_chat)

        async with world.session_factory() as session:
            item = await session.scalar(select(AgentSessionActivityItem))
        assert item is not None and item.text == ""
