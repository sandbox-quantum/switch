"""`invite_to_workspace`: an agent inviting someone to its owner's workspace.

An assistant like switch-buddy is asked "invite Sam" or "give me a link for
the team". It makes the same invitation the dashboard and Switch Console's
Invite people make (`gateway/tenants.py`'s `mint_invitation`), so it is listed,
and revoked, in the same places, and hands back the link.

The agent acts as its owner, and only as far as its owner may: their workspace
role has to let them invite people (a workspace admin). The request has to be
its owner's own: every message the agent's turns under way answer
(`session_activity_items`; the calling session's, or every one in the
calling room for an agent its controller runs) sent by the owner in person. Otherwise anyone who
can message the agent could have it hand out a way into the workspace. When
that can't be told (a host that names no session, a turn not reported yet,
one no message started), the agent is held to the narrower rule instead: it
is refused if people other than its owner may address it, or if it takes
requests from its owner's agents while one of those takes requests from
anyone, which could pass a stranger's request on.

It invites Members only. Making an admin is left to a person in the
dashboard or Console, where they see what they are granting.

A workspace whose organization's members come from a directory (WorkOS)
takes no invitation of Switch's own. There an Org Admin's agent makes an
organization invite link instead (`gateway/organization_invite_links.py`),
the one way in that needs no sign-in of theirs: the directory's e-mailed
invitation is sent with the admin's own sign-in, which an agent does not
have, so an e-mail invitation is refused with what to do instead. So is
anything on a server nobody else can reach.
"""

from __future__ import annotations

import ipaddress
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.addressing import parse_policy
from switch_core.agent_exposure import others_can_address
from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.bridges.agent.operations.context import (
    caller_session,
    get_agent_id,
    get_protocol,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    Message,
    Organization,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import AddressingResolver
from switch_core.gateway.invite_mail import invite_link
from switch_core.gateway.organization_invite_links import (
    allowed_domains as organization_link_domains,
)
from switch_core.gateway.organization_invite_links import (
    mint_organization_invite_link,
)
from switch_core.gateway.schemas import (
    MAX_INVITATION_USES,
    MAX_ORGANIZATION_LINK_DOMAINS,
    MAX_ORGANIZATION_LINK_HOURS,
    MAX_ORGANIZATION_LINK_USES,
    Email,
    InvitationCreateRequest,
)
from switch_core.gateway.tenants import mint_invitation
from switch_core.platform_access import administers_on_record

#: The longest an agent-made invitation may stay open, in days: the same
#: bound the gateway keeps (a year), said in the unit people ask in.
MAX_EXPIRES_IN_DAYS = 365

_INVITATIONS = InvitationStore()

#: A turn still under way: the one a tool call is made from.
_TURN_UNDER_WAY = ("queued", "running")
#: A turn its host left under way this long unchanged is not one a call is
#: made from: the host died mid-turn.
TURN_STALE = timedelta(minutes=30)


class InvitationLimitReached(Exception):
    """The workspace has sent its daily share of invitation e-mails. Answered
    429, as the gateway answers it."""


@operation
async def invite_to_workspace(
    email: str | None = None,
    expires_in_days: int = 7,
    uses: int = 1,
    allowed_domains: list[str] | None = None,
) -> dict[str, Any]:
    """Invite someone to your owner's workspace as a Member, and get the link.

    Give `email` to invite one person: only someone signed in with that
    address can accept it, and Switch e-mails it to them when this server can
    send e-mail. Leave it out for a shareable link that anyone who has it can
    use, `uses` times. Either way you get the link back, to pass on when the
    e-mail did not go out or when they asked for a link. The link is a way
    into the workspace: give it only to your owner, in a private chat, never
    in a shared channel.

    The invitation is the same one the dashboard and Switch Console's Invite
    people make: it is listed, and revoked, there.

    Only for an owner who may invite people (a workspace admin: see
    `get_my_context`'s `person.workspace_admin`), and only when your owner
    asked for it themselves: every message you are answering in this turn
    is theirs. Asked by anyone else, it is refused, even if your owner lets
    them talk to you. Where Switch can't tell who asked, it is allowed only
    for an agent that nobody but its owner and their agents may address,
    where none of those agents takes requests from anyone else either.

    Where the workspace's organization keeps its members in its directory,
    only an Org Admin's agent may invite, and only with a link (at most 50
    people and 30 days): an organization invite link, which adds whoever
    uses it to the organization. An e-mail invitation there is refused, with
    a sentence to pass on. So is any invitation where this server has no web
    address others can open, or where the workspace is archived.

    Args:
        email: The address to invite, or omit for a shareable link.
        expires_in_days: How long the invitation stays open, 1 to 365.
            Default 7. The invitation expires, not the membership: whoever
            joins stays until an admin removes them.
        uses: How many people may join with a shareable link, from 1 up to
            the server's limit. Default 1. Must be 1 for an `email`
            invitation.
        allowed_domains: Only for an organization invite link: the e-mail
            domains it is good for (e.g. ["acme.com"]), up to 10, never a
            public provider's. Omit for any verified address.

    Returns:
        {id, link, email, email_delivery, role, expires_at, uses_remaining,
        workspace, organization_link, link_opens_only_here,
        allowed_domains}. `id` is the invitation's, as Invite
        people lists it. `email_delivery` is "sent" (Switch e-mailed it),
        "not_configured" (this server sends no e-mail: pass the link on),
        "failed" (the e-mail did not go out: pass the link on) or
        "not_requested" (a shareable link). `role` is always "member".
        `workspace` is the workspace's name. `organization_link` is true
        for an organization invite link. `link_opens_only_here` is true when
        the link names this server's own computer (localhost), so only
        someone on that computer can open it: say so when you pass it on.
        `allowed_domains` is what the link is limited to, or null.
    """
    _require_whole_number("expires_in_days", expires_in_days)
    _require_whole_number("uses", uses)
    if email is not None:
        if not isinstance(email, str):
            raise ValueError("`email` must be an e-mail address, or left out.")
        try:
            email = TypeAdapter(Email).validate_python(email)
        except ValidationError:
            raise ValueError(f"{email!r} is not an e-mail address.") from None
        if uses != 1:
            raise ValueError(
                "An invitation to one e-mail address is good for one use; leave "
                "out `uses`, or leave out `email` for a shareable link."
            )
    if not 1 <= expires_in_days <= MAX_EXPIRES_IN_DAYS:
        raise ValueError(f"`expires_in_days` must be from 1 to {MAX_EXPIRES_IN_DAYS}.")
    if not 1 <= uses <= MAX_INVITATION_USES:
        raise ValueError(f"`uses` must be from 1 to {MAX_INVITATION_USES}.")
    if allowed_domains is not None:
        if not isinstance(allowed_domains, list) or not all(
            isinstance(domain, str) for domain in allowed_domains
        ):
            raise ValueError("`allowed_domains` must be a list of e-mail domains.")
        if len(allowed_domains) > MAX_ORGANIZATION_LINK_DOMAINS:
            raise ValueError(
                f"`allowed_domains` takes at most {MAX_ORGANIZATION_LINK_DOMAINS} "
                "domains."
            )
        if email is not None:
            raise ValueError(
                "`allowed_domains` limits a link; an invitation to one e-mail "
                "address is already limited to it."
            )
        try:
            domains = organization_link_domains(allowed_domains)
        except HTTPException as error:
            raise ValueError(str(error.detail)) from error
    else:
        domains = None

    protocol = get_protocol()
    dashboard = (protocol.config.dashboard_base_url or "").strip() or None
    # Switch Console running the server on the person's own computer: the
    # link names that computer, which nobody else can open. Anyone else's
    # server on a loopback address is a developer's, trying it themselves.
    on_their_computer = (
        protocol.config.deployment_kind == "managed_by_console"
        and dashboard is not None
        and _only_here(dashboard)
    )
    if not dashboard or on_their_computer:
        raise PermissionError(
            "This Switch server has no web address anyone else can open, so an "
            "invitation link would not work for them. To work with other "
            "people, the workspace needs a server they can reach, such as "
            "Switch Cloud."
        )

    tenant_id = require_tenant_id()
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await protocol.agent_store.get(session, get_agent_id())
        if agent is None:
            raise ValueError(f"Unknown agent: {get_agent_id()}")
        owner_id = await acting_owner_id(session, agent)
        owner = await session.get(User, owner_id) if owner_id is not None else None
        if owner is None:
            raise PermissionError(
                f"Agent {agent.name} has no owner to invite people for."
            )
        asker = await _turn_asker(session, agent, owner.id)
        if asker == "someone else":
            raise PermissionError(
                f"Only {owner.name}, who owns {agent.name}, can have it invite "
                "people to the workspace, and this request isn't only theirs: "
                "someone else's message is part of it. Ask them to ask for the "
                "invitation themselves, or to invite people from Switch "
                "Console's Invite people."
            )
        if asker == "unknown" and await others_can_address(session, agent):
            raise PermissionError(
                f"Agent {agent.name} takes requests from people other than its "
                "owner, and Switch couldn't confirm this request is its "
                "owner's, so it may not invite people to the workspace: anyone "
                "who can message it could hand out a way in. Its owner can ask "
                "again in a new message, invite people from Switch Console's "
                "Invite people, or make the agent answer only them."
            )
        relay = (
            await _open_agent_it_answers(protocol, session, agent)
            if asker == "unknown"
            else None
        )
        if relay is not None:
            raise PermissionError(
                f"Agent {agent.name} takes requests from its owner's other "
                f"agents, and one of them, {relay}, takes requests from other "
                "people, who could ask it to have this agent hand out a way "
                f"in. Make {relay} answer only its owner (or its owner and "
                f"their agents), or make {agent.name} answer only its owner, "
                "then try again. Its owner can also invite people from Switch "
                "Console's Invite people."
            )
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None:
            raise ValueError("That workspace doesn't exist.")
        workspace_name = tenant.name
        organization = await _directory_organization(
            protocol, session, tenant, owner, email
        )
        if organization is None and domains is not None:
            raise ValueError(
                f"{workspace_name}'s own invite links can't be limited to e-mail "
                "domains; leave out `allowed_domains`. (Only an organization "
                "whose members come from its directory has links that can.)"
            )
        if organization is not None:
            if uses > MAX_ORGANIZATION_LINK_USES:
                raise ValueError(
                    f"An invite link to {organization.name} is good for at most "
                    f"{MAX_ORGANIZATION_LINK_USES} people."
                )
            if expires_in_days * 24 > MAX_ORGANIZATION_LINK_HOURS:
                raise ValueError(
                    f"An invite link to {organization.name} lasts at most "
                    f"{MAX_ORGANIZATION_LINK_HOURS // 24} days."
                )
            # Set: an organization comes back only where a directory keeps it.
            directory = protocol.organization_directory
            assert directory is not None
            issuer = directory.identity_issuer
            subject = (
                None
                if issuer is None
                else await protocol.user_store.oidc_subject(session, owner.id, issuer)
            )
    if organization is not None:
        assert directory is not None
        # Outside the workspace's session: it holds no connection while the
        # directory is asked whether the owner administers the organization.
        try:
            invitation, token = await mint_organization_invite_link(
                protocol.session_factory,
                directory,
                _INVITATIONS,
                organization,
                owner,
                subject,
                expires_in_hours=expires_in_days * 24,
                uses_remaining=uses,
                allowed_domains=domains,
                via_agent=agent,
            )
        except HTTPException as error:
            raise PermissionError(str(error.detail)) from error
        return {
            "id": invitation.id,
            "link": invite_link(dashboard, token),
            "email": None,
            "email_delivery": "not_requested",
            "role": "member",
            "expires_at": invitation.expires_at,
            "uses_remaining": invitation.uses_remaining,
            "workspace": workspace_name,
            "organization_link": True,
            "link_opens_only_here": _only_here(dashboard),
            "allowed_domains": invitation.allowed_domains,
        }

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        if not await administers_on_record(
            session,
            protocol.session_factory,
            protocol.user_store,
            owner,
            target_type="agent",
            target_id=agent.id,
            details={"event": "agent_inviting"},
        ):
            raise PermissionError(
                f"Only a workspace admin can invite people to {tenant.name}, "
                f"and {owner.name} is not one. Ask an admin of the workspace to "
                "invite them."
            )
        request = InvitationCreateRequest(
            role="member",
            email=email,
            expires_in_hours=expires_in_days * 24,
            uses_remaining=uses,
        )
        try:
            created = await mint_invitation(
                session,
                _INVITATIONS,
                protocol.config,
                protocol.invite_mailer,
                tenant_id,
                request,
                actor=owner,
                via_agent=agent,
            )
        except HTTPException as error:
            # The gateway's refusals say in their detail what to pass on.
            if error.status_code == 429:
                raise InvitationLimitReached(str(error.detail)) from error
            raise PermissionError(str(error.detail)) from error

    return {
        "id": created.id,
        "link": invite_link(dashboard, created.token),
        "email": created.email,
        "email_delivery": created.email_delivery,
        "role": created.role,
        "expires_at": created.expires_at,
        "uses_remaining": created.uses_remaining,
        "workspace": workspace_name,
        "organization_link": False,
        "link_opens_only_here": _only_here(dashboard),
        "allowed_domains": None,
    }


async def _turn_asker(session: AsyncSession, agent: Agent, owner_id: str) -> str:
    """Who asked for this call, from the agent's turns under way that it can
    come from: the calling session's, or, for an agent its controller runs
    (which keeps its sessions to itself), every one in the room the call
    names. "owner" when every message those turns answer (the ones that
    started them, and any sent into them since) is the owner's own, "someone
    else" when any is not, "unknown" when that can't be told: no session or
    room named, no turn reported for it yet, or one no message started.

    A turn left under way for `TURN_STALE` is a host that died mid-turn
    (`session_activity`'s orphan sweep ends it), not one this call is from."""
    caller = caller_session()
    if caller is None:
        return "unknown"
    rows = AgentSessionActivityItem
    tenant_id = require_tenant_id()
    if caller.placed_by_controller:
        if caller.room_id is None:
            return "unknown"
        scope = rows.room_id == caller.room_id
    else:
        scope = rows.session_id == caller.id
    turns = (
        await session.execute(
            select(rows.session_id, rows.turn_id).where(
                rows.tenant_id == tenant_id,
                rows.agent_id == agent.id,
                rows.kind == "turn",
                rows.status.in_(_TURN_UNDER_WAY),
                rows.updated_at > func.now() - TURN_STALE,
                scope,
            )
        )
    ).all()
    if not turns:
        return "unknown"
    message_ids = set(
        await session.scalars(
            select(rows.message_id).where(
                rows.tenant_id == tenant_id,
                rows.agent_id == agent.id,
                tuple_(rows.session_id, rows.turn_id).in_(
                    [(session_id, turn_id) for session_id, turn_id in turns]
                ),
                rows.kind.in_(("turn", "user-message")),
                rows.message_id.is_not(None),
            )
        )
    )
    if not message_ids:
        return "unknown"
    messages = (
        await session.execute(
            select(Message.sender_id, Message.content).where(
                Message.transport_event_id.in_(message_ids)
            )
        )
    ).all()
    if len(messages) != len(message_ids):
        return "unknown"
    resolver = AddressingResolver(
        room_store=RoomStore(),
        room_role_store=RoomRoleStore(),
        client_store=ClientStore(),
        agent_store=AgentStore(),
        external_user_store=ExternalUserStore(),
        live_connection_ids=set,
    )
    for sender_id, content in messages:
        principal = await resolver.resolve_sender(session, sender_id, content)
        if principal is None:
            return "someone else"
        if principal.kind == "platform":
            if principal.on_behalf_of != owner_id:
                return "someone else"
        elif principal.kind == "agent" or principal.user_ids != [owner_id]:
            return "someone else"
    return "owner"


async def _open_agent_it_answers(
    protocol: Any, session: Any, agent: Agent
) -> str | None:
    """The name of one of the owner's other agents that people other than
    the owner may address, when `agent` takes requests from the owner's
    agents: a way for anyone who can message that one to have `agent` act
    with its owner's rights. None when there is no such way."""
    policy = parse_policy(agent.addressing_policy)
    admits_agents = any(rule.owner_agents or rule.agents != [] for rule in policy.rules)
    if not admits_agents or agent.owner_id is None:
        return None
    for other in await protocol.agent_store.get_by_owner(session, agent.owner_id):
        if other.id != agent.id and await others_can_address(session, other):
            return str(other.name)
    return None


async def _directory_organization(
    protocol: Any, session: AsyncSession, tenant: Tenant, owner: User, email: str | None
) -> Organization | None:
    """The workspace's organization when its directory keeps its members and
    the owner, one of its Org Admins, asked for a link: what an organization
    invite link is made for. None where the workspace takes its own
    invitations. Refuses anything else there, saying, as Switch Console's
    Invite people does, what the owner can do instead."""
    directory = protocol.organization_directory
    if directory is None or tenant.organization_id is None:
        return None
    organization = await session.get(Organization, tenant.organization_id)
    if organization is None or not directory.keeps_members_of(organization):
        return None
    role = await protocol.user_store.organization_role(session, tenant.id, owner.id)
    if role != ORGANIZATION_ADMIN_ROLE:
        raise PermissionError(
            f"People join {organization.name} through an invitation from one of "
            "its Org Admins. Ask an admin of your organization to invite them."
        )
    if email is None:
        return organization
    if directory.sends_changes_for(organization):
        raise PermissionError(
            f"{organization.name} invites one person by an e-mail sent from its "
            "organization account, which needs your own sign-in: open Invite "
            "people in Switch Console and enter their e-mail address. Or leave "
            "out the e-mail address for an invite link to pass on."
        )
    raise PermissionError(
        f"{organization.name}'s people come from your organization's account "
        "settings: add them there and they will show up in Switch shortly. Or "
        "leave out the e-mail address for an invite link to pass on."
    )


def _only_here(url: str) -> bool:
    """Whether `url` points at this computer only (localhost, a loopback
    address), so nobody else could open a link on it."""
    host = urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _require_whole_number(name: str, value: object) -> None:
    """Refuse what JSON can carry that is not a whole number: null, a
    string, a fraction, or true and false, which Python counts as 1 and 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"`{name}` must be a whole number.")
