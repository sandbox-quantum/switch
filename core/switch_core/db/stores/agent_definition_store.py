from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, cast, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from switch_core.db.fingerprint import Fingerprint, row_hash
from switch_core.db.models import Agent, AgentController, AgentDefinition


@dataclass(frozen=True)
class Placement:
    """A definition placed on a controller, with what a binding needs of the
    controller: its name, and whether it is revoked. `controller_name` is None
    when the controller's row is gone."""

    agent_id: str
    controller_id: str
    desired_state: str
    controller_name: str | None
    controller_revoked_at: datetime | None
    # Whether the agent is suspended (`accounts/suspension.py`), which stops
    # its binding as an archived workspace does.
    agent_suspended: bool


@dataclass(frozen=True)
class PlacedDevice:
    """The device (agent controller) a managed agent is placed on, as a list
    of agents shows it: its name, who owns it, and whether it was removed."""

    agent_id: str
    controller_id: str
    name: str
    owner_id: str
    revoked: bool


def _placement_hash() -> ColumnElement[int]:
    """What a binding is made of (`management/bindings.py`), so a fingerprint
    of it changes exactly when some binding would."""
    return row_hash(
        AgentDefinition.agent_id,
        func.coalesce(AgentDefinition.controller_id, ""),
        AgentDefinition.desired_state,
        func.coalesce(AgentController.name, ""),
        cast(AgentController.revoked_at.is_not(None), Text),
        cast(Agent.suspended_at.is_not(None), Text),
    )


class DefinitionChanged(Exception):
    """A definition changed between being read and being written."""


class AgentDefinitionStore:
    """Managed agent definitions, one per agent.

    Every read names its tenant as well as relying on the policy, for the
    reason `JoinDomainStore` gives.
    """

    async def create(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        owner_id: str,
        controller_id: str | None,
        desired_state: str,
        definition: dict[str, Any],
    ) -> AgentDefinition:
        row = AgentDefinition(
            agent_id=agent_id,
            owner_id=owner_id,
            controller_id=controller_id,
            revision=1,
            desired_state=desired_state,
            definition=definition,
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row

    async def get_for_agent(
        self, session: AsyncSession, tenant_id: str, agent_id: str
    ) -> AgentDefinition | None:
        result = await session.execute(
            select(AgentDefinition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
        return result.scalar_one_or_none()

    async def providers_of(
        self, session: AsyncSession, tenant_id: str, agent_ids: Collection[str]
    ) -> dict[str, str]:
        """The provider of each agent among `agent_ids` that has a definition
        (the managed ones), by agent id."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(AgentDefinition.agent_id, AgentDefinition.definition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(agent_ids),
            )
        )
        return {
            agent_id: str(definition.get("provider"))
            for agent_id, definition in result.all()
        }

    async def list_for_owner(
        self, session: AsyncSession, tenant_id: str, owner_id: str
    ) -> list[tuple[AgentDefinition, Agent]]:
        result = await session.execute(
            select(AgentDefinition, Agent)
            .join(
                Agent,
                (Agent.id == AgentDefinition.agent_id)
                & (Agent.tenant_id == AgentDefinition.tenant_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.owner_id == owner_id,
            )
            .order_by(Agent.name)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def list_for_tenant(
        self, session: AsyncSession, tenant_id: str
    ) -> list[tuple[AgentDefinition, Agent]]:
        """Every definition in the workspace, whoever owns it."""
        result = await session.execute(
            select(AgentDefinition, Agent)
            .join(
                Agent,
                (Agent.id == AgentDefinition.agent_id)
                & (Agent.tenant_id == AgentDefinition.tenant_id),
            )
            .where(AgentDefinition.tenant_id == tenant_id)
            .order_by(Agent.name)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def list_for_controller(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> list[tuple[AgentDefinition, Agent]]:
        result = await session.execute(
            select(AgentDefinition, Agent)
            .join(
                Agent,
                (Agent.id == AgentDefinition.agent_id)
                & (Agent.tenant_id == AgentDefinition.tenant_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.controller_id == controller_id,
            )
            .order_by(Agent.name)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def list_placed(
        self, session: AsyncSession, tenant_id: str
    ) -> list[AgentDefinition]:
        """Every definition placed on a controller."""
        result = await session.execute(
            select(AgentDefinition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.controller_id.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def placements(
        self, session: AsyncSession, tenant_id: str
    ) -> tuple[list[Placement], Fingerprint]:
        """Every definition placed on a controller, with its controller's name
        and revocation, and the fingerprint of them, in one statement: the
        columns a binding is made of and nothing else, so neither a
        definition's document nor a controller's status is read."""
        result = await session.execute(
            select(
                AgentDefinition.agent_id,
                AgentDefinition.controller_id,
                AgentDefinition.desired_state,
                AgentController.name,
                AgentController.revoked_at,
                Agent.suspended_at,
                func.count().over(),
                func.sum(_placement_hash()).over(),
            )
            .select_from(AgentDefinition)
            .join(Agent, _agent_of())
            .outerjoin(AgentController, _placed_on())
            .where(*_placed_in(tenant_id))
        )
        rows = result.all()
        if not rows:
            return [], (0, 0)
        placements = [
            Placement(
                agent_id=agent_id,
                controller_id=controller_id,
                desired_state=desired_state,
                controller_name=name,
                controller_revoked_at=revoked_at,
                agent_suspended=suspended_at is not None,
            )
            for (
                agent_id,
                controller_id,
                desired_state,
                name,
                revoked_at,
                suspended_at,
                _,
                _,
            ) in rows
        ]
        return placements, (int(rows[0][6]), int(rows[0][7]))

    async def devices(
        self, session: AsyncSession, tenant_id: str
    ) -> dict[str, PlacedDevice]:
        """The device each placed agent is on, keyed by agent id, in one
        statement. An agent placed nowhere has no key."""
        result = await session.execute(
            select(
                AgentDefinition.agent_id,
                AgentController.id,
                AgentController.name,
                AgentController.owner_id,
                AgentController.revoked_at,
            )
            .join(AgentController, _placed_on())
            .where(*_placed_in(tenant_id))
        )
        return {
            agent_id: PlacedDevice(
                agent_id=agent_id,
                controller_id=controller_id,
                name=name,
                owner_id=owner_id,
                revoked=revoked_at is not None,
            )
            for agent_id, controller_id, name, owner_id, revoked_at in result.all()
        }

    async def placements_fingerprint(
        self, session: AsyncSession, tenant_id: str
    ) -> Fingerprint:
        """The fingerprint `placements` returns, without the rows."""
        result = await session.execute(
            select(func.count(), func.coalesce(func.sum(_placement_hash()), 0))
            .select_from(AgentDefinition)
            .join(Agent, _agent_of())
            .outerjoin(AgentController, _placed_on())
            .where(*_placed_in(tenant_id))
        )
        count, total = result.one()
        return int(count), int(total)

    async def update(
        self,
        session: AsyncSession,
        tenant_id: str,
        agent_id: str,
        *,
        controller_id: str | None,
        desired_state: str,
        definition: dict[str, Any],
        expected_revision: int | None,
    ) -> AgentDefinition:
        """Replace the placement, desired state and definition, bumping the
        revision. With `expected_revision`, only while the definition is still
        at it: `DefinitionChanged` when something changed it since it was read."""
        conditions = [
            AgentDefinition.tenant_id == tenant_id,
            AgentDefinition.agent_id == agent_id,
        ]
        if expected_revision is not None:
            conditions.append(AgentDefinition.revision == expected_revision)
        result = await session.execute(
            update(AgentDefinition)
            .where(*conditions)
            .values(
                controller_id=controller_id,
                desired_state=desired_state,
                definition=definition,
                revision=AgentDefinition.revision + 1,
            )
            .returning(AgentDefinition)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        row = result.scalar_one_or_none()
        if row is None and expected_revision is not None:
            raise DefinitionChanged(
                f"The definition of agent {agent_id} changed since revision "
                f"{expected_revision} was read"
            )
        if row is None:
            raise LookupError(f"No definition for agent: {agent_id}")
        return row

    async def bump_revisions(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> list[AgentDefinition]:
        """Increment `revision` for every managed agent definition in `agent_ids`
        so controllers re-apply their session template (e.g. after attached
        Library skills change)."""
        if not agent_ids:
            return []
        result = await session.execute(
            update(AgentDefinition)
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(agent_ids),
            )
            .values(revision=AgentDefinition.revision + 1)
            .returning(AgentDefinition)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return list(result.scalars().all())

    async def agent_suspended(
        self, session: AsyncSession, tenant_id: str, agent_id: str
    ) -> bool:
        """Whether the agent is suspended (`accounts/suspension.py`)."""
        suspended_at = await session.scalar(
            select(Agent.suspended_at).where(
                Agent.tenant_id == tenant_id, Agent.id == agent_id
            )
        )
        return suspended_at is not None

    async def delete(
        self, session: AsyncSession, tenant_id: str, agent_id: str
    ) -> None:
        await session.execute(
            delete(AgentDefinition)
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
            .execution_options(synchronize_session=False)
        )


def _agent_of() -> ColumnElement[bool]:
    return (Agent.tenant_id == AgentDefinition.tenant_id) & (
        Agent.id == AgentDefinition.agent_id
    )


def _placed_on() -> ColumnElement[bool]:
    return (AgentController.tenant_id == AgentDefinition.tenant_id) & (
        AgentController.id == AgentDefinition.controller_id
    )


def _placed_in(tenant_id: str) -> tuple[ColumnElement[bool], ...]:
    return (
        AgentDefinition.tenant_id == tenant_id,
        AgentDefinition.controller_id.is_not(None),
    )
