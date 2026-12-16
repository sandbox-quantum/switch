"""The WhatsApp adapter against a Graph API mocked at the HTTP transport.

Payloads are shaped as the Cloud API sends them; nothing of the adapter itself
is replaced, so what is asserted is what would reach Meta.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    ChannelNotBindable,
    MessagePartlySent,
    PrivateNoticeRefused,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.agent_marks import agent_marker
from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.install import (
    WebhookAuthenticityError,
    WebhookPayloadError,
    WebhookRequest,
)
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    InboundCommand,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundPostRefused,
    InboundReaction,
    PendingFile,
)
from switch_core.bridges.collaboration.platforms import PLATFORMS
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.bridges.collaboration.whatsapp import adapter as whatsapp_adapter
from switch_core.bridges.collaboration.whatsapp.adapter import (
    MAX_VIDEO_BYTES,
    SIGNATURE_HEADER,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
    sign,
)
from switch_core.bridges.collaboration.whatsapp.client import (
    GRAPH_API_VERSION,
    WhatsAppGraphError,
    graph_error,
)
from switch_core.bridges.collaboration.whatsapp.errors import (
    LEGACY_CHAT,
    WINDOW_CLOSED,
    WhatsAppRefused,
    WhatsAppStillBusy,
)
from switch_core.db.models import ApprovalRequest
from switch_core.outbound import OutboundPolicy
from switch_core.session_activity.cards import approval_request
from switch_core.sessions.contract import DecidedBy, TurnUpsert

from .agent_senders import every_sender_an_agent

APP_ID = "1234567890123456"
PHONE_NUMBER_ID = "106540352242922"
BUSINESS_NUMBER = "15550783881"
PERSON = "16505551234"
PERSON_ID = "US.13491208655302741918"
GROUP_ID = "Y2FwaV9ncm91cDoxNzA1NTU1MDEzOToxMjAzNjM0MDQ2OTQyMzM4MjAZD"
CONFIG = {
    "access_token": "EAAtest-token",
    "app_id": APP_ID,
    "phone_number_id": PHONE_NUMBER_ID,
    "app_secret": "app-secret-value",
    "verify_token": "chosen-verify-token",
}
PROOF = hmac.new(
    CONFIG["app_secret"].encode(), CONFIG["access_token"].encode(), hashlib.sha256
).hexdigest()
API = f"/{GRAPH_API_VERSION}"
HELPER = f"{agent_marker('helper')} *helper*"

Handler = Callable[[httpx.Request], httpx.Response]


def graph_refusal(status: int, code: int, message: str) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "error": {
                "message": message,
                "type": "OAuthException",
                "code": code,
                "error_data": {"messaging_product": "whatsapp", "details": message},
                "fbtrace_id": "trace",
            }
        },
    )


class FakeGraph:
    """Records every request to Graph and answers it from a route table.

    A message send is answered with a fresh `wamid` unless a route says
    otherwise, which is what the Cloud API does with an accepted message.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Handler] = {}
        self._sent = 0

    def on(self, method: str, path: str, handler: Handler) -> None:
        self.routes[(method, path)] = handler

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        if route is not None:
            return route(request)
        if request.method == "POST" and request.url.path.endswith("/messages"):
            if json.loads(request.content).get("status") == "read":
                return httpx.Response(200, json={"success": True})
            self._sent += 1
            return httpx.Response(
                200,
                json={
                    "messaging_product": "whatsapp",
                    "contacts": [{"input": PERSON, "wa_id": PERSON}],
                    "messages": [{"id": f"wamid.out{self._sent}"}],
                },
            )
        return httpx.Response(404, json={"error": {"message": "no route"}})

    def sends(self) -> list[dict[str, Any]]:
        """The bodies of every message send, read receipts left out."""
        bodies = [
            json.loads(r.content)
            for r in self.requests
            if r.method == "POST" and r.url.path.endswith("/messages")
        ]
        return [b for b in bodies if b.get("status") != "read"]

    def receipts(self) -> list[dict[str, Any]]:
        return [
            body
            for r in self.requests
            if r.method == "POST" and r.url.path.endswith("/messages")
            for body in [json.loads(r.content)]
            if body.get("status") == "read"
        ]


def mock_graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    """A `FakeGraph` every HTTP client made from now on talks to."""
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(fake.handle))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


def new_adapter() -> WhatsAppAdapter:
    adapter = WhatsAppAdapter(config=WhatsAppConnectionConfig.model_validate(CONFIG))
    every_sender_an_agent(adapter)
    adapter.set_webhook_url("https://switch.example/messaging/bridges/b-1/events")
    return adapter


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    return mock_graph(monkeypatch)


@pytest.fixture
async def adapter(graph: FakeGraph) -> Any:
    adapter = new_adapter()
    yield adapter
    await adapter.stop()


class Heard:
    def __init__(self) -> None:
        self.messages: list[InboundMessage] = []
        self.commands: list[InboundCommand] = []

    async def message(self, message: InboundMessage) -> None:
        self.messages.append(message)

    async def command(self, command: InboundCommand) -> None:
        self.commands.append(command)


async def listening(adapter: WhatsAppAdapter) -> Heard:
    """Start `adapter`, hearing its messages and commands."""
    heard = Heard()

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(heard.message, heard.command, ignore, ignore, ignore)
    return heard


@pytest.fixture
async def heard(adapter: WhatsAppAdapter) -> Heard:
    return await listening(adapter)


def envelope(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "102290129340398",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": BUSINESS_NUMBER,
                                "phone_number_id": PHONE_NUMBER_ID,
                            },
                            **value,
                        },
                    }
                ],
            }
        ],
    }


def inbound(
    message: dict[str, Any],
    *,
    sender: str = PERSON,
    user_id: str = PERSON_ID,
    name: str = "Ada Lovelace",
) -> dict[str, Any]:
    return envelope(
        {
            "contacts": [
                {"profile": {"name": name}, "wa_id": sender, "user_id": user_id}
            ],
            "messages": [
                {
                    "from": sender,
                    "from_user_id": user_id,
                    "timestamp": "1761700000",
                    **message,
                },
            ],
        }
    )


def text(
    wamid: str, body: str, *, sender: str = PERSON, **extra: Any
) -> dict[str, Any]:
    return inbound(
        {"id": wamid, "type": "text", "text": {"body": body}, **extra}, sender=sender
    )


def post(payload: dict[str, Any], secret: str = CONFIG["app_secret"]) -> WebhookRequest:
    body = json.dumps(payload).encode()
    return WebhookRequest(
        method="POST",
        headers={SIGNATURE_HEADER: sign(secret, body)},
        query={},
        body=body,
    )


async def deliver(adapter: WhatsAppAdapter, payload: dict[str, Any]) -> None:
    request = post(payload)
    await adapter.verify_webhook(request)
    event = adapter.parse_webhook(request)
    await adapter.dispatch_event(
        envelope_type=event.envelope_type, payload=event.payload
    )


# ── Registration and declarations ─────────────────────────────────────────────


def failed_status(wamid: str, code: int, message: str = "refused") -> dict[str, Any]:
    """A status saying WhatsApp gave up on a message it had accepted."""
    return envelope(
        {
            "statuses": [
                {
                    "id": wamid,
                    "status": "failed",
                    "timestamp": "1761700000",
                    "recipient_id": PERSON,
                    "recipient_user_id": PERSON_ID,
                    "errors": [{"code": code, "title": message, "message": message}],
                }
            ]
        }
    )


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every wait the adapter asks for, in order, none of them waited."""
    waited: list[float] = []

    async def sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(whatsapp_adapter.asyncio, "sleep", sleep)
    return waited


class TestTheAdapterDeclaresItself:
    def test_it_is_registered_under_its_key(self) -> None:
        keys = {p.key: p for p in PLATFORMS}
        assert keys["whatsapp"].adapter is WhatsAppAdapter
        assert keys["whatsapp"].config is WhatsAppConnectionConfig

    def test_it_ships_its_name_and_logo(self) -> None:
        described = WhatsAppAdapter.describe("whatsapp")
        assert described.display_name == "WhatsApp"
        assert described.icon_svg is not None and "<svg" in described.icon_svg
        assert described.docs_slug is None

    def test_what_whatsapp_cannot_do_is_declared(self) -> None:
        assert WhatsAppAdapter.receives_webhooks is True
        assert WhatsAppAdapter.supports_directory_search is False
        assert WhatsAppAdapter.renders_custom_url_schemes is False

    def test_a_room_made_from_switch_is_an_invite_only_group(self) -> None:
        assert WhatsAppAdapter.supports_channel_creation is True
        assert WhatsAppAdapter.supports_private_channels is True
        assert WhatsAppAdapter.adds_people_by_invitation is True
        assert WhatsAppAdapter.channel_member_limit == 8
        assert WhatsAppAdapter.makes_rooms_for_unknown_channels is False

    def test_it_is_the_one_platform_that_cannot_edit(self) -> None:
        assert [p.key for p in PLATFORMS if not p.adapter.edits_messages] == [
            "whatsapp"
        ]
        assert WhatsAppAdapter.removes_cleared_attention is False
        assert WhatsAppAdapter.redraws_for_elapsed_time is False

    def test_it_keeps_quiet_since_it_opens_nothing(self) -> None:
        assert WhatsAppAdapter.keeps_quiet_unless_listening is True

    def test_a_notice_for_one_person_goes_to_their_own_chat(self) -> None:
        assert WhatsAppAdapter.private_notice_delivery == "direct_message"

    def test_one_meta_app_is_claimed_once_whatever_its_number(self) -> None:
        assert WhatsAppAdapter.claimed_workspace(dict(CONFIG)) == (
            f"WhatsApp Meta app {APP_ID}"
        )
        assert WhatsAppAdapter.claimed_workspace(
            {**CONFIG, "phone_number_id": "999"}
        ) == WhatsAppAdapter.claimed_workspace(dict(CONFIG))

    def test_the_claim_is_read_as_the_form_reads_it(self) -> None:
        assert WhatsAppAdapter.claimed_workspace(
            {**CONFIG, "app_id": f" {APP_ID} "}
        ) == WhatsAppAdapter.claimed_workspace(dict(CONFIG))
        with pytest.raises(ValidationError):
            WhatsAppAdapter.claimed_workspace(
                {k: v for k, v in CONFIG.items() if k != "app_id"}
            )


class TestPeopleAreNamedWithoutTheirNumber:
    def test_a_scoped_id_or_a_phone_number_is_a_placeholder_name(
        self, adapter: WhatsAppAdapter
    ) -> None:
        assert adapter.is_placeholder_username(PERSON_ID)
        assert adapter.is_placeholder_username(PERSON)
        assert not adapter.is_placeholder_username("ada")
        assert not adapter.is_placeholder_username(f"AdaLovelace_{PERSON_ID}")

    @pytest.mark.parametrize(
        ("user_id", "stored"),
        [
            (PERSON_ID, f"AdaLovelace_{PERSON_ID}"),
            (PERSON, f"AdaLovelace_{PERSON}"),
        ],
        ids=["user id", "linked by an earlier release"],
    )
    def test_the_account_search_shows_the_name_not_the_id(
        self, adapter: WhatsAppAdapter, user_id: str, stored: str
    ) -> None:
        label = adapter.known_user_label(user_id, stored)
        assert (label.display_name, label.has_handle) == ("AdaLovelace", False)

    @pytest.mark.parametrize("stored", [PERSON_ID, PERSON])
    def test_a_person_with_no_name_is_never_shown_by_number_or_id(
        self, adapter: WhatsAppAdapter, stored: str
    ) -> None:
        label = adapter.known_user_label(stored, stored)
        assert label.display_name == "WhatsApp user (no profile name)"
        assert label.has_handle is False


# ── Connection config ─────────────────────────────────────────────────────────


class TestTheConnectForm:
    def test_a_complete_config_parses_with_whitespace_trimmed(self) -> None:
        config = WhatsAppConnectionConfig.model_validate(
            {**CONFIG, "access_token": "  EAAtest-token\n"}
        )
        assert config.access_token == "EAAtest-token"
        assert config.phone_number_id == PHONE_NUMBER_ID

    @pytest.mark.parametrize("field", sorted(CONFIG))
    def test_a_missing_field_is_refused(self, field: str) -> None:
        values = {k: v for k, v in CONFIG.items() if k != field}
        with pytest.raises(ValidationError) as caught:
            WhatsAppConnectionConfig.model_validate(values)
        assert field in str(caught.value)

    @pytest.mark.parametrize("field", sorted(CONFIG))
    def test_a_blank_field_is_refused_by_name(self, field: str) -> None:
        with pytest.raises(ValidationError) as caught:
            WhatsAppConnectionConfig.model_validate({**CONFIG, field: "   "})
        assert f"{field} is empty" in str(caught.value)

    def test_a_phone_number_in_place_of_its_id_is_refused(self) -> None:
        with pytest.raises(ValidationError) as caught:
            WhatsAppConnectionConfig.model_validate(
                {**CONFIG, "phone_number_id": "+1 555 078 3881"}
            )
        assert "not the phone number itself" in str(caught.value)

    def test_an_app_name_in_place_of_its_id_is_refused(self) -> None:
        with pytest.raises(ValidationError) as caught:
            WhatsAppConnectionConfig.model_validate({**CONFIG, "app_id": "Acme Bot"})
        assert "numeric App ID" in str(caught.value)

    def test_a_refused_value_is_not_echoed_back(self) -> None:
        with pytest.raises(ValidationError) as caught:
            WhatsAppConnectionConfig.model_validate(
                {**CONFIG, "phone_number_id": "secret-looking-value"}
            )
        assert "secret-looking-value" not in str(caught.value)

    def test_every_field_tells_the_operator_where_to_find_it(self) -> None:
        schema = WhatsAppConnectionConfig.model_json_schema()
        assert sorted(schema["required"]) == sorted(CONFIG)
        for field in CONFIG:
            assert schema["properties"][field]["title"]
            assert schema["properties"][field]["description"]


# ── Credentials and failures ──────────────────────────────────────────────────


def token_described(
    app_id: str = APP_ID,
    *,
    is_valid: bool = True,
    scopes: tuple[str, ...] = (
        "whatsapp_business_messaging",
        "whatsapp_business_management",
    ),
) -> Handler:
    data: dict[str, Any] = {
        "app_id": app_id,
        "type": "SYSTEM_USER",
        "is_valid": is_valid,
        "scopes": list(scopes),
    }
    if not is_valid:
        data["error"] = {"code": 190, "message": "Session has expired"}
    return lambda r: httpx.Response(200, json={"data": data})


def phone_number_read(r: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "display_phone_number": "+1 555-078-3881",
            "verified_name": "Acme",
            "id": PHONE_NUMBER_ID,
        },
    )


class TestCredentialsAreCheckedBeforeSaving:
    async def test_good_credentials_pass_with_the_app_secret_proved(
        self, graph: FakeGraph
    ) -> None:
        graph.on("GET", f"{API}/debug_token", token_described())
        graph.on("GET", f"{API}/{PHONE_NUMBER_ID}", phone_number_read)

        await WhatsAppAdapter.verify_credentials(
            dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
        )

        described, read = graph.requests
        assert described.url.params["input_token"] == CONFIG["access_token"]
        assert described.headers["authorization"] == (
            f"Bearer {APP_ID}|{CONFIG['app_secret']}"
        )
        assert read.headers["authorization"] == f"Bearer {CONFIG['access_token']}"
        assert read.url.params["appsecret_proof"] == PROOF

    async def test_a_token_from_another_app_is_refused(self, graph: FakeGraph) -> None:
        graph.on("GET", f"{API}/debug_token", token_described("999"))
        graph.on("GET", f"{API}/{PHONE_NUMBER_ID}", phone_number_read)

        with pytest.raises(BridgeCredentialError) as caught:
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )

        assert f"issued for Meta app 999, not app {APP_ID}" in str(caught.value)

    async def test_a_token_that_cannot_send_messages_is_refused(
        self, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{API}/debug_token",
            token_described(scopes=("whatsapp_business_management",)),
        )
        graph.on("GET", f"{API}/{PHONE_NUMBER_ID}", phone_number_read)

        with pytest.raises(BridgeCredentialError) as caught:
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )

        assert "whatsapp_business_messaging" in str(caught.value)

    async def test_an_expired_token_fails_with_metas_explanation(
        self, graph: FakeGraph
    ) -> None:
        graph.on("GET", f"{API}/debug_token", token_described(is_valid=False))

        with pytest.raises(BridgeCredentialError) as caught:
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )

        assert "Session has expired" in str(caught.value)

    async def test_a_wrong_app_secret_fails_with_metas_explanation(
        self, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{API}/debug_token",
            lambda r: graph_refusal(400, 101, "Error validating client secret."),
        )

        with pytest.raises(BridgeCredentialError) as caught:
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )

        assert "Error validating client secret" in str(caught.value)
        assert "code 101" in str(caught.value)

    async def test_a_number_the_token_cannot_reach_fails_with_metas_explanation(
        self, graph: FakeGraph
    ) -> None:
        graph.on("GET", f"{API}/debug_token", token_described())
        graph.on(
            "GET",
            f"{API}/{PHONE_NUMBER_ID}",
            lambda r: graph_refusal(
                400, 100, "Unsupported get request. Object does not exist"
            ),
        )

        with pytest.raises(BridgeCredentialError) as caught:
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )

        assert "Object does not exist" in str(caught.value)
        assert "code 100" in str(caught.value)

    async def test_an_unreachable_graph_fails_saying_so(self, graph: FakeGraph) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        graph.on("GET", f"{API}/debug_token", down)

        with pytest.raises(BridgeCredentialError, match="Could not reach"):
            await WhatsAppAdapter.verify_credentials(
                dict(CONFIG), outbound_policy=OutboundPolicy.parse("")
            )


class TestFailuresAreClassified:
    def _graph_error(self, status: int, code: int) -> WhatsAppGraphError:
        return graph_error(graph_refusal(status, code, "refused"))

    def test_a_rejected_token_is_an_auth_failure(self) -> None:
        assert WhatsAppAdapter.classify_failure(self._graph_error(401, 190)) == (
            "auth_failed"
        )
        assert WhatsAppAdapter.classify_failure(self._graph_error(400, 190)) == (
            "auth_failed"
        )

    def test_an_unreachable_graph_is_the_network(self) -> None:
        request = httpx.Request("POST", "https://graph.facebook.com/")
        assert WhatsAppAdapter.classify_failure(
            httpx.ConnectError("refused", request=request)
        ) == ("network")

    def test_any_other_refusal_is_the_platforms(self) -> None:
        assert WhatsAppAdapter.classify_failure(self._graph_error(400, 131026)) == (
            "platform_error"
        )

    def test_anything_else_is_left_to_switch(self) -> None:
        assert WhatsAppAdapter.classify_failure(ValueError("x")) is None
        assert WhatsAppAdapter.classify_failure(BridgeOperationError("x")) is None


class TestStarting:
    async def test_without_a_public_address_it_refuses_to_start(
        self, graph: FakeGraph
    ) -> None:
        adapter = WhatsAppAdapter(
            config=WhatsAppConnectionConfig.model_validate(CONFIG)
        )
        every_sender_an_agent(adapter)

        async def ignore(_: Any) -> None:
            return None

        with pytest.raises(BridgeOperationError, match="MESSAGING_PUBLIC_URL"):
            await adapter.start(ignore, ignore, ignore, ignore, ignore)
        await adapter.stop()
        assert graph.requests == []


# ── Webhooks ──────────────────────────────────────────────────────────────────


class TestWebhooksProveThemselves:
    async def test_a_correctly_signed_post_is_accepted(
        self, adapter: WhatsAppAdapter
    ) -> None:
        await adapter.verify_webhook(post(text("wamid.in1", "hi")))

    async def test_a_post_signed_with_another_secret_is_refused(
        self, adapter: WhatsAppAdapter
    ) -> None:
        with pytest.raises(WebhookAuthenticityError):
            await adapter.verify_webhook(post(text("wamid.in1", "hi"), "other"))

    async def test_a_post_with_no_signature_is_refused(
        self, adapter: WhatsAppAdapter
    ) -> None:
        request = post(text("wamid.in1", "hi"))
        with pytest.raises(WebhookAuthenticityError):
            await adapter.verify_webhook(
                WebhookRequest(method="POST", headers={}, query={}, body=request.body)
            )

    async def test_a_body_changed_after_signing_is_refused(
        self, adapter: WhatsAppAdapter
    ) -> None:
        request = post(text("wamid.in1", "hi"))
        with pytest.raises(WebhookAuthenticityError):
            await adapter.verify_webhook(
                WebhookRequest(
                    method="POST",
                    headers=request.headers,
                    query={},
                    body=request.body.replace(b"hi", b"ho"),
                )
            )

    async def test_the_address_check_is_answered_with_its_challenge(
        self, adapter: WhatsAppAdapter
    ) -> None:
        request = WebhookRequest(
            method="GET",
            headers={},
            query={
                "hub.mode": "subscribe",
                "hub.verify_token": CONFIG["verify_token"],
                "hub.challenge": "1158201444",
            },
            body=b"",
        )

        await adapter.verify_webhook(request)
        event = adapter.parse_webhook(request)

        assert event.handshake == "1158201444"
        assert event.envelope_type == "address_check"
        assert event.answers_inline is False

    @pytest.mark.parametrize(
        "query",
        [
            {"hub.mode": "subscribe", "hub.verify_token": "wrong"},
            {"hub.mode": "unsubscribe", "hub.verify_token": CONFIG["verify_token"]},
            {},
        ],
    )
    async def test_an_address_check_without_this_verify_token_is_refused(
        self, adapter: WhatsAppAdapter, query: dict[str, str]
    ) -> None:
        with pytest.raises(WebhookAuthenticityError):
            await adapter.verify_webhook(
                WebhookRequest(
                    method="GET",
                    headers={},
                    query={**query, "hub.challenge": "1"},
                    body=b"",
                )
            )


class TestWebhooksAreRead:
    def test_a_retried_delivery_carries_the_same_event_id(
        self, adapter: WhatsAppAdapter
    ) -> None:
        first = adapter.parse_webhook(post(text("wamid.in1", "hi")))
        again = adapter.parse_webhook(post(text("wamid.in1", "hi")))

        assert first.envelope_type == "message"
        assert first.external_event_id == again.external_event_id == "wamid.in1"
        assert first.answers_inline is False

    def test_a_status_keeps_no_receipt(self, adapter: WhatsAppAdapter) -> None:
        """Every message going out is followed by statuses; a receipt row for
        each would be written for nothing a repeat could change."""
        event = adapter.parse_webhook(
            post(
                envelope(
                    {
                        "statuses": [
                            {
                                "id": "wamid.out1",
                                "status": "delivered",
                                "timestamp": "1761700000",
                                "recipient_id": PERSON,
                            }
                        ]
                    }
                )
            )
        )
        assert event.envelope_type == "status"
        assert event.external_event_id is None

    def test_a_batch_is_identified_by_every_message_it_carries(
        self, adapter: WhatsAppAdapter
    ) -> None:
        def batch(*wamids: str) -> dict[str, Any]:
            return envelope(
                {
                    "messages": [
                        {"from": PERSON, "id": w, "type": "text", "text": {"body": w}}
                        for w in wamids
                    ]
                }
            )

        alone = adapter.parse_webhook(post(batch("wamid.in1")))
        pair = adapter.parse_webhook(post(batch("wamid.in1", "wamid.in2")))
        reordered = adapter.parse_webhook(post(batch("wamid.in2", "wamid.in1")))

        assert alone.external_event_id == "wamid.in1"
        assert pair.external_event_id != alone.external_event_id
        assert pair.external_event_id == reordered.external_event_id

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            json.dumps({"object": "page", "entry": []}).encode(),
            json.dumps({"object": "whatsapp_business_account", "entry": []}).encode(),
            json.dumps(
                {"object": "whatsapp_business_account", "entry": [{"changes": []}]}
            ).encode(),
            json.dumps(envelope({"messages": [{"type": "text"}]})).encode(),
        ],
    )
    def test_a_body_that_is_not_a_whatsapp_event_is_refused(
        self, adapter: WhatsAppAdapter, body: bytes
    ) -> None:
        with pytest.raises(WebhookPayloadError):
            adapter.parse_webhook(
                WebhookRequest(method="POST", headers={}, query={}, body=body)
            )

    async def test_a_field_this_bridge_does_not_read_is_accepted_and_ignored_loudly(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        payload = envelope({"phone_number": BUSINESS_NUMBER, "event": "VERIFIED"})
        payload["entry"][0]["changes"][0]["field"] = "account_update"

        event = adapter.parse_webhook(post(payload))
        with caplog.at_level(logging.WARNING):
            await adapter.dispatch_event(
                envelope_type=event.envelope_type, payload=event.payload
            )

        assert event.external_event_id is None
        assert "account_update" in caplog.text
        assert heard.messages == [] and graph.requests == []


# ── Inbound ───────────────────────────────────────────────────────────────────


class TestInboundMessages:
    async def test_a_text_message_reaches_the_room_side_as_written(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in1", "*urgent*: ~old~ plan"))

        (message,) = heard.messages
        assert message.channel_id == PERSON_ID
        assert message.channel_type == "lobby"
        assert message.sender_id == PERSON_ID
        assert message.sender_name == f"AdaLovelace_{PERSON_ID}"
        assert message.channel_name == "Ada Lovelace"
        assert message.content == "*urgent*: ~old~ plan"
        assert adapter.translate_inbound(message.content) == (
            "**urgent**: ~~old~~ plan"
        )
        assert message.message_ref == "wamid.in1"
        assert message.root_id is None
        # Read only once an agent picks it up (`mark_activity`): a stranger,
        # whose message reaches no agent, never sees blue ticks.
        assert graph.receipts() == []

    async def test_a_quote_reply_carries_the_quoted_message_as_its_root(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter,
            text(
                "wamid.in2",
                "A1 approve",
                context={"from": BUSINESS_NUMBER, "id": "wamid.out7"},
            ),
        )
        assert heard.messages[0].root_id == "wamid.out7"

    async def test_a_photo_is_handed_over_to_download_once_admitted(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.in3",
                    "type": "image",
                    "image": {
                        "caption": "the *receipt*",
                        "mime_type": "image/jpeg",
                        "sha256": "abc",
                        "id": "media-1",
                    },
                }
            ),
        )

        (message,) = heard.messages
        assert message.content == "the *receipt*"
        assert message.attachments == []
        (pending,) = message.pending_files
        assert pending.source == "media-1"
        assert pending.mimetype == "image/jpeg"
        assert pending.size is None
        assert pending.filename.startswith("image_media-1")
        # Nothing is fetched until the bridge admits the message.
        assert graph.requests == []

    async def test_a_file_is_downloaded_in_two_steps_with_the_token_kept_to_meta(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{API}/media-1",
            lambda r: httpx.Response(
                200,
                json={
                    "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1",
                    "mime_type": "image/jpeg",
                    "file_size": "4",
                    "id": "media-1",
                },
            ),
        )
        graph.on(
            "GET",
            "/whatsapp_business/attachments/",
            lambda r: httpx.Response(200, content=b"\xff\xd8\xff\xe0"),
        )

        attachment = await adapter.download_inbound_file(
            PendingFile(
                filename="image_media-1.jpg",
                mimetype="image/jpeg",
                size=None,
                source="media-1",
            )
        )

        assert attachment.data == b"\xff\xd8\xff\xe0"
        assert attachment.mimetype == "image/jpeg"
        assert attachment.filename == "image_media-1.jpg"
        download = next(
            r for r in graph.requests if r.url.host == "lookaside.fbsbx.com"
        )
        assert download.headers["authorization"] == f"Bearer {CONFIG['access_token']}"
        assert "appsecret_proof" not in download.url.params
        graph_calls = [r for r in graph.requests if r.url.host == "graph.facebook.com"]
        assert graph_calls
        assert all(r.url.params["appsecret_proof"] == PROOF for r in graph_calls)

    async def test_a_file_graph_says_is_oversized_is_not_downloaded(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        adapter.set_max_attachment_bytes(1000)
        graph.on(
            "GET",
            f"{API}/media-2",
            lambda r: httpx.Response(
                200,
                json={"url": "https://lookaside.fbsbx.com/x", "file_size": 5000},
            ),
        )

        with pytest.raises(FileTooLarge):
            await adapter.download_inbound_file(
                PendingFile(
                    filename="report.pdf",
                    mimetype="application/pdf",
                    size=None,
                    source="media-2",
                )
            )
        assert all(r.url.host != "lookaside.fbsbx.com" for r in graph.requests)

    async def test_a_download_that_runs_past_the_limit_is_stopped(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        adapter.set_max_attachment_bytes(3)
        graph.on(
            "GET",
            f"{API}/media-4",
            lambda r: httpx.Response(
                200, json={"url": "https://lookaside.fbsbx.com/y"}
            ),
        )
        graph.on("GET", "/y", lambda r: httpx.Response(200, content=b"12345"))

        with pytest.raises(FileTooLarge):
            await adapter.download_inbound_file(
                PendingFile(
                    filename="f.bin",
                    mimetype="application/octet-stream",
                    size=None,
                    source="media-4",
                )
            )

    async def test_the_token_is_never_sent_to_a_host_that_is_not_metas(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{API}/media-5",
            lambda r: httpx.Response(
                200, json={"url": "https://media.example.com/file.jpg"}
            ),
        )

        with pytest.raises(ValueError, match="not Meta's media host"):
            await adapter.download_inbound_file(
                PendingFile(
                    filename="f.jpg", mimetype="image/jpeg", size=None, source="media-5"
                )
            )
        assert all(r.url.host != "media.example.com" for r in graph.requests)

    async def test_a_file_whatsapp_will_not_describe_fails_the_download(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{API}/media-3",
            lambda r: graph_refusal(400, 131052, "Media download error"),
        )

        with pytest.raises(WhatsAppGraphError):
            await adapter.download_inbound_file(
                PendingFile(
                    filename="audio_media-3.ogg",
                    mimetype="audio/ogg",
                    size=None,
                    source="media-3",
                )
            )

    async def test_a_file_with_no_media_id_is_disclosed(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.in5",
                    "type": "document",
                    "document": {"filename": "notes.txt", "mime_type": "text/plain"},
                }
            ),
        )

        (message,) = heard.messages
        assert message.pending_files == []
        (failure,) = message.attachment_failures
        assert failure.filename == "notes.txt"

    async def test_a_location_is_described_rather_than_dropped(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.in6",
                    "type": "location",
                    "location": {
                        "latitude": 51.5,
                        "longitude": -0.12,
                        "name": "Office",
                    },
                }
            ),
        )
        content = heard.messages[0].content
        assert "Office" in content
        assert content.endswith("https://maps.google.com/?q=51.5,-0.12")

    async def test_an_unsupported_message_is_disclosed(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.in7",
                    "type": "unsupported",
                    "errors": [{"code": 131051, "title": "Message type unknown"}],
                }
            ),
        )
        assert "does not deliver to businesses" in heard.messages[0].content

    async def test_a_bang_command_is_a_command(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in8", "!invite-agent reviewer"))

        assert heard.messages == []
        (command,) = heard.commands
        assert (command.command, command.args) == ("invite-agent", "reviewer")
        assert command.channel_id == PERSON_ID
        assert command.channel_type == "lobby"
        assert command.message_ref == "wamid.in8"
        assert graph.receipts() == []

    async def test_opening_the_chat_is_answered_as_start(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(
            adapter,
            inbound({"id": "wamid.welcome", "type": "request_welcome"}),
        )

        assert heard.messages == []
        (command,) = heard.commands
        assert (command.command, command.args) == ("start", "")
        assert command.channel_id == PERSON_ID
        assert command.channel_type == "lobby"
        assert command.sender_id == PERSON_ID
        assert command.sender_name == f"AdaLovelace_{PERSON_ID}"
        # Not a message the person sees, so the hello quotes nothing.
        assert command.message_ref is None
        assert command.root_id is None
        assert graph.receipts() == []

    async def test_a_person_with_a_username_is_addressed_by_their_scoped_id(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        payload = envelope(
            {
                "contacts": [
                    {
                        "user_id": "US.13491208655302741918",
                        "profile": {"username": "@ada"},
                    }
                ],
                "messages": [
                    {
                        "from_user_id": "US.13491208655302741918",
                        "id": "wamid.in9",
                        "timestamp": "1761700000",
                        "type": "text",
                        "text": {"body": "hello"},
                    }
                ],
            }
        )

        await deliver(adapter, payload)
        await adapter.send_message("US.13491208655302741918", "helper", "hi")

        assert heard.messages[0].channel_id == "US.13491208655302741918"
        assert heard.messages[0].channel_name == "ada"
        assert heard.messages[0].sender_name == "ada_US.13491208655302741918"
        (sent,) = graph.sends()
        assert sent["recipient"] == "US.13491208655302741918"
        assert "to" not in sent

    async def test_a_chat_is_keyed_by_the_scoped_id_even_with_a_phone_number(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(adapter, text("wamid.in10", "hello"))

        (message,) = heard.messages
        assert message.channel_id == PERSON_ID
        assert message.sender_id == PERSON_ID
        assert PERSON not in message.sender_name

    async def test_a_reply_goes_to_the_number_the_persons_message_carried(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in10", "hello"))
        await adapter.send_message(PERSON_ID, "helper", "hi")

        (sent,) = graph.sends()
        assert sent["to"] == PERSON
        assert "recipient" not in sent

    async def test_a_number_that_moved_to_a_new_account_is_no_longer_replied_to(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        newcomer = "US.99999999999999999999"
        await deliver(adapter, text("wamid.in10", "hello"))
        await deliver(
            adapter,
            inbound(
                {"id": "wamid.in11", "type": "text", "text": {"body": "hi"}},
                user_id=newcomer,
            ),
        )
        await adapter.send_message(PERSON_ID, "helper", "to Ada")
        await adapter.send_message(newcomer, "helper", "to the newcomer")

        to_ada, to_newcomer = graph.sends()
        assert to_ada["recipient"] == PERSON_ID
        assert "to" not in to_ada
        assert to_newcomer["to"] == PERSON

    async def test_a_user_id_where_the_number_goes_is_not_taken_for_one(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in10", "hello", sender=PERSON_ID))
        await adapter.send_message(PERSON_ID, "helper", "hi")

        (sent,) = graph.sends()
        assert sent["recipient"] == PERSON_ID
        assert "to" not in sent

    async def test_a_chat_an_earlier_release_named_by_number_is_refused(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        with pytest.raises(WhatsAppRefused) as refused:
            await adapter.send_message(PERSON, "helper", "hi")

        assert refused.value.reason == LEGACY_CHAT
        assert not refused.value.channel_reachable
        assert WhatsAppAdapter.classify_error(refused.value) == "forbidden"
        assert WhatsAppAdapter.classify_refusal(refused.value) == "bounded"
        with pytest.raises(PrivateNoticeRefused):
            await adapter.notify_privately(
                channel_id=PERSON,
                channel_name=None,
                user_id=PERSON,
                content="hi",
                thread_root_id=None,
            )
        assert graph.sends() == []

    async def test_a_message_without_a_scoped_id_is_not_relayed(
        self, adapter: WhatsAppAdapter, heard: Heard, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = envelope(
            {
                "contacts": [{"wa_id": PERSON, "profile": {"name": "Ada"}}],
                "messages": [
                    {
                        "from": PERSON,
                        "id": "wamid.in11",
                        "timestamp": "1761700000",
                        "type": "text",
                        "text": {"body": "hello"},
                    }
                ],
            }
        )

        with caplog.at_level(logging.ERROR):
            await deliver(adapter, payload)

        assert heard.messages == []
        assert "no business-scoped user id" in caplog.text

    async def test_a_number_change_is_logged_without_the_numbers_and_relays_nothing(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        payload = envelope(
            {
                "messages": [
                    {
                        "from": PERSON,
                        "id": "wamid.in12",
                        "timestamp": "1761700000",
                        "type": "system",
                        "system": {
                            "body": f"User Ada changed from {PERSON} to 16505559999",
                            "wa_id": "16505559999",
                            "type": "user_changed_number",
                            "user_id": "US.99999999999999999999",
                            "previous_user_id": PERSON_ID,
                        },
                    }
                ],
            }
        )

        with caplog.at_level(logging.WARNING):
            await deliver(adapter, payload)

        assert heard.messages == [] and heard.commands == []
        assert graph.sends() == []
        assert "user_changed_number" in caplog.text
        assert PERSON_ID in caplog.text
        assert PERSON not in caplog.text and "16505559999" not in caplog.text

    async def test_a_status_callback_dispatches_nothing(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(
            adapter,
            envelope(
                {
                    "statuses": [
                        {
                            "id": "wamid.out1",
                            "status": "read",
                            "timestamp": "1761700000",
                            "recipient_id": PERSON,
                        }
                    ]
                }
            ),
        )
        assert heard.messages == [] and heard.commands == []
        assert graph.requests == []

    async def test_a_send_failed_later_is_told_to_the_room(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def told(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(told)
        await deliver(adapter, failed_status("wamid.out2", 131047))

        assert refused == [
            InboundPostRefused(
                channel_id=PERSON_ID, message_ref="wamid.out2", reason=WINDOW_CLOSED
            )
        ]
        assert heard.messages == []

    async def test_a_failure_meta_would_retry_at_send_is_final_in_a_status(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def told(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(told)
        await deliver(
            adapter, failed_status("wamid.out2", 131000, "Something went wrong")
        )

        (event,) = refused
        assert event.reason == (
            "WhatsApp couldn't deliver it (Something went wrong, code 131000)."
        )

    async def test_a_failed_reaction_is_logged_not_looked_for_in_a_room(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def told(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(told)
        await adapter.mark_activity(
            PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=True
        )
        (reaction,) = graph.sends()
        with caplog.at_level(logging.ERROR):
            await deliver(adapter, failed_status("wamid.out1", 131047))

        assert reaction["type"] == "reaction"
        assert refused == []
        assert "wamid.out1" in caplog.text and "no room message" in caplog.text

    async def test_a_status_naming_only_a_number_this_process_never_heard_is_told(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def told(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(told)
        payload = failed_status("wamid.out2", 131026)
        status = payload["entry"][0]["changes"][0]["value"]["statuses"][0]
        del status["recipient_user_id"]
        await deliver(adapter, payload)

        (event,) = refused
        assert event.channel_id is None
        assert event.message_ref == "wamid.out2"
        assert "couldn't deliver it" in event.reason

    async def test_a_status_naming_only_a_known_number_is_told_to_the_room(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def told(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(told)
        await deliver(adapter, text("wamid.in1", "hello"))
        payload = failed_status("wamid.out2", 131047)
        del payload["entry"][0]["changes"][0]["value"]["statuses"][0][
            "recipient_user_id"
        ]
        await deliver(adapter, payload)

        assert refused == [
            InboundPostRefused(
                channel_id=PERSON_ID, message_ref="wamid.out2", reason=WINDOW_CLOSED
            )
        ]

    async def test_a_message_in_the_same_body_is_not_held_behind_a_failure(
        self, adapter: WhatsAppAdapter
    ) -> None:
        order: list[str] = []

        async def told(event: InboundPostRefused) -> None:
            order.append(f"refused {event.message_ref}")

        async def message(message: InboundMessage) -> None:
            order.append(f"message {message.message_ref}")

        async def ignore(_: Any) -> None:
            return None

        await adapter.start(message, ignore, ignore, ignore, ignore)
        adapter.set_post_refused_handler(told)
        payload = text("wamid.in9", "still there?")
        value = payload["entry"][0]["changes"][0]["value"]
        value["statuses"] = failed_status("wamid.out2", 131047)["entry"][0]["changes"][
            0
        ]["value"]["statuses"]
        await deliver(adapter, payload)

        assert order == ["message wamid.in9", "refused wamid.out2"]

    async def test_the_business_numbers_own_message_is_ignored(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter, text("wamid.echo", "our own words", sender=BUSINESS_NUMBER)
        )
        assert heard.messages == []

    async def test_a_group_message_is_its_groups_not_the_senders_chat(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(adapter, text("wamid.g1", "hi all", group_id=GROUP_ID))
        (message,) = heard.messages
        assert message.channel_id == GROUP_ID
        assert message.channel_type == "channel_private"
        assert message.sender_id == PERSON_ID
        assert message.channel_name is None

    async def test_a_command_in_a_group_is_the_groups(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(adapter, text("wamid.g2", "!help", group_id=GROUP_ID))
        (command,) = heard.commands
        assert (command.channel_id, command.channel_type) == (
            GROUP_ID,
            "channel_private",
        )

    async def test_a_reaction_is_counted_not_relayed_as_a_message(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        reactions: list[InboundReaction] = []

        async def count(reaction: InboundReaction) -> None:
            reactions.append(reaction)

        adapter.set_reaction_handler(count)
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.r1",
                    "type": "reaction",
                    "reaction": {"message_id": "wamid.out1", "emoji": "👍"},
                }
            ),
        )
        # Taken off: WhatsApp does not say which reaction it was.
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.r2",
                    "type": "reaction",
                    "reaction": {"message_id": "wamid.out1", "emoji": ""},
                }
            ),
        )

        assert heard.messages == []
        assert reactions == [
            InboundReaction(
                channel_id=PERSON_ID,
                message_ref="wamid.out1",
                sender_id=PERSON_ID,
                reaction="👍",
                custom=False,
                added=True,
            )
        ]

    async def test_an_edit_and_a_deletion_follow_into_the_room(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        edited: list[InboundMessageEdited] = []
        deleted: list[InboundMessageDeleted] = []

        async def on_edited(event: InboundMessageEdited) -> None:
            edited.append(event)

        async def on_deleted(event: InboundMessageDeleted) -> None:
            deleted.append(event)

        async def ignore(_: Any) -> None:
            return None

        adapter.set_takeback_handlers(
            on_message_deleted=on_deleted,
            on_message_edited=on_edited,
            on_channel_removed=ignore,
        )
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.e1",
                    "type": "edit",
                    "edit": {
                        "original_message_id": "wamid.in1",
                        "message": {"type": "text", "text": {"body": "*fixed* typo"}},
                    },
                }
            ),
        )
        await deliver(
            adapter,
            inbound(
                {
                    "id": "wamid.d1",
                    "type": "revoke",
                    "revoke": {"original_message_id": "wamid.in2"},
                }
            ),
        )

        assert heard.messages == []
        assert edited == [
            InboundMessageEdited(
                channel_id=PERSON_ID, message_ref="wamid.in1", content="*fixed* typo"
            )
        ]
        assert deleted == [
            InboundMessageDeleted(channel_id=PERSON_ID, message_ref="wamid.in2")
        ]

    @pytest.mark.parametrize(
        "edit",
        [
            {"original_message_id": "wamid.in1"},
            {"original_message_id": "wamid.in1", "message": None},
            {"original_message_id": "wamid.in1", "message": {}},
        ],
        ids=["no content", "null content", "empty content"],
    )
    async def test_an_edit_without_its_new_content_leaves_the_message_alone(
        self, adapter: WhatsAppAdapter, edit: dict[str, Any]
    ) -> None:
        edited: list[InboundMessageEdited] = []

        async def on_edited(event: InboundMessageEdited) -> None:
            edited.append(event)

        async def ignore(_: Any) -> None:
            return None

        adapter.set_takeback_handlers(
            on_message_deleted=ignore,
            on_message_edited=on_edited,
            on_channel_removed=ignore,
        )
        await deliver(
            adapter, inbound({"id": "wamid.e2", "type": "edit", "edit": edit})
        )

        assert edited == []

    async def test_a_quote_of_the_business_numbers_message_is_a_reply_to_the_app(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        await deliver(
            adapter,
            text(
                "wamid.in11",
                "and the other one?",
                context={"from": BUSINESS_NUMBER, "id": "wamid.out3"},
            ),
        )
        await deliver(
            adapter,
            text(
                "wamid.in12",
                "this, again",
                context={"from": PERSON, "id": "wamid.in11"},
            ),
        )

        assert [m.replies_to_app for m in heard.messages] == [True, False]

    @pytest.mark.parametrize("body", ["!!! urgent", "! look at this", "!1st"])
    async def test_a_bang_that_starts_no_command_name_is_a_message(
        self, adapter: WhatsAppAdapter, heard: Heard, body: str
    ) -> None:
        await deliver(adapter, text("wamid.in13", body))

        assert heard.commands == []
        assert [m.content for m in heard.messages] == [body]

    async def test_another_numbers_event_is_ignored(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        payload = text("wamid.in10", "hi")
        payload["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = (
            "999"
        )
        await deliver(adapter, payload)
        assert heard.messages == []


# ── Outbound ──────────────────────────────────────────────────────────────────


class TestOutboundMessages:
    async def test_a_reply_posts_under_the_agents_name_and_returns_the_wamid(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        ref = await adapter.send_message(
            PERSON_ID, "helper", adapter.translate_outbound("Done: **3** files")
        )

        assert ref == "wamid.out1"
        (request,) = graph.requests
        assert request.url.path == f"{API}/{PHONE_NUMBER_ID}/messages"
        assert request.headers["authorization"] == f"Bearer {CONFIG['access_token']}"
        assert json.loads(request.content) == {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": PERSON_ID,
            "type": "text",
            "text": {
                "body": f"{HELPER}: Done: *3* files",
                "preview_url": False,
            },
        }

    async def test_a_threaded_reply_quotes_the_message_it_answers(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_message(PERSON_ID, "helper", "yes", "wamid.in1")
        assert graph.sends()[0]["context"] == {"message_id": "wamid.in1"}

    async def test_a_thread_that_is_not_a_whatsapp_message_is_not_quoted(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_message(PERSON_ID, "helper", "yes", "turn:t-1")
        assert "context" not in graph.sends()[0]

    async def test_a_long_reply_is_split_and_the_first_part_is_its_ref(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        paragraph = "word " * 500
        body = "\n\n".join([paragraph.strip()] * 4)

        ref = await adapter.send_message(PERSON_ID, "helper", body, "wamid.in1")

        sent = graph.sends()
        assert ref == "wamid.out1"
        assert len(sent) > 1
        assert all(len(s["text"]["body"]) <= 4096 for s in sent)
        assert sent[0]["context"] == {"message_id": "wamid.in1"}
        assert all("context" not in s for s in sent[1:])
        assert all(s["text"]["body"].endswith("word") for s in sent)

    async def test_a_reply_cut_short_says_so_and_is_not_sent_again(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        calls = 0

        def second_part_refused(r: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 2:
                return graph_refusal(400, 131026, "Message undeliverable")
            return httpx.Response(200, json={"messages": [{"id": f"wamid.out{calls}"}]})

        graph.on("POST", f"{API}/{PHONE_NUMBER_ID}/messages", second_part_refused)
        body = "\n\n".join([("word " * 500).strip()] * 4)

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_message(PERSON_ID, "helper", body)

        assert caught.value.first_ref == "wamid.out1"
        assert caught.value.delivered == 1
        assert "Only 1 of" in json.loads(graph.requests[-1].content)["text"]["body"]

    async def test_outside_the_24_hour_window_the_send_is_refused_saying_why(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 131047, "(#131047) Re-engagement message"),
        )

        with pytest.raises(WhatsAppRefused) as caught:
            await adapter.send_message(PERSON_ID, "helper", "late reply")

        assert caught.value.reason == WINDOW_CLOSED
        assert caught.value.channel_reachable is False
        assert "24 hours" in WINDOW_CLOSED and "template" in WINDOW_CLOSED
        assert len(graph.sends()) == 1

    async def test_a_refusal_of_the_message_alone_leaves_the_chat_open(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 131009, "Parameter value is not valid"),
        )
        with pytest.raises(WhatsAppRefused) as caught:
            await adapter.send_message(PERSON_ID, "helper", "hi")
        assert caught.value.channel_reachable is True
        assert caught.value.reason == (
            "WhatsApp refused it: Parameter value is not valid (code 131009): "
            "Parameter value is not valid."
        )

    async def test_an_edit_or_a_delete_is_refused_loudly(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        with pytest.raises(NotImplementedError):
            await adapter.update_message(PERSON_ID, "wamid.out1", "changed")
        with pytest.raises(NotImplementedError):
            await adapter.delete_message(PERSON_ID, "wamid.out1")
        assert graph.requests == []

    async def test_a_settled_card_gets_one_reply_quoting_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        row = ApprovalRequest(
            agent_id="agent",
            session_id="session",
            request_id="req-1",
            turn_id="turn-1",
            kind="approval",
            title="Write the file?",
            detail=None,
            options=[
                {"id": "allow", "label": "Allow", "decision": "accept"},
                {"id": "deny", "label": "Deny", "decision": "decline"},
            ],
            questions=[],
            state="answered",
            answer="allow",
            answers=None,
            expires_at=None,
        )
        card = RequestCard(
            approval_request(
                row, DecidedBy(actor_id="Ada", surface="console", command_id="c-1")
            ),
            RequestReference(token="tok", handle="A1"),
        )

        ref = await adapter.post_request_outcome(
            PERSON_ID, "helper", card, "wamid.card1", None
        )

        (sent,) = graph.sends()
        assert ref == "wamid.out1"
        assert sent["context"] == {"message_id": "wamid.card1"}
        assert sent["text"]["body"].startswith(f"{HELPER}: Approved by Ada")
        assert "Allow" in sent["text"]["body"]

    @pytest.mark.parametrize(
        ("answered_by", "named"),
        [
            (PERSON_ID, "you ·"),
            (
                "US.99999999999999999999",
                "@\u200bswitch-wa-other:localhost from WhatsApp",
            ),
        ],
    )
    async def test_the_reply_names_the_person_whose_chat_it_is_you(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, answered_by: str, named: str
    ) -> None:
        row = ApprovalRequest(
            agent_id="agent",
            session_id="session",
            request_id="req-1",
            turn_id="turn-1",
            kind="approval",
            title="Write the file?",
            detail=None,
            options=[{"id": "allow", "label": "Allow", "decision": "accept"}],
            questions=[],
            state="answered",
            answer="allow",
            answers=None,
            expires_at=None,
        )
        card = RequestCard(
            approval_request(
                row,
                DecidedBy(
                    actor_id="@switch-wa-other:localhost",
                    surface="whatsapp",
                    command_id="c-1",
                ),
            ),
            RequestReference(token="tok", handle="A1"),
            responder_external_id=answered_by,
        )

        await adapter.post_request_outcome(
            PERSON_ID, "helper", card, "wamid.card1", None
        )

        (sent,) = graph.sends()
        assert sent["text"]["body"].startswith(f"{HELPER}: Approved by {named}")


class TestOutboundFiles:
    def _upload_answers(self, graph: FakeGraph) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "uploaded-1"}),
        )

    async def test_a_photo_is_uploaded_then_sent_with_its_caption(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        self._upload_answers(graph)

        ref = await adapter.send_attachment(
            PERSON_ID, "helper", "chart.png", "image/png", b"\x89PNG", "the **chart**"
        )

        upload, send = graph.requests
        assert upload.url.path == f"{API}/{PHONE_NUMBER_ID}/media"
        assert upload.url.params["appsecret_proof"] == PROOF
        assert send.url.params["appsecret_proof"] == PROOF
        assert b'name="messaging_product"' in upload.content
        assert b'filename="chart.png"' in upload.content
        assert b"\x89PNG" in upload.content
        assert json.loads(send.content)["image"] == {
            "id": "uploaded-1",
            "caption": f"{HELPER}: the *chart*",
        }
        assert ref == "wamid.out1"

    async def test_a_document_keeps_its_filename(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        self._upload_answers(graph)
        await adapter.send_attachment(
            PERSON_ID, "helper", "notes.txt", "text/plain", b"hello", None
        )
        assert graph.sends()[0]["document"] == {
            "id": "uploaded-1",
            "caption": HELPER,
            "filename": "notes.txt",
        }

    async def test_audio_takes_its_caption_as_a_message_before_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        self._upload_answers(graph)
        ref = await adapter.send_attachment(
            PERSON_ID, "helper", "memo.mp3", "audio/mpeg", b"ID3", "listen"
        )
        caption, audio = graph.sends()
        assert caption["text"]["body"] == f"{HELPER}: listen"
        assert audio["audio"] == {"id": "uploaded-1"}
        assert ref == "wamid.out1"

    async def test_an_oversized_file_is_refused_visibly_in_the_chat(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        ref = await adapter.send_attachment(
            PERSON_ID,
            "helper",
            "demo.mp4",
            "video/mp4",
            b"\x00" * (MAX_VIDEO_BYTES + 1),
            None,
        )

        assert all(not r.url.path.endswith("/media") for r in graph.requests)
        (notice,) = graph.sends()
        body = notice["text"]["body"]
        assert "demo.mp4" in body
        assert "16.0 MB is over WhatsApp's 16.0 MB limit for video files" in body
        assert ref == "wamid.out1"

    async def test_a_file_whatsapp_refuses_is_named_in_the_chat(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: graph_refusal(400, 131053, "Media upload error"),
        )
        await adapter.send_attachment(
            PERSON_ID, "helper", "clip.mp4", "video/mp4", b"\x00", None
        )
        (notice,) = graph.sends()
        assert "clip.mp4" in notice["text"]["body"]
        assert "Media upload error" in notice["text"]["body"]


MESSAGES = f"{API}/{PHONE_NUMBER_ID}/messages"
LONG_REPLY = "\n\n".join([("word " * 500).strip()] * 4)


#: In `answers`: Meta accepts the message, as `wamid.ok1`, `wamid.ok2`, ….
OK = "ok"


def answers(*replies: Handler | str) -> Handler:
    """Answer each request with the next of `replies`, the last for the rest."""
    calls = 0
    accepted = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal calls, accepted
        calls += 1
        reply = replies[min(calls, len(replies)) - 1]
        if isinstance(reply, str):
            accepted += 1
            return httpx.Response(
                200, json={"messages": [{"id": f"wamid.{reply}{accepted}"}]}
            )
        return reply(request)

    return answer


def refusing(status: int, code: int, message: str = "refused") -> Handler:
    return lambda r: graph_refusal(status, code, message)


def pending_card() -> RequestCard:
    row = ApprovalRequest(
        agent_id="agent",
        session_id="session",
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Write the file?",
        detail=None,
        options=[{"id": "allow", "label": "Allow", "decision": "accept"}],
        questions=[],
        state="open",
        answer=None,
        answers=None,
        expires_at=None,
    )
    return RequestCard(
        approval_request(row, None), RequestReference(token="tok", handle="A1")
    )


class TestFailuresAreNeverSilent:
    """Every way a send can fail ends in a retry, a deferral, or a refusal the
    bridge tells the room about: none is only a log line."""

    @pytest.mark.parametrize(
        ("status", "code", "chat_shut"),
        [
            (400, 131047, True),
            (400, 131026, True),
            (400, 130403, True),
            (400, 131042, True),
            (400, 131030, True),
            (400, 131048, True),
            (400, 131049, True),
            (400, 131064, True),
            (400, 368, True),
            (400, 131031, True),
            (400, 130497, True),
            (400, 131045, True),
            (401, 190, True),
            (403, 10, True),
            (400, 200, True),
            (400, 131053, False),
            (400, 131051, False),
            (400, 100, False),
            (400, 131009, False),
            (400, 135000, False),
        ],
    )
    async def test_a_refusal_is_raised_for_the_room_and_never_retried(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        waits: list[float],
        status: int,
        code: int,
        chat_shut: bool,
    ) -> None:
        graph.on("POST", MESSAGES, refusing(status, code))

        with pytest.raises(WhatsAppRefused) as caught:
            await adapter.send_message(PERSON_ID, "helper", "hi")

        assert caught.value.channel_reachable is not chat_shut
        assert caught.value.code == code
        assert caught.value.reason.endswith(".")
        assert len(graph.sends()) == 1
        assert waits == []

    async def test_a_rejected_token_says_what_to_do(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(401, 190, "Session has expired"))
        with pytest.raises(WhatsAppRefused) as caught:
            await adapter.send_message(PERSON_ID, "helper", "hi")
        assert "access token" in caught.value.reason
        assert "connection's settings in Switch" in caught.value.reason

    @pytest.mark.parametrize(
        ("answer", "kind"),
        [
            (refusing(400, 130429, "Rate limit hit"), "wait"),
            (refusing(400, 131056, "Pair rate limit hit"), "wait"),
            (refusing(429, 9999, "Slow down"), "wait"),
            (refusing(500, 131000, "Something went wrong"), "outage"),
            (refusing(503, 131016, "Service unavailable"), "outage"),
            (refusing(400, 133004, "Server temporarily unavailable"), "outage"),
            (refusing(400, 131057, "Account in maintenance mode"), "outage"),
            (refusing(400, 2494100, "Account in maintenance mode"), "outage"),
            (lambda r: httpx.Response(502), "outage"),
        ],
    )
    async def test_a_throttle_or_an_outage_is_waited_out_then_handed_back(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        waits: list[float],
        answer: Handler,
        kind: str,
    ) -> None:
        graph.on("POST", MESSAGES, answer)

        with pytest.raises(WhatsAppStillBusy) as caught:
            await adapter.send_message(PERSON_ID, "helper", "hi")

        assert caught.value.kind == kind
        assert caught.value.retry_after == 30.0
        assert waits == [1.0, 2.0, 4.0, 8.0, 15.0]
        assert sum(waits) <= 30.0
        assert len(graph.sends()) == 6

    @pytest.mark.parametrize("code", [80007, 4, 17, 341])
    async def test_an_account_rate_limit_is_handed_back_at_once(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float], code: int
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, code, "Rate limit hit"))

        with pytest.raises(WhatsAppStillBusy) as caught:
            await adapter.send_message(PERSON_ID, "helper", "hi")

        assert caught.value.kind == "defer"
        assert caught.value.retry_after == 60.0
        assert waits == []
        assert len(graph.sends()) == 1

    async def test_a_throttle_that_passes_is_sent_in_place(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        throttled = refusing(400, 130429, "Rate limit hit")
        graph.on("POST", MESSAGES, answers(throttled, throttled, OK))

        ref = await adapter.send_message(PERSON_ID, "helper", "hi")

        assert ref == "wamid.ok1"
        assert waits == [1.0, 2.0]
        assert len(graph.sends()) == 3

    async def test_a_request_that_never_reached_meta_is_sent_again(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        graph.on("POST", MESSAGES, answers(unreachable, OK))

        assert await adapter.send_message(PERSON_ID, "helper", "hi") == "wamid.ok1"
        assert waits == [1.0]

    async def test_a_lost_answer_is_never_sent_again(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        """The message may be in the chat: sending it again could show it
        twice, so the error goes up as it is."""

        def no_answer(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("no answer", request=request)

        graph.on("POST", MESSAGES, no_answer)

        with pytest.raises(httpx.ReadTimeout):
            await adapter.send_message(PERSON_ID, "helper", "hi")
        assert len(graph.sends()) == 1
        assert waits == []

    async def test_a_later_part_is_waited_for_and_never_handed_back(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        throttled = refusing(400, 130429, "Rate limit hit")
        graph.on("POST", MESSAGES, answers(OK, *[throttled] * 6, OK))

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_message(PERSON_ID, "helper", LONG_REPLY)

        assert caught.value.first_ref == "wamid.ok1"
        assert caught.value.delivered == 1
        assert waits == [1.0, 2.0, 4.0, 8.0, 15.0]
        note = graph.sends()[-1]["text"]["body"]
        assert note.startswith(f"⚠️ Only 1 of {caught.value.total} parts")

    async def test_every_later_part_is_kept_for_the_bridge_once(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        ref = await adapter.send_message(PERSON_ID, "helper", LONG_REPLY)

        total = len(graph.sends())
        assert ref == "wamid.out1"
        assert adapter.take_further_refs(ref) == [
            f"wamid.out{n}" for n in range(2, total + 1)
        ]
        assert adapter.take_further_refs(ref) == []

    async def test_a_file_outside_the_window_is_refused_like_a_reply(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on("POST", MESSAGES, refusing(400, 131047))

        with pytest.raises(WhatsAppRefused) as caught:
            await adapter.send_attachment(
                PERSON_ID, "helper", "notes.txt", "text/plain", b"hi", "here"
            )

        assert caught.value.reason == WINDOW_CLOSED
        assert len(graph.sends()) == 1

    async def test_a_throttled_upload_is_handed_back_with_nothing_sent(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            refusing(400, 130429, "Rate limit hit"),
        )

        with pytest.raises(WhatsAppStillBusy):
            await adapter.send_attachment(
                PERSON_ID, "helper", "notes.txt", "text/plain", b"hi", "here"
            )

        assert graph.sends() == []
        assert len(waits) == 5

    async def test_a_file_failing_after_its_own_caption_is_partly_sent(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on("POST", MESSAGES, answers(OK, refusing(400, 131047)))

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_attachment(
                PERSON_ID, "helper", "memo.mp3", "audio/mpeg", b"ID3", "listen"
            )

        assert (caught.value.first_ref, caught.value.delivered, caught.value.total) == (
            "wamid.ok1",
            1,
            2,
        )

    async def test_a_file_after_its_own_caption_is_a_later_part_of_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )

        ref = await adapter.send_attachment(
            PERSON_ID, "helper", "memo.mp3", "audio/mpeg", b"ID3", "listen"
        )

        assert ref == "wamid.out1"
        assert adapter.take_further_refs("wamid.out1") == ["wamid.out2"]

    async def test_a_file_failing_after_a_long_caption_counts_its_parts(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on("POST", MESSAGES, answers(OK, OK, OK, OK, refusing(400, 131047)))

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_attachment(
                PERSON_ID, "helper", "notes.txt", "text/plain", b"hi", LONG_REPLY
            )

        captions = len(graph.sends()) - 1
        assert captions > 1
        assert (caught.value.delivered, caught.value.total) == (
            captions,
            captions + 1,
        )

    async def test_a_file_refused_after_its_own_caption_is_noted_under_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on(
            "POST",
            MESSAGES,
            answers(OK, refusing(400, 131053, "Media upload error"), OK),
        )

        ref = await adapter.send_attachment(
            PERSON_ID, "helper", "memo.mp3", "audio/mpeg", b"ID3", "listen", "wamid.q"
        )

        caption, refused, note = graph.sends()
        assert caption["context"] == {"message_id": "wamid.q"}
        assert "audio" in refused
        assert "context" not in note
        assert "memo.mp3" in note["text"]["body"]
        assert "listen" not in note["text"]["body"]
        assert ref == "wamid.ok1"
        assert adapter.take_further_refs(ref) == ["wamid.ok2"]

    async def test_a_file_whose_note_fails_after_its_own_caption_is_partly_sent(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on(
            "POST",
            MESSAGES,
            answers(
                OK, refusing(400, 131053, "Media upload error"), refusing(400, 131047)
            ),
        )

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_attachment(
                PERSON_ID, "helper", "memo.mp3", "audio/mpeg", b"ID3", "listen"
            )

        assert (caught.value.first_ref, caught.value.delivered, caught.value.total) == (
            "wamid.ok1",
            1,
            2,
        )

    async def test_a_file_after_a_caption_cut_short_still_goes_and_says_so(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/media",
            lambda r: httpx.Response(200, json={"id": "up-1"}),
        )
        graph.on("POST", MESSAGES, answers(OK, refusing(400, 131026), OK))

        with pytest.raises(MessagePartlySent) as caught:
            await adapter.send_attachment(
                PERSON_ID, "helper", "notes.txt", "text/plain", b"hi", LONG_REPLY
            )

        cut = caught.value
        sends = graph.sends()
        assert sends[-1]["type"] == "document"
        assert f"Only 1 of {cut.total - 1} parts" in sends[-2]["text"]["body"]
        assert (cut.first_ref, cut.delivered) == ("wamid.ok1", 2)
        assert adapter.take_further_refs("wamid.ok1")[-1] == "wamid.ok3"

    async def test_a_refused_card_fails_and_a_throttled_one_waits(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131047))
        with pytest.raises(RichContentFailed) as refused:
            await adapter.post_rich(PERSON_ID, "helper", pending_card())
        assert not isinstance(refused.value, RichContentThrottled)
        assert WhatsAppAdapter.classify_refusal(refused.value) == "bounded"

        graph.on("POST", MESSAGES, refusing(400, 130429, "Rate limit hit"))
        with pytest.raises(RichContentThrottled) as throttled:
            await adapter.post_rich(PERSON_ID, "helper", pending_card())
        assert throttled.value.retry_after == 30.0
        assert WhatsAppAdapter.classify_refusal(throttled.value) == "transient"

        graph.on(
            "POST", MESSAGES, refusing(400, 131009, "Parameter value is not valid")
        )
        with pytest.raises(RichContentFailed) as malformed:
            await adapter.post_rich(PERSON_ID, "helper", pending_card())
        assert WhatsAppAdapter.classify_refusal(malformed.value) == "permanent"

    async def test_a_card_whose_answer_never_came_is_not_failed(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        """Failing it would post the card again, asking the question twice."""

        def no_answer(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("no answer", request=request)

        graph.on("POST", MESSAGES, no_answer)
        with pytest.raises(httpx.ReadTimeout):
            await adapter.post_rich(PERSON_ID, "helper", pending_card())


class TestWorkingState:
    async def test_working_reacts_and_shows_typing_on_the_asking_message(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.mark_activity(
            PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=True
        )
        (reaction,) = graph.sends()
        assert reaction["type"] == "reaction"
        assert reaction["reaction"] == {"message_id": "wamid.in1", "emoji": "👀"}
        assert graph.receipts()[0]["typing_indicator"] == {"type": "text"}

    async def test_done_takes_the_reaction_off(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.mark_activity(
            PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=False
        )
        (reaction,) = graph.sends()
        assert reaction["reaction"] == {"message_id": "wamid.in1", "emoji": ""}
        assert graph.receipts() == []

    async def test_a_reaction_outside_the_window_is_refused_for_good(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 131047, "Re-engagement message"),
        )
        with pytest.raises(ActivityMarkRefused):
            await adapter.mark_activity(
                PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=True
            )

    async def test_a_reaction_whatsapp_refuses_is_refused_for_good(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 131009, "Parameter value is not valid"),
        )
        with pytest.raises(ActivityMarkRefused):
            await adapter.mark_activity(
                PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=True
            )

    async def test_a_throttled_reaction_is_left_to_retry(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 130429, "Rate limit hit"),
        )
        with pytest.raises(WhatsAppGraphError):
            await adapter.mark_activity(
                PERSON_ID, "wamid.in1", agent_name="helper", mark="working", on=True
            )

    async def test_a_turn_reference_is_never_reacted_to(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        with pytest.raises(ActivityMarkRefused):
            await adapter.mark_activity(
                PERSON_ID, "turn:t-1", agent_name="helper", mark="working", on=True
            )
        assert graph.requests == []

    async def test_a_turn_is_not_posted_as_a_message(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        turn = TurnUpsert(
            type="turn.upsert", turn_id="t-1", status="running", command_id=None
        )
        with pytest.raises(ValueError, match="draws no message"):
            await adapter.post_rich(PERSON_ID, "helper", TurnActivity([], turn))
        with pytest.raises(NotImplementedError):
            await adapter.update_rich(
                PERSON_ID, "helper", "wamid.out1", TurnActivity([], turn), None
            )

        assert graph.requests == []

    async def test_a_problem_somebody_has_to_act_on_is_posted(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        turn = TurnUpsert(
            type="turn.upsert", turn_id="t-2", status="error", command_id=None
        )
        ref = await adapter.post_rich(
            PERSON_ID,
            "helper",
            TurnActivity(
                [], turn, status_only=True, error_summary="Agent went offline"
            ),
        )
        assert ref == "wamid.out1"
        body = graph.sends()[0]["text"]["body"]
        assert body.startswith(HELPER)
        assert "Agent went offline" in body

    async def test_an_offline_host_is_not_announced_as_working(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        turn = TurnUpsert(
            type="turn.upsert", turn_id="t-3", status="running", command_id=None
        )
        await adapter.post_rich(
            PERSON_ID,
            "helper",
            TurnActivity(
                [],
                turn,
                status_only=True,
                error_summary="The agent host is offline.",
            ),
        )
        body = graph.sends()[0]["text"]["body"]
        assert "The agent host is offline." in body
        assert "Working" not in body


class TestChannels:
    async def test_a_persons_chat_is_the_lobby(self, adapter: WhatsAppAdapter) -> None:
        assert await adapter.get_channel_type(PERSON_ID) == "lobby"
        assert await adapter.get_channel_agent_names(PERSON_ID) == []

    async def test_nobody_else_can_be_added_and_they_are_named(
        self, adapter: WhatsAppAdapter
    ) -> None:
        assert await adapter.add_users_to_channel(PERSON_ID, ["bob"], ["u-2"]) == [
            "u-2"
        ]


# ── The lobby ─────────────────────────────────────────────────────────────────


class TestEveryChatIsTheLobby:
    def test_the_hello_says_the_buddy_answers_here_and_how_to_link(
        self, adapter: WhatsAppAdapter
    ) -> None:
        adapter.set_gateway_public_url("https://switch.example/")

        hello = adapter.lobby_notice("start")

        assert "switch-buddy answers" in hello
        assert "(https://switch.example/settings/messaging-apps)" in hello
        assert "group" not in hello
        assert adapter.lobby_notice("reset") == hello

    def test_without_a_dashboard_address_the_hello_names_the_setting(
        self, adapter: WhatsAppAdapter
    ) -> None:
        assert "Settings → Messaging apps" in adapter.lobby_notice("start")

    def test_a_link_code_is_sent_to_the_business_number(self) -> None:
        told = WhatsAppAdapter.link_code_instructions("ABC123", dict(CONFIG))
        assert "`!link-account ABC123`" in told
        assert "WhatsApp Business number" in told
        assert "`!unlink-account ada`" in (
            WhatsAppAdapter.unlink_account_instructions("ada", dict(CONFIG))
        )

    async def test_a_private_notice_quotes_the_message_in_the_persons_chat(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.notify_privately(
            channel_id=PERSON_ID,
            channel_name="Ada Lovelace",
            user_id=PERSON_ID,
            content="Your message was **blocked**.",
            thread_root_id="wamid.in1",
        )

        (sent,) = graph.sends()
        assert sent["recipient"] == PERSON_ID
        assert sent["context"] == {"message_id": "wamid.in1"}
        assert sent["text"]["body"] == "Your message was *blocked*."

    async def test_a_private_notice_outside_the_window_is_refused(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(400, 131047, "(#131047) Re-engagement message"),
        )
        with pytest.raises(PrivateNoticeRefused, match="24 hours"):
            await adapter.notify_privately(
                channel_id=PERSON_ID,
                channel_name=None,
                user_id=PERSON_ID,
                content="notice",
                thread_root_id=None,
            )

    async def test_a_throttled_private_notice_is_not_called_refused(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, waits: list[float]
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/messages",
            lambda r: graph_refusal(429, 130429, "Rate limit hit"),
        )
        with pytest.raises(WhatsAppStillBusy):
            await adapter.notify_privately(
                channel_id=PERSON_ID,
                channel_name=None,
                user_id=PERSON_ID,
                content="notice",
                thread_root_id=None,
            )

    async def test_the_home_link_opens_a_chat_with_the_number_a_webhook_named(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in1", "hi"))
        graph.requests.clear()

        assert await adapter.home_deeplink() == f"https://wa.me/{BUSINESS_NUMBER}"
        assert graph.requests == []

    async def test_before_any_webhook_the_home_link_asks_graph_once(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("GET", f"{API}/{PHONE_NUMBER_ID}", phone_number_read)

        assert await adapter.home_deeplink() == "https://wa.me/15550783881"
        assert await adapter.home_deeplink() == "https://wa.me/15550783881"
        assert len(graph.requests) == 1

    async def test_no_home_link_when_graph_cannot_say_the_number(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph.on(
            "GET",
            f"{API}/{PHONE_NUMBER_ID}",
            lambda r: graph_refusal(400, 100, "Unsupported get request"),
        )
        with caplog.at_level(logging.WARNING):
            assert await adapter.home_deeplink() is None
        assert "No wa.me link" in caplog.text

    async def test_no_chat_can_be_bound_to_a_room_by_hand(
        self, adapter: WhatsAppAdapter
    ) -> None:
        refusal = adapter.channel_ids_refused()
        assert refusal is not None and "switch-buddy" in refusal
        with pytest.raises(ChannelNotBindable, match="cannot be linked"):
            await adapter.require_bindable_channel(PERSON_ID)


class TestPeopleAreNamedInReplies:
    """WhatsApp has no mentions, so an agent naming the person shows their
    name, never the handle Switch made from it."""

    async def test_a_person_who_wrote_is_named_as_their_profile_says(
        self, adapter: WhatsAppAdapter, heard: Heard, graph: FakeGraph
    ) -> None:
        await deliver(adapter, text("wamid.in1", "hi"))
        (message,) = heard.messages

        await adapter.send_message(
            PERSON_ID,
            "helper",
            adapter.translate_outbound(f"@{message.sender_name} on it"),
        )

        assert graph.sends()[-1]["text"]["body"] == f"{HELPER}: Ada Lovelace on it"

    async def test_a_person_known_from_before_is_named_without_their_id(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        adapter.prime_mention_targets(
            {
                f"AdaLovelace_{PERSON_ID}": PERSON_ID,
                "grace_US.2222": "US.2222",
                "US.3333": "US.3333",
            }
        )

        await adapter.send_message(
            PERSON_ID,
            "helper",
            adapter.translate_outbound(
                f"@AdaLovelace_{PERSON_ID}, @grace_US.2222 and @US.3333"
            ),
        )

        assert graph.sends()[-1]["text"]["body"] == (
            f"{HELPER}: AdaLovelace, grace and WhatsApp user"
        )


class TestAgentsAreToldApart:
    async def test_every_agent_has_a_mark_its_display_name_cannot_choose(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_message(PERSON_ID, "helper", "one")
        await adapter.send_message(PERSON_ID, "reviewer", "two")

        first, second = (b["text"]["body"] for b in graph.sends())
        assert first.startswith(agent_marker("helper") + " *")
        assert second.startswith(agent_marker("reviewer") + " *")

    async def test_a_star_in_a_name_cannot_end_its_bold(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_message(PERSON_ID, "*boss*", "hi")

        (sent,) = graph.sends()
        body = sent["text"]["body"]
        label = body.removeprefix(agent_marker("*boss*") + " ").split(": ", 1)[0]
        assert label.startswith("*") and label.endswith("*")
        assert "*" not in label[1:-1]

    def test_a_room_wide_word_is_defused_in_prose_but_not_in_code_or_links(
        self, adapter: WhatsAppAdapter
    ) -> None:
        defused = adapter.defuse_mass_mentions(
            "hey @here, run `notify @here` and see https://x.example/@here/sdk"
        )
        assert "hey @here" not in defused
        assert "`notify @here`" in defused
        assert "https://x.example/@here/sdk" in defused
