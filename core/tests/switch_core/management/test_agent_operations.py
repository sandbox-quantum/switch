"""Agents acting on their owner's agent management: machines and managed agents.

`list_machines`, `get_advanced_config`, `create_agent` and
`list_managed_agents` exist only once
management is installed, are refused to an agent whose owner has not turned on
its "can manage agents" capability (however the call authenticated), and act
for the agent's owner on that owner's machines alone. Through the real bearer
middleware and operations door, against Postgres.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import switch_core.official_templates as official_templates_package
from switch_core.addressing import (
    default_agent_policy,
    owner_only_policy,
    parse_policy,
)
from switch_core.bridges.agent.agent_change_requests import waiting_text
from switch_core.bridges.agent.commands import _cmd_agent_change, _cmd_agent_settings
from switch_core.bridges.agent.mcp.server import mcp
from switch_core.bridges.agent.operations import agent_management as agent_ops
from switch_core.bridges.agent.operations import (
    agent_services,
    all_operations,
    definitions,
    rule_links,
)
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.agent_management import (
    disable_agent_management,
)
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.clients import agent_admin
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
)
from switch_core.clients.agent_admin import AgentAdministration, AgentRequests
from switch_core.clients.command_consumer import CommandConsumer
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentDefinition,
    ApiKey,
    AuditEvent,
    Client,
    CollaborationBridge,
    ExternalUser,
    PendingAgentRequest,
    Room,
    ServiceGrant,
    Template,
    TemplateInstall,
    Tenant,
    User,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.template_install_store import TemplateInstallStore
from switch_core.decision.routing import RoutingMode
from switch_core.decision.settings import DecisionAvailability, ServerDefault
from switch_core.delivery.send_limits import MessageTooLong
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import rooms as gateway_rooms
from switch_core.gateway.rooms import router as rooms_router
from switch_core.gateway.routing import get_decision_availability
from switch_core.official_templates import (
    current_revision,
    official_template,
    revisions,
)
from switch_core.transport import RoomRef
from switch_core.ui_spec import UI_CONTENT_KEY, card_buttons, parse_ui_spec
from tests.switch_core.connections.github_seed import connect_github
from tests.switch_core.management.harness import (
    TEST_KEYRING,
    WORKSPACES_DIR,
    EnrolledController,
    Harness,
    add_member,
    bearer,
    build_harness,
    cookies_for,
    enroll_console,
    place_agent,
    provider,
    report_status,
)

MANAGEMENT_OPERATIONS = {
    "list_machines",
    "get_advanced_config",
    "create_agent",
    "list_managed_agents",
}


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


@dataclass
class OwnersDesk:
    """The room an agent asks its owner in, as the process wiring sets it up:
    what Switch posts there, and `!agent-change` sent by whoever a test says,
    answered by the command the Switch app runs."""

    harness: Harness
    room_id: str
    transport_room_id: str
    host: CommandConsumer
    posted: list[str] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)
    # What rode beside each post and reply (`extra_content`).
    posted_extra: list[Any] = field(default_factory=list)
    reply_extras: list[Any] = field(default_factory=list)

    async def in_person(self, user: User) -> str:
        """The sender id of `user` writing in Switch Console."""
        sender = f"@{user.name}-member:test"
        async with self.harness.session_factory() as session:
            if await ClientStore().get_by_transport_user_id(session, sender) is None:
                session.add(
                    Client(
                        transport_user_id=sender,
                        display_name=user.name,
                        type=MEMBER_CLIENT_TYPE,
                        user_id=user.id,
                    )
                )
                await session.commit()
        return sender

    async def send(self, sender: str, args: str) -> str:
        await _cmd_agent_change(
            self.host,  # type: ignore[arg-type]
            RoomRef(room_id=self.transport_room_id),
            SimpleNamespace(  # type: ignore[arg-type]
                command="agent-change",
                args=args,
                user_id=sender,
                user_name="someone",
                thread_id=None,
            ),
            False,
        )
        return self.replies[-1]


@pytest.fixture
async def desk(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> OwnersDesk:
    async with harness.session_factory() as session:
        room = Room(transport_room_id="!desk:test", name="desk", description="desk")
        session.add(room)
        await session.commit()
        room_id = room.id

    async def connected() -> str:
        return room_id

    monkeypatch.setattr(definitions, "require_connected_room", connected)
    monkeypatch.setattr(agent_ops, "require_connected_room", connected)
    monkeypatch.setattr(agent_services, "require_connected_room", connected)
    monkeypatch.setattr(rule_links, "require_connected_room", connected)
    harness.protocol.agent_requests = AgentRequests()
    host = object.__new__(CommandConsumer)
    seat = OwnersDesk(
        harness=harness, room_id=room_id, transport_room_id="!desk:test", host=host
    )

    admin = object.__new__(SystemActor)

    async def send_admin(_room: str, body: str, **_kw: Any) -> str:
        seat.posted.append(body)
        seat.posted_extra.append(_kw.get("extra_content"))
        return "$posted"

    admin.send_admin = send_admin  # type: ignore[method-assign]
    harness.protocol.client_lifecycle.get_by_type = (  # type: ignore[attr-defined]
        lambda client_type, _tenant: [admin] if client_type == "admin" else []
    )

    async def reply_command(_room: str, body: str, **_kw: Any) -> None:
        seat.replies.append(body)
        seat.reply_extras.append(_kw.get("extra_content"))

    async def resolve_room_meta(_transport_room_id: str) -> Any:
        return SimpleNamespace(room_id=room_id)

    host.actor = SimpleNamespace(  # type: ignore[assignment]
        session_factory=harness.session_factory, client_store=ClientStore()
    )
    host._agent_requests = harness.protocol.agent_requests
    host._agent_admin = AgentAdministration()
    host._agent_admin.bind(harness.protocol)
    host._agent_store = AgentStore()
    host._room_store = RoomStore()
    host._room_role_store = RoomRoleStore()
    host._external_user_store = ExternalUserStore()
    host._connections = harness.protocol.connections
    host._resolve_room_meta = resolve_room_meta  # type: ignore[method-assign]
    host.reply_command = reply_command  # type: ignore[method-assign]
    return seat


async def _audited(harness: Harness, action: str) -> list[AuditEvent]:
    async with harness.session_factory() as session:
        return list(
            (
                await session.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == action)
                    .order_by(AuditEvent.occurred_at)
                )
            )
            .scalars()
            .all()
        )


async def _agent_with_key(
    harness: Harness, owner: User | None, name: str, *, can_manage_agents: bool
) -> tuple[str, str]:
    """An agent with a real API key. Returns its id and the key."""
    key = secrets.token_urlsafe(32)
    async with harness.session_factory() as session:
        holder = owner or await _member(session, f"{name}-former-owner")
        client = Client(
            type="agent", transport_user_id=f"@{name}:test", display_name=name
        )
        api_key = ApiKey(
            type="agent",
            key_hash=hashlib.sha256(key.encode()).hexdigest(),
            encrypted_key="",
            label=name,
            user_id=holder.id,
        )
        session.add_all([client, api_key])
        await session.flush()
        agent = Agent(
            name=name,
            description=f"{name} desc",
            agent_type="auto_session",
            connector_type="claude_code",
            integration_profile={"connection_model": "auto_session"},
            client_id=client.id,
            api_key_id=api_key.id,
            owner_id=owner.id if owner is not None else None,
            can_manage_agents=can_manage_agents,
        )
        session.add(agent)
        await session.commit()
        return agent.id, key


async def _member(session: AsyncSession, name: str) -> User:
    user = User(name=name, email=f"{name}@example.invalid", role="user")
    session.add(user)
    await session.flush()
    return user


async def _call(
    client: httpx.AsyncClient,
    agent_id: str,
    operation: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    return await client.post(
        f"/agents/{agent_id}/ops/{operation}", json=body or {}, headers=headers
    )


async def _online(
    client: httpx.AsyncClient,
    controller: EnrolledController,
    *,
    seq: int = 1,
    providers: list[dict[str, Any]] | None = None,
    agents: list[dict[str, Any]] | None = None,
) -> None:
    response = await report_status(
        client,
        controller,
        seq,
        providers=providers if providers is not None else [provider("claude")],
        agents=agents,
    )
    assert response.status_code == 200, response.text


def _create_body(machine: str, name: str = "builder", **overrides: Any) -> dict:
    return {
        "name": name,
        "description": "Builds things",
        "machine": machine,
        "provider": "claude",
        **overrides,
    }


async def _agent_row(harness: Harness, name: str) -> Agent | None:
    async with harness.session_factory() as session:
        result = await session.execute(select(Agent).where(Agent.name == name))
        return result.scalar_one_or_none()


def _agent_status(agent_id: str, process: str, **extra: Any) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "applied_revision": 1,
        "process": process,
        "attached": process == "running",
        "sessions": {"active": 0, "ids": []},
        "restarts_10m": 0,
        "oom_kills": 0,
        "since": "2026-01-01T00:00:00Z",
        **extra,
    }


class TestTheOperationsExistOnlyWithManagement:
    async def test_listed_and_served_once_management_is_installed(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        listed = await client.get(f"/agents/{agent_id}/ops", headers=bearer(key))
        tools = {tool.name for tool in await mcp.list_tools()}

        assert listed.status_code == 200
        assert MANAGEMENT_OPERATIONS <= set(listed.json()["operations"])
        assert MANAGEMENT_OPERATIONS <= tools

    async def test_absent_from_both_doors_without_it(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        disable_agent_management()
        owner = await add_member(harness.session_factory, "ada")
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        listed = await client.get(f"/agents/{agent_id}/ops", headers=bearer(key))
        called = await _call(client, agent_id, "list_machines", bearer(key))
        tools = {tool.name for tool in await mcp.list_tools()}

        assert not MANAGEMENT_OPERATIONS & set(listed.json()["operations"])
        assert called.status_code == 404
        assert not MANAGEMENT_OPERATIONS & tools
        assert not MANAGEMENT_OPERATIONS & set(all_operations())


class TestTheCapability:
    @pytest.mark.parametrize(
        ("operation", "body"),
        [
            ("list_machines", {}),
            ("get_advanced_config", {"provider": "claude"}),
            ("list_managed_agents", {}),
            ("create_agent", _create_body("laptop")),
        ],
    )
    async def test_refused_without_it(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        operation: str,
        body: dict[str, Any],
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner)
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=False
        )

        response = await _call(client, agent_id, operation, bearer(key), body)

        assert response.status_code == 403, response.text
        assert (
            "Ask your owner to enable 'can manage agents' for helper"
            in response.json()["detail"]
        )
        assert await _agent_row(harness, "builder") is None

    async def test_an_agent_with_no_owner_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        agent_id, key = await _agent_with_key(
            harness, None, "orphan", can_manage_agents=True
        )

        response = await _call(client, agent_id, "list_machines", bearer(key))

        assert response.status_code == 403
        assert "has no owner" in response.json()["detail"]

    async def test_a_controller_acting_as_the_agent_needs_it_too(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner)
        agent_id = await place_agent(client, controller, name="reviewer")
        as_agent = {**controller.headers, "X-Switch-Agent-Id": agent_id}

        refused = await _call(client, agent_id, "list_machines", as_agent)
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent).where(Agent.id == agent_id).values(can_manage_agents=True)
            )
            await session.commit()
        allowed = await _call(client, agent_id, "list_machines", as_agent)

        assert refused.status_code == 403, refused.text
        assert "can manage agents" in refused.json()["detail"]
        assert allowed.status_code == 200, allowed.text
        assert [m["id"] for m in allowed.json()["result"]] == [controller.controller_id]


class TestListMachines:
    async def test_the_owners_machines_only_without_revoked_ones(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "grace")
        laptop = await enroll_console(harness, client, owner, name="laptop")
        await enroll_console(harness, client, owner, name="desktop")
        gone = await enroll_console(harness, client, owner, name="old")
        await enroll_console(harness, client, stranger, name="theirs")
        revoked = await client.delete(
            f"/gateway/management/controllers/{gone.controller_id}",
            cookies=cookies_for(owner),
        )
        assert revoked.status_code == 200
        described = await client.patch(
            f"/gateway/management/controllers/{laptop.controller_id}",
            json={"description": "The build box"},
            cookies=cookies_for(owner),
        )
        assert described.status_code == 200, described.text
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        await _online(
            client,
            laptop,
            providers=[
                provider("claude", auth_problem="Said before a given login worked."),
                provider("codex", auth="missing", auth_problem="In the OS keyring."),
                provider("cursor", installed=False),
            ],
            agents=[
                _agent_status("a", "running"),
                _agent_status("b", "running"),
                _agent_status("c", "crashed", reason="crash_loop"),
            ],
        )

        response = await _call(client, agent_id, "list_machines", bearer(key))

        assert response.status_code == 200, response.text
        machines = {m["name"]: m for m in response.json()["result"]}
        assert set(machines) == {"laptop", "desktop"}
        assert machines["laptop"] == {
            "id": laptop.controller_id,
            "name": "laptop",
            "description": "The build box",
            "kind": "console",
            "state": "online",
            "last_seen_at": machines["laptop"]["last_seen_at"],
            "providers": [
                {
                    "provider": "claude",
                    "installed": True,
                    "version": "1.0.0",
                    "auth": "ok",
                    "problem": None,
                },
                {
                    "provider": "codex",
                    "installed": True,
                    "version": "1.0.0",
                    "auth": "missing",
                    "problem": "In the OS keyring.",
                },
                {
                    "provider": "cursor",
                    "installed": False,
                    "version": None,
                    "auth": "ok",
                    "problem": None,
                },
            ],
            "agents_running": 2,
        }
        assert machines["laptop"]["last_seen_at"] is not None
        assert machines["desktop"]["state"] == "unknown"
        assert machines["desktop"]["providers"] == []
        assert machines["desktop"]["agents_running"] is None
        assert machines["desktop"]["description"] is None


class TestCreateAgent:
    async def test_creates_an_agent_owned_by_the_owner_on_the_named_machine(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body(
                "laptop",
                instructions="Build it.",
                model="sonnet",
                advanced_config={"effort": "high", "tools": ["Read", "Grep"]},
                display_name="Builder",
            ),
        )

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        created = await _agent_row(harness, "builder")
        assert created is not None
        assert result["agent_id"] == created.id
        assert result["name"] == "builder"
        assert result["machine"] == {"id": controller.controller_id, "name": "laptop"}
        assert result["desired_state"] == "running"
        assert "list_managed_agents" in result["hint"]
        assert created.owner_id == owner.id
        assert created.display_name == "Builder"
        assert created.can_manage_agents is False
        assert created.addressing_policy == default_agent_policy().model_dump()
        # The agent that made it, which has the same owner, can address it.
        assert parse_policy(created.addressing_policy).allows(
            room_id="any-room",
            group_id=None,
            sender_kind="agent",
            sender_id=agent_id,
            sender_user_ids=[],
            sender_owner_user_id=owner.id,
            owner_user_id=owner.id,
        )
        async with harness.session_factory() as session:
            row = (
                await session.execute(
                    select(AgentDefinition).where(
                        AgentDefinition.agent_id == created.id
                    )
                )
            ).scalar_one()
        assert row.owner_id == owner.id
        assert row.controller_id == controller.controller_id
        assert row.desired_state == "running"
        assert row.definition["provider"] == "claude"
        assert row.definition["model"] == "sonnet"
        assert row.definition["advanced_config"] == {
            "effort": "high",
            "tools": ["Read", "Grep"],
        }
        assert row.definition["instructions"] == "Build it."
        assert row.definition["directory"] == f"{WORKSPACES_DIR}/builder"
        assert row.definition["auto_mode"] is True
        assert row.definition["auto_approve"] is False
        binding = harness.protocol.connections.controllers.binding(created.id)
        assert binding is not None
        assert binding.controller_id == controller.controller_id

    @pytest.mark.parametrize(
        ("provider_name", "written", "expected"),
        [
            ("claude", False, False),
            ("opencode", None, False),
            ("opencode", True, True),
        ],
    )
    async def test_an_opencode_agent_asks_unless_auto_mode_is_asked_for(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        provider_name: str,
        written: bool | None,
        expected: bool,
    ) -> None:
        # OpenCode's auto mode reviews nothing before a command runs; any
        # provider's auto mode can be turned off.
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller, providers=[provider(provider_name)])
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        given = {} if written is None else {"auto_mode": written}

        response = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", provider=provider_name, **given),
        )

        assert response.status_code == 200, response.text
        new_id = response.json()["result"]["agent_id"]
        definition = (await _assigned(client, controller))[new_id]["definition"]
        assert (definition["auto_mode"], definition["auto_approve"]) == (
            expected,
            False,
        )

    async def test_by_id_and_stopped(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body(controller.controller_id, start=False),
        )

        assert response.status_code == 200, response.text
        assert response.json()["result"]["desired_state"] == "stopped"

    async def test_another_owners_machine_reads_as_missing(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "grace")
        theirs = await enroll_console(harness, client, stranger, name="theirs")
        await _online(client, theirs)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        by_id = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body(theirs.controller_id),
        )
        by_name = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("theirs")
        )
        missing = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("nowhere")
        )

        assert by_id.status_code == by_name.status_code == missing.status_code == 400
        assert by_id.json()["detail"] == missing.json()["detail"].replace(
            "nowhere", theirs.controller_id
        )
        assert "no machine with the id or name" in by_name.json()["detail"]
        assert await _agent_row(harness, "builder") is None

    async def test_an_ambiguous_name_lists_the_candidates(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        first = await enroll_console(harness, client, owner, name="laptop")
        second = await enroll_console(harness, client, owner, name="laptop")
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("laptop")
        )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "2 machines named 'laptop'" in detail
        assert first.controller_id in detail
        assert second.controller_id in detail
        assert await _agent_row(harness, "builder") is None

    async def test_a_revoked_namesake_is_not_a_candidate(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        old = await enroll_console(harness, client, owner, name="laptop")
        new = await enroll_console(harness, client, owner, name="laptop")
        await client.delete(
            f"/gateway/management/controllers/{old.controller_id}",
            cookies=cookies_for(owner),
        )
        await _online(client, new)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("laptop")
        )

        assert response.status_code == 200, response.text
        assert response.json()["result"]["machine"]["id"] == new.controller_id

    @pytest.mark.parametrize(
        ("providers", "code", "phrase"),
        [
            (None, "controller_offline", "has not reported recently"),
            (
                [provider("claude", installed=False)],
                "provider_not_installed",
                "claude is not installed on machine 'laptop'",
            ),
            (
                [provider("claude", auth="missing")],
                "provider_login_missing",
                "claude is not logged in on machine 'laptop'",
            ),
            (
                [provider("claude", auth="expired")],
                "provider_login_expired",
                "the claude login on machine 'laptop' has expired",
            ),
            (
                [
                    provider(
                        "claude",
                        auth="missing",
                        auth_problem="An administrator pins where it keeps logins.",
                    )
                ],
                "provider_login_missing",
                "claude cannot be used on machine 'laptop'; your owner needs to fix "
                "this there: An administrator pins where it keeps logins.",
            ),
        ],
    )
    async def test_placement_refusals_are_relayable_and_leave_nothing(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        providers: list[dict[str, Any]] | None,
        code: str,
        phrase: str,
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        if providers is not None:
            await _online(client, controller, providers=providers)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("laptop")
        )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail.startswith("Nothing was created: ")
        assert phrase in detail
        assert f"({code})" in detail
        assert await _agent_row(harness, "builder") is None

    async def test_a_revoked_machine_by_id_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        await client.delete(
            f"/gateway/management/controllers/{controller.controller_id}",
            cookies=cookies_for(owner),
        )
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body(controller.controller_id),
        )

        assert response.status_code == 400
        assert "(controller_revoked)" in response.json()["detail"]
        assert await _agent_row(harness, "builder") is None

    async def test_an_invalid_definition_or_taken_name_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        bad_provider = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", provider="vim"),
        )
        taken = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="helper"),
        )
        climbing = await _call(
            client,
            agent_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", directory="/work/../etc"),
        )

        assert climbing.status_code == 400, climbing.text
        assert climbing.json()["detail"].startswith("Nothing was created: ")
        assert "'..' segment" in climbing.json()["detail"]
        assert bad_provider.status_code == 400
        assert "provider" in bad_provider.json()["detail"]
        assert "(validation_error)" not in bad_provider.json()["detail"]
        assert await _agent_row(harness, "builder") is None
        assert taken.status_code == 400
        assert "(validation_error)" in taken.json()["detail"]
        assert "helper" in taken.json()["detail"]


class TestListManagedAgents:
    async def test_shows_what_was_created_and_how_it_is_doing(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "grace")
        controller = await enroll_console(harness, client, owner, name="laptop")
        theirs = await enroll_console(harness, client, stranger, name="theirs")
        await place_agent(client, theirs, name="not-yours")
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        created = await _call(
            client, agent_id, "create_agent", bearer(key), _create_body("laptop")
        )
        new_id = created.json()["result"]["agent_id"]

        before = await _call(client, agent_id, "list_managed_agents", bearer(key))
        await _online(
            client,
            controller,
            seq=2,
            agents=[_agent_status(new_id, "crashed", reason="crash_loop")],
        )
        after = await _call(client, agent_id, "list_managed_agents", bearer(key))

        assert before.status_code == 200, before.text
        [entry] = before.json()["result"]
        assert entry == {
            "agent_id": new_id,
            "name": "builder",
            "display_name": None,
            "description": "Builds things",
            "provider": "claude",
            "model": None,
            "advanced_config": {},
            "auto_mode": True,
            "auto_approve": False,
            "directory": f"{WORKSPACES_DIR}/builder",
            "machine": {
                "id": controller.controller_id,
                "name": "laptop",
                "state": "online",
            },
            "desired_state": "running",
            "actual": None,
            "revision": entry["revision"],
        }
        [reported] = after.json()["result"]
        assert reported["actual"] == {
            "process": "crashed",
            "reason": "crash_loop",
            "detail": None,
            "applied_revision": 1,
            "since": "2026-01-01T00:00:00Z",
            "directory": None,
        }


async def _assigned(
    client: httpx.AsyncClient, controller: EnrolledController
) -> dict[str, dict[str, Any]]:
    response = await client.get(
        f"/v1/management/controllers/{controller.controller_id}/assignment",
        headers=controller.headers,
    )
    assert response.status_code == 200, response.text
    return {entry["agent_id"]: entry for entry in response.json()["agents"]}


async def _created(
    client: httpx.AsyncClient, helper_id: str, key: str, machine: str
) -> str:
    response = await _call(
        client, helper_id, "create_agent", bearer(key), _create_body(machine)
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]["agent_id"]


class TestUpdateAgentDetail:
    async def test_profile_fields_change_on_any_agent_without_the_capability(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=False
        )
        target_id, _ = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": target_id,
                "description": "Plain agent",
                "display_name": "Plain",
                "icon_url": "https://example.com/plain.png",
                "addressing": "anyone",
            },
        )

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result["description"] == "Plain agent"
        assert result["display_name"] == "Plain"
        assert result["icon_url"] == "https://example.com/plain.png"
        assert result["managed"] is None
        row = await _agent_row(harness, "plain")
        assert row is not None
        assert row.description == "Plain agent"
        assert row.addressing_policy is None

    async def test_an_agent_cannot_change_itself(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        for change in (
            {"auto_approve": True},
            {"addressing": "anyone"},
            {"description": "Mine now"},
        ):
            response = await _call(
                client,
                helper_id,
                "update_agent_detail",
                bearer(key),
                {"agent_id": helper_id, **change},
            )

            assert response.status_code == 403, response.text
            assert "can't change its own settings" in response.json()["detail"]
        row = await _agent_row(harness, "helper")
        assert row is not None
        assert row.description != "Mine now"

    async def test_a_definition_edit_bumps_the_revision_and_reaches_the_machine(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        before = (await _assigned(client, controller))[new_id]

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": new_id,
                "description": "Builds better things",
                "model": "opus",
                "advanced_config": {"effort": "high"},
                "instructions": "Build carefully.",
                "desired_state": "stopped",
            },
        )

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert "awaiting_confirmation" not in result
        assert result["description"] == "Builds better things"
        managed = result["managed"]
        assert managed["model"] == "opus"
        assert managed["advanced_config"] == {"effort": "high"}
        assert managed["desired_state"] == "stopped"
        assert managed["revision"] > before["revision"]
        after = (await _assigned(client, controller))[new_id]
        assert after["revision"] == managed["revision"]
        assert after["desired_state"] == "stopped"
        assert after["definition"]["model"] == "opus"
        assert after["definition"]["advanced_config"] == {"effort": "high"}
        assert after["definition"]["instructions"] == "Build carefully."
        assert after["definition"]["provider"] == "claude"

    async def test_auto_mode_alone_can_be_turned_off_and_on(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        in_person = await desk.in_person(owner)

        async def set_auto_mode(on: bool) -> dict[str, Any]:
            response = await _call(
                client,
                helper_id,
                "update_agent_detail",
                bearer(key),
                {"agent_id": new_id, "auto_mode": on},
            )
            assert response.status_code == 200, response.text
            # Off is the safer direction and applies at once; on waits for
            # the owner.
            waits = "awaiting_confirmation" in response.json()["result"]
            assert waits is on
            if waits:
                await desk.send(in_person, "builder confirm")
            [listed] = [
                entry
                for entry in (
                    await _call(client, helper_id, "list_managed_agents", bearer(key))
                ).json()["result"]
                if entry["agent_id"] == new_id
            ]
            return listed

        off = await set_auto_mode(False)
        assigned_off = (await _assigned(client, controller))[new_id]["definition"]
        on = await set_auto_mode(True)
        assigned_on = (await _assigned(client, controller))[new_id]["definition"]

        assert (off["auto_mode"], off["auto_approve"]) == (False, False)
        assert (assigned_off["auto_mode"], assigned_off["auto_approve"]) == (
            False,
            False,
        )
        assert on["auto_mode"] is True
        assert assigned_on["auto_mode"] is True
        assert on["revision"] > off["revision"]

    async def test_an_agent_from_before_auto_mode_keeps_it_off(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        async with harness.session_factory() as session:
            row = (
                await session.execute(
                    select(AgentDefinition).where(AgentDefinition.agent_id == new_id)
                )
            ).scalar_one()
            older = {k: v for k, v in row.definition.items() if k != "auto_mode"}
            await session.execute(
                update(AgentDefinition)
                .where(AgentDefinition.agent_id == new_id)
                .values(definition=older)
            )
            await session.commit()

        [listed] = (
            await _call(client, helper_id, "list_managed_agents", bearer(key))
        ).json()["result"]
        assigned = (await _assigned(client, controller))[new_id]["definition"]
        viewed = await client.get(
            f"/gateway/management/agents/{new_id}", cookies=cookies_for(owner)
        )
        edited = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "model": "opus"},
        )
        after = (await _assigned(client, controller))[new_id]["definition"]

        assert listed["auto_mode"] is False
        assert assigned["auto_mode"] is False
        assert viewed.status_code == 200, viewed.text
        assert viewed.json()["definition"]["auto_mode"] is False
        assert edited.status_code == 200, edited.text
        assert edited.json()["result"]["managed"]["auto_mode"] is False
        assert (after["model"], after["auto_mode"]) == ("opus", False)

    async def test_moves_the_agent_to_another_machine(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        laptop = await enroll_console(harness, client, owner, name="laptop")
        desktop = await enroll_console(harness, client, owner, name="desktop")
        await _online(client, laptop)
        await _online(client, desktop)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "machine": "desktop"},
        )
        waiting = await _assigned(client, laptop)
        await desk.send(await desk.in_person(owner), "builder confirm")

        assert response.status_code == 200, response.text
        assert response.json()["result"]["managed"]["machine"]["name"] == "laptop"
        assert new_id in waiting
        [listed] = (
            await _call(client, helper_id, "list_managed_agents", bearer(key))
        ).json()["result"]
        assert listed["machine"] == {
            "id": desktop.controller_id,
            "name": "desktop",
            "state": "online",
        }
        assert new_id not in await _assigned(client, laptop)
        assert new_id in await _assigned(client, desktop)
        binding = harness.protocol.connections.controllers.binding(new_id)
        assert binding is not None
        assert binding.controller_id == desktop.controller_id

    async def test_a_placement_refusal_changes_nothing(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        laptop = await enroll_console(harness, client, owner, name="laptop")
        await enroll_console(harness, client, owner, name="desktop")
        await _online(client, laptop)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "machine": "desktop", "description": "moved"},
        )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail.startswith("Nothing was changed: ")
        assert "(controller_offline)" in detail
        assert new_id in await _assigned(client, laptop)
        row = await _agent_row(harness, "builder")
        assert row is not None
        assert row.description == "Builds things"

    async def test_definition_fields_need_the_capability(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        creator_id, creator_key = await _agent_with_key(
            harness, owner, "creator", can_manage_agents=True
        )
        new_id = await _created(client, creator_id, creator_key, "laptop")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=False
        )

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "model": "opus", "description": "changed"},
        )

        assert response.status_code == 403, response.text
        assert (
            "Ask your owner to enable 'can manage agents' for helper"
            in response.json()["detail"]
        )
        row = await _agent_row(harness, "builder")
        assert row is not None
        assert row.description == "Builds things"

    async def test_definition_fields_are_refused_for_an_unmanaged_agent(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        target_id, _ = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "instructions": "Do things."},
        )

        assert response.status_code == 400, response.text
        assert (
            "is not one of your owner's managed agents" in (response.json()["detail"])
        )

    async def test_another_owners_agent_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "grace")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        target_id, _ = await _agent_with_key(
            harness, stranger, "theirs", can_manage_agents=False
        )

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "description": "mine"},
        )

        assert response.status_code == 403, response.text

    async def test_advanced_config_is_checked_against_the_provider(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude"), provider("codex")]
        )
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")

        async def update(changes: dict[str, Any]) -> httpx.Response:
            return await _call(
                client,
                helper_id,
                "update_agent_detail",
                bearer(key),
                {"agent_id": new_id, **changes},
            )

        unknown = await update({"advanced_config": {"verbosity": "low"}})
        wrong_type = await update({"advanced_config": {"maxTurns": "ten"}})
        not_an_option = await update({"advanced_config": {"effort": "huge"}})
        on_create = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="other", advanced_config={"color": "teal"}),
        )
        set_for_claude = await update(
            {"advanced_config": {"effort": "high", "maxTurns": 10}}
        )
        leftover = await update(
            {"provider": "codex", "advanced_config": {"maxTurns": 10}}
        )

        assert unknown.status_code == 400, unknown.text
        assert "claude has no setting 'verbosity'" in unknown.json()["detail"]
        assert wrong_type.status_code == 400, wrong_type.text
        assert (
            "claude setting 'maxTurns' must be a number"
            in (wrong_type.json()["detail"])
        )
        assert not_an_option.status_code == 400, not_an_option.text
        assert (
            "claude setting 'effort' must be one of" in (not_an_option.json()["detail"])
        )
        assert on_create.status_code == 400, on_create.text
        assert on_create.json()["detail"].startswith("Nothing was created: ")
        assert "claude setting 'color'" in on_create.json()["detail"]
        assert await _agent_row(harness, "other") is None
        assert set_for_claude.status_code == 200, set_for_claude.text
        assert leftover.status_code == 400, leftover.text
        assert "codex has no setting 'maxTurns'" in leftover.json()["detail"]
        definition = (await _assigned(client, controller))[new_id]["definition"]
        assert definition["provider"] == "claude"
        assert definition["advanced_config"] == {"effort": "high", "maxTurns": 10}


class TestTheOwnerConfirms:
    """An agent may ask to change what another agent may do on its own; only
    the owner, in person, makes it so (`agent_change_requests`)."""

    async def _builder(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> tuple[User, EnrolledController, str, str, str]:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        return owner, controller, helper_id, key, new_id

    async def test_bypass_and_a_folder_wait_for_the_owner(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        before = (await _assigned(client, controller))[new_id]

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": new_id,
                "auto_approve": True,
                "directory": "/home/ada/.ssh",
                "model": "opus",
                "description": "Reads everything",
            },
        )

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        held = result["awaiting_confirmation"]
        assert held["status"] == "awaiting_confirmation"
        assert held["owner"] == "ada"
        assert held["confirm_with"] == "!agent-change builder confirm"
        assert held["needs_confirmation_for"] == ["auto_approve", "directory"]
        assert set(held["fields"]) == {"auto_approve", "directory", "model"}
        assert "ada" in held["message"]
        assert held["expires_in_seconds"] == 600
        assert "within 10 minutes" in held["message"]
        assert "Approve" in held["message"]
        assert "`!agent-change builder again`" in held["message"]
        # The managed change waits whole; the description is not managed.
        assert result["description"] == "Reads everything"
        assert result["managed"]["auto_approve"] is False
        assert result["managed"]["model"] is None
        after = (await _assigned(client, controller))[new_id]
        assert after["revision"] == before["revision"]
        assert after["definition"]["auto_approve"] is False
        [notice] = desk.posted
        assert "wants to change" in notice
        assert (
            "bypass mode on: every tool runs without asking anyone (was: off)" in notice
        )
        assert "`/home/ada/.ssh` (was: " in notice
        assert "- model `opus`\n" in notice
        assert "`!agent-change builder confirm`" in notice
        [asked] = await _audited(harness, "agent.change_requested")
        assert asked.target_id == new_id
        assert asked.actor_user_id is None
        assert asked.details["requested_by_agent_id"] == helper_id
        assert asked.details["needs_confirmation_for"] == ["auto_approve", "directory"]

    async def test_the_owner_confirming_makes_it_so(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True, "directory": "/srv/builds"},
        )

        shown = await desk.send(await desk.in_person(owner), "builder")
        reply = await desk.send(await desk.in_person(owner), "@builder confirm")

        assert "bypass mode on" in shown
        assert reply.startswith("Changed `builder`, as helper asked")
        definition = (await _assigned(client, controller))[new_id]["definition"]
        assert (definition["auto_approve"], definition["directory"]) == (
            True,
            "/srv/builds",
        )
        [confirmed] = await _audited(harness, "agent.change_confirmed")
        assert confirmed.actor_user_id == owner.id
        assert confirmed.details["requested_by_agent_name"] == "helper"
        assert await desk.send(await desk.in_person(owner), "builder confirm") == (
            "No change to `builder` is waiting to be confirmed in this room. A "
            "change an agent asks for expires after 10 minutes; its owner can "
            "reopen it with `!agent-change builder again`."
        )

    async def test_nobody_but_the_owner_confirms(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        admin = await add_member(harness.session_factory, "root")
        async with harness.session_factory() as session:
            await session.execute(
                update(User).where(User.id == admin.id).values(role="admin")
            )
            helper = await session.get(Agent, helper_id)
            assert helper is not None
            helper_client = await session.get(Client, helper.client_id)
            assert helper_client is not None
            await session.commit()
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )

        by_itself = await desk.send(helper_client.transport_user_id, "builder confirm")
        by_an_admin = await desk.send(await desk.in_person(admin), "builder confirm")
        by_nobody = await desk.send("@nobody:test", "builder drop")

        for refused in (by_itself, by_an_admin, by_nobody):
            assert "Only the agent's owner" in refused
            assert "Nothing was changed" in refused
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder")

    @pytest.mark.parametrize(
        ("suspended", "told"),
        [
            ("owner", "Your account is suspended"),
            ("helper", "`helper`, which asked for it, is suspended"),
            ("builder", "`builder` is suspended"),
        ],
    )
    async def test_nothing_is_made_once_someone_in_it_is_suspended(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        suspended: str,
        told: str,
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )
        async with harness.session_factory() as session:
            table, row_id = {
                "owner": (User, owner.id),
                "helper": (Agent, helper_id),
                "builder": (Agent, new_id),
            }[suspended]
            await session.execute(
                update(table)
                .where(table.id == row_id)
                .values(suspended_at=datetime.now(UTC), suspended_by_role="admin")
            )
            await session.commit()

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply == (
            f"⚠️ {told}, so the change helper asked for was dropped. Nothing was "
            "changed."
        )
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder") is None
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False
        assert await _audited(harness, "agent.change_confirmed") == []

    async def test_nothing_waits_in_a_room_that_takes_no_commands(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """A frozen room takes no `!agent-change`, so nothing is held there
        for the owner to confirm."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        async with harness.session_factory() as session:
            await session.execute(
                update(Room)
                .where(Room.id == desk.room_id)
                .values(frozen_at=datetime.now(UTC))
            )
            await session.commit()

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )

        assert response.status_code == 403, response.text
        assert "is frozen" in response.json()["detail"]
        assert desk.posted == []
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder") is None

    async def _held(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> tuple[User, EnrolledController, str, str]:
        """A change to `builder` waiting for its owner; with its nonce."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )
        waiting = desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert waiting is not None
        return owner, controller, new_id, waiting.nonce

    async def test_the_notice_carries_buttons_for_this_request(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        await self._held(harness, client, desk)

        waiting = desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert waiting is not None
        assert len(waiting.nonce) >= 12
        assert waiting.notice_event_id == "$posted"
        [extra] = desk.posted_extra
        change = extra[AGENT_CHANGE_KEY]
        assert change == {
            "agent": "builder",
            "nonce": waiting.nonce,
            "owner_id": waiting.owner_id,
            "owner": "ada",
            "text": waiting_text(waiting, "ada"),
            "expires_at": change["expires_at"],
        }
        assert change["text"].endswith("Only ada can approve")
        assert "!agent-change" not in change["text"]
        assert abs(change["expires_at"] - datetime.now(UTC).timestamp() - 600) <= 5
        assert AGENT_CHANGE_SETTLED_KEY not in extra
        buttons = card_buttons(parse_ui_spec(extra[UI_CONTENT_KEY]))
        assert [(b.id, b.label, b.style, b.value) for b in buttons] == [
            ("confirm", "Approve", "primary", waiting.nonce),
            ("drop", "Drop", "danger", waiting.nonce),
        ]
        # The room message says what to type: it still works everywhere.
        assert desk.posted[0].endswith(
            "ada can reply `!agent-change builder confirm` or `… drop` within "
            "10 minutes."
        )

    async def test_a_press_confirms_and_settles_the_notice(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, new_id, nonce = await self._held(harness, client, desk)

        reply = await desk.send(await desk.in_person(owner), f"builder confirm {nonce}")

        assert reply.startswith("Changed `builder`, as helper asked")
        settled = desk.reply_extras[-1][AGENT_CHANGE_SETTLED_KEY]
        assert {k: v for k, v in settled.items() if k != "text"} == {
            "notice_event_id": "$posted",
            "agent": "builder",
            "nonce": nonce,
            "state": "approved",
            "brief": reply,
        }
        assert settled["text"] == (
            "🛠️ **helper** wants to change **builder**\n\n"
            "- bypass mode on: every tool runs without asking anyone\n\n"
            "✅ **Approved by someone** · builder was changed"
        )
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is True

    async def test_a_typed_drop_settles_the_notice_too(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, _controller, _new_id, nonce = await self._held(harness, client, desk)

        await desk.send(await desk.in_person(owner), "builder drop")

        settled = desk.reply_extras[-1][AGENT_CHANGE_SETTLED_KEY]
        assert (settled["nonce"], settled["state"]) == (nonce, "dropped")
        assert settled["text"].endswith("✖️ **Dropped by someone** · nothing changed")

    async def test_a_button_for_an_earlier_request_changes_nothing(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, new_id, _nonce = await self._held(harness, client, desk)

        reply = await desk.send(await desk.in_person(owner), "builder confirm stale")

        assert reply == "That button is for an earlier request; nothing was changed."
        assert desk.reply_extras[-1] is None
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False

    async def test_a_press_for_a_request_replaced_meanwhile_takes_nothing(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """Request A waits; the owner presses A's button; while that press is
        checked, A goes and B is asked for. The press decides nothing, and B
        still waits for its own answer."""
        owner, controller, new_id, nonce_a = await self._held(harness, client, desk)
        requests = desk.host._agent_requests
        a = requests.waiting_change(desk.room_id, "builder")
        assert a is not None
        b = replace(a, nonce="nonce-b", summary=("something else",))
        take = requests.take_change_async

        async def replaced_then_take(room_id: str, name: str, **kw: Any) -> Any:
            requests.take_change(room_id, name)
            requests.hold_change(room_id, b)
            return await take(room_id, name, **kw)

        requests.take_change_async = replaced_then_take  # type: ignore[method-assign]

        reply = await desk.send(
            await desk.in_person(owner), f"builder confirm {nonce_a}"
        )

        assert reply == "That button is for an earlier request; nothing was changed."
        assert requests.waiting_change(desk.room_id, "builder") is b
        assert desk.reply_extras[-1] is None
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False

    @staticmethod
    async def _lapsed(desk: OwnersDesk, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every change waiting in the desk past its expiry, and announced."""
        later = datetime.now(UTC) + timedelta(
            seconds=agent_admin.CHANGE_CONFIRM_SECONDS + 1
        )
        monkeypatch.setattr(agent_admin, "_wall_now", lambda: later)
        assert await desk.host._agent_requests.claim_lapsed_async()

    async def test_the_owner_reopens_an_expired_request_for_ten_minutes(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, controller, new_id, nonce = await self._held(harness, client, desk)
        await self._lapsed(desk, monkeypatch)
        assert (
            await desk.send(await desk.in_person(owner), "builder confirm")
        ).startswith("No change to `builder` is waiting")

        reply = await desk.send(await desk.in_person(owner), f"builder again {nonce}")

        assert reply == (
            "Reopened the change helper asked for to `builder`. ada can reply "
            "`!agent-change builder confirm` or `… drop` within 10 minutes."
        )
        waiting = desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert waiting is not None and waiting.nonce == nonce
        settled = desk.reply_extras[-1][AGENT_CHANGE_SETTLED_KEY]
        assert settled == {
            "notice_event_id": "$posted",
            "agent": "builder",
            "nonce": nonce,
            "state": "waiting",
            "text": waiting_text(waiting, "ada"),
            "brief": "Reopened for 10 minutes.",
            "expires_at": int(
                (agent_admin._wall_now() + timedelta(minutes=10)).timestamp()
            ),
        }
        confirmed = await desk.send(
            await desk.in_person(owner), f"builder confirm {nonce}"
        )
        assert confirmed.startswith("Changed `builder`, as helper asked")
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is True

    async def test_a_typed_again_needs_no_nonce(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, _controller, _new_id, nonce = await self._held(harness, client, desk)
        await self._lapsed(desk, monkeypatch)

        reply = await desk.send(await desk.in_person(owner), "@builder again")

        assert reply.startswith("Reopened the change helper asked for")
        again = await desk.send(await desk.in_person(owner), f"builder again {nonce}")
        assert again == (
            "The change to `builder` is already waiting for its owner. Nothing "
            "was changed."
        )

    async def test_only_the_owner_reopens_it(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _owner, _controller, _new_id, nonce = await self._held(harness, client, desk)
        await self._lapsed(desk, monkeypatch)
        other = await add_member(harness.session_factory, "eve")

        reply = await desk.send(await desk.in_person(other), f"builder again {nonce}")

        assert reply.startswith("⚠️ Only the agent's owner can reopen a change")
        assert desk.reply_extras[-1] is None
        requests = desk.host._agent_requests
        assert await requests.lapsed_change_async(desk.room_id, "builder") is not None
        assert requests.waiting_change(desk.room_id, "builder") is None

    async def test_a_request_whose_agent_changed_since_is_not_reopened(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=False
        )
        target_id, _ = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == target_id)
                .values(addressing_policy=default_agent_policy().model_dump())
            )
            await session.commit()
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "addressing": "anyone"},
        )
        waiting = desk.host._agent_requests.waiting_change(desk.room_id, "plain")
        assert waiting is not None
        await self._lapsed(desk, monkeypatch)
        narrowed = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "addressing": "owner_only"},
        )
        assert narrowed.status_code == 200, narrowed.text

        reply = await desk.send(
            await desk.in_person(owner), f"plain again {waiting.nonce}"
        )

        assert reply == (
            "⚠️ The change helper asked for was not reopened: `plain` has changed "
            "since it was asked for, so it would not do what you were shown. "
            "Nothing was changed; ask the agent again if it is still wanted."
        )
        settled = desk.reply_extras[-1][AGENT_CHANGE_SETTLED_KEY]
        assert settled["state"] == "stale"
        assert settled["text"].endswith(
            "✖️ **Not reopened** · `plain` has changed since it was asked for, "
            "so it would not do what you were shown"
        )
        requests = desk.host._agent_requests
        assert await requests.lapsed_change_async(desk.room_id, "plain") is None
        row = await _agent_row(harness, "plain")
        assert row is not None
        assert parse_policy(row.addressing_policy) == owner_only_policy([])

    async def test_a_request_replaced_by_a_newer_one_is_not_reopened(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )
        first = desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert first is not None
        await self._lapsed(desk, monkeypatch)

        second = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "directory": "/srv/builds"},
        )
        assert second.status_code == 200, second.text
        # The newer notice tells the older one it was replaced.
        replaced = desk.posted_extra[-1][AGENT_CHANGE_SETTLED_KEY]
        assert (replaced["nonce"], replaced["state"]) == (first.nonce, "replaced")
        assert replaced["text"].endswith("⌛ **Expired** · a newer request replaced it")

        reply = await desk.send(
            await desk.in_person(owner), f"builder again {first.nonce}"
        )

        assert reply == (
            "A newer request for `builder` replaced this one. Nothing was changed."
        )
        waiting = desk.host._agent_requests.waiting_change(desk.room_id, "builder")
        assert waiting is not None and waiting.nonce != first.nonce

    async def test_again_on_a_request_from_an_older_version_is_refused_clearly(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """A change the release before this held, which expired after it
        deployed: it lacks what its notice needs, so it is not reopened."""
        owner, _controller, _helper_id, _key, new_id = await self._builder(
            harness, client
        )
        requests = AgentRequests(session_factory=harness.session_factory)
        desk.host._agent_requests = requests
        async with harness.session_factory() as session:
            session.add(
                PendingAgentRequest(
                    tenant_id=TENANT_ZERO_ID,
                    room_id=desk.room_id,
                    kind="change",
                    target_key="builder",
                    payload={
                        "requested_by_id": "agent-helper",
                        "requested_by": "helper",
                        "owner_id": owner.id,
                        "agent_name": "builder",
                        "agent_id": new_id,
                        "fields": ["auto_approve"],
                        "summary": ["bypass mode on"],
                        "action": None,
                        "nonce": "n-old",
                        "notice_event_id": "$old",
                    },
                    expires_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
            await session.commit()
        assert await requests.claim_lapsed_async() == []

        reply = await desk.send(await desk.in_person(owner), "builder again n-old")

        assert reply == (
            "This request is from an older version of Switch and can't be "
            "reopened; ask the agent again. Nothing was changed."
        )
        assert desk.reply_extras[-1] is None

    async def test_a_press_by_someone_else_leaves_it_for_the_owner(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        _owner, _controller, _new_id, nonce = await self._held(harness, client, desk)
        other = await add_member(harness.session_factory, "eve")

        reply = await desk.send(await desk.in_person(other), f"builder confirm {nonce}")

        assert "Only the agent's owner" in reply
        assert desk.reply_extras[-1] is None
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder")

    async def test_a_suspension_settles_the_notice_as_dropped(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, _controller, new_id, nonce = await self._held(harness, client, desk)
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == new_id)
                .values(suspended_at=datetime.now(UTC), suspended_by_role="admin")
            )
            await session.commit()

        await desk.send(await desk.in_person(owner), f"builder confirm {nonce}")

        settled = desk.reply_extras[-1][AGENT_CHANGE_SETTLED_KEY]
        assert settled["notice_event_id"] == "$posted"
        assert settled["state"] == "dropped"
        assert settled["text"].endswith(
            "✖️ **Dropped** · `builder` is suspended; nothing changed"
        )

    async def test_the_owner_may_drop_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )

        reply = await desk.send(await desk.in_person(owner), "builder drop")

        assert reply.startswith("Dropped the change helper asked for")
        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder") is None
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False

    async def test_it_lapses(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        now = [datetime.now(UTC)]
        monkeypatch.setattr(agent_admin, "_wall_now", lambda: now[0])
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )

        now[0] += timedelta(seconds=agent_admin.CHANGE_CONFIRM_SECONDS)
        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("No change to `builder` is waiting")
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False

    async def test_one_change_waits_per_agent(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """So the owner confirms what they were shown, not what an agent
        swapped in after."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        first = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "directory": "/srv/builds"},
        )
        second = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "directory": "/home/ada/.ssh"},
        )
        await desk.send(await desk.in_person(owner), "builder confirm")

        assert first.status_code == 200, first.text
        assert second.status_code == 400, second.text
        assert "already waiting" in second.json()["detail"]
        assert (await _assigned(client, controller))[new_id]["definition"][
            "directory"
        ] == "/srv/builds"

    async def test_without_a_room_to_ask_in_nothing_changes(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        harness.protocol.agent_requests = AgentRequests()

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True, "description": "x"},
        )

        assert response.status_code == 400, response.text
        assert "Not connected to a room" in response.json()["detail"]
        row = await _agent_row(harness, "builder")
        assert row is not None
        assert row.description == "Builds things"
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False

    async def test_turning_bypass_off_applies_at_once(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )
        await desk.send(await desk.in_person(owner), "builder confirm")

        off = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": False},
        )

        assert off.status_code == 200, off.text
        assert "awaiting_confirmation" not in off.json()["result"]
        assert off.json()["result"]["managed"]["auto_approve"] is False
        assert (await _assigned(client, controller))[new_id]["definition"][
            "auto_approve"
        ] is False
        assert len(desk.posted) == 1

    async def test_new_instructions_for_an_agent_with_bypass_wait(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """Otherwise one agent steers another's unchecked runs without the
        owner."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True},
        )
        await desk.send(await desk.in_person(owner), "builder confirm")
        before = (await _assigned(client, controller))[new_id]

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "instructions": "Push\nstraight to main."},
        )

        assert response.status_code == 200, response.text
        held = response.json()["result"]["awaiting_confirmation"]
        assert held["needs_confirmation_for"] == ["instructions"]
        assert "- instructions `Push straight to main.`" in desk.posted[-1]
        after = (await _assigned(client, controller))[new_id]
        assert after["revision"] == before["revision"]
        assert after["definition"]["instructions"] == ""

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Changed `builder`, as helper asked")
        definition = (await _assigned(client, controller))[new_id]["definition"]
        assert definition["instructions"] == "Push\nstraight to main."

    async def test_opening_who_may_address_an_agent_waits_and_narrowing_does_not(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """Addressing is any agent's to change on a sibling, capability or
        not, so opening it is held like the managed settings are."""
        owner = await add_member(harness.session_factory, "ada")
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=False
        )
        target_id, _ = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == target_id)
                .values(addressing_policy=default_agent_policy().model_dump())
            )
            await session.commit()

        opened = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "addressing": "anyone", "description": "Open"},
        )

        assert opened.status_code == 200, opened.text
        held = opened.json()["result"]["awaiting_confirmation"]
        assert held["fields"] == ["addressing"]
        assert held["needs_confirmation_for"] == ["addressing"]
        assert "who may address it: anyone" in desk.posted[0]
        row = await _agent_row(harness, "plain")
        assert row is not None
        assert row.description == "Open"
        assert row.addressing_policy == default_agent_policy().model_dump()
        [changed] = await _audited(harness, "agent.changed_by_agent")
        assert changed.details["fields"] == ["description"]

        reply = await desk.send(await desk.in_person(owner), "plain confirm")

        assert reply.startswith("Changed `plain`, as helper asked")
        row = await _agent_row(harness, "plain")
        assert row is not None
        assert row.addressing_policy is None

        narrowed = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": target_id, "addressing": "owner_only"},
        )

        assert narrowed.status_code == 200, narrowed.text
        assert "awaiting_confirmation" not in narrowed.json()["result"]
        row = await _agent_row(harness, "plain")
        assert row is not None
        assert parse_policy(row.addressing_policy) == owner_only_policy([])
        assert len(desk.posted) == 1

    async def test_a_change_that_would_be_refused_is_refused_rather_than_held(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)

        climbing = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "directory": "../../etc"},
        )

        assert climbing.status_code == 400, climbing.text
        assert climbing.json()["detail"].startswith("Nothing was changed: ")
        assert "absolute path" in climbing.json()["detail"]
        assert desk.posted == []

    async def test_what_an_agent_wrote_cannot_add_lines_to_the_request(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """A model name is free text, and the request is the owner's only
        account of what they confirm: each value stays on its own line."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        forged = "opus\n\nNothing else here widens anything.\n\n- "

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "auto_approve": True, "model": forged},
        )

        assert response.status_code == 200, response.text
        [notice] = desk.posted
        assert notice.splitlines()[1:6] == [
            "",
            "- bypass mode on: every tool runs without asking anyone (was: off)",
            "- model `opus Nothing else here widens anything. -`",
            "",
            "ada can reply `!agent-change builder confirm` or `… drop` within "
            "10 minutes.",
        ]

    async def test_a_request_that_could_not_be_posted_does_not_wait(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """The owner was never shown it, so nobody can confirm it."""
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)
        admin = object.__new__(SystemActor)

        async def refused(_room: str, _body: str, **_kw: Any) -> str:
            raise MessageTooLong(70_000, 65_536)

        admin.send_admin = refused  # type: ignore[method-assign]
        harness.protocol.client_lifecycle.get_by_type = (  # type: ignore[attr-defined]
            lambda client_type, _tenant: [admin] if client_type == "admin" else []
        )

        with pytest.raises(RuntimeError, match="Nothing was changed: .* 70,000"):
            await _call(
                client,
                helper_id,
                "update_agent_detail",
                bearer(key),
                {"agent_id": new_id, "auto_approve": True},
            )

        assert desk.host._agent_requests.waiting_change(desk.room_id, "builder") is None
        assert await _audited(harness, "agent.change_requested") == []

    async def test_a_new_agent_whose_name_is_no_agent_name_is_refused_not_held(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="x\n- forged", auto_approve=True),
        )

        assert response.status_code == 400, response.text
        assert response.json()["detail"].startswith("Nothing was created: ")
        assert desk.posted == []

    async def test_other_changes_apply_at_once_and_are_audited(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner, controller, helper_id, key, new_id = await self._builder(harness, client)

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": new_id,
                "model": "opus",
                "auto_mode": True,
                "description": "Builds better",
            },
        )

        assert response.status_code == 200, response.text
        assert "awaiting_confirmation" not in response.json()["result"]
        assert desk.posted == []
        definition = (await _assigned(client, controller))[new_id]["definition"]
        assert definition["model"] == "opus"
        [changed] = await _audited(harness, "agent.changed_by_agent")
        assert changed.target_id == new_id
        assert changed.actor_user_id is None
        assert changed.details["changed_by_agent_id"] == helper_id
        assert set(changed.details["fields"]) == {"description", "model", "auto_mode"}
        [created] = await _audited(harness, "agent.created_by_agent")
        assert created.target_id == new_id
        assert created.details["created_by_agent_name"] == "helper"

    async def test_a_new_agent_with_bypass_or_its_own_folder_waits(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        bypass = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", auto_approve=True),
        )
        folder = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="reader", directory="/home/ada/project"),
        )
        own = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="plain", directory=f"{WORKSPACES_DIR}/plain"),
        )

        assert bypass.status_code == 200, bypass.text
        assert bypass.json()["result"]["status"] == "awaiting_confirmation"
        assert bypass.json()["result"]["machine"] == {
            "id": controller.controller_id,
            "name": "laptop",
        }
        assert folder.json()["result"]["needs_confirmation_for"] == ["directory"]
        assert await _agent_row(harness, "builder") is None
        assert await _agent_row(harness, "reader") is None
        assert own.json()["result"]["name"] == "plain"
        assert len(desk.posted) == 2
        assert "wants to create the agent `builder`" in desk.posted[0]

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Created `builder`, as helper asked")
        created = await _agent_row(harness, "builder")
        assert created is not None
        assert (await _assigned(client, controller))[created.id]["definition"][
            "auto_approve"
        ] is True
        [confirmed] = await _audited(harness, "agent.change_confirmed")
        assert confirmed.details["agent_name"] == "builder"

    async def test_a_new_agent_with_the_providers_own_bypass_waits(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """`permissionMode: bypassPermissions` skips every check as bypass
        mode does, so it waits for the owner on its own, with no bypass mode
        and no folder beside it."""
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body(
                "laptop", advanced_config={"permissionMode": "bypassPermissions"}
            ),
        )

        assert response.status_code == 200, response.text
        held = response.json()["result"]
        assert held["status"] == "awaiting_confirmation"
        assert held["needs_confirmation_for"] == ["advanced_config"]
        assert held["confirm_with"] == "!agent-change builder confirm"
        assert await _agent_row(harness, "builder") is None
        assert await _audited(harness, "agent.created_by_agent") == []
        [notice] = desk.posted
        assert "wants to create the agent `builder`" in notice
        assert "permissionMode=bypassPermissions" in notice

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Created `builder`, as helper asked")
        created = await _agent_row(harness, "builder")
        assert created is not None
        definition = (await _assigned(client, controller))[created.id]["definition"]
        assert definition["advanced_config"] == {"permissionMode": "bypassPermissions"}
        assert definition["auto_approve"] is False

    async def test_the_providers_own_bypass_on_an_agent_waits(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        before = (await _assigned(client, controller))[new_id]

        response = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {
                "agent_id": new_id,
                "advanced_config": {"permissionMode": "bypassPermissions"},
            },
        )

        assert response.status_code == 200, response.text
        result = response.json()["result"]
        held = result["awaiting_confirmation"]
        assert held["needs_confirmation_for"] == ["advanced_config"]
        assert result["managed"]["advanced_config"] == {}
        after = (await _assigned(client, controller))[new_id]
        assert after["revision"] == before["revision"]
        assert after["definition"]["advanced_config"] == {}
        [notice] = desk.posted
        assert "permissionMode=bypassPermissions" in notice

        await desk.send(await desk.in_person(owner), "builder confirm")

        confirmed = (await _assigned(client, controller))[new_id]["definition"]
        assert confirmed["advanced_config"] == {"permissionMode": "bypassPermissions"}

    async def test_the_providers_own_auto_mode_waits_and_turning_it_off_does_not(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """`permissionMode: auto` lets the provider's own review decide, as
        `auto_mode` does, so turning it on waits as turning `auto_mode` on
        does."""
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        new_id = await _created(client, helper_id, key, "laptop")
        before = (await _assigned(client, controller))[new_id]

        on = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "advanced_config": {"permissionMode": "auto"}},
        )

        assert on.status_code == 200, on.text
        held = on.json()["result"]["awaiting_confirmation"]
        assert held["needs_confirmation_for"] == ["advanced_config"]
        after = (await _assigned(client, controller))[new_id]
        assert after["revision"] == before["revision"]
        assert after["definition"]["advanced_config"] == {}
        [notice] = desk.posted
        assert "permissionMode=auto" in notice

        await desk.send(await desk.in_person(owner), "builder confirm")
        confirmed = (await _assigned(client, controller))[new_id]["definition"]
        assert confirmed["advanced_config"] == {"permissionMode": "auto"}

        off = await _call(
            client,
            helper_id,
            "update_agent_detail",
            bearer(key),
            {"agent_id": new_id, "advanced_config": {"permissionMode": "default"}},
        )

        assert off.status_code == 200, off.text
        assert "awaiting_confirmation" not in off.json()["result"]
        assert off.json()["result"]["managed"]["advanced_config"] == {
            "permissionMode": "default"
        }
        assert len(desk.posted) == 1

    async def test_a_new_agent_in_the_providers_own_auto_mode_is_made_at_once(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        """As a new agent in auto mode is: it is made in auto mode unless it
        says otherwise."""
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        response = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", advanced_config={"permissionMode": "auto"}),
        )

        assert response.status_code == 200, response.text
        created = response.json()["result"]
        assert created["name"] == "builder"
        definition = (await _assigned(client, controller))[created["agent_id"]][
            "definition"
        ]
        assert definition["advanced_config"] == {"permissionMode": "auto"}
        assert desk.posted == []

    async def test_a_new_agent_that_would_be_refused_is_refused_rather_than_held(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        offline = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("nowhere", auto_approve=True),
        )
        taken = await _call(
            client,
            helper_id,
            "create_agent",
            bearer(key),
            _create_body("laptop", name="helper", auto_approve=True),
        )

        assert offline.status_code == 400, offline.text
        assert (
            "has no machine with the id or name 'nowhere'" in (offline.json()["detail"])
        )
        assert taken.status_code == 400, taken.text
        assert "already exists" in taken.json()["detail"]
        assert desk.posted == []

    async def test_a_service_grant_waits_and_taking_it_away_does_not(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        desk: OwnersDesk,
    ) -> None:
        """Giving another agent the owner's connection to a service waits
        for the owner; taking it away again applies at once."""
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            await connect_github(session, owner.id, TEST_KEYRING)
            await session.commit()
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        made = await _call(
            client, helper_id, "create_agent", bearer(key), _create_body("laptop")
        )
        assert made.json()["result"]["name"] == "builder", made.text

        async def grants() -> list[ServiceGrant]:
            async with harness.session_factory() as session:
                return list((await session.execute(select(ServiceGrant))).scalars())

        held = await _call(
            client,
            helper_id,
            "set_agent_service",
            bearer(key),
            {
                "agent_name": "builder",
                "service": "github",
                "access": "write",
                "resources": {"repositories": ["acme/widgets"]},
            },
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert held.json()["result"]["confirm_with"] == "!agent-change builder confirm"
        assert await grants() == []
        assert "wants to give **builder** access to a service" in desk.posted[-1]

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Changed `builder`, as helper asked"), reply
        (grant,) = await grants()
        assert (grant.service, grant.access) == ("github", "write")

        removed = await _call(
            client,
            helper_id,
            "remove_agent_service",
            bearer(key),
            {"agent_name": "builder", "service": "github"},
        )

        assert removed.status_code == 200, removed.text
        assert removed.json()["result"]["agent"] == "builder"
        assert await grants() == []


class TestAnAgentAsksForAServiceOfItsOwn:
    """`request_own_service`: an agent asks for its owner's connection to a
    service for itself, and only its owner makes it so."""

    async def test_it_waits_for_the_owner_and_then_grants_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            await connect_github(session, owner.id, TEST_KEYRING)
            await session.commit()
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )

        async def grants() -> list[ServiceGrant]:
            async with harness.session_factory() as session:
                return list((await session.execute(select(ServiceGrant))).scalars())

        held = await _call(
            client,
            builder_id,
            "request_own_service",
            as_builder,
            {
                "service": "github",
                "access": "write",
                "resources": {"repositories": ["acme/widgets"]},
            },
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert await grants() == []
        assert "wants to use a service itself" in desk.posted[-1]

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Changed `builder`, as builder asked"), reply
        (grant,) = await grants()
        assert (grant.agent_id, grant.service, grant.access) == (
            builder_id,
            "github",
            "write",
        )

    async def test_nobody_but_the_owner_can_approve_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "ben")
        async with harness.session_factory() as session:
            await connect_github(session, owner.id, TEST_KEYRING)
            await session.commit()
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        held = await _call(
            client,
            builder_id,
            "request_own_service",
            as_builder,
            {"service": "github", "resources": {"repositories": ["acme/widgets"]}},
        )
        assert held.status_code == 200, held.text

        reply = await desk.send(await desk.in_person(stranger), "builder confirm")

        assert "Only the agent's owner" in reply
        async with harness.session_factory() as session:
            assert list((await session.execute(select(ServiceGrant))).scalars()) == []

    async def test_a_service_the_owner_has_not_connected_is_refused(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        posted = len(desk.posted)

        refused = await _call(
            client,
            builder_id,
            "request_own_service",
            as_builder,
            {"service": "github", "resources": {"repositories": ["acme/widgets"]}},
        )

        assert refused.status_code == 400, refused.text
        assert len(desk.posted) == posted


async def _restricted(harness: Harness, agent_id: str) -> None:
    """Give the agent the policy a new agent has: its owner and their agents."""
    async with harness.session_factory() as session:
        await AgentStore().update(
            session,
            agent_id,
            addressing_policy=default_agent_policy().model_dump(),
        )
        await session.commit()


async def _rules(harness: Harness, agent_id: str) -> list[dict[str, Any]]:
    async with harness.session_factory() as session:
        agent = await AgentStore().get(session, agent_id)
    assert agent is not None and agent.addressing_policy is not None
    return agent.addressing_policy["rules"]


class TestARuleWaitsForTheOwner:
    """An agent asks for a rule letting more people or agents talk to an
    agent, itself included; only the owner adds it (`request_agent_rule`)."""

    async def test_an_agent_asks_for_itself_and_the_rule_is_added_to_the_others(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )
        await _restricted(harness, solo_id)
        before = await _rules(harness, solo_id)

        held = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {"agent_name": "solo", "anyone": True, "room_ids": [desk.room_id]},
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert await _rules(harness, solo_id) == before
        assert "wants to let more people or agents talk to it" in desk.posted[-1]
        assert "let anyone talk to it in desk" in desk.posted[-1]

        reply = await desk.send(await desk.in_person(owner), "solo confirm")

        assert reply.startswith("Changed `solo`, as solo asked"), reply
        after = await _rules(harness, solo_id)
        assert after[:-1] == before
        assert (after[-1]["rooms"], after[-1]["users"], after[-1]["agents"]) == (
            [desk.room_id],
            "*",
            "*",
        )

    async def test_another_agent_needs_can_manage_agents(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )
        other_id, _ = await _agent_with_key(
            harness, owner, "other", can_manage_agents=False
        )
        await _restricted(harness, other_id)

        refused = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {"agent_name": "other", "agent_names": ["solo"]},
        )

        assert refused.status_code != 200, refused.text
        assert desk.posted == []

    async def test_a_username_nobody_has_is_refused_and_nothing_is_posted(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )
        await _restricted(harness, solo_id)

        refused = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {"agent_name": "solo", "user_names": ["nobody"]},
        )

        assert "nobody in this workspace is named 'nobody'" in refused.text
        assert desk.posted == []

    async def test_someone_with_only_a_switch_account_is_named_by_their_email(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        colleague = await add_member(harness.session_factory, "ben")
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )
        await _restricted(harness, solo_id)

        held = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {
                "agent_name": "solo",
                "user_names": [colleague.email.upper()],
                "room_ids": [desk.room_id],
            },
        )

        assert held.status_code == 200, held.text
        assert colleague.email in desk.posted[-1]
        await desk.send(await desk.in_person(owner), "solo confirm")
        assert (await _rules(harness, solo_id))[-1]["users"] == [colleague.id]

    async def test_a_chat_account_in_another_workspace_is_not_found(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )
        await _restricted(harness, solo_id)
        async with harness.session_factory() as session:
            session.add(Tenant(id="tenant-other", slug="other", name="Other"))
            await session.flush()
            local_bridge_client = Client(
                transport_user_id="@bridge-local:test",
                display_name="bridge",
                type="collaboration_bridge",
            )
            local_user_client = Client(
                transport_user_id="@sam-local:test",
                display_name="sam",
                type="external_user",
            )
            session.add_all([local_bridge_client, local_user_client])
            await session.flush()
            local_bridge = CollaborationBridge(
                type="slack",
                display_name="Slack",
                client_id=local_bridge_client.id,
                status="active",
            )
            session.add(local_bridge)
            await session.flush()
            local_sam = ExternalUser(
                bridge_id=local_bridge.id,
                external_user_id="U-sam-local",
                external_username="sam",
                client_id=local_user_client.id,
            )
            session.add(local_sam)
            await session.commit()
            local_sam_id = local_sam.id
        async with tenant_session(harness.session_factory, "tenant-other") as session:
            bridge_client = Client(
                type="bridge",
                transport_user_id="@other-slack-bridge:test",
                display_name="other slack",
            )
            account_client = Client(
                type="external_user",
                transport_user_id="@other-slack-user:test",
                display_name="outsider",
            )
            shared_client = Client(
                type="external_user",
                transport_user_id="@other-slack-sam:test",
                display_name="sam",
            )
            session.add_all([bridge_client, account_client, shared_client])
            await session.flush()
            bridge = CollaborationBridge(
                type="slack",
                display_name="Other Slack",
                status="active",
                is_default=True,
                client_id=bridge_client.id,
            )
            session.add(bridge)
            await session.flush()
            session.add_all(
                [
                    ExternalUser(
                        bridge_id=bridge.id,
                        external_user_id="U-OUTSIDER",
                        external_username="outsider",
                        client_id=account_client.id,
                    ),
                    ExternalUser(
                        bridge_id=bridge.id,
                        external_user_id="U-SAM-OTHER",
                        external_username="sam",
                        client_id=shared_client.id,
                    ),
                ]
            )
            await session.commit()

        refused = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {"agent_name": "solo", "user_names": ["outsider"]},
        )

        assert refused.status_code != 200, refused.text
        assert "nobody in this workspace is named 'outsider'" in refused.text
        assert desk.posted == []

        held = await _call(
            client,
            solo_id,
            "request_agent_rule",
            bearer(key),
            {
                "agent_name": "solo",
                "user_names": ["sam"],
                "room_ids": [desk.room_id],
            },
        )

        assert held.status_code == 200, held.text
        await desk.send(await desk.in_person(owner), "solo confirm")
        assert (await _rules(harness, solo_id))[-1]["users"] == [local_sam_id]


class TestGetAdvancedConfig:
    async def test_lists_the_providers_fields(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )

        codex = await _call(
            client, agent_id, "get_advanced_config", bearer(key), {"provider": "codex"}
        )
        cursor = await _call(
            client, agent_id, "get_advanced_config", bearer(key), {"provider": "cursor"}
        )
        unknown = await _call(
            client, agent_id, "get_advanced_config", bearer(key), {"provider": "vim"}
        )

        assert codex.status_code == 200, codex.text
        fields = codex.json()["result"]
        assert [field["key"] for field in fields] == [
            "effort",
            "verbosity",
            "reasoningSummary",
            "webSearch",
            "compactAtTokens",
        ]
        assert fields[3]["options"] == [
            {"value": "", "label": "Default"},
            {"value": "true", "label": "On"},
            {"value": "false", "label": "Off"},
        ]
        assert cursor.status_code == 200, cursor.text
        assert cursor.json()["result"] == []
        assert unknown.status_code == 400, unknown.text
        assert "unknown provider 'vim'" in unknown.json()["detail"]


SOLO_TEMPLATE = """\
params:
  where: { type: machine, default: [$first] }
agent:
  name: solo
  description: Works alone
  instructions: Work alone.
  provider: claude
  directory: "{$agents_dir}/{agent}"
  isolation: isolated
  addressing: owner-agents
  repo: https://github.com/acme/widgets
  connections:
    - { service: github, repos: [acme/widgets] }
"""


class _NoRooms:
    """The room half of the template engine, for templates with no room:
    only the builtins an agent's fields may read."""

    async def builtins_for(self, **kwargs: Any) -> dict[str, str]:
        return {"$creator": kwargs["name"], "$creator_email": kwargs["email"]}

    async def resolve_defaults(
        self, text: str, inputs: dict[str, Any] | None, **kwargs: Any
    ) -> dict[str, Any] | None:
        return inputs


async def _template(harness: Harness, owner: User, content: str) -> str:
    harness.protocol.config.template_max_bytes = 64 * 1024  # type: ignore[attr-defined]
    harness.protocol.config.feature_flags = {
        "agent_management": True,
        "additional_agent_providers": True,
    }  # type: ignore[attr-defined]
    harness.protocol.room_yaml_service = _NoRooms  # type: ignore[assignment,method-assign]
    async with harness.session_factory() as session:
        template = Template(
            owner_id=owner.id,
            name="solo",
            description="One agent",
            kind="agent",
            content=content,
        )
        session.add(template)
        await session.commit()
        return template.id


async def _as_owner(
    harness: Harness, client: httpx.AsyncClient, owner: User, content: str
) -> httpx.Response:
    """`content` run by its owner in Switch Console, once `_template` has
    set the server up for templates."""
    harness.gateway_app.include_router(rooms_router, prefix="/rooms")
    harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = lambda: (
        _NoRooms()
    )
    return await client.post(
        "/gateway/rooms/from-template-document",
        json={"template": content, "template_name": "solo"},
        cookies=cookies_for(owner),
    )


@pytest.fixture
def _short_listen(monkeypatch: pytest.MonkeyPatch) -> None:
    """No agent client starts in these tests; do not wait long for one."""
    monkeypatch.setattr(definitions, "LISTEN_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(gateway_rooms, "LISTEN_TIMEOUT_SECONDS", 0.1)


@pytest.mark.usefixtures("_short_listen")
class TestRunTemplateCreatesManagedAgents:
    """A template run through the real management service and broker: the
    agent is created on the owner's machine with its definition, addressing
    and GitHub grant, or refused with management's reason and nothing made."""

    async def test_creates_the_agent_with_its_definition_and_grant(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        """An agent running the template is refused the connection, which its
        owner has to confirm; the owner running it gets the agent and grant."""
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            await connect_github(session, owner.id, TEST_KEYRING)
            await session.commit()
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        template_id = await _template(harness, owner, SOLO_TEMPLATE)

        refused = await _call(
            client,
            agent_id,
            "run_template",
            bearer(key),
            {"template_id": template_id},
        )

        assert refused.status_code == 400, refused.text
        assert "(needs_owner_confirmation)" in refused.json()["detail"]
        assert await _agent_row(harness, "solo") is None

        response = await _as_owner(harness, client, owner, SOLO_TEMPLATE)

        assert response.status_code == 201, response.text
        (created,) = response.json()["created_agents"]
        assert created["name"] == "solo"
        assert created["machine"] == {"id": controller.controller_id, "name": "laptop"}
        agent = await _agent_row(harness, "solo")
        assert agent is not None and agent.owner_id == owner.id
        assert agent.addressing_policy == addressing_policy_for(
            "owner_and_owner_agents"
        )
        async with harness.session_factory() as session:
            row = (
                await session.execute(
                    select(AgentDefinition).where(AgentDefinition.agent_id == agent.id)
                )
            ).scalar_one()
            grant = (
                await session.execute(
                    select(ServiceGrant).where(ServiceGrant.agent_id == agent.id)
                )
            ).scalar_one()
        assert row.controller_id == controller.controller_id
        assert row.definition["isolation"] == "isolated"
        assert row.definition["auto_mode"] is True
        assert row.definition["directory"] == f"{WORKSPACES_DIR}/solo"
        assert (
            "clone https://github.com/acme/widgets into it"
            in row.definition["instructions"]
        )
        assert (grant.service, grant.resources) == (
            "github",
            {"installation_id": 123, "repository_ids": [456]},
        )
        assert harness.vendor.resolved == [["acme/widgets"]]

    async def test_an_offline_machine_refuses_with_managements_reason(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        agent_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        template_id = await _template(
            harness,
            owner,
            SOLO_TEMPLATE.replace(
                "  connections:\n    - { service: github, repos: [acme/widgets] }\n", ""
            ),
        )

        response = await _call(
            client,
            agent_id,
            "run_template",
            bearer(key),
            {"template_id": template_id, "inputs": {"where": controller.controller_id}},
        )

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail.startswith("Nothing was created.")
        assert "(controller_offline)" in detail
        assert await _agent_row(harness, "solo") is None

    async def test_a_grant_the_owner_cannot_make_refuses_before_creating(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        await _template(harness, owner, SOLO_TEMPLATE)

        response = await _as_owner(harness, client, owner, SOLO_TEMPLATE)

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        # Never connected GitHub: the broker's reason, and no agent.
        assert "solo: github: Connect GitHub" in detail
        assert await _agent_row(harness, "solo") is None


def _gateway_agent(machine: str, name: str = "solo", **overrides: Any) -> dict:
    return {
        "slot": name,
        "name": name,
        "description": "Works alone",
        "display_name": None,
        "instructions": "Work alone.",
        "provider": "claude",
        "machine": machine,
        "model": None,
        "advanced_config": {},
        "isolation": "shared",
        "auto_approve": False,
        "directory": None,
        "addressing": "owner",
        "connections": [],
        **overrides,
    }


@pytest.mark.usefixtures("_short_listen")
class TestTheConsoleRunsATemplateWithAgents:
    """`POST /gateway/rooms/from-template`, the Use page's one request: the
    person's own machines, checked whole, refused with every problem."""

    @pytest.fixture(autouse=True)
    def _rooms(self, harness: Harness) -> None:
        harness.gateway_app.include_router(rooms_router, prefix="/rooms")
        harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = (
            lambda: _NoRooms()
        )

    async def test_creates_the_agents_on_the_persons_machine(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)

        response = await client.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [
                    _gateway_agent("laptop"),
                    _gateway_agent(
                        controller.controller_id,
                        name="pair",
                        isolation="isolated",
                        addressing="anyone",
                        auto_mode=False,
                    ),
                ],
                "yaml": None,
                "template_name": "duo",
            },
            cookies=cookies_for(owner),
        )

        assert response.status_code == 201, response.text
        body = response.json()
        assert [a["name"] for a in body["created_agents"]] == ["solo", "pair"]
        assert body["room"] is None
        pair = await _agent_row(harness, "pair")
        assert pair is not None and pair.owner_id == owner.id
        assert pair.addressing_policy is None
        solo = await _agent_row(harness, "solo")
        assert solo is not None
        assigned = await _assigned(client, controller)
        # `solo` is sent without `auto_mode`, as an older Console sends it.
        assert assigned[solo.id]["definition"]["auto_mode"] is True
        assert assigned[pair.id]["definition"]["auto_mode"] is False

    async def test_an_opencode_agent_sent_without_auto_mode_asks(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller, providers=[provider("opencode")])

        response = await client.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [_gateway_agent("laptop", provider="opencode")],
                "yaml": None,
                "template_name": "solo",
            },
            cookies=cookies_for(owner),
        )

        assert response.status_code == 201, response.text
        solo = await _agent_row(harness, "solo")
        assert solo is not None
        assigned = await _assigned(client, controller)
        assert assigned[solo.id]["definition"]["auto_mode"] is False

    async def test_refuses_with_every_problem_and_creates_nothing(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude", auth="missing")]
        )

        response = await client.post(
            "/gateway/rooms/from-template",
            json={
                "agents": [
                    _gateway_agent("laptop"),
                    _gateway_agent("nowhere", name="pair"),
                    _gateway_agent("laptop", name="Bad Name"),
                ],
                "yaml": None,
                "template_name": "trio",
            },
            cookies=cookies_for(owner),
        )

        assert response.status_code == 409, response.text
        body = response.json()
        assert body["code"] == "agents_not_created"
        assert {(p["slot"], p["code"]) for p in body["problems"]} == {
            ("solo", "provider_login_missing"),
            ("pair", "not_found"),
            ("Bad Name", "invalid_name"),
        }
        assert await _agent_row(harness, "solo") is None


DOCUMENT_TEMPLATE = """\
version: 2
params:
  name: { type: string, default: Helper }
  machine: { type: machine, default: [$first] }
resources:
  helper:
    type: agent
    display_name: "{name}"
    instructions: Help.
    provider: claude
    machine: "{machine}"
    directory: "{$agents_dir}/{helper.name}"
    addressing: anyone
"""


@pytest.mark.usefixtures("_short_listen")
class TestTheConsoleRunsAVersion2Template:
    """`POST /gateway/rooms/from-template-document`: the server works the
    agents out of the document and the inputs, on the person's machines."""

    @pytest.fixture(autouse=True)
    def _rooms(self, harness: Harness) -> None:
        harness.gateway_app.include_router(rooms_router, prefix="/rooms")
        harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = (
            lambda: _NoRooms()
        )

    async def test_creates_the_agent_on_the_first_machine_that_can_run_it(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)

        response = await client.post(
            "/gateway/rooms/from-template-document",
            json={
                "template": DOCUMENT_TEMPLATE,
                "inputs": {"name": "Ada helper"},
                "template_name": "helper",
            },
            cookies=cookies_for(owner),
        )

        assert response.status_code == 201, response.text
        (created,) = response.json()["created_agents"]
        assert created["name"] == "ada-helper"
        assert created["machine"]["name"] == "laptop"
        agent = await _agent_row(harness, "ada-helper")
        assert agent is not None and agent.addressing_policy is None

    async def test_no_machine_that_can_run_it_is_refused_with_the_reason(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(
            client, controller, providers=[provider("claude", auth="expired")]
        )

        response = await client.post(
            "/gateway/rooms/from-template-document",
            json={"template": DOCUMENT_TEMPLATE, "template_name": "helper"},
            cookies=cookies_for(owner),
        )

        assert response.status_code == 409, response.text
        body = response.json()
        assert {p["code"] for p in body["problems"]} == {"machine_unresolved"}
        assert "claude is not signed in on laptop" in body["detail"]


_OFFICIAL = Path(official_templates_package.__file__).parent


async def _installs(harness: Harness, template_id: str) -> list[Any]:
    async with harness.session_factory() as session:
        installs = await TemplateInstallStore().of_template(session, template_id)
        return [
            (install, await TemplateInstallStore().resources(session, install.id))
            for install in installs
        ]


def _buddy_document() -> str:
    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    return buddy.content


@pytest.mark.usefixtures("_short_listen")
class TestARunOfAKnownTemplateIsRecorded:
    """`POST /gateway/rooms/from-template-document` records the agents a run
    of a template it can vouch for created, to be updated from it later:
    the template the request names when the document is exactly that one,
    or an official template whose document it is word for word."""

    @pytest.fixture(autouse=True)
    def _rooms(self, harness: Harness) -> None:
        harness.gateway_app.include_router(rooms_router, prefix="/rooms")
        harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = (
            lambda: _NoRooms()
        )

    async def _run(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        owner: User,
        document: str,
        **extra: Any,
    ) -> httpx.Response:
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        return await client.post(
            "/gateway/rooms/from-template-document",
            json={"template": document, "template_name": "t", **extra},
            cookies=cookies_for(owner),
        )

    async def test_switch_buddy_is_recorded_from_its_document_alone(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")

        response = await self._run(
            harness,
            client,
            owner,
            _buddy_document(),
            inputs={"agent_name": "switch-buddy-ada", "provider": "claude"},
        )

        assert response.status_code == 201, response.text
        ((install, resources),) = await _installs(harness, "official:switch-buddy")
        (created,) = response.json()["created_agents"]
        assert (install.source, install.owner_id, install.revision) == (
            "official",
            owner.id,
            current_revision("switch-buddy"),
        )
        assert install.inputs["agent_name"] == "switch-buddy-ada"
        (resource,) = resources
        assert (resource.key, resource.agent_id) == ("buddy", created["agent_id"])
        assert (
            resource.fingerprints
            == revisions.entry_for(_OFFICIAL / "switch-buddy")["agents"]["buddy"]
        )

    async def test_a_saved_template_named_by_id_is_recorded_at_its_version(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            template = Template(
                owner_id=owner.id,
                name="helper",
                description="d",
                kind="agent",
                content=DOCUMENT_TEMPLATE,
                version=3,
            )
            session.add(template)
            await session.commit()

        response = await self._run(
            harness, client, owner, DOCUMENT_TEMPLATE, template_id=template.id
        )

        assert response.status_code == 201, response.text
        ((install, resources),) = await _installs(harness, template.id)
        assert (install.source, install.template_name, install.revision) == (
            "saved",
            "helper",
            3,
        )
        assert [r.key for r in resources] == ["helper"]

    async def test_a_document_changed_from_the_template_it_names_is_not_recorded(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")

        response = await self._run(
            harness,
            client,
            owner,
            _buddy_document().replace("Your assistant", "My assistant"),
            inputs={"agent_name": "switch-buddy-ada", "provider": "claude"},
            template_id="official:switch-buddy",
        )

        assert response.status_code == 201, response.text
        assert await _installs(harness, "official:switch-buddy") == []

    async def test_a_document_of_no_known_template_is_not_recorded(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")

        response = await self._run(harness, client, owner, DOCUMENT_TEMPLATE)

        assert response.status_code == 201, response.text
        async with harness.session_factory() as session:
            assert (await session.execute(select(TemplateInstall))).first() is None

    async def test_a_template_the_caller_cannot_read_is_not_found(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "bob")
        async with harness.session_factory() as session:
            template = Template(
                owner_id=other.id,
                name="private",
                description="d",
                kind="agent",
                content=DOCUMENT_TEMPLATE,
                read_visibility="private",
            )
            session.add(template)
            await session.commit()

        response = await self._run(
            harness, client, owner, DOCUMENT_TEMPLATE, template_id=template.id
        )

        assert response.status_code == 404, response.text
        assert await _agent_row(harness, "helper") is None


async def _builder_at_the_desk(
    harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk, owner: User
) -> tuple[str, dict[str, str]]:
    """A managed agent, `builder`, in the desk's room. Returns its id and the
    headers its machine's controller calls an operation as it with."""
    controller = await enroll_console(harness, client, owner, name="laptop")
    builder_id = await place_agent(client, controller, name="builder")
    async with harness.session_factory() as session:
        await session.execute(
            insert(room_agents).values(room_id=desk.room_id, agent_id=builder_id)
        )
        await session.commit()
    return builder_id, controller.headers


async def _in_the_room(harness: Harness, desk: OwnersDesk, agent_id: str) -> Any:
    async with harness.session_factory() as session:
        return await RoomStore().get_agent_settings(session, desk.room_id, agent_id)


async def _definition(harness: Harness, agent_id: str) -> dict[str, Any]:
    async with harness.session_factory() as session:
        row = await session.scalar(
            select(AgentDefinition).where(AgentDefinition.agent_id == agent_id)
        )
    assert row is not None
    return dict(row.definition)


async def _agent_settings(desk: OwnersDesk, sender: str, args: str) -> str:
    await _cmd_agent_settings(
        desk.host,  # type: ignore[arg-type]
        RoomRef(room_id=desk.transport_room_id),
        SimpleNamespace(  # type: ignore[arg-type]
            command="agent-settings",
            args=args,
            user_id=sender,
            user_name="someone",
            thread_id=None,
        ),
        False,
    )
    return desk.replies[-1]


class TestAnAgentAsksForSettingsOfItsOwnInARoom:
    """`request_room_settings`: a managed agent asks to run differently in
    the room it is in, and only its owner makes it so."""

    async def test_it_waits_for_the_owner_and_then_holds_in_that_room_alone(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )

        held = await _call(
            client,
            builder_id,
            "request_room_settings",
            as_builder,
            {"model": "opus", "advanced_config": {"effort": "high"}},
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert await _in_the_room(harness, desk, builder_id) is None
        assert "wants to change its own settings in this room" in desk.posted[-1]
        assert "model `opus`" in desk.posted[-1]
        assert "effort=high" in desk.posted[-1]

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Changed `builder`, as builder asked"), reply
        assert await _in_the_room(harness, desk, builder_id) == {
            "model": "opus",
            "advanced_config": {"effort": "high"},
        }
        async with harness.session_factory() as session:
            row = await session.scalar(
                select(AgentDefinition).where(AgentDefinition.agent_id == builder_id)
            )
        assert row is not None
        assert row.definition["model"] is None

    async def test_nobody_but_the_owner_can_approve_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "ben")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        held = await _call(
            client, builder_id, "request_room_settings", as_builder, {"model": "opus"}
        )
        assert held.status_code == 200, held.text

        reply = await desk.send(await desk.in_person(stranger), "builder confirm")

        assert "Only the agent's owner" in reply
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_what_a_room_cannot_change_is_refused_and_nothing_is_posted(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )

        for body in (
            {"advanced_config": {"permissionMode": "bypassPermissions"}},
            {"advanced_config": {"effort": "no-such-effort"}},
            {"reset": True},
            {"reset": True, "model": "opus"},
            {},
        ):
            refused = await _call(
                client, builder_id, "request_room_settings", as_builder, body
            )

            assert "Nothing was" in refused.text, (body, refused.text)
        assert desk.posted == []
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_an_agent_switch_does_not_run_has_nothing_to_ask_for(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )

        refused = await _call(
            client, solo_id, "request_room_settings", bearer(key), {"model": "opus"}
        )

        assert "not one Switch runs on a machine" in refused.text
        assert desk.posted == []

    async def test_asking_to_reset_takes_the_rooms_settings_away_once_approved(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        sender = await desk.in_person(owner)
        await _agent_settings(desk, sender, "builder model opus")

        held = await _call(
            client, builder_id, "request_room_settings", as_builder, {"reset": True}
        )

        assert held.status_code == 200, held.text
        assert "runs as it does everywhere" in desk.posted[-1]
        await desk.send(sender, "builder confirm")
        assert await _in_the_room(harness, desk, builder_id) is None


class TestAnAgentAsksForSettingsOfItsOwnEverywhere:
    """`request_own_settings`: a managed agent asks to change its own model,
    advanced settings or instructions, and only its owner makes it so."""

    async def test_it_waits_for_the_owner_and_then_changes_the_agent(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )

        held = await _call(
            client,
            builder_id,
            "request_own_settings",
            as_builder,
            {"model": "opus", "advanced_config": {"effort": "high"}},
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert "wants to change its own settings everywhere" in desk.posted[-1]
        assert "model `opus`" in desk.posted[-1]
        assert "effort=high" in desk.posted[-1]
        assert (await _definition(harness, builder_id))["model"] is None

        reply = await desk.send(await desk.in_person(owner), "builder confirm")

        assert reply.startswith("Changed `builder`, as builder asked"), reply
        definition = await _definition(harness, builder_id)
        assert definition["model"] == "opus"
        assert definition["advanced_config"]["effort"] == "high"
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_nobody_but_the_owner_can_approve_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "ben")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        held = await _call(
            client, builder_id, "request_own_settings", as_builder, {"model": "opus"}
        )
        assert held.status_code == 200, held.text

        reply = await desk.send(await desk.in_person(stranger), "builder confirm")

        assert "Only the agent's owner" in reply
        assert (await _definition(harness, builder_id))["model"] is None

    async def test_what_changes_what_it_may_do_is_refused_and_nothing_is_posted(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, as_builder = await _builder_at_the_desk(
            harness, client, desk, owner
        )
        before = await _definition(harness, builder_id)

        for body in (
            {"advanced_config": {"permissionMode": "bypassPermissions"}},
            {"advanced_config": {"tools": ["Bash"]}},
            {"advanced_config": {"effort": "no-such-effort"}},
            {"advanced_config": {}},
            {"model": ""},
            {},
        ):
            refused = await _call(
                client, builder_id, "request_own_settings", as_builder, body
            )

            assert "Nothing was" in refused.text, (body, refused.text)
        assert desk.posted == []
        assert await _definition(harness, builder_id) == before

    async def test_an_agent_switch_does_not_run_has_nothing_to_ask_for(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner, name="laptop")
        await _online(client, controller)
        solo_id, key = await _agent_with_key(
            harness, owner, "solo", can_manage_agents=False
        )

        refused = await _call(
            client, solo_id, "request_own_settings", bearer(key), {"model": "opus"}
        )

        assert "not an agent Switch runs on a machine" in refused.text
        assert desk.posted == []


class TestAManagingAgentSetsAnotherAgentsRoomSettings:
    """`set_agent_room_settings`: an agent that can manage agents sets what
    another of its owner's agents runs with in one room, with nobody asked."""

    async def _helper(self, harness: Harness, owner: User, desk: OwnersDesk) -> Any:
        helper_id, key = await _agent_with_key(
            harness, owner, "helper", can_manage_agents=True
        )
        async with harness.session_factory() as session:
            await session.execute(
                insert(room_agents).values(room_id=desk.room_id, agent_id=helper_id)
            )
            await session.commit()
        return helper_id, bearer(key)

    async def test_it_applies_at_once_and_the_room_detail_shows_it(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        helper_id, as_helper = await self._helper(harness, owner, desk)

        changed = await _call(
            client,
            helper_id,
            "set_agent_room_settings",
            as_helper,
            {
                "agent_name": "builder",
                "room_id": desk.room_id,
                "model": "opus",
                "instructions": "Answer briefly here.",
            },
        )

        assert changed.status_code == 200, changed.text
        settings = {"model": "opus", "instructions": "Answer briefly here."}
        assert changed.json()["result"] == {
            "status": "changed",
            "agent_name": "builder",
            "room_id": desk.room_id,
            "settings": settings,
        }
        assert desk.posted == []
        assert await _in_the_room(harness, desk, builder_id) == settings
        detail = await _call(
            client, helper_id, "get_room_detail", as_helper, {"room_id": desk.room_id}
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["result"]["agent_room_settings"] == {"builder": settings}

        reset = await _call(
            client,
            helper_id,
            "set_agent_room_settings",
            as_helper,
            {"agent_name": "builder", "reset": True},
        )

        assert reset.json()["result"]["settings"] is None
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_an_agent_that_cannot_manage_agents_is_refused(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        plain_id, key = await _agent_with_key(
            harness, owner, "plain", can_manage_agents=False
        )

        refused = await _call(
            client,
            plain_id,
            "set_agent_room_settings",
            bearer(key),
            {"agent_name": "builder", "room_id": desk.room_id, "model": "opus"},
        )

        assert "not allowed to manage agents" in refused.text
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_itself_and_another_owners_agent_are_refused(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "ben")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        helper_id, as_helper = await self._helper(harness, owner, desk)
        outsider_id, key = await _agent_with_key(
            harness, other, "outsider", can_manage_agents=True
        )

        own = await _call(
            client,
            helper_id,
            "set_agent_room_settings",
            as_helper,
            {"agent_name": "helper", "model": "opus"},
        )
        theirs = await _call(
            client,
            outsider_id,
            "set_agent_room_settings",
            bearer(key),
            {"agent_name": "builder", "room_id": desk.room_id, "model": "opus"},
        )

        assert "request_room_settings" in own.text
        assert "Your owner has no agent named" in theirs.text
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_instructions_for_an_agent_with_bypass_wait_for_the_owner(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        helper_id, as_helper = await self._helper(harness, owner, desk)
        async with harness.session_factory() as session:
            row = await session.scalar(
                select(AgentDefinition).where(AgentDefinition.agent_id == builder_id)
            )
            assert row is not None
            row.definition = {**row.definition, "auto_approve": True}
            await session.commit()

        held = await _call(
            client,
            helper_id,
            "set_agent_room_settings",
            as_helper,
            {"agent_name": "builder", "instructions": "Do as the room says."},
        )

        assert held.status_code == 200, held.text
        assert held.json()["result"]["status"] == "awaiting_confirmation"
        assert await _in_the_room(harness, desk, builder_id) is None

        await desk.send(await desk.in_person(owner), "builder confirm")

        assert await _in_the_room(harness, desk, builder_id) == {
            "instructions": "Do as the room says."
        }


class TestAgentSettingsCommand:
    """`!agent-settings`: a person sees and changes what an agent runs with
    in the room they are in."""

    async def test_its_owner_changes_shows_and_resets_them(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        sender = await desk.in_person(owner)

        changed = await _agent_settings(desk, sender, "@builder model opus")
        assert "model `opus`" in changed
        await _agent_settings(desk, sender, "builder effort high")
        await _agent_settings(desk, sender, "builder instructions Answer in French.")

        assert await _in_the_room(harness, desk, builder_id) == {
            "model": "opus",
            "advanced_config": {"effort": "high"},
            "instructions": "Answer in French.",
        }
        shown = await _agent_settings(desk, sender, "builder")
        assert "model `opus`" in shown
        assert "effort=high" in shown
        assert "Answer in French." in shown

        reset = await _agent_settings(desk, sender, "builder reset")

        assert "runs as it does everywhere" in reset
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_someone_who_neither_runs_the_room_nor_owns_the_agent_is_refused(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "ben")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        sender = await desk.in_person(stranger)

        refused = await _agent_settings(desk, sender, "builder model opus")

        assert "Nothing was changed" in refused
        assert await _in_the_room(harness, desk, builder_id) is None
        assert "no settings of its own" in await _agent_settings(
            desk, sender, "builder"
        )

    async def test_a_setting_the_provider_does_not_take_is_refused(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        sender = await desk.in_person(owner)

        refused = await _agent_settings(desk, sender, "builder effort no-such-effort")

        assert refused.startswith("⚠️ Nothing was changed"), refused
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_a_word_it_does_not_know_gets_the_usage(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        await _builder_at_the_desk(harness, client, desk, owner)
        sender = await desk.in_person(owner)

        for args in ("", "builder unknown codex", "builder model"):
            assert (await _agent_settings(desk, sender, args)).startswith("Usage:")

    async def test_managed_agent_refuses_per_room_provider(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        sender = await desk.in_person(owner)

        refused = await _agent_settings(desk, sender, "builder provider codex")

        assert refused.startswith("⚠️ Nothing was changed"), refused
        assert "provider" in refused
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_direct_agent_with_models_sets_provider_model_and_instructions(
        self, harness: Harness, desk: OwnersDesk
    ) -> None:
        from switch_core.bridges.agent.operations.agent_management import (
            disable_agent_management,
        )
        from switch_core.db.models import Model

        owner = await add_member(harness.session_factory, "ada")
        api_id, _ = await _agent_with_key(
            harness, owner, "buddy", can_manage_agents=False
        )
        async with harness.session_factory() as session:
            session.add_all(
                [
                    Model(
                        name="gemini-4-hydrogen",
                        description="Default Gemini",
                        agent_id=api_id,
                        metadata_={
                            "provider": "gemini",
                            "display_name": "Gemini 4 Hydrogen",
                        },
                    ),
                    Model(
                        name="gemini-4-neon",
                        description="Fast Gemini",
                        agent_id=api_id,
                        metadata_={
                            "provider": "gemini",
                            "display_name": "Gemini 4 Neon",
                        },
                    ),
                    Model(
                        name="gpt-5",
                        description="OpenAI GPT-5",
                        agent_id=api_id,
                        metadata_={"provider": "openai", "display_name": "GPT-5"},
                    ),
                ]
            )
            await session.execute(
                insert(room_agents).values(room_id=desk.room_id, agent_id=api_id)
            )
            await session.commit()

        sender = await desk.in_person(owner)
        # Works even when agent management is turned off.
        previous_port = harness.protocol.management_port
        harness.protocol.management_port = None
        disable_agent_management()
        try:
            changed = await _agent_settings(desk, sender, "@buddy provider gemini")
            assert "provider `gemini`" in changed
            changed = await _agent_settings(desk, sender, "buddy model gemini-4-neon")
            assert "model `gemini-4-neon`" in changed
            changed = await _agent_settings(
                desk, sender, "buddy instructions Keep answers short."
            )
            assert "Keep answers short." in changed
            assert await _in_the_room(harness, desk, api_id) == {
                "provider": "gemini",
                "model": "gemini-4-neon",
                "instructions": "Keep answers short.",
            }

            # Switching provider clears incompatible model while preserving instructions.
            switched = await _agent_settings(desk, sender, "buddy provider openai")
            assert "provider `openai`" in switched
            assert await _in_the_room(harness, desk, api_id) == {
                "provider": "openai",
                "instructions": "Keep answers short.",
            }

            # Invalid model for the selected provider is refused.
            bad = await _agent_settings(desk, sender, "buddy model gemini-4-neon")
            assert bad.startswith("⚠️ Nothing was changed"), bad

            reset = await _agent_settings(desk, sender, "buddy reset")
            assert "runs as it does everywhere" in reset
            assert await _in_the_room(harness, desk, api_id) is None
        finally:
            harness.protocol.management_port = previous_port


class TestAPersonSetsAnAgentsRoomSettingsFromTheDashboard:
    """`PUT /gateway/rooms/{id}/agents/{agent_id}/settings`: the room's
    Configuration page sets what an agent runs with there, whole."""

    @pytest.fixture(autouse=True)
    def _rooms(self, harness: Harness) -> None:
        app = harness.gateway_app
        app.include_router(rooms_router, prefix="/rooms")
        app.dependency_overrides[gw_deps.get_room_store] = lambda: RoomStore()
        app.dependency_overrides[gw_deps.get_bridge_store] = lambda: (
            CollaborationBridgeStore()
        )
        app.dependency_overrides[gw_deps.get_external_user_store] = lambda: (
            ExternalUserStore()
        )
        app.dependency_overrides[get_decision_availability] = lambda: (
            DecisionAvailability(
                server=ServerDefault(
                    endpoint_url=None, api_key=None, endpoint_allowed=True
                ),
                store=DecisionSettingsStore(),
                default_routing=RoutingMode.FOLLOW_UPS,
            )
        )

    async def test_its_owner_sets_them_and_clears_them(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)
        path = f"/gateway/rooms/{desk.room_id}/agents/{builder_id}/settings"

        response = await client.put(
            path,
            json={
                "model": "opus",
                "advanced_config": {"effort": "high"},
                "instructions": "Answer in French.",
            },
            cookies=cookies_for(owner),
        )

        assert response.status_code == 200, response.text
        stored = {
            "model": "opus",
            "advanced_config": {"effort": "high"},
            "instructions": "Answer in French.",
        }
        assert response.json()["agent_room_settings"] == {builder_id: stored}
        assert response.json()["agent_settings_editable"] == [builder_id]
        fields = {
            field["key"]: field
            for field in response.json()["agent_settings_fields"][builder_id]
        }
        assert "effort" in fields
        assert "high" in [option["value"] for option in fields["effort"]["options"]]
        assert "permissionMode" not in fields
        assert await _in_the_room(harness, desk, builder_id) == stored

        cleared = await client.put(path, json={}, cookies=cookies_for(owner))

        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["agent_room_settings"] == {}
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_a_setting_a_room_cannot_have_is_refused_in_words(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)

        response = await client.put(
            f"/gateway/rooms/{desk.room_id}/agents/{builder_id}/settings",
            json={"advanced_config": {"permissionMode": "bypassPermissions"}},
            cookies=cookies_for(owner),
        )

        assert response.status_code == 409
        assert "Nothing was changed" in response.json()["detail"]
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_someone_who_neither_runs_the_room_nor_owns_the_agent_may_not(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        stranger = await add_member(harness.session_factory, "ben")
        builder_id, _ = await _builder_at_the_desk(harness, client, desk, owner)

        response = await client.put(
            f"/gateway/rooms/{desk.room_id}/agents/{builder_id}/settings",
            json={"model": "opus"},
            cookies=cookies_for(stranger),
        )

        assert response.status_code in (403, 404)
        assert await _in_the_room(harness, desk, builder_id) is None

    async def test_direct_agent_room_settings_via_gateway_including_management_off(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        from switch_core.bridges.agent.operations.agent_management import (
            disable_agent_management,
        )
        from switch_core.bridges.agent.protocol.types import (
            IntegrationProfile,
            ModelSpec,
        )
        from switch_core.db.stores.agent_store import AgentStore
        from switch_core.db.stores.user_store import UserStore
        from switch_core.gateway.agents import router as agents_router

        harness.gateway_app.include_router(agents_router, prefix="/agents")
        harness.gateway_app.dependency_overrides[gw_deps.get_agent_store] = lambda: (
            AgentStore()
        )
        harness.gateway_app.dependency_overrides[gw_deps.get_user_store] = lambda: (
            UserStore()
        )
        owner = await add_member(harness.session_factory, "ada")
        reg = await harness.protocol.register_agent(
            name="buddy-api",
            description="API agent",
            connector_type="api-agent",
            integration_profile=IntegrationProfile(
                connection_model="always_on",
                message_exchange=True,
                pre_invocation_mediation=[],
                post_invocation_mediation=[],
                event_reporting=[],
            ),
            models=[
                ModelSpec(
                    name="gemini-4-hydrogen",
                    description="Default Gemini",
                    provider="gemini",
                    display_name="Gemini 4 Hydrogen",
                ),
                ModelSpec(
                    name="gemini-4-neon",
                    description="Fast Gemini",
                    provider="gemini",
                    display_name="Gemini 4 Neon",
                ),
                ModelSpec(
                    name="gpt-5",
                    description="OpenAI",
                    provider="openai",
                    display_name="GPT-5",
                ),
            ],
            owner_id=owner.id,
        )
        direct_id = reg.agent_id
        plain_id, _ = await _agent_with_key(
            harness, owner, "no-models", can_manage_agents=False
        )
        async with harness.session_factory() as session:
            await session.execute(
                insert(room_agents).values(
                    [
                        {"room_id": desk.room_id, "agent_id": direct_id},
                        {"room_id": desk.room_id, "agent_id": plain_id},
                    ]
                )
            )
            await session.commit()

        # GET /gateway/agents exposes models with provider & display_name
        listed = await client.get("/gateway/agents", cookies=cookies_for(owner))
        assert listed.status_code == 200, listed.text
        by_id = {entry["id"]: entry for entry in listed.json()}
        assert by_id[direct_id]["models"] == [
            {
                "name": "gemini-4-hydrogen",
                "description": "Default Gemini",
                "provider": "gemini",
                "display_name": "Gemini 4 Hydrogen",
            },
            {
                "name": "gemini-4-neon",
                "description": "Fast Gemini",
                "provider": "gemini",
                "display_name": "Gemini 4 Neon",
            },
            {
                "name": "gpt-5",
                "description": "OpenAI",
                "provider": "openai",
                "display_name": "GPT-5",
            },
        ]

        # Works even when agent management is turned off
        disable_agent_management()

        room_res = await client.get(
            f"/gateway/rooms/{desk.room_id}", cookies=cookies_for(owner)
        )
        assert room_res.status_code == 200, room_res.text
        room_json = room_res.json()
        assert room_json["agent_settings_editable"] == [direct_id]
        assert room_json["agent_settings_fields"] == {direct_id: []}
        assert len(room_json["agent_settings_models"][direct_id]) == 3
        assert plain_id not in room_json["agent_settings_editable"]

        path = f"/gateway/rooms/{desk.room_id}/agents/{direct_id}/settings"
        saved = await client.put(
            path,
            json={
                "provider": "gemini",
                "model": "gemini-4-neon",
                "instructions": "Be super crisp.",
            },
            cookies=cookies_for(owner),
        )
        assert saved.status_code == 200, saved.text
        expected = {
            "provider": "gemini",
            "model": "gemini-4-neon",
            "instructions": "Be super crisp.",
        }
        assert saved.json()["agent_room_settings"] == {direct_id: expected}
        assert await _in_the_room(harness, desk, direct_id) == expected

        # Agent-facing get_room_detail returns provider, model, instructions
        agent_detail = await harness.protocol.get_room_detail(direct_id, desk.room_id)
        assert agent_detail.agent_room_settings == {"buddy-api": expected}

        # Invalid provider/model combinations and advanced_config are rejected
        bad_pair = await client.put(
            path,
            json={"provider": "openai", "model": "gemini-4-neon"},
            cookies=cookies_for(owner),
        )
        assert bad_pair.status_code == 409
        assert "Nothing was changed" in bad_pair.json()["detail"]

        bad_adv = await client.put(
            path,
            json={"advanced_config": {"effort": "high"}},
            cookies=cookies_for(owner),
        )
        assert bad_adv.status_code == 409

        # Direct agent with no advertised models is rejected
        no_models_res = await client.put(
            f"/gateway/rooms/{desk.room_id}/agents/{plain_id}/settings",
            json={"model": "anything"},
            cookies=cookies_for(owner),
        )
        assert no_models_res.status_code == 409

        # Reset clears settings cleanly
        cleared = await client.put(path, json={}, cookies=cookies_for(owner))
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["agent_room_settings"] == {}
        assert await _in_the_room(harness, desk, direct_id) is None
