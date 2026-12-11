from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import AgentControllerOperation

OPEN_STATES = ("pending", "claimed")


class AgentControllerOperationStore:
    """Operations a controller claims under a lease.

    Every state change is a conditional `UPDATE … RETURNING`: the condition is
    the transition's precondition, so a transition that lost a race returns
    nothing rather than overwriting the winner. Every read names its tenant as
    well as relying on the policy, for the reason `JoinDomainStore` gives.
    """

    async def create(
        self,
        session: AsyncSession,
        *,
        controller_id: str,
        agent_id: str | None,
        kind: str,
        params: dict[str, Any],
        created_by: str,
    ) -> AgentControllerOperation:
        operation = AgentControllerOperation(
            controller_id=controller_id,
            agent_id=agent_id,
            kind=kind,
            params=params,
            state="pending",
            created_by=created_by,
        )
        session.add(operation)
        await session.flush()
        await session.refresh(operation)
        return operation

    async def get(
        self, session: AsyncSession, tenant_id: str, operation_id: str
    ) -> AgentControllerOperation | None:
        result = await session.execute(
            select(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.id == operation_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_offered(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        now: datetime,
    ) -> list[AgentControllerOperation]:
        """Pending operations, and claimed ones whose lease has lapsed."""
        result = await session.execute(
            select(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id == controller_id,
                or_(
                    AgentControllerOperation.state == "pending",
                    and_(
                        AgentControllerOperation.state == "claimed",
                        AgentControllerOperation.lease_expires_at <= now,
                    ),
                ),
            )
            .order_by(AgentControllerOperation.created_at, AgentControllerOperation.id)
        )
        return list(result.scalars().all())

    async def list_offered_for_controllers(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_ids: Sequence[str],
        now: datetime,
    ) -> dict[str, list[AgentControllerOperation]]:
        """`list_offered` for several controllers in one query, by controller."""
        result = await session.execute(
            select(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id.in_(controller_ids),
                or_(
                    AgentControllerOperation.state == "pending",
                    and_(
                        AgentControllerOperation.state == "claimed",
                        AgentControllerOperation.lease_expires_at <= now,
                    ),
                ),
            )
            .order_by(AgentControllerOperation.created_at, AgentControllerOperation.id)
        )
        offered: dict[str, list[AgentControllerOperation]] = {}
        for operation in result.scalars().all():
            offered.setdefault(operation.controller_id, []).append(operation)
        return offered

    async def list_for_controllers(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_ids: Sequence[str],
        limit: int,
    ) -> list[AgentControllerOperation]:
        if not controller_ids:
            return []
        result = await session.execute(
            select(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id.in_(controller_ids),
            )
            .order_by(
                AgentControllerOperation.created_at.desc(),
                AgentControllerOperation.id,
            )
            .limit(limit)
        )
        return list(result.scalars().all())

    async def claim(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> AgentControllerOperation | None:
        """Claim a pending operation, or one whose lease has lapsed."""
        return await self._transition(
            session,
            tenant_id,
            operation_id,
            or_(
                AgentControllerOperation.state == "pending",
                and_(
                    AgentControllerOperation.state == "claimed",
                    AgentControllerOperation.lease_expires_at <= now,
                ),
            ),
            state="claimed",
            lease_expires_at=lease_expires_at,
            # A claim starts the work afresh: nothing an earlier claim
            # reported or was sent carries over.
            progress=null(),
            input=null(),
        )

    async def renew_lease(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        lease_expires_at: datetime,
        progress: dict[str, Any] | None,
    ) -> AgentControllerOperation | None:
        """Renew the lease, recording `progress` as the latest report when
        one is sent; a renewal without one keeps the last."""
        values: dict[str, Any] = {"lease_expires_at": lease_expires_at}
        if progress is not None:
            values["progress"] = progress
        return await self._transition(
            session,
            tenant_id,
            operation_id,
            AgentControllerOperation.state == "claimed",
            **values,
        )

    async def give_input(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        given: dict[str, Any],
    ) -> AgentControllerOperation | None:
        """Hold `given` for the claimed operation to take, once: refused
        (None) when it was already sent something."""
        return await self._transition(
            session,
            tenant_id,
            operation_id,
            and_(
                AgentControllerOperation.state == "claimed",
                AgentControllerOperation.input.is_(None),
            ),
            input=given,
        )

    async def take_input(
        self, session: AsyncSession, tenant_id: str, operation_id: str, now: datetime
    ) -> dict[str, Any] | None:
        """What the owner sent and the controller has not taken yet, or None.
        Taking it keeps only when, so it is handed over once."""
        row = (
            await session.execute(
                select(AgentControllerOperation)
                .where(
                    AgentControllerOperation.tenant_id == tenant_id,
                    AgentControllerOperation.id == operation_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None or row.input is None or "taken_at" in row.input:
            return None
        given = dict(row.input)
        row.input = {"taken_at": now.isoformat()}
        await session.flush()
        return given

    async def complete(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        *,
        state: str,
        result: dict[str, Any],
        params: dict[str, Any] | None = None,
    ) -> AgentControllerOperation | None:
        """Record the result; `params`, when given, replaces the operation's
        own, so what it carried only for the controller goes with it."""
        return await self._transition(
            session,
            tenant_id,
            operation_id,
            AgentControllerOperation.state == "claimed",
            state=state,
            result=result,
            lease_expires_at=None,
            **({"params": params} if params is not None else {}),
        )

    async def count_created_since(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        kind: str,
        since: datetime,
    ) -> int:
        """How many operations of `kind` were made for the controller since `since`."""
        result = await session.execute(
            select(func.count())
            .select_from(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id == controller_id,
                AgentControllerOperation.kind == kind,
                AgentControllerOperation.created_at >= since,
            )
        )
        return int(result.scalar_one())

    async def scrub_finished(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        kind: str,
        keep: Sequence[str],
    ) -> int:
        """Cut every finished operation of `kind` on the controller down to the
        params named in `keep`. Returns how many were cut."""
        result = await session.execute(
            select(AgentControllerOperation).where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id == controller_id,
                AgentControllerOperation.kind == kind,
                AgentControllerOperation.state.not_in(OPEN_STATES),
            )
        )
        cut = 0
        for operation in result.scalars().all():
            kept = {k: v for k, v in (operation.params or {}).items() if k in keep}
            if kept != operation.params:
                await self._set_params(session, tenant_id, operation.id, kept)
                cut += 1
        return cut

    async def cut_sealed_in_tenant(
        self, session: AsyncSession, kind: str, created_before: datetime
    ) -> tuple[int, int]:
        """On every controller of the bound tenant: expire open operations of
        `kind` created before `created_before`, then cut `sealed` from every
        finished one still carrying it. Returns how many were expired and how
        many cut. Row-level security confines both to the bound tenant, and
        refuses them with none bound; `tenants_with_login_checks_to_sweep`
        names the tenants to bind."""
        expired = await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.kind == kind,
                AgentControllerOperation.state.in_(OPEN_STATES),
                AgentControllerOperation.created_at < created_before,
            )
            .values(state="expired", lease_expires_at=None)
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        cut = await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.kind == kind,
                AgentControllerOperation.state.not_in(OPEN_STATES),
                AgentControllerOperation.params.has_key("sealed"),
            )
            .values(params=AgentControllerOperation.params.op("-")("sealed"))
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        return len(expired.scalars().all()), len(cut.scalars().all())

    async def _set_params(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        params: dict[str, Any],
    ) -> None:
        await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.id == operation_id,
            )
            .values(params=params)
            .execution_options(synchronize_session=False)
        )

    async def cancel_open(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        controller_id: str,
        agent_id: str | None,
    ) -> list[str]:
        """Cancel every open operation on a controller, or on one agent there.

        Returns the ids cancelled.
        """
        conditions = [
            AgentControllerOperation.tenant_id == tenant_id,
            AgentControllerOperation.controller_id == controller_id,
            AgentControllerOperation.state.in_(OPEN_STATES),
        ]
        if agent_id is not None:
            conditions.append(AgentControllerOperation.agent_id == agent_id)
        result = await session.execute(
            update(AgentControllerOperation)
            .where(*conditions)
            .values(state="cancelled", lease_expires_at=None)
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    async def cancel_open_kinds(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        controller_id: str,
        kinds: Collection[str],
        error: dict[str, str],
    ) -> list[str]:
        """Cancel the controller's open operations of `kinds`, each saying
        why in its result's `error`, as a failed one does. Returns the ids
        cancelled."""
        result = await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id == controller_id,
                AgentControllerOperation.kind.in_(kinds),
                AgentControllerOperation.state.in_(OPEN_STATES),
            )
            .values(state="cancelled", lease_expires_at=None, result={"error": error})
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    async def cancel_open_matching(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        controller_id: str,
        kind: str,
        params: dict[str, Any],
    ) -> list[str]:
        """Cancel the controller's open operations of `kind` whose params
        hold `params`. Returns the ids cancelled."""
        result = await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.controller_id == controller_id,
                AgentControllerOperation.kind == kind,
                AgentControllerOperation.params.contains(params),
                AgentControllerOperation.state.in_(OPEN_STATES),
            )
            .values(state="cancelled", lease_expires_at=None)
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    async def expire_overdue(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        created_before: datetime,
        kind: str | None = None,
    ) -> list[str]:
        """Expire open operations created before `created_before`, of `kind`
        only when given.

        An operation offered for that long and never finished is not going to
        be; leaving it open would offer it for ever. Returns the ids expired.
        """
        conditions = [
            AgentControllerOperation.tenant_id == tenant_id,
            AgentControllerOperation.controller_id == controller_id,
            AgentControllerOperation.state.in_(OPEN_STATES),
            AgentControllerOperation.created_at < created_before,
        ]
        if kind is not None:
            conditions.append(AgentControllerOperation.kind == kind)
        result = await session.execute(
            update(AgentControllerOperation)
            .where(*conditions)
            .values(state="expired", lease_expires_at=None)
            .returning(AgentControllerOperation.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    async def _transition(
        self,
        session: AsyncSession,
        tenant_id: str,
        operation_id: str,
        precondition: Any,
        **values: Any,
    ) -> AgentControllerOperation | None:
        result = await session.execute(
            update(AgentControllerOperation)
            .where(
                AgentControllerOperation.tenant_id == tenant_id,
                AgentControllerOperation.id == operation_id,
                precondition,
            )
            .values(**values)
            .returning(AgentControllerOperation)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return result.scalar_one_or_none()
