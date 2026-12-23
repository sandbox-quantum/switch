"""Connecting a service through the generic OAuth sign-in, both ways back.

The routes run on the real gateway with cookie sign-in and Postgres; the
vendor's HTTP side is the fake OAuth server, and Switch Console's listener is
played by following the redirect it would receive.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import time
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters import ServiceAdapterError
from switch_core.connections.adapters.oauth import OAuthAdapter, SignIn
from switch_core.connections.app_credentials import UNREADABLE
from switch_core.connections.broker import Principal, ServiceBroker, ServiceError
from switch_core.connections.custom import SLUG_PREFIX, CustomConnectors
from switch_core.connections.flows import INTERRUPTED, ServiceFlows
from switch_core.connections.loader import CATALOG_ROOT, RedirectMode, load_catalog
from switch_core.connections.oauth_clients import (
    LOOPBACK_CALLBACK_PATH,
    RegisteredClient,
    redirect_uris,
)
from switch_core.connections.organization_apps import OrganizationApp
from switch_core.connections.registry import ClientRegistration
from switch_core.connections.sign_in_flows import MAX_FLOWS, SignInFlows
from switch_core.db.models import (
    TENANT_ZERO_ID,
    CustomConnector,
    ServiceConnection,
    ServiceOAuthClient,
    SignInFlow,
    User,
)
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway.service_connections import (
    router as service_connections_router,
)
from switch_core.gateway.service_connections import web_allow_list
from switch_core.gateway.service_flows import opened_elsewhere
from switch_core.gateway.service_flows import router as service_flows_router
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_vendor import (
    ISSUER,
    FakeOAuthServer,
    FakeSites,
)
from tests.switch_core.connections.standing import availability, standing
from tests.switch_core.connections.test_loader import (
    CHOICES_ENTRY,
    GET_IDENTITY,
    INTROSPECTION_IDENTITY,
    OAUTH_ENTRY,
    _write_example,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    cookies_for,
)

PUBLIC = "https://switch.example.com"


def _from(origin: str | None) -> Request:
    headers = [] if origin is None else [(b"origin", origin.encode())]
    return Request({"type": "http", "method": "POST", "headers": headers})


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "https://switch.example.com",
        "https://switch.example.com:8443",
        "https://SWITCH.example.com",
    ],
)
def test_a_page_on_the_callbacks_host_may_start_a_sign_in(origin: str | None) -> None:
    # A cookie is the host's, whatever the port; without an Origin there is no
    # page to compare.
    assert opened_elsewhere(_from(origin), f"{PUBLIC}/callback", "Example") is None


@pytest.mark.parametrize("origin", ["null", "file://"])
def test_a_page_with_no_host_is_told_where_to_connect(origin: str) -> None:
    assert opened_elsewhere(_from(origin), f"{PUBLIC}/callback", "Example") == (
        "This page is open at another address; Example returns sign-ins to "
        "https://switch.example.com. Open Switch at https://switch.example.com "
        "and connect from there."
    )


PORT = 43123
FLOWS = "/gateway/service-connections/example/flows"
STORE = ServiceConnectionStore()
NOT_REVOKED = (
    "Switch did not revoke the sign-in Example just issued, because that "
    "could also end a connection Switch keeps."
)


class World:
    def __init__(
        self,
        harness: Harness,
        vendor: FakeOAuthServer,
        flows: ServiceFlows,
        broker: ServiceBroker,
    ) -> None:
        self.harness = harness
        self.vendor = vendor
        self.flows = flows
        self.broker = broker


ALLOW_LIST = (
    "    allow_list:\n"
    "      admin: An Example admin\n"
    '      steps: "In Example, open Settings and add Switch\'s address."\n'
    "      docs: https://docs.example.test/allow\n"
)


def _world(
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    *,
    entry: str = OAUTH_ENTRY,
    redirect: str = "[loopback, core]",
    public_url: str | None = None,
    disabled: dict[str, str] | None = None,
    workspace_gate: bool = False,
    organization_apps: object = None,
    markers: str = "",
    named: RedirectMode | None = None,
    manual: Literal["auto", "always"] = "auto",
) -> World:
    shutil.copytree(CATALOG_ROOT, root)
    # The vendor matches a loopback redirect's port, as Atlassian does.
    ports = "\n    loopback_ports: [43123, 43124]" if "loopback" in redirect else ""
    _write_example(
        root,
        entry.replace(
            "redirect: [loopback, core]", f"redirect: {redirect}{ports}"
        ).replace("tools: {", f"{markers}tools: {{"),
    )
    catalog = load_catalog(root)
    oauth = catalog["example"].definition.auth.oauth
    assert oauth is not None
    vendor = FakeOAuthServer()
    client = RegisteredClient(
        service="example",
        name="Example",
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        http=vendor.client(),
        client_name="Switch (switch.example.com)",
        redirect_uris=redirect_uris(
            "example", oauth.redirect, PUBLIC, oauth.loopback_ports
        ),
        scopes=["read:items", "write:items"],
    )
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=catalog,
        adapters={
            "example": OAuthAdapter(
                catalog["example"].definition, client, vendor.client()
            )
        },
        organization_apps=organization_apps,  # type: ignore[arg-type]
        disabled=disabled or {},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=workspace_gate,
        public_url=public_url,
        allow_non_expiring_keys=False,
    )
    harness = build_harness(session_factory)
    harness.gateway_app.state.service_broker = broker
    flows = ServiceFlows(
        public_url,
        {} if named is None else {"example": named},
        SignInFlows(session_factory, TEST_KEYRING),
        manual,
        frozenset(),
    )
    harness.gateway_app.state.service_flows = flows
    harness.gateway_app.include_router(service_connections_router)
    harness.gateway_app.include_router(service_flows_router)
    return World(harness, vendor, flows, broker)


class Console:
    """Switch Console's side: its state, completion secret and listener port."""

    def __init__(self, client: httpx.AsyncClient, user: User) -> None:
        self.client = client
        self.user = user
        self.state = secrets.token_urlsafe(32)
        self.secret = secrets.token_urlsafe(32)

    async def start(
        self,
        service: str = "example",
        port: int = PORT,
        choices: dict[str, str] | None = None,
    ) -> httpx.Response:
        body: dict[str, object] = {
            "port": port,
            "state": self.state,
            "completion_secret": self.secret,
        }
        if choices is not None:
            body["choices"] = choices
        return await self.client.post(
            f"/gateway/service-connections/{service}/flows",
            json=body,
            cookies=cookies_for(self.user),
        )

    async def complete(self, code: str, secret: str | None = None) -> httpx.Response:
        return await self.client.post(
            f"{FLOWS}/{self.state}/complete",
            json={"completion_secret": secret or self.secret, "code": code},
            cookies=cookies_for(self.user),
        )

    async def fail(
        self, error: str, description: str | None, secret: str | None = None
    ) -> httpx.Response:
        """What the listener does when the vendor sends it a refusal."""
        return await self.client.post(
            f"{FLOWS}/{self.state}/fail",
            json={
                "completion_secret": secret or self.secret,
                "error": error,
                "error_description": description,
            },
            cookies=cookies_for(self.user),
        )

    async def status(self) -> httpx.Response:
        return await self.client.get(
            f"{FLOWS}/{self.state}", cookies=cookies_for(self.user)
        )

    async def drop(self) -> httpx.Response:
        return await self.client.delete(
            f"{FLOWS}/{self.state}", cookies=cookies_for(self.user)
        )


def _listener_code(url: str, state: str) -> str:
    """What Console's listener takes from the redirect it receives."""
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}" == f"http://127.0.0.1:{PORT}"
    assert parts.path == LOOPBACK_CALLBACK_PATH
    query = parse_qs(parts.query)
    assert query["state"] == [state]
    return query["code"][0]


async def _flow_ids(session_factory: async_sessionmaker[AsyncSession]) -> set[str]:
    async with session_factory() as session:
        return set((await session.execute(select(SignInFlow.id))).scalars())


async def _flow_row(
    session_factory: async_sessionmaker[AsyncSession], state: str
) -> SignInFlow:
    async with session_factory() as session:
        row = await session.scalar(select(SignInFlow).where(SignInFlow.id == state))
    assert row is not None
    return row


async def _connection(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> ServiceConnection | None:
    async with session_factory() as session:
        return await session.scalar(
            select(ServiceConnection).where(
                ServiceConnection.user_id == user_id,
                ServiceConnection.service == "example",
            )
        )


async def _loopback_code(world: World, console: Console) -> str:
    """Start, sign in at the vendor, and take the code as Console's listener does."""
    started = await console.start()
    assert started.status_code == 200, started.text
    return _listener_code(world.vendor.authorize(started.json()["url"]), console.state)


async def _loopback_connect(world: World, console: Console) -> httpx.Response:
    completed = await console.complete(await _loopback_code(world, console))
    assert completed.status_code == 200, completed.text
    return completed


class TestLoopback:
    async def test_signs_in_through_console_and_writes_the_connection(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            assert started.json()["mode"] == "loopback"
            assert started.json()["callback_url"] is None
            assert started.json()["id"] == console.state
            url = started.json()["url"]
            query = parse_qs(urlsplit(url).query)
            assert query["redirect_uri"] == [
                f"http://127.0.0.1:{PORT}{LOOPBACK_CALLBACK_PATH}"
            ]
            assert query["scope"] == ["read:items write:items"]
            assert query["state"] == [console.state]
            assert "code_verifier" not in url

            code = _listener_code(world.vendor.authorize(url), console.state)
            pending = await console.status()
            assert pending.json() == {
                "status": "pending",
                "account": None,
                "error": None,
                "warning": None,
            }
            assert await _connection(session_factory, ada.id) is None
            completed = await console.complete(code)
            assert completed.status_code == 200, completed.text
            assert completed.json() == {
                "warning": None,
                "consent": "write",
                "account": "ada@example.test",
            }
            # The outcome stays readable, without the token, until Console drops it.
            assert (await console.status()).json() == {
                "status": "connected",
                "account": "ada@example.test",
                "error": None,
                "warning": None,
            }
            flow = await _flow_row(session_factory, console.state)
            assert flow.encrypted_result is None
            assert (await console.drop()).status_code == 204
            assert (await console.status()).status_code == 410

        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.account_id, connection.external_identity) == (
            "acct-1",
            "ada@example.test",
        )
        assert (connection.consent, connection.status) == ("write", "active")
        assert connection.granted_scopes == ["read:items", "write:items"]
        secret = json.loads(TEST_KEYRING.decrypt(connection.encrypted_secret))
        assert secret["refresh_token"] in world.vendor.live_refresh
        assert await _flow_ids(session_factory) == set()

    async def test_a_code_is_completed_once(self, session_factory, tmp_path) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            assert (await console.complete(code)).status_code == 200
            replayed = await console.complete(code)
            assert replayed.status_code == 400
            assert len(world.vendor.token_requests) == 1

    async def test_the_completion_secret_ties_the_code_to_the_console_that_started(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            refused = await console.complete(code, secret=secrets.token_urlsafe(32))
            assert refused.status_code == 400
            assert world.vendor.token_requests == []

    async def test_a_state_is_used_once(self, session_factory, tmp_path) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            assert (await console.start()).status_code == 200
            again = await console.start()
            assert again.status_code == 409
            assert "already been used" in again.json()["detail"]

    async def test_an_expired_flow_is_gone(self, session_factory, tmp_path) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            async with session_factory() as session:
                await session.execute(
                    update(SignInFlow)
                    .where(SignInFlow.id == console.state)
                    .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
            assert (await console.complete(code)).status_code == 410
            assert (await console.status()).status_code == 410

    async def test_one_flow_per_person_and_another_persons_is_not_found(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            first = Console(client, ada)
            assert (await first.start()).status_code == 200
            second = Console(client, ada)
            assert (await second.start()).status_code == 200
            assert (await first.status()).status_code == 410
            assert (await second.status()).status_code == 200
            intruder = Console(client, grace)
            intruder.state = second.state
            assert (await intruder.status()).status_code == 410

    async def test_another_person_cannot_complete_a_flow_with_its_state_and_secret(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            owner = Console(client, ada)
            code = await _loopback_code(world, owner)
            intruder = Console(client, grace)
            intruder.state, intruder.secret = owner.state, owner.secret
            assert (await intruder.complete(code)).status_code == 410
        assert world.vendor.token_requests == []

    async def test_a_code_from_another_flow_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            first = Console(client, ada)
            await _loopback_code(world, first)
            graces_code = await _loopback_code(world, Console(client, grace))
            # The vendor refuses the code, because Ada's verifier is not Grace's.
            assert (await first.complete(graces_code)).status_code == 400
            assert (await first.status()).json()["status"] == "failed"
        assert await _connection(session_factory, ada.id) is None

    async def test_too_many_flows_at_once_are_refused(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        users = [await add_member(session_factory, f"u{i}") for i in range(2)]
        async with world.harness.client() as client:
            assert (await Console(client, users[0]).start()).status_code == 200
            async with session_factory() as session:
                template = await session.scalar(select(SignInFlow))
                assert template is not None
                columns = {
                    column.key: getattr(template, column.key)
                    for column in SignInFlow.__table__.columns
                }
                for i in range(MAX_FLOWS - 1):
                    session.add(SignInFlow(**{**columns, "id": f"filler-{i}"}))
                await session.commit()
            busy = await Console(client, users[1]).start()
            assert busy.status_code == 409
            assert "Too many sign-ins" in busy.json()["detail"]

    async def test_registers_one_client_for_every_person(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            # Registration happens as the first sign-in starts.
            await _loopback_code(world, Console(client, ada))
            await _loopback_code(world, Console(client, grace))
        assert len(world.vendor.registrations) == 1

    async def test_an_account_linked_to_someone_else_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
            assert refused.status_code == 409
            assert refused.json()["code"] == "account_linked_elsewhere"
            assert refused.json()["detail"].startswith(
                "This Example account is already linked to another Switch user "
                "in this Switch workspace. Remove that link first."
            )
            # The flow reads failed with the reason, for Console to show.
            assert (await second.status()).json()["status"] == "failed"
            assert "already linked" in (await second.status()).json()["error"]
        assert await _connection(session_factory, grace.id) is None

    async def test_an_account_linked_elsewhere_revokes_the_new_sign_in(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
        assert refused.status_code == 409
        assert refused.json()["code"] == "account_linked_elsewhere"
        held = await _connection(session_factory, ada.id)
        assert held is not None
        kept = json.loads(TEST_KEYRING.decrypt(held.encrypted_secret))["refresh_token"]
        # Only grace's new sign-in is revoked; ada's stays live.
        assert len(world.vendor.revoked) == 1
        assert world.vendor.revoked[0]["token"] != kept
        assert list(world.vendor.live_refresh) == [kept]

    async def test_an_account_linked_elsewhere_keeps_a_shared_grant(
        self, session_factory, tmp_path
    ) -> None:
        """At a vendor that revokes whole grants, revoking the new sign-in
        would end the holder's, which is the same account's through the same
        client."""
        world = _introspected_world(
            session_factory, tmp_path / "catalog", ends_grant=True
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            agent_id = await _grant_agent(session_factory, ada)
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
        assert refused.status_code == 409
        # The sign-in is in the holder's grant, so the message has no note.
        assert refused.json()["detail"] == (
            "This Example account is already linked to another Switch user "
            "in this Switch workspace. Remove that link first."
        )
        assert world.vendor.revoked == []
        await _issue(session_factory, world, agent_id)

    async def test_an_account_linked_elsewhere_through_another_client_is_not_revoked(
        self, session_factory, tmp_path
    ) -> None:
        """At a vendor that revokes whole grants, the new sign-in's client is
        shared by every workspace on the server, so revoking it could end a
        connection Switch keeps in another workspace."""
        world = _introspected_world(
            session_factory, tmp_path / "catalog", ends_grant=True
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            async with session_factory() as session:
                await session.execute(
                    update(ServiceConnection)
                    .where(ServiceConnection.user_id == ada.id)
                    .values(oauth_client_id="another-client")
                )
                await session.commit()
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
        assert refused.status_code == 409, refused.text
        assert world.vendor.revoked == []
        assert refused.json()["detail"].endswith(f" {NOT_REVOKED}")

    async def test_an_identify_refusal_revokes_the_sign_in_and_says_connect_again(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.vendor.fail["https://api.example.test/me"] = (401, {"error": "x"})
            refused = await console.complete(code)
            flow = (await console.status()).json()
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"] == "Example refused the sign-in. Connect again."
        assert flow["status"] == "failed"
        assert len(world.vendor.revoked) == 1

    async def test_an_account_linked_elsewhere_says_when_the_sign_in_was_not_revoked(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            world.vendor.fail[f"{ISSUER}/revoke"] = (500, {"error": "x"})
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
            flow = (await second.status()).json()
        assert refused.status_code == 409
        assert refused.json()["code"] == "account_linked_elsewhere"
        assert refused.json()["retryable"] is False
        # Removing Switch from the account would end ada's connection.
        assert refused.json()["detail"].endswith(
            " Switch could not revoke the sign-in Example just issued."
        )
        assert flow["error"] == refused.json()["detail"]

    async def test_an_account_linked_elsewhere_survives_a_failed_cleanup(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic discard failure")

        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            world.broker.discard_sign_in = broken  # type: ignore[method-assign]
            second = Console(client, grace)
            refused = await second.complete(await _loopback_code(world, second))
            flow = (await second.status()).json()
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "account_linked_elsewhere"
        assert refused.json()["detail"].endswith(
            " Switch could not check the sign-in Example just issued."
        )
        assert flow["status"] == "failed"
        assert flow["error"] == refused.json()["detail"]

    async def test_a_sign_in_that_fails_unexpectedly_fails_the_flow_and_says_why(
        self, session_factory, tmp_path, caplog, monkeypatch
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(world.broker, "connect", broken)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            failed = await console.complete(await _loopback_code(world, console))
            flow = (await console.status()).json()
        saved = "Switch couldn't save your Example connection. Connect again."
        assert (failed.status_code, failed.json()) == (500, {"detail": saved})
        assert (flow["status"], flow["error"]) == ("failed", saved)
        assert await _connection(session_factory, ada.id) is None
        assert any(
            record.levelname == "ERROR"
            and "from Switch Console failed" in record.message
            for record in caplog.records
        )

    async def test_an_outage_at_the_code_exchange_is_a_503_and_revokes_nothing(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.vendor.fail[f"{ISSUER}/token"] = (503, {"error": "x"})
            refused = await console.complete(code)
            flow = (await console.status()).json()
        assert refused.status_code == 503, refused.text
        assert flow["status"] == "failed"
        assert world.vendor.revoked == []
        assert await _connection(session_factory, ada.id) is None

    async def test_a_refusal_the_listener_was_sent_fails_the_flow_with_the_vendors_words(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            assert (await console.start()).status_code == 200
            forged = await console.fail(
                "server_error", "Denied.", secret=secrets.token_urlsafe(32)
            )
            assert forged.status_code == 400
            assert (await console.status()).json()["status"] == "pending"
            failed = await console.fail(
                "server_error", "Your identity provider refused <i>Example</i>"
            )
            assert failed.status_code == 204, failed.text
            assert (await console.status()).json() == {
                "status": "failed",
                "account": None,
                "error": (
                    "Example refused the sign-in: Your identity provider refused "
                    "Example."
                ),
                "warning": None,
            }
            # Once per flow: the refusal recorded stays.
            assert (await console.fail("access_denied", None)).status_code == 400
            assert "identity provider" in (await console.status()).json()["error"]
        assert world.vendor.token_requests == []

    async def test_declining_at_the_vendor_reads_as_cancelled(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            assert (await console.start()).status_code == 200
            assert (await console.fail("access_denied", None)).status_code == 204
            assert (await console.status()).json()["error"] == (
                "Example sign-in was cancelled."
            )

    async def test_a_sign_in_granted_only_reading_connects_read_only(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        mint = world.vendor.mint
        world.vendor.mint = lambda scopes, client_id: mint(["read:items"], client_id)  # type: ignore[method-assign]
        async with world.harness.client() as client:
            console = Console(client, ada)
            connected = await _loopback_connect(world, console)
            assert connected.json()["consent"] == "read"
        connection = await _connection(session_factory, ada.id)
        assert connection is not None and connection.consent == "read"


class TestLongCodes:
    """Atlassian's codes run past 2,000 characters (2,177 in a live sign-in)."""

    async def test_a_long_code_comes_back_to_console(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        world.vendor.code_length = 2177
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            assert len(code) == 2177
            assert (await console.complete(code)).status_code == 200

    async def test_a_long_code_comes_back_through_core(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        world.vendor.code_length = 2177
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            cookie = {
                f"switch_service_{console.state}": left.cookies[
                    f"switch_service_{console.state}"
                ]
            }
            back = urlsplit(world.vendor.authorize(left.headers["location"]))
            code = parse_qs(back.query)["code"][0]
            returned = await client.get(f"{back.path}?{back.query}", cookies=cookie)
            assert returned.status_code == 303
            assert _listener_code(returned.headers["location"], console.state) == code
            assert (await console.complete(code)).status_code == 200


class TestLoopbackPorts:
    async def test_signs_in_on_any_registered_port(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start(port=43124)
            assert started.status_code == 200, started.text
            back = urlsplit(world.vendor.authorize(started.json()["url"]))
            assert f"{back.scheme}://{back.netloc}{back.path}" == (
                f"http://127.0.0.1:43124{LOOPBACK_CALLBACK_PATH}"
            )
            code = parse_qs(back.query)["code"][0]
            assert (await console.complete(code)).status_code == 200

    async def test_refuses_a_port_the_vendor_would_not_take(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start(port=43999)
        assert refused.status_code == 409
        assert "port 43123, 43124" in refused.json()["detail"]
        assert await _flow_ids(session_factory) == set()


class _AskedOrganizationApps:
    """Organizations' apps on, none saved: which workspace each lookup is for."""

    def __init__(self) -> None:
        self.tenants: list[str] = []

    async def for_workspace(
        self, session: AsyncSession, tenant_id: str, service: str
    ) -> None:
        self.tenants.append(tenant_id)


class _UnreadableLater:
    """Organizations' apps on: none saved, until `now`, when the
    organization's app is one whose secrets Switch can't read."""

    def __init__(self) -> None:
        self.now = False

    async def for_workspace(
        self, session: AsyncSession, tenant_id: str, service: str
    ) -> OrganizationApp | None:
        if not self.now:
            return None
        return OrganizationApp(
            organization_id="organization",
            adapter=None,
            github_app=None,
            problem=UNREADABLE,
            changed_at=datetime.now(UTC),
        )


class TestCoreCallback:
    async def test_with_organizations_apps_the_browser_leaves_through_the_flows_workspace(
        self, session_factory, tmp_path
    ) -> None:
        asked = _AskedOrganizationApps()
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[core]",
            public_url=PUBLIC,
            organization_apps=asked,
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            started = await Console(client, ada).start()
            assert started.status_code == 200, started.text
            # The browser, signed in to nothing: the flow names the workspace.
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
        assert left.status_code == 307, left.text
        flow_tenant = (await _flow_row(session_factory, started.json()["id"])).tenant_id
        assert asked.tenants == [flow_tenant, flow_tenant]

    async def test_an_app_unusable_by_then_ends_the_flow_with_why(
        self, session_factory, tmp_path
    ) -> None:
        """The organization's app was usable when the sign-in started and is
        not when the browser leaves: the page says why, and so does the flow
        Console is waiting on."""
        unreadable = _UnreadableLater()
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[core]",
            public_url=PUBLIC,
            organization_apps=unreadable,
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            started = await Console(client, ada).start()
            assert started.status_code == 200, started.text
            unreadable.now = True
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))

        assert left.status_code == 503
        assert escape(UNREADABLE) in left.text
        row = await _flow_row(session_factory, started.json()["id"])
        assert row.status == "failed"
        assert row.error == UNREADABLE

    async def test_an_adapter_refusal_at_authorize_shows_its_reason(
        self, session_factory, tmp_path
    ) -> None:
        """Trying again cannot help, so the page and the flow say why."""
        world = _world(
            session_factory,
            tmp_path / "catalog",
            entry=OAUTH_ENTRY.replace(GET_IDENTITY, INTROSPECTION_IDENTITY),
            redirect="[core]",
            public_url=PUBLIC,
        )
        del world.vendor.metadata["introspection_endpoint"]
        ada = await add_member(session_factory, "ada")
        reason = (
            "Example's authorization server offers no token introspection, "
            "so Switch cannot tell whose sign-in this is."
        )
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            assert left.status_code == 502
            assert escape(reason) in left.text
            flow = (await console.status()).json()
        assert (flow["status"], flow["error"]) == ("failed", reason)

    async def test_an_outage_at_authorize_is_a_503_page_with_its_reason(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            world.vendor.fail[f"{ISSUER}/.well-known/oauth-authorization-server"] = (
                503,
                {"error": "x"},
            )
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            flow = (await console.status()).json()
        assert left.status_code == 503, left.text
        assert flow["status"] == "failed"
        assert escape(flow["error"]) in left.text

    async def test_a_client_refused_at_authorize_ends_the_flow_with_why(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        reason = "Example refused Switch's client."

        async def refused(self: OAuthAdapter, choices: object) -> str:
            raise ServiceAdapterError(reason)

        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            monkeypatch.setattr(OAuthAdapter, "client_id", refused)
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            flow = (await console.status()).json()
        assert left.status_code == 502, left.text
        assert escape(reason) in left.text
        assert (flow["status"], flow["error"]) == ("failed", reason)

    async def test_returns_through_core_straight_to_console(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            assert started.json()["mode"] == "core"
            assert started.json()["callback_url"] == f"{PUBLIC}{FLOWS}/callback"
            authorize = started.json()["url"]
            assert authorize.startswith(f"{PUBLIC}{FLOWS}/authorize?state=")

            left = await client.get(authorize.removeprefix(PUBLIC))
            assert left.status_code == 307
            cookie = left.cookies.get(f"switch_service_{console.state}")
            assert cookie
            vendor_url = left.headers["location"]
            assert parse_qs(urlsplit(vendor_url).query)["redirect_uri"] == [
                f"{PUBLIC}{FLOWS}/callback"
            ]
            # The authorize step is the flow's once.
            assert (await client.get(authorize.removeprefix(PUBLIC))).status_code == 400

            back = urlsplit(world.vendor.authorize(vendor_url))
            assert (
                f"{back.scheme}://{back.netloc}{back.path}"
                == f"{PUBLIC}{FLOWS}/callback"
            )
            query = parse_qs(back.query)
            code = query["code"][0]
            path = f"{back.path}?{back.query}"

            # Only the browser that left through Core may bring the code back,
            # and it is sent straight on to Console's listener, once.
            stranger = await client.get(path)
            assert stranger.status_code == 400
            returned = await client.get(
                path, cookies={f"switch_service_{console.state}": cookie}
            )
            assert returned.status_code == 303
            assert _listener_code(returned.headers["location"], console.state) == code
            assert "max-age=0" in returned.headers["set-cookie"].lower()
            again = await client.get(
                path, cookies={f"switch_service_{console.state}": cookie}
            )
            assert again.status_code == 400

            assert (await console.complete(code)).status_code == 200
        connection = await _connection(session_factory, ada.id)
        assert connection is not None and connection.account_id == "acct-1"
        [exchange] = [
            request
            for request in world.vendor.token_requests
            if request["grant_type"] == "authorization_code"
        ]
        assert exchange["redirect_uri"] == f"{PUBLIC}{FLOWS}/callback"

    @pytest.mark.parametrize(
        ("public_url", "secure"),
        [(PUBLIC, True), ("http://127.0.0.1:51001", False)],
    )
    async def test_the_cookie_is_secure_except_on_this_computer(
        self, session_factory, tmp_path, public_url, secure
    ) -> None:
        # A server Switch Console runs is reached over plain http on the
        # loopback address, where a Secure cookie may be dropped by the browser.
        # The callback Switch registered decides, not the URL a proxy reached
        # the server at.
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[core]",
            public_url=public_url,
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            authorize = started.json()["url"].removeprefix(public_url)
            left = await client.get(f"http://127.0.0.1:51001{authorize}")
            assert left.status_code == 307
            assert ("secure" in left.headers["set-cookie"].lower()) is secure

    async def test_a_refusal_at_the_vendor_fails_the_flow_with_what_it_said(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            cookie = {
                f"switch_service_{console.state}": left.cookies[
                    f"switch_service_{console.state}"
                ]
            }
            refusal = {
                "state": console.state,
                "error": "server_error",
                "error_description": "Your <b>identity provider</b> refused Example",
            }
            # Only the browser that left through Core can end its flow.
            stranger = await client.get(f"{FLOWS}/callback", params=refusal)
            assert stranger.status_code == 400
            assert (await console.status()).json()["status"] == "pending"

            returned = await client.get(
                f"{FLOWS}/callback", params=refusal, cookies=cookie
            )
            said = (
                "Example refused the sign-in: Your identity provider refused Example."
            )
            assert returned.status_code == 400
            assert f"<p>{said} Return to Switch Console.</p>" in returned.text
            assert (await console.status()).json() == {
                "status": "failed",
                "account": None,
                "error": said,
                "warning": None,
            }
        assert world.vendor.token_requests == []

    async def test_declining_at_the_vendor_reads_as_cancelled(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            returned = await client.get(
                f"{FLOWS}/callback",
                params={"state": console.state, "error": "access_denied"},
                cookies={
                    f"switch_service_{console.state}": left.cookies[
                        f"switch_service_{console.state}"
                    ]
                },
            )
            assert returned.status_code == 400
            assert "Example sign-in was cancelled." in returned.text
            assert (await console.status()).json()["error"] == (
                "Example sign-in was cancelled."
            )

    async def test_console_cannot_fail_a_flow_that_returns_through_core(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            await client.get(started.json()["url"].removeprefix(PUBLIC))
            assert (await console.fail("server_error", "Denied.")).status_code == 400
            assert (await console.status()).json()["status"] == "pending"

    async def test_a_code_cannot_skip_core(self, session_factory, tmp_path) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            back = urlsplit(world.vendor.authorize(left.headers["location"]))
            code = parse_qs(back.query)["code"][0]
            assert (await console.complete(code)).status_code == 400

    async def test_a_wrong_cookie_cannot_bring_the_code_back(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            back = urlsplit(world.vendor.authorize(left.headers["location"]))
            returned = await client.get(
                f"{back.path}?{back.query}",
                cookies={f"switch_service_{console.state}": secrets.token_urlsafe(32)},
            )
            assert returned.status_code == 400
        assert (await _flow_row(session_factory, console.state)).status == "authorizing"

    async def test_core_mode_needs_a_public_address(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", redirect="[core]")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start()
        assert refused.status_code == 409
        assert "GATEWAY_PUBLIC_URL" in refused.json()["detail"]


class TestTheWayBackTheServerNames:
    """An entry that lists both ways back signs in through Switch Console
    unless the server names Core's callback (`SERVICE_SIGN_IN_REDIRECT`). Its
    client lists Core's callback either way, for sign-ins started on the
    web."""

    LOOPBACK = [
        f"http://127.0.0.1:{port}{LOOPBACK_CALLBACK_PATH}" for port in (43123, 43124)
    ]

    async def test_unnamed_it_returns_to_console_and_registers_both(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", public_url=PUBLIC)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            assert (started.json()["mode"], started.json()["callback_url"]) == (
                "loopback",
                None,
            )
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            assert (await console.complete(code)).status_code == 200
        [registration] = world.vendor.registrations
        assert registration["redirect_uris"] == [
            *self.LOOPBACK,
            f"{PUBLIC}/gateway/service-connections/example/flows/callback",
        ]

    async def test_named_core_returns_through_the_callback_registered_for_it(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", public_url=PUBLIC, named="core"
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            assert (started.json()["mode"], started.json()["callback_url"]) == (
                "core",
                f"{PUBLIC}{FLOWS}/callback",
            )
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            cookie = f"switch_service_{console.state}"
            # The fake vendor refuses a redirect the client was not registered with.
            back = urlsplit(world.vendor.authorize(left.headers["location"]))
            returned = await client.get(
                f"{back.path}?{back.query}", cookies={cookie: left.cookies[cookie]}
            )
            code = _listener_code(returned.headers["location"], console.state)
            assert (await console.complete(code)).status_code == 200
        [registration] = world.vendor.registrations
        assert registration["redirect_uris"] == [
            *self.LOOPBACK,
            f"{PUBLIC}{FLOWS}/callback",
        ]

    async def test_named_core_without_a_public_url_returns_to_console(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", named="core")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            assert started.status_code == 200, started.text
            assert (started.json()["mode"], started.json()["callback_url"]) == (
                "loopback",
                None,
            )
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            assert (await console.complete(code)).status_code == 200


class Browser:
    """The gateway's side of a sign-in started on the web: a browser signed
    in to Switch as `user`, holding whatever cookies Core sets on it."""

    def __init__(self, client: httpx.AsyncClient, user: User) -> None:
        self.client = client
        self.user = user
        self.flow_cookies: dict[str, str] = {}

    def cookies(self) -> dict[str, str]:
        return {**cookies_for(self.user), **self.flow_cookies}

    async def start(
        self,
        service: str = "example",
        origin: str = PUBLIC,
        choices: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self.client.post(
            f"/gateway/service-connections/{service}/flows/web",
            cookies=cookies_for(self.user),
            headers={"Origin": origin},
            json=None if choices is None else {"choices": choices},
        )

    async def leave(self, authorize_url: str) -> httpx.Response:
        """Follow the authorize step, keeping the cookie it marks the browser with."""
        left = await self.client.get(
            authorize_url.removeprefix(PUBLIC), cookies=self.cookies()
        )
        self.flow_cookies.update(left.cookies)
        return left

    async def back(self, callback_url: str) -> httpx.Response:
        parts = urlsplit(callback_url)
        return await self.client.get(
            f"{parts.path}?{parts.query}", cookies=self.cookies()
        )


def _returned_to_page(response: httpx.Response, state: str) -> None:
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/connectors/example?sign_in={state}"


async def _web_status(browser: Browser, state: str) -> dict:
    status = await browser.client.get(
        f"{FLOWS}/{state}", cookies=cookies_for(browser.user)
    )
    assert status.status_code == 200, status.text
    return status.json()


MANUAL = OAUTH_ENTRY.replace(
    "    redirect: [loopback, core]\n",
    "    redirect: [loopback, core]\n    manual_sign_in: true\n",
)


class TestPaste:
    """A manual-step sign-in started in the gateway: the vendor sends the
    browser to the loopback address, where nothing listens, and the person
    pastes that address back for Core to finish."""

    async def _start(self, client, user) -> httpx.Response:
        return await client.post(f"{FLOWS}/paste", cookies=cookies_for(user))

    async def test_connects_from_a_pasted_address(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", entry=MANUAL, public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            started = await self._start(client, ada)
            assert started.status_code == 200, started.text
            state = started.json()["id"]
            landed = world.vendor.authorize(started.json()["url"])
            # The last listed port: Switch Console listens on the first free one.
            assert landed.startswith("http://127.0.0.1:43124/")
            # Copied without its scheme and with a stray line break.
            pasted = landed.removeprefix("http://").replace("&", "\n&", 1)
            finished = await client.post(
                f"{FLOWS}/{state}/paste",
                cookies=cookies_for(ada),
                json={"address": pasted},
            )
            assert finished.status_code == 200, finished.text
            # Pasted again, after it connected: nothing more to do.
            again = await client.post(
                f"{FLOWS}/{state}/paste",
                cookies=cookies_for(ada),
                json={"address": landed},
            )
            assert again.status_code == 200, again.text
            assert again.json()["already"] is True
            assert again.json()["account"] == "ada@example.test"
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.external_identity, connection.status) == (
            "ada@example.test",
            "active",
        )

    async def test_refuses_an_address_from_another_sign_in(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", entry=MANUAL, public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            mine = await self._start(client, ada)
            theirs = await self._start(client, grace)
            landed = world.vendor.authorize(theirs.json()["url"])
            # Ada pastes the address from Grace's sign-in into her own.
            refused = await client.post(
                f"{FLOWS}/{mine.json()['id']}/paste",
                cookies=cookies_for(ada),
                json={"address": landed},
            )
            assert refused.status_code == 400
            assert "didn't start here" in refused.json()["detail"]
            # Nor can Ada finish Grace's sign-in.
            other = await client.post(
                f"{FLOWS}/{theirs.json()['id']}/paste",
                cookies=cookies_for(ada),
                json={"address": landed},
            )
            assert other.status_code in (404, 410)
        assert await _connection(session_factory, ada.id) is None
        assert await _connection(session_factory, grace.id) is None

    async def test_says_what_is_wrong_with_the_address(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", entry=MANUAL, public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            started = await self._start(client, ada)
            state = started.json()["id"]
            wrong = await client.post(
                f"{FLOWS}/{state}/paste",
                cookies=cookies_for(ada),
                json={"address": "https://vendor.example.test/consent"},
            )
            assert wrong.status_code == 400
            assert "starting 127.0.0.1" in wrong.json()["detail"]
            declined = await client.post(
                f"{FLOWS}/{state}/paste",
                cookies=cookies_for(ada),
                json={
                    "address": "http://127.0.0.1:43123/callback?error=access_denied"
                    f"&state={state}"
                },
            )
            # Declining ends the sign-in: the dashboard offers to start again.
            assert declined.status_code == 410
            assert declined.json()["detail"] == "Example sign-in was cancelled."
            again = await client.post(
                f"{FLOWS}/{state}/paste",
                cookies=cookies_for(ada),
                json={
                    "address": f"http://127.0.0.1:43123/callback?code=x&state={state}"
                },
            )
            assert again.status_code == 410
            assert again.json()["detail"].startswith("This sign-in has ended.")

    async def test_says_why_the_vendor_refused_when_it_sends_no_state(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", entry=MANUAL, public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            started = await self._start(client, ada)
            refused = await client.post(
                f"{FLOWS}/{started.json()['id']}/paste",
                cookies=cookies_for(ada),
                json={
                    "address": "localhost:43123/callback?error=invalid_scope"
                    "&error_description=Scope+not+allowed"
                },
            )
        assert refused.status_code == 410
        assert refused.json()["detail"] == (
            "Example refused the sign-in: Scope not allowed."
        )

    async def test_is_offered_where_the_server_says_so(
        self, session_factory, tmp_path
    ) -> None:
        """A server at a loopback address offers only the direct sign-in,
        unless it always offers the manual step; one with no public address
        offers it, as its only web sign-in."""
        cases = [
            ("http://localhost:5173", "auto", 409),
            ("http://localhost:5173", "always", 200),
            (None, "auto", 200),
            (PUBLIC, "auto", 200),
        ]
        for index, (public_url, manual, status) in enumerate(cases):
            world = _world(
                session_factory,
                tmp_path / f"catalog-{index}",
                entry=MANUAL,
                public_url=public_url,
                manual=manual,
            )
            ada = await add_member(session_factory, f"ada-{index}")
            async with world.harness.client() as client:
                started = await self._start(client, ada)
            assert started.status_code == status, (public_url, manual, started.text)

    async def test_only_an_entry_that_offers_it_starts_one(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", public_url=PUBLIC)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await self._start(client, ada)
        assert refused.status_code == 409
        assert await _flow_ids(session_factory) == set()


class TestWeb:
    """A sign-in started in the gateway, which Core finishes at its callback
    for the person whose browser it is, then returns to the connector page."""

    async def test_connects_from_the_browser_and_returns_to_the_connector_page(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            assert started.status_code == 200, started.text
            state = started.json()["id"]
            assert started.json()["url"] == f"{PUBLIC}{FLOWS}/authorize?state={state}"

            left = await browser.leave(started.json()["url"])
            assert left.status_code == 307, left.text
            callback = world.vendor.authorize(left.headers["location"])
            assert callback.startswith(f"{PUBLIC}{FLOWS}/callback?")

            returned = await browser.back(callback)
            _returned_to_page(returned, state)
            assert "max-age=0" in returned.headers["set-cookie"].lower()
            assert await _web_status(browser, state) == {
                "status": "connected",
                "account": "ada@example.test",
                "error": None,
                "warning": None,
            }
            # The page reads the outcome once, then drops the flow.
            dropped = await client.delete(f"{FLOWS}/{state}", cookies=cookies_for(ada))
            assert dropped.status_code == 204

        # The same record a sign-in from Switch Console writes.
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.account_id, connection.external_identity) == (
            "acct-1",
            "ada@example.test",
        )
        assert (connection.consent, connection.status) == ("write", "active")
        assert await _flow_ids(session_factory) == set()

    async def test_only_the_browser_of_whoever_started_it_finishes_it(
        self, session_factory, tmp_path, caplog
    ) -> None:
        """Someone starts a sign-in and sends the link to another person: had
        it finished in their browser, their account at the vendor would be
        connected as the person who started it."""
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            mallory = Browser(client, ada)
            started = await mallory.start()
            url = started.json()["url"]
            state = started.json()["id"]

            # The link refuses another person's browser, and one signed in to
            # nothing, before either reaches the vendor.
            victim = Browser(client, grace)
            assert (await victim.leave(url)).status_code == 403
            anonymous = await client.get(url.removeprefix(PUBLIC))
            assert anonymous.status_code == 403
            assert world.vendor.authorizations == []

            # Nor can another person's browser bring a code back with the
            # owner's cookie.
            left = await mallory.leave(url)
            callback = world.vendor.authorize(left.headers["location"])
            victim.flow_cookies = dict(mallory.flow_cookies)
            refused = await victim.back(callback)
            assert refused.status_code == 403
            assert "started by someone else" in refused.text
            assert any(
                record.levelname == "WARNING"
                and "not signed in as the person who started it" in record.message
                for record in caplog.records
            )
            assert world.vendor.token_requests == []
            assert await _connection(session_factory, grace.id) is None
            assert await _connection(session_factory, ada.id) is None

            # The refusal spent nothing: the owner's browser still finishes.
            _returned_to_page(await mallory.back(callback), state)
        assert await _connection(session_factory, ada.id) is not None

    async def test_the_browser_must_be_the_one_that_left(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            state = started.json()["id"]
            left = await browser.leave(started.json()["url"])
            callback = world.vendor.authorize(left.headers["location"])
            browser.flow_cookies = {}
            _returned_to_page(await browser.back(callback), state)
            status = await _web_status(browser, state)
        assert status["status"] == "failed"
        assert (
            status["error"] == "Example sign-in could not be verified. Connect again."
        )
        assert world.vendor.token_requests == []
        assert await _connection(session_factory, ada.id) is None

    async def test_a_sign_in_that_fails_unexpectedly_still_returns_to_the_page(
        self, session_factory, tmp_path, caplog, monkeypatch
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(world.broker, "connect", broken)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            state = started.json()["id"]
            left = await browser.leave(started.json()["url"])
            returned = await browser.back(
                world.vendor.authorize(left.headers["location"])
            )
            _returned_to_page(returned, state)
            status = await _web_status(browser, state)
        assert (status["status"], status["error"]) == (
            "failed",
            "Switch couldn't save your Example connection. Connect again.",
        )
        assert any(
            record.levelname == "ERROR" and "from the web failed" in record.message
            for record in caplog.records
        )

    async def test_a_cancelled_sign_in_says_so_on_the_page(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            state = started.json()["id"]
            await browser.leave(started.json()["url"])
            declined = f"{PUBLIC}{FLOWS}/callback?state={state}&error=access_denied"
            _returned_to_page(await browser.back(declined), state)
            status = await _web_status(browser, state)
        assert (status["status"], status["error"]) == (
            "failed",
            "Example sign-in was cancelled.",
        )

    async def test_an_account_linked_to_someone_else_says_why_on_the_page(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            for user in (grace, ada):
                browser = Browser(client, user)
                started = await browser.start()
                state = started.json()["id"]
                left = await browser.leave(started.json()["url"])
                returned = await browser.back(
                    world.vendor.authorize(left.headers["location"])
                )
                _returned_to_page(returned, state)
            status = await _web_status(browser, state)
        assert status["status"] == "failed"
        assert "already linked to another Switch user" in status["error"]
        assert await _connection(session_factory, ada.id) is None

    async def test_switch_console_cannot_complete_a_web_sign_in(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            left = await browser.leave(started.json()["url"])
            callback = urlsplit(world.vendor.authorize(left.headers["location"]))
            console = Console(client, ada)
            console.state = started.json()["id"]
            code = parse_qs(callback.query)["code"][0]
            assert (await console.complete(code)).status_code == 400
        assert world.vendor.token_requests == []

    async def test_a_sign_in_that_returns_only_to_console_cannot_start_on_the_web(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback]",
            public_url=PUBLIC,
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Browser(client, ada).start()
        assert refused.status_code == 409
        assert "Connect it from Switch Console" in refused.json()["detail"]
        assert await _flow_ids(session_factory) == set()

    async def test_the_list_says_what_cannot_be_connected_on_the_web(
        self, session_factory, tmp_path
    ) -> None:
        """Atlassian returns sign-ins only to Console's listener; a key is
        pasted; a placeholder can't connect; and Google and GitHub can't be
        connected here at all, this world having neither's app."""
        world = _world(session_factory, tmp_path / "catalog", public_url=PUBLIC)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            listed = await client.get(
                "/gateway/service-connections", cookies=cookies_for(ada)
            )
        assert listed.status_code == 200, listed.text
        by_slug = {c["slug"]: c for c in listed.json()["connections"]}
        for slug in ("atlassian", "datadog", "monday", "github", "google-workspace"):
            assert by_slug[slug]["web_sign_in"] is False, slug

    async def test_the_list_names_what_the_vendors_admin_must_allow(
        self, session_factory, tmp_path
    ) -> None:
        """An entry whose vendor's admin must allow Core's callback says who
        allows it, where, and this server's callback to add; a server with no
        public URL has no callback to allow."""
        allowing = OAUTH_ENTRY.replace(
            "    redirect: [loopback, core]\n",
            "    redirect: [loopback, core]\n" + ALLOW_LIST,
        )
        for public_url in (PUBLIC, None):
            root = tmp_path / f"catalog-{public_url is None}"
            world = _world(session_factory, root, entry=allowing, public_url=public_url)
            definition = load_catalog(root)["example"].definition
            said = web_allow_list(definition, world.flows)
            if public_url is None:
                assert said is None
            else:
                assert said == {
                    "admin": "An Example admin",
                    "steps": "In Example, open Settings and add Switch's address.",
                    "docs": "https://docs.example.test/allow",
                    "callback_url": (
                        f"{PUBLIC}/gateway/service-connections/example/flows/callback"
                    ),
                }

    async def test_both_ways_back_connect_on_the_web_whichever_way_the_server_names(
        self, session_factory, tmp_path
    ) -> None:
        """An entry listing both ways back connects on the web through Core's
        callback, whichever way Console's sign-ins come back."""
        for named, web in ((None, True), ("loopback", True), ("core", True)):
            world = _world(
                session_factory,
                tmp_path / f"catalog-{named}",
                public_url=PUBLIC,
                named=named,
            )
            catalog = load_catalog(tmp_path / f"catalog-{named}")
            assert world.flows.web_ready(catalog["example"].definition) is web
            ada = await add_member(session_factory, f"ada-{named}")
            async with world.harness.client() as client:
                started = await Browser(client, ada).start()
            assert started.status_code == (200 if web else 409), started.text

    async def test_a_page_open_at_another_address_is_told_where_to_connect(
        self, session_factory, tmp_path
    ) -> None:
        """The vendor returns the browser to the public address, where the
        Switch session would be missing for a page open on another host."""
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            refused = await browser.start(origin="https://switch.internal.example")
            # Another port on the same host shares its cookies.
            other_port = await browser.start(origin="https://switch.example.com:8443")
        assert refused.status_code == 409
        # Both addresses, so the advice does not read as the same one twice.
        assert refused.json()["detail"] == (
            "You're on https://switch.internal.example; Example returns sign-ins "
            "to https://switch.example.com. Open Switch at "
            "https://switch.example.com and connect from there. If that brings "
            "you back here, ask whoever runs Switch to have Example return "
            "sign-ins to https://switch.internal.example."
        )
        assert other_port.status_code == 200, other_port.text

    async def test_switched_off_before_the_return_the_sign_in_is_revoked(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[core]\n    revocation_discovered: true",
            public_url=PUBLIC,
            workspace_gate=True,
        )
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, True, ada)
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start()
            state = started.json()["id"]
            left = await browser.leave(started.json()["url"])
            callback = world.vendor.authorize(left.headers["location"])
            await _switch(session_factory, False, ada)
            _returned_to_page(await browser.back(callback), state)
            status = await _web_status(browser, state)
        assert (status["status"], status["error"]) == (
            "failed",
            WORKSPACE_REFUSAL["detail"],
        )
        assert await _connection(session_factory, ada.id) is None
        assert [form["token_type_hint"] for form in world.vendor.revoked] == [
            "refresh_token"
        ]
        assert world.vendor.live_refresh == {}

    async def test_a_web_sign_in_replaces_one_started_in_console(
        self, session_factory, tmp_path
    ) -> None:
        """One sign-in per person at a time, whichever way it started."""
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            assert (await console.start()).status_code == 200
            browser = Browser(client, ada)
            started = await browser.start()
            assert (await console.status()).status_code == 410
            left = await browser.leave(started.json()["url"])
            returned = await browser.back(
                world.vendor.authorize(left.headers["location"])
            )
            _returned_to_page(returned, started.json()["id"])
        assert await _connection(session_factory, ada.id) is not None

    async def test_the_operator_finishes_a_sign_in_in_a_workspace_they_entered(
        self, session_factory, tmp_path
    ) -> None:
        """The operator may bind any workspace, on platform access: the return
        lets them in as starting it did."""
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        async with session_factory() as session:
            operator = User(name="op", email="op@example.invalid", role="admin")
            session.add(operator)
            await session.commit()
        async with world.harness.client() as client:
            browser = Browser(client, operator)
            started = await browser.start()
            assert started.status_code == 200, started.text
            left = await browser.leave(started.json()["url"])
            assert left.status_code == 307, left.text
            returned = await browser.back(
                world.vendor.authorize(left.headers["location"])
            )
            _returned_to_page(returned, started.json()["id"])
        assert await _connection(session_factory, operator.id) is not None


class TestRefusals:
    async def test_a_switched_off_service_cannot_be_connected(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", disabled={"example": "Not here yet."}
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start()
        assert refused.status_code == 403
        assert refused.json() == {
            "detail": "Not here yet.",
            "code": "forbidden",
            "retryable": False,
        }

    async def test_github_keeps_its_own_sign_in(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start("github")
        assert refused.status_code == 404
        assert "its own sign-in" in refused.json()["detail"]


class TestRefusedOnTheWay:
    """A sign-in refused before Core takes a code fails at once with the
    reason, rather than read pending until it expires."""

    async def test_an_app_removed_before_the_browser_leaves(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            world.broker.replace_adapter("example", None)
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            flow = (await console.status()).json()
        said = await availability(world.broker, "example")
        assert said is not None
        assert left.status_code == 503
        assert (flow["status"], flow["error"]) == ("failed", said)
        assert f"<p>{escape(said)}</p>" in left.text
        assert world.vendor.authorizations == []

    async def test_a_vendor_that_will_not_register_switch(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory, tmp_path / "catalog", redirect="[core]", public_url=PUBLIC
        )
        world.vendor.fail[f"{ISSUER}/register"] = (400, {})
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start()
            left = await client.get(started.json()["url"].removeprefix(PUBLIC))
            flow = (await console.status()).json()
        said = "Example refused to register Switch as a client (HTTP 400)."
        assert left.status_code == 502
        assert (flow["status"], flow["error"]) == ("failed", said)
        assert f"<p>{said}</p>" in left.text

    async def test_an_app_removed_before_the_code_is_handed_back(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.broker.replace_adapter("example", None)
            refused = await console.complete(code)
            flow = (await console.status()).json()
        assert refused.status_code == 503
        assert (flow["status"], flow["error"]) == (
            "failed",
            await availability(world.broker, "example"),
        )
        assert world.vendor.token_requests == []


WORKSPACE_REFUSAL = {
    "detail": (
        "Example is not enabled in this workspace. Ask a workspace admin; they "
        "switch it on under Connectors in Switch Console."
    ),
    "code": "forbidden",
    "retryable": False,
}


async def _switch(
    session_factory: async_sessionmaker[AsyncSession], enabled: bool, admin: User
) -> None:
    async with session_factory() as session:
        await WorkspaceServiceStore().set_enabled(session, "example", enabled, admin.id)
        await session.commit()


class TestWorkspaceSwitch:
    async def test_a_service_the_workspace_switched_off_is_refused_before_the_vendor(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", workspace_gate=True)
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, False, ada)
        async with world.harness.client() as client:
            refused = await Console(client, ada).start()
        assert refused.status_code == 403
        assert refused.json() == WORKSPACE_REFUSAL
        assert world.vendor.paths == []
        assert world.vendor.registrations == []
        assert await _flow_ids(session_factory) == set()

    async def test_switched_back_on_it_proceeds(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", workspace_gate=True)
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, False, ada)
        await _switch(session_factory, True, ada)
        async with world.harness.client() as client:
            started = await Console(client, ada).start()
        assert started.status_code == 200, started.text

    async def test_with_the_gate_off_the_switch_is_ignored(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", workspace_gate=False)
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, False, ada)
        async with world.harness.client() as client:
            started = await Console(client, ada).start()
        assert started.status_code == 200, started.text

    async def test_switched_off_mid_sign_in_the_issued_sign_in_is_revoked(
        self, session_factory, tmp_path
    ) -> None:
        # Revoking at the endpoint the vendor advertises, as Atlassian does.
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
            workspace_gate=True,
        )
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, True, ada)
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            await _switch(session_factory, False, ada)
            refused = await console.complete(code)
        assert refused.status_code == 403
        assert refused.json() == WORKSPACE_REFUSAL
        assert await _connection(session_factory, ada.id) is None
        # The one refresh token the vendor issued for this sign-in is revoked.
        assert [form["token_type_hint"] for form in world.vendor.revoked] == [
            "refresh_token"
        ]
        assert world.vendor.live_refresh == {}
        flow = await _flow_row(session_factory, console.state)
        assert (flow.status, flow.encrypted_result) == ("failed", None)
        assert flow.error == WORKSPACE_REFUSAL["detail"]

    async def test_switched_off_mid_sign_in_at_a_whole_grant_vendor_nothing_is_revoked(
        self, session_factory, tmp_path
    ) -> None:
        """With no connection kept here, the same account can still have one
        kept in another workspace through the same client."""
        world = _introspected_world(
            session_factory, tmp_path / "catalog", ends_grant=True, workspace_gate=True
        )
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, True, ada)
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            await _switch(session_factory, False, ada)
            refused = await console.complete(code)
        assert refused.status_code == 403
        assert refused.json() == {
            **WORKSPACE_REFUSAL,
            "detail": f"{WORKSPACE_REFUSAL['detail']} {NOT_REVOKED}",
        }
        assert world.vendor.revoked == []
        assert await _connection(session_factory, ada.id) is None

    async def test_a_sign_in_that_cannot_be_revoked_says_what_to_do(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", workspace_gate=True)
        ada = await add_member(session_factory, "ada")
        await _switch(session_factory, True, ada)
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            await _switch(session_factory, False, ada)
            refused = await console.complete(code)
        assert refused.status_code == 403
        assert refused.json() == {
            **WORKSPACE_REFUSAL,
            "detail": WORKSPACE_REFUSAL["detail"]
            + " Remove Switch under Connected apps in Example.",
        }
        assert await _connection(session_factory, ada.id) is None

    async def test_a_sign_in_whose_account_cannot_be_read_is_revoked(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(
            session_factory,
            tmp_path / "catalog",
            redirect="[loopback, core]\n    revocation_discovered: true",
        )
        world.vendor.fail[world.vendor.identity_url] = (403, {})
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            refused = await console.complete(code)
        assert refused.status_code == 400
        unread = "Example would not say whose sign-in this is (HTTP 403)."
        assert refused.json()["detail"] == unread
        assert [form["token_type_hint"] for form in world.vendor.revoked] == [
            "refresh_token"
        ]
        assert world.vendor.live_refresh == {}
        flow = await _flow_row(session_factory, console.state)
        assert (flow.status, flow.error) == ("failed", unread)

    async def test_an_unread_sign_in_that_cannot_be_revoked_says_what_to_do(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        world.vendor.fail[world.vendor.identity_url] = (403, {})
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            refused = await console.complete(code)
        assert refused.status_code == 400
        told = (
            "Example would not say whose sign-in this is (HTTP 403). Remove "
            "Switch under Connected apps in Example."
        )
        assert refused.json()["detail"] == told
        flow = await _flow_row(session_factory, console.state)
        assert (flow.status, flow.error) == ("failed", told)
        assert await _connection(session_factory, ada.id) is None


def _introspected_world(
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    *,
    ends_grant: bool = False,
    workspace_gate: bool = False,
) -> World:
    """The example entry read as Notion is: by introspection, as the
    workspace and the user, with the sign-in revoked where it is advertised.
    `ends_grant`: a revocation ends every sign-in of the account through the
    client, as Google's does."""
    revocation = "    revocation_discovered: true\n"
    if ends_grant:
        revocation += "    revocation_ends_grant: true\n"
    return _world(
        session_factory,
        root,
        entry=OAUTH_ENTRY.replace(GET_IDENTITY, INTROSPECTION_IDENTITY).replace(
            "    redirect: [loopback, core]\n",
            "    redirect: [loopback, core]\n" + revocation,
        ),
        workspace_gate=workspace_gate,
    )


async def _grant_agent(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> str:
    """An agent of the owner's, granted the owner's connection as it is now."""
    connection = await _connection(session_factory, owner.id)
    assert connection is not None
    async with session_factory() as session:
        agent = await add_agent(session, name="planner", owner_id=owner.id)
        await STORE.save_grant(
            session,
            agent_id=agent.id,
            owner_id=owner.id,
            service="example",
            access="write",
            tool_mode="deny",
            tools=[],
            resources={},
            chosen_resources={},
            account_id=connection.account_id,
            created_by=owner.id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()
        return agent.id


async def _issue(
    session_factory: async_sessionmaker[AsyncSession], world: World, agent_id: str
):
    async with session_factory() as session:
        return await world.broker.issue(
            session, agent_id, Principal.agent_key(), "example"
        )


class TestIntrospectedAccount:
    async def test_switching_notion_workspace_replaces_the_connection_and_needs_a_new_grant(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        world.vendor.introspected.update(workspace_id="ws-A", user_id="user-1")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            first = await _connection(session_factory, ada.id)
            assert first is not None
            old_refresh = json.loads(TEST_KEYRING.decrypt(first.encrypted_secret))[
                "refresh_token"
            ]
            agent_id = await _grant_agent(session_factory, ada)
            await _issue(session_factory, world, agent_id)

            world.vendor.introspected.update(workspace_id="ws-B")
            await _loopback_connect(world, Console(client, ada))

        async with session_factory() as session:
            rows = list(
                await session.scalars(
                    select(ServiceConnection).where(ServiceConnection.user_id == ada.id)
                )
            )
        assert [row.account_id for row in rows] == ["ws-B:user-1"]
        assert [form["token"] for form in world.vendor.revoked] == [old_refresh]
        with pytest.raises(ServiceError) as refused:
            await _issue(session_factory, world, agent_id)
        assert refused.value.code == "grant_account_changed"

    async def test_reconnecting_the_same_workspace_keeps_the_grant(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            agent_id = await _grant_agent(session_factory, ada)
            await _loopback_connect(world, Console(client, ada))
        issued = await _issue(session_factory, world, agent_id)
        assert issued.token in world.vendor.live_access

    async def test_the_ids_in_the_token_response_are_never_stored(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        world.vendor.token_extras = {"workspace_id": "ws-token", "user_id": "u-token"}
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert connection.account_id == "ws-1:user-1"

    async def test_a_sign_in_without_introspection_is_refused_and_keeps_the_connection(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
        agent_id = await _grant_agent(session_factory, ada)
        kept = await _connection(session_factory, ada.id)
        assert kept is not None
        flows_before = await _flow_ids(session_factory)

        # The adapter keeps the endpoints it discovered, so a vendor that
        # stops advertising introspection is a new world built without it.
        lapsed = _introspected_world(session_factory, tmp_path / "lapsed")
        del lapsed.vendor.metadata["introspection_endpoint"]
        async with lapsed.harness.client() as client:
            refused = await Console(client, ada).start()
        assert refused.status_code == 502
        assert refused.json()["detail"] == (
            "Example's authorization server offers no token introspection, "
            "so Switch cannot tell whose sign-in this is."
        )
        assert await _flow_ids(session_factory) <= flows_before
        after = await _connection(session_factory, ada.id)
        assert after is not None
        assert (
            after.account_id,
            after.encrypted_secret,
            after.secret_revision,
            after.status,
        ) == (kept.account_id, kept.encrypted_secret, kept.secret_revision, kept.status)
        issued = await _issue(session_factory, world, agent_id)
        assert issued.token in world.vendor.live_access

    async def test_a_sign_in_whose_account_cannot_be_read_is_revoked(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        world.vendor.introspected = {}
        async with world.harness.client() as client:
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
            assert refused.status_code == 400, refused.text
            assert "did not name the account" in refused.json()["detail"]
            assert (await console.status()).json()["error"] == refused.json()["detail"]
        assert [form["token_type_hint"] for form in world.vendor.revoked] == [
            "refresh_token"
        ]
        assert world.vendor.live_refresh == {}
        assert await _connection(session_factory, ada.id) is None

    async def test_an_unreadable_account_keeps_a_shared_grant(
        self, session_factory, tmp_path
    ) -> None:
        """At a vendor that revokes whole grants, the new sign-in may be in
        the grant of the one Switch keeps, so it is not revoked."""
        world = _introspected_world(
            session_factory, tmp_path / "catalog", ends_grant=True
        )
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            agent_id = await _grant_agent(session_factory, ada)
            world.vendor.introspected = {}
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
        assert refused.status_code == 400, refused.text
        assert world.vendor.revoked == []
        assert refused.json()["detail"].endswith(f" {NOT_REVOKED}")
        await _issue(session_factory, world, agent_id)

    async def test_an_unreadable_account_is_not_revoked_where_another_person_may_hold_it(
        self, session_factory, tmp_path
    ) -> None:
        """At a vendor that revokes whole grants, the unknown account can be
        one another person holds through the same client."""
        world = _introspected_world(
            session_factory, tmp_path / "catalog", ends_grant=True
        )
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            world.vendor.introspected = {}
            console = Console(client, grace)
            refused = await console.complete(await _loopback_code(world, console))
            flow = (await console.status()).json()
        assert refused.status_code == 400, refused.text
        assert world.vendor.revoked == []
        assert refused.json()["detail"].endswith(f" {NOT_REVOKED}")
        assert flow["error"] == refused.json()["detail"]

    async def test_a_failed_discard_still_fails_the_flow(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        world.vendor.introspected = {}

        async def broken(*args, **kwargs):
            raise RuntimeError("synthetic discard failure")

        world.broker.discard_sign_in = broken  # type: ignore[method-assign]
        async with world.harness.client() as client:
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
            flow = (await console.status()).json()
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"] == (
            "Example did not name the account's id. Switch could not check the "
            "sign-in Example just issued."
        )
        assert flow["status"] == "failed"
        assert flow["error"] == refused.json()["detail"]

    async def test_a_cancelled_discard_fails_the_flow_as_interrupted(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        world.vendor.introspected = {}

        async def cancelled(signed_in: SignIn) -> str | None:
            raise asyncio.CancelledError

        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            tenant_id = (await _flow_row(session_factory, console.state)).tenant_id
            flow = await world.flows.owned(console.state, tenant_id, ada.id)
            async with session_factory() as session:
                _, adapter = await world.broker.sign_in(session, "example")
            with pytest.raises(asyncio.CancelledError):
                await world.flows.complete(
                    flow,
                    completion_secret=console.secret,
                    code=code,
                    adapter=adapter,
                    discard=cancelled,
                )
            stored = (await console.status()).json()
        assert (stored["status"], stored["error"]) == ("failed", INTERRUPTED)

    async def test_an_unrevoked_sign_in_says_where_to_remove_it(
        self, session_factory, tmp_path
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        world.vendor.introspected = {}
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.vendor.fail[f"{ISSUER}/revoke"] = (500, {"error": "x"})
            refused = await console.complete(code)
            flow = (await console.status()).json()
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"].endswith(
            " Switch could not revoke the sign-in Example just issued. Remove "
            "Switch from your Example account's connected apps."
        )
        assert flow["error"] == refused.json()["detail"]

    async def test_an_unrevoked_sign_in_beside_a_kept_connection_gives_no_advice(
        self, session_factory, tmp_path
    ) -> None:
        """Removing Switch at the vendor would end the kept connection too."""
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _loopback_connect(world, Console(client, ada))
            world.vendor.introspected = {}
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.vendor.fail[f"{ISSUER}/revoke"] = (500, {"error": "x"})
            refused = await console.complete(code)
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"].endswith(
            " Switch could not revoke the sign-in Example just issued."
        )

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_an_unavailable_vendor_at_identify_is_a_503(
        self, session_factory, tmp_path, status
    ) -> None:
        world = _introspected_world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            code = await _loopback_code(world, console)
            world.vendor.fail[f"{ISSUER}/introspect"] = (status, {"error": "x"})
            refused = await console.complete(code)
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"].startswith("Example is unavailable")
            flow = (await console.status()).json()
        assert flow["status"] == "failed"
        assert flow["error"] == refused.json()["detail"]
        assert await _connection(session_factory, ada.id) is None
        assert [form["token_type_hint"] for form in world.vendor.revoked] == [
            "refresh_token"
        ]


SITES = ("example.test", "eu.example.test")


class SitesWorld:
    def __init__(
        self, harness: Harness, sites: FakeSites, broker: ServiceBroker
    ) -> None:
        self.harness = harness
        self.sites = sites
        self.broker = broker


def _sites_world(
    session_factory: async_sessionmaker[AsyncSession], root: Path, *, web: bool
) -> SitesWorld:
    """Example at two sites, chosen before signing in, each its own
    authorization server, accounts and MCP server. With `web`, the server
    sends its sign-ins back to Core's callback, so the gateway can start one."""
    named: RedirectMode | None = "core" if web else None
    public_url = PUBLIC if web else None
    shutil.copytree(CATALOG_ROOT, root)
    _write_example(
        root,
        CHOICES_ENTRY.replace(
            "redirect: [loopback, core]",
            "redirect: [loopback, core]\n    loopback_ports: [43123, 43124]\n"
            "    revocation_discovered: true",
        ),
    )
    catalog = load_catalog(root)
    oauth = catalog["example"].definition.auth.oauth
    assert oauth is not None
    sites = FakeSites(*SITES)
    sites["eu.example.test"].account = {"id": "acct-eu", "email": "ada@eu.example.test"}
    client = RegisteredClient(
        service="example",
        name="Example",
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        http=sites.client(),
        client_name="Switch (switch.example.com)",
        redirect_uris=redirect_uris(
            "example", oauth.redirect, PUBLIC, oauth.loopback_ports
        ),
        scopes=["read:items", "write:items"],
    )
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=catalog,
        adapters={
            "example": OAuthAdapter(
                catalog["example"].definition, client, sites.client()
            )
        },
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=public_url,
        allow_non_expiring_keys=False,
    )
    harness = build_harness(session_factory)
    harness.gateway_app.state.service_broker = broker
    harness.gateway_app.state.service_flows = ServiceFlows(
        public_url,
        {} if named is None else {"example": named},
        SignInFlows(session_factory, TEST_KEYRING),
        "auto",
        frozenset(),
    )
    harness.gateway_app.include_router(service_connections_router)
    harness.gateway_app.include_router(service_flows_router)
    return SitesWorld(harness, sites, broker)


async def _connect_at(world: SitesWorld, console: Console, site: str) -> httpx.Response:
    started = await console.start(choices={"site": site})
    assert started.status_code == 200, started.text
    code = _listener_code(world.sites.authorize(started.json()["url"]), console.state)
    completed = await console.complete(code)
    assert completed.status_code == 200, completed.text
    return completed


async def _due_for_renewal(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> None:
    async with session_factory() as session:
        connection = await STORE.get_connection(session, user_id, "example")
        assert connection is not None
        values = json.loads(TEST_KEYRING.decrypt(connection.encrypted_secret))
        connection.encrypted_secret = TEST_KEYRING.encrypt(
            json.dumps({**values, "expires_at": time.time() + 60})
        )
        await session.commit()


class TestChoices:
    async def test_signs_in_at_the_site_chosen_and_keeps_it(
        self, session_factory, tmp_path
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            started = await console.start(choices={"site": "eu.example.test"})
            assert started.status_code == 200, started.text
            url = started.json()["url"]
            assert url.startswith("https://auth.eu.example.test/authorize?")
            assert parse_qs(urlsplit(url).query)["resource"] == [
                "https://mcp.eu.example.test/v1/mcp"
            ]
            flow = await _flow_row(session_factory, console.state)
            assert flow.details["choices"] == {"site": "eu.example.test"}
            code = _listener_code(world.sites.authorize(url), console.state)
            completed = await console.complete(code)
            assert completed.status_code == 200, completed.text
            assert completed.json()["account"] == "ada@eu.example.test"
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.choices, connection.method, connection.account_id) == (
            {"site": "eu.example.test"},
            "oauth",
            "acct-eu",
        )
        secret = json.loads(TEST_KEYRING.decrypt(connection.encrypted_secret))
        assert secret["choices"] == {"site": "eu.example.test"}
        assert world.sites["example.test"].paths == []

    @pytest.mark.parametrize(
        ("choices", "detail"),
        [
            (None, "Example site is required."),
            ({}, "Example site is required."),
            (
                {"site": "elsewhere.test"},
                "Example site must be one of example.test, eu.example.test.",
            ),
            (
                {"site": "example.test", "region": "eu"},
                "There is no choice named region.",
            ),
        ],
    )
    async def test_a_start_without_a_choice_the_entry_offers_is_refused(
        self, session_factory, tmp_path, choices, detail
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start(choices=choices)
        assert refused.status_code == 422
        assert refused.json()["detail"] == detail
        assert await _flow_ids(session_factory) == set()
        assert all(world.sites[site].paths == [] for site in SITES)

    async def test_an_entry_without_choices_takes_none(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Console(client, ada).start(choices={"site": "example.test"})
            assert refused.status_code == 422
            assert refused.json()["detail"] == "There is no choice named site."
            console = Console(client, ada)
            started = await console.start(choices={})
            assert started.status_code == 200, started.text
            code = _listener_code(
                world.vendor.authorize(started.json()["url"]), console.state
            )
            assert (await console.complete(code)).status_code == 200
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.choices, connection.method) == ({}, "oauth")

    async def test_signs_in_from_the_web_at_the_site_chosen(
        self, session_factory, tmp_path
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=True)
        flows = world.harness.gateway_app.state.service_flows
        catalog = load_catalog(tmp_path / "catalog")
        assert flows.web_ready(catalog["example"].definition) is True
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            browser = Browser(client, ada)
            started = await browser.start(choices={"site": "eu.example.test"})
            assert started.status_code == 200, started.text
            state = started.json()["id"]
            flow = await _flow_row(session_factory, state)
            assert flow.details["choices"] == {"site": "eu.example.test"}
            left = await browser.leave(started.json()["url"])
            assert left.status_code == 307, left.text
            assert left.headers["location"].startswith(
                "https://auth.eu.example.test/authorize?"
            )
            callback = world.sites.authorize(left.headers["location"])
            _returned_to_page(await browser.back(callback), state)
            assert (await _web_status(browser, state))["account"] == (
                "ada@eu.example.test"
            )
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.choices, connection.account_id) == (
            {"site": "eu.example.test"},
            "acct-eu",
        )
        assert world.sites["example.test"].paths == []

    @pytest.mark.parametrize(
        ("choices", "detail"),
        [
            (None, "Example site is required."),
            (
                {"site": "elsewhere.test"},
                "Example site must be one of example.test, eu.example.test.",
            ),
        ],
    )
    async def test_a_web_start_without_a_choice_the_entry_offers_is_refused(
        self, session_factory, tmp_path, choices, detail
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=True)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            refused = await Browser(client, ada).start(choices=choices)
        assert refused.status_code == 422
        assert refused.json()["detail"] == detail
        assert await _flow_ids(session_factory) == set()

    async def test_a_web_start_with_oversized_choices_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        """More choices than any entry asks, or a name or value longer than
        any list holds, is refused before the entry's choices are checked."""
        world = _sites_world(session_factory, tmp_path / "catalog", web=True)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            for choices in (
                {f"field{n}": "example.test" for n in range(5)},
                {"x" * 65: "example.test"},
                {"site": "x" * 257},
            ):
                refused = await Browser(client, ada).start(choices=choices)
                assert refused.status_code == 422, choices
        assert await _flow_ids(session_factory) == set()

    async def test_refreshes_and_revokes_at_the_connections_own_site(
        self, session_factory, tmp_path
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        eu = world.sites["eu.example.test"]
        async with world.harness.client() as client:
            await _connect_at(world, Console(client, ada), "eu.example.test")
            await _due_for_renewal(session_factory, ada.id)
            async with session_factory() as session:
                token = await world.broker.connection_access_token(
                    session, ada.id, "example"
                )
            assert token in eu.live_access
            assert eu.token_requests[-1]["grant_type"] == "refresh_token"
            assert eu.token_requests[-1]["resource"] == (
                "https://mcp.eu.example.test/v1/mcp"
            )
            removed = await client.delete(
                "/gateway/service-connections/example", cookies=cookies_for(ada)
            )
            assert removed.status_code == 200, removed.text
        assert [form["token_type_hint"] for form in eu.revoked] == ["refresh_token"]
        assert eu.live_refresh == {}
        assert world.sites["example.test"].paths == []

    async def test_people_at_two_sites_keep_both_connections(
        self, session_factory, tmp_path
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _connect_at(world, Console(client, ada), "example.test")
            await _connect_at(world, Console(client, grace), "eu.example.test")
        async with session_factory() as session:
            clients = {
                row.choice: row.oauth_client_id
                for row in await session.scalars(select(ServiceOAuthClient))
            }
        assert clients == {
            "example.test": "registered-1-at-example.test",
            "eu.example.test": "registered-1-at-eu.example.test",
        }
        for person, site in ((ada, "example.test"), (grace, "eu.example.test")):
            connection = await _connection(session_factory, person.id)
            assert connection is not None
            assert connection.oauth_client_id == clients[site]
            assert (
                world.broker.connection_status(
                    await standing(world.broker, "example"), connection
                )
                == "active"
            )
            # Its refresh token is still good at its own site's client.
            await _due_for_renewal(session_factory, person.id)
            async with session_factory() as session:
                token = await world.broker.connection_access_token(
                    session, person.id, "example"
                )
            assert token in world.sites[site].live_access

    async def test_the_list_says_how_and_with_what_each_was_connected(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        grace = await add_member(session_factory, "grace")
        async with world.harness.client() as client:
            await _connect_at(world, Console(client, ada), "eu.example.test")
            listed = {
                person.name: {
                    entry["slug"]: entry
                    for entry in (
                        await client.get(
                            "/gateway/service-connections", cookies=cookies_for(person)
                        )
                    ).json()["connections"]
                }["example"]
                for person in (ada, grace)
            }
        assert {
            name: (entry["status"], entry["method"], entry["choices"])
            for name, entry in listed.items()
        } == {
            "ada": ("active", "oauth", {"site": "eu.example.test"}),
            "grace": ("not_connected", None, None),
        }

    async def test_a_session_calls_the_mcp_server_at_the_connections_site(
        self, session_factory, tmp_path
    ) -> None:
        world = _sites_world(session_factory, tmp_path / "catalog", web=False)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            await _connect_at(world, Console(client, ada), "eu.example.test")
        async with session_factory() as session:
            agent = await add_agent(session, name="planner", owner_id=ada.id)
            await STORE.save_grant(
                session,
                agent_id=agent.id,
                owner_id=ada.id,
                service="example",
                access="write",
                tool_mode="deny",
                tools=[],
                resources={},
                chosen_resources={},
                account_id="acct-eu",
                created_by=ada.id,
                destructive_mode="off",
                allowed_destructive_tools=[],
            )
            await session.commit()
            [grant] = await world.broker.grants_for(
                session, agent, Principal.agent_key()
            )
        assert grant["mcp_servers"] == [
            {
                "name": "example",
                "url": "https://mcp.eu.example.test/v1/mcp",
                "headers": {"Authorization": "Bearer {token}"},
            }
        ]


MARKERS = "  consent: { read: items_read, write: items_write }\n"


def _granting(vendor: FakeOAuthServer, granted: list[str]) -> None:
    """The vendor answers every sign-in with `granted` as the token's scope,
    whatever was asked for."""
    mint = vendor.mint
    vendor.mint = lambda scopes, client_id: mint(granted, client_id)  # type: ignore[method-assign]


class TestConsentMarkers:
    """A vendor whose token lists its own permissions, rather than the
    scopes asked for, is read by the entry's consent markers."""

    @pytest.mark.parametrize(
        ("granted", "consent"),
        [
            (["items_read", "items_write", "items_list"], "write"),
            (["items_read", "items_list"], "read"),
        ],
    )
    async def test_reads_the_level_from_the_marker_the_token_holds(
        self, session_factory, tmp_path, granted, consent
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", markers=MARKERS)
        _granting(world.vendor, granted)
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            connected = await _loopback_connect(world, Console(client, ada))
        assert connected.json()["consent"] == consent
        connection = await _connection(session_factory, ada.id)
        assert connection is not None
        assert (connection.consent, connection.granted_scopes) == (consent, granted)

    async def test_a_token_with_neither_marker_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog", markers=MARKERS)
        # Every scope asked for, but neither marker.
        _granting(world.vendor, ["read:items", "write:items", "items_list"])
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
            assert refused.status_code == 400
            assert refused.json()["detail"] == (
                "Example granted less than Switch needs to read. Connect again "
                "and allow what it asks for."
            )
            assert (await console.status()).json()["status"] == "failed"
        assert await _connection(session_factory, ada.id) is None

    async def test_a_short_grant_says_what_the_entry_asks_to_tick(
        self, session_factory, tmp_path, caplog
    ) -> None:
        entry = OAUTH_ENTRY.replace(
            "    redirect: [loopback, core]\n",
            "    redirect: [loopback, core]\n"
            '    short_grant: tick "Items" on its page.\n',
        )
        world = _world(session_factory, tmp_path / "catalog", entry=entry)
        _granting(world.vendor, ["items_list"])
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
            assert refused.status_code == 400
            assert refused.json()["detail"] == (
                "Example granted less than Switch needs to read. Connect again "
                'and tick "Items" on its page.'
            )
        assert await _connection(session_factory, ada.id) is None
        # The flow is deleted once dismissed: the log keeps why it failed.
        failures = [
            record.getMessage()
            for record in caplog.records
            if record.levelname == "WARNING" and "sign-in failed" in record.getMessage()
        ]
        assert len(failures) == 1
        assert failures[0].startswith("example sign-in failed: ")
        assert "Example granted less than Switch needs to read." in failures[0]

    async def test_a_write_only_entry_connects_as_write(
        self, session_factory, tmp_path
    ) -> None:
        entry = OAUTH_ENTRY.replace('  read: { scopes: ["read:items"] }\n', "")
        world = _world(session_factory, tmp_path / "catalog", entry=entry)
        _granting(world.vendor, ["read:items", "write:items"])
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            connected = await _loopback_connect(world, Console(client, ada))
        assert connected.json()["consent"] == "write"
        connection = await _connection(session_factory, ada.id)
        assert connection is not None and connection.consent == "write"

    async def test_a_write_only_entry_refuses_less_than_write(
        self, session_factory, tmp_path
    ) -> None:
        entry = OAUTH_ENTRY.replace('  read: { scopes: ["read:items"] }\n', "")
        world = _world(session_factory, tmp_path / "catalog", entry=entry)
        # Enough for a read level, but the entry has none to fall back to.
        _granting(world.vendor, ["read:items"])
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            console = Console(client, ada)
            refused = await console.complete(await _loopback_code(world, console))
            assert refused.status_code == 400
            assert refused.json()["detail"] == (
                "Example granted less than Switch needs to connect. Connect again "
                "and allow what it asks for."
            )
        assert await _connection(session_factory, ada.id) is None

    async def test_without_markers_the_scopes_asked_for_decide(
        self, session_factory, tmp_path
    ) -> None:
        world = _world(session_factory, tmp_path / "catalog")
        _granting(world.vendor, ["read:items", "items_write"])
        ada = await add_member(session_factory, "ada")
        async with world.harness.client() as client:
            connected = await _loopback_connect(world, Console(client, ada))
        assert connected.json()["consent"] == "read"


class TestCustomConnector:
    """A custom connector is not in the shipped catalog; the web sign-in
    still finishes for it."""

    async def _world(self, session_factory, owner: User):
        vendor = FakeOAuthServer()
        registration = ClientRegistration(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            public_url=PUBLIC,
            server_name="Switch",
        )
        custom = CustomConnectors(
            session_factory=session_factory,
            http=vendor.client(),
            registration=registration,
        )
        slug = f"{SLUG_PREFIX}45ec55ee"
        async with session_factory() as session:
            session.add(
                CustomConnector(
                    tenant_id=TENANT_ZERO_ID,
                    slug=slug,
                    owner_id=owner.id,
                    audience="workspace",
                    url=vendor.mcp_url,
                    name="Vendor",
                    description="Vendor tools.",
                    category=None,
                    auth_type="oauth",
                )
            )
            await session.commit()
        await custom.load_all()
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=load_catalog(CATALOG_ROOT),
            adapters={},
            organization_apps=None,
            disabled={},
            store=STORE,
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=PUBLIC,
            allow_non_expiring_keys=False,
        )
        broker.use_custom_connectors(custom)
        harness = build_harness(session_factory)
        harness.gateway_app.state.service_broker = broker
        harness.gateway_app.state.service_flows = ServiceFlows(
            PUBLIC,
            {},
            SignInFlows(session_factory, TEST_KEYRING),
            "auto",
            frozenset(),
        )
        harness.gateway_app.include_router(service_connections_router)
        harness.gateway_app.include_router(service_flows_router)
        return harness, vendor, slug

    async def _sign_in(self, browser: Browser, vendor, slug: str) -> dict:
        started = await browser.start(service=slug)
        assert started.status_code == 200, started.text
        state = started.json()["id"]
        left = await browser.leave(started.json()["url"])
        assert left.status_code == 307, left.text
        returned = await browser.back(vendor.authorize(left.headers["location"]))
        assert returned.status_code == 303, returned.text
        status = await browser.client.get(
            f"/gateway/service-connections/{slug}/flows/{state}",
            cookies=cookies_for(browser.user),
        )
        return status.json()

    async def test_the_web_sign_in_saves_the_connection(self, session_factory) -> None:
        ada = await add_member(session_factory, "ada")
        harness, vendor, slug = await self._world(session_factory, ada)
        async with harness.client() as client:
            status = await self._sign_in(Browser(client, ada), vendor, slug)
        assert status["status"] == "connected", status
        async with session_factory() as session:
            connection = await session.scalar(
                select(ServiceConnection).where(
                    ServiceConnection.user_id == ada.id,
                    ServiceConnection.service == slug,
                )
            )
        assert connection is not None
        assert connection.status == "active"
