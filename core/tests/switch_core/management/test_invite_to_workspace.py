"""`invite_to_workspace`: an agent inviting someone to its owner's workspace.

Through the real bearer middleware and operations door, against Postgres; the
mail relay and the organization directory are stand-ins.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    CallerSession,
    call_context,
)
from switch_core.bridges.agent.operations.workspace_invites import invite_to_workspace
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSessionActivityItem,
    ApiKey,
    AuditEvent,
    Client,
    Invitation,
    Message,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.gateway.invite_mail import InviteEmail, InviteEmailFailed
from switch_core.tenant_context import tenant_scope
from tests.routing import make_room
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    build_harness,
)

DASHBOARD = "https://switch.example.com"


class _Mailer:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[InviteEmail] = []
        self.fail = fail

    async def send_invitation(self, email: InviteEmail) -> None:
        if self.fail:
            raise InviteEmailFailed("relay refused")
        self.sent.append(email)


class _Directory:
    """Keeps the members of every organization, as WorkOS does of a linked
    one; `takes_changes` is whether Switch can send it invitations."""

    identity_issuer = None

    def __init__(self, *, takes_changes: bool, administers: bool = True) -> None:
        self.takes_changes = takes_changes
        self.lists_admin = administers

    async def administers(
        self, _organization: Organization, _subject: str | None
    ) -> bool:
        return self.lists_admin

    def keeps_members_of(self, _organization: Organization) -> bool:
        return True

    def sends_changes_for(self, _organization: Organization) -> bool:
        return self.takes_changes


def _config(
    *,
    dashboard: str | None = DASHBOARD,
    deployment_kind: str = "self_hosted",
    emails_per_day: int = 50,
) -> SimpleNamespace:
    return SimpleNamespace(
        dashboard_base_url=dashboard,
        deployment_kind=deployment_kind,
        gateway_invite_emails_per_day=emails_per_day,
    )


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    harness.protocol.config = _config()  # type: ignore[assignment]
    harness.protocol.invite_mailer = None
    harness.protocol.organization_directory = None
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _person(harness: Harness, name: str, *, admin: bool) -> User:
    user = await add_member(harness.session_factory, name)
    if admin:
        async with harness.session_factory() as session:
            await session.execute(
                update(TenantMember)
                .where(TenantMember.user_id == user.id)
                .values(role="admin")
            )
            await session.commit()
    return user


async def _agent(
    harness: Harness,
    owner: User | None,
    name: str,
    *,
    addressing: str = "owner_and_owner_agents",
) -> tuple[str, str]:
    key = secrets.token_urlsafe(32)
    async with harness.session_factory() as session:
        client = Client(
            type="agent", transport_user_id=f"@{name}:test", display_name=name
        )
        api_key = ApiKey(
            type="agent",
            key_hash=hashlib.sha256(key.encode()).hexdigest(),
            encrypted_key="",
            label=name,
            user_id=owner.id if owner is not None else await _keyholder(session),
        )
        session.add_all([client, api_key])
        await session.flush()
        agent = Agent(
            name=name,
            description=name,
            agent_type="auto_session",
            connector_type="claude_code",
            integration_profile={"connection_model": "auto_session"},
            client_id=client.id,
            api_key_id=api_key.id,
            owner_id=owner.id if owner is not None else None,
            addressing_policy=addressing_policy_for(addressing),
        )
        session.add(agent)
        await session.commit()
        return agent.id, key


async def _keyholder(session: AsyncSession) -> str:
    """Someone to hold an ownerless agent's key, which needs a user."""
    user = User(name="keyholder", email="keyholder@example.invalid", role="user")
    session.add(user)
    await session.flush()
    return user.id


async def _invite(
    client: httpx.AsyncClient, agent_id: str, key: str, **args: Any
) -> httpx.Response:
    return await client.post(
        f"/agents/{agent_id}/ops/invite_to_workspace", json=args, headers=bearer(key)
    )


async def _invitations(harness: Harness) -> list[Invitation]:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        return list(await session.scalars(select(Invitation)))


async def _admins_buddy(harness: Harness, **kwargs: Any) -> tuple[str, str, User]:
    ada = await _person(harness, "ada", admin=True)
    agent_id, key = await _agent(harness, ada, "switch-buddy-ada", **kwargs)
    return agent_id, key, ada


async def test_a_link_for_anyone_who_has_it(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key, ada = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key, uses=5, expires_in_days=2)

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["link"].startswith(f"{DASHBOARD}/invite#token=")
    assert result["email"] is None
    assert result["email_delivery"] == "not_requested"
    assert result["role"] == "member"
    assert result["uses_remaining"] == 5
    assert result["link_opens_only_here"] is False
    [invitation] = await _invitations(harness)
    assert result["id"] == invitation.id
    assert invitation.created_by == ada.id
    assert invitation.role == "member"
    assert invitation.uses_remaining == 5
    # The link the agent got is the invitation's own: the token in it is what
    # the store resolves.
    token = result["link"].split("#token=", 1)[1]
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        resolved = await InvitationStore().get_by_token_hash(
            session, hashlib.sha256(token.encode()).hexdigest()
        )
    assert resolved is not None and resolved.id == invitation.id
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        events = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.target_id == invitation.id)
            )
        )
    assert [event.action for event in events] == ["invitation.created"]
    # The audit log says which agent asked, not only whose rights it used.
    assert events[0].actor_user_id == ada.id
    assert events[0].details["via_agent"] == {
        "id": agent_id,
        "name": "switch-buddy-ada",
    }


async def test_an_invitation_to_one_address_is_mailed_and_linked(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    mailer = _Mailer()
    harness.protocol.invite_mailer = mailer  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key, email="  Sam@Example.com ")

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["email"] == "sam@example.com"
    assert result["email_delivery"] == "sent"
    [sent] = mailer.sent
    assert sent.to == "sam@example.com"
    assert sent.link == result["link"]
    assert sent.inviter_name == "ada"


@pytest.mark.parametrize(
    ("mailer", "delivery"),
    [(None, "not_configured"), (_Mailer(fail=True), "failed")],
)
async def test_an_email_that_does_not_go_out_still_gives_the_link(
    harness: Harness,
    client: httpx.AsyncClient,
    mailer: _Mailer | None,
    delivery: str,
) -> None:
    harness.protocol.invite_mailer = mailer  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key, email="sam@example.com")

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["email_delivery"] == delivery
    assert result["link"].startswith(f"{DASHBOARD}/invite#token=")
    assert len(await _invitations(harness)) == 1


async def test_only_a_workspace_admins_agent_may_invite(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    bob = await _person(harness, "bob", admin=False)
    agent_id, key = await _agent(harness, bob, "switch-buddy-bob")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "Only a workspace admin can invite people" in response.text
    assert await _invitations(harness) == []


async def test_an_agent_others_may_address_may_not_invite(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """Security: anyone who can message an agent that answers others could
    otherwise have it hand out a way into the workspace with its admin
    owner's rights."""
    agent_id, key, _ = await _admins_buddy(harness, addressing="anyone")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "takes requests from people other than its owner" in response.text
    assert await _invitations(harness) == []


@pytest.mark.parametrize(
    "config",
    [
        _config(dashboard=None),
        _config(
            dashboard="http://localhost:5173", deployment_kind="managed_by_console"
        ),
        _config(
            dashboard="http://127.0.0.1:5173", deployment_kind="managed_by_console"
        ),
        _config(dashboard="http://[::1]:5173", deployment_kind="managed_by_console"),
        _config(dashboard="http://0.0.0.0:5173", deployment_kind="managed_by_console"),
        _config(dashboard="   "),
    ],
)
async def test_no_invitation_where_nobody_else_could_open_the_link(
    harness: Harness, client: httpx.AsyncClient, config: SimpleNamespace
) -> None:
    harness.protocol.config = config  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "no web address anyone else can open" in response.text
    assert await _invitations(harness) == []


async def test_a_self_hosted_server_on_localhost_still_invites(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """A developer's own server: the link works for them to try."""
    harness.protocol.config = _config(dashboard="http://localhost:5173")  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key)

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["link"].startswith("http://localhost:5173/")
    # Said, so the agent can tell its owner the link opens only there.
    assert result["link_opens_only_here"] is True


async def test_an_archived_workspace_takes_no_invitations(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key, _ = await _admins_buddy(harness)
    async with harness.session_factory() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == TENANT_ZERO_ID)
            .values(archived_at=harness.clock.now)
        )
        await session.commit()

    response = await _invite(client, agent_id, key)

    # Switch refuses an archived workspace's agents before the operation
    # runs, as it does every other request to it.
    assert response.status_code == 403, response.text
    assert "archived" in response.text
    assert await _invitations(harness) == []


@pytest.mark.parametrize(
    ("org_admin", "takes_changes", "says"),
    [
        (False, True, "Ask an admin of your organization to invite them"),
        (True, True, "open Invite people in Switch Console"),
        (True, False, "come from your organization's account settings"),
    ],
)
async def test_a_directory_organization_says_how_people_join_instead(
    harness: Harness,
    client: httpx.AsyncClient,
    org_admin: bool,
    takes_changes: bool,
    says: str,
) -> None:
    harness.protocol.organization_directory = _Directory(  # type: ignore[assignment]
        takes_changes=takes_changes
    )
    agent_id, key, ada = await _admins_buddy(harness)
    if org_admin:
        async with harness.session_factory() as session:
            session.add(
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID, user_id=ada.id, role="org_admin"
                )
            )
            await session.commit()

    response = await _invite(client, agent_id, key, email="sam@example.com")

    assert response.status_code == 403, response.text
    assert says in response.text
    assert await _invitations(harness) == []


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({"email": "not an address"}, "is not an e-mail address"),
        ({"email": "sam@example.com", "uses": 3}, "good for one use"),
        ({"expires_in_days": 0}, "expires_in_days"),
        ({"expires_in_days": 366}, "expires_in_days"),
        ({"uses": 0}, "`uses`"),
        ({"uses": 101}, "`uses`"),
        ({"uses": None}, "`uses` must be a whole number"),
        ({"uses": "3"}, "`uses` must be a whole number"),
        ({"uses": 2.5}, "`uses` must be a whole number"),
        ({"uses": True}, "`uses` must be a whole number"),
        ({"expires_in_days": None}, "`expires_in_days` must be a whole number"),
        ({"expires_in_days": "7"}, "`expires_in_days` must be a whole number"),
        ({"expires_in_days": False}, "`expires_in_days` must be a whole number"),
        ({"email": 42}, "`email` must be an e-mail address"),
    ],
)
async def test_bad_arguments_are_refused_before_anything_is_made(
    harness: Harness, client: httpx.AsyncClient, args: dict[str, Any], says: str
) -> None:
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key, **args)

    assert response.status_code == 400, response.text
    assert says in response.text
    assert await _invitations(harness) == []


async def test_the_daily_email_limit_is_answered_as_a_limit(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    harness.protocol.config = _config(emails_per_day=1)  # type: ignore[assignment]
    harness.protocol.invite_mailer = _Mailer()  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    first = await _invite(client, agent_id, key, email="sam@example.com")
    second = await _invite(client, agent_id, key, email="kim@example.com")

    assert first.status_code == 200, first.text
    assert second.status_code == 429, second.text
    assert "daily limit" in second.text
    # A link names no address, so the limit leaves it alone.
    link = await _invite(client, agent_id, key)
    assert link.status_code == 200, link.text
    assert len(await _invitations(harness)) == 2


async def test_an_agent_nobody_owns_may_not_invite(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key = await _agent(harness, None, "orphan", addressing="owner_only")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "has no owner" in response.text
    assert await _invitations(harness) == []


async def test_an_org_admins_agent_may_invite(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """An Org Admin administers the organization's workspaces without a
    workspace admin membership; where Switch keeps the organization's members
    (no directory), they invite as a workspace admin does."""
    olga = await _person(harness, "olga", admin=False)
    async with harness.session_factory() as session:
        session.add(
            OrganizationMember(
                organization_id=TENANT_ZERO_ID, user_id=olga.id, role="org_admin"
            )
        )
        await session.commit()
    agent_id, key = await _agent(harness, olga, "switch-buddy-olga")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 200, response.text


async def test_the_operators_agent_invites_on_record(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """The server's operator, in no admin role here, may invite as they may
    from the dashboard; the platform access is recorded."""
    async with harness.session_factory() as session:
        operator = User(name="op", email="op@example.invalid", role="admin")
        session.add(operator)
        await session.commit()
    agent_id, key = await _agent(harness, operator, "switch-buddy-op")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 200, response.text
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        recorded = list(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.action == "platform.access",
                    AuditEvent.target_id == agent_id,
                )
            )
        )
    assert [event.details["event"] for event in recorded] == ["agent_inviting"]


async def test_an_open_agent_of_the_owner_could_relay_so_it_is_refused(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """Security: buddy takes requests from its owner's agents. If one of
    those takes requests from anyone, anyone could ask it to have buddy
    invite them."""
    agent_id, key, ada = await _admins_buddy(harness)
    await _agent(harness, ada, "helpdesk", addressing="anyone")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "one of them, helpdesk, takes requests from other people" in response.text
    assert await _invitations(harness) == []


async def test_an_owner_only_agent_is_not_reached_through_an_open_one(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key, ada = await _admins_buddy(harness, addressing="owner_only")
    await _agent(harness, ada, "helpdesk", addressing="anyone")

    response = await _invite(client, agent_id, key)

    assert response.status_code == 200, response.text


async def _org_admins_buddy(harness: Harness, **directory: Any) -> tuple[str, str]:
    harness.protocol.organization_directory = _Directory(  # type: ignore[assignment]
        takes_changes=True, **directory
    )
    agent_id, key, ada = await _admins_buddy(harness)
    async with harness.session_factory() as session:
        session.add(
            OrganizationMember(
                organization_id=TENANT_ZERO_ID, user_id=ada.id, role="org_admin"
            )
        )
        await session.commit()
    return agent_id, key


async def test_an_org_admin_gets_an_organization_invite_link(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """Where the organization's directory keeps its members, a link is an
    organization invite link: redeeming it adds the person to the directory,
    and only an Org Admin the directory lists may make one."""
    agent_id, key = await _org_admins_buddy(harness)

    response = await _invite(client, agent_id, key, uses=5)

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["organization_link"] is True
    assert result["link"].startswith(f"{DASHBOARD}/invite#token=")
    assert result["uses_remaining"] == 5
    [invitation] = await _invitations(harness)
    assert invitation.id == result["id"]
    assert invitation.organization_link is True
    assert invitation.role == "member"
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        [event] = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.target_id == invitation.id)
            )
        )
    assert event.details["organization_link"] is True
    assert event.details["via_agent"]["id"] == agent_id


async def test_an_org_admin_the_directory_no_longer_lists_gets_no_link(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key = await _org_admins_buddy(harness, administers=False)

    response = await _invite(client, agent_id, key)

    assert response.status_code == 403, response.text
    assert "doesn't list you as an admin" in response.text
    assert await _invitations(harness) == []


@pytest.mark.parametrize(
    ("args", "says"),
    [({"uses": 51}, "at most 50 people"), ({"expires_in_days": 31}, "at most 30 days")],
)
async def test_an_organization_link_keeps_its_own_limits(
    harness: Harness, client: httpx.AsyncClient, args: dict[str, Any], says: str
) -> None:
    agent_id, key = await _org_admins_buddy(harness)

    response = await _invite(client, agent_id, key, **args)

    assert response.status_code == 400, response.text
    assert says in response.text
    assert await _invitations(harness) == []


async def test_invitations_mailed_at_once_still_keep_to_the_daily_limit(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """An agent asked to invite several people sends its invitations at
    once; each holds the workspace row while it counts, so they can't all
    read the same count and slip under the limit together."""
    harness.protocol.config = _config(emails_per_day=2)  # type: ignore[assignment]
    harness.protocol.invite_mailer = _Mailer()  # type: ignore[assignment]
    agent_id, key, _ = await _admins_buddy(harness)

    responses = await asyncio.gather(
        *(
            _invite(client, agent_id, key, email=f"person{n}@example.com")
            for n in range(6)
        )
    )

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 200, 429, 429, 429, 429], [r.text for r in responses]
    assert len(await _invitations(harness)) == 2


async def test_an_organization_link_can_be_kept_to_company_domains(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key = await _org_admins_buddy(harness)

    response = await _invite(
        client, agent_id, key, uses=5, allowed_domains=["@Acme.com", "acme.co.uk"]
    )

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["allowed_domains"] == ["acme.com", "acme.co.uk"]
    [invitation] = await _invitations(harness)
    assert invitation.allowed_domains == ["acme.com", "acme.co.uk"]


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({"allowed_domains": ["gmail.com"]}, "public email provider"),
        ({"allowed_domains": ["not a domain"]}, "is not an email domain"),
        ({"allowed_domains": "acme.com"}, "must be a list"),
        (
            {"allowed_domains": [f"d{n}.com" for n in range(11)]},
            "at most 10 domains",
        ),
        (
            {"allowed_domains": ["acme.com"], "email": "sam@acme.com"},
            "already limited",
        ),
    ],
)
async def test_bad_domain_limits_are_refused(
    harness: Harness, client: httpx.AsyncClient, args: dict[str, Any], says: str
) -> None:
    agent_id, key = await _org_admins_buddy(harness)

    response = await _invite(client, agent_id, key, **args)

    assert response.status_code == 400, response.text
    assert says in response.text
    assert await _invitations(harness) == []


async def test_a_workspace_link_cant_be_kept_to_domains(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    agent_id, key, _ = await _admins_buddy(harness)

    response = await _invite(client, agent_id, key, allowed_domains=["acme.com"])

    assert response.status_code == 400, response.text
    assert "can't be limited to e-mail domains" in response.text
    assert await _invitations(harness) == []


# ── Who asked: the turn the call is made from ────────────────────────────────


async def _member_client(harness: Harness, user: User) -> str:
    """`user` speaking in person in Switch: their member client's mxid."""
    mxid = f"@member-{user.name}-{secrets.token_hex(3)}:test"
    async with harness.session_factory() as session:
        session.add(
            Client(
                type="member",
                transport_user_id=mxid,
                display_name=user.name,
                user_id=user.id,
            )
        )
        await session.commit()
    return mxid


async def _said(harness: Harness, room_id: str, sender: str) -> str:
    event_id = f"$evt-{secrets.token_hex(6)}"
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await MessageStore().create(
            session,
            Message(
                room_id=room_id,
                transport_event_id=event_id,
                sender_id=sender,
                event_type="m.room.message",
                msgtype="m.text",
                body="invite them",
                content={"msgtype": "m.text", "body": "invite them"},
            ),
            [],
        )
        await session.commit()
    return event_id


async def _turn_under_way(
    harness: Harness,
    agent_id: str,
    session_id: str,
    room_id: str,
    asked: str,
    *steered: str,
    status: str = "running",
) -> None:
    now = datetime.now(UTC)
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        for item_id, kind, message_id in [
            ("turn", "turn", asked),
            *[(f"user-{i}", "user-message", m) for i, m in enumerate(steered)],
        ]:
            session.add(
                AgentSessionActivityItem(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=agent_id,
                    session_id=session_id,
                    turn_id="turn-1",
                    item_id=item_id,
                    kind=kind,
                    revision=1,
                    status=status if kind == "turn" else "completed",
                    title="",
                    text="",
                    room_id=room_id,
                    message_id=message_id,
                    delivery="steered" if kind == "user-message" else None,
                    occurred_at=now,
                )
            )
        await session.commit()


async def _invite_from(
    agent_id: str, caller: CallerSession | None, **args: Any
) -> dict[str, Any]:
    with (
        tenant_scope(TENANT_ZERO_ID),
        call_context(CallContext(agent_id=agent_id, session_key=None, session=caller)),
    ):
        return await invite_to_workspace(**args)


def _session(session_id: str, room_id: str) -> CallerSession:
    return CallerSession(
        id=session_id, host_id="", epoch="", room_id=room_id, placed_by_controller=False
    )


def _controller(room_id: str | None) -> CallerSession:
    return CallerSession(
        id="holder-1", host_id="", epoch="", room_id=room_id, placed_by_controller=True
    )


async def test_an_agent_others_may_address_invites_when_its_owner_asked(
    harness: Harness,
) -> None:
    """The request is the owner's own, so who else may address the agent
    doesn't matter."""
    agent_id, _key, ada = await _admins_buddy(harness, addressing="anyone")
    room = await make_room(harness.session_factory)
    asked = await _said(harness, room.id, await _member_client(harness, ada))
    await _turn_under_way(harness, agent_id, "s-1", room.id, asked)

    result = await _invite_from(agent_id, _session("s-1", room.id), uses=2)

    assert result["uses_remaining"] == 2
    assert len(await _invitations(harness)) == 1


async def test_someone_elses_request_is_refused_even_where_they_may_address_it(
    harness: Harness,
) -> None:
    agent_id, _key, _ada = await _admins_buddy(harness, addressing="anyone")
    bob = await _person(harness, "bob", admin=False)
    room = await make_room(harness.session_factory)
    asked = await _said(harness, room.id, await _member_client(harness, bob))
    await _turn_under_way(harness, agent_id, "s-1", room.id, asked)

    with pytest.raises(PermissionError, match="this request isn't only theirs"):
        await _invite_from(agent_id, _session("s-1", room.id))
    assert await _invitations(harness) == []


async def test_a_message_steered_into_the_owners_turn_by_someone_else_refuses_it(
    harness: Harness,
) -> None:
    """Security: a stranger's message sent into the owner's turn while it
    runs could be what asked."""
    agent_id, _key, ada = await _admins_buddy(harness, addressing="anyone")
    bob = await _person(harness, "bob", admin=False)
    room = await make_room(harness.session_factory)
    asked = await _said(harness, room.id, await _member_client(harness, ada))
    steered = await _said(harness, room.id, await _member_client(harness, bob))
    await _turn_under_way(harness, agent_id, "s-1", room.id, asked, steered)

    with pytest.raises(PermissionError, match="isn't only theirs"):
        await _invite_from(agent_id, _session("s-1", room.id))


async def test_someone_elses_request_is_refused_even_for_an_owner_only_agent(
    harness: Harness,
) -> None:
    """A message that reached an owner-only agent anyway (a policy changed
    since) still isn't the owner's."""
    agent_id, _key, _ada = await _admins_buddy(harness, addressing="owner_only")
    bob = await _person(harness, "bob", admin=False)
    room = await make_room(harness.session_factory)
    asked = await _said(harness, room.id, await _member_client(harness, bob))
    await _turn_under_way(harness, agent_id, "s-1", room.id, asked)

    with pytest.raises(PermissionError, match="isn't only theirs"):
        await _invite_from(agent_id, _session("s-1", room.id))


async def test_a_controller_run_agent_is_judged_by_every_turn_in_its_room(
    harness: Harness,
) -> None:
    """The controller keeps its sessions to itself: every turn under way in
    the calling room has to be the owner's, and a turn in another room
    doesn't count."""
    agent_id, _key, ada = await _admins_buddy(harness, addressing="anyone")
    bob = await _person(harness, "bob", admin=False)
    room, elsewhere = (
        await make_room(harness.session_factory, "here"),
        await make_room(harness.session_factory, "elsewhere"),
    )
    ada_mxid = await _member_client(harness, ada)
    await _turn_under_way(
        harness, agent_id, "s-1", room.id, await _said(harness, room.id, ada_mxid)
    )
    await _turn_under_way(
        harness,
        agent_id,
        "s-2",
        elsewhere.id,
        await _said(harness, elsewhere.id, await _member_client(harness, bob)),
    )

    assert (await _invite_from(agent_id, _controller(room.id)))["link"]
    with pytest.raises(PermissionError, match="isn't only theirs"):
        await _invite_from(agent_id, _controller(elsewhere.id))


async def test_without_a_turn_to_tell_an_open_agent_is_refused_as_before(
    harness: Harness,
) -> None:
    """No session named, no turn reported, or one long stale: Switch can't
    tell who asked, so the narrower rule decides."""
    agent_id, _key, ada = await _admins_buddy(harness, addressing="anyone")
    room = await make_room(harness.session_factory)
    asked = await _said(harness, room.id, await _member_client(harness, ada))
    await _turn_under_way(harness, agent_id, "s-old", room.id, asked)
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(AgentSessionActivityItem)
            .where(AgentSessionActivityItem.session_id == "s-old")
            .values(updated_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()

    for caller in (None, _session("s-none", room.id), _session("s-old", room.id)):
        with pytest.raises(PermissionError, match="couldn't confirm"):
            await _invite_from(agent_id, caller)
    with pytest.raises(PermissionError, match="couldn't confirm"):
        await _invite_from(agent_id, _controller(None))
