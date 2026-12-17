"""People's own secrets, their grants to agents, and the record of deliveries.

Core never holds a secret's value: a grant carries it sealed to one machine's
key, which only that machine can open. This store moves the sealed envelope
and the scope sealed with it, and never looks inside.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    Agent,
    AgentDefinition,
    AgentSecret,
    AgentSecretDelivery,
    AgentSecretGrant,
    AgentSessionActivityItem,
    AgentSessionPlacement,
    agent_secret_grant_revision_sequence,
    require_tenant_id,
)


class AgentSecretStore:
    # ── Secrets ──────────────────────────────────────────────────────────────

    async def create_secret(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        name: str,
        note: str,
        expires_at: datetime | None,
    ) -> AgentSecret:
        secret = AgentSecret(
            owner_user_id=owner_user_id, name=name, note=note, expires_at=expires_at
        )
        session.add(secret)
        await session.flush()
        await session.refresh(secret)
        return secret

    async def get_secret(
        self, session: AsyncSession, secret_id: str
    ) -> AgentSecret | None:
        result = await session.execute(
            select(AgentSecret).where(
                AgentSecret.tenant_id == require_tenant_id(),
                AgentSecret.id == secret_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_secret_by_name(
        self, session: AsyncSession, owner_user_id: str, name: str
    ) -> AgentSecret | None:
        result = await session.execute(
            select(AgentSecret).where(
                AgentSecret.tenant_id == require_tenant_id(),
                AgentSecret.owner_user_id == owner_user_id,
                AgentSecret.name == name,
            )
        )
        return result.scalar_one_or_none()

    async def list_secrets(
        self, session: AsyncSession, owner_user_id: str
    ) -> list[AgentSecret]:
        return list(
            await session.scalars(
                select(AgentSecret)
                .where(
                    AgentSecret.tenant_id == require_tenant_id(),
                    AgentSecret.owner_user_id == owner_user_id,
                )
                .order_by(AgentSecret.name)
            )
        )

    async def delete_secret(self, session: AsyncSession, secret_id: str) -> None:
        """Delete the secret; its grants go with it."""
        await session.execute(
            delete(AgentSecret).where(
                AgentSecret.tenant_id == require_tenant_id(),
                AgentSecret.id == secret_id,
            )
        )

    # ── Grants ───────────────────────────────────────────────────────────────

    async def list_grants(
        self, session: AsyncSession, secret_ids: list[str]
    ) -> list[AgentSecretGrant]:
        return list(
            await session.scalars(
                select(AgentSecretGrant)
                .where(
                    AgentSecretGrant.tenant_id == require_tenant_id(),
                    AgentSecretGrant.secret_id.in_(secret_ids),
                )
                .order_by(AgentSecretGrant.created_at)
            )
        )

    async def get_grant(
        self, session: AsyncSession, secret_id: str, agent_id: str
    ) -> AgentSecretGrant | None:
        result = await session.execute(
            select(AgentSecretGrant)
            .where(
                AgentSecretGrant.tenant_id == require_tenant_id(),
                AgentSecretGrant.secret_id == secret_id,
                AgentSecretGrant.agent_id == agent_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def put_grant(
        self,
        session: AsyncSession,
        *,
        secret: AgentSecret,
        agent_id: str,
        controller_id: str,
        delivery: str,
        scope: dict[str, Any],
        sealed: dict[str, Any],
        granted_by: str,
    ) -> AgentSecretGrant:
        """Create the agent's grant of the secret, or replace it in place."""
        values: dict[str, Any] = {
            "controller_id": controller_id,
            "delivery": delivery,
            "scope": scope,
            "sealed": sealed,
            "granted_by": granted_by,
        }
        await session.execute(
            insert(AgentSecretGrant)
            .values(
                tenant_id=require_tenant_id(),
                secret_id=secret.id,
                agent_id=agent_id,
                name=secret.name,
                **values,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "agent_id", "secret_id"],
                set_={
                    **values,
                    "revision": agent_secret_grant_revision_sequence.next_value(),
                    "updated_at": func.now(),
                },
            )
        )
        grant = await self.get_grant(session, secret.id, agent_id)
        if grant is None:
            raise RuntimeError(
                f"The grant of {secret.name} just saved could not be read."
            )
        return grant

    async def delete_grant(
        self, session: AsyncSession, secret_id: str, agent_id: str
    ) -> None:
        await session.execute(
            delete(AgentSecretGrant).where(
                AgentSecretGrant.tenant_id == require_tenant_id(),
                AgentSecretGrant.secret_id == secret_id,
                AgentSecretGrant.agent_id == agent_id,
            )
        )

    async def delete_grants_of(self, session: AsyncSession, secret_id: str) -> int:
        """Delete every grant of the secret; how many there were."""
        result = await session.execute(
            delete(AgentSecretGrant).where(
                AgentSecretGrant.tenant_id == require_tenant_id(),
                AgentSecretGrant.secret_id == secret_id,
            )
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def current_machine(self, session: AsyncSession, agent_id: str) -> str | None:
        """The controller that runs the managed agent now, or None."""
        return await session.scalar(
            select(AgentDefinition.controller_id).where(
                AgentDefinition.tenant_id == require_tenant_id(),
                AgentDefinition.agent_id == agent_id,
            )
        )

    async def live_grants(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        owner_user_id: str,
        controller_id: str,
    ) -> list[tuple[AgentSecretGrant, AgentSecret]]:
        """The agent's grants a session on `controller_id` may be given: of a
        secret its owner holds, sealed for that machine, not expired."""
        rows = await session.execute(
            select(AgentSecretGrant, AgentSecret)
            .join(
                AgentSecret,
                (AgentSecret.tenant_id == AgentSecretGrant.tenant_id)
                & (AgentSecret.id == AgentSecretGrant.secret_id),
            )
            .where(
                AgentSecretGrant.tenant_id == require_tenant_id(),
                AgentSecretGrant.agent_id == agent_id,
                AgentSecretGrant.controller_id == controller_id,
                AgentSecret.owner_user_id == owner_user_id,
                or_(
                    AgentSecret.expires_at.is_(None),
                    AgentSecret.expires_at > func.now(),
                ),
            )
            .order_by(AgentSecret.name)
        )
        return [(grant, secret) for grant, secret in rows.tuples()]

    async def agent_grants(
        self, session: AsyncSession, agent_id: str, grant_ids: list[str]
    ) -> list[AgentSecretGrant]:
        """Those of `grant_ids` that are grants to the agent."""
        return list(
            await session.scalars(
                select(AgentSecretGrant).where(
                    AgentSecretGrant.tenant_id == require_tenant_id(),
                    AgentSecretGrant.agent_id == agent_id,
                    AgentSecretGrant.id.in_(grant_ids),
                )
            )
        )

    # ── Deliveries ───────────────────────────────────────────────────────────

    async def record_delivery(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        grant: AgentSecretGrant,
        revision: int,
        session_id: str,
    ) -> None:
        session.add(
            AgentSecretDelivery(
                owner_user_id=owner_user_id,
                agent_id=grant.agent_id,
                controller_id=grant.controller_id,
                secret_id=grant.secret_id,
                secret_name=grant.name,
                grant_revision=revision,
                session_id=session_id,
            )
        )
        await session.flush()

    async def list_deliveries(
        self, session: AsyncSession, owner_user_id: str, *, limit: int, offset: int
    ) -> list[tuple[AgentSecretDelivery, str | None]]:
        """The owner's delivery records, newest first, each with the room
        its session is placed in now, else the last one it acted in; None
        when neither is known, or when the agent no longer belongs to the
        owner, whose old record must not name its new owner's rooms."""
        tenant_id = require_tenant_id()
        placed = (
            select(AgentSessionPlacement.room_id)
            .where(
                AgentSessionPlacement.tenant_id == tenant_id,
                AgentSessionPlacement.agent_id == AgentSecretDelivery.agent_id,
                AgentSessionPlacement.session_id == AgentSecretDelivery.session_id,
            )
            .limit(1)
            .scalar_subquery()
        )
        acted = (
            select(AgentSessionActivityItem.room_id)
            .where(
                AgentSessionActivityItem.tenant_id == tenant_id,
                AgentSessionActivityItem.agent_id == AgentSecretDelivery.agent_id,
                AgentSessionActivityItem.session_id == AgentSecretDelivery.session_id,
                AgentSessionActivityItem.room_id.is_not(None),
            )
            .order_by(AgentSessionActivityItem.occurred_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        rows = await session.execute(
            select(
                AgentSecretDelivery,
                case((Agent.owner_id == owner_user_id, func.coalesce(placed, acted))),
            )
            .outerjoin(
                Agent,
                (Agent.tenant_id == AgentSecretDelivery.tenant_id)
                & (Agent.id == AgentSecretDelivery.agent_id),
            )
            .where(
                AgentSecretDelivery.tenant_id == require_tenant_id(),
                AgentSecretDelivery.owner_user_id == owner_user_id,
            )
            .order_by(AgentSecretDelivery.delivered_at.desc(), AgentSecretDelivery.id)
            .limit(limit)
            .offset(offset)
        )
        return [(delivery, room_id) for delivery, room_id in rows.tuples()]

    async def prune_deliveries(self, session: AsyncSession, cutoff: datetime) -> int:
        """Delete the bound tenant's delivery records made before `cutoff`."""
        result = await session.execute(
            delete(AgentSecretDelivery).where(
                AgentSecretDelivery.tenant_id == require_tenant_id(),
                AgentSecretDelivery.delivered_at < cutoff,
            )
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
