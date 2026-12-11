"""Google's products as separate connectors, against a fake Google.

Each product signs in through Google Workspace's app and comes back to its
callback, asks only for its own scope at the level the person picks, and
Google Workspace is no longer connected anew now that they replace it.
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters.oauth import OAuthClientCredentials
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.flows import ServiceFlows
from switch_core.connections.loader import (
    CATALOG,
    Connection,
    app_owner,
    with_access_profiles,
)
from switch_core.connections.registry import ClientRegistration, build_adapters
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.models import TENANT_ZERO_ID, ServiceConnection, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway.service_connections import (
    router as service_connections_router,
)
from switch_core.gateway.service_flows import router as service_flows_router
from switch_core.gateway.workspace_services import router as workspace_services_router
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_vendor import (
    GOOGLE_AUTHORIZE,
    GOOGLE_SCOPE,
    STATIC_CLIENT_ID,
    STATIC_CLIENT_SECRET,
    FakeGoogle,
)
from tests.switch_core.connections.service_harness import (
    BEFORE_SPLIT_CATALOG,
    GOOGLE_PRODUCTS,
)
from tests.switch_core.management.harness import (
    Harness,
    add_admin,
    add_member,
    build_harness,
    cookies_for,
)

PUBLIC = "https://switch.example.com"
PORT = 43123
CALLBACK = f"{PUBLIC}/gateway/service-connections/google-workspace/flows/callback"
IDENTITY = ["openid", f"{GOOGLE_SCOPE}userinfo.email"]
PRODUCTS = [
    "google-drive",
    "google-docs",
    "google-sheets",
    "google-slides",
    "google-calendar",
]
STORE = ServiceConnectionStore()


def _flows(service: str) -> str:
    return f"/gateway/service-connections/{service}/flows"


def _world(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: dict[str, Connection],
) -> tuple[Harness, FakeGoogle]:
    return _build(
        session_factory,
        catalog,
        workspace_gate=False,
        disabled={},
        google=FakeGoogle(),
        app_set_up=True,
    )


def _build(
    session_factory: async_sessionmaker[AsyncSession],
    catalog: dict[str, Connection],
    *,
    workspace_gate: bool,
    disabled: dict[str, str | None],
    google: FakeGoogle,
    app_set_up: bool,
) -> tuple[Harness, FakeGoogle]:
    client = OAuthClientCredentials(
        STATIC_CLIENT_ID,
        STATIC_CLIENT_SECRET,
        authentication=None,
        pinned_choices={},
    )
    adapters = build_adapters(
        catalog,
        github_app=None,
        # One client, by every entry that signs in through it, as
        # `ConnectorApps.oauth_clients` hands them out.
        oauth_clients={
            slug: client
            for slug, entry in catalog.items()
            if app_set_up and app_owner(entry.definition) == "google-workspace"
        },
        http=google.client(),
        registration=ClientRegistration(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            public_url=PUBLIC,
            server_name="switch.example.com",
        ),
    )
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=catalog,
        adapters=adapters,
        organization_apps=None,
        disabled=disabled,
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=workspace_gate,
        public_url=PUBLIC,
        allow_non_expiring_keys=False,
    )
    harness = build_harness(session_factory)
    harness.gateway_app.state.service_broker = broker
    harness.gateway_app.state.service_flows = ServiceFlows(
        PUBLIC,
        {},
        SignInFlows(harness.session_factory, TEST_KEYRING),
        "auto",
        frozenset(),
    )
    harness.gateway_app.include_router(service_connections_router)
    harness.gateway_app.include_router(service_flows_router)
    harness.gateway_app.include_router(workspace_services_router)
    return harness, google


async def _start(
    client: httpx.AsyncClient, user: User, service: str, body: dict[str, object]
) -> httpx.Response:
    return await client.post(
        _flows(service),
        json={
            "port": PORT,
            "state": secrets.token_urlsafe(32),
            "completion_secret": secrets.token_urlsafe(32),
            **body,
        },
        cookies=cookies_for(user),
    )


async def _connect(
    google: FakeGoogle,
    client: httpx.AsyncClient,
    user: User,
    service: str,
    level: str | None,
) -> dict[str, str]:
    """Switch Console's side and the person's browser, through Core's
    callback, to the connection: what the vendor's consent page was asked."""
    completed = await _complete(google, client, user, service, level)
    assert completed.status_code == 200, completed.text
    return google.authorizations[-1]


async def _complete(
    google: FakeGoogle,
    client: httpx.AsyncClient,
    user: User,
    service: str,
    level: str | None,
) -> httpx.Response:
    """A sign-in from its start to Console's completing it, as Core answers
    that."""
    state = secrets.token_urlsafe(32)
    secret = secrets.token_urlsafe(32)
    started = await client.post(
        _flows(service),
        json={
            "port": PORT,
            "state": state,
            "completion_secret": secret,
            **({} if level is None else {"level": level}),
        },
        cookies=cookies_for(user),
    )
    assert started.status_code == 200, started.text
    left = await client.get(started.json()["url"].removeprefix(PUBLIC))
    assert left.status_code == 307
    cookie = {f"switch_service_{state}": left.cookies[f"switch_service_{state}"]}
    assert left.headers["location"].startswith(GOOGLE_AUTHORIZE)
    back = urlsplit(google.authorize(left.headers["location"]))
    returned = await client.get(f"{back.path}?{back.query}", cookies=cookie)
    assert returned.status_code == 303, returned.text
    code = parse_qs(back.query)["code"][0]
    return await client.post(
        f"{_flows(service)}/{state}/complete",
        json={"completion_secret": secret, "code": code},
        cookies=cookies_for(user),
    )


async def _connection(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, service: str
) -> ServiceConnection:
    async with session_factory() as session:
        connection = await session.scalar(
            select(ServiceConnection).where(
                ServiceConnection.user_id == user_id,
                ServiceConnection.service == service,
            )
        )
    assert connection is not None
    return connection


class TestConnectingAProduct:
    @pytest.mark.parametrize(
        ("level", "scope"),
        [("read", "documents.readonly"), ("write", "documents")],
    )
    async def test_it_asks_only_for_its_own_scope_at_the_level_picked(
        self, session_factory, level, scope
    ) -> None:
        harness, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            asked = await _connect(google, client, ada, "google-docs", level)
        assert asked["scope"].split() == [*IDENTITY, GOOGLE_SCOPE + scope]
        assert "include_granted_scopes" not in asked
        connection = await _connection(session_factory, ada.id, "google-docs")
        assert connection.consent == level
        assert set(connection.granted_scopes) == {
            f"{GOOGLE_SCOPE}userinfo.email",
            "openid",
            GOOGLE_SCOPE + scope,
        }

    async def test_it_signs_in_through_google_workspaces_app_and_callback(
        self, session_factory
    ) -> None:
        """One client the operator registered once: its redirect URI is the
        one Google Workspace already had."""
        harness, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            for service in PRODUCTS:
                asked = await _connect(google, client, ada, service, None)
                assert asked["client_id"] == STATIC_CLIENT_ID
                assert asked["redirect_uri"] == CALLBACK
        for service in PRODUCTS:
            connection = await _connection(session_factory, ada.id, service)
            assert connection.oauth_client_id == STATIC_CLIENT_ID

    async def test_the_start_names_the_callback_it_comes_back_to(
        self, session_factory
    ) -> None:
        """Switch Console checks the callback is Core's own before it opens
        the browser, so the start names whose callback it is."""
        harness, _ = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            started = await client.post(
                _flows("google-drive"),
                json={
                    "port": PORT,
                    "state": secrets.token_urlsafe(32),
                    "completion_secret": secrets.token_urlsafe(32),
                    "level": "read",
                },
                cookies=cookies_for(ada),
            )
        assert started.status_code == 200, started.text
        assert started.json()["callback_url"] == CALLBACK
        assert started.json()["callback_service"] == "google-workspace"

    async def test_naming_no_level_connects_at_the_highest(
        self, session_factory
    ) -> None:
        """A Console from before levels sends none."""
        harness, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            asked = await _connect(google, client, ada, "google-sheets", None)
        assert asked["scope"].split() == [*IDENTITY, f"{GOOGLE_SCOPE}spreadsheets"]
        connection = await _connection(session_factory, ada.id, "google-sheets")
        assert connection.consent == "write"

    async def test_a_level_the_entry_does_not_offer_is_refused(
        self, session_factory
    ) -> None:
        """drive.file reads and writes the same files: Drive offers one level
        under it."""
        catalog = with_access_profiles(CATALOG, {"google-drive": "drive-file"})
        harness, _ = _world(session_factory, catalog)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            refused = await _start(client, ada, "google-drive", {"level": "read"})
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        assert refused.status_code == 409
        assert refused.json()["detail"] == (
            "Google Drive can't be connected for read access."
        )
        [drive] = [
            e for e in listed.json()["connections"] if e["slug"] == "google-drive"
        ]
        assert drive["connect_levels"] == ["write"]
        assert drive["access_limit"] == (
            "Reaches only files and folders created through this connection, "
            "not the rest of your Drive."
        )
        [docs] = [e for e in listed.json()["connections"] if e["slug"] == "google-docs"]
        assert docs["access_limit"] is None


class TestAReadSignIn:
    async def test_one_that_comes_back_able_to_write_is_refused(
        self, session_factory
    ) -> None:
        harness, google = _world(session_factory, CATALOG)
        google.added = [f"{GOOGLE_SCOPE}documents"]
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            completed = await _complete(google, client, ada, "google-docs", "read")
        assert completed.status_code == 400
        assert completed.json()["detail"].startswith(
            "Google Docs granted more than read access, which was asked for."
        )
        async with session_factory() as session:
            kept = await session.scalar(
                select(ServiceConnection).where(
                    ServiceConnection.user_id == ada.id,
                    ServiceConnection.service == "google-docs",
                )
            )
        assert kept is None


class TestOneHolderPerAccount:
    async def test_another_member_cannot_connect_a_product_of_an_account_held(
        self, session_factory
    ) -> None:
        harness, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        bob = await add_member(session_factory, "bob")
        async with harness.client() as client:
            await _connect(google, client, ada, "google-drive", "read")
            refused = await _complete(google, client, bob, "google-docs", "read")
        assert refused.status_code == 409
        assert refused.json()["detail"].startswith(
            "This Google Docs account is already linked to another Switch user "
            "in this Switch workspace, through Google Drive. Remove that link first."
        )

    async def test_the_same_member_connects_another_product_of_it(
        self, session_factory
    ) -> None:
        harness, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            await _connect(google, client, ada, "google-drive", "read")
            await _connect(google, client, ada, "google-docs", "read")
        assert (await _connection(session_factory, ada.id, "google-docs")).consent == (
            "read"
        )


class TestGoogleWorkspaceReplaced:
    async def test_it_is_not_connected_anew(self, session_factory) -> None:
        harness, _ = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            refused = await _start(client, ada, "google-workspace", {})
        assert refused.status_code == 403
        assert refused.json()["detail"] == (
            "Google Workspace is replaced by Google Drive, Google Docs, Google "
            "Sheets, Google Slides and Google Calendar. Connect those instead."
        )

    async def test_a_connection_made_before_keeps_working(
        self, session_factory
    ) -> None:
        before, google = _world(session_factory, BEFORE_SPLIT_CATALOG)
        ada = await add_member(session_factory, "ada")
        async with before.client() as client:
            await _connect(google, client, ada, "google-workspace", None)
        after, _ = _world(session_factory, CATALOG)
        async with after.client() as client:
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        [workspace] = [
            e for e in listed.json()["connections"] if e["slug"] == "google-workspace"
        ]
        assert workspace["status"] == "active"
        assert workspace["replaced_by"] == PRODUCTS


class TestTheReplacedEntrysSwitch:
    async def test_switching_google_workspace_off_switches_the_products_off(
        self, session_factory
    ) -> None:
        harness, _ = _build(
            session_factory,
            CATALOG,
            workspace_gate=True,
            disabled={},
            google=FakeGoogle(),
            app_set_up=True,
        )
        ada = await add_member(session_factory, "ada")
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            await WorkspaceServiceStore().set_enabled(
                session, "google-workspace", False, ada.id
            )
            await session.commit()
        async with harness.client() as client:
            refused = [
                await _start(client, ada, product, {"level": "write"})
                for product in PRODUCTS
            ]
        assert [response.status_code for response in refused] == [403] * 5
        assert (
            refused[1]
            .json()["detail"]
            .startswith("Google Docs is not enabled in this workspace.")
        )

    async def test_the_switch_page_lists_google_workspace_only_while_it_is_used(
        self, session_factory
    ) -> None:
        harness, _ = _world(session_factory, CATALOG)
        admin = await add_admin(session_factory, "admin")
        async with harness.client() as client:
            unused = await client.get(
                "/gateway/workspace/services", cookies=cookies_for(admin)
            )
        assert "google-workspace" not in {s["slug"] for s in unused.json()["services"]}
        # Someone connected to it before the split: it is listed while they are.
        before, google = _world(session_factory, BEFORE_SPLIT_CATALOG)
        ada = await add_member(session_factory, "ada")
        async with before.client() as client:
            await _connect(google, client, ada, "google-workspace", None)
        async with harness.client() as client:
            used = await client.get(
                "/gateway/workspace/services", cookies=cookies_for(admin)
            )
            member = await client.get(
                "/gateway/workspace/services", cookies=cookies_for(ada)
            )
        for listed in (used, member):
            assert "google-workspace" in {s["slug"] for s in listed.json()["services"]}

    async def test_the_switch_page_says_a_product_follows_google_workspace(
        self, session_factory
    ) -> None:
        harness, _ = _world(session_factory, CATALOG)
        admin = await add_admin(session_factory, "admin")
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            store = WorkspaceServiceStore()
            await store.set_enabled(session, "google-workspace", False, admin.id)
            await store.set_enabled(session, "google-docs", True, admin.id)
            await session.commit()
        async with harness.client() as client:
            listed = await client.get(
                "/gateway/workspace/services", cookies=cookies_for(admin)
            )
        services = {s["slug"]: s for s in listed.json()["services"]}
        # Nobody is connected to it, but its switch still decides the products.
        assert services["google-workspace"]["enabled"] is False
        assert services["google-drive"]["enabled"] is False
        assert services["google-drive"]["carried_over_from"] == "Google Workspace"
        assert services["google-drive"]["updated_by_name"] == "admin"
        # Its own setting wins, and nothing is carried over.
        assert services["google-docs"]["enabled"] is True
        assert services["google-docs"]["carried_over_from"] is None

    async def test_a_products_own_switch_wins(self, session_factory) -> None:
        harness, _ = _build(
            session_factory,
            CATALOG,
            workspace_gate=True,
            disabled={},
            google=FakeGoogle(),
            app_set_up=True,
        )
        ada = await add_member(session_factory, "ada")
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            store = WorkspaceServiceStore()
            await store.set_enabled(session, "google-workspace", False, ada.id)
            await store.set_enabled(session, "google-docs", True, ada.id)
            await session.commit()
        async with harness.client() as client:
            docs = await _start(client, ada, "google-docs", {"level": "read"})
            drive = await _start(client, ada, "google-drive", {})
        assert docs.status_code == 200, docs.text
        assert drive.status_code == 403

    async def test_the_server_switching_google_workspace_off_switches_them_off(
        self, session_factory
    ) -> None:
        harness, _ = _build(
            session_factory,
            CATALOG,
            workspace_gate=False,
            disabled={"google-workspace": "No Google here."},
            google=FakeGoogle(),
            app_set_up=True,
        )
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            refused = await _start(client, ada, "google-sheets", {"level": "read"})
        assert refused.status_code == 403
        assert refused.json()["detail"] == "No Google here."


class TestTheCatalog:
    async def test_a_product_waiting_on_the_google_app_names_that_app(
        self, session_factory
    ) -> None:
        harness, _ = _build(
            session_factory,
            CATALOG,
            workspace_gate=False,
            disabled={},
            google=FakeGoogle(),
            app_set_up=False,
        )
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        entries = {e["slug"]: e for e in listed.json()["connections"]}
        for slug in GOOGLE_PRODUCTS:
            assert entries[slug]["app"] == {
                "slug": "google-workspace",
                "name": "Google",
            }
            assert entries[slug]["unavailable_code"] == "app_not_set_up"
            assert entries[slug]["unavailable_reason"] == (
                "Google's connector app isn't set up on this server yet. "
                "Whoever runs Switch can set it up."
            )
        assert entries["github"]["app"] == {"slug": "github", "name": "GitHub"}

    async def test_each_product_offers_both_levels(self, session_factory) -> None:
        harness, _ = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        offered = {entry["slug"]: entry for entry in listed.json()["connections"]}
        for service in PRODUCTS:
            assert offered[service]["connect_levels"] == ["read", "write"]
            assert offered[service]["replaced_by"] == []

    async def test_each_product_says_the_google_app_awaits_review(
        self, session_factory
    ) -> None:
        harness, _ = _world(session_factory, CATALOG)
        harness.gateway_app.state.service_flows = ServiceFlows(
            PUBLIC,
            {},
            SignInFlows(harness.session_factory, TEST_KEYRING),
            "auto",
            frozenset({"google-workspace"}),
        )
        ada = await add_member(session_factory, "ada")
        async with harness.client() as client:
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        offered = {entry["slug"]: entry for entry in listed.json()["connections"]}
        for service in PRODUCTS:
            assert offered[service]["app_in_review"] is True

    async def test_a_server_no_longer_offering_one_still_revokes_its_sign_in(
        self, session_factory
    ) -> None:
        """Removing a member revokes a product's sign-in through the app it
        shares, on a server whose catalog no longer has the product."""
        on, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with on.client() as client:
            await _connect(google, client, ada, "google-drive", "read")
        off, _ = _build(
            session_factory,
            BEFORE_SPLIT_CATALOG,
            workspace_gate=False,
            disabled={},
            google=google,
            app_set_up=True,
        )
        broker = off.gateway_app.state.service_broker
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            removed = await broker.remove_connections(session, ada.id)
            await session.commit()
            warning = await broker.finish_disconnect(session, ada.id, removed)
        assert [service for service, _ in removed] == ["google-drive"]
        assert len(google.revoked) == 1
        assert warning is None

    async def test_a_server_no_longer_offering_one_keeps_its_grant_on_disconnect(
        self, session_factory
    ) -> None:
        """Disconnecting Google Workspace on a server whose catalog no longer
        has Google Drive doesn't revoke at Google, where Drive's connection
        shares the grant."""
        on, google = _world(session_factory, CATALOG)
        ada = await add_member(session_factory, "ada")
        async with on.client() as client:
            await _connect(google, client, ada, "google-drive", "read")
        off, _ = _build(
            session_factory,
            BEFORE_SPLIT_CATALOG,
            workspace_gate=False,
            disabled={},
            google=google,
            app_set_up=True,
        )
        async with off.client() as client:
            await _connect(google, client, ada, "google-workspace", None)
        broker = off.gateway_app.state.service_broker
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            warning = await broker.disconnect(session, ada.id, "google-workspace")
        assert google.revoked == []
        assert warning is not None and "google-drive" in warning
