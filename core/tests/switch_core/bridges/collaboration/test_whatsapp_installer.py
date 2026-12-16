"""The official WhatsApp app's installer, against a fake Graph.

What a finished Embedded Signup is turned into, and what is refused on the
way: a token that is not the app's, lacks a permission, was not granted on the
account the page named or will expire; a number from another account; a Meta
refusal at any step. Then the one webhook every business shares: its address
check, its signature, each change routed by its account, and the account
events that end an install.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.bridges.collaboration.install import (
    MessagingInstallError,
    WebhookAuthenticityError,
    WebhookPayloadError,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    SIGNATURE_HEADER,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
    sign,
)
from switch_core.bridges.collaboration.whatsapp.install import (
    WhatsAppAppInstaller,
    WhatsAppGrant,
)
from switch_core.bridges.collaboration.whatsapp.shared_app import WhatsAppSharedApp

from .test_whatsapp_adapter import (
    API,
    PHONE_NUMBER_ID,
    FakeGraph,
    Handler,
    graph_refusal,
    text,
)

APP_ID = "2345678901234567"
APP_SECRET = "placeholder-official-app-secret"
VERIFY_TOKEN = "placeholder-official-verify-token"
CONFIGURATION_ID = "3456789012345678"
WABA_ID = "102290129340398"
OTHER_WABA_ID = "101569239400667"
CODE = "placeholder-signup-code"
BUSINESS_TOKEN = "placeholder-business-token"
ORIGIN = "https://switch.example"

APP = WhatsAppSharedApp(app_id=APP_ID, app_secret=APP_SECRET)
PROOF = hmac.new(
    APP_SECRET.encode(), BUSINESS_TOKEN.encode(), hashlib.sha256
).hexdigest()

EXCHANGE = f"{API}/oauth/access_token"
DEBUG_TOKEN = f"{API}/debug_token"
NUMBERS = f"{API}/{WABA_ID}/phone_numbers"
SUBSCRIBED_APPS = f"{API}/{WABA_ID}/subscribed_apps"
REGISTER = f"{API}/{PHONE_NUMBER_ID}/register"


def described(
    *,
    app_id: str = APP_ID,
    is_valid: bool = True,
    scopes: tuple[str, ...] = (
        "whatsapp_business_management",
        "whatsapp_business_messaging",
        "public_profile",
    ),
    management: tuple[str, ...] = (WABA_ID, OTHER_WABA_ID),
    messaging: tuple[str, ...] | None = (WABA_ID, OTHER_WABA_ID),
    expires_at: int = 0,
) -> Handler:
    """`debug_token`'s answer, shaped as Meta's documentation shows it."""
    granular: list[dict[str, Any]] = [
        {"scope": "whatsapp_business_management", "target_ids": list(management)}
    ]
    if messaging is not None:
        granular.append(
            {"scope": "whatsapp_business_messaging", "target_ids": list(messaging)}
        )
    data = {
        "app_id": app_id,
        "type": "SYSTEM_USER",
        "is_valid": is_valid,
        "scopes": list(scopes),
        "granular_scopes": granular,
        "expires_at": expires_at,
    }
    return lambda r: httpx.Response(200, json={"data": data})


def number(
    phone_number_id: str = PHONE_NUMBER_ID, *, platform_type: str = "NOT_APPLICABLE"
) -> dict[str, Any]:
    return {
        "id": phone_number_id,
        "display_phone_number": "+1 555-078-3881",
        "verified_name": "Acme",
        "platform_type": platform_type,
    }


def numbers(*listed: dict[str, Any]) -> Handler:
    return lambda r: httpx.Response(200, json={"data": list(listed)})


class MetaGraph(FakeGraph):
    """The adapter tests' fake Graph, answering what a finished signup asks of
    Meta the way Meta answers a business that did everything right."""

    def __init__(self) -> None:
        super().__init__()
        self.on(
            "GET",
            EXCHANGE,
            lambda r: httpx.Response(
                200, json={"access_token": BUSINESS_TOKEN, "token_type": "bearer"}
            ),
        )
        self.on("GET", DEBUG_TOKEN, described())
        self.on("GET", NUMBERS, numbers(number("109999999999999"), number()))
        self.on(
            "POST",
            SUBSCRIBED_APPS,
            lambda r: httpx.Response(200, json={"success": True}),
        )
        self.on(
            "DELETE",
            SUBSCRIBED_APPS,
            lambda r: httpx.Response(200, json={"success": True}),
        )
        self.on("POST", REGISTER, lambda r: httpx.Response(200, json={"success": True}))

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [
            request
            for request in self.requests
            if request.method == method and request.url.path == path
        ]


@pytest.fixture
def meta(monkeypatch: pytest.MonkeyPatch) -> MetaGraph:
    """A `MetaGraph` every HTTP client made from now on talks to."""
    fake = MetaGraph()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(fake.handle))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


def installer() -> WhatsAppAppInstaller:
    return WhatsAppAppInstaller(
        app=APP,
        configuration_id=CONFIGURATION_ID,
        verify_token=VERIFY_TOKEN,
        public_origin=ORIGIN,
    )


async def redeem(
    waba_id: str = WABA_ID, phone_number_id: str = PHONE_NUMBER_ID
) -> WhatsAppGrant:
    return await installer().redeem_signup(
        code=CODE, waba_id=waba_id, phone_number_id=phone_number_id
    )


def query(request: httpx.Request) -> dict[str, str]:
    return {
        key: values[0] for key, values in parse_qs(request.url.query.decode()).items()
    }


# ── Redeeming a signup ────────────────────────────────────────────────────────


async def test_a_finished_signup_becomes_a_connection_to_the_official_app(
    meta: MetaGraph,
) -> None:
    grant = await redeem()

    (exchange,) = meta.calls("GET", EXCHANGE)
    assert query(exchange) == {
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "code": CODE,
    }
    (debug,) = meta.calls("GET", DEBUG_TOKEN)
    assert query(debug)["input_token"] == BUSINESS_TOKEN
    assert debug.headers["authorization"] == f"Bearer {APP_ID}|{APP_SECRET}"
    for request in (
        *meta.calls("GET", NUMBERS),
        *meta.calls("POST", SUBSCRIBED_APPS),
        *meta.calls("POST", REGISTER),
    ):
        assert request.headers["authorization"] == f"Bearer {BUSINESS_TOKEN}"
        assert query(request)["appsecret_proof"] == PROOF
    assert len(meta.calls("POST", SUBSCRIBED_APPS)) == 1
    (register,) = meta.calls("POST", REGISTER)
    body = json.loads(register.content)
    assert body["messaging_product"] == "whatsapp"
    assert len(body["pin"]) == 6 and body["pin"].isdigit()

    assert grant.external_workspace_id == WABA_ID
    assert grant.bot_token == BUSINESS_TOKEN
    assert grant.phone_number_id == PHONE_NUMBER_ID
    assert grant.two_step_pin == body["pin"]
    assert grant.workspace_name == "Acme (+1 555-078-3881)"
    assert body["pin"] not in repr(grant)

    config = installer().connection_config(grant)
    assert config == {
        "event_delivery": "shared",
        "access_token": BUSINESS_TOKEN,
        "phone_number_id": PHONE_NUMBER_ID,
        "waba_id": WABA_ID,
        "two_step_pin": body["pin"],
    }
    validated = WhatsAppConnectionConfig.model_validate(config)
    assert validated.app_secret is None
    assert (
        WhatsAppAdapter.claimed_workspace(config)
        == f"WhatsApp phone number {PHONE_NUMBER_ID}"
    )
    assert installer().workspace_of_bridge(config) == WABA_ID


async def test_a_number_already_registered_is_connected_as_it_is(
    meta: MetaGraph,
) -> None:
    meta.on("GET", NUMBERS, numbers(number(platform_type="CLOUD_API")))

    grant = await redeem()

    assert meta.calls("POST", REGISTER) == []
    assert grant.two_step_pin is None
    assert "two_step_pin" not in installer().connection_config(grant)


async def test_the_number_is_found_on_a_later_page_of_the_account(
    meta: MetaGraph,
) -> None:
    pages = iter(
        [
            httpx.Response(
                200,
                json={
                    "data": [number("109999999999999")],
                    "paging": {
                        "cursors": {"after": "cursor-2"},
                        "next": "https://graph.facebook.com/next",
                    },
                },
            ),
            httpx.Response(200, json={"data": [number()]}),
        ]
    )
    meta.on("GET", NUMBERS, lambda r: next(pages))

    grant = await redeem()

    first, second = meta.calls("GET", NUMBERS)
    assert "after" not in query(first)
    assert query(second)["after"] == "cursor-2"
    assert grant.phone_number_id == PHONE_NUMBER_ID


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        pytest.param(described(is_valid=False), "not valid", id="invalid"),
        pytest.param(
            described(app_id="9999999999999999"), "not Switch's", id="other-app"
        ),
        pytest.param(
            described(scopes=("whatsapp_business_management",)),
            "whatsapp_business_messaging",
            id="no-messaging-permission",
        ),
        pytest.param(
            described(management=(OTHER_WABA_ID,)),
            f"did not share WhatsApp Business account {WABA_ID}",
            id="account-not-granted",
        ),
        pytest.param(
            described(messaging=(OTHER_WABA_ID,)),
            f"did not share WhatsApp Business account {WABA_ID}",
            id="account-not-granted-for-messaging",
        ),
        pytest.param(
            described(expires_at=1_900_000_000),
            "Token expiration: Never",
            id="expiring-token",
        ),
    ],
)
async def test_a_token_meta_would_not_honour_for_this_account_is_refused(
    meta: MetaGraph, answer: Handler, said: str
) -> None:
    meta.on("GET", DEBUG_TOKEN, answer)

    with pytest.raises(MessagingInstallError, match=said):
        await redeem()

    assert meta.calls("POST", SUBSCRIBED_APPS) == []
    assert meta.calls("POST", REGISTER) == []


async def test_messaging_granted_without_listed_accounts_is_enough(
    meta: MetaGraph,
) -> None:
    meta.on("GET", DEBUG_TOKEN, described(messaging=None))

    grant = await redeem()

    assert grant.external_workspace_id == WABA_ID


async def test_a_number_from_another_account_is_refused(meta: MetaGraph) -> None:
    with pytest.raises(MessagingInstallError, match="is not in WhatsApp Business"):
        await redeem(phone_number_id="108888888888888")

    assert meta.calls("POST", SUBSCRIBED_APPS) == []
    assert meta.calls("POST", REGISTER) == []


async def test_ids_that_are_not_meta_ids_are_refused_before_meta_is_asked(
    meta: MetaGraph,
) -> None:
    with pytest.raises(MessagingInstallError, match="did not name"):
        await redeem(waba_id="../me")

    assert meta.requests == []


async def test_a_refused_code_says_it_works_once_and_briefly(meta: MetaGraph) -> None:
    meta.on(
        "GET",
        EXCHANGE,
        lambda r: graph_refusal(400, 100, "This authorization code has expired."),
    )

    with pytest.raises(MessagingInstallError, match="five minutes"):
        await redeem()

    assert meta.calls("GET", DEBUG_TOKEN) == []


async def test_a_refused_subscription_registers_nothing(meta: MetaGraph) -> None:
    meta.on(
        "POST",
        SUBSCRIBED_APPS,
        lambda r: graph_refusal(403, 200, "Permissions error"),
    )

    with pytest.raises(MessagingInstallError, match="Permissions error"):
        await redeem()

    assert meta.calls("POST", REGISTER) == []


async def test_a_refused_registration_is_reported_and_not_tried_again(
    meta: MetaGraph,
) -> None:
    meta.on(
        "POST",
        REGISTER,
        lambda r: graph_refusal(400, 133005, "Two step verification PIN Mismatch"),
    )

    with pytest.raises(MessagingInstallError, match="PIN Mismatch"):
        await redeem()

    assert len(meta.calls("POST", REGISTER)) == 1


async def test_an_oauth_callback_cannot_install_whatsapp(meta: MetaGraph) -> None:
    with pytest.raises(MessagingInstallError, match="signup page"):
        await installer().redeem(code=CODE, redirect_uri=f"{ORIGIN}/callback")

    assert meta.requests == []


def test_the_install_starts_on_the_signup_page() -> None:
    url = urlsplit(installer().authorize_url(state="v1.state", redirect_uri="unused"))

    assert f"{url.scheme}://{url.netloc}" == ORIGIN
    assert url.path == "/messaging/whatsapp/signup"
    assert parse_qs(url.query) == {"state": ["v1.state"]}


def test_a_connection_on_its_own_app_names_no_account_to_check() -> None:
    own_app = {
        "access_token": "placeholder-token",
        "app_id": APP_ID,
        "phone_number_id": PHONE_NUMBER_ID,
        "app_secret": "placeholder-secret",
        "verify_token": "placeholder-verify",
    }

    assert installer().workspace_of_bridge(own_app) is None


# ── Disconnecting ─────────────────────────────────────────────────────────────


async def test_disconnecting_unsubscribes_the_app_from_the_account(
    meta: MetaGraph,
) -> None:
    await installer().revoke(bot_token=BUSINESS_TOKEN, external_workspace_id=WABA_ID)

    (unsubscribe,) = meta.calls("DELETE", SUBSCRIBED_APPS)
    assert unsubscribe.headers["authorization"] == f"Bearer {BUSINESS_TOKEN}"
    assert query(unsubscribe)["appsecret_proof"] == PROOF


@pytest.mark.parametrize(
    ("status", "code"),
    [
        pytest.param(401, 190, id="dead-token"),
        pytest.param(404, 803, id="not-subscribed"),
        pytest.param(403, 200, id="access-taken-away"),
    ],
)
async def test_an_account_switch_can_no_longer_reach_is_already_let_go(
    meta: MetaGraph, status: int, code: int
) -> None:
    meta.on("DELETE", SUBSCRIBED_APPS, lambda r: graph_refusal(status, code, "gone"))

    await installer().revoke(bot_token=BUSINESS_TOKEN, external_workspace_id=WABA_ID)


async def test_any_other_refusal_to_unsubscribe_is_reported(meta: MetaGraph) -> None:
    meta.on(
        "DELETE",
        SUBSCRIBED_APPS,
        lambda r: graph_refusal(500, 2, "An unexpected error occurred"),
    )

    with pytest.raises(MessagingInstallError, match="unexpected error"):
        await installer().revoke(
            bot_token=BUSINESS_TOKEN, external_workspace_id=WABA_ID
        )


# ── The shared webhook ────────────────────────────────────────────────────────


def test_metas_address_check_is_answered_only_with_the_verify_token() -> None:
    check = {
        "hub.mode": "subscribe",
        "hub.verify_token": VERIFY_TOKEN,
        "hub.challenge": "1158201444",
    }

    assert (
        installer().unsigned_handshake(endpoint="events", query=check) == "1158201444"
    )
    assert (
        installer().unsigned_handshake(
            endpoint="events", query={**check, "hub.verify_token": "guessed"}
        )
        is None
    )
    assert (
        installer().unsigned_handshake(
            endpoint="events", query={**check, "hub.mode": "unsubscribe"}
        )
        is None
    )
    assert installer().unsigned_handshake(endpoint="events", query={}) is None


async def test_a_webhook_must_be_signed_with_the_official_apps_secret() -> None:
    body = json.dumps(text("wamid.1", "hi")).encode()

    await installer().verify_webhook(
        endpoint="events",
        headers={SIGNATURE_HEADER: sign(APP_SECRET, body)},
        query={},
        body=body,
    )
    with pytest.raises(WebhookAuthenticityError):
        await installer().verify_webhook(
            endpoint="events",
            headers={SIGNATURE_HEADER: sign("another-apps-secret", body)},
            query={},
            body=body,
        )
    with pytest.raises(WebhookAuthenticityError):
        await installer().verify_webhook(
            endpoint="events", headers={}, query={}, body=body
        )


def _partner_event(event: str, **waba_info: str) -> dict[str, Any]:
    return {
        "field": "account_update",
        "value": {
            "event": event,
            "waba_info": {"waba_id": WABA_ID, "owner_business_id": "1", **waba_info},
        },
    }


def test_each_change_is_an_event_routed_by_its_own_account() -> None:
    message = text("wamid.first", "hello")["entry"][0]["changes"][0]
    status = text("wamid.x", "x")["entry"][0]["changes"][0]
    status["value"] = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": PHONE_NUMBER_ID},
        "statuses": [{"id": "wamid.out1", "status": "delivered"}],
    }
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {"id": WABA_ID, "time": 1, "changes": [message, status]},
                {
                    "id": "2949482758682047",
                    "time": 1,
                    "changes": [_partner_event("PARTNER_APP_INSTALLED")],
                },
                {
                    "id": OTHER_WABA_ID,
                    "time": 1,
                    "changes": [
                        {
                            "field": "phone_number_quality_update",
                            "value": {"event": "FLAGGED"},
                        }
                    ],
                },
            ],
        }
    ).encode()

    events = installer().parse_webhook(
        endpoint="events", headers={}, query={}, body=body
    )

    assert [e.envelope_type for e in events] == [
        "message",
        "status",
        "unhandled",
        "unhandled",
    ]
    assert [e.external_event_id for e in events] == ["wamid.first", None, None, None]
    assert [installer().workspace_of_event(e.payload) for e in events] == [
        WABA_ID,
        WABA_ID,
        WABA_ID,
        OTHER_WABA_ID,
    ]
    for event in events:
        (entry,) = event.payload["entry"]
        assert len(entry["changes"]) == 1
    assert events[0].payload["entry"][0]["changes"][0] == message


def test_a_body_that_is_not_a_business_account_webhook_is_unreadable() -> None:
    with pytest.raises(WebhookPayloadError):
        installer().parse_webhook(
            endpoint="events",
            headers={},
            query={},
            body=json.dumps({"object": "page", "entry": []}).encode(),
        )


@pytest.mark.parametrize(
    ("change", "ends"),
    [
        pytest.param(
            _partner_event("PARTNER_APP_UNINSTALLED", partner_app_id=APP_ID),
            "uninstalled Switch's WhatsApp app",
            id="our-app-uninstalled",
        ),
        pytest.param(
            _partner_event("PARTNER_APP_UNINSTALLED"),
            "uninstalled Switch's WhatsApp app",
            id="uninstalled-unnamed",
        ),
        pytest.param(
            _partner_event(
                "PARTNER_APP_UNINSTALLED", partner_app_id="9999999999999999"
            ),
            None,
            id="another-partners-app-uninstalled",
        ),
        pytest.param(
            _partner_event("PARTNER_REMOVED"),
            "stopped sharing its WhatsApp Business account",
            id="partner-removed",
        ),
        pytest.param(
            {"field": "account_update", "value": {"event": "ACCOUNT_DELETED"}},
            "was deleted",
            id="account-deleted",
        ),
        pytest.param(
            _partner_event("PARTNER_APP_INSTALLED", partner_app_id=APP_ID),
            None,
            id="installed",
        ),
        pytest.param(
            {"field": "account_update", "value": {"event": "ACCOUNT_RESTRICTION"}},
            None,
            id="restricted",
        ),
        pytest.param(
            {"field": "phone_number_quality_update", "value": {"event": "FLAGGED"}},
            None,
            id="other-field",
        ),
    ],
)
def test_the_account_events_that_end_an_install(
    change: dict[str, Any], ends: str | None
) -> None:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": WABA_ID, "time": 1, "changes": [change]}],
    }

    reason = installer().revocation_of_event(payload)

    if ends is None:
        assert reason is None
    else:
        assert reason is not None and ends in reason
    assert installer().workspace_of_event(payload) == WABA_ID
