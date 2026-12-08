"""Telling an organization's admins when someone joins it with one of its
invite links (`gateway/organization_invite_links.py`).

A link joins anyone who has it, with no admin asked, so each join is
e-mailed to every `org_admin` of the organization once it has committed: who
joined, whose link it was, how many uses it has left, and where to remove
them or revoke the link. Sent after the response, through the relay
invitations go through (`gateway/invite_mail.py`); a deployment without one
logs a warning instead. Nothing that goes wrong sending fails the join, which
has already committed: it is logged with the ids, and the audit log records
the join either way.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import Invitation, Organization, User
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.gateway.invite_mail import LinkJoinEmail, LinkJoinMailer

logger = logging.getLogger(__name__)

USERS_PATH = "/settings/org/users"


@dataclass(frozen=True)
class LinkJoin:
    organization_id: str
    tenant_id: str
    invitation_id: str
    joiner_id: str
    maker_id: str


def _person(user: User | None) -> str:
    return "Someone" if user is None else f"{user.name} ({user.email})"


@dataclass(frozen=True)
class InviteLinkJoinNotices:
    session_factory: async_sessionmaker[AsyncSession]
    # None when no SMTP relay is configured.
    mailer: LinkJoinMailer | None
    dashboard_base_url: str | None

    async def send(self, join: LinkJoin) -> None:
        """E-mail `join`, which has committed, to the organization's
        `org_admin`s. Never raises."""
        try:
            await self._send(join)
        except Exception:
            logger.exception(
                "User %s joined organization %s with invite link %s, but its "
                "admins were not e-mailed",
                join.joiner_id,
                join.organization_id,
                join.invitation_id,
            )

    async def _send(self, join: LinkJoin) -> None:
        if self.mailer is None:
            logger.warning(
                "User %s joined organization %s with invite link %s; its admins "
                "were not e-mailed: no SMTP relay is configured "
                "(GATEWAY_SMTP_HOST). Its audit log records the join.",
                join.joiner_id,
                join.organization_id,
                join.invitation_id,
            )
            return
        if self.dashboard_base_url is None:
            raise RuntimeError(
                "An SMTP relay is configured but the dashboard has no address to "
                "link to (FRONTEND_BASE_URL)"
            )
        async with tenant_session(self.session_factory, join.tenant_id) as session:
            invitation = await session.get(Invitation, join.invitation_id)
            uses_remaining = 0 if invitation is None else invitation.uses_remaining
        async with organization_session(
            self.session_factory, join.organization_id
        ) as session:
            organization = await session.get(Organization, join.organization_id)
            if organization is None:
                raise RuntimeError(
                    f"Organization {join.organization_id} is not visible here"
                )
            members = await OrganizationStore().list_members(
                session, join.organization_id
            )
            people = {user.id: user for user, _member in members}
            admins = [
                user.email
                for user, member in members
                if member.role == ORGANIZATION_ADMIN_ROLE
            ]
            joiner = people.get(join.joiner_id) or await session.get(
                User, join.joiner_id
            )
            maker = people.get(join.maker_id) or await session.get(User, join.maker_id)
            name = organization.name
        link = self.dashboard_base_url.rstrip("/") + USERS_PATH
        recipients = {email.lower(): email for email in admins}
        await asyncio.gather(
            *(
                self._send_one(
                    join,
                    LinkJoinEmail(
                        to=to,
                        organization_name=name,
                        joiner=_person(joiner),
                        maker=_person(maker),
                        uses_remaining=uses_remaining,
                        users_link=link,
                    ),
                )
                for to in recipients.values()
            )
        )

    async def _send_one(self, join: LinkJoin, email: LinkJoinEmail) -> None:
        assert self.mailer is not None
        try:
            await self.mailer.send_link_join(email)
        except Exception:
            logger.exception(
                "User %s joined organization %s with invite link %s; the e-mail "
                "to one of its admins was not sent",
                join.joiner_id,
                join.organization_id,
                join.invitation_id,
            )
