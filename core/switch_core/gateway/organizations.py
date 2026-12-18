"""Organizations: creating them, their workspaces, and their members.

`GET` and `POST /organizations` need no workspace: they list the caller's
organizations and create a new one. Every other route acts on the
organization the request's workspace belongs to (`current`), which the policy
on `organization_members` derives from the bound workspace. Its workspaces
are listed to anyone in it; creating a workspace and managing members is for
its `org_admin`s. The one exception is an organization with no `org_admin`
left: the platform operator may list its members and make one of them
`org_admin`, and being there on the operator flag alone, does so on
`platform_access`, recorded as every operator write is (`gateway/auth.py`).

Changes to the organization itself are recorded in its own audit log
(`organization_audit_events`), whichever workspace they were made from, and
read back by its `org_admin`s. Someone who stops being `org_admin` here, made
a member or removed, is e-mailed about to every `org_admin` and to themselves
after the response, holding no connection (`organization_admin_notices.py`). See
`docs/design/organizations-v1.md`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from datetime import datetime
from typing import Annotated, NamedTuple

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.member_belongings import (
    Belongings,
    BelongingsDeletion,
    Deleted,
    belongings_in,
    owns_agents_refusal,
)
from switch_core.accounts.service_account import admin_refusal, removal_refusal
from switch_core.authz import ORGANIZATION_ADMIN_ROLE, Principal, administers_tenant
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.registration_bootstrap import is_bootstrap_owner
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.connections.broker import (
    ServiceBroker,
    ServiceError,
    get_service_broker,
)
from switch_core.db.audit import (
    OrganizationAuditAction,
    list_organization_audit_events,
    record_organization_audit_event,
)
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.room_store import RoomStore, readable_by
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.admin_tokens import (
    signed_in_admin_token,
    signed_in_creator_token,
    signed_in_renaming_token,
)
from switch_core.gateway.auth import (
    LINKED_ORGANIZATION_REFUSAL,
    AuthenticatedCaller,
    get_authenticated_caller,
    get_authenticated_user_id,
    get_current_user,
    in_linked_organization,
    membership_in_organization,
    open_workspaces_of,
    organization_candidates,
    organization_workspace_ids,
    organization_workspaces_bindable_by,
    organizations_bindable_by,
    rebind_if_left,
    rebind_unless_enters,
    refuse_in_linked_organization,
    second_workspace_refusal,
    session_signed_in,
    workspaces_in_organization,
    workspaces_reached_through_organization,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_agent_store,
    get_api_key_store,
    get_client_lifecycle,
    get_config,
    get_organization_admin_notices,
    get_organization_directory,
    get_organization_store,
    get_protocol,
    get_room_store,
    get_session,
    get_session_factory,
    get_system_session,
    get_user_store,
)
from switch_core.gateway.directory_errors import (
    NOTHING_CHANGED,
    LicenseFirst,
    directory_failed,
    directory_sign_in_required,
)
from switch_core.gateway.hosted_machines import hosted_settings, warm_after_sign_in
from switch_core.gateway.schemas import (
    CurrentOrganizationResponse,
    LeaveOrganizationResponse,
    LeavePreviewResponse,
    LeavingBelongings,
    LeavingHeir,
    LeavingOrganization,
    LeavingWorkspace,
    LeftDeleted,
    OrganizationAuditEventDetail,
    OrganizationCreateRequest,
    OrganizationCreateResponse,
    OrganizationInvitationCreateRequest,
    OrganizationInvitationResponse,
    OrganizationIssueDetail,
    OrganizationMemberDetail,
    OrganizationMemberListEntry,
    OrganizationMemberUpdateRequest,
    OrganizationMemberWorkspace,
    OrganizationRenameRequest,
    OrganizationRenameResponse,
    OrganizationSummary,
    OrganizationWithoutWorkspace,
    OrganizationWorkspaceResponse,
    TenantMembershipResponse,
    WorkspaceCreateRequest,
)
from switch_core.gateway.service_connections import service_refusal
from switch_core.gateway.workspace_creation import (
    create_organization_for,
    create_workspace,
    lock_workspace_allowance,
    refuse_a_workspace_name_taken,
)
from switch_core.invitation_revocation import (
    revoke_invitations_made_by,
    revoke_organization_links_made_by,
)
from switch_core.organization_access import (
    AccessRevocation,
    end_access_through_organization,
    lock_membership_for_removal,
    lock_organization_member,
    organization_heir,
    removal_heir,
    remove_membership,
    workspaces_where_they_own_agents,
)
from switch_core.organization_admin_notices import (
    AdminChange,
    AdminChangeKind,
    OrganizationAdminNotices,
    Person,
)
from switch_core.organization_directory import (
    NO_DIRECTORY_CHANGE,
    AdminToken,
    CreatorToken,
    DirectoryError,
    DirectoryInvitation,
    DirectoryNameRefused,
    DirectorySignInRequired,
    MemberChange,
    OrganizationDirectory,
)
from switch_core.organization_issues import (
    organization_wide_issues,
    workspace_issues,
)
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.telemetry.people import report_workspace_leave

router = APIRouter()

logger = logging.getLogger(__name__)


LAST_ORGANIZATION_ADMIN_REFUSAL = (
    "This is the organization's only org admin. Make someone else an org admin first."
)
# Leaving a linked organization as its last Org Admin, by Switch's rows or by
# WorkOS as it stands.
LAST_ORGANIZATION_ADMIN_LEAVING = (
    "You're the only Org Admin of this organization. Make someone else an Org "
    "Admin first."
)
# A failure at the directory after what the person confirmed for deletion
# was deleted.
_DELETED_STAYS_DELETED = (
    "The agents, devices and Switch Cloud boxes already deleted stay deleted; "
    "nothing else was changed."
)


def _member_detail(
    user: User,
    member: OrganizationMember,
    warning: str | None,
    *,
    access: OrganizationAccess | None,
    accepts_promotion: bool,
    admin_count: int,
    workspace_ids: Collection[str],
) -> OrganizationMemberDetail:
    """`member`, with what the caller, who passes the role-change gate as
    `access` says (None: they don't), may do with them: their own row
    included, so an `org_admin` steps down or leaves while another remains.
    `admin_count` is the organization's `org_admin`s, read without a lock:
    the last one is answered as the routes would answer now, and the routes
    check again, locked, when asked. `workspace_ids` are the organization's
    workspaces they are in, which removing them leaves too."""
    change = access is not None
    # Removing takes the organization's own admin; the operator restoring
    # one is let through to change roles only.
    remove = access is not None and not access.platform_access
    last_admin = member.role == ORGANIZATION_ADMIN_ROLE and admin_count <= 1
    change_refusal = LAST_ORGANIZATION_ADMIN_REFUSAL if change and last_admin else None
    remove_refusal = None
    if remove:
        remove_refusal = (
            LAST_ORGANIZATION_ADMIN_REFUSAL
            if last_admin
            else _removal_refusal(user, workspace_ids)
        )
    return OrganizationMemberDetail(
        user_id=user.id,
        name=user.name,
        email=user.email,
        role=member.role,
        created_at=str(member.created_at),
        warning=warning,
        service_account=is_bootstrap_owner(user),
        can_change_role=change and change_refusal is None,
        change_role_blocked_reason=change_refusal,
        can_grant_org_admin=change
        and accepts_promotion
        and admin_refusal(user) is None,
        can_remove=remove and remove_refusal is None,
        remove_blocked_reason=remove_refusal,
    )


def _accepts_promotion(
    organization_directory: OrganizationDirectory, organization: Organization
) -> bool:
    """Whether someone may be made `org_admin` from Switch at all: not in an
    organization whose members come from a directory Switch cannot change,
    where that is done in the directory (`OrganizationDirectory.prepare_change`).
    Whether the directory takes a given person is asked when it is done."""
    return not organization_directory.keeps_members_of(
        organization
    ) or organization_directory.sends_changes_for(organization)


async def _current_organization_id(session: AsyncSession) -> str:
    """The bound workspace's organization id; 404 when it belongs to none."""
    tenant = await session.get(Tenant, require_tenant_id())
    if tenant is None or tenant.organization_id is None:
        raise HTTPException(
            status_code=404, detail="This workspace belongs to no organization"
        )
    return tenant.organization_id


class OrganizationAccess(NamedTuple):
    organization_id: str
    # Let through on the operator flag alone, to restore an `org_admin`,
    # rather than as one: what the organization's audit log marks as
    # `platform_access`.
    platform_access: bool


async def organization_access(
    session: AsyncSession,
    user_store: UserStore,
    organization_store: OrganizationStore,
    user: User,
    *,
    operator_restores: bool,
) -> OrganizationAccess | None:
    """How `user` gets into the bound workspace's organization as its admin,
    or None when they don't; 404 when the workspace belongs to no
    organization.

    With `operator_restores`, the platform operator gets in too while the
    organization has no `org_admin`, so that someone can be made one. That is
    the organization's own decision, not the workspace's: an operator who
    administers the bound workspace by role still has no role here.
    """
    organization_id = await _current_organization_id(session)
    if (
        await user_store.organization_role(session, require_tenant_id(), user.id)
        == ORGANIZATION_ADMIN_ROLE
    ):
        return OrganizationAccess(organization_id, platform_access=False)
    if (
        operator_restores
        and user.role == "admin"
        and await organization_store.count_admins(session, organization_id) == 0
    ):
        return OrganizationAccess(organization_id, platform_access=True)
    return None


async def require_organization_admin(
    session: AsyncSession,
    user_store: UserStore,
    organization_store: OrganizationStore,
    user: User,
    *,
    operator_restores: bool,
) -> OrganizationAccess:
    """`organization_access`, refused with 403 when there is none."""
    access = await organization_access(
        session,
        user_store,
        organization_store,
        user,
        operator_restores=operator_restores,
    )
    if access is None:
        raise HTTPException(
            status_code=403, detail="Only an organization admin may do this"
        )
    return access


@router.get("/organizations")
async def list_organizations(
    user_id: Annotated[str, Depends(get_authenticated_user_id)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> list[OrganizationSummary]:
    """The organizations of the workspaces the caller may enter, and their
    role in each. Like `GET /tenants`, it needs no workspace selected.
    An organization the caller belongs to without being in any of its
    workspaces is left out (`gateway/auth.organizations_bindable_by`).
    """
    return await organizations_bindable_by(session_factory, user_store, user_id)


@router.get("/organizations/without-workspace")
async def list_organizations_without_workspace(
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
) -> list[OrganizationWithoutWorkspace]:
    """The organizations the caller is still a member of, though in none of
    its workspaces, as removing someone from their last one leaves them:
    those they may leave (`leave_organization`). Like `GET /organizations`,
    it needs no workspace selected.

    Read from the organizations they were last taken out of a workspace of
    (`UserStore.organizations_left`) and the one their last workspace belongs
    to, each checked as it stands.
    """
    found = []
    for organization_id in await _organizations_maybe_left(
        session_factory, user_store, caller.id
    ):
        refusal, organization = await _leaving_refusal(
            session_factory, organization_directory, caller.id, organization_id
        )
        if refusal is None and organization is not None:
            found.append(
                OrganizationWithoutWorkspace(id=organization.id, name=organization.name)
            )
    return sorted(found, key=lambda o: (o.name.casefold(), o.id))


@router.get("/organizations/{organization_id}/leave")
async def preview_leaving_organization(
    organization_id: str,
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> LeavePreviewResponse:
    """What leaving the organization would do now, as `leave_organization`
    would do it, changing nothing, for a client to show before the person
    confirms. Like it, needs no workspace selected.

    For a linked organization: the workspaces they would leave, those they
    reach only as its `org_admin` included, each with who would receive what
    they own there (`organization_access.removal_heir`, then
    `organization_heir`), or None where it would stay theirs; what they own
    there, the agents, devices and cloud boxes that leaving with
    `delete_owned` deletes included; and `refusal`, what the leave would be
    refused with now, or None. Owning agents is no refusal here: the agents
    are listed, for the person to confirm their deletion. For any other
    organization they leave nothing else, and `refusal` is
    `_leaving_refusal`'s. 404 when they aren't its member, as when it doesn't
    exist; 409 or 503 when WorkOS can't be read for its Org Admins."""
    member, organization = await _membership_of(
        session_factory, organization_id, caller.id
    )
    named = LeavingOrganization(id=organization.id, name=organization.name)
    if not organization_directory.keeps_members_of(organization):
        refusal, _ = await _leaving_refusal(
            session_factory, organization_directory, caller.id, organization_id
        )
        return LeavePreviewResponse(
            organization=named,
            linked=False,
            workspaces=[],
            belongings=LeavingBelongings(
                agents=[],
                machines=0,
                cloud_boxes=0,
                service_connections=0,
                handed_over={},
                rooms_kept=0,
            ),
            refusal=refusal,
        )
    workspaces = await _workspaces_left(
        session_factory, caller.id, organization_id, member.role
    )
    async with organization_session(session_factory, organization_id) as session:
        subject = await _directory_subject(
            session, user_store, organization_directory, caller.id
        )
        heir = await organization_heir(session, organization_id, caller.id, lock=False)
        refusal = await _linked_leaving_refusal(
            session,
            session_factory,
            user_store,
            organization_store,
            organization_directory,
            organization,
            member,
            subject,
            workspaces,
        )
    left = [
        LeavingWorkspace(
            id=tenant.id,
            name=tenant.name,
            handed_over_to=await _heir_in(
                session_factory, user_store, tenant.id, caller.id, heir
            ),
        )
        for tenant in workspaces
    ]
    owned = await belongings_in(
        session_factory,
        agent_store,
        broker,
        caller.id,
        [tenant.id for tenant in workspaces],
    )
    return LeavePreviewResponse(
        organization=named,
        linked=True,
        workspaces=left,
        belongings=LeavingBelongings(
            agents=owned.agents,
            machines=owned.machines,
            cloud_boxes=owned.cloud_boxes,
            service_connections=owned.service_connections,
            handed_over=owned.handed_over,
            rooms_kept=owned.rooms_kept,
        ),
        refusal=refusal,
    )


@router.post("/organizations/{organization_id}/leave", response_model=None)
async def leave_organization(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    organization_id: str,
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    delete_owned: Annotated[bool, Query()] = False,
) -> LeaveOrganizationResponse | JSONResponse:
    """Leave an organization, which nobody else is asked about. Needs no
    workspace selected. 404 when they aren't its member, as when it doesn't
    exist. Recorded in the organization's audit log. `preview_leaving_organization`
    says beforehand what this would do.

    A linked organization (its members kept in WorkOS) is left whatever the
    person's role, from every one of its workspaces at once
    (`_leave_linked_organization`): their WorkOS membership is deleted with
    the server's own key, which takes them out of every product that shares
    it, then they are taken out here as an admin's removal takes them, and
    the session moves to a workspace of another organization, or to none.
    Refused, 409 with nothing changed, for its last Org Admin, by Switch's
    rows or by WorkOS as it stands, and for the last admin of a workspace
    others are still in. While they own agents in its workspaces, refused
    listing what they own (`member_belongings.owns_agents_refusal`) unless
    `delete_owned`, when their agents, devices and cloud boxes there are
    deleted first. WorkOS refusing or out of reach changes nothing more
    (409 or 503); Switch failing once WorkOS has removed them is said
    (`_removed_there_only`), and the mirror finishes it.

    Any other organization is left only from none of its workspaces: they
    hold nothing in it to take away. Refused, 409, while they are in any of
    its workspaces (removing them from one is an admin's), and for its
    `org_admin`, who leaves from its Users page while another remains.
    """
    _, organization = await _membership_of(session_factory, organization_id, caller.id)
    if organization_directory.keeps_members_of(organization):
        return await _leave_linked_organization(
            request,
            response,
            background,
            session_factory,
            user_store,
            organization_store,
            organization_directory,
            agent_store,
            api_key_store,
            broker,
            protocol,
            notices,
            config,
            organization_id=organization_id,
            user_id=caller.id,
            delete_owned=delete_owned,
            tenant_claim=caller.tenant_claim,
        )
    refusal, organization_or_none = await _leaving_refusal(
        session_factory, organization_directory, caller.id, organization_id
    )
    if organization_or_none is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)
    async with organization_session(session_factory, organization_id) as session:
        removed = await session.execute(
            delete(OrganizationMember)
            .where(
                OrganizationMember.organization_id == organization_id,
                OrganizationMember.user_id == caller.id,
                OrganizationMember.role != ORGANIZATION_ADMIN_ROLE,
            )
            .returning(OrganizationMember.user_id)
        )
        if removed.first() is None:
            raise HTTPException(
                status_code=409,
                detail="Your place in this organization changed meanwhile. Try again.",
            )
        await record_organization_audit_event(
            session,
            organization_id=organization_id,
            actor_user_id=caller.id,
            action=OrganizationAuditAction.MEMBER_LEFT,
            target_type="user",
            target_id=caller.id,
            details=None,
        )
        user = await user_store.get(session, caller.id)
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        await user_store.forget_organization_left(session, user, organization_id)
        await session.commit()
    return LeaveOrganizationResponse(ok=True, warning=None, deleted=None)


async def _membership_of(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: str,
    user_id: str,
) -> tuple[OrganizationMember, Organization]:
    """`user_id`'s membership of `organization_id`, and the organization;
    404 when they aren't its member, as when it doesn't exist."""
    async with organization_session(session_factory, organization_id) as session:
        member = await session.get(OrganizationMember, (organization_id, user_id))
        organization = await session.get(Organization, organization_id)
    if member is None or organization is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    return member, organization


async def _workspaces_left(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    organization_id: str,
    role: str,
) -> list[Tenant]:
    """The workspaces of `organization_id` that leaving it takes `user_id`
    out of, read for them rather than as an admin reaches them: those they
    hold a membership in, and for its `org_admin` those they stand in only as
    one, in name order."""
    workspaces = await workspaces_in_organization(
        session_factory, user_id, organization_id
    )
    if role == ORGANIZATION_ADMIN_ROLE:
        workspaces += await workspaces_reached_through_organization(
            session_factory, user_id, organization_id
        )
    return sorted(workspaces, key=lambda tenant: (tenant.name.casefold(), tenant.id))


async def _linked_leaving_refusal(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    organization: Organization,
    member: OrganizationMember,
    subject: str | None,
    workspaces: list[Tenant],
) -> str | None:
    """Why `member` may not leave linked `organization` now, or None when
    they may, read without a lock: leaving checks again, locked.

    Its last Org Admin may not, by Switch's rows or by the directory as it
    stands (`OrganizationDirectory.other_admins`): leaving goes around the
    members service, which keeps that rule, and Switch's rows can lag
    WorkOS. Nor may the last admin of one of `workspaces` that others are
    still in. 409 or 503 when the directory can't be read."""
    if member.role == ORGANIZATION_ADMIN_ROLE:
        if await organization_store.count_admins(session, organization.id) <= 1:
            return LAST_ORGANIZATION_ADMIN_LEAVING
        try:
            others = await organization_directory.other_admins(organization, subject)
        except DirectoryError as error:
            raise directory_failed(error, NOTHING_CHANGED) from None
        if others == 0:
            return LAST_ORGANIZATION_ADMIN_LEAVING
    for tenant in workspaces:
        async with tenant_session(session_factory, tenant.id) as bound:
            if (
                await user_store.tenant_role(bound, tenant.id, member.user_id)
                != "admin"
            ):
                continue
            if await user_store.count_admins(bound) > 1:
                continue
            others_here = await bound.scalar(
                select(func.count())
                .select_from(TenantMember)
                .where(
                    TenantMember.tenant_id == tenant.id,
                    TenantMember.user_id != member.user_id,
                )
            )
        if others_here:
            return (
                f"You're the only admin of the workspace {tenant.name}, and "
                "others are still in it. Make someone else its admin first."
            )
    return None


async def _heir_in(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    tenant_id: str,
    user_id: str,
    fallback: str | None,
) -> LeavingHeir | None:
    """Who would receive what `user_id` owns in `tenant_id` if they left now:
    `removal_heir`, or `fallback`, the organization's heir, where it finds
    nobody, as leaving hands it over."""
    async with tenant_session(session_factory, tenant_id) as session:
        heir_id = (
            await removal_heir(session, tenant_id, user_id, user_id, lock=False)
            or fallback
        )
        if heir_id is None:
            return None
        heir = await user_store.get(session, heir_id)
    if heir is None:
        raise RuntimeError(f"The heir {heir_id} of someone leaving has no user")
    return LeavingHeir(id=heir.id, name=heir.name, email=heir.email)


async def _leave_linked_organization(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    agent_store: AgentStore,
    api_key_store: ApiKeyStore,
    broker: ServiceBroker,
    protocol: AgentCore,
    notices: OrganizationAdminNotices,
    config: SwitchConfig,
    *,
    organization_id: str,
    user_id: str,
    delete_owned: bool,
    tenant_claim: str | None,
) -> LeaveOrganizationResponse | JSONResponse:
    """`user_id` leaving linked `organization_id` at their own request, from
    `leave_organization` or their own row on its Users page
    (`remove_organization_member`): refused as `_linked_leaving_refusal`
    says, then taken out as `_remove_linked_member` does it, the directory
    asked to let them go with the server's own key
    (`OrganizationDirectory.leave`). An `org_admin` leaving is e-mailed to
    the organization's admins and to them after the response, and the
    session, which selects `tenant_claim`, moves off it
    (`rebind_unless_enters`)."""
    member, organization = await _membership_of(
        session_factory, organization_id, user_id
    )
    workspaces = await _workspaces_left(
        session_factory, user_id, organization_id, member.role
    )
    revocation = AccessRevocation(
        agent_store=agent_store,
        api_key_store=api_key_store,
        broker=broker,
        protocol=protocol,
        sign_in_flows=request.app.state.sign_in_flows,
    )
    async with organization_session(session_factory, organization_id) as session:
        subject = await _directory_subject(
            session, user_store, organization_directory, user_id
        )
        refusal = await _linked_leaving_refusal(
            session,
            session_factory,
            user_store,
            organization_store,
            organization_directory,
            organization,
            member,
            subject,
            workspaces,
        )
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
        # Let go of the reads above: the removal's locks start afresh.
        await session.commit()

        async def leaving_the_directory() -> DirectoryStep:
            async def leave(organization: Organization) -> None:
                await organization_directory.leave(organization, subject)

            return leave

        removed = await _remove_linked_member(
            request,
            session,
            session_factory,
            user_store,
            organization_store,
            agent_store,
            broker,
            protocol,
            revocation,
            organization,
            member,
            actor_id=user_id,
            delete_owned=delete_owned,
            tenant_ids=[tenant.id for tenant in workspaces],
            owns_agents=_leaving_owns_agents,
            directory_step=leaving_the_directory,
            last_admin=LAST_ORGANIZATION_ADMIN_LEAVING,
            action=OrganizationAuditAction.MEMBER_LEFT,
            details={},
        )
        if isinstance(removed, JSONResponse):
            return removed
        await user_store.forget_organization_left(
            session, removed.user, organization_id
        )
        await session.commit()
    person = Person(removed.user.id, removed.user.name, removed.user.email)
    if removed.was_admin:
        background.add_task(
            notices.send,
            AdminChange(
                organization_id=organization_id,
                kind=AdminChangeKind.LEFT,
                target=person,
                actor=person,
                reason=None,
            ),
        )
    await rebind_unless_enters(
        request,
        response,
        session_factory,
        user_store,
        removed.user,
        config,
        tenant_claim,
    )
    return LeaveOrganizationResponse(
        ok=True,
        warning=removed.warning,
        deleted=None
        if removed.deleted is None
        else LeftDeleted(
            agents=removed.deleted.agents,
            machines=removed.deleted.machines,
            cloud_boxes=removed.deleted.cloud_boxes,
        ),
    )


async def _organizations_maybe_left(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> list[str]:
    """The organizations `user_id` may be left in with no workspace: those
    `UserStore.organizations_left` notes, and the one their last workspace
    belongs to, which covers a removal from before the note was kept."""
    async with session_factory() as session:
        user = await user_store.get(session, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    candidates = set(user_store.organizations_left(user))
    last_tenant = user_store.last_tenant_id(user)
    if last_tenant is not None:
        async with tenant_session(session_factory, last_tenant) as session:
            tenant = await session.get(Tenant, last_tenant)
        if tenant is not None and tenant.organization_id is not None:
            candidates.add(tenant.organization_id)
    return sorted(candidates)


async def _leaving_refusal(
    session_factory: async_sessionmaker[AsyncSession],
    organization_directory: OrganizationDirectory,
    user_id: str,
    organization_id: str,
) -> tuple[str | None, Organization | None]:
    """Why `user_id` may not leave `organization_id` on their own, or None
    when they may; and the organization, None when they aren't its member."""
    async with organization_session(session_factory, organization_id) as session:
        member = await session.get(OrganizationMember, (organization_id, user_id))
        organization = await session.get(Organization, organization_id)
    if member is None or organization is None:
        return None, None
    if organization_directory.keeps_members_of(
        organization
    ) or organization_directory.sends_changes_for(organization):
        return (
            "Your place in this organization is kept in its directory. Ask its "
            "admins to remove you there."
        ), organization
    if member.role == ORGANIZATION_ADMIN_ROLE:
        return (
            "You're an org admin of this organization. Leave it from its Users "
            "page, while another org admin remains."
        ), organization
    workspaces = await workspaces_in_organization(
        session_factory, user_id, organization_id
    )
    if workspaces:
        names = ", ".join(sorted(tenant.name for tenant in workspaces))
        return (
            f"You're still in its workspaces: {names}. Ask an admin to remove you."
        ), organization
    return None, organization


@router.post(
    "/organizations", status_code=201, response_model=OrganizationCreateResponse
)
async def create_organization(
    req: OrganizationCreateRequest,
    request: Request,
    response: Response,
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    creator_token: Annotated[CreatorToken, Depends(signed_in_creator_token)],
    background: BackgroundTasks,
    hosted: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
) -> OrganizationCreateResponse | JSONResponse:
    """Create an organization with its first workspace. The caller becomes the
    organization's `org_admin` and the workspace's `admin`, and their session
    switches into the workspace. Where the organization is created in the
    account every Switch product shares, the caller takes the role it gives
    them, and the workspace has no admin rows (`create_recorded_organization`);
    someone already in an organization there is refused with 409.

    Anyone signed in may, as `workspace_creation_refusal` decides: sign-up
    mode, and a per-person cap on workspaces created, with the platform
    operator exempt. Someone who has created an organization already is
    refused with 409 under `one_organization_one_workspace`. Authenticated with `get_authenticated_caller`, because
    the caller who most needs this, someone who has just signed up, has no
    workspace for `get_current_user` to bind.

    A caller who has accepted the license has their Switch Cloud
    machine started in the new workspace, so it warms while they get started:
    the dashboard asks for the license before the organization, when there is
    no workspace yet to start it in.
    """
    try:
        created = await create_organization_for(
            response,
            caller,
            session,
            session_factory,
            user_store,
            organization_store,
            organization_directory,
            client_lifecycle,
            config,
            creator_token,
            name=req.name,
            workspace_name=req.workspace_name or req.name,
            signed_in=session_signed_in(request),
        )
    except LicenseFirst as refusal:
        return refusal.response()
    user = await user_store.get(session, caller.id)
    if user is not None and user.license_accepted_version is not None:
        background.add_task(
            warm_after_sign_in,
            session_factory,
            user.id,
            created.workspace.id,
            config,
            hosted,
        )
    return created


@router.get("/organizations/current")
async def current_organization(
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    user: Annotated[User, Depends(get_current_user)],
) -> CurrentOrganizationResponse:
    """The organization the bound workspace belongs to, and the caller's role
    in it. Unlike `GET /organizations`, it answers for anyone bound to the
    workspace, the platform operator included."""
    organization_id = await _current_organization_id(session)
    organization = await session.get(Organization, organization_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    role = await user_store.organization_role(session, require_tenant_id(), user.id)
    return CurrentOrganizationResponse(
        id=organization.id,
        slug=organization.slug,
        name=organization.name,
        role=role,
        members_from_directory=organization_directory.keeps_members_of(organization),
        directory_takes_changes=organization_directory.sends_changes_for(organization),
        administers=role == ORGANIZATION_ADMIN_ROLE,
        can_manage_members=await organization_access(
            session, user_store, organization_store, user, operator_restores=True
        )
        is not None,
    )


@router.patch("/organizations/current")
async def rename_current_organization(
    req: OrganizationRenameRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    admin_token: Annotated[AdminToken, Depends(signed_in_renaming_token)],
    user: Annotated[User, Depends(get_current_user)],
) -> OrganizationRenameResponse:
    """Rename the organization and record the rename in its audit log.

    Only its `org_admin`s may rename it. The operator who restores an admin
    may not. The slug does not change. For a linked organization, the
    directory renames it first, and Switch stores the name the directory
    returns. If the directory refuses the name, the route returns 422 with
    the directory's message. Sending the current name changes nothing.
    """
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization = await _organization(session, access.organization_id)
    if req.name == organization.name:
        return OrganizationRenameResponse(id=organization.id, name=organization.name)
    # Let go of the request's connection while the directory is asked.
    await session.commit()
    try:
        name = await organization_directory.rename_organization(
            organization, req.name, admin_token
        )
    except DirectoryNameRefused as error:
        raise HTTPException(status_code=422, detail=error.message) from None
    except DirectorySignInRequired as error:
        raise _sign_in_required(
            error, organization, NOTHING_CHANGED, access_ended=False
        ) from None
    except DirectoryError as error:
        raise directory_failed(error, NOTHING_CHANGED) from None
    # Lock so concurrent renames each record the right previous name.
    locked = await session.get(
        Organization,
        access.organization_id,
        with_for_update={"key_share": True},
        populate_existing=True,
    )
    if locked is None:
        raise RuntimeError(f"Organization {access.organization_id} is not visible here")
    if name != locked.name:
        await record_organization_audit_event(
            session,
            organization_id=locked.id,
            actor_user_id=user.id,
            action=OrganizationAuditAction.ORGANIZATION_RENAMED,
            target_type="organization",
            target_id=locked.id,
            details={
                "name": name,
                "previous_name": locked.name,
                **made_from(access),
            },
        )
        locked.name = name
        await session.commit()
        logger.info("User %s renamed organization %s", user.id, locked.id)
    return OrganizationRenameResponse(id=locked.id, name=name)


@router.get("/organizations/current/workspaces")
async def list_organization_workspaces(
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    user: Annotated[User, Depends(get_current_user)],
) -> list[OrganizationWorkspaceResponse]:
    """The organization's workspaces the caller may enter, and their role in
    each: every one for an `org_admin`, their own for a member, and every one
    for the platform operator, who may enter any. Each with what the
    Workspaces page shows of it: when it was made, its counts, and its admins
    by membership. A workspace's agents and rooms are counted as the caller's
    own lists there would hold them: its agents, all of them where they
    administer it, else their own; and the rooms they may read, which
    administering it does not widen."""
    organization_id = await _current_organization_id(session)
    current_id = require_tenant_id()
    administers = (
        await organization_access(
            session, user_store, organization_store, user, operator_restores=False
        )
        is not None
    )
    is_operator = user.role == "admin"
    linked = await in_linked_organization(
        session, organization_directory, organization_id
    )
    # Let go of the request's connection while each workspace is read on a
    # session of its own: everything shown of it, on the one session.
    await session.commit()
    restores = administers and not (
        linked and await open_workspaces_of(session_factory, organization_id)
    )
    described: list[OrganizationWorkspaceResponse] = []
    for tenant_id in await organization_candidates(
        session_factory, user.id, organization_id, is_operator=is_operator
    ):
        async with tenant_session(session_factory, tenant_id) as bound:
            workspace = await membership_in_organization(
                bound,
                user_store,
                tenant_id,
                user.id,
                organization_id,
                is_operator=is_operator,
            )
            if workspace is None:
                continue
            tenant = await bound.get(Tenant, tenant_id)
            assert tenant is not None  # `membership_in_organization` read it.
            administers_it = administers_tenant(
                is_operator=is_operator,
                tenant_role=workspace.role,
                organization_role=workspace.organization_role,
            )
            if not administers:
                blocked: str | None = _ARCHIVE_ADMINS_ONLY
            elif linked:
                blocked = LINKED_ORGANIZATION_REFUSAL
            else:
                blocked = archive_blocked_reason(tenant.id, current_id)
            described.append(
                OrganizationWorkspaceResponse(
                    **workspace.model_dump(),
                    created_at=str(tenant.created_at),
                    users=await user_store.count_people(bound, tenant),
                    agents=(
                        await agent_store.count(bound)
                        if administers_it
                        else await agent_store.count_owned_by(bound, user.id)
                    ),
                    rooms=await room_store.count(
                        bound,
                        readable_by(
                            Principal(
                                user.id,
                                is_admin=administers_it,
                                is_operator=is_operator,
                            )
                        ),
                    ),
                    admins=await user_store.admin_names(bound, tenant),
                    can_archive=tenant.archived_at is None and blocked is None,
                    archive_blocked_reason=(
                        blocked if tenant.archived_at is None else None
                    ),
                    can_restore=tenant.archived_at is not None and restores,
                )
            )
    return described


# Why a workspace can't be archived, as the Workspaces page shows it.
_ARCHIVE_ADMINS_ONLY = "Only an organization admin can archive a workspace."
_ARCHIVE_CURRENT = "You're working in this workspace. Switch to another one first."
_ARCHIVE_DEFAULT = (
    "Everyone who signs up joins this workspace, so it can't be archived."
)


def archive_blocked_reason(workspace_id: str, current_id: str) -> str | None:
    """Why an organization admin may not archive `workspace_id` from
    `current_id`, the workspace their request is bound to, or None when they
    may."""
    if workspace_id == current_id:
        return _ARCHIVE_CURRENT
    if workspace_id == TENANT_ZERO_ID:
        return _ARCHIVE_DEFAULT
    return None


@router.post("/organizations/current/workspaces", status_code=201)
async def create_organization_workspace(
    req: WorkspaceCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    user: Annotated[User, Depends(get_current_user)],
) -> TenantMembershipResponse:
    """Add a workspace to the organization. `org_admin` only; the creator
    becomes its `admin`. The session stays where it is: an `org_admin` adds
    workspaces for others as often as for themselves.

    Refused with 409 in a linked organization, to the operator too. Also
    refused with 409 under `one_organization_one_workspace`, since the
    organization has its workspace already. Otherwise counts against the
    creator's allowance as every workspace does, and is refused where the
    deployment allows none, but not by `invite_only` sign-up, which governs
    who comes onto the server rather than what an organization adds. The
    platform operator is exempt from the cap and the allowance.
    """
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization_id = access.organization_id
    await refuse_in_linked_organization(
        session, organization_directory, organization_id
    )
    if refusal := second_workspace_refusal(config, is_operator=user.role == "admin"):
        raise HTTPException(status_code=409, detail=refusal)
    await refuse_a_workspace_name_taken(
        session, session_factory, organization_id, req.name, renaming=None
    )
    allowance = (
        None
        if user.role == "admin"
        else await lock_workspace_allowance(
            session, user.id, config, new_organization=False
        )
    )
    if allowance is None:
        # Not held across provisioning, which opens a session per tenant.
        await session.commit()
    tenant = await create_workspace(
        session_factory,
        user_store,
        client_lifecycle,
        organization_id,
        user.id,
        req.name,
    )
    if allowance is not None:
        allowance.workspaces_created += 1
        await session.commit()
    return TenantMembershipResponse(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        role="admin",
        organization_role=ORGANIZATION_ADMIN_ROLE,
        organization_id=organization_id,
        archived_at=None,
    )


def made_from(access: OrganizationAccess) -> dict[str, object]:
    """Where an organization change was made: the workspace the request was
    bound to, and whether the platform operator made it on the operator flag
    alone."""
    details: dict[str, object] = {"workspace_id": require_tenant_id()}
    if access.platform_access:
        details["platform_access"] = True
    return details


@router.get("/organizations/current/audit-events")
async def list_organization_audit_log(
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    user: Annotated[User, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[datetime | None, Query()] = None,
) -> list[OrganizationAuditEventDetail]:
    """The organization's audit log, newest first. `org_admin` only.

    Page back by passing the oldest `occurred_at` returned as `before`. The
    actor, and a target that is a person, come with their names, read from
    `users`, which outlives membership.
    """
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization_id = access.organization_id
    events = await list_organization_audit_events(
        session, organization_id=organization_id, limit=limit, before=before
    )
    names = await user_store.names_by_id(
        session,
        {event.actor_user_id for event in events if event.actor_user_id}
        | {
            event.target_id
            for event in events
            if event.target_type == "user" and event.target_id
        },
    )
    return [
        OrganizationAuditEventDetail(
            id=event.id,
            occurred_at=event.occurred_at.isoformat(),
            actor_user_id=event.actor_user_id,
            actor_name=names.get(event.actor_user_id) if event.actor_user_id else None,
            action=event.action,
            target_type=event.target_type,
            target_id=event.target_id,
            target_name=(
                names.get(event.target_id)
                if event.target_type == "user" and event.target_id
                else None
            ),
            details=event.details,
        )
        for event in events
    ]


@router.get("/organizations/current/issues")
async def list_organization_issues(
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    user: Annotated[User, Depends(get_current_user)],
) -> list[OrganizationIssueDetail]:
    """What in the organization needs an admin's attention now
    (`organization_issues.py`), read from how things stand rather than from
    the audit log, so an issue is gone once fixed. `org_admin` only, and the
    platform operator while the organization has none."""
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=True
    )
    issues, admins = await organization_wide_issues(session, access.organization_id)
    linked = await in_linked_organization(
        session, organization_directory, access.organization_id
    )
    # Let go of the request's connection while each workspace is read on a
    # session of its own.
    await session.commit()
    issues += await workspace_issues(
        session_factory,
        user_store,
        organization_id=access.organization_id,
        admins=admins,
        candidates=await organization_candidates(
            session_factory,
            user.id,
            access.organization_id,
            is_operator=access.platform_access,
        ),
        linked=linked,
    )
    return [
        OrganizationIssueDetail(
            kind=issue.kind,
            workspace_id=issue.workspace_id,
            workspace_name=issue.workspace_name,
            agents=issue.agents,
        )
        for issue in issues
    ]


@router.get("/organizations/current/members")
async def list_organization_members(
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    user: Annotated[User, Depends(get_current_user)],
) -> list[OrganizationMemberListEntry]:
    """Every member of the organization, their role in it and the workspaces
    of it they hold a membership in. `org_admin` only: the list spans every
    workspace of the organization, not only this one."""
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=True
    )
    organization_id = access.organization_id
    organization = await _organization(session, organization_id)
    accepts_promotion = _accepts_promotion(organization_directory, organization)
    members = await organization_store.list_members(session, organization_id)
    admin_count = sum(
        1 for _, member in members if member.role == ORGANIZATION_ADMIN_ROLE
    )
    # Let go of the request's connection while each workspace is read on a
    # session of its own.
    await session.commit()
    held = await _memberships_in_organization(
        session_factory, user_store, user, organization_id
    )
    return [
        OrganizationMemberListEntry(
            **_member_detail(
                member_user,
                member,
                None,
                access=access,
                accepts_promotion=accepts_promotion,
                admin_count=admin_count,
                workspace_ids=[w.id for w in held.get(member_user.id, [])],
            ).model_dump(),
            workspaces=held.get(member_user.id, []),
        )
        for member_user, member in members
    ]


async def _memberships_in_organization(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user: User,
    organization_id: str,
) -> dict[str, list[OrganizationMemberWorkspace]]:
    """Each person's memberships in the organization's workspaces, by user id,
    the workspaces in name order, and why they can't be removed from one
    (`service_account.removal_refusal`): every workspace of it the caller
    reaches, which for its `org_admin` and the operator is every one."""
    held: dict[str, list[OrganizationMemberWorkspace]] = {}
    workspaces = await organization_workspaces_bindable_by(
        session_factory,
        user_store,
        user.id,
        organization_id,
        is_operator=user.role == "admin",
    )
    for workspace in sorted(workspaces, key=lambda w: (w.name.casefold(), w.id)):
        async with tenant_session(session_factory, workspace.id) as bound:
            rows = (
                await bound.execute(
                    select(TenantMember.role, User)
                    .join(User, User.id == TenantMember.user_id)
                    .where(TenantMember.tenant_id == workspace.id)
                )
            ).all()
        for role, person in rows:
            held.setdefault(person.id, []).append(
                OrganizationMemberWorkspace(
                    id=workspace.id,
                    name=workspace.name,
                    role=role,
                    archived=workspace.archived_at is not None,
                    remove_blocked_reason=removal_refusal(person, workspace.id),
                )
            )
    return held


# Why a change the directory did not make still took something away.
_ACCESS_ALREADY_ENDED = (
    "They're still in the organization, but their access to workspaces as an "
    "organization admin has already ended."
)


def _removed_there_only(error: ServiceError) -> JSONResponse:
    """The refusal when a linked organization has removed someone and Switch
    then could not finish taking them out of its workspaces: the mirror
    finishes it, when WorkOS tells it or at the daily check."""
    logger.warning(
        "Removed from a linked organization in its directory, but not yet "
        "from its workspaces here: %s",
        error.message,
    )
    return JSONResponse(
        status_code=error.status_code,
        content={
            "detail": f"{error.message} They've been removed from the "
            "organization in its account, and Switch finishes taking them out "
            "of its workspaces shortly.",
            "code": error.code,
            "retryable": False,
        },
    )


async def _ask_directory(
    change: Callable[..., Awaitable[None]],
    organization: Organization,
    *args: str,
    member_change: MemberChange,
    already_taken: str | None,
) -> None:
    """Ask the directory to make `change` to a member of `organization`, with
    `args` and `member_change`: after every check that can refuse, under the
    lock on the organization's admins, and before the write and its commit
    (`organization_directory.py`). `already_taken` says what was removed
    before asking."""
    outcome = already_taken or NOTHING_CHANGED
    try:
        await change(organization, *args, member_change)
    except DirectorySignInRequired as error:
        raise _sign_in_required(
            error, organization, outcome, already_taken is not None
        ) from None
    except DirectoryError as error:
        raise directory_failed(error, outcome) from None


def _sign_in_required(
    error: DirectorySignInRequired,
    organization: Organization,
    outcome: str,
    access_ended: bool,
) -> HTTPException:
    return directory_sign_in_required(
        error,
        workos_organization_id=organization.workos_organization_id,
        outcome=outcome,
        access_ended=access_ended,
    )


# Why an operator restoring an `org_admin` can't make the change in WorkOS.
_OPERATOR_CANNOT_SIGN_IN = (
    "This organization's admins are kept in its account settings, and an "
    "operator can't change them there. Have someone made org_admin in the "
    "organization's account settings; Switch follows once it reads them "
    "again. Nothing was changed."
)


async def _directory_subject(
    session: AsyncSession,
    user_store: UserStore,
    organization_directory: OrganizationDirectory,
    user_id: str,
) -> str | None:
    """The directory's id for `user_id`: their subject under its
    `identity_issuer`, or None where it has none or they have no identity
    there. What a change to someone's membership names them by."""
    if organization_directory.identity_issuer is None:
        return None
    return await user_store.oidc_subject(
        session, user_id, organization_directory.identity_issuer
    )


async def _member_change(
    session: AsyncSession,
    user_store: UserStore,
    organization_directory: OrganizationDirectory,
    admin_token: AdminToken,
    access: OrganizationAccess,
    organization: Organization,
    user_id: str,
    role: str | None,
) -> MemberChange:
    """What giving `user_id` `role` in `organization`, or removing them when
    `role` is None, needs of the directory, with the admin's token for it
    when it takes the change only from them (`admin_token`). Asked before
    anything is changed and before any lock is taken, so a refusal or a
    sign-in costs nothing. An operator let in to restore an `org_admin` is no
    admin in the directory, so has no token to give, and is told who can make
    the change instead."""
    subject = await _directory_subject(
        session, user_store, organization_directory, user_id
    )
    # Let go of the request's connection while the directory is asked.
    await session.commit()
    try:
        return await organization_directory.prepare_change(
            organization,
            subject,
            role,
            None if access.platform_access else admin_token,
        )
    except DirectorySignInRequired as error:
        if access.platform_access:
            raise HTTPException(
                status_code=409, detail=_OPERATOR_CANNOT_SIGN_IN
            ) from None
        raise _sign_in_required(
            error, organization, NOTHING_CHANGED, access_ended=False
        ) from None
    except DirectoryError as error:
        raise directory_failed(error, NOTHING_CHANGED) from None


async def _organization(session: AsyncSession, organization_id: str) -> Organization:
    organization = await session.get(Organization, organization_id)
    if organization is None:
        raise RuntimeError(f"Organization {organization_id} is not visible here")
    return organization


async def _lock_admins_keeping_one(
    session: AsyncSession,
    organization_store: OrganizationStore,
    organization_id: str,
    user_id: str,
    *,
    last_admin: str,
) -> OrganizationMember:
    """Lock the organization's `org_admin` rows on `session` until the change
    commits (`OrganizationStore.lock_admins`), and refuse, 409 `last_admin`,
    if taking `user_id` out of the role would leave none.

    Taken once the directory has been asked what the change needs, which lets
    go of the request's transaction (`_member_change`), and before anything is
    changed or taken away; held to the commit. Of two admins demoting or
    removing each other at once, the second then counts after the first has
    committed, and is refused with nothing of the other's touched. Nothing
    after it may commit before the change. Returns their membership as it
    stands once locked: the other may have changed it meanwhile."""
    admins = await organization_store.lock_admins(session, organization_id)
    member = await session.get(
        OrganizationMember, (organization_id, user_id), populate_existing=True
    )
    if member is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    if member.role == ORGANIZATION_ADMIN_ROLE and admins <= 1:
        raise HTTPException(status_code=409, detail=last_admin)
    return member


def _removal_refusal(user: User, workspace_ids: Iterable[str]) -> str | None:
    """Why `user` can't be removed from the organization, which removes them
    from each of `workspace_ids` too, or None (`service_account.removal_refusal`).
    The last `org_admin` is refused apart."""
    for tenant_id in workspace_ids:
        refusal = removal_refusal(user, tenant_id)
        if refusal is not None:
            return refusal
    return None


async def _check_removable_from_workspaces(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    workspaces: list[Tenant],
    *,
    linked: bool,
) -> None:
    """Raise 409 if `user_id`, in the organization's `workspaces`, can't be
    removed from it: as a member who stays in one (`_removal_refusal`); from
    an organization that isn't `linked`, until they are removed from each;
    and from a linked one, which removes them from each, as the last admin of
    one."""
    async with session_factory() as session:
        member = await user_store.get(session, user_id)
    if member is None:
        raise RuntimeError(f"Organization member {user_id} has no user")
    refusal = _removal_refusal(member, [tenant.id for tenant in workspaces])
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)
    if not linked:
        names = ", ".join(sorted(tenant.name for tenant in workspaces))
        raise HTTPException(
            status_code=409,
            detail=(f"Remove them from the organization's workspaces first: {names}"),
        )
    for tenant in workspaces:
        async with tenant_session(session_factory, tenant.id) as bound:
            role = await user_store.tenant_role(bound, tenant.id, user_id)
            if role == "admin" and await user_store.count_admins(bound) <= 1:
                raise HTTPException(
                    status_code=409,
                    detail="Unable to remove the last admin of a workspace",
                )


def belongings_deletion(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    protocol: AgentCore,
    agent_store: AgentStore,
    broker: ServiceBroker,
) -> BelongingsDeletion:
    """What deletes what a removed member owns (`member_belongings.py`)."""
    return BelongingsDeletion(
        session_factory=session_factory,
        protocol=protocol,
        agent_store=agent_store,
        broker=broker,
        # Set by the wiring when agent management runs (`switch_core.main`).
        controllers=getattr(request.app.state, "controller_revoker", None),
        boxes=request.app.state.organization_purge,
    )


async def _owned_in_organization(
    session_factory: async_sessionmaker[AsyncSession],
    agent_store: AgentStore,
    broker: ServiceBroker,
    user_id: str,
    tenant_ids: list[str],
    *,
    delete_owned: bool,
    owns_agents: Callable[[Belongings], str],
) -> Belongings:
    """What `user_id` owns in the organization's workspaces `tenant_ids`.
    Raises 409 listing it, said by `owns_agents`, while they own agents
    there, unless deleting them was asked for (`delete_owned`)."""
    owned = await belongings_in(
        session_factory, agent_store, broker, user_id, tenant_ids
    )
    if owned.agents and not delete_owned:
        raise HTTPException(
            status_code=409, detail=owns_agents_refusal(owned, owns_agents(owned))
        )
    return owned


def _removal_owns_agents(owned: Belongings) -> str:
    return (
        "Removing them would delete the agents they own in the "
        f"organization's workspaces: {', '.join(owned.agents)}. Nothing "
        "was changed. Ask again with delete_owned to remove them and "
        "delete everything of theirs there."
    )


def _leaving_owns_agents(owned: Belongings) -> str:
    return (
        "Leaving would delete the agents you own in the organization's "
        f"workspaces: {', '.join(owned.agents)}. Nothing was changed. Ask "
        "again with delete_owned to leave and delete everything of yours there."
    )


async def _remove_from_workspaces(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    revocation: AccessRevocation,
    user_id: str,
    workspaces: list[Tenant],
    *,
    actor_id: str,
    organization_heir: str | None,
) -> str | None:
    """Remove `user_id` from each of `workspaces` with their keys and
    connections there, each in its own session, what they own there handed
    over (`remove_membership`, with `organization_heir`). Returns any
    warning.

    Owning agents was refused, or they were deleted, before the directory
    was asked (`_owned_in_organization`). One registered since, which their
    membership lock now holds off, keeps the keys it signs in with, as the
    mirror does, and the warning says so."""
    warnings: list[str] = []
    for tenant in workspaces:
        async with tenant_session(session_factory, tenant.id) as bound:
            _, membership = await lock_membership_for_removal(
                bound, user_store, tenant.id, user_id
            )
            if membership is None:
                continue
            owns_agents = bool(
                await revocation.agent_store.get_by_owner(bound, user_id)
            )
            removal = await remove_membership(
                bound,
                revocation,
                membership,
                actor_id=actor_id,
                details={"reason": "removed_from_organization"},
                keep_agent_keys=owns_agents,
                organization_heir=organization_heir,
            )
            report_workspace_leave(
                bound,
                current_telemetry(),
                removed_by="self" if actor_id == user_id else "admin",
                person=user_id,
            )
            await bound.commit()
            warning = await revocation.finish(bound, user_id, removal.revoked)
        if owns_agents:
            warnings.append(
                f"{tenant.name}: they own agents here, which keep the keys they "
                "use; transfer or delete them."
            )
        if warning:
            warnings.append(f"{tenant.name}: {warning}")
    return " ".join(warnings) or None


async def _end_access_through_organization(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: str,
    organization_id: str,
    actor_id: str,
    reason: str,
    revocation: AccessRevocation,
    organization_heir: str | None,
) -> str | None:
    """Take away what `user_id` holds in the workspaces they stand in only as
    the organization's `org_admin`, before they stop being one
    (`organization_access.end_access_through_organization`, what they own
    there handed over with `organization_heir`), and the
    invitations they made in those where their own membership is not an
    admin's (`invitation_revocation.py`).

    Refuses, 409 naming the workspaces, while they own agents in any of them,
    as removing a workspace member does.
    """
    reached = await workspaces_reached_through_organization(
        session_factory, user_id, organization_id
    )
    with_agents = await workspaces_where_they_own_agents(
        session_factory, revocation.agent_store, user_id, reached
    )
    if with_agents:
        raise HTTPException(
            status_code=409,
            detail=(
                "They own agents in workspaces they're in only as an "
                "organization admin. Delete those agents first: "
                f"{', '.join(sorted(tenant.name for tenant in with_agents))}"
            ),
        )
    warning = await end_access_through_organization(
        session_factory,
        revocation,
        user_id=user_id,
        reached=reached,
        actor_id=actor_id,
        details={"reason": reason},
        organization_heir=organization_heir,
    )
    for tenant in await workspaces_in_organization(
        session_factory, user_id, organization_id
    ):
        async with tenant_session(session_factory, tenant.id) as bound:
            membership = await bound.get(TenantMember, (tenant.id, user_id))
            if membership is not None and membership.role == "admin":
                continue
            if await revoke_invitations_made_by(
                bound,
                tenant_id=tenant.id,
                user_id=user_id,
                actor_id=actor_id,
                reason="organization_admin_access_ended",
            ):
                await bound.commit()
    # Skipped above where they are the workspace's admin too, which leaves
    # alone what they made as one; the organization's links go regardless.
    await revoke_organization_links_made_by(
        session_factory,
        organization_id=organization_id,
        user_id=user_id,
        actor_id=actor_id,
        reason="organization_admin_access_ended",
    )
    return warning


@router.patch("/organizations/current/members/{user_id}", response_model=None)
async def update_organization_member_role(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    user_id: str,
    req: OrganizationMemberUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationMemberDetail | JSONResponse:
    """Make a member `org_admin`, or an `org_admin` a `member`. `org_admin` only,
    the one role that grants `org_admin`; their own role included, so an
    `org_admin` steps down while another remains, and the session moves off
    a workspace they could enter only as one (`rebind_if_left`).

    Refuses to demote the last `org_admin`: nobody else could grant the role
    again. Demoting someone first takes away what they hold in the workspaces
    they were in only as `org_admin` (`_end_access_through_organization`).
    The directory is asked last, once every check has passed
    (`_ask_directory`). Recorded in the organization's audit log; a demotion
    is e-mailed to the organization's admins and the person demoted after
    the response, with nothing here holding a connection.
    """
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=True
    )
    organization_id = access.organization_id
    member = await session.get(OrganizationMember, (organization_id, user_id))
    if member is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    if req.role == ORGANIZATION_ADMIN_ROLE and member.role != ORGANIZATION_ADMIN_ROLE:
        target = await user_store.get(session, user_id)
        if target is None:
            raise RuntimeError(f"Organization member {user_id} has no user")
        refusal = admin_refusal(target)
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
    last_admin = "Cannot demote the last organization admin"
    # Before the directory is asked, so the plain case costs no sign-in; the
    # count that decides is taken under the lock below.
    if (
        member.role == ORGANIZATION_ADMIN_ROLE
        and req.role != ORGANIZATION_ADMIN_ROLE
        and await organization_store.count_admins(session, organization_id) <= 1
    ):
        raise HTTPException(status_code=409, detail=last_admin)
    organization = await _organization(session, organization_id)
    member_change = (
        await _member_change(
            session,
            user_store,
            organization_directory,
            admin_token,
            access,
            organization,
            user_id,
            req.role,
        )
        if member.role != req.role
        else NO_DIRECTORY_CHANGE
    )
    if member.role == ORGANIZATION_ADMIN_ROLE and req.role != ORGANIZATION_ADMIN_ROLE:
        member = await _lock_admins_keeping_one(
            session,
            organization_store,
            organization_id,
            user_id,
            last_admin=last_admin,
        )
    demoting = (
        member.role == ORGANIZATION_ADMIN_ROLE and req.role != ORGANIZATION_ADMIN_ROLE
    )

    warning = None
    if demoting:
        # On sessions of its own, while this one holds the admins' lock.
        try:
            warning = await _end_access_through_organization(
                session_factory,
                user_id=user_id,
                organization_id=organization_id,
                actor_id=user.id,
                reason="demoted",
                revocation=AccessRevocation(
                    agent_store=agent_store,
                    api_key_store=api_key_store,
                    broker=broker,
                    protocol=protocol,
                    sign_in_flows=request.app.state.sign_in_flows,
                ),
                organization_heir=None,
            )
        except ServiceError as error:
            return service_refusal(error)

    if member.role != req.role:
        await _ask_directory(
            organization_directory.set_role,
            organization,
            user_id,
            req.role,
            member_change=member_change,
            already_taken=_ACCESS_ALREADY_ENDED if demoting else None,
        )
        await record_organization_audit_event(
            session,
            organization_id=organization_id,
            actor_user_id=user.id,
            action=OrganizationAuditAction.ROLE_CHANGED,
            target_type="user",
            target_id=user_id,
            details={
                "from": member.role,
                "to": req.role,
                **made_from(access),
            },
        )
    member.role = req.role
    target = await user_store.get(session, user_id)
    if target is None:
        raise RuntimeError(f"Organization member {user_id} has no user")
    await session.commit()

    if demoting:
        background.add_task(
            notices.send,
            AdminChange(
                organization_id=organization_id,
                kind=(
                    AdminChangeKind.STEPPED_DOWN
                    if user_id == user.id
                    else AdminChangeKind.DEMOTED
                ),
                target=Person(target.id, target.name, target.email),
                actor=Person(user.id, user.name, user.email),
                reason=None,
            ),
        )
    if user_id == user.id:
        await rebind_if_left(
            request, response, session_factory, user_store, user, config
        )
    detail = _member_detail(
        target,
        member,
        warning,
        # Read again: the change may be what let the caller in, or the
        # operator's way in may have closed with it.
        access=await organization_access(
            session, user_store, organization_store, user, operator_restores=True
        ),
        accepts_promotion=_accepts_promotion(organization_directory, organization),
        admin_count=await organization_store.count_admins(session, organization_id),
        workspace_ids=[
            tenant.id
            for tenant in await workspaces_in_organization(
                session_factory, user_id, organization_id
            )
        ],
    )
    # The e-mail goes out after the response, before this session closes:
    # end the read above so it holds no connection meanwhile.
    await session.commit()
    return detail


@router.delete("/organizations/current/members/{user_id}", response_model=None)
async def remove_organization_member(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    user_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    delete_owned: Annotated[bool, Query()] = False,
) -> dict | JSONResponse:
    """Remove someone from the organization. `org_admin` only, themselves
    included, so an `org_admin` leaves while another remains; the session
    then moves off a workspace they could enter only as one (`rebind_if_left`).
    In a linked organization removing themselves is leaving it
    (`leave_organization`), with its refusals, and the directory is asked
    with the server's own key rather than through the members service, which
    refuses a person removing themselves. Switch refuses before it asks the
    directory.

    Refuses while they still belong to any of its workspaces, naming them:
    leaving a workspace revokes their keys and connections there and refuses
    while they own agents, and that is the workspace member route's to do,
    one workspace at a time.

    A linked organization is different. Its members are in its workspaces
    because they are in the organization, so this request removes them from
    the workspaces too, under the same rules (`_check_removable_from_workspaces`),
    as `_remove_linked_member` says.

    An `org_admin` also stands in workspaces they hold no membership row in,
    and what they hold there is taken away first
    (`_end_access_through_organization`). Refuses the last `org_admin` too.

    Refuses, 409 listing what they own in the organization's workspaces
    (`member_belongings.owns_agents_refusal`), while they own agents in any
    of them. With `delete_owned`, the admin having seen that list, their
    agents, devices and cloud boxes there are deleted instead, once every
    other check has passed and the directory has said what the change needs,
    and before anything else is taken away; the rest goes as any removal
    takes it. Each agent deleted is in its workspace's audit log, and how
    many of each went in the organization's.

    The directory is asked once every check has passed (`_ask_directory`):
    for a linked organization before anything is taken away here, so a
    failure there changes nothing, and last for any other. Recorded in the organization's audit log; removing an
    `org_admin` is e-mailed to the organization's admins and the person
    removed after the response, with nothing here holding a connection.
    """
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization_id = access.organization_id
    member = await session.get(OrganizationMember, (organization_id, user_id))
    if member is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    organization = await _organization(session, organization_id)
    linked = organization_directory.keeps_members_of(organization)
    if linked and user_id == user.id:
        tenant_claim = require_tenant_id()
        # Let go of the request's connection: leaving opens its own.
        await session.commit()
        left = await _leave_linked_organization(
            request,
            response,
            background,
            session_factory,
            user_store,
            organization_store,
            organization_directory,
            agent_store,
            api_key_store,
            broker,
            protocol,
            notices,
            config,
            organization_id=organization_id,
            user_id=user.id,
            delete_owned=delete_owned,
            tenant_claim=tenant_claim,
        )
        return left if isinstance(left, JSONResponse) else left.model_dump()
    last_admin = "Cannot remove the last organization admin"
    # As for a demotion: early, then decided under the lock below.
    if (
        member.role == ORGANIZATION_ADMIN_ROLE
        and await organization_store.count_admins(session, organization_id) <= 1
    ):
        raise HTTPException(status_code=409, detail=last_admin)
    revocation = AccessRevocation(
        agent_store=agent_store,
        api_key_store=api_key_store,
        broker=broker,
        protocol=protocol,
        sign_in_flows=request.app.state.sign_in_flows,
    )

    workspaces = await workspaces_in_organization(
        session_factory, user_id, organization_id
    )
    if workspaces:
        await _check_removable_from_workspaces(
            session_factory, user_store, user_id, workspaces, linked=linked
        )
    tenant_ids = await organization_workspace_ids(
        session_factory, user.id, organization_id
    )

    async def removal_in_directory() -> DirectoryStep:
        member_change = await _member_change(
            session,
            user_store,
            organization_directory,
            admin_token,
            access,
            organization,
            user_id,
            None,
        )

        async def remove(organization: Organization) -> None:
            await organization_directory.remove(organization, user_id, member_change)

        return remove

    if linked:
        removed = await _remove_linked_member(
            request,
            session,
            session_factory,
            user_store,
            organization_store,
            agent_store,
            broker,
            protocol,
            revocation,
            organization,
            member,
            actor_id=user.id,
            delete_owned=delete_owned,
            tenant_ids=tenant_ids,
            owns_agents=_removal_owns_agents,
            directory_step=removal_in_directory,
            last_admin=last_admin,
            action=OrganizationAuditAction.MEMBER_REMOVED,
            details=made_from(access),
        )
        if isinstance(removed, JSONResponse):
            return removed
        await session.commit()
        if removed.was_admin:
            background.add_task(
                notices.send,
                AdminChange(
                    organization_id=organization_id,
                    kind=AdminChangeKind.REMOVED,
                    target=Person(
                        removed.user.id, removed.user.name, removed.user.email
                    ),
                    actor=Person(user.id, user.name, user.email),
                    reason=None,
                ),
            )
        return {
            "ok": True,
            "warning": removed.warning,
            "deleted": None if removed.deleted is None else removed.deleted.detail(),
        }

    await _owned_in_organization(
        session_factory,
        agent_store,
        broker,
        user_id,
        tenant_ids,
        delete_owned=delete_owned,
        owns_agents=_removal_owns_agents,
    )
    member_change = await _member_change(
        session,
        user_store,
        organization_directory,
        admin_token,
        access,
        organization,
        user_id,
        None,
    )
    deleted = (
        await belongings_deletion(
            request, session_factory, protocol, agent_store, broker
        ).delete(user_id, tenant_ids, actor_id=user.id)
        if delete_owned
        else None
    )
    if member.role == ORGANIZATION_ADMIN_ROLE:
        await _lock_admins_keeping_one(
            session,
            organization_store,
            organization_id,
            user_id,
            last_admin=last_admin,
        )
    locked = await lock_organization_member(session, organization_id, user_id)
    if locked is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    member = locked
    was_admin = member.role == ORGANIZATION_ADMIN_ROLE
    warning = None
    if was_admin:
        try:
            warning = await _end_access_through_organization(
                session_factory,
                user_id=user_id,
                organization_id=organization_id,
                actor_id=user.id,
                reason="removed",
                revocation=revocation,
                organization_heir=None,
            )
        except ServiceError as error:
            return service_refusal(error)
    await _ask_directory(
        organization_directory.remove,
        organization,
        user_id,
        member_change=member_change,
        already_taken=_ACCESS_ALREADY_ENDED if was_admin else None,
    )
    role = member.role
    removed_user = await user_store.get(session, user_id)
    if removed_user is None:
        raise RuntimeError(f"Organization member {user_id} has no user")
    await session.execute(
        delete(OrganizationMember).where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id == user_id,
        )
    )
    await record_organization_audit_event(
        session,
        organization_id=organization_id,
        actor_user_id=user.id,
        action=OrganizationAuditAction.MEMBER_REMOVED,
        target_type="user",
        target_id=user_id,
        details={
            "role": role,
            **({} if deleted is None else {"deleted": deleted.detail()}),
            **made_from(access),
        },
    )
    await session.commit()
    if was_admin:
        background.add_task(
            notices.send,
            AdminChange(
                organization_id=organization_id,
                kind=(
                    AdminChangeKind.LEFT
                    if user_id == user.id
                    else AdminChangeKind.REMOVED
                ),
                target=Person(removed_user.id, removed_user.name, removed_user.email),
                actor=Person(user.id, user.name, user.email),
                reason=None,
            ),
        )
    if user_id == user.id:
        await rebind_if_left(
            request, response, session_factory, user_store, user, config
        )
    return {
        "ok": True,
        "warning": warning,
        "deleted": None if deleted is None else deleted.detail(),
    }


# What a directory does to take someone out of a linked organization: asked
# under the locks, before anything is taken away here.
DirectoryStep = Callable[[Organization], Awaitable[None]]


class LinkedRemoval(NamedTuple):
    """What `_remove_linked_member` did, for the route to commit and tell:
    the person taken out, whether they were an `org_admin`, any warning, and
    what was deleted at the request (`delete_owned`)."""

    user: User
    was_admin: bool
    warning: str | None
    deleted: Deleted | None


async def _remove_linked_member(
    request: Request,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    agent_store: AgentStore,
    broker: ServiceBroker,
    protocol: AgentCore,
    revocation: AccessRevocation,
    organization: Organization,
    member: OrganizationMember,
    *,
    actor_id: str,
    delete_owned: bool,
    tenant_ids: list[str],
    owns_agents: Callable[[Belongings], str],
    directory_step: Callable[[], Awaitable[DirectoryStep]],
    last_admin: str,
    action: OrganizationAuditAction,
    details: dict[str, object],
) -> LinkedRemoval | JSONResponse:
    """Take `member` out of a linked organization, on `session`, which sees
    its rows: an admin removing them (`remove_organization_member`) or they
    leaving (`leave_organization`), once the route's own checks have passed.
    The route commits.

    Refuses, 409, a member who stays in one of the organization's workspaces
    (`_removal_refusal`), before anything is changed. Refuses, 409 said by
    `owns_agents`, while they own agents in `tenant_ids`,
    unless `delete_owned`. Then `directory_step` says what the directory is
    to do, and may refuse; what they own is deleted at the request; the
    organization's admins (refusing the last, `last_admin`) and their own
    organization row are locked, so a sign-in or the daily check cannot add
    a workspace back meanwhile (`lock_organization_member`); and the
    directory is asked before anything else is taken away here. The members
    of a linked organization follow it, so someone it still listed after a
    failure would be added back at their next sign-in or the daily check. A
    failure there changes nothing more, and the answer says what was already
    deleted stays deleted. Once it has removed them, what is left here follows
    it too, through the mirror if not now (`_removed_there_only`).

    They then lose what they hold in the workspaces they reach only as
    `org_admin`, and their memberships, what they own in each passing to its
    heir, or to the organization's longest-standing other `org_admin`
    (`organization_access.organization_heir`) where the workspace has no other
    admin. Recorded in the organization's audit log as `action`, with
    `details`."""
    user_id = member.user_id
    organization_id = organization.id
    person = await user_store.get(session, user_id)
    if person is None:
        raise RuntimeError(f"Organization member {user_id} has no user")
    refusal = _removal_refusal(
        person,
        [
            tenant.id
            for tenant in await workspaces_in_organization(
                session_factory, user_id, organization_id
            )
        ],
    )
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)
    await _owned_in_organization(
        session_factory,
        agent_store,
        broker,
        user_id,
        tenant_ids,
        delete_owned=delete_owned,
        owns_agents=owns_agents,
    )
    step = await directory_step()
    deleted = (
        await belongings_deletion(
            request, session_factory, protocol, agent_store, broker
        ).delete(user_id, tenant_ids, actor_id=actor_id)
        if delete_owned
        else None
    )
    if member.role == ORGANIZATION_ADMIN_ROLE:
        await _lock_admins_keeping_one(
            session,
            organization_store,
            organization_id,
            user_id,
            last_admin=last_admin,
        )
    locked = await lock_organization_member(session, organization_id, user_id)
    if locked is None:
        raise HTTPException(status_code=404, detail="Not a member of this organization")
    heir = await organization_heir(session, organization_id, user_id, lock=True)
    # Listed again under the lock, so a workspace a sign-in just added is left too.
    workspaces = await workspaces_in_organization(
        session_factory, user_id, organization_id
    )
    took_any = deleted is not None and any(deleted.detail().values())
    outcome = _DELETED_STAYS_DELETED if took_any else NOTHING_CHANGED
    try:
        await step(organization)
    except DirectorySignInRequired as error:
        raise _sign_in_required(
            error, organization, outcome, access_ended=False
        ) from None
    except DirectoryError as error:
        raise directory_failed(error, outcome) from None
    was_admin = locked.role == ORGANIZATION_ADMIN_ROLE
    warning = None
    if was_admin:
        try:
            warning = await _end_access_through_organization(
                session_factory,
                user_id=user_id,
                organization_id=organization_id,
                actor_id=actor_id,
                reason="removed",
                revocation=revocation,
                organization_heir=heir,
            )
        except ServiceError as error:
            return _removed_there_only(error)
    if workspaces:
        try:
            left_warning = await _remove_from_workspaces(
                session_factory,
                user_store,
                revocation,
                user_id,
                workspaces,
                actor_id=actor_id,
                organization_heir=heir,
            )
        except ServiceError as error:
            return _removed_there_only(error)
        warning = " ".join(part for part in (warning, left_warning) if part) or None
    removed = await user_store.get(session, user_id)
    if removed is None:
        raise RuntimeError(f"Organization member {user_id} has no user")
    await session.execute(
        delete(OrganizationMember).where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id == user_id,
        )
    )
    await record_organization_audit_event(
        session,
        organization_id=organization_id,
        actor_user_id=actor_id,
        action=action,
        target_type="user",
        target_id=user_id,
        details={
            "role": locked.role,
            **({} if deleted is None else {"deleted": deleted.detail()}),
            **details,
        },
    )
    return LinkedRemoval(
        user=removed, was_admin=was_admin, warning=warning, deleted=deleted
    )


# ── Invitations the directory sends ─────────────────────────────────────────

# WorkOS's ids for invitations, the only ids these routes pass on: anything
# else in the path is refused before the directory is asked.
INVITATION_ID_PATTERN = r"^invitation_[A-Za-z0-9]{1,64}$"


def _invitation_response(
    invitation: DirectoryInvitation,
) -> OrganizationInvitationResponse:
    return OrganizationInvitationResponse(
        id=invitation.id,
        email=invitation.email,
        role=ORGANIZATION_ADMIN_ROLE
        if invitation.role == ORGANIZATION_ADMIN_ROLE
        else "member",
        state=invitation.state,
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        accept_url=invitation.accept_url,
    )


async def _inviting_organization(
    session: AsyncSession,
    user_store: UserStore,
    organization_store: OrganizationStore,
    user: User,
) -> Organization:
    """The organization the bound workspace is in, for its `org_admin`: one
    the directory keeps invites through it alone."""
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization = await _organization(session, access.organization_id)
    # Let go of the request's connection while the directory is asked.
    await session.commit()
    return organization


async def _from_directory[T](
    call: Awaitable[T], organization: Organization, outcome: str
) -> T:
    """`call`'s answer, its failures said as every directory failure is: a
    sign-in again the dashboard sends the admin through, a refusal, or the
    directory out of reach."""
    try:
        return await call
    except DirectorySignInRequired as error:
        raise _sign_in_required(
            error, organization, outcome, access_ended=False
        ) from None
    except DirectoryError as error:
        raise directory_failed(error, outcome) from None


@router.get("/organizations/current/invitations")
async def list_organization_invitations(
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    user: Annotated[User, Depends(get_current_user)],
) -> list[OrganizationInvitationResponse]:
    """Every invitation to an organization the directory keeps, as the
    directory has it. `org_admin` only."""
    organization = await _inviting_organization(
        session, user_store, organization_store, user
    )
    invitations = await _from_directory(
        organization_directory.invitations(organization, admin_token),
        organization,
        NOTHING_CHANGED,
    )
    return [_invitation_response(invitation) for invitation in invitations]


@router.post("/organizations/current/invitations", status_code=201)
async def invite_to_organization(
    req: OrganizationInvitationCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    user: Annotated[User, Depends(get_current_user)],
) -> OrganizationInvitationResponse:
    """Invite `email` to an organization the directory keeps, as a Member or
    an Org Admin, with the admin's own token: the directory sends the
    invitation, and accepting it signs the person in to the organization,
    and its one workspace. `org_admin` only; the directory keeps its own
    rules (nobody invites above their own role, no second pending invitation
    to one address). Recorded in the organization's audit log."""
    organization = await _inviting_organization(
        session, user_store, organization_store, user
    )
    invitation = await _from_directory(
        organization_directory.invite(organization, req.email, req.role, admin_token),
        organization,
        NOTHING_CHANGED,
    )
    await _record_invitation(
        session_factory,
        organization,
        user,
        OrganizationAuditAction.DIRECTORY_INVITATION_SENT,
        invitation.id,
        {"email": invitation.email, "role": req.role},
    )
    return _invitation_response(invitation)


@router.post(
    "/organizations/current/invitations/{invitation_id}/resend", status_code=204
)
async def resend_organization_invitation(
    invitation_id: Annotated[str, Path(pattern=INVITATION_ID_PATTERN)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Have the directory send a pending invitation again. `org_admin`
    only."""
    organization = await _inviting_organization(
        session, user_store, organization_store, user
    )
    await _from_directory(
        organization_directory.resend_invitation(
            organization, invitation_id, admin_token
        ),
        organization,
        NOTHING_CHANGED,
    )
    await _record_invitation(
        session_factory,
        organization,
        user,
        OrganizationAuditAction.DIRECTORY_INVITATION_RESENT,
        invitation_id,
        {},
    )


@router.delete("/organizations/current/invitations/{invitation_id}", status_code=204)
async def revoke_organization_invitation(
    invitation_id: Annotated[str, Path(pattern=INVITATION_ID_PATTERN)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    admin_token: Annotated[AdminToken, Depends(signed_in_admin_token)],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Revoke a pending invitation in the directory. `org_admin` only."""
    organization = await _inviting_organization(
        session, user_store, organization_store, user
    )
    await _from_directory(
        organization_directory.revoke_invitation(
            organization, invitation_id, admin_token
        ),
        organization,
        NOTHING_CHANGED,
    )
    await _record_invitation(
        session_factory,
        organization,
        user,
        OrganizationAuditAction.DIRECTORY_INVITATION_REVOKED,
        invitation_id,
        {},
    )


async def _record_invitation(
    session_factory: async_sessionmaker[AsyncSession],
    organization: Organization,
    user: User,
    action: OrganizationAuditAction,
    invitation_id: str,
    details: dict[str, str],
) -> None:
    async with organization_session(session_factory, organization.id) as session:
        await record_organization_audit_event(
            session,
            organization_id=organization.id,
            actor_user_id=user.id,
            action=action,
            target_type="invitation",
            target_id=invitation_id,
            details=details,
        )
        await session.commit()
