"""Invite links for an organization whose members its directory keeps
(WorkOS): one link, good for several people, that adds whoever redeems it to
the organization as a Member.

Such an organization refuses Switch's workspace links and join domains: its
directory, shared with Switch Trust, is the record of who is in it, and its
own e-mailed invitation is how one person joins. These links are the one
other way in, kept narrow:

- made only by an `org_admin`, whom the directory is asked about at the time
  rather than Switch's rows, which can lag it;
- always for a Member, never an Org Admin (a check on the row holds it);
- at most `MAX_ORGANIZATION_LINK_USES` uses and
  `MAX_ORGANIZATION_LINK_HOURS` hours, revocable, and revoked with the rest
  of what its maker made when they stop administering the workspace;
- optionally only for addresses at some email domains, never a public
  provider's;
- redeemed only by an account whose address is verified, and refused for
  someone the organization removed (`WorkOSDirectory.join_by_link`).

A link is an ordinary invitation of the organization's one workspace, marked
`organization_link`, so redeeming it goes through `POST /invitations/accept`
like any other (`gateway/tenants.py`), which adds the person to the
directory with Switch's API key before the join commits, and e-mails the
organization's admins once it has (`organization_invite_link_notices.py`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import (
    AuditAction,
    OrganizationAuditAction,
    record_audit_event,
    record_organization_audit_event,
)
from switch_core.db.models import Agent, Invitation, Organization, User
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.invitation_store import (
    InvitationNotUsableError,
    InvitationStore,
)
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user, open_workspaces_of
from switch_core.gateway.dependencies import (
    get_invitation_store,
    get_organization_directory,
    get_organization_store,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.directory_errors import NOTHING_CHANGED, directory_failed
from switch_core.gateway.email_domains import join_domain_refusal
from switch_core.gateway.organizations import require_organization_admin
from switch_core.gateway.schemas import (
    OrganizationInviteLinkCreateRequest,
    OrganizationInviteLinkCreateResponse,
    OrganizationInviteLinkResponse,
)
from switch_core.organization_directory import DirectoryError, OrganizationDirectory

router = APIRouter()

NOT_LINKED = (
    "This organization's members are kept here: make an invite link from a "
    "workspace's users instead."
)
NOT_AN_ADMIN_THERE = (
    "Your organization's account doesn't list you as an admin of this "
    "organization, so you can't make invite links for it."
)
NO_OPEN_WORKSPACE = "This organization has no open workspace to invite people to."

# Loose on purpose, like the dashboard's address check: a domain WorkOS or a
# mail server would refuse is caught by nobody ever signing in with it.
_DOMAIN_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def allowed_domains(domains: list[str] | None) -> list[str] | None:
    """`domains` as stored: lowercase, without a leading `@`, each once, or
    None for any domain. Raises 422 for one that is not a domain, or that is
    a public email provider's, which would open the link to anyone."""
    if not domains:
        return None
    normalized: list[str] = []
    for given in domains:
        domain = given.strip().lower().removeprefix("@")
        if (
            not domain
            or "." not in domain
            or domain.startswith((".", "-"))
            or domain.endswith((".", "-"))
            or not set(domain) <= _DOMAIN_CHARACTERS
        ):
            raise HTTPException(
                status_code=422, detail=f"{given.strip()!r} is not an email domain."
            )
        refusal = join_domain_refusal(domain)
        if refusal is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{domain} is a public email provider, so limiting the link "
                    "to it would still let anyone with an address there join."
                ),
            )
        if domain not in normalized:
            normalized.append(domain)
    return normalized


async def _linked_organization(
    session: AsyncSession,
    user_store: UserStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    user: User,
) -> Organization:
    """The organization the bound workspace is in, for its `org_admin`,
    refused where its members are Switch's own. Lets go of the request's
    connection before returning."""
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    organization = await session.get(Organization, access.organization_id)
    if organization is None:
        raise RuntimeError(f"Organization {access.organization_id} is not visible here")
    if not organization_directory.keeps_members_of(organization):
        raise HTTPException(status_code=409, detail=NOT_LINKED)
    return organization


async def _the_workspace(
    session_factory: async_sessionmaker[AsyncSession], organization_id: str
) -> str:
    """The organization's open workspace, which a linked organization has
    one of (`organization_mirror.py`)."""
    workspaces = await open_workspaces_of(session_factory, organization_id)
    if not workspaces:
        raise HTTPException(status_code=409, detail=NO_OPEN_WORKSPACE)
    return sorted(workspaces)[0]


def _response(
    invitation: Invitation, makers: dict[str, User | None]
) -> OrganizationInviteLinkResponse:
    maker = makers.get(invitation.created_by)
    return OrganizationInviteLinkResponse(
        id=invitation.id,
        uses_remaining=invitation.uses_remaining,
        allowed_domains=invitation.allowed_domains,
        created_by=invitation.created_by,
        created_by_name=None if maker is None else maker.name,
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        revoked_at=invitation.revoked_at,
    )


async def _record(
    session_factory: async_sessionmaker[AsyncSession],
    organization: Organization,
    user: User,
    action: OrganizationAuditAction,
    invitation: Invitation,
    details: dict[str, object],
) -> None:
    async with organization_session(session_factory, organization.id) as session:
        await record_organization_audit_event(
            session,
            organization_id=organization.id,
            actor_user_id=user.id,
            action=action,
            target_type="invitation",
            target_id=invitation.id,
            details=details,
        )
        await session.commit()


async def mint_organization_invite_link(
    session_factory: async_sessionmaker[AsyncSession],
    organization_directory: OrganizationDirectory,
    invitation_store: InvitationStore,
    organization: Organization,
    user: User,
    subject: str | None,
    *,
    expires_in_hours: int,
    uses_remaining: int,
    allowed_domains: list[str] | None,
    via_agent: Agent | None,
) -> tuple[Invitation, str]:
    """Make an invite link to `organization`, whose members its directory
    keeps, as `user`, once the directory says they administer it (`subject`
    is who the directory knows them as, `UserStore.oidc_subject`). Returns
    the invitation and its token. Shared by the route and the
    `invite_to_workspace` agent operation, which names the agent that asked
    (`via_agent`) for the audit logs. Holds no connection while the directory
    is asked."""
    try:
        administers = await organization_directory.administers(organization, subject)
    except DirectoryError as error:
        raise directory_failed(error, NOTHING_CHANGED) from None
    if not administers:
        raise HTTPException(status_code=403, detail=NOT_AN_ADMIN_THERE)

    agent_details: dict[str, object] = (
        {}
        if via_agent is None
        else {"via_agent": {"id": via_agent.id, "name": via_agent.name}}
    )
    tenant_id = await _the_workspace(session_factory, organization.id)
    async with tenant_session(session_factory, tenant_id) as workspace:
        invitation, token = await invitation_store.create(
            workspace,
            role="member",
            email=None,
            expires_at=datetime.now(UTC) + timedelta(hours=expires_in_hours),
            uses_remaining=uses_remaining,
            created_by=user.id,
            organization_link=True,
            allowed_domains=allowed_domains,
        )
        await record_audit_event(
            workspace,
            tenant_id=tenant_id,
            actor_user_id=user.id,
            action=AuditAction.INVITATION_CREATED,
            target_type="invitation",
            target_id=invitation.id,
            details={
                "role": "member",
                "email": None,
                "uses_remaining": invitation.uses_remaining,
                "organization_link": True,
                "allowed_domains": allowed_domains,
                **agent_details,
            },
        )
        await workspace.commit()
        await workspace.refresh(invitation)
    await _record(
        session_factory,
        organization,
        user,
        OrganizationAuditAction.INVITE_LINK_CREATED,
        invitation,
        {
            "uses_remaining": invitation.uses_remaining,
            "expires_at": invitation.expires_at.isoformat(),
            "allowed_domains": allowed_domains,
            **agent_details,
        },
    )
    return invitation, token


@router.post("/organizations/current/invitation-links", status_code=201)
async def create_organization_invite_link(
    req: OrganizationInviteLinkCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    invitation_store: Annotated[InvitationStore, Depends(get_invitation_store)],
    user: Annotated[User, Depends(get_current_user)],
) -> OrganizationInviteLinkCreateResponse:
    """Make an invite link to an organization the directory keeps, for its
    `org_admin`, whom the directory still lists as one. Its token is in this
    answer only. Recorded in the workspace's and the organization's audit
    logs."""
    domains = allowed_domains(req.allowed_domains)
    organization = await _linked_organization(
        session, user_store, organization_store, organization_directory, user
    )
    issuer = organization_directory.identity_issuer
    subject = (
        None
        if issuer is None
        else await user_store.oidc_subject(session, user.id, issuer)
    )
    # Let go of the request's connection while the directory is asked.
    await session.commit()
    invitation, token = await mint_organization_invite_link(
        session_factory,
        organization_directory,
        invitation_store,
        organization,
        user,
        subject,
        expires_in_hours=req.expires_in_hours,
        uses_remaining=req.uses_remaining,
        allowed_domains=domains,
        via_agent=None,
    )
    return OrganizationInviteLinkCreateResponse(
        **_response(invitation, {user.id: user}).model_dump(), token=token
    )


@router.get("/organizations/current/invitation-links")
async def list_organization_invite_links(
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
) -> list[OrganizationInviteLinkResponse]:
    """Every invite link made for the organization, newest first, whatever
    its state: the dashboard decides which to show. `org_admin` only."""
    organization = await _linked_organization(
        session, user_store, organization_store, organization_directory, user
    )
    await session.commit()
    links: list[Invitation] = []
    makers: dict[str, User | None] = {}
    for tenant_id in await open_workspaces_of(session_factory, organization.id):
        async with tenant_session(session_factory, tenant_id) as workspace:
            found = (
                (
                    await workspace.execute(
                        select(Invitation).where(
                            Invitation.tenant_id == tenant_id,
                            Invitation.organization_link,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for link in found:
                if link.created_by not in makers:
                    makers[link.created_by] = await user_store.get(
                        workspace, link.created_by
                    )
            links.extend(found)
    links.sort(key=lambda link: link.created_at, reverse=True)
    return [_response(link, makers) for link in links]


@router.delete(
    "/organizations/current/invitation-links/{invitation_id}", status_code=204
)
async def revoke_organization_invite_link(
    invitation_id: Annotated[str, Path(max_length=64)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    invitation_store: Annotated[InvitationStore, Depends(get_invitation_store)],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Revoke an organization invite link that could still be redeemed.
    `org_admin` only. Recorded in the workspace's and the organization's
    audit logs."""
    organization = await _linked_organization(
        session, user_store, organization_store, organization_directory, user
    )
    await session.commit()
    for tenant_id in await open_workspaces_of(session_factory, organization.id):
        async with tenant_session(session_factory, tenant_id) as workspace:
            found = await invitation_store.get_in_tenant(
                workspace, tenant_id, invitation_id
            )
            if (
                found is None
                or found.tenant_id != tenant_id
                or not found.organization_link
            ):
                continue
            try:
                invitation = await invitation_store.revoke(workspace, invitation_id)
            except InvitationNotUsableError as error:
                raise HTTPException(status_code=409, detail=str(error)) from None
            await record_audit_event(
                workspace,
                tenant_id=tenant_id,
                actor_user_id=user.id,
                action=AuditAction.INVITATION_REVOKED,
                target_type="invitation",
                target_id=invitation.id,
                details={"organization_link": True},
            )
            await workspace.commit()
            await _record(
                session_factory,
                organization,
                user,
                OrganizationAuditAction.INVITE_LINK_REVOKED,
                invitation,
                {},
            )
            return None
    raise HTTPException(status_code=404, detail="That invite link doesn't exist.")
