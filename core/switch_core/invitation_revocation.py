"""An invitation stops working when whoever made it no longer administers its
workspace: it grants, at most, the standing its maker held, and only while
they hold it.

Each way of losing that standing revokes what they made there, recorded in
the workspace's audit log: being demoted from its admin, being removed from
it, no longer being its organization's `org_admin` where nothing else made
them its admin, and deleting the account. Accepting an invitation checks the
maker's standing again (`gateway/tenants.py`), which covers any made before
these revocations existed.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import (
    AuditAction,
    OrganizationAuditAction,
    record_audit_event,
    record_organization_audit_event,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.tenant_lookup import tenants_of_organization


async def revoke_invitations_made_by(
    session: AsyncSession,
    *,
    tenant_id: str,
    user_id: str,
    actor_id: str | None,
    reason: str,
) -> int:
    """Revoke what `user_id` made in `tenant_id`, bound on `session`, that
    could still be accepted, each recorded as revoked by `actor_id` for
    `reason`. Returns how many. Lands when the caller commits."""
    revoked = await InvitationStore().revoke_made_by(session, tenant_id, user_id)
    for invitation in revoked:
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            action=AuditAction.INVITATION_REVOKED,
            target_type="invitation",
            target_id=invitation.id,
            details={"reason": reason, "created_by": user_id},
        )
    return len(revoked)


async def revoke_organization_links_made_by(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organization_id: str,
    user_id: str,
    actor_id: str | None,
    reason: str,
) -> int:
    """Revoke the organization invite links `user_id` made in any workspace
    of `organization_id`, once they are its `org_admin` no more: a link adds
    people to the organization, so it stops with that role, whatever their
    role in the workspace it sits in (the revocations above follow the
    workspace role). Each is recorded in the workspace's audit log and the
    organization's, one transaction per workspace. Returns how many."""
    revoked = 0
    for tenant_id in await tenants_of_organization(session_factory, organization_id):
        async with tenant_session(session_factory, tenant_id) as session:
            links = await InvitationStore().revoke_organization_links_made_by(
                session, tenant_id, user_id
            )
            for link in links:
                await record_audit_event(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=actor_id,
                    action=AuditAction.INVITATION_REVOKED,
                    target_type="invitation",
                    target_id=link.id,
                    details={
                        "reason": reason,
                        "created_by": user_id,
                        "organization_link": True,
                    },
                )
                await record_organization_audit_event(
                    session,
                    organization_id=organization_id,
                    actor_user_id=actor_id,
                    action=OrganizationAuditAction.INVITE_LINK_REVOKED,
                    target_type="invitation",
                    target_id=link.id,
                    details={"reason": reason, "created_by": user_id},
                )
            if links:
                await session.commit()
            revoked += len(links)
    return revoked
