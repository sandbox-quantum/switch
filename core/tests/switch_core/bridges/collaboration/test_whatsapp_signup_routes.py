"""The official WhatsApp app's public routes, over the real install service.

The signup page, the post that finishes a signup and the shared webhook,
with Postgres under the restricted role and only Meta and the bridge
lifecycle faked. What is visible only here is the join: the page refuses a
link before the customer goes through Meta's flow, the post lands the install
in the tenant the link was made for and spends the link, a refusal from Meta
installs nothing, and the shared webhook delivers each account's change to
that account's bridge, ends the install when the business removes Switch and
drops what nobody connected. The full path, with the real lifecycle and
adapter, is `tests/integration/test_whatsapp_official_app_e2e.py`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from switch_core.bridges.collaboration.install import MessagingInstallerRegistry
from switch_core.bridges.collaboration.install_routes import (
    create_messaging_install_router,
)
from switch_core.bridges.collaboration.install_service import MessagingInstallService
from switch_core.bridges.collaboration.install_state import InstallState, mint
from switch_core.bridges.collaboration.whatsapp.adapter import SIGNATURE_HEADER, sign
from switch_core.bridges.collaboration.whatsapp.install import WhatsAppAppInstaller
from switch_core.bridges.collaboration.whatsapp.signup import (
    SCRIPT_PATH,
    create_whatsapp_signup_router,
)
from switch_core.db.models import MessagingInstall, Tenant, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.user_store import UserStore
from tests.conftest import RLSHarness

from .test_install_service import _KEYRING, _FakeLifecycle, _NoRooms
from .test_whatsapp_adapter import API, PHONE_NUMBER_ID, graph_refusal, text
from .test_whatsapp_installer import (
    APP,
    APP_ID,
    APP_SECRET,
    BUSINESS_TOKEN,
    CODE,
    CONFIGURATION_ID,
    REGISTER,
    SUBSCRIBED_APPS,
    VERIFY_TOKEN,
    WABA_ID,
    MetaGraph,
    meta,
)

__all__ = ["meta"]

pytestmark = pytest.mark.no_ambient_tenant

_ORIGIN = "https://switch.example"


class _Bridge:
    """A running bridge, recording what it is handed."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def dispatch_event(
        self, *, envelope_type: str, payload: dict[str, Any]
    ) -> None:
        self.events.append((envelope_type, payload))


class _World:
    def __init__(
        self,
        harness: RLSHarness,
        meta: MetaGraph,
        lifecycle: _FakeLifecycle,
        service: MessagingInstallService,
        client: httpx.AsyncClient,
        tenant_id: str,
        user_id: str,
    ) -> None:
        self.harness = harness
        self.meta = meta
        self.lifecycle = lifecycle
        self.service = service
        self.client = client
        self.tenant_id = tenant_id
        self.user_id = user_id

    async def begin(self) -> str:
        async with tenant_session(self.harness.restricted, self.tenant_id) as session:
            url = await self.service.begin(
                session, platform="whatsapp", user_id=self.user_id
            )
            await session.commit()
        return url

    async def finish(self, state: str) -> httpx.Response:
        return await self.client.post(
            "/messaging/whatsapp/signup",
            json={
                "state": state,
                "code": CODE,
                "waba_id": WABA_ID,
                "phone_number_id": PHONE_NUMBER_ID,
            },
        )

    async def installs(self) -> list[MessagingInstall]:
        async with tenant_session(self.harness.restricted, self.tenant_id) as session:
            return await MessagingInstallStore().list_for_tenant(session)

    async def post(self, payload: dict[str, Any]) -> httpx.Response:
        body = json.dumps(payload).encode()
        return await self.client.post(
            "/messaging/whatsapp/events",
            content=body,
            headers={SIGNATURE_HEADER: sign(APP_SECRET, body)},
        )


@pytest.fixture
async def world(rls_harness: RLSHarness, meta: MetaGraph) -> AsyncIterator[_World]:
    suffix = uuid.uuid4().hex[:8]
    tenant_id = f"tenant-{suffix}"
    async with rls_harness.owner() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        user = User(name="admin", email=f"{suffix}@example.test", role="user")
        session.add(user)
        await session.flush()
        user_id = user.id
        await session.commit()

    installer = WhatsAppAppInstaller(
        app=APP,
        configuration_id=CONFIGURATION_ID,
        verify_token=VERIFY_TOKEN,
        public_origin=_ORIGIN,
    )
    installers = MessagingInstallerRegistry()
    installers.register(installer)
    lifecycle = _FakeLifecycle(rls_harness.restricted, tenant_id, suffix)
    service = MessagingInstallService(
        session_factory=rls_harness.restricted,
        store=MessagingInstallStore(),
        receipts=MessagingEventReceiptStore(),
        installers=installers,
        lifecycle=lifecycle,  # type: ignore[arg-type]
        users=UserStore(),
        rooms=_NoRooms(),
        public_origin=_ORIGIN,
        keyring=_KEYRING,
    )
    app = FastAPI()
    app.include_router(create_messaging_install_router(service))
    app.include_router(create_whatsapp_signup_router(service, installer))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:
        yield _World(rls_harness, meta, lifecycle, service, client, tenant_id, user_id)


def _state(url: str) -> str:
    return parse_qs(urlsplit(url).query)["state"][0]


class TestTheSignupPage:
    async def test_it_carries_the_link_and_the_apps_signup_settings(
        self, world: _World
    ) -> None:
        url = await world.begin()

        page = await world.client.get(url)

        assert page.status_code == 200
        assert f'data-app-id="{APP_ID}"' in page.text
        assert f'data-configuration-id="{CONFIGURATION_ID}"' in page.text
        assert f'data-state="{_state(url)}"' in page.text
        assert f'<script src="{SCRIPT_PATH}"></script>' in page.text
        assert "https://connect.facebook.net/en_US/sdk.js" in page.text
        policy = page.headers["content-security-policy"]
        assert "script-src 'self' https://connect.facebook.net;" in policy
        assert "frame-ancestors 'none'" in policy
        assert page.headers["permissions-policy"] == "identity-credentials-get=()"
        assert page.headers["cross-origin-opener-policy"] == "same-origin-allow-popups"
        assert page.headers["referrer-policy"] == "strict-origin"
        assert page.headers["cache-control"] == "no-store"

    async def test_its_script_runs_embedded_signup_for_a_code(
        self, world: _World
    ) -> None:
        script = await world.client.get(SCRIPT_PATH)

        assert script.status_code == 200
        assert script.headers["content-type"].startswith("text/javascript")
        for expected in (
            "fedCM: false",
            "config_id: config.configurationId",
            "response_type: 'code'",
            "override_default_response_type: true",
            "extras: { setup: {} }",
            "data.type !== 'WA_EMBEDDED_SIGNUP'",
            "META_ORIGIN.test(event.origin)",
            "credentials: 'omit'",
        ):
            assert expected in script.text

    @pytest.mark.parametrize(
        "state",
        [
            pytest.param("", id="none"),
            pytest.param("v1.forged", id="forged"),
            pytest.param(
                mint(
                    InstallState(
                        tenant_id="t", state_id=str(uuid.uuid4()), platform="slack"
                    ),
                    keyring=_KEYRING,
                ),
                id="another-platforms",
            ),
        ],
    )
    async def test_a_link_switch_did_not_make_for_whatsapp_is_refused(
        self, world: _World, state: str
    ) -> None:
        page = await world.client.get(
            "/messaging/whatsapp/signup", params={"state": state}
        )

        assert page.status_code == 400
        assert "data-configuration-id" not in page.text
        assert world.meta.requests == []


class TestFinishingTheSignup:
    async def test_it_installs_the_account_where_the_link_was_made(
        self, world: _World
    ) -> None:
        response = await world.finish(_state(await world.begin()))

        assert response.status_code == 200, response.text
        assert "connected to Switch" in response.json()["message"]
        (install,) = await world.installs()
        assert (install.status, install.external_workspace_id) == ("active", WABA_ID)
        assert install.installed_by_user_id == world.user_id
        assert _KEYRING.decrypt(install.encrypted_bot_token) == BUSINESS_TOKEN
        assert install.bridge_id is not None
        (registered,) = world.lifecycle.registered
        assert registered["bridge_type"] == "whatsapp"
        assert registered["display_name"] == "Acme (+1 555-078-3881)"
        config = registered["connection_config"]
        assert isinstance(config, dict)
        assert config["event_delivery"] == "shared"
        assert config["waba_id"] == WABA_ID
        assert "app_secret" not in config

    async def test_a_link_finishes_one_signup_only(self, world: _World) -> None:
        state = _state(await world.begin())
        await world.finish(state)

        again = await world.finish(state)

        assert again.status_code == 400
        assert "already been used" in again.json()["message"]
        assert len(world.meta.calls("GET", f"{API}/oauth/access_token")) == 1
        assert len(await world.installs()) == 1

    async def test_meta_refusing_it_is_told_and_installs_nothing(
        self, world: _World
    ) -> None:
        world.meta.on(
            "POST",
            REGISTER,
            lambda r: graph_refusal(400, 133016, "Too many registration attempts"),
        )

        response = await world.finish(_state(await world.begin()))

        assert response.status_code == 400
        assert "Too many registration attempts" in response.json()["message"]
        assert await world.installs() == []
        assert world.lifecycle.registered == []

    async def test_a_body_without_the_signups_ids_is_refused(
        self, world: _World
    ) -> None:
        response = await world.client.post(
            "/messaging/whatsapp/signup",
            json={"state": _state(await world.begin()), "code": CODE},
        )

        assert response.status_code == 422
        assert world.meta.requests == []


class TestTheSharedWebhook:
    async def _installed(self, world: _World) -> tuple[MessagingInstall, _Bridge]:
        await world.finish(_state(await world.begin()))
        (install,) = await world.installs()
        assert install.bridge_id is not None
        bridge = _Bridge()
        world.lifecycle.running[install.bridge_id] = bridge
        return install, bridge

    async def test_metas_address_check_needs_the_verify_token(
        self, world: _World
    ) -> None:
        check = {"hub.mode": "subscribe", "hub.challenge": "1158201444"}

        answered = await world.client.get(
            "/messaging/whatsapp/events",
            params={**check, "hub.verify_token": VERIFY_TOKEN},
        )
        refused = await world.client.get(
            "/messaging/whatsapp/events",
            params={**check, "hub.verify_token": "guess"},
        )

        assert (answered.status_code, answered.text) == (200, "1158201444")
        assert refused.status_code == 403

    async def test_another_platforms_events_url_answers_no_check(
        self, world: _World
    ) -> None:
        response = await world.client.get(
            "/messaging/slack/events",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": VERIFY_TOKEN,
                "hub.challenge": "1",
            },
        )

        assert response.status_code == 404

    async def test_a_message_reaches_its_accounts_bridge_once(
        self, world: _World
    ) -> None:
        _install, bridge = await self._installed(world)
        payload = text("wamid.shared1", "hello")
        payload["entry"][0]["id"] = WABA_ID

        first = await world.post(payload)
        again = await world.post(payload)

        assert (first.status_code, again.status_code) == (200, 200)
        assert bridge.events == [("message", payload)]

    async def test_a_message_signed_with_another_secret_is_refused(
        self, world: _World
    ) -> None:
        _install, bridge = await self._installed(world)
        body = json.dumps(text("wamid.forged", "forged")).encode()

        response = await world.client.post(
            "/messaging/whatsapp/events",
            content=body,
            headers={SIGNATURE_HEADER: sign("another-apps-secret", body)},
        )

        assert response.status_code == 401
        assert bridge.events == []

    async def test_an_account_nobody_connected_is_dropped(self, world: _World) -> None:
        _install, bridge = await self._installed(world)
        payload = text("wamid.nobody", "anyone?")
        payload["entry"][0]["id"] = "104440129340400"

        response = await world.post(payload)

        assert response.status_code == 200
        assert bridge.events == []

    async def test_the_business_removing_switch_ends_the_install(
        self, world: _World
    ) -> None:
        install, bridge = await self._installed(world)
        removed = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "2949482758682047",
                    "time": 1,
                    "changes": [
                        {
                            "field": "account_update",
                            "value": {
                                "event": "PARTNER_REMOVED",
                                "waba_info": {
                                    "waba_id": WABA_ID,
                                    "owner_business_id": "1",
                                },
                            },
                        }
                    ],
                }
            ],
        }

        response = await world.post(removed)

        assert response.status_code == 200
        (ended,) = await world.installs()
        assert (ended.status, ended.encrypted_bot_token) == ("revoked", None)
        assert world.lifecycle.removed == [install.bridge_id]
        assert bridge.events == []
        assert world.meta.calls("DELETE", SUBSCRIBED_APPS) == []

    async def test_disconnecting_unsubscribes_the_app_from_the_account(
        self, world: _World
    ) -> None:
        install, _bridge = await self._installed(world)

        await world.service.disconnect(tenant_id=world.tenant_id, install_id=install.id)

        (unsubscribe,) = world.meta.calls("DELETE", SUBSCRIBED_APPS)
        assert unsubscribe.headers["authorization"] == f"Bearer {BUSINESS_TOKEN}"
        (ended,) = await world.installs()
        assert (ended.status, ended.encrypted_bot_token) == ("disconnected", None)
        assert world.lifecycle.removed == [install.bridge_id]
