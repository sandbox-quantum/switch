"""Businesses connect to Switch's official WhatsApp app, end to end.

The official app is one Meta app every business connects its number to
through Embedded Signup, and every business's events arrive at its one
webhook. This drives the genuine path: an admin starting the install, the
signup page and the post that finishes it, the real installer against a fake
Graph, the install recorded in Postgres under the restricted role, the bridge
the real lifecycle registers and starts, and then signed webhooks posted to
the shared address, routed by the WhatsApp Business account each is for,
through the WhatsApp adapter and `CollaborationCore`. Only Meta is faked.

What it asserts is what the official app promises: the signup page checks
its link before the customer goes through Meta's flow and refuses it after
it has been used; Meta's check of the webhook is answered only with the
verify token; a business's chat is the lobby, as it is on its own app, and
everything sent for it is proved with the official app's secret and the
business's own token; another organisation's business, signed up the same
way, stays entirely its own; an account nobody connected is dropped and
counted; disconnecting unsubscribes the app from the account and forgets the
token; and a business removing Switch on its side ends the install, takes the
bridge away and tells the workspace's admins about the rooms it leaves.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from switch_core.bridges.collaboration.install import MessagingInstallerRegistry
from switch_core.bridges.collaboration.install_routes import (
    create_messaging_install_router,
)
from switch_core.bridges.collaboration.install_service import MessagingInstallService
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    SIGNATURE_HEADER,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
    sign,
)
from switch_core.bridges.collaboration.whatsapp.install import WhatsAppAppInstaller
from switch_core.bridges.collaboration.whatsapp.signup import (
    create_whatsapp_signup_router,
)
from switch_core.db.models import (
    CollaborationBridge,
    ExternalUser,
    MessagingEventReceipt,
    MessagingInstall,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.user_store import UserStore
from switch_core.observability.catalogue import MESSAGING_EVENTS_IGNORED
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.tenant_context import no_tenant, tenant_scope
from tests.conftest import TEST_KEYRING
from tests.integration.conftest import Harness, SessionEnv
from tests.integration.test_whatsapp_lobby_e2e import (
    ADA,
    STRANGER,
    _buddy,
    _Connection,
    _eventually,
    _link_code,
    _member,
    _organisation,
    _Person,
    _scoped,
)
from tests.switch_core.bridges.collaboration.test_whatsapp_adapter import API
from tests.switch_core.bridges.collaboration.test_whatsapp_installer import (
    APP,
    APP_ID,
    APP_SECRET,
    CONFIGURATION_ID,
    VERIFY_TOKEN,
    MetaGraph,
    meta,
    number,
)

__all__ = ["meta"]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.collaboration_bridges,
    pytest.mark.asyncio(loop_scope="session"),
]

_ORIGIN = "https://switch.example"
_PARTNER_BUSINESS = "2949482758682047"


class _Business(NamedTuple):
    """A business signing up on Meta's side: its account, its number and the
    token Meta grants Switch for it."""

    waba_id: str
    phone_number_id: str
    code: str
    token: str


ACME = _Business(
    waba_id="102290129340398",
    phone_number_id="106540352242922",
    code="placeholder-code-acme",
    token="placeholder-token-acme",
)
GLOBEX = _Business(
    waba_id="103330129340399",
    phone_number_id="107770352242923",
    code="placeholder-code-globex",
    token="placeholder-token-globex",
)
NOBODY_WABA = "104440129340400"


def _proof(token: str) -> str:
    return hmac.new(APP_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()


def _query(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}


def _meta_knows(meta: MetaGraph, *businesses: _Business) -> None:
    """Teach the fake Graph each business: its code, its token's grant and
    its account's one number, waiting to be registered."""
    by_code = {b.code: b for b in businesses}
    by_token = {b.token: b for b in businesses}

    def exchange(request: httpx.Request) -> httpx.Response:
        business = by_code[_query(request)["code"]]
        return httpx.Response(200, json={"access_token": business.token})

    def debug(request: httpx.Request) -> httpx.Response:
        business = by_token[_query(request)["input_token"]]
        return httpx.Response(
            200,
            json={
                "data": {
                    "app_id": APP_ID,
                    "type": "SYSTEM_USER",
                    "is_valid": True,
                    "expires_at": 0,
                    "scopes": [
                        "whatsapp_business_management",
                        "whatsapp_business_messaging",
                    ],
                    "granular_scopes": [
                        {
                            "scope": "whatsapp_business_management",
                            "target_ids": [business.waba_id],
                        },
                        {
                            "scope": "whatsapp_business_messaging",
                            "target_ids": [business.waba_id],
                        },
                    ],
                }
            },
        )

    meta.on("GET", f"{API}/oauth/access_token", exchange)
    meta.on("GET", f"{API}/debug_token", debug)
    for business in businesses:
        listed = number(business.phone_number_id)
        meta.on(
            "GET",
            f"{API}/{business.waba_id}/phone_numbers",
            lambda r, listed=listed: httpx.Response(200, json={"data": [listed]}),
        )
        for method in ("POST", "DELETE"):
            meta.on(
                method,
                f"{API}/{business.waba_id}/subscribed_apps",
                lambda r: httpx.Response(200, json={"success": True}),
            )
        meta.on(
            "POST",
            f"{API}/{business.phone_number_id}/register",
            lambda r: httpx.Response(200, json={"success": True}),
        )


def _change(business: _Business, field: str, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": business.waba_id,
                "time": 1,
                "changes": [{"field": field, "value": value}],
            }
        ],
    }


def _written(
    business: _Business, person: _Person, wamid: str, text: str
) -> dict[str, Any]:
    """A person writing to the business's number, as Meta delivers it."""
    return _change(
        business,
        "messages",
        {
            "messaging_product": "whatsapp",
            "metadata": {
                "display_phone_number": "15550783881",
                "phone_number_id": business.phone_number_id,
            },
            "contacts": [
                {
                    "profile": {"name": person.name},
                    "wa_id": person.phone,
                    "user_id": person.user_id,
                }
            ],
            "messages": [
                {
                    "from": person.phone,
                    "from_user_id": person.user_id,
                    "id": wamid,
                    "timestamp": "1761700000",
                    "type": "text",
                    "text": {"body": text},
                }
            ],
        },
    )


class _OfficialApp:
    """One deployment's official app: its install service, the public routes
    and the fake Meta behind them."""

    def __init__(
        self,
        harness: Harness,
        meta: MetaGraph,
        service: MessagingInstallService,
        client: httpx.AsyncClient,
    ) -> None:
        self.harness = harness
        self.meta = meta
        self.service = service
        self.client = client

    async def post(self, payload: dict[str, Any]) -> httpx.Response:
        """Post `payload` to the shared webhook as Meta does, signed with the
        official app's secret and with nothing bound."""
        body = json.dumps(payload).encode()
        with no_tenant():
            return await self.client.post(
                "/messaging/whatsapp/events",
                content=body,
                headers={SIGNATURE_HEADER: sign(APP_SECRET, body)},
            )

    async def begin(self, tenant_id: str, admin_id: str) -> str:
        """The signup page's address, as the dashboard gets it for an admin."""
        factory: Any = self.harness.session_factory
        with tenant_scope(tenant_id):
            async with tenant_session(factory, tenant_id) as session:
                url = await self.service.begin(
                    session, platform="whatsapp", user_id=admin_id
                )
                await session.commit()
        return url

    async def sign_up(
        self, tenant_id: str, admin_id: str, business: _Business
    ) -> _Signed:
        url = await self.begin(tenant_id, admin_id)
        page = await self.client.get(url)
        assert page.status_code == 200, page.text
        state = parse_qs(urlsplit(url).query)["state"][0]
        finished = await self.client.post(
            "/messaging/whatsapp/signup",
            json={
                "state": state,
                "code": business.code,
                "waba_id": business.waba_id,
                "phone_number_id": business.phone_number_id,
            },
        )
        assert finished.status_code == 200, finished.text
        (install_row,) = await _scoped(
            self.harness,
            tenant_id,
            select(MessagingInstall).where(
                MessagingInstall.external_workspace_id == business.waba_id,
                MessagingInstall.status == "active",
            ),
        )
        assert install_row.bridge_id is not None
        lifecycle = self.harness.collab_lifecycle

        async def connected() -> bool:
            return lifecycle.is_connected(install_row.bridge_id)

        await _eventually(connected, f"{business.waba_id}'s bridge to connect")
        return _Signed(
            app=self,
            tenant_id=tenant_id,
            bridge_id=install_row.bridge_id,
            install_id=install_row.id,
            business=business,
            state=state,
        )


class _Signed(_Connection):
    """A business connected to the official app, in an organisation of its
    own: the lobby test's connection, its events posted to the shared
    webhook rather than an address of its own."""

    def __init__(
        self,
        *,
        app: _OfficialApp,
        tenant_id: str,
        bridge_id: str,
        install_id: str,
        business: _Business,
        state: str,
    ) -> None:
        super().__init__(app.harness, app.meta, app.client, tenant_id, bridge_id)
        self.app = app
        self.install_id = install_id
        self.business = business
        self.state = state

    async def post(self, payload: dict[str, Any]) -> None:
        response = await self.app.post(payload)
        assert response.status_code == 200, response.text

    async def deliver(self, wamid: str, payload: dict[str, Any]) -> None:
        await self.post(payload)

        async def handled() -> bool:
            receipts = await self.scoped(
                select(MessagingEventReceipt).where(
                    MessagingEventReceipt.platform == "whatsapp",
                    MessagingEventReceipt.external_event_id == wamid,
                )
            )
            return len(receipts) == 1 and receipts[0].handled_at is not None

        await _eventually(handled, f"WhatsApp message {wamid} to be handled")

    async def say(self, person: _Person, wamid: str, text: str) -> None:
        await self.deliver(wamid, _written(self.business, person, wamid, text))

    async def open_chat(self, person: _Person, wamid: str) -> None:
        payload = _written(self.business, person, wamid, "")
        message = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        message["type"] = "request_welcome"
        del message["text"]
        await self.deliver(wamid, payload)

    async def install(self) -> MessagingInstall:
        (row,) = await self.scoped(
            select(MessagingInstall).where(MessagingInstall.id == self.install_id)
        )
        return row

    async def bridge(self) -> CollaborationBridge | None:
        rows = await self.scoped(
            select(CollaborationBridge).where(CollaborationBridge.id == self.bridge_id)
        )
        return rows[0] if rows else None


class _Mailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_plain_notice(self, *, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject))


@pytest_asyncio.fixture(loop_scope="session")
async def official(
    harness: Harness,
    session_env: SessionEnv,
    meta: MetaGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_OfficialApp]:
    """The official WhatsApp app wired as `main` wires it, with nothing
    connected yet."""
    lifecycle = harness.collab_lifecycle
    assert isinstance(lifecycle, CollaborationBridgeLifecycleService)
    monkeypatch.setattr(session_env.config, "messaging_public_url", _ORIGIN)
    lifecycle.register_adapter("whatsapp", WhatsAppAdapter, WhatsAppConnectionConfig)
    installer = WhatsAppAppInstaller(
        app=APP,
        configuration_id=CONFIGURATION_ID,
        verify_token=VERIFY_TOKEN,
        public_origin=_ORIGIN,
    )
    installers = MessagingInstallerRegistry()
    installers.register(installer)
    lifecycle.add_bridge_starting_listener(APP.attach_if_whatsapp)
    service = MessagingInstallService(
        session_factory=harness.session_factory,  # type: ignore[arg-type]
        store=MessagingInstallStore(),
        receipts=MessagingEventReceiptStore(),
        installers=installers,
        lifecycle=lifecycle,
        users=UserStore(),
        rooms=harness.room_service,
        public_origin=_ORIGIN,
        keyring=TEST_KEYRING,
    )
    lifecycle.add_bridge_start_guard(service.refuse_uninstalled_bridge)
    _meta_knows(meta, ACME, GLOBEX)
    await harness.ownership.start()

    app = FastAPI()
    app.include_router(create_messaging_install_router(service))
    app.include_router(create_whatsapp_signup_router(service, installer))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN)
    try:
        yield _OfficialApp(harness, meta, service, client)
    finally:
        await client.aclose()


async def test_a_business_signs_up_and_its_chat_is_the_lobby(
    official: _OfficialApp,
) -> None:
    tenant_id, admin_id = await _organisation(official.harness)

    # Meta checks the webhook address with the verify token, and nothing else.
    check = {"hub.mode": "subscribe", "hub.challenge": "1158201444"}
    answered = await official.client.get(
        "/messaging/whatsapp/events",
        params={**check, "hub.verify_token": VERIFY_TOKEN},
    )
    assert (answered.status_code, answered.text) == (200, "1158201444")
    refused = await official.client.get(
        "/messaging/whatsapp/events", params={**check, "hub.verify_token": "guess"}
    )
    assert refused.status_code == 403

    # A link Switch never signed is refused before Meta's flow is offered.
    forged = await official.client.get("/messaging/whatsapp/signup?state=v1.forged")
    assert forged.status_code == 400
    assert "data-configuration-id" not in forged.text

    acme = await official.sign_up(tenant_id, admin_id, ACME)

    page = await official.client.get(f"/messaging/whatsapp/signup?state={acme.state}")
    assert f'data-app-id="{APP_ID}"' in page.text
    assert f'data-configuration-id="{CONFIGURATION_ID}"' in page.text
    assert page.headers["permissions-policy"] == "identity-credentials-get=()"
    assert (
        "script-src 'self' https://connect.facebook.net"
        in (page.headers["content-security-policy"])
    )

    # Meta was asked what the installer asks, with the business's own token.
    (register,) = official.meta.calls("POST", f"{API}/{ACME.phone_number_id}/register")
    pin = json.loads(register.content)["pin"]
    assert (
        len(official.meta.calls("POST", f"{API}/{ACME.waba_id}/subscribed_apps")) == 1
    )
    bridge = await acme.bridge()
    assert bridge is not None
    assert bridge.connection_config == {
        "event_delivery": "shared",
        "access_token": ACME.token,
        "phone_number_id": ACME.phone_number_id,
        "waba_id": ACME.waba_id,
        "two_step_pin": pin,
        "app_id": None,
        "app_secret": None,
        "verify_token": None,
        "group_invite_template": None,
        "group_invite_template_language": "en",
        "groups_eligibility": None,
    }

    # The state is spent: the same post again connects nothing.
    replayed = await official.client.post(
        "/messaging/whatsapp/signup",
        json={
            "state": acme.state,
            "code": ACME.code,
            "waba_id": ACME.waba_id,
            "phone_number_id": ACME.phone_number_id,
        },
    )
    assert replayed.status_code == 400
    assert "already been used" in replayed.json()["message"]

    # A stranger writing to the number is told how to link, through the one
    # address every business shares, and gets no room.
    await acme.say(STRANGER, "wamid.stranger1", "hello from a stranger")

    (notice,) = acme.sends_to(STRANGER)
    assert "isn't linked to a Switch account" in notice["text"]["body"]
    assert await acme.rooms() == []
    sends = [
        r
        for r in official.meta.requests
        if r.url.path == f"{API}/{ACME.phone_number_id}/messages"
    ]
    assert sends
    for send in sends:
        assert send.headers["authorization"] == f"Bearer {ACME.token}"
        assert send.url.params["appsecret_proof"] == _proof(ACME.token)

    # Disconnecting unsubscribes the app from the account and forgets the token.
    await official.service.disconnect(tenant_id=tenant_id, install_id=acme.install_id)

    (unsubscribe,) = official.meta.calls(
        "DELETE", f"{API}/{ACME.waba_id}/subscribed_apps"
    )
    assert unsubscribe.headers["authorization"] == f"Bearer {ACME.token}"
    ended = await acme.install()
    assert (ended.status, ended.encrypted_bot_token) == ("disconnected", None)
    assert await acme.bridge() is None


async def test_two_organisations_businesses_share_the_webhook_and_nothing_else(
    official: _OfficialApp,
) -> None:
    tenant_a, admin_a = await _organisation(official.harness)
    tenant_b, admin_b = await _organisation(official.harness)
    acme = await official.sign_up(tenant_a, admin_a, ACME)
    globex = await official.sign_up(tenant_b, admin_b, GLOBEX)

    # One body carrying both accounts' messages, as Meta may batch them.
    first = _written(ACME, STRANGER, "wamid.to-acme", "hello acme")
    second = _written(GLOBEX, ADA, "wamid.to-globex", "hello globex")
    batch = {"object": first["object"], "entry": first["entry"] + second["entry"]}
    response = await official.post(batch)
    assert response.status_code == 200

    async def both_handled() -> bool:
        return (
            await acme.account(STRANGER) is not None
            and await globex.account(ADA) is not None
        )

    await _eventually(both_handled, "each business's message to be handled")
    assert await acme.account(ADA) is None
    assert await globex.account(STRANGER) is None
    a_people = await _scoped(official.harness, tenant_a, select(ExternalUser))
    b_people = await _scoped(official.harness, tenant_b, select(ExternalUser))
    assert {p.bridge_id for p in a_people} == {acme.bridge_id}
    assert {p.bridge_id for p in b_people} == {globex.bridge_id}
    assert [s["to"] for s in acme.sends_to(STRANGER)] == [STRANGER.phone]
    assert all(
        r.headers["authorization"] == f"Bearer {GLOBEX.token}"
        for r in official.meta.requests
        if r.url.path == f"{API}/{GLOBEX.phone_number_id}/messages"
    )

    # An account nobody connected is dropped, counted and answered 200, so
    # Meta does not hold every other business's delivery against it.
    registry = MetricsRegistry()
    install(registry)
    try:
        sent_before = len(official.meta.sends())
        nobody = _written(
            _Business(NOBODY_WABA, "108880352242924", "", ""),
            STRANGER,
            "wamid.nobody",
            "anyone there?",
        )
        dropped = await official.post(nobody)
        payloads = {p.name: p for p in registry.collect()}
    finally:
        uninstall()
    assert dropped.status_code == 200
    (point,) = payloads[MESSAGING_EVENTS_IGNORED.name].numbers
    assert point.attributes == {"platform": "whatsapp", "reason": "unowned"}
    assert len(official.meta.sends()) == sent_before
    for tenant in (tenant_a, tenant_b):
        receipts = await _scoped(
            official.harness,
            tenant,
            select(MessagingEventReceipt.external_event_id),
        )
        assert "wamid.nobody" not in receipts


async def test_a_business_removing_switch_ends_the_install_and_tells_the_admins(
    official: _OfficialApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailer = _Mailer()
    monkeypatch.setattr(official.harness.collab_lifecycle, "_mailer", mailer)
    tenant_id, admin_id = await _organisation(official.harness)
    acme = await official.sign_up(tenant_id, admin_id, ACME)
    ada_id = await _member(official.harness, tenant_id, "ada")
    await _buddy(official.harness, tenant_id, ada_id, "switch-buddy-ada")
    await acme.open_chat(ADA, "wamid.welcome")
    code = await _link_code(acme, ADA, ada_id)
    await acme.say(ADA, "wamid.link", f"!link-account {code}")
    await acme.say(ADA, "wamid.hi", "hi buddy")
    assert len(await acme.rooms()) == 1

    # Meta names the account in `waba_info`; the entry is the partner's own
    # business, which routes nothing.
    uninstalled = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": _PARTNER_BUSINESS,
                "time": 1,
                "changes": [
                    {
                        "field": "account_update",
                        "value": {
                            "event": "PARTNER_APP_UNINSTALLED",
                            "waba_info": {
                                "waba_id": ACME.waba_id,
                                "owner_business_id": "1284923862322270",
                                "partner_app_id": APP_ID,
                            },
                        },
                    }
                ],
            }
        ],
    }
    response = await official.post(uninstalled)
    assert response.status_code == 200

    async def ended() -> bool:
        return (await acme.install()).status == "revoked"

    await _eventually(ended, "the install to end")
    assert (await acme.install()).encrypted_bot_token is None

    async def gone() -> bool:
        return await acme.bridge() is None

    await _eventually(gone, "the bridge to be removed")
    assert official.meta.calls("DELETE", f"{API}/{ACME.waba_id}/subscribed_apps") == []
    ((to, subject),) = mailer.sent
    assert to.startswith("admin-")
    assert "1 room(s) scheduled for message cleanup" in subject

    # What Meta goes on delivering for the account now reaches nobody.
    sent_before = len(official.meta.sends())
    await acme.post(_written(ACME, ADA, "wamid.after", "still there?"))
    assert len(official.meta.sends()) == sent_before
