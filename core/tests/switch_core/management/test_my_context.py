"""`get_my_context`: what an agent learns about the person it works for, and
how their Switch is set up; and `set_agent_service` / `remove_agent_service`,
an agent giving its owner's other agents services or taking them away. Through the real bearer middleware and operations
door, against Postgres; the bridges and the messaging apps the server offers
are stand-ins.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    MessagingInstall,
    ServiceConnection,
    ServiceGrant,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import KNOWN_FEATURE_FLAGS, SWITCH_CLOUD
from tests.switch_core.connections.github_seed import (
    INSTALLATION_ID,
    REPOSITORY_ID,
    connect_github,
)
from tests.switch_core.management.harness import (
    TEST_KEYRING,
    Harness,
    add_member,
    bearer,
    build_harness,
)
from tests.switch_core.management.test_agent_operations import OwnersDesk, desk

# Re-exported so pytest finds the fixture the owner confirms a grant at.
__all__ = ["desk"]


class _Lifecycle:
    def get_registered_types(self) -> list[str]:
        return ["discord", "slack"]

    def supports_channel_creation(self, _platform: str) -> bool:
        return True

    def supports_private_channels(self, _platform: str) -> bool:
        return False

    def typed_commands(self, bridge_type, connection_config):
        return {}

    def channel_creation_blocker(self, _platform: str, _config: object) -> None:
        return None


class _Installer:
    installs_by_claim = False


class _Installs:
    """This server offers the Switch app for Slack, and nothing else."""

    def platforms(self) -> list[str]:
        return ["slack"]

    def installer(self, _platform: str) -> _Installer:
        return _Installer()


def _config(
    *, cloud: bool = False, managed_by_console: bool = False
) -> SimpleNamespace:
    return SimpleNamespace(
        keyring=TEST_KEYRING,
        third_party_avatars_enabled=True,
        feature_flags={
            key: key == SWITCH_CLOUD and cloud for key in KNOWN_FEATURE_FLAGS
        },
        managed_by_console=managed_by_console,
        deployment_kind=(
            "switch_cloud"
            if cloud
            else "managed_by_console"
            if managed_by_console
            else "self_hosted"
        ),
    )


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    protocol = harness.protocol
    protocol.config = _config()  # type: ignore[assignment]
    protocol.collab_lifecycle = _Lifecycle()  # type: ignore[assignment]
    protocol.bridge_store = CollaborationBridgeStore()
    protocol.external_user_store = ExternalUserStore()
    protocol.install_service = _Installs()  # type: ignore[assignment]
    previous = op_context._protocol
    op_context.init_operations_protocol(protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _agent(
    session: AsyncSession,
    owner: User,
    name: str,
    *,
    can_manage_agents: bool = False,
    addressing: str = "owner_only",
    known_agent_type: str | None = "claude-code",
) -> tuple[Agent, str]:
    key = secrets.token_urlsafe(32)
    client = Client(type="agent", transport_user_id=f"@{name}:test", display_name=name)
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
        can_manage_agents=can_manage_agents,
        addressing_policy=addressing_policy_for(addressing),
        metadata_={"known_agent_type": known_agent_type} if known_agent_type else {},
    )
    session.add(agent)
    await session.flush()
    return agent, key


async def _context(
    client: httpx.AsyncClient, agent_id: str, key: str
) -> dict[str, Any]:
    response = await client.post(
        f"/agents/{agent_id}/ops/get_my_context", json={}, headers=bearer(key)
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def _setup(harness: Harness) -> tuple[str, str, str]:
    """Ada, a member, with her buddy and a reviewer; a Slack workspace added
    with the Switch app, her account on it linked and confirmed; a Discord
    server someone pasted tokens for, where she has started linking her
    account but not confirmed it. Returns the buddy's id and key, and Ada's
    id."""
    ada = await add_member(harness.session_factory, "ada")
    async with harness.session_factory() as session:
        buddy, key = await _agent(
            session, ada, "switch-buddy-ada", can_manage_agents=True
        )
        await _agent(session, ada, "reviewer", addressing="anyone")
        bridge_clients = [
            Client(
                type="bridge",
                transport_user_id=f"@{name}-bridge:test",
                display_name=name,
            )
            for name in ("slack", "discord")
        ]
        session.add_all(bridge_clients)
        await session.flush()
        slack = CollaborationBridge(
            type="slack",
            display_name="Acme Slack",
            status="active",
            is_default=True,
            client_id=bridge_clients[0].id,
        )
        discord = CollaborationBridge(
            type="discord",
            display_name="Acme Discord",
            status="active",
            client_id=bridge_clients[1].id,
        )
        session.add_all([slack, discord])
        await session.flush()
        session.add(
            MessagingInstall(
                platform="slack",
                external_workspace_id="T1",
                scopes="chat:write",
                status="active",
                installed_by_user_id=ada.id,
                bridge_id=slack.id,
            )
        )
        account = Client(
            type="external_user",
            transport_user_id="@slack-ada:test",
            display_name="ada",
        )
        session.add(account)
        await session.flush()
        identity = ExternalUser(
            bridge_id=slack.id,
            external_user_id="U1",
            external_username="ada",
            client_id=account.id,
        )
        session.add(identity)
        discord_account = Client(
            type="external_user",
            transport_user_id="@discord-ada:test",
            display_name="ada",
        )
        session.add(discord_account)
        await session.flush()
        discord_identity = ExternalUser(
            bridge_id=discord.id,
            external_user_id="D1",
            external_username="ada-on-discord",
            client_id=discord_account.id,
        )
        session.add(discord_identity)
        await session.flush()
        store = ExternalUserStore()
        request = await store.request_link(
            session, identity, ada.id, requested_by_user_id=ada.id
        )
        await store.confirm_link_request(session, request)
        await store.request_link(
            session, discord_identity, ada.id, requested_by_user_id=ada.id
        )
        await session.commit()
        return buddy.id, key, ada.id


async def test_it_says_who_it_works_for_and_where(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)

    context = await _context(client, buddy_id, key)

    assert context["you"] == {
        "name": "switch-buddy-ada",
        "can_manage_agents": True,
        "grants": [],
    }
    assert context["person"] == {
        "name": "ada",
        "email": "ada@example.invalid",
        "workspace_role": "member",
        "workspace_admin": False,
        "runs_server": False,
    }
    assert context["workspace"]["id"] == TENANT_ZERO_ID
    assert context["workspace"]["members"] == 1
    assert context["server"]["kind"] == "self_hosted"


async def test_it_shows_no_machines_where_agent_management_isnt_on(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Security (workspace gates v3): `get_my_context` reads machines through `management_port()`, which a workspace
    off `management_tenant_ids` sees as off, so it shows none, as on a server without agent management."""
    allowed: list[str] = [TENANT_ZERO_ID]
    harness = build_harness(session_factory, workspace_allowed=lambda t: t in allowed)
    protocol = harness.protocol
    protocol.config = _config()  # type: ignore[assignment]
    protocol.collab_lifecycle = _Lifecycle()  # type: ignore[assignment]
    protocol.bridge_store = CollaborationBridgeStore()
    protocol.external_user_store = ExternalUserStore()
    protocol.install_service = _Installs()  # type: ignore[assignment]
    previous = op_context._protocol
    op_context.init_operations_protocol(protocol)
    try:
        buddy_id, key, _ = await _setup(harness)
        async with harness.client() as client:
            on = await _context(client, buddy_id, key)
            allowed.clear()
            off = await _context(client, buddy_id, key)
    finally:
        op_context._protocol = previous
    assert on["machines"] is not None
    assert off["machines"] is None


async def test_it_says_how_messaging_apps_are_and_would_be_set_up(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)

    apps = (await _context(client, buddy_id, key))["messaging_apps"]
    async with harness.session_factory() as session:
        bridge_ids = {
            bridge.type: bridge.id
            for bridge in await session.scalars(select(CollaborationBridge))
        }

    assert sorted(apps["connected"], key=lambda app: app["platform"]) == [
        {
            "id": bridge_ids["discord"],
            "platform": "discord",
            "name": "Acme Discord",
            "status": "active",
            "is_default": False,
            "installed_with": "own_app",
            "your_account_linked": False,
            "your_account_link": "pending",
            "your_usernames": [],
        },
        {
            "id": bridge_ids["slack"],
            "platform": "slack",
            "name": "Acme Slack",
            "status": "active",
            "is_default": True,
            "installed_with": "official_app",
            "your_account_linked": True,
            "your_account_link": "verified",
            "your_usernames": ["ada"],
        },
    ]
    assert [
        (entry["platform"], entry["path"], entry["who"]) for entry in apps["how_to_add"]
    ] == [
        ("discord", "own_app", "admins"),
        ("slack", "official_app", "admins"),
    ]


async def _another_workspace_with_a_bridge(harness: Harness) -> str:
    """A second workspace with a Slack bridge of its own; returns its id.

    The suite connects as the owner, which row-level security exempts, so
    only the store's own tenant filter keeps this bridge out of Ada's
    workspace's answers."""
    async with harness.session_factory() as session:
        session.add(Tenant(id="tenant-other", slug="other", name="Other"))
        await session.commit()
    await add_member(harness.session_factory, "other-member", "tenant-other")
    async with tenant_session(harness.session_factory, "tenant-other") as session:
        client = Client(
            type="bridge",
            transport_user_id="@other-slack-bridge:test",
            display_name="other slack",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Other Workspace Slack",
            status="active",
            is_default=True,
            client_id=client.id,
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


async def test_it_lists_only_its_own_workspaces_messaging_apps(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)
    other_bridge_id = await _another_workspace_with_a_bridge(harness)

    context = await _context(client, buddy_id, key)
    apps = context["messaging_apps"]

    assert context["workspace"]["members"] == 1
    assert sorted(app["name"] for app in apps["connected"]) == [
        "Acme Discord",
        "Acme Slack",
    ]
    assert other_bridge_id not in {app["id"] for app in apps["connected"]}


async def test_list_bridges_lists_only_its_own_workspaces_bridges(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)
    other_bridge_id = await _another_workspace_with_a_bridge(harness)

    response = await client.post(
        f"/agents/{buddy_id}/ops/list_bridges", json={}, headers=bearer(key)
    )

    assert response.status_code == 200, response.text
    bridges = response.json()["result"]
    assert sorted(b["display_name"] for b in bridges) == [
        "Acme Discord",
        "Acme Slack",
    ]
    assert other_bridge_id not in {b["id"] for b in bridges}


async def test_a_link_from_before_confirmation_reads_as_unverified(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, ada_id = await _setup(harness)
    async with harness.session_factory() as session:
        await session.execute(
            update(ExternalUserClaim)
            .where(ExternalUserClaim.user_id == ada_id)
            .values(verified_at=None)
        )
        await session.commit()

    apps = (await _context(client, buddy_id, key))["messaging_apps"]["connected"]

    slack = next(app for app in apps if app["platform"] == "slack")
    assert slack["your_account_linked"] is True
    assert slack["your_account_link"] == "unverified"


async def test_it_lists_only_the_persons_own_agents(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)
    someone = await add_member(harness.session_factory, "bob")
    async with harness.session_factory() as session:
        await _agent(session, someone, "bobs-agent")
        await session.commit()

    agents = (await _context(client, buddy_id, key))["agents"]

    assert {agent["name"]: agent["who_can_talk"] for agent in agents} == {
        "switch-buddy-ada": "owner_only",
        "reviewer": "anyone",
    }


async def test_an_agent_that_may_manage_agents_sees_machines(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)

    context = await _context(client, buddy_id, key)

    assert context["machines"] == []
    assert {agent["name"]: agent["managed"] for agent in context["agents"]} == {
        "switch-buddy-ada": None,
        "reviewer": None,
    }


async def test_an_agent_that_may_not_manage_agents_sees_no_machines(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    buddy_id, key, _ = await _setup(harness)
    async with harness.session_factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == buddy_id).values(can_manage_agents=False)
        )
        await session.commit()

    context = await _context(client, buddy_id, key)

    assert context["you"] == {
        "name": "switch-buddy-ada",
        "can_manage_agents": False,
        "grants": [],
    }
    assert "machines" not in context
    assert all("managed" not in agent for agent in context["agents"])
    assert {agent["name"] for agent in context["agents"]} == {
        "switch-buddy-ada",
        "reviewer",
    }
    assert context["person"]["name"] == "ada"


async def test_an_admin_is_told_so(harness: Harness, client: httpx.AsyncClient) -> None:
    buddy_id, key, ada_id = await _setup(harness)
    async with harness.session_factory() as session:
        membership = await session.get(TenantMember, (TENANT_ZERO_ID, ada_id))
        assert membership is not None
        membership.role = "admin"
        await session.commit()

    person = (await _context(client, buddy_id, key))["person"]

    assert person["workspace_role"] == "admin"
    assert person["workspace_admin"] is True


@pytest.mark.parametrize(
    ("config", "kind"),
    [
        (_config(cloud=True), "switch_cloud"),
        (_config(managed_by_console=True), "managed_by_console"),
    ],
)
async def test_it_tells_the_kind_of_server_apart(
    harness: Harness, client: httpx.AsyncClient, config: SimpleNamespace, kind: str
) -> None:
    buddy_id, key, _ = await _setup(harness)
    harness.protocol.config = config  # type: ignore[assignment]

    assert (await _context(client, buddy_id, key))["server"]["kind"] == kind


GITHUB_REACH = {"installation_id": INSTALLATION_ID, "repository_ids": [REPOSITORY_ID]}


async def _op(
    client: httpx.AsyncClient, agent_id: str, key: str, name: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/agents/{agent_id}/ops/{name}", json=body, headers=bearer(key)
    )


async def _grants(harness: Harness, agent_name: str) -> list[tuple[str, str]]:
    async with harness.session_factory() as session:
        agent = (
            await session.execute(select(Agent).where(Agent.name == agent_name))
        ).scalar_one()
        rows = await session.scalars(
            select(ServiceGrant).where(ServiceGrant.agent_id == agent.id)
        )
        return [(grant.service, grant.access) for grant in rows]


def _service(context: dict[str, Any], slug: str) -> dict[str, Any]:
    return next(entry for entry in context["services"] if entry["slug"] == slug)


async def test_a_service_off_in_the_workspace_is_not_available(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    harness.protocol.service_broker = ServiceBroker(
        session_factory=harness.session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"github": harness.vendor},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=True,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    buddy_id, key, ada_id = await _setup(harness)

    async def switch(enabled: bool) -> dict[str, Any]:
        async with harness.session_factory() as session:
            await WorkspaceServiceStore().set_enabled(
                session, "github", enabled, ada_id
            )
            await session.commit()
        return _service(await _context(client, buddy_id, key), "github")

    on = await switch(True)
    assert (on["available"], on["workspace_enabled"]) == (True, True)

    off = await switch(False)
    assert (off["available"], off["workspace_enabled"]) == (False, False)
    # The server itself has GitHub set up: only the workspace's switch is off.
    assert (off["unavailable_reason"], off["unavailable_code"]) == (None, None)


async def test_a_replaced_service_is_not_offered_to_connect(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    harness.protocol.service_broker = ServiceBroker(
        session_factory=harness.session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"github": harness.vendor},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=True,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    buddy_id, key, _ = await _setup(harness)

    context = await _context(client, buddy_id, key)

    slugs = {entry["slug"] for entry in context["services"]}
    assert "google-workspace" not in slugs
    assert "google-docs" in slugs
    assert _service(context, "google-docs")["replaced_by"] == []


async def test_a_connection_through_a_replaced_app_needs_reconnecting(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """As the person's own Connectors page shows it, though the row is
    active until something asks for a token: an agent told "active" would
    offer to give it to an agent, and fail."""
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)
    async with harness.session_factory() as session:
        await connect_github(session, ada_id, TEST_KEYRING)
        await session.execute(
            update(ServiceConnection)
            .where(ServiceConnection.user_id == ada_id)
            .values(oauth_client_id="old-client")
        )
        await session.commit()
    harness.vendor.client_id = "new-client"

    github = _service(await _context(client, buddy_id, key), "github")

    assert github["connection"] == "needs_reauthorization"


async def test_it_says_which_access_a_grant_of_each_service_may_ask_for(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """Only a service Switch mints a token for takes a level, and only on a
    sign-in: everything else is on or off, and offering "read only" there
    is offering a grant that will be refused."""
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)

    async def levels(slug: str) -> tuple[list[str], str | None]:
        entry = _service(await _context(client, buddy_id, key), slug)
        return entry["access_levels"], entry["on_or_off_gives"]

    assert await levels("github") == (["read", "write"], None)
    assert await levels("google-docs") == ([], None)

    async with harness.session_factory() as session:
        await connect_github(session, ada_id, TEST_KEYRING)
        await session.commit()
    assert await levels("github") == (["read", "write"], None)

    async with harness.session_factory() as session:
        await session.execute(
            update(ServiceConnection)
            .where(ServiceConnection.user_id == ada_id)
            .values(consent="read")
        )
        await session.commit()
    assert await levels("github") == (["read"], None)

    async with harness.session_factory() as session:
        await session.execute(
            update(ServiceConnection)
            .where(ServiceConnection.user_id == ada_id)
            .values(method="token", consent="write")
        )
        await session.commit()
    assert await levels("github") == ([], "credential")


async def test_it_tells_an_agent_what_it_was_granted(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """So "which repositories can you reach?" is one read, not a guess."""
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)
    async with harness.session_factory() as session:
        await connect_github(session, ada_id, TEST_KEYRING)
        await ServiceConnectionStore().save_grant(
            session,
            agent_id=buddy_id,
            owner_id=ada_id,
            service="github",
            access="write",
            tool_mode="deny",
            tools=[],
            resources={
                "installation_id": 456,
                "repository_ids": [789],
                "repository_names": ["example-org/app"],
            },
            chosen_resources={},
            account_id="1001",
            created_by=ada_id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()

    you = (await _context(client, buddy_id, key))["you"]

    assert you["grants"] == [
        {
            "service": "github",
            "access": "write",
            "account": "example-user",
            "state": "ok",
            "repositories": ["example-org/app"],
            "missing_repositories": [],
            "withheld_permissions": [],
        }
    ]


async def test_it_tells_an_agent_what_its_last_token_was_made_without(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """So "why can't you read our issues?" gets who fixes it, not a guess."""
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)
    await _grant_github(harness, buddy_id, ada_id, "1001")
    withheld = {
        "permission": "issues",
        "level": "read",
        "given": None,
        "missing_from": "installation",
        "account": "example-org",
        "url": "https://github.com/organizations/example-org/settings/installations/456",
    }
    async with harness.session_factory() as session:
        store = ServiceConnectionStore()
        grant = await store.get_grant(session, buddy_id, "github")
        assert grant is not None
        await store.set_withheld_permissions(session, grant.id, [withheld])
        await session.commit()

    (grant,) = (await _context(client, buddy_id, key))["you"]["grants"]

    assert grant["withheld_permissions"] == [withheld]


async def _grant_github(harness: Harness, buddy_id: str, ada_id: str, account: str):
    async with harness.session_factory() as session:
        await connect_github(session, ada_id, TEST_KEYRING)
        await ServiceConnectionStore().save_grant(
            session,
            agent_id=buddy_id,
            owner_id=ada_id,
            service="github",
            access="read",
            tool_mode="deny",
            tools=[],
            resources={"installation_id": 456, "repository_ids": [789]},
            chosen_resources={},
            account_id=account,
            created_by=ada_id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()


async def test_a_grant_made_as_another_account_names_none(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    """The login connected now is not the one the grant was made as."""
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)
    await _grant_github(harness, buddy_id, ada_id, "2002")

    (grant,) = (await _context(client, buddy_id, key))["you"]["grants"]

    assert (grant["account"], grant["state"]) == (None, "account_changed")


async def test_a_grant_through_a_replaced_app_needs_reconnecting(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    harness.protocol.service_broker = harness.broker
    buddy_id, key, ada_id = await _setup(harness)
    await _grant_github(harness, buddy_id, ada_id, "1001")
    async with harness.session_factory() as session:
        await session.execute(
            update(ServiceConnection)
            .where(ServiceConnection.user_id == ada_id)
            .values(oauth_client_id="old-client")
        )
        await session.commit()
    harness.vendor.client_id = "new-client"

    (grant,) = (await _context(client, buddy_id, key))["you"]["grants"]

    assert grant["state"] == "reconnect_needed"


async def _confirm(
    harness: Harness, desk: OwnersDesk, owner_id: str, name: str
) -> None:
    """The owner confirms the change waiting for the agent `name`."""
    async with harness.session_factory() as session:
        owner = await session.get(User, owner_id)
    assert owner is not None
    reply = await desk.send(await desk.in_person(owner), f"{name} confirm")
    assert reply.startswith(f"Changed `{name}`"), reply


class TestGivingAgentsServices:
    async def test_gives_and_takes_away_an_agents_github(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, ada_id = await _setup(harness)
        async with harness.session_factory() as session:
            await connect_github(session, ada_id, TEST_KEYRING)
            await session.commit()

        given = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {
                "agent_name": "reviewer",
                "service": "github",
                "access": "write",
                "resources": GITHUB_REACH,
            },
        )

        assert given.status_code == 200, given.text
        assert given.json()["result"]["status"] == "awaiting_confirmation"
        assert await _grants(harness, "reviewer") == []
        await _confirm(harness, desk, ada_id, "reviewer")
        assert await _grants(harness, "reviewer") == [("github", "write")]
        context = await _context(client, buddy_id, key)
        github = next(
            entry for entry in context["services"] if entry["slug"] == "github"
        )
        assert github["connection"] == "active"
        assert github["agents_using"] == ["reviewer"]
        assert (github["unavailable_reason"], github["unavailable_code"]) == (
            None,
            None,
        )
        datadog = next(
            entry for entry in context["services"] if entry["slug"] == "datadog"
        )
        assert datadog["unavailable_code"] == "not_set_up"
        assert datadog["available"] is False

        taken = await _op(
            client,
            buddy_id,
            key,
            "remove_agent_service",
            {"agent_name": "reviewer", "service": "github"},
        )

        assert taken.status_code == 200, taken.text
        assert await _grants(harness, "reviewer") == []

    async def test_needs_the_capability(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == buddy_id)
                .values(can_manage_agents=False)
            )
            await session.commit()

        refused = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {"agent_name": "reviewer", "service": "github"},
        )

        assert refused.status_code == 403, refused.text
        assert "can manage agents" in refused.text

    async def test_reaches_only_the_owners_agents(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)
        bob = await add_member(harness.session_factory, "bob")
        async with harness.session_factory() as session:
            await _agent(session, bob, "bobs-agent")
            await session.commit()

        refused = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {"agent_name": "bobs-agent", "service": "github"},
        )

        assert refused.status_code >= 400
        assert "no agent named" in refused.text
        assert await _grants(harness, "bobs-agent") == []

    async def test_an_agent_cannot_give_itself_a_service(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, ada_id = await _setup(harness)
        async with harness.session_factory() as session:
            await connect_github(session, ada_id, TEST_KEYRING)
            await session.commit()

        refused = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {"agent_name": "switch-buddy-ada", "service": "github"},
        )

        assert refused.status_code == 403, refused.text
        assert "can't change its own settings" in refused.text
        assert await _grants(harness, "switch-buddy-ada") == []

    async def test_says_what_is_missing_before_a_service_is_connected(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)

        refused = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {"agent_name": "reviewer", "service": "github", "resources": GITHUB_REACH},
        )

        assert refused.status_code >= 400
        assert "Connect GitHub" in refused.text

    async def test_services_carry_workspace_scoped_connector_web_urls(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)

        without_ui = await _context(client, buddy_id, key)
        assert without_ui["server"]["dashboard_url"] is None
        assert without_ui["server"]["connectors_url"] is None
        assert _service(without_ui, "github")["url"] is None

        harness.protocol.config.dashboard_base_url = "https://app.switch.test/"
        with_ui = await _context(client, buddy_id, key)
        tenant_id = with_ui["workspace"]["id"]
        assert with_ui["server"]["dashboard_url"] == "https://app.switch.test/"
        assert (
            with_ui["server"]["connectors_url"]
            == f"https://app.switch.test/connectors?workspace={tenant_id}"
        )
        assert (
            _service(with_ui, "github")["url"]
            == f"https://app.switch.test/connectors/github?workspace={tenant_id}"
        )

    async def test_services_carry_a_console_link_with_or_without_a_dashboard(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)

        without_ui = await _context(client, buddy_id, key)
        assert (
            _service(without_ui, "github")["link"]
            == "switchdash://open/connector/github"
        )

        harness.protocol.config.dashboard_base_url = "https://app.switch.test/"
        with_ui = await _context(client, buddy_id, key)
        assert (
            _service(with_ui, "github")["link"] == "switchdash://open/connector/github"
        )

    async def test_lists_selectable_service_resources_and_resolves_names_on_grant(
        self, harness: Harness, client: httpx.AsyncClient, desk: OwnersDesk
    ) -> None:
        from switch_core.connections.adapters import (
            GrantResourceGroup,
            GrantResourceItem,
            GrantResources,
            ServiceAdapterError,
        )

        class _SelectableVendor:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            async def list_grant_resources(
                self, _access_token: str, *, pasted: bool
            ) -> GrantResources | None:
                if pasted:
                    return None
                return GrantResources(
                    resource_kind="repositories",
                    resource_key="repositories",
                    groups=(
                        GrantResourceGroup(
                            id=str(INSTALLATION_ID),
                            label="acme",
                            items=(
                                GrantResourceItem(
                                    id="acme/app",
                                    label="acme/app",
                                    writable=True,
                                ),
                                GrantResourceItem(
                                    id="acme/docs",
                                    label="acme/docs",
                                    writable=False,
                                ),
                            ),
                        ),
                    ),
                    hint='Pass resources={"repositories": ["owner/name"]}.',
                )

            async def resolve_grant_resources(
                self,
                _access_token: str,
                resources: dict[str, Any],
                *,
                pasted: bool,
            ) -> dict[str, Any]:
                if pasted or "repositories" not in resources:
                    return resources
                if resources["repositories"] == ["acme/app"]:
                    return {
                        "installation_id": INSTALLATION_ID,
                        "repository_ids": [REPOSITORY_ID],
                    }
                raise ServiceAdapterError("Unknown repository.")

        harness.broker._adapters["github"] = _SelectableVendor(
            harness.broker._adapters["github"]
        )
        harness.protocol.service_broker = harness.broker
        buddy_id, key, ada_id = await _setup(harness)
        async with harness.session_factory() as session:
            await connect_github(session, ada_id, TEST_KEYRING)
            await session.commit()

        listed = await _op(
            client,
            buddy_id,
            key,
            "list_service_resources",
            {"service": "github"},
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["result"] == {
            "service": "github",
            "selectable": True,
            "resource_kind": "repositories",
            "resource_key": "repositories",
            "groups": [
                {
                    "id": str(INSTALLATION_ID),
                    "label": "acme",
                    "items": [
                        {"id": "acme/app", "label": "acme/app", "writable": True},
                        {"id": "acme/docs", "label": "acme/docs", "writable": False},
                    ],
                }
            ],
            "truncated": False,
            "hint": 'Pass resources={"repositories": ["owner/name"]}.',
        }

        filtered = await _op(
            client,
            buddy_id,
            key,
            "list_service_resources",
            {"service": "github", "query": "docs"},
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["result"]["groups"][0]["items"] == [
            {"id": "acme/docs", "label": "acme/docs", "writable": False}
        ]
        assert filtered.json()["result"]["truncated"] is False

        capped = await _op(
            client,
            buddy_id,
            key,
            "list_service_resources",
            {"service": "github", "limit": 1},
        )
        assert capped.status_code == 200, capped.text
        assert len(capped.json()["result"]["groups"][0]["items"]) == 1
        assert capped.json()["result"]["truncated"] is True

        granted = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {
                "agent_name": "reviewer",
                "service": "github",
                "access": "read",
                "resources": {"repositories": ["acme/app"]},
            },
        )
        assert granted.status_code == 200, granted.text
        await _confirm(harness, desk, ada_id, "reviewer")
        assert await _grants(harness, "reviewer") == [("github", "read")]

        unknown = await _op(
            client,
            buddy_id,
            key,
            "set_agent_service",
            {
                "agent_name": "reviewer",
                "service": "github",
                "access": "read",
                "resources": {"repositories": ["acme/missing"]},
            },
        )
        assert unknown.status_code >= 400
        assert "Unknown repository" in unknown.text

    async def test_list_service_resources_returns_non_selectable_when_adapter_is_account_wide(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, ada_id = await _setup(harness)
        async with harness.session_factory() as session:
            await connect_github(session, ada_id, TEST_KEYRING)
            await session.commit()

        listed = await _op(
            client,
            buddy_id,
            key,
            "list_service_resources",
            {"service": "github"},
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["result"] == {
            "service": "github",
            "selectable": False,
            "resource_kind": None,
            "resource_key": None,
            "groups": [],
            "truncated": False,
            "hint": None,
        }

    async def test_list_service_resources_needs_manage_agents_capability(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        harness.protocol.service_broker = harness.broker
        buddy_id, key, _ = await _setup(harness)
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == buddy_id)
                .values(can_manage_agents=False)
            )
            await session.commit()

        refused = await _op(
            client,
            buddy_id,
            key,
            "list_service_resources",
            {"service": "github"},
        )
        assert refused.status_code == 403, refused.text
        assert "can manage agents" in refused.text
