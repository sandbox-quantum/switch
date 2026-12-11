"""What someone owns in an organization's workspaces, for one of its admins
removing them: counted, for the refusal that says what a removal would take,
and deleted once the admin has seen it and asks again (`delete_owned`).

A removal on its own hands what other people depend on to an heir (rooms,
references, documents and the like: `organization_access.remove_membership`)
and removes the person's keys and service connections, and refuses while they
own agents (`gateway/tenants.py`'s `remove_member` says why). Asked to delete
what they own, it first deletes their agents, as deleting each in Switch
Console does, revokes the devices they connected, and sets the cloud boxes
serving those workspaces to be deleted with their disks, through the
organization purge's teardown (`OrganizationPurge.tear_down_boxes_in`). Then
the removal goes ahead as it would have.

Each agent goes on its own, recorded in its workspace's audit log as it goes,
so a deletion that fails part-way leaves what it already deleted deleted and
everything else as it was: asking again counts what is left and carries on.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import Select, func, select

from switch_core.accounts.deletion import AgentRemoval, ControllerRevoker
from switch_core.accounts.transfer import count_handed_over, count_kept_rooms
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import AgentController, CloudMachine, ServiceTokenIssuance
from switch_core.db.session_scope import tenant_session
from switch_core.tenant_context import tenant_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.connections.broker import ServiceBroker
    from switch_core.db.stores.agent_store import AgentStore

logger = logging.getLogger(__name__)

#: The `error` of the refusal that lists what a removal would delete.
OWNS_AGENTS = "owns_agents"

# The controller of a cloud machine: it goes with the machine's teardown.
_CLOUD_CONTROLLER = "ec2"


class BoxTeardown(Protocol):
    """The organization purge's (`OrganizationPurge.tear_down_boxes_in`)."""

    async def tear_down_boxes_in(
        self, user_id: str, tenant_ids: set[str]
    ) -> list[str]: ...


@dataclass(frozen=True)
class Belongings:
    """What someone owns in some workspaces. Deleted with them when asked:
    `agents` (by name), `machines` (the devices they connected) and
    `cloud_boxes`. Removed by any removal: `service_connections`, with the
    access granted on them to their agents. Handed over by any removal:
    `handed_over`, how many of each kind (`transfer.TRANSFER_KINDS`). Left
    with them by any removal: `rooms_kept`, the chats they started, which
    stay with the people in them."""

    agents: list[str]
    machines: int
    cloud_boxes: int
    service_connections: int
    handed_over: dict[str, int]
    rooms_kept: int

    def detail(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Deleted:
    """What a deletion took, for the audit log and the response."""

    agents: int
    machines: int
    cloud_boxes: int

    def detail(self) -> dict[str, int]:
        return asdict(self)


def owns_agents_refusal(belongings: Belongings, message: str) -> dict[str, object]:
    """The 409 detail that says what removing the person would delete, for a
    client to show before asking again with `delete_owned`."""
    return {"error": OWNS_AGENTS, "message": message, "owned": belongings.detail()}


def _live_controllers(user_id: str) -> Select[tuple[str]]:
    return select(AgentController.id).where(
        AgentController.owner_id == user_id,
        AgentController.revoked_at.is_(None),
        AgentController.kind != _CLOUD_CONTROLLER,
    )


async def belongings_in(
    session_factory: async_sessionmaker[AsyncSession],
    agent_store: AgentStore,
    broker: ServiceBroker,
    user_id: str,
    tenant_ids: list[str],
) -> Belongings:
    """What `user_id` owns in `tenant_ids`, each read on its own short
    session. Changes nothing."""
    agents: list[str] = []
    machines = 0
    boxes = 0
    services = 0
    handed: dict[str, int] = {}
    kept = 0
    for tenant_id in tenant_ids:
        async with tenant_session(session_factory, tenant_id) as session:
            agents += [
                agent.name for agent in await agent_store.get_by_owner(session, user_id)
            ]
            machines += (
                await session.scalar(
                    select(func.count()).select_from(
                        _live_controllers(user_id).subquery()
                    )
                )
                or 0
            )
            services += len(await broker.connections(session, user_id))
            for kind, count in (
                await count_handed_over(session, tenant_id=tenant_id, owner_id=user_id)
            ).items():
                handed[kind] = handed.get(kind, 0) + count
            kept += await count_kept_rooms(
                session, tenant_id=tenant_id, owner_id=user_id
            )
            # `cloud_machines` is global; a box names the workspace it serves.
            boxes += (
                await session.scalar(
                    select(func.count())
                    .select_from(CloudMachine)
                    .where(
                        CloudMachine.owner_id == user_id,
                        CloudMachine.backend == "box",
                        CloudMachine.state != "deleted",
                        CloudMachine.tenant_id == tenant_id,
                    )
                )
                or 0
            )
    return Belongings(
        agents=sorted(agents),
        machines=machines,
        cloud_boxes=boxes,
        service_connections=services,
        handed_over=handed,
        rooms_kept=kept,
    )


@dataclass(frozen=True)
class BelongingsDeletion:
    session_factory: async_sessionmaker[AsyncSession]
    protocol: AgentRemoval
    agent_store: AgentStore
    broker: ServiceBroker
    # Agent management's, None where it does not run (`switch_core.main`).
    controllers: ControllerRevoker | None
    boxes: BoxTeardown

    async def delete(
        self, user_id: str, tenant_ids: list[str], *, actor_id: str
    ) -> Deleted:
        """Delete `user_id`'s agents, revoke their devices and tear down their
        cloud boxes in `tenant_ids`, each agent recorded in its workspace's
        audit log as deleted by `actor_id`. Raises whatever stops it, having
        kept what it already did."""
        agents = 0
        machines = 0
        for tenant_id in tenant_ids:
            agents += await self._delete_agents(tenant_id, user_id, actor_id)
            machines += await self._revoke_devices(tenant_id, user_id)
        boxes = await self.boxes.tear_down_boxes_in(user_id, set(tenant_ids))
        logger.info(
            "Deleted %d agent(s), %d device(s) and %d cloud box(es) of user %s "
            "removed by %s",
            agents,
            machines,
            len(boxes),
            user_id,
            actor_id,
        )
        return Deleted(agents=agents, machines=machines, cloud_boxes=len(boxes))

    async def _delete_agents(self, tenant_id: str, user_id: str, actor_id: str) -> int:
        async with tenant_session(self.session_factory, tenant_id) as session:
            owned = [
                (agent.id, agent.name)
                for agent in await self.agent_store.get_by_owner(session, user_id)
            ]
        deleted = 0
        with tenant_scope(tenant_id):
            for agent_id, name in owned:
                try:
                    await self.protocol.delete_agent(agent_id=agent_id)
                except ValueError:
                    # A sub-agent goes with its parent.
                    logger.info("Agent %s was already gone", agent_id)
                    continue
                async with tenant_session(self.session_factory, tenant_id) as session:
                    await record_audit_event(
                        session,
                        tenant_id=tenant_id,
                        actor_user_id=actor_id,
                        action=AuditAction.AGENT_DELETED,
                        target_type="agent",
                        target_id=agent_id,
                        details={
                            "agent_name": name,
                            "owner_id": user_id,
                            "via": "member_removal",
                        },
                    )
                    await session.commit()
                deleted += 1
        return deleted

    async def _revoke_devices(self, tenant_id: str, user_id: str) -> int:
        """Revoke the devices `user_id` connected to `tenant_id`, as removing
        one in Switch Console does, and the service tokens issued to them."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            controller_ids = list(await session.scalars(_live_controllers(user_id)))
        if not controller_ids:
            return 0
        if self.controllers is None:
            logger.warning(
                "User %s's devices %s in workspace %s are left as they are: agent "
                "management is not running to revoke them",
                user_id,
                ", ".join(controller_ids),
                tenant_id,
            )
            return 0
        async with tenant_session(self.session_factory, tenant_id) as session:
            for controller_id in controller_ids:
                await self.controllers.revoke_controller(
                    session, tenant_id, user_id, controller_id
                )
            await session.commit()
            await self.broker.revoke_pending(
                session,
                (
                    ServiceTokenIssuance.principal == "controller",
                    ServiceTokenIssuance.controller_id.in_(controller_ids),
                ),
            )
        return len(controller_ids)
