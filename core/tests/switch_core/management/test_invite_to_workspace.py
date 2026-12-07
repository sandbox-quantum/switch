"""`invite_to_workspace`: an agent inviting someone to its owner's workspace.

Through the real bearer middleware and operations door, against Postgres; the
mail relay and the organization directory are stand-ins.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    AuditEvent,
    Client,
    Invitation,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.gateway.invite_mail import InviteEmail, InviteEmailFailed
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

    def __init__(self, *, takes_changes: bool) -> None:
        self.takes_changes = takes_changes

    def keeps_members_of(self, _organization: Organization) -> bool:
        return True

    def sends_changes_for(self, _organization: Organization) -> bool:
        return self.takes_changes


def _config(
    *,
    dashboard: str | None = DASHBOARD,
    deployment_kind: str = "self_hosted",
) -> SimpleNamespace:
    return SimpleNamespace(
        dashboard_base_url=dashboard,
        deployment_kind=deployment_kind,
        gateway_invite_emails_per_day=50,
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
    owner: User,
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
            user_id=owner.id,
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
            owner_id=owner.id,
            addressing_policy=addressing_policy_for(addressing),
        )
        session.add(agent)
        await session.commit()
        return agent.id, key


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
        actions = list(
            await session.scalars(
                select(AuditEvent.action).where(AuditEvent.target_id == invitation.id)
            )
        )
    assert actions == ["invitation.created"]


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
    assert response.json()["result"]["link"].startswith("http://localhost:5173/")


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

    assert response.status_code in (403, 409), response.text
    assert await _invitations(harness) == []


@pytest.mark.parametrize(
    ("org_admin", "takes_changes", "says"),
    [
        (False, True, "Ask an admin of your organization to invite them"),
        (True, True, "Open Invite people in Switch Console"),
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
