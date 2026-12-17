"""A WhatsApp connection to Switch's official app, as the adapter runs it.

The connection holds the business's token, number and account and nothing of
the app's: the app secret is the deployment's, handed to the connection as it
starts. Without it the connection refuses to start rather than run unable to
send; with it every Graph call carries the official app's proof. Its claim is
its number, nothing on it is the admin's to edit, and its events never arrive
at a connection address of its own.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.install import WebhookAuthenticityError
from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.bridges.collaboration.whatsapp.adapter import (
    GROUP_FIELDS,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
)
from switch_core.bridges.collaboration.whatsapp.shared_app import WhatsAppSharedApp
from switch_core.outbound import OutboundPolicy

from .agent_senders import every_sender_an_agent
from .test_whatsapp_adapter import (
    API,
    CONFIG,
    PERSON_ID,
    PHONE_NUMBER_ID,
    FakeGraph,
    envelope,
    graph,
    listening,
    new_adapter,
    post,
    text,
)

__all__ = ["graph"]

APP = WhatsAppSharedApp(
    app_id="2345678901234567", app_secret="placeholder-official-app-secret"
)
OFFICIAL = {
    "event_delivery": "shared",
    "access_token": "placeholder-business-token",
    "phone_number_id": PHONE_NUMBER_ID,
    "waba_id": "102290129340398",
    "two_step_pin": "123456",
}


def official_adapter() -> WhatsAppAdapter:
    adapter = WhatsAppAdapter(config=WhatsAppConnectionConfig.model_validate(OFFICIAL))
    every_sender_an_agent(adapter)
    adapter.set_webhook_url("https://switch.example/messaging/bridges/b-1/events")
    return adapter


def test_the_official_shape_carries_no_app_of_its_own() -> None:
    config = WhatsAppConnectionConfig.model_validate(OFFICIAL)

    assert config.app_id is None and config.app_secret is None
    assert config.waba_id == OFFICIAL["waba_id"]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        pytest.param({"app_secret": "pasted"}, "must be empty", id="carries-a-secret"),
        pytest.param({"waba_id": None}, "WhatsApp Business account", id="no-account"),
        pytest.param(
            {"waba_id": "acme"}, "WhatsApp Business account", id="bad-account"
        ),
    ],
)
def test_an_official_connection_that_could_not_work_is_refused(
    change: dict[str, Any], said: str
) -> None:
    with pytest.raises(ValidationError, match=said):
        WhatsAppConnectionConfig.model_validate({**OFFICIAL, **change})


@pytest.mark.parametrize("missing", ["app_id", "app_secret", "verify_token"])
def test_a_connection_on_its_own_app_still_needs_all_of_it(missing: str) -> None:
    config = {key: value for key, value in CONFIG.items() if key != missing}

    with pytest.raises(ValidationError, match=f"{missing} is required"):
        WhatsAppConnectionConfig.model_validate(config)


def test_the_form_still_asks_for_everything_and_nothing_hidden() -> None:
    schema = WhatsAppConnectionConfig.model_json_schema()

    assert sorted(schema["required"]) == sorted(CONFIG)
    assert sorted(schema["properties"]) == sorted(
        [*CONFIG, "group_invite_template", "group_invite_template_language"]
    )


def test_only_a_connection_on_its_own_app_has_a_webhook_address_to_give() -> None:
    assert WhatsAppAdapter.receives_own_webhooks(CONFIG)
    assert not WhatsAppAdapter.receives_own_webhooks(OFFICIAL)


def test_an_official_connection_claims_its_number_and_edits_only_the_invite() -> None:
    assert (
        WhatsAppAdapter.claimed_workspace(dict(OFFICIAL))
        == f"WhatsApp phone number {PHONE_NUMBER_ID}"
    )
    assert WhatsAppAdapter.editable_config_keys(OFFICIAL) == frozenset(
        {"group_invite_template", "group_invite_template_language"}
    )
    assert WhatsAppAdapter.claimed_workspace(dict(CONFIG)) == (
        f"WhatsApp Meta app {CONFIG['app_id']}"
    )
    assert WhatsAppAdapter.editable_config_keys(CONFIG) is None


async def test_an_official_connection_has_no_app_credentials_to_check(
    graph: FakeGraph,
) -> None:
    await WhatsAppAdapter.verify_credentials(
        dict(OFFICIAL), outbound_policy=OutboundPolicy.parse("")
    )

    assert graph.requests == []


async def test_it_will_not_start_without_the_official_app(graph: FakeGraph) -> None:
    adapter = official_adapter()
    try:
        with pytest.raises(BridgeOperationError, match="WHATSAPP_APP_"):
            await listening(adapter)
    finally:
        await adapter.stop()


async def test_handed_the_app_it_proves_every_call_with_the_apps_secret(
    graph: FakeGraph,
) -> None:
    adapter = official_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        await listening(adapter)

        await adapter.send_message(PERSON_ID, "helper", "hello")
    finally:
        await adapter.stop()

    proof = hmac.new(
        APP.app_secret.encode(), OFFICIAL["access_token"].encode(), hashlib.sha256
    ).hexdigest()
    (send,) = [r for r in graph.requests if r.url.path.endswith("/messages")]
    assert send.url.params["appsecret_proof"] == proof
    assert send.headers["authorization"] == f"Bearer {OFFICIAL['access_token']}"


async def test_a_connection_on_its_own_app_is_never_handed_the_official_one(
    graph: FakeGraph,
) -> None:
    adapter = new_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        with pytest.raises(ValueError, match="own Meta app"):
            adapter.attach_shared_app(APP)
        await listening(adapter)
        await adapter.send_message(PERSON_ID, "helper", "hello")
    finally:
        await adapter.stop()

    (send,) = [r for r in graph.requests if r.url.path.endswith("/messages")]
    own_proof = hmac.new(
        CONFIG["app_secret"].encode(), CONFIG["access_token"].encode(), hashlib.sha256
    ).hexdigest()
    assert send.url.params["appsecret_proof"] == own_proof


async def test_its_events_never_arrive_at_a_connection_address() -> None:
    adapter = official_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        with pytest.raises(WebhookAuthenticityError, match="app's own address"):
            await adapter.verify_webhook(post(text("wamid.1", "hi"), APP.app_secret))
    finally:
        await adapter.stop()


async def test_it_checks_the_official_apps_group_webhook_fields(
    graph: FakeGraph, caplog: pytest.LogCaptureFixture
) -> None:
    graph.on(
        "GET",
        f"{API}/{APP.app_id}/subscriptions",
        lambda r: httpx.Response(
            200,
            json={
                "data": [
                    {
                        "object": "whatsapp_business_account",
                        "fields": [{"name": f} for f in ["messages", *GROUP_FIELDS]],
                    }
                ]
            },
        ),
    )
    adapter = official_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        await adapter._check_group_subscriptions()
    finally:
        await adapter.stop()

    (asked,) = [r for r in graph.requests if r.url.path.endswith("/subscriptions")]
    assert asked.headers["authorization"] == f"Bearer {APP.app_id}|{APP.app_secret}"
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_another_number_in_its_account_is_ignored_without_blaming_the_app(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = envelope({"messages": []})
    payload["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999"
    adapter = official_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        await adapter.dispatch_event(envelope_type="message", payload=payload)
    finally:
        await adapter.stop()

    (warning,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert OFFICIAL["waba_id"] in warning.getMessage()
    assert "own app" not in warning.getMessage()


async def test_fields_no_connection_reads_are_not_warned_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": OFFICIAL["waba_id"],
                "changes": [
                    {"field": "account_update", "value": {"event": "VERIFIED_ACCOUNT"}}
                ],
            }
        ],
    }
    event = WhatsAppAdapter.parse_webhook(post(payload, APP.app_secret))
    adapter = official_adapter()
    try:
        APP.attach_if_whatsapp(adapter)
        await adapter.dispatch_event(
            envelope_type=event.envelope_type, payload=event.payload
        )
    finally:
        await adapter.stop()

    assert event.envelope_type == "unhandled"
    assert not [r for r in caplog.records if r.levelno >= 30]
