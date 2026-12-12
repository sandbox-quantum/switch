"""`_people` and `request_agent_rule` resolve chat accounts within `tenant_id`."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList
from sqlalchemy.sql.functions import FunctionElement

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations import rule_links
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.rule_links import (
    _Named,
    _people,
    _resolve,
    request_agent_rule,
    suggest_agent_rule,
)
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.db.models import (
    Agent,
    ExternalUser,
    Room,
    RoomGroup,
    TenantMember,
    User,
)


def _eval_expr(expr: Any, row: dict[str, Any]) -> bool:
    if expr is None:
        return True
    if isinstance(expr, BooleanClauseList):
        return all(_eval_expr(clause, row) for clause in expr.clauses)
    if isinstance(expr, BinaryExpression):
        left = _eval_operand(expr.left, row)
        right = _eval_operand(expr.right, row)
        return bool(left == right)
    raise AssertionError(f"Unsupported SQL expression in test fake: {expr!r}")


def _eval_operand(operand: Any, row: dict[str, Any]) -> Any:
    if isinstance(operand, FunctionElement) and operand.name.lower() == "lower":
        (arg,) = operand.clauses
        return str(_eval_operand(arg, row)).lower()
    table = getattr(operand, "table", None)
    if table is not None:
        return row[(table.name, operand.name)]
    return getattr(operand, "value", operand)


class _Scalars:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)

    def all(self) -> list[Any]:
        return list(self._items)


class _Result:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _Scalars:
        return _Scalars(self._items)


class _FakeSession:
    def __init__(
        self,
        *,
        users: list[User],
        memberships: list[TenantMember],
        external_users: list[ExternalUser],
    ) -> None:
        self._users = users
        self._memberships = memberships
        self._external_users = external_users

    async def get(self, entity: Any, ident: str) -> Any:
        if entity is User:
            return next((u for u in self._users if u.id == ident), None)
        return None

    async def execute(self, stmt: Select[Any]) -> _Result:
        entity = stmt.column_descriptions[0]["entity"]
        where = stmt.whereclause
        if entity is User:
            matched_users: list[User] = []
            for user in self._users:
                for tm in self._memberships:
                    if tm.user_id != user.id:
                        continue
                    row = {
                        ("users", "id"): user.id,
                        ("tenant_members", "user_id"): tm.user_id,
                        ("tenant_members", "tenant_id"): tm.tenant_id,
                    }
                    if _eval_expr(where, row):
                        matched_users.append(user)
            return _Result(matched_users)
        if entity is ExternalUser:
            matched_external: list[ExternalUser] = []
            for ext in self._external_users:
                row = {
                    ("external_users", "id"): ext.id,
                    ("external_users", "tenant_id"): ext.tenant_id,
                    ("external_users", "external_username"): ext.external_username,
                }
                if _eval_expr(where, row):
                    matched_external.append(ext)
            return _Result(matched_external)
        raise AssertionError(f"Unexpected entity in query: {entity!r}")


def _install_protocol(
    monkeypatch: pytest.MonkeyPatch,
    *,
    users: list[User],
    memberships: list[TenantMember],
    external_users: list[ExternalUser],
    in_room: list[ExternalUser] | None = None,
    agents: list[Agent] | None = None,
    rooms: dict[str, Room] | None = None,
    room_groups: list[RoomGroup] | None = None,
) -> None:
    session = _FakeSession(
        users=users,
        memberships=memberships,
        external_users=external_users,
    )

    @asynccontextmanager
    async def session_factory():
        yield session

    async def get_by_room(_session: Any, _room_id: str) -> list[ExternalUser]:
        return list(in_room or [])

    all_agents = list(agents or [])
    agent_by_id = {agent.id: agent for agent in all_agents}
    user_by_id = {user.id: user for user in users}
    rooms_by_id = dict(rooms or {})

    async def get_agent(_session: Any, agent_id: str) -> Agent | None:
        return agent_by_id.get(agent_id)

    async def get_by_names(_session: Any, names: list[str]) -> list[Agent]:
        wanted = set(names)
        return [agent for agent in all_agents if agent.name in wanted]

    async def get_user(_session: Any, user_id: str) -> User | None:
        return user_by_id.get(user_id)

    async def get_room(_session: Any, room_id: str) -> Room | None:
        return rooms_by_id.get(room_id)

    async def get_all_groups(_session: Any) -> list[Any]:
        return list(room_groups or [])

    protocol = SimpleNamespace(
        session_factory=session_factory,
        external_user_store=SimpleNamespace(get_by_room=get_by_room),
        agent_store=SimpleNamespace(get=get_agent, get_by_names=get_by_names),
        user_store=SimpleNamespace(get=get_user),
        room_store=SimpleNamespace(get=get_room),
        room_group_store=SimpleNamespace(get_all=get_all_groups),
    )
    monkeypatch.setattr(op_context, "_protocol", protocol)


@pytest.mark.asyncio
async def test_external_user_in_another_tenant_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_tenant_ext = ExternalUser(
        id="ext-other",
        tenant_id="tenant-b",
        bridge_id="bridge-b",
        external_user_id="U-B",
        external_username="external_user_b",
        client_id="client-b",
    )
    _install_protocol(
        monkeypatch,
        users=[],
        memberships=[],
        external_users=[other_tenant_ext],
    )

    with pytest.raises(
        ValueError,
        match="no chat account and nobody in this workspace is named 'external_user_b'",
    ):
        await _people(["external_user_b"], "room-a", "tenant-a")


@pytest.mark.asyncio
async def test_external_user_in_same_tenant_resolves_and_other_tenant_does_not_collide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_ext = ExternalUser(
        id="ext-a",
        tenant_id="tenant-a",
        bridge_id="bridge-a",
        external_user_id="U-A",
        external_username="sam",
        client_id="client-a",
    )
    other_ext = ExternalUser(
        id="ext-b",
        tenant_id="tenant-b",
        bridge_id="bridge-b",
        external_user_id="U-B",
        external_username="sam",
        client_id="client-b",
    )
    _install_protocol(
        monkeypatch,
        users=[],
        memberships=[],
        external_users=[own_ext, other_ext],
    )

    resolved = await _people(["@Sam"], "room-a", "tenant-a")

    assert resolved == [_Named(id="ext-a", label="sam")]


@pytest.mark.asyncio
async def test_external_user_in_another_tenant_does_not_shadow_local_workspace_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = User(id="user-a", name="alex", email="alex@example.invalid", role="user")
    membership = TenantMember(tenant_id="tenant-a", user_id="user-a", role="member")
    other_ext = ExternalUser(
        id="ext-b",
        tenant_id="tenant-b",
        bridge_id="bridge-b",
        external_user_id="U-B",
        external_username="alex",
        client_id="client-b",
    )
    _install_protocol(
        monkeypatch,
        users=[member],
        memberships=[membership],
        external_users=[other_ext],
    )

    resolved = await _people(["alex"], "room-a", "tenant-a")

    assert resolved == [_Named(id="user-a", label="alex")]


@pytest.mark.asyncio
async def test_request_agent_rule_rejects_cross_tenant_external_user_and_accepts_same_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = User(id="owner-a", name="ada", email="ada@example.invalid", role="user")
    membership = TenantMember(tenant_id="tenant-a", user_id="owner-a", role="member")
    agent = Agent(
        id="agent-a",
        tenant_id="tenant-a",
        name="my_agent",
        description="desc",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id="client-agent-a",
        api_key_id="key-agent-a",
        owner_id="owner-a",
        addressing_policy=addressing_policy_for("owner_only"),
    )
    own_ext = ExternalUser(
        id="ext-a",
        tenant_id="tenant-a",
        bridge_id="bridge-a",
        external_user_id="U-A",
        external_username="local_user_a",
        client_id="client-a",
    )
    other_ext = ExternalUser(
        id="ext-b",
        tenant_id="tenant-b",
        bridge_id="bridge-b",
        external_user_id="U-B",
        external_username="external_user_b",
        client_id="client-b",
    )
    _install_protocol(
        monkeypatch,
        users=[owner],
        memberships=[membership],
        external_users=[own_ext, other_ext],
        agents=[agent],
    )

    async def connected_room() -> str:
        return "room-a"

    held_calls: list[dict[str, Any]] = []

    async def fake_hold(_protocol: Any, **kwargs: Any) -> dict[str, Any]:
        held_calls.append(kwargs)
        return {"status": "awaiting_confirmation", "agent_name": kwargs["agent"].name}

    monkeypatch.setattr(rule_links, "require_connected_room", connected_room)
    monkeypatch.setattr(rule_links, "hold_addressing_rule", fake_hold)

    with call_context(
        CallContext(agent_id="agent-a", session_key="conn-1", session=None)
    ):
        with pytest.raises(
            ValueError,
            match="no chat account and nobody in this workspace is named 'external_user_b'",
        ):
            await request_agent_rule(
                agent_name="my_agent", user_names=["external_user_b"]
            )
        assert held_calls == []

        out = await request_agent_rule(
            agent_name="my_agent", user_names=["local_user_a"]
        )
        assert out["status"] == "awaiting_confirmation"
        assert len(held_calls) == 1
        assert held_calls[0]["rule"].users == ["ext-a"]
        assert held_calls[0]["who"] == ["local_user_a"]


def _make_test_agent(
    agent_id: str,
    tenant_id: str,
    name: str,
    owner_id: str = "owner-a",
    can_manage_agents: bool = False,
) -> Agent:
    return Agent(
        id=agent_id,
        tenant_id=tenant_id,
        name=name,
        description="desc",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=f"client-{agent_id}",
        api_key_id=f"key-{agent_id}",
        owner_id=owner_id,
        can_manage_agents=can_manage_agents,
        addressing_policy=addressing_policy_for("owner_only"),
    )


@pytest.mark.asyncio
async def test_resolve_scopes_agents_rooms_and_groups_to_caller_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = _make_test_agent("agent-a", "tenant-a", "my_agent")
    peer_a = _make_test_agent("peer-a", "tenant-a", "shared_peer")
    peer_b = _make_test_agent("peer-b", "tenant-b", "shared_peer")
    foreign_only = _make_test_agent("foreign-b", "tenant-b", "private_agent_tenant_b")

    room_a = Room(
        id="room-a",
        tenant_id="tenant-a",
        transport_room_id="!a:test",
        name="Room A",
        description="",
    )
    room_b = Room(
        id="room-b",
        tenant_id="tenant-b",
        transport_room_id="!b:test",
        name="Room B",
        description="",
    )
    group_a = RoomGroup(id="group-a", tenant_id="tenant-a", name="Incidents")
    group_b = RoomGroup(id="group-b", tenant_id="tenant-b", name="Incidents")
    secret_group_b = RoomGroup(
        id="group-secret-b", tenant_id="tenant-b", name="Confidential"
    )

    _install_protocol(
        monkeypatch,
        users=[],
        memberships=[],
        external_users=[],
        agents=[caller, peer_a, peer_b, foreign_only],
        rooms={"room-a": room_a, "room-b": room_b},
        room_groups=[group_a, group_b, secret_group_b],
    )

    with call_context(
        CallContext(agent_id="agent-a", session_key="conn-1", session=None)
    ):
        with pytest.raises(
            ValueError, match="No agent is called private_agent_tenant_b"
        ):
            await suggest_agent_rule(
                agent_name="my_agent",
                agent_names=["private_agent_tenant_b"],
            )

        with pytest.raises(
            ValueError, match="No agent is called private_agent_tenant_b"
        ):
            await suggest_agent_rule(
                agent_name="private_agent_tenant_b",
                user_names=["sam"],
            )

        with pytest.raises(ValueError, match="No room has the id room-b"):
            await suggest_agent_rule(
                agent_name="my_agent",
                anyone=True,
                room_ids=["room-b"],
            )

        with pytest.raises(ValueError, match="No room group named 'Confidential'"):
            await suggest_agent_rule(
                agent_name="my_agent",
                anyone=True,
                room_groups=["Confidential"],
            )

        with pytest.raises(ValueError, match="No room group named 'group-secret-b'"):
            await suggest_agent_rule(
                agent_name="my_agent",
                anyone=True,
                room_groups=["group-secret-b"],
            )

        suggested = await suggest_agent_rule(
            agent_name="my_agent",
            agent_names=["shared_peer"],
            room_groups=["Incidents"],
        )
        assert suggested == {
            "agent_id": "agent-a",
            "link": (
                "switchdash://open/agent-rule/agent-a"
                "?allow_agent=peer-a&in_group=group-a"
            ),
        }

        resolved = await _resolve(
            "my_agent",
            ["shared_peer"],
            False,
            ["room-a"],
            None,
        )
        assert resolved.agent == _Named("agent-a", "my_agent")
        assert resolved.agents == [_Named("peer-a", "shared_peer")]
        assert resolved.rooms == [_Named("room-a", "Room A")]


@pytest.mark.asyncio
async def test_request_agent_rule_rejects_cross_tenant_agents_rooms_and_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = User(id="owner-a", name="ada", email="ada@example.invalid", role="user")
    membership = TenantMember(tenant_id="tenant-a", user_id="owner-a", role="member")
    caller = _make_test_agent("agent-a", "tenant-a", "my_agent")
    peer_a = _make_test_agent("peer-a", "tenant-a", "peer_a")
    foreign_agent = _make_test_agent("agent-b", "tenant-b", "foreign_agent")
    room_a = Room(
        id="room-a",
        tenant_id="tenant-a",
        transport_room_id="!a:test",
        name="Room A",
        description="",
    )
    room_b = Room(
        id="room-b",
        tenant_id="tenant-b",
        transport_room_id="!b:test",
        name="Room B",
        description="",
    )
    group_a = RoomGroup(id="group-a", tenant_id="tenant-a", name="Ops")
    group_b = RoomGroup(id="group-b", tenant_id="tenant-b", name="SecretOps")

    _install_protocol(
        monkeypatch,
        users=[owner],
        memberships=[membership],
        external_users=[],
        agents=[caller, peer_a, foreign_agent],
        rooms={"room-a": room_a, "room-b": room_b},
        room_groups=[group_a, group_b],
    )

    async def connected_room() -> str:
        return "room-a"

    held_calls: list[dict[str, Any]] = []

    async def fake_hold(_protocol: Any, **kwargs: Any) -> dict[str, Any]:
        held_calls.append(kwargs)
        return {"status": "awaiting_confirmation", "agent_name": kwargs["agent"].name}

    monkeypatch.setattr(rule_links, "require_connected_room", connected_room)
    monkeypatch.setattr(rule_links, "hold_addressing_rule", fake_hold)

    with call_context(
        CallContext(agent_id="agent-a", session_key="conn-1", session=None)
    ):
        with pytest.raises(ValueError, match="No agent is called foreign_agent"):
            await request_agent_rule(
                agent_name="my_agent",
                agent_names=["foreign_agent"],
            )
        with pytest.raises(ValueError, match="No room has the id room-b"):
            await request_agent_rule(
                agent_name="my_agent",
                anyone=True,
                room_ids=["room-b"],
            )
        with pytest.raises(ValueError, match="No room group named 'SecretOps'"):
            await request_agent_rule(
                agent_name="my_agent",
                anyone=True,
                room_groups=["SecretOps"],
            )
        assert held_calls == []

        out = await request_agent_rule(
            agent_name="my_agent",
            agent_names=["peer_a"],
            room_groups=["Ops"],
        )
        assert out["status"] == "awaiting_confirmation"
        assert len(held_calls) == 1
        assert held_calls[0]["rule"].agents == ["peer-a"]
        assert held_calls[0]["rule"].room_groups == ["group-a"]
        assert held_calls[0]["where"] == "in the rooms of Ops"


@pytest.mark.asyncio
async def test_suggest_agent_rule_enforces_caller_ownership_and_management_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_a = User(id="owner-a", name="ada", email="ada@example.invalid", role="user")
    owner_b = User(id="owner-b", name="bob", email="bob@example.invalid", role="user")
    memberships = [
        TenantMember(tenant_id="tenant-a", user_id="owner-a", role="member"),
        TenantMember(tenant_id="tenant-a", user_id="owner-b", role="member"),
    ]
    unprivileged = _make_test_agent(
        "agent-unpriv",
        "tenant-a",
        "unpriv_agent",
        owner_id="owner-a",
        can_manage_agents=False,
    )
    manager = _make_test_agent(
        "agent-mgr",
        "tenant-a",
        "manager_agent",
        owner_id="owner-a",
        can_manage_agents=True,
    )
    sibling = _make_test_agent(
        "agent-sibling",
        "tenant-a",
        "sibling_agent",
        owner_id="owner-a",
        can_manage_agents=False,
    )
    admin_bot = _make_test_agent(
        "agent-admin",
        "tenant-a",
        "admin_bot",
        owner_id="owner-b",
        can_manage_agents=False,
    )

    _install_protocol(
        monkeypatch,
        users=[owner_a, owner_b],
        memberships=memberships,
        external_users=[],
        agents=[unprivileged, manager, sibling, admin_bot],
    )

    with call_context(
        CallContext(agent_id="agent-unpriv", session_key="conn-1", session=None)
    ):
        with pytest.raises(PermissionError, match="not allowed to manage agents"):
            await suggest_agent_rule(
                agent_name="admin_bot",
                user_names=["attacker"],
            )
        with pytest.raises(PermissionError, match="not allowed to manage agents"):
            await suggest_agent_rule(
                agent_name="sibling_agent",
                user_names=["attacker"],
            )
        own = await suggest_agent_rule(
            agent_name="unpriv_agent",
            user_names=["sam"],
        )
        assert own == {
            "agent_id": "agent-unpriv",
            "link": "switchdash://open/agent-rule/agent-unpriv?allow_username=sam",
        }

    with call_context(
        CallContext(agent_id="agent-mgr", session_key="conn-2", session=None)
    ):
        with pytest.raises(
            ValueError, match="Your owner has no agent named 'admin_bot'."
        ):
            await suggest_agent_rule(
                agent_name="admin_bot",
                user_names=["attacker"],
            )
        managed = await suggest_agent_rule(
            agent_name="sibling_agent",
            user_names=["sam"],
        )
        assert managed == {
            "agent_id": "agent-sibling",
            "link": "switchdash://open/agent-rule/agent-sibling?allow_username=sam",
        }
