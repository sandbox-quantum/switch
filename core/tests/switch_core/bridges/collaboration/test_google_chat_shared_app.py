"""The shared Google Chat app: one sign-in and one Pub/Sub pull for every
organisation, each event handed to its organisation's bridge and no other."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.google_chat.adapter import (
    GOOGLE_CHAT_APP,
    GOOGLE_CHAT_APP_KEY,
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.client import GoogleChatRefused
from switch_core.bridges.collaboration.google_chat.pubsub import (
    PulledEvent,
    decode_pubsub_message,
)
from switch_core.bridges.collaboration.google_chat.shared_app import (
    GoogleChatSharedApp,
    customer_of_person,
    customer_of_space,
    space_of_event,
)
from switch_core.bridges.collaboration.install_service import (
    WebhookBridgeUnavailable,
    WebhookTarget,
    WebhookWorkspaceUnowned,
)
from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.outbound import OutboundPolicy

from .test_google_chat_adapter import (
    TEST_PROJECT_ID,
    TEST_SERVICE_ACCOUNT_JSON,
    TEST_SUBSCRIPTION_ID,
    TEST_TOPIC_ID,
    TEST_TOPIC_PATH,
    _pubsub_cloud_event,
)

ORG_A = "C0aaaaaaa"
ORG_B = "C0bbbbbbb"
SPACE_A = "spaces/AAAA"
SPACE_B = "spaces/BBBB"
DIRECT_CHAT = "spaces/DDDD"


def _shared_config(customer_id: str = ORG_A) -> GoogleChatConnectionConfig:
    return GoogleChatConnectionConfig(event_delivery="shared", customer_id=customer_id)


def _interaction(space: str, *, published: datetime | None = None) -> dict[str, Any]:
    """A Chat app interaction event, as the Pub/Sub message that carries it."""
    body = {
        "type": "MESSAGE",
        "space": {"name": space, "type": "ROOM"},
        "message": {"name": f"{space}/messages/m1", "text": "hello"},
        "user": {"name": "users/1", "type": "HUMAN"},
    }
    message: dict[str, Any] = {
        "attributes": {},
        "data": base64.b64encode(json.dumps(body).encode()).decode(),
        "messageId": f"pubsub-{space}",
    }
    if published is not None:
        message["publishTime"] = published.isoformat().replace("+00:00", "Z")
    return message


def _event(message: dict[str, Any]) -> PulledEvent:
    event = decode_pubsub_message(message)
    assert event is not None
    return event


class _Installs:
    """The install service as the shared app uses it: which bridge serves
    each organisation."""

    def __init__(self) -> None:
        self.adapters: dict[str, Any] = {}
        self.unavailable: set[str] = set()
        self.asked: list[str] = []

    async def resolve_by_workspace(
        self, *, platform: str, workspace_id: str
    ) -> WebhookTarget:
        assert platform == "google_chat"
        self.asked.append(workspace_id)
        if workspace_id in self.unavailable:
            raise WebhookBridgeUnavailable(f"the bridge of {workspace_id} is stopped")
        adapter = self.adapters.get(workspace_id)
        if adapter is None:
            raise WebhookWorkspaceUnowned(
                f"nobody connected {workspace_id}", workspace_id=workspace_id
            )
        return WebhookTarget(
            tenant_id=f"tenant-of-{workspace_id}",
            platform=platform,
            bridge_id=f"bridge-of-{workspace_id}",
            adapter=adapter,
        )


def _bridge(customer_id: str, *, handled: bool = True) -> GoogleChatAdapter:
    adapter = GoogleChatAdapter(_shared_config(customer_id))
    adapter.consumer.handle_event = AsyncMock(return_value=handled)  # type: ignore[method-assign]
    return adapter


def _app(installs: _Installs) -> GoogleChatSharedApp:
    app = GoogleChatSharedApp(
        service_account_info=json.loads(TEST_SERVICE_ACCOUNT_JSON),
        project_id=TEST_PROJECT_ID,
        subscription_id=TEST_SUBSCRIPTION_ID,
        topic_id=TEST_TOPIC_ID,
        install_service=installs,  # type: ignore[arg-type]
        outbound_policy=OutboundPolicy.parse(""),
    )
    spaces = {
        SPACE_A: {"name": SPACE_A, "customer": f"customers/{ORG_A}"},
        SPACE_B: {"name": SPACE_B, "customer": f"customers/{ORG_B}"},
        DIRECT_CHAT: {"name": DIRECT_CHAT, "spaceType": "DIRECT_MESSAGE"},
    }
    app._client.get_space = AsyncMock(side_effect=lambda name: spaces[name])  # type: ignore[method-assign]
    app._client.list_members = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"member": {"type": "HUMAN", "domainId": "aaaaaaa"}}]
    )
    app._client.acknowledge_pubsub_messages = AsyncMock()  # type: ignore[method-assign]
    return app


def _acked(app: GoogleChatSharedApp) -> list[str]:
    calls = app._client.acknowledge_pubsub_messages.await_args_list  # type: ignore[attr-defined]
    return [ack_id for call in calls for ack_id in call.args[2]]


class TestConnectionSettings:
    def test_a_bridge_on_the_shared_app_names_its_organisation_and_no_credential(
        self,
    ) -> None:
        config = _shared_config()
        assert config.shared
        assert config.service_account_dict == {}

    def test_a_bridge_on_the_shared_app_must_name_its_organisation(self) -> None:
        with pytest.raises(ValidationError, match="customer_id is required"):
            GoogleChatConnectionConfig(event_delivery="shared")

    @pytest.mark.parametrize(
        "held",
        [
            {"service_account_json": TEST_SERVICE_ACCOUNT_JSON},
            {"project_id": TEST_PROJECT_ID},
            {"subscription_id": TEST_SUBSCRIPTION_ID},
            {"topic_id": TEST_TOPIC_ID},
            {"user_refresh_token": "a-token"},
        ],
    )
    def test_a_bridge_on_the_shared_app_holds_none_of_the_workspace_settings(
        self, held: dict[str, str]
    ) -> None:
        with pytest.raises(ValidationError, match="must be empty"):
            GoogleChatConnectionConfig(
                event_delivery="shared", customer_id=ORG_A, **held
            )

    @pytest.mark.parametrize(
        "missing", ["service_account_json", "project_id", "subscription_id"]
    )
    def test_a_bridge_on_its_own_app_still_needs_all_three(self, missing: str) -> None:
        settings = {
            "service_account_json": TEST_SERVICE_ACCOUNT_JSON,
            "project_id": TEST_PROJECT_ID,
            "subscription_id": TEST_SUBSCRIPTION_ID,
        }
        del settings[missing]
        with pytest.raises(ValidationError, match=f"{missing} required"):
            GoogleChatConnectionConfig(**settings)

    def test_the_registration_form_is_the_one_for_a_workspaces_own_app(self) -> None:
        schema = GoogleChatConnectionConfig.model_json_schema()
        assert set(schema["required"]) == {
            "service_account_json",
            "project_id",
            "subscription_id",
        }
        assert "event_delivery" not in schema["properties"]
        assert "customer_id" not in schema["properties"]


class TestBridgeOnTheSharedApp:
    def test_it_is_held_where_the_shared_app_pulls(self) -> None:
        shared = _shared_config().model_dump()
        assert GoogleChatAdapter.held_with(shared) == (
            GOOGLE_CHAT_APP,
            GOOGLE_CHAT_APP_KEY,
        )
        own = {"project_id": "p", "subscription_id": "s"}
        assert GoogleChatAdapter.held_with(own) is None

    def test_one_bridge_serves_an_organisation(self) -> None:
        first = GoogleChatAdapter.exclusive_resource(_shared_config(ORG_A).model_dump())
        again = GoogleChatAdapter.exclusive_resource(_shared_config(ORG_A).model_dump())
        other = GoogleChatAdapter.exclusive_resource(_shared_config(ORG_B).model_dump())
        assert first is not None and first == again
        assert first != other

    @pytest.mark.asyncio
    async def test_it_has_no_credential_of_its_own_to_verify(self) -> None:
        await GoogleChatAdapter.verify_credentials(
            _shared_config().model_dump(), outbound_policy=OutboundPolicy.parse("")
        )

    @pytest.mark.asyncio
    async def test_it_refuses_to_start_before_the_shared_app_is_attached(self) -> None:
        adapter = GoogleChatAdapter(_shared_config())
        callback = AsyncMock()
        with pytest.raises(BridgeOperationError, match="shared Google Chat app"):
            await adapter.start(callback, callback, callback, callback, callback)

    @pytest.mark.asyncio
    async def test_attached_it_signs_in_as_the_shared_app_and_pulls_nothing(
        self,
    ) -> None:
        app = _app(_Installs())
        adapter = GoogleChatAdapter(_shared_config())
        app.attach_if_google_chat(adapter)

        assert adapter.auth_manager is app.connection.auth_manager
        assert adapter.client.auth_manager is app.connection.auth_manager
        assert adapter.workspace_events_mgr._pubsub_topic == TEST_TOPIC_PATH
        assert adapter.consumer.puller is None

        adapter._listening = True
        adapter.workspace_events_mgr.start = MagicMock()  # type: ignore[method-assign]
        callback = AsyncMock()
        await adapter.start(callback, callback, callback, callback, callback)
        adapter.workspace_events_mgr.start.assert_called_once()

    def test_a_bridge_on_its_own_app_keeps_its_own_sign_in(self) -> None:
        app = _app(_Installs())
        adapter = GoogleChatAdapter(
            GoogleChatConnectionConfig(
                service_account_json=TEST_SERVICE_ACCOUNT_JSON,
                project_id=TEST_PROJECT_ID,
                subscription_id=TEST_SUBSCRIPTION_ID,
            )
        )
        own = adapter.auth_manager
        app.attach_if_google_chat(adapter)
        assert adapter.auth_manager is own
        assert adapter.consumer.puller is not None


class TestWhichSpaceAnEventIsIn:
    def test_an_interaction_event_carries_its_space(self) -> None:
        assert space_of_event(_event(_interaction(SPACE_A))) == SPACE_A

    def test_an_interaction_event_wrapped_as_an_add_on_carries_it_too(self) -> None:
        body = {
            "chat": {
                "user": {"name": "users/1"},
                "messagePayload": {
                    "space": {"name": SPACE_A},
                    "message": {"name": f"{SPACE_A}/messages/m1", "text": "hi"},
                },
            }
        }
        message = {"data": base64.b64encode(json.dumps(body).encode()).decode()}
        assert space_of_event(_event(message)) == SPACE_A

    def test_a_workspace_event_names_it_as_its_subject(self) -> None:
        message = _pubsub_cloud_event(
            "google.workspace.chat.message.v1.created", {"message": {}}, "ce-1"
        )
        message["attributes"]["ce-subject"] = f"//chat.googleapis.com/{SPACE_B}"
        assert space_of_event(_event(message)) == SPACE_B

    @pytest.mark.parametrize(
        "data",
        [
            {"message": {"name": f"{SPACE_B}/messages/m1"}},
            {"membership": {"name": f"{SPACE_B}/members/u1"}},
            {"space": {"name": SPACE_B}},
            {"messages": [{"message": {}, "name": f"{SPACE_B}/messages/m1"}]},
        ],
    )
    def test_a_workspace_event_with_no_subject_is_placed_by_its_data(
        self, data: dict[str, Any]
    ) -> None:
        message = _pubsub_cloud_event(
            "google.workspace.chat.message.v1.created", data, "ce-2"
        )
        assert space_of_event(_event(message)) == SPACE_B

    def test_an_event_that_names_no_space_has_none(self) -> None:
        message = {"data": base64.b64encode(b'{"type": "MESSAGE"}').decode()}
        assert space_of_event(_event(message)) is None


class TestWhichOrganisation:
    def test_a_space_names_the_organisation_that_owns_it(self) -> None:
        assert customer_of_space({"customer": "customers/C03g7vnki"}) == "C03g7vnki"
        assert customer_of_space({"spaceType": "DIRECT_MESSAGE"}) is None

    def test_a_person_names_theirs_without_the_prefix(self) -> None:
        assert customer_of_person({"type": "HUMAN", "domainId": "3g7vnki"}) == (
            "C03g7vnki"
        )

    def test_an_app_or_a_personal_account_names_none(self) -> None:
        assert customer_of_person({"type": "BOT", "domainId": "3g7vnki"}) is None
        assert customer_of_person({"type": "HUMAN"}) is None


class TestRouting:
    @pytest.mark.asyncio
    async def test_each_organisations_events_reach_its_own_bridge_only(self) -> None:
        installs = _Installs()
        bridge_a, bridge_b = _bridge(ORG_A), _bridge(ORG_B)
        installs.adapters = {ORG_A: bridge_a, ORG_B: bridge_b}
        app = _app(installs)

        await app._route("ack-a", _interaction(SPACE_A))
        await app._route("ack-b", _interaction(SPACE_B))

        assert bridge_a.consumer.handle_event.await_count == 1
        assert bridge_b.consumer.handle_event.await_count == 1
        to_a = bridge_a.consumer.handle_event.await_args.args[0]
        to_b = bridge_b.consumer.handle_event.await_args.args[0]
        assert space_of_event(to_a) == SPACE_A
        assert space_of_event(to_b) == SPACE_B
        assert _acked(app) == ["ack-a", "ack-b"]
        # Each bridge was handed the shared app's sign-in on the way.
        assert bridge_a.auth_manager is app.connection.auth_manager

    @pytest.mark.asyncio
    async def test_an_organisation_that_never_connected_is_dropped(self) -> None:
        installs = _Installs()
        bridge_a = _bridge(ORG_A)
        installs.adapters = {ORG_A: bridge_a}
        app = _app(installs)

        await app._route("ack-b", _interaction(SPACE_B))

        bridge_a.consumer.handle_event.assert_not_awaited()
        assert installs.asked == [ORG_B]
        assert _acked(app) == ["ack-b"]

    @pytest.mark.asyncio
    async def test_a_direct_chat_belongs_to_the_organisation_of_its_person(
        self,
    ) -> None:
        installs = _Installs()
        bridge_a = _bridge(ORG_A)
        installs.adapters = {ORG_A: bridge_a}
        app = _app(installs)

        await app._route("ack-d", _interaction(DIRECT_CHAT))

        bridge_a.consumer.handle_event.assert_awaited_once()
        assert _acked(app) == ["ack-d"]

    @pytest.mark.asyncio
    async def test_a_chat_across_organisations_belongs_to_none(self) -> None:
        installs = _Installs()
        installs.adapters = {ORG_A: _bridge(ORG_A)}
        app = _app(installs)
        app._client.list_members = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"member": {"type": "HUMAN", "domainId": "aaaaaaa"}},
                {"member": {"type": "HUMAN", "domainId": "bbbbbbb"}},
            ]
        )

        await app._route("ack-d", _interaction(DIRECT_CHAT))

        assert installs.asked == []
        assert _acked(app) == ["ack-d"]

    @pytest.mark.asyncio
    async def test_a_spaces_organisation_is_asked_of_google_once(self) -> None:
        installs = _Installs()
        installs.adapters = {ORG_A: _bridge(ORG_A)}
        app = _app(installs)

        await app._route("ack-1", _interaction(SPACE_A))
        await app._route("ack-2", _interaction(SPACE_A))

        assert app._client.get_space.await_count == 1  # type: ignore[attr-defined]
        # The bridge is resolved fresh each time: only Google's answer is kept.
        assert installs.asked == [ORG_A, ORG_A]

    @pytest.mark.asyncio
    async def test_an_event_its_bridge_could_not_finish_is_left_for_redelivery(
        self,
    ) -> None:
        installs = _Installs()
        installs.adapters = {ORG_A: _bridge(ORG_A, handled=False)}
        app = _app(installs)

        await app._route("ack-a", _interaction(SPACE_A))

        assert _acked(app) == []

    @pytest.mark.asyncio
    async def test_a_stopped_bridges_fresh_event_waits_and_its_old_one_is_dropped(
        self,
    ) -> None:
        installs = _Installs()
        installs.unavailable = {ORG_A}
        app = _app(installs)
        now = datetime.now(UTC)

        await app._route("fresh", _interaction(SPACE_A, published=now))
        await app._route(
            "old", _interaction(SPACE_A, published=now - timedelta(minutes=30))
        )

        assert _acked(app) == ["old"]

    @pytest.mark.asyncio
    async def test_when_google_cannot_be_asked_the_event_waits(self) -> None:
        installs = _Installs()
        installs.adapters = {ORG_A: _bridge(ORG_A)}
        app = _app(installs)
        app._client.get_space = AsyncMock(  # type: ignore[method-assign]
            side_effect=GoogleChatRefused("Google is down", status=503)
        )

        await app._route("ack-a", _interaction(SPACE_A, published=datetime.now(UTC)))

        assert installs.asked == []
        assert _acked(app) == []

    @pytest.mark.asyncio
    async def test_a_space_the_app_can_no_longer_read_is_dropped(self) -> None:
        installs = _Installs()
        installs.adapters = {ORG_A: _bridge(ORG_A)}
        app = _app(installs)
        app._client.get_space = AsyncMock(  # type: ignore[method-assign]
            side_effect=GoogleChatRefused("not in the space", status=403)
        )

        await app._route("ack-a", _interaction(SPACE_A))

        assert installs.asked == []
        assert _acked(app) == ["ack-a"]

    @pytest.mark.asyncio
    async def test_a_bridge_for_another_organisation_is_never_handed_the_event(
        self,
    ) -> None:
        """The install names a bridge, and the bridge must name the same
        organisation: a second check, so a wrong install row is a dropped
        event and not another organisation's messages."""
        installs = _Installs()
        wrong = _bridge(ORG_B)
        installs.adapters = {ORG_A: wrong}
        app = _app(installs)

        await app._route("ack-a", _interaction(SPACE_A))

        wrong.consumer.handle_event.assert_not_awaited()
        assert _acked(app) == ["ack-a"]

    @pytest.mark.asyncio
    async def test_a_message_that_is_not_json_is_acknowledged_and_dropped(self) -> None:
        app = _app(_Installs())
        await app._route("ack-x", {"data": base64.b64encode(b"not json").decode()})
        assert _acked(app) == ["ack-x"]


class TestThePullIsOwnedWork:
    @pytest.mark.asyncio
    async def test_it_pulls_only_while_this_process_holds_it(self) -> None:
        app = _app(_Installs())
        app._puller.start = MagicMock()  # type: ignore[method-assign]
        app._puller.stop = AsyncMock()  # type: ignore[method-assign]
        ownership = MagicMock()

        app.own(ownership)
        ownership.kind.assert_called_once()
        assert ownership.kind.call_args.args == (GOOGLE_CHAT_APP,)
        ownership.kind.return_value.want.assert_called_once_with(GOOGLE_CHAT_APP_KEY)
        app._puller.start.assert_not_called()

        await ownership.kind.call_args.kwargs["start"](GOOGLE_CHAT_APP_KEY, MagicMock())
        app._puller.start.assert_called_once()

        await ownership.kind.call_args.kwargs["stop"](GOOGLE_CHAT_APP_KEY)
        app._puller.stop.assert_awaited_once()
