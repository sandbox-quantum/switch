"""Wiping a test account, on a server that allows it.

For test and canary servers, where the same person signs up again and again.
It reuses the operator's organization purge (`organization_purge.py`):

- An organization nobody else is in is purged whole, as
  `switch-purge-organization` does, and the purge deletes the account with it
  unless the person belongs somewhere else too.
- In an organization with other people (Switch Cloud, where everyone shares
  one), only the workspaces the person is alone in are purged; the
  organization stays.

Whatever the purge left of the account then goes through `AccountDeletion`,
which leaves the remaining workspaces, the server's default one included,
and drops the organization memberships, once the account's cloud machines
are torn down. Every refusal is checked before anything changes.

Keeping the login (`keep_login`) wipes the same workspaces and cloud
machines but leaves the account itself, with its sign-in and any workspace
someone else is in, so the person can run getting started again from
creating a workspace, with their answers about their team and their
license acceptance cleared so those steps are asked again.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from sqlalchemy import null, select, update

from switch_core.accounts.deletion import (
    FORMER_MEMBER,
    AccountDeletionRefused,
    AccountDeletionWaiting,
    Workspace,
)
from switch_core.accounts.organization_purge import (
    PurgeOutcome,
    PurgePlan,
    PurgeRefused,
)
from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import (
    TENANT_ZERO_ID,
    MessagingInstall,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.messaging_install_store import INSTALL_ACTIVE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.accounts.deletion import AccountDeletion
    from switch_core.accounts.organization_purge import OrganizationPurge
    from switch_core.organization_admin_notices import AdminChange


@dataclass(frozen=True)
class _ResetPlan:
    """What a reset would do, once nothing refuses it."""

    plans: list[PurgePlan]
    alone: dict[str, set[str]]
    remaining: list[Workspace]
    deleted_by_purge: bool


@dataclass
class AccountReset:
    session_factory: async_sessionmaker[AsyncSession]
    purge: OrganizationPurge
    deletion: AccountDeletion

    async def refusal(
        self, user: User, workspaces: list[Workspace], *, keep_login: bool
    ) -> str | None:
        """What `reset` would refuse with now, or None when it would go ahead.
        Changes nothing. A cloud machine is no refusal: the reset tears it
        down. Nor is a messaging app the purge can disconnect, in a workspace
        it purges."""
        try:
            await self._plan(user, workspaces, keep_login=keep_login)
        except AccountDeletionRefused as refused:
            return str(refused)
        return None

    async def reset(
        self,
        session: AsyncSession,
        user: User,
        workspaces: list[Workspace],
        *,
        keep_login: bool,
    ) -> list[AdminChange]:
        """Wipe the account, or with `keep_login` everything it owns but the
        account itself. `session` is the caller's, as `AccountDeletion`
        takes it. Returns what `AccountDeletion.delete` returns for the
        caller to send, nothing when the purge deleted the account or the
        login is kept. Raises `AccountDeletionRefused`, before anything
        changes, for what can't be wiped now, and `AccountDeletionWaiting`
        while a cloud machine is still being torn down or a box's disk is not
        yet confirmed removed: asking again finishes it. A box whose removal
        was claimed is never brought back, so the account's next box is new.
        The teardown is the account deletion's own
        (`AccountDeletion.tear_down_machines`)."""
        planned = await self._plan(user, workspaces, keep_login=keep_login)
        plans, alone = planned.plans, planned.alone
        remaining, deleted_by_purge = planned.remaining, planned.deleted_by_purge
        # First in every case, a purge that deletes the account included:
        # the account's machine rows must outlive their boxes' removal.
        await self.deletion.tear_down_machines(user, workspaces, user.id, reset=True)

        request = f"Test-account reset by user {user.id}"
        # shortcut: a sole organization purged before workspaces in a shared one
        # leaves a half-reset account if the second step waits; a retry finishes.
        for plan in plans:
            try:
                outcome = await self.purge.run(plan, request)
            except PurgeRefused as refused:
                # Refused after the teardown: the account can claim again.
                await self.deletion.clear_deleting(user.id)
                raise AccountDeletionRefused(str(refused)) from None
            _finished(outcome, user.id)
        if alone:
            try:
                outcome = await self.purge.purge_workspaces(alone, request)
            except PurgeRefused as refused:
                # Refused after the teardown: the account can claim again.
                await self.deletion.clear_deleting(user.id)
                raise AccountDeletionRefused(str(refused)) from None
            _finished(outcome, user.id)
        if keep_login:
            # So the person is asked about their team and the license again,
            # is shown the Free Beta dialog again, and may create the
            # organization a reset just purged.
            await session.execute(
                update(User)
                .where(User.id == user.id)
                .values(
                    # SQL NULL; a plain None would store JSON null in the JSONB column.
                    team_survey=null(),
                    team_survey_answered_at=None,
                    license_accepted_version=None,
                    license_accepted_at=None,
                    free_beta_seen_at=None,
                    organizations_created=0,
                    # The account outlives the reset: it may claim a new box.
                    hosted_deleting_at=None,
                )
            )
            await session.commit()
            return []
        if deleted_by_purge:
            return []
        return await self.deletion.delete(session, user, remaining, actor_id=user.id)

    async def _plan(
        self, user: User, workspaces: list[Workspace], *, keep_login: bool
    ) -> _ResetPlan:
        """What the reset would purge and delete. Reads only; raises
        `AccountDeletionRefused` for what can't be wiped now."""
        by_organization: dict[str, list[Workspace]] = defaultdict(list)
        for workspace in workspaces:
            if workspace.role == FORMER_MEMBER or workspace.id == TENANT_ZERO_ID:
                continue
            async with tenant_session(self.session_factory, workspace.id) as scoped:
                tenant = await scoped.get(Tenant, workspace.id)
            assert tenant is not None and tenant.organization_id is not None
            by_organization[tenant.organization_id].append(workspace)
        # One whose workspaces an interrupted reset already purged.
        for organization_id in await self.purge.organizations_of(user.id):
            by_organization.setdefault(organization_id, [])

        plans: list[PurgePlan] = []
        # Each workspace to purge alone, with who may use it as things stand.
        alone: dict[str, set[str]] = {}
        for organization_id, own in by_organization.items():
            plan = await sole_organization_plan(
                self.session_factory, self.purge, user.id, organization_id
            )
            if plan is not None and keep_login:
                plan = _keeping(plan, user.id)
            if plan is not None:
                if plan.refusals:
                    raise AccountDeletionRefused(" ".join(plan.refusals))
                plans.append(plan)
                continue
            for workspace in own:
                async with tenant_session(self.session_factory, workspace.id) as scoped:
                    reason = await self.deletion.organization_refusal(
                        scoped, user, workspace.id
                    )
                    if reason is not None:
                        raise AccountDeletionRefused(reason)
                    if not await scoped.scalar(
                        select(TenantMember.user_id).where(
                            TenantMember.tenant_id == workspace.id,
                            TenantMember.user_id != user.id,
                        )
                    ):
                        alone[workspace.id] = {user.id} | set(
                            await scoped.scalars(
                                select(OrganizationMember.user_id).where(
                                    OrganizationMember.organization_id
                                    == organization_id,
                                    OrganizationMember.role == ORGANIZATION_ADMIN_ROLE,
                                )
                            )
                        )

        purged = set(alone) | {w.id for p in plans for w in p.workspaces}
        remaining = [w for w in workspaces if w.id not in purged]
        deleted_by_purge = any(
            account.id == user.id and account.kept_because is None
            for plan in plans
            for account in plan.accounts
        )
        if not deleted_by_purge and not keep_login:
            reason = await self.deletion.refusal_besides_machines(user, remaining)
            if reason is not None:
                raise AccountDeletionRefused(reason)
        await refuse_installs_it_cannot_end(
            self.session_factory, self.purge, sorted(purged)
        )
        return _ResetPlan(
            plans=plans,
            alone=alone,
            remaining=remaining,
            deleted_by_purge=deleted_by_purge,
        )


async def sole_organization_plan(
    session_factory: async_sessionmaker[AsyncSession],
    purge: OrganizationPurge,
    user_id: str,
    organization_id: str,
) -> PurgePlan | None:
    """The purge plan for an organization nobody but `user_id` is in, or
    None when anyone else is."""
    async with organization_session(session_factory, organization_id) as scoped:
        # Checked first, so a large shared organization is never planned.
        if await scoped.scalar(
            select(OrganizationMember.user_id).where(
                OrganizationMember.organization_id == organization_id,
                OrganizationMember.user_id != user_id,
            )
        ):
            return None
    plan = await purge.plan(organization_id)
    if any(account.id != user_id for account in plan.accounts):
        return None
    return plan


async def refuse_installs_it_cannot_end(
    session_factory: async_sessionmaker[AsyncSession],
    purge: OrganizationPurge,
    tenant_ids: list[str],
) -> None:
    """Refuse a messaging install in a workspace to purge that the purge could
    not end on this server. One installed by link whose app is turned off
    here is ended without it (`end_at_platform`), so it refuses nothing."""
    platforms = purge.installers.platforms()
    for tenant_id in tenant_ids:
        async with tenant_session(session_factory, tenant_id) as scoped:
            platform = next(
                (
                    platform
                    for platform in await scoped.scalars(
                        select(MessagingInstall.platform).where(
                            MessagingInstall.tenant_id == tenant_id,
                            MessagingInstall.status == INSTALL_ACTIVE,
                            MessagingInstall.platform.not_in(platforms),
                        )
                    )
                    if not purge.installers.gone_by_link(platform)
                ),
                None,
            )
            if platform is not None:
                tenant = await scoped.get(Tenant, tenant_id)
                assert tenant is not None
                raise AccountDeletionRefused(
                    f"{tenant.name} is connected to {platform.title()}, which "
                    "this server can't disconnect. Disconnect it first."
                )


KEPT_BY_RESET = "The reset keeps the login."


#: What a reset waiting on a purge says (service sign-ins not yet revoked at
#: their vendor, most often): no ids, as `MACHINES_WAITING`.
PURGE_WAITING = (
    "Your account's sign-ins are still being revoked. Ask again shortly to finish."
)


def _keeping(plan: PurgePlan, user_id: str) -> PurgePlan:
    """`plan`, with the account `user_id` kept rather than deleted. Its cloud
    machines stay among those torn down: the next run gets a new one."""
    return replace(
        plan,
        accounts=[
            replace(account, kept_because=KEPT_BY_RESET)
            if account.id == user_id
            else account
            for account in plan.accounts
        ],
    )


def _finished(outcome: PurgeOutcome, user_id: str) -> None:
    if not outcome.finished:
        raise AccountDeletionWaiting(PURGE_WAITING, list(outcome.waiting))
    for account, error in outcome.failed_accounts:
        if account.id == user_id:
            raise RuntimeError(f"Resetting user {user_id} failed: {error}")
