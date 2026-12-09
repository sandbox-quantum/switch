"""An org admin removing someone who owns agents: refused with what they own
listed, then, asked again with `delete_owned`, their agents, devices and
cloud boxes in the organization's workspaces deleted and the removal made.

Against Postgres, through the real routes: the organization's own removal
(a linked organization, whose removal takes its workspaces too) and its
removal from one workspace (any other organization).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_KEY_TYPE,
    BOOTSTRAP_OWNER_MARKER_META_KEY,
    SERVICE_ACCOUNT_REMOVAL_REFUSAL,
)
from switch_core.db.audit import AuditAction, OrganizationAuditAction
from switch_core.db.models import (
    Agent,
    AgentController,
    ApiKey,
    AuditEvent,
    CloudMachine,
    OrganizationAuditEvent,
    OrganizationMember,
    Room,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.gateway import dependencies as gw_deps
from switch_core.tenant_context import current_tenant_id
from tests.switch_core.accounts.test_organization_purge import _purge
from tests.switch_core.gateway.test_organization_directory_routes import (
    _Directory,
    _organization_of,
    _with,
)
from tests.switch_core.gateway.test_organization_routes import (
    _agent,
    _app,
    _client,
    _name,
    _workspace,
)
from tests.switch_core.hosted_machine_helpers import seed_machine


class _Agents:
    """The agent bridge's deletion, on the rows: deletes the agent bound to
    the current workspace, or fails with `failure` for `fails_for`."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fails_for: str | None,
    ) -> None:
        self._session_factory = session_factory
        self._fails_for = fails_for
        self.deleted: list[str] = []
        self.api_key_cache = SimpleNamespace(invalidate=lambda key_hash: None)

    async def delete_agent(
        self, *, agent_id: str | None = None, agent_name: str | None = None
    ) -> SimpleNamespace:
        assert agent_id is not None
        if agent_id == self._fails_for:
            raise RuntimeError("A bridge could not be reached")
        tenant_id = current_tenant_id()
        assert tenant_id is not None
        async with tenant_session(self._session_factory, tenant_id) as session:
            agent = await session.get(Agent, agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {agent_id}")
            await session.delete(agent)
            await session.commit()
        self.deleted.append(agent_id)
        return SimpleNamespace(bridge_failures=[])


class _Devices:
    """Agent management's revocation, recorded."""

    def __init__(self) -> None:
        self.revoked: list[tuple[str, str, str]] = []

    async def revoke_controller(
        self, session: AsyncSession, tenant_id: str, owner_id: str, controller_id: str
    ) -> None:
        controller = await session.get(AgentController, controller_id)
        assert controller is not None and controller.owner_id == owner_id
        controller.revoked_at = datetime.now(UTC)
        self.revoked.append((tenant_id, owner_id, controller_id))


def _wired(
    app: FastAPI, session_factory: async_sessionmaker[AsyncSession], agents: _Agents
) -> _Devices:
    devices = _Devices()
    app.dependency_overrides[gw_deps.get_protocol] = lambda: agents
    app.state.controller_revoker = devices
    app.state.organization_purge, _, _ = _purge(session_factory)
    return devices


async def _owned_agent(session_factory, tenant_id: str, owner_id: str) -> str:
    """A new agent of `owner_id`'s in `tenant_id`, by id."""
    name = await _agent(session_factory, tenant_id, owner_id)
    async with tenant_session(session_factory, tenant_id) as session:
        agent_id = await session.scalar(select(Agent.id).where(Agent.name == name))
    assert agent_id is not None
    return agent_id


async def _agent_named(session_factory, tenant_id: str, agent_id: str) -> str:
    async with tenant_session(session_factory, tenant_id) as session:
        agent = await session.get(Agent, agent_id)
    assert agent is not None
    return agent.name


async def _belongings(session_factory, tenant_id: str, owner_id: str) -> dict:
    """A device, a cloud box and a room of `owner_id`'s in `tenant_id`."""
    async with tenant_session(session_factory, tenant_id) as session:
        device = AgentController(owner_id=owner_id, name="laptop", kind="daemon")
        session.add(device)
        room = Room(
            transport_room_id=f"!{_name('room')}:test",
            name="planning",
            description="planning",
            owner_id=owner_id,
        )
        session.add(room)
        box = await seed_machine(
            session,
            owner_id=owner_id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        await session.commit()
        return {"device": device.id, "room": room.id, "box": box.id}


async def _is_member(session_factory, tenant_id: str, user_id: str) -> bool:
    async with tenant_session(session_factory, tenant_id) as session:
        return await session.get(TenantMember, (tenant_id, user_id)) is not None


async def _in_organization(session_factory, tenant_id: str, user_id: str) -> bool:
    organization_id = await _organization_of(session_factory, tenant_id)
    async with tenant_session(session_factory, tenant_id) as session:
        found = await session.get(OrganizationMember, (organization_id, user_id))
    return found is not None


async def _agents_of(session_factory, tenant_id: str, owner_id: str) -> list[str]:
    async with tenant_session(session_factory, tenant_id) as session:
        return list(
            await session.scalars(select(Agent.id).where(Agent.owner_id == owner_id))
        )


async def _box(session_factory, box_id: str) -> CloudMachine:
    async with session_factory() as session:
        box = await session.get(CloudMachine, box_id)
    assert box is not None
    return box


async def _registration_service_account(
    session_factory, tenant_id: str, user_id: str
) -> None:
    """Make `user_id` the agent-registration service account, and `tenant_id`
    the workspace holding the bootstrap key."""
    async with session_factory() as session:
        account = await session.get(User, user_id)
        assert account is not None
        account.metadata_ = {BOOTSTRAP_OWNER_MARKER_META_KEY: True}
        session.add(
            ApiKey(
                tenant_id=tenant_id,
                user_id=user_id,
                key_hash=f"bootstrap-{tenant_id}",
                encrypted_key="unused-in-tests",
                label="bootstrap",
                type=BOOTSTRAP_KEY_TYPE,
            )
        )
        await session.commit()


class TestRemovingFromALinkedOrganization:
    async def test_refused_listing_what_they_own_with_nothing_changed(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        first = await _owned_agent(session_factory, tenant_id, bob)
        second = await _owned_agent(session_factory, tenant_id, bob)
        owned = await _belongings(session_factory, tenant_id, bob)
        directory = _Directory(None)
        app = _with(session_factory, directory)
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(f"/organizations/current/members/{bob}")

        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["error"] == "owns_agents"
        names = sorted(
            [
                await _agent_named(session_factory, tenant_id, first),
                await _agent_named(session_factory, tenant_id, second),
            ]
        )
        assert detail["owned"] == {
            "agents": names,
            "machines": 1,
            "cloud_boxes": 1,
            "service_connections": 0,
            "handed_over": {"room": 1},
            "rooms_kept": 0,
        }
        assert all(name in detail["message"] for name in names)
        assert directory.asked == []
        assert agents.deleted == []
        assert sorted(await _agents_of(session_factory, tenant_id, bob)) == sorted(
            [first, second]
        )
        assert (await _box(session_factory, owned["box"])).desired_state == "running"
        assert await _is_member(session_factory, tenant_id, bob)
        assert await _in_organization(session_factory, tenant_id, bob)

    async def test_with_delete_owned_their_things_go_and_they_are_removed(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        name = await _agent_named(session_factory, tenant_id, agent_id)
        owned = await _belongings(session_factory, tenant_id, bob)
        directory = _Directory(None)
        app = _with(session_factory, directory)
        agents = _Agents(session_factory, None)
        devices = _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            response = await client.delete(
                f"/organizations/current/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == {
            "agents": 1,
            "machines": 1,
            "cloud_boxes": 1,
        }
        assert agents.deleted == [agent_id]
        assert devices.revoked == [(tenant_id, bob, owned["device"])]
        box = await _box(session_factory, owned["box"])
        assert box.desired_state == "deleted"
        assert box.expedite_deletion is True
        assert not await _is_member(session_factory, tenant_id, bob)
        assert not await _in_organization(session_factory, tenant_id, bob)
        organization_id = await _organization_of(session_factory, tenant_id)
        assert directory.asked == [("remove", organization_id, bob)]
        async with tenant_session(session_factory, tenant_id) as session:
            room = await session.get(Room, owned["room"])
            assert room is not None and room.owner_id == ada
            deleted_event = await session.scalar(
                select(AuditEvent).where(
                    AuditEvent.action == AuditAction.AGENT_DELETED.value,
                    AuditEvent.target_id == agent_id,
                )
            )
            assert deleted_event is not None
            assert deleted_event.actor_user_id == ada
            assert deleted_event.details["agent_name"] == name
            removed_event = await session.scalar(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization_id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.MEMBER_REMOVED.value,
                    OrganizationAuditEvent.target_id == bob,
                )
            )
        assert removed_event is not None
        assert removed_event.details["deleted"] == {
            "agents": 1,
            "machines": 1,
            "cloud_boxes": 1,
        }

    async def test_someone_who_is_no_org_admin_is_refused_and_nothing_goes(
        self, session_factory
    ) -> None:
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                bob: ("member", "member"),
                cy: ("admin", "member"),
            },
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        directory = _Directory(None)
        app = _with(session_factory, directory)
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, cy, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 403, refused.text
        assert agents.deleted == []
        assert await _agents_of(session_factory, tenant_id, bob) == [agent_id]
        assert await _is_member(session_factory, tenant_id, bob)

    async def test_the_last_admin_of_a_workspace_is_refused_before_anything_goes(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("member", "org_admin"), bob: ("admin", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        app = _with(session_factory, _Directory(None))
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 409
        assert "last admin" in refused.json()["detail"]
        assert agents.deleted == []
        assert await _agents_of(session_factory, tenant_id, bob) == [agent_id]

    async def test_the_service_account_is_refused_before_its_agents_go(
        self, session_factory
    ) -> None:
        ada, robot = _name("ada"), _name("robot")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), robot: ("member", "member")}
        )
        await _registration_service_account(session_factory, tenant_id, robot)
        agent_id = await _owned_agent(session_factory, tenant_id, robot)
        app = _with(session_factory, _Directory(None))
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/members/{robot}",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 409
        assert refused.json()["detail"] == SERVICE_ACCOUNT_REMOVAL_REFUSAL
        assert agents.deleted == []
        assert await _agents_of(session_factory, tenant_id, robot) == [agent_id]

    async def test_a_deletion_stopped_part_way_keeps_what_went_and_finishes_when_asked_again(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        first = await _owned_agent(session_factory, tenant_id, bob)
        second = await _owned_agent(session_factory, tenant_id, bob)
        failing_on = max(first, second)
        directory = _Directory(None)
        app = _with(session_factory, directory)
        _wired(app, session_factory, _Agents(session_factory, failing_on))

        with pytest.raises(RuntimeError, match="bridge could not be reached"):
            async with _client(app, ada, tenant_id) as client:
                await client.delete(
                    f"/organizations/current/members/{bob}",
                    params={"delete_owned": "true"},
                )

        left = await _agents_of(session_factory, tenant_id, bob)
        assert failing_on in left
        assert await _is_member(session_factory, tenant_id, bob)
        assert await _in_organization(session_factory, tenant_id, bob)
        assert directory.asked == []

        healthy = _Agents(session_factory, None)
        _wired(app, session_factory, healthy)
        async with _client(app, ada, tenant_id) as client:
            response = await client.delete(
                f"/organizations/current/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert response.status_code == 200, response.text
        assert healthy.deleted == left
        assert await _agents_of(session_factory, tenant_id, bob) == []
        assert not await _in_organization(session_factory, tenant_id, bob)


class TestRemovingFromOneOfItsWorkspaces:
    async def test_refused_listing_what_they_own_there(self, session_factory) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        app = _app(session_factory)
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/workspaces/{tenant_id}/members/{bob}"
            )

        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["error"] == "owns_agents"
        assert detail["owned"]["agents"] == [
            await _agent_named(session_factory, tenant_id, agent_id)
        ]
        assert agents.deleted == []
        assert await _is_member(session_factory, tenant_id, bob)

    async def test_with_delete_owned_their_things_there_go_and_they_leave_it(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        owned = await _belongings(session_factory, tenant_id, bob)
        app = _app(session_factory)
        agents = _Agents(session_factory, None)
        devices = _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            response = await client.delete(
                f"/organizations/current/workspaces/{tenant_id}/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == {
            "agents": 1,
            "machines": 1,
            "cloud_boxes": 1,
        }
        assert agents.deleted == [agent_id]
        assert devices.revoked == [(tenant_id, bob, owned["device"])]
        assert (await _box(session_factory, owned["box"])).desired_state == "deleted"
        assert not await _is_member(session_factory, tenant_id, bob)
        # Still in the organization, as any removal from one workspace leaves them.
        assert await _in_organization(session_factory, tenant_id, bob)
        organization_id = await _organization_of(session_factory, tenant_id)
        async with tenant_session(session_factory, tenant_id) as session:
            event = await session.scalar(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization_id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.MEMBER_REMOVED_FROM_WORKSPACE.value,
                    OrganizationAuditEvent.target_id == bob,
                )
            )
        assert event is not None
        assert event.details["deleted"]["agents"] == 1

    async def test_the_last_admin_is_refused_before_anything_goes(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("member", "org_admin"), bob: ("admin", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        app = _app(session_factory)
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/workspaces/{tenant_id}/members/{bob}",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 409
        assert refused.json()["detail"] == "Cannot remove the last admin"
        assert agents.deleted == []
        assert await _agents_of(session_factory, tenant_id, bob) == [agent_id]

    async def test_the_service_account_is_refused_before_its_agents_go(
        self, session_factory
    ) -> None:
        """Where the shared token adds agents, deleting them would take every
        agent added with it."""
        ada, robot = _name("ada"), _name("robot")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), robot: ("member", "member")}
        )
        await _registration_service_account(session_factory, tenant_id, robot)
        agent_id = await _owned_agent(session_factory, tenant_id, robot)
        app = _app(session_factory)
        agents = _Agents(session_factory, None)
        _wired(app, session_factory, agents)

        async with _client(app, ada, tenant_id) as client:
            refused = await client.delete(
                f"/organizations/current/workspaces/{tenant_id}/members/{robot}",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 409
        assert refused.json()["detail"] == SERVICE_ACCOUNT_REMOVAL_REFUSAL
        assert agents.deleted == []
        assert await _agents_of(session_factory, tenant_id, robot) == [agent_id]
        assert await _is_member(session_factory, tenant_id, robot)
