"""A person deleting their own account, and with it the organizations only
they are in.

An organization nobody else is in has nobody left to run it once its last
member is gone, so the dashboard offers to delete it with the account, ticked
by default. Ticked, each such organization is purged whole, as
`switch-purge-organization` does (`organization_purge.py`): Switch Trust is
asked to delete what it holds for its rooms first, then its rows go, then it
is taken out of WorkOS (`purge_elsewhere.py`). Whatever the purges left of the
account then goes through `AccountDeletion`, as a deletion without them does.

Either way, once the account is gone its WorkOS user leaves the organizations
other people keep (`WorkOSOffboarding.leave`): its memberships there go, and
the user itself when nothing else uses it. An organization only the person is
in that they chose to keep keeps its membership, so it can still be found at
WorkOS.

The WorkOS environment can be shared with Switch Trust, where one membership
serves both products: leaving an organization here leaves it there too. The
dialog says so.

Every refusal is checked before anything changes. What fails at WorkOS once
the account is gone can't be retried by the person, whose account no longer
exists, so it is logged as an error naming what is left, for an operator to
finish with `switch-purge-organization`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from switch_core.accounts.account_reset import (
    PURGE_WAITING,
    refuse_installs_it_cannot_end,
    sole_organization_plan,
)
from switch_core.accounts.deletion import (
    AccountDeletionRefused,
    AccountDeletionWaiting,
    Workspace,
)
from switch_core.accounts.organization_purge import PurgeRefused
from switch_core.accounts.purge_elsewhere import PurgeElsewhere
from switch_core.db.models import TENANT_ZERO_ID, Organization, Tenant
from switch_core.db.session_scope import organization_session, tenant_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.accounts.deletion import AccountDeletion
    from switch_core.accounts.organization_purge import (
        OrganizationPurge,
        PurgeOutcome,
        PurgePlan,
    )
    from switch_core.accounts.workos_offboarding import WorkOSOffboarding
    from switch_core.db.models import User
    from switch_core.organization_admin_notices import AdminChange
    from switch_core.trust.client import TrustSessionEraser

logger = logging.getLogger(__name__)


class TrustErasers(Protocol):
    async def session_eraser(self, organization_id: str) -> TrustSessionEraser | None:
        """The eraser `organization_id`'s own Switch Trust settings make, or
        None when it connected no policy (`GuardrailsClient.session_eraser`)."""
        ...


@dataclass(frozen=True)
class OwnOrganization:
    """An organization only the person is in, which can go with the account."""

    id: str
    name: str
    workspaces: list[str]


@dataclass(frozen=True)
class _Plan:
    plans: list[PurgePlan]
    # The account's workspaces the purges don't take, left to `AccountDeletion`.
    remaining: list[Workspace]
    # True when a purge deletes the account itself: it belongs to nothing else.
    deleted_by_purge: bool


@dataclass
class OutsideSwitch:
    """What a deletion reaches outside Switch with: Switch Trust and WorkOS."""

    session_factory: async_sessionmaker[AsyncSession]
    trust: TrustErasers
    # None on a server with no WorkOS API key.
    workos: WorkOSOffboarding | None
    # The issuer whose subjects are WorkOS user ids (`PurgeElsewhere`).
    sign_in_issuer: str | None

    async def for_purge(self, organization_id: str) -> PurgeElsewhere:
        """Read before the purge: the organization's Switch Trust settings go
        with its rows."""
        return PurgeElsewhere(
            session_factory=self.session_factory,
            workos=self.workos,
            trust=await self.trust.session_eraser(organization_id),
            sign_in_issuer=self.sign_in_issuer,
        )


@dataclass
class OwnOrganizationsDeletion:
    session_factory: async_sessionmaker[AsyncSession]
    purge: OrganizationPurge
    deletion: AccountDeletion
    outside: OutsideSwitch

    async def own_organizations(self, user_id: str) -> list[OwnOrganization]:
        """The organizations only `user_id` is in, which a deletion with them
        purges. One holding the server's default workspace is never among
        them: it can't be purged."""
        own = []
        for plan in await self._sole_plans(user_id):
            own.append(
                OwnOrganization(
                    id=plan.organization_id,
                    name=plan.name,
                    workspaces=sorted(w.name for w in plan.workspaces),
                )
            )
        return own

    async def refusal(
        self,
        session: AsyncSession,
        user: User,
        workspaces: list[Workspace],
        *,
        with_organizations: bool,
    ) -> str | None:
        """What `delete` would refuse with now, or None. Changes nothing."""
        if not with_organizations:
            return await self.deletion.refusal(session, user, workspaces)
        try:
            planned = await self._plan(user, workspaces)
        except AccountDeletionRefused as refused:
            return str(refused)
        if planned.deleted_by_purge:
            return None
        # Every workspace of the account's, the purged ones included: a box
        # serving one of those is the account's own, torn down before the purge.
        refusals = await self.deletion.machines.machine_refusals(
            user.id, {w.id for w in workspaces}
        )
        return " ".join(refusals) if refusals else None

    async def delete(
        self,
        session: AsyncSession,
        user: User,
        workspaces: list[Workspace],
        *,
        with_organizations: bool,
        actor_id: str,
        delete_messages: bool = False,
    ) -> list[AdminChange]:
        """Delete the account, with its own organizations when
        `with_organizations`, then leave at WorkOS the organizations other
        people keep. Returns what `AccountDeletion.delete` returns, for the
        caller to send. Raises as `AccountDeletion.delete` does, and
        `AccountDeletionWaiting` while a purge waits on something outside
        Switch: asking again carries on."""
        user_id = user.id
        sole = {plan.organization_id for plan in await self._sole_plans(user_id)}
        leaving = [
            organization_id
            for organization_id in await self.purge.organizations_of(user_id)
            if organization_id not in sole
        ]
        workos_organizations = await self._workos_organizations(leaving)
        workos_users = await self._workos_users(user_id)
        if not with_organizations:
            changes = await self.deletion.delete(
                session,
                user,
                workspaces,
                actor_id=actor_id,
                delete_messages=delete_messages,
            )
        else:
            changes = await self._delete_with_organizations(
                session,
                user,
                workspaces,
                actor_id,
                delete_messages=delete_messages,
            )
        await self._leave_at_workos(user_id, workos_organizations, workos_users)
        return changes

    async def _delete_with_organizations(
        self,
        session: AsyncSession,
        user: User,
        workspaces: list[Workspace],
        actor_id: str,
        *,
        delete_messages: bool = False,
    ) -> list[AdminChange]:
        planned = await self._plan(user, workspaces)
        # First, as a deletion's always is: the account's machine rows must
        # outlive their boxes' removal.
        await self.deletion.tear_down_machines(user, workspaces, actor_id, reset=False)
        request = f"Account deletion by user {user.id}"
        for plan in planned.plans:
            await self._purge(user.id, plan, request)
        if planned.deleted_by_purge:
            return []
        return await self.deletion.delete(
            session,
            user,
            planned.remaining,
            actor_id=actor_id,
            delete_messages=delete_messages,
        )

    async def _purge(self, user_id: str, plan: PurgePlan, request: str) -> None:
        try:
            outcome = await self.purge.prepare(plan, request)
        except PurgeRefused as refused:
            # Refused after the teardown: the account can claim again.
            await self.deletion.clear_deleting(user_id)
            raise AccountDeletionRefused(str(refused)) from None
        if outcome.waiting:
            raise AccountDeletionWaiting(PURGE_WAITING, list(outcome.waiting))
        elsewhere = await self.outside.for_purge(plan.organization_id)
        trust = await elsewhere.erase_at_trust(plan, request)
        if trust.failed:
            await self.deletion.clear_deleting(user_id)
            raise AccountDeletionRefused(
                f"Switch Trust couldn't delete what it holds for {plan.name}, so "
                "nothing has been deleted yet. Try again in a moment."
            )
        outcome = await self.purge.delete(plan, request, outcome)
        _finished(outcome, user_id)
        done = await elsewhere.run(plan, request, trust)
        if done.workos is not None and done.workos.failures:
            logger.error(
                "Deleting user %s purged organization %s, but WorkOS was left "
                "part-way; run switch-purge-organization %s to finish: %s",
                user_id,
                plan.organization_id,
                plan.organization_id,
                "; ".join(done.workos.failures),
            )
        if done.left_by_hand:
            logger.warning(
                "Deleting user %s purged organization %s; what is left at WorkOS "
                "or Switch Trust is in the server audit log, for a person to "
                "remove",
                user_id,
                plan.organization_id,
            )

    async def _plan(self, user: User, workspaces: list[Workspace]) -> _Plan:
        """Reads only; raises `AccountDeletionRefused` for what can't be
        deleted now."""
        plans = await self._sole_plans(user.id)
        for plan in plans:
            if plan.refusals:
                raise AccountDeletionRefused(" ".join(plan.refusals))
        purged = {w.id for plan in plans for w in plan.workspaces}
        remaining = [w for w in workspaces if w.id not in purged]
        deleted_by_purge = any(
            account.id == user.id and account.kept_because is None
            for plan in plans
            for account in plan.accounts
        )
        if not deleted_by_purge:
            reason = await self.deletion.refusal_besides_machines(user, remaining)
            if reason is not None:
                raise AccountDeletionRefused(reason)
        await refuse_installs_it_cannot_end(
            self.session_factory, self.purge, sorted(purged)
        )
        return _Plan(
            plans=plans, remaining=remaining, deleted_by_purge=deleted_by_purge
        )

    async def _sole_plans(self, user_id: str) -> list[PurgePlan]:
        plans = []
        default_organization = await self._default_workspace_organization()
        for organization_id in await self.purge.organizations_of(user_id):
            if organization_id == default_organization:
                continue
            plan = await sole_organization_plan(
                self.session_factory, self.purge, user_id, organization_id
            )
            if plan is not None:
                plans.append(plan)
        return plans

    async def _default_workspace_organization(self) -> str | None:
        """The organization holding the server's default workspace, which
        can't be purged; None when no organization holds it."""
        async with tenant_session(self.session_factory, TENANT_ZERO_ID) as session:
            tenant = await session.get(Tenant, TENANT_ZERO_ID)
        return None if tenant is None else tenant.organization_id

    async def _workos_organizations(self, organization_ids: list[str]) -> list[str]:
        found = []
        for organization_id in organization_ids:
            async with organization_session(
                self.session_factory, organization_id
            ) as session:
                organization = await session.get(Organization, organization_id)
            if organization is not None and organization.workos_organization_id:
                found.append(organization.workos_organization_id)
        return found

    async def _workos_users(self, user_id: str) -> list[str]:
        """The WorkOS user ids the account signs in as, read before it goes."""
        return await self._elsewhere().sign_ins_of(user_id)

    def _elsewhere(self) -> PurgeElsewhere:
        return PurgeElsewhere(
            session_factory=self.session_factory,
            workos=self.outside.workos,
            trust=None,
            sign_in_issuer=self.outside.sign_in_issuer,
        )

    async def _leave_at_workos(
        self, user_id: str, workos_organizations: list[str], workos_users: list[str]
    ) -> None:
        if not workos_users or not workos_organizations:
            return
        workos = self.outside.workos
        if workos is None:
            logger.warning(
                "Deleted user %s, but this server has no WORKOS_API_KEY, so its "
                "WorkOS user(s) %s are still members of organization(s) %s; "
                "remove them by hand",
                user_id,
                ", ".join(workos_users),
                ", ".join(workos_organizations),
            )
            return
        elsewhere = self._elsewhere()
        for workos_user in workos_users:
            steps = await workos.leave(
                workos_organizations,
                workos_user,
                deletable=not await elsewhere.signs_in(workos_user),
            )
            if steps.failures:
                logger.error(
                    "Deleted user %s, but WorkOS user %s could not be taken out "
                    "of organization(s) %s; remove it by hand: %s",
                    user_id,
                    workos_user,
                    ", ".join(workos_organizations),
                    "; ".join(steps.failures),
                )


def _finished(outcome: PurgeOutcome, user_id: str) -> None:
    for account, error in outcome.failed_accounts:
        if account.id == user_id:
            raise RuntimeError(f"Deleting user {user_id} failed: {error}")
