from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from switch_core.bridges.collaboration.adapter import (
    MessagePartlySent,
    PlatformRefused,
    PlatformThrottled,
    RequestCard,
    RequestReference,
    TurnActivity,
)
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.auth import (
    GoogleAuthManager,
    validate_token_uri,
)
from switch_core.bridges.collaboration.google_chat.client import (
    CHAT_API_BASE,
    PUBSUB_API_BASE,
    WORKSPACE_EVENT_TYPES,
    GoogleChatClient,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.google_chat.consumer import (
    MAX_HANDLER_ATTEMPTS,
)
from switch_core.bridges.collaboration.google_chat.formatting import (
    keep_line_breaks,
    split_message_chunks,
    strip_bot_mention,
)
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    ChannelCreationUnsupported,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    OutboundAttachment,
)
from switch_core.outbound import GuardedAsyncClient, OutboundPolicy
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalOption,
    Question,
    QuestionsContent,
    SnapshotRequest,
    TurnUpsert,
)

from .agent_senders import every_sender_an_agent

# Generate a fast RSA key for testing
_TEST_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TEST_PEM_KEY = _TEST_RSA_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("utf-8")

TEST_PROJECT_ID = "test-project-123"
TEST_SUBSCRIPTION_ID = "switch-chat-sub"
TEST_TOPIC_ID = "switch-chat-topic"
TEST_TOPIC_PATH = "projects/test-project-123/topics/switch-chat-topic"
TEST_CLIENT_EMAIL = "switch-chat-bot@test-project-123.iam.gserviceaccount.com"

TEST_SERVICE_ACCOUNT_JSON = json.dumps(
    {
        "type": "service_account",
        "project_id": TEST_PROJECT_ID,
        "private_key_id": "key-id-abc-123",
        "private_key": _TEST_PEM_KEY,
        "client_email": TEST_CLIENT_EMAIL,
        "token_uri": "https://oauth2.googleapis.com/token",
    }
)


def _make_config(**kwargs: Any) -> GoogleChatConnectionConfig:
    data = {
        "service_account_json": TEST_SERVICE_ACCOUNT_JSON,
        "project_id": TEST_PROJECT_ID,
        "subscription_id": TEST_SUBSCRIPTION_ID,
        "topic_id": TEST_TOPIC_ID,
        "slash_command_map": {"1": "invite-agent"},
    }
    data.update(kwargs)
    return GoogleChatConnectionConfig(**data)


def _pubsub_cloud_event(
    ce_type: str, data: dict[str, Any], ce_id: str, *, envelope: str = "binary"
) -> dict[str, Any]:
    """A Workspace Events CloudEvent as the Pub/Sub message that carries it.

    `binary` is how Google publishes one: the event's attributes are the
    message's `ce-` attributes and the body is the event data. `structured`
    puts the attributes and the data together in the body.
    """
    if envelope == "binary":
        attributes = {
            "ce-datacontenttype": "application/json",
            "ce-id": ce_id,
            "ce-source": "//workspaceevents.googleapis.com/subscriptions/sub-1",
            "ce-specversion": "1.0",
            "ce-type": ce_type,
        }
        body = data
    else:
        attributes = {}
        body = {"specversion": "1.0", "id": ce_id, "type": ce_type, "data": data}
    return {
        "attributes": attributes,
        "data": base64.b64encode(json.dumps(body).encode()).decode(),
        "messageId": f"pubsub-{ce_id}",
    }


async def _deliver_pubsub(adapter: GoogleChatAdapter, message: dict[str, Any]) -> bool:
    """Hand one Pub/Sub message to the consumer; whether it was acked."""
    adapter.client.acknowledge_pubsub_messages = AsyncMock()
    await adapter.consumer._process_single_pubsub_message("ack-1", message)
    return bool(adapter.client.acknowledge_pubsub_messages.await_count)


def _subscription(name: str, space: str, **more: Any) -> dict[str, Any]:
    """A Workspace Events subscription of this connection's, as Google lists it."""
    return {
        "name": name,
        "targetResource": f"//chat.googleapis.com/{space}",
        "eventTypes": list(WORKSPACE_EVENT_TYPES),
        "notificationEndpoint": {"pubsubTopic": TEST_TOPIC_PATH},
        "state": "ACTIVE",
        "expireTime": "2028-11-02T22:00:00Z",
        **more,
    }


def _operation(subscription: dict[str, Any]) -> dict[str, Any]:
    """The finished long-running operation a subscription call answers with."""
    return {"name": "operations/op-1", "done": True, "response": subscription}


# ── 1. Configuration & verify_credentials ────────────────────────────────────


class TestGoogleChatConfigurationAndCredentials:
    def test_valid_config_parses_cleanly(self) -> None:
        cfg = _make_config()
        assert cfg.project_id == TEST_PROJECT_ID
        assert cfg.subscription_id == TEST_SUBSCRIPTION_ID
        assert cfg.service_account_dict["client_email"] == TEST_CLIENT_EMAIL

    def test_invalid_service_account_json_rejected(self) -> None:
        with pytest.raises(ValueError, match="service_account_json is not valid JSON"):
            _make_config(service_account_json="not-json")

        with pytest.raises(ValueError, match="missing required 'client_email'"):
            bad_sa = json.dumps({"type": "service_account", "private_key": "abc"})
            _make_config(service_account_json=bad_sa)

        with pytest.raises(ValueError, match="missing required 'private_key'"):
            bad_sa = json.dumps({"type": "service_account", "client_email": "a@b.com"})
            _make_config(service_account_json=bad_sa)

    def test_invalid_service_account_token_uri_rejected(self) -> None:
        for bad_uri in [
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:8080/token",
            "https://127.0.0.1/token",
            "https://evil.example/token",
            "https://oauth2.googleapis.com.evil.example/token",
            "https://user:pass@oauth2.googleapis.com/token",
            "https://oauth2.googleapis.com:8080/token",
            "https://oauth2.googleapis.com:443/token",
            "https://oauth2.googleapis.com/token?query=1",
            "http://oauth2.googleapis.com/token",
            "http://accounts.google.com/o/oauth2/token",
            "https://accounts.google.com/o/oauth2/token?x=1",
            "https://accounts.google.com/token",
            "not-a-url",
            "",
            42,
        ]:
            bad_sa = json.dumps(
                {
                    "type": "service_account",
                    "client_email": TEST_CLIENT_EMAIL,
                    "private_key": _TEST_PEM_KEY,
                    "token_uri": bad_uri,
                }
            )
            with pytest.raises(
                ValueError, match="service_account_json 'token_uri' is invalid"
            ):
                _make_config(service_account_json=bad_sa)

    @pytest.mark.parametrize(
        "token_uri",
        [
            "https://oauth2.googleapis.com/token",
            # Older keys name Google's previous endpoint.
            "https://accounts.google.com/o/oauth2/token",
        ],
    )
    def test_google_token_uri_accepted(self, token_uri: str) -> None:
        sa = json.dumps(
            {
                "type": "service_account",
                "client_email": TEST_CLIENT_EMAIL,
                "private_key": _TEST_PEM_KEY,
                "token_uri": token_uri,
            }
        )
        _make_config(service_account_json=sa)
        validate_token_uri(token_uri)

    def test_auth_manager_validates_token_uri(self) -> None:
        for bad_uri in [
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/token",
            "https://evil.example/token",
            "https://oauth2.googleapis.com:8080/token",
        ]:
            sa_info = {
                "client_email": TEST_CLIENT_EMAIL,
                "private_key": _TEST_PEM_KEY,
                "token_uri": bad_uri,
            }
            auth = GoogleAuthManager(sa_info)
            with pytest.raises(BridgeCredentialError, match="token_uri"):
                auth.validate_service_account_structure()

    @pytest.mark.asyncio
    async def test_get_service_account_token_blocks_ssrf(self) -> None:
        client = AsyncMock(spec=httpx.AsyncClient)
        sa_info = {
            "client_email": TEST_CLIENT_EMAIL,
            "private_key": _TEST_PEM_KEY,
            "token_uri": "http://169.254.169.254/latest/meta-data/",
        }
        auth = GoogleAuthManager(sa_info, http_client=client)
        with pytest.raises(BridgeCredentialError, match="token_uri"):
            await auth.get_service_account_token()
        client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_token_request_goes_through_the_guarded_client(self) -> None:
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(sa_info)
        policy = OutboundPolicy.parse("10.0.0.0/8")
        auth.set_outbound_policy(policy)
        seen: list[httpx.AsyncClient] = []

        async def fake_post(
            self: httpx.AsyncClient, url: str, **_: Any
        ) -> httpx.Response:
            seen.append(self)
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})

        with patch.object(GuardedAsyncClient, "post", fake_post):
            assert await auth.get_service_account_token() == "tok"
        assert len(seen) == 1
        assert isinstance(seen[0], GuardedAsyncClient)
        assert seen[0].policy is policy

    @pytest.mark.asyncio
    async def test_no_token_is_requested_before_the_policy_is_set(self) -> None:
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(sa_info)
        with pytest.raises(RuntimeError, match="outbound policy"):
            await auth.get_service_account_token()

    def test_the_adapter_hands_its_policy_to_the_auth_manager(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        policy = OutboundPolicy.parse("10.0.0.0/8")
        adapter.set_outbound_policy(policy)
        assert adapter.outbound_policy is policy
        client = adapter.auth_manager._token_http_client()
        assert client.policy is policy

    @pytest.mark.asyncio
    async def test_verification_requests_its_token_under_the_policy_given(
        self,
    ) -> None:
        policy = OutboundPolicy.parse("10.0.0.0/8")
        seen: list[httpx.AsyncClient] = []

        async def fake_post(
            self: httpx.AsyncClient, url: str, **_: Any
        ) -> httpx.Response:
            seen.append(self)
            return httpx.Response(401, json={"error": "invalid_grant"})

        with (
            patch.object(GuardedAsyncClient, "post", fake_post),
            pytest.raises(BridgeCredentialError, match="invalid_grant"),
        ):
            await GoogleChatAdapter.verify_credentials(
                _make_config().model_dump(), outbound_policy=policy
            )
        assert [client.policy for client in seen] == [policy]  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_oauth_rejection_does_not_echo_the_body(self) -> None:
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post.return_value = httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "secret-looking-internal-detail",
            },
        )
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(sa_info, http_client=client)
        with pytest.raises(BridgeCredentialError) as exc_info:
            await auth.get_service_account_token()
        message = str(exc_info.value)
        assert "status 400" in message
        assert "invalid_grant" in message
        assert "secret-looking-internal-detail" not in message

    @pytest.mark.asyncio
    async def test_oauth_rejection_with_non_json_body_names_only_the_status(
        self,
    ) -> None:
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post.return_value = httpx.Response(502, text="<html>internal</html>")
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(sa_info, http_client=client)
        with pytest.raises(BridgeCredentialError) as exc_info:
            await auth.get_service_account_token()
        assert str(exc_info.value) == (
            "Google OAuth rejected service account assertion (status 502)"
        )

    @pytest.mark.asyncio
    async def test_connection_failure_does_not_echo_the_exception(self) -> None:
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post.side_effect = httpx.ConnectError("detail from the far side")
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(sa_info, http_client=client)
        with pytest.raises(BridgeCredentialError) as exc_info:
            await auth.get_service_account_token()
        assert "detail from the far side" not in str(exc_info.value)
        assert "ConnectError" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_user_oauth_rejection_does_not_echo_the_body(self) -> None:
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post.return_value = httpx.Response(401, text="body-detail")
        sa_info = {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        auth = GoogleAuthManager(
            sa_info,
            http_client=client,
            user_client_id="cid",
            user_client_secret="csecret",
            user_refresh_token="rt",
        )
        with pytest.raises(BridgeCredentialError) as exc_info:
            await auth.get_user_token()
        assert "body-detail" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_verify_credentials_success(self) -> None:
        cfg = _make_config()
        with (
            patch(
                "switch_core.bridges.collaboration.google_chat.auth.GoogleAuthManager.get_service_account_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.get_subscription",
                new=AsyncMock(
                    return_value={
                        "name": f"projects/{TEST_PROJECT_ID}/subscriptions/{TEST_SUBSCRIPTION_ID}"
                    }
                ),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.list_spaces",
                new=AsyncMock(return_value=[]),
            ),
        ):
            # Should succeed with no exception
            await GoogleChatAdapter.verify_credentials(
                cfg.model_dump(), outbound_policy=OutboundPolicy.parse("")
            )

    @pytest.mark.asyncio
    async def test_verify_credentials_fails_on_missing_subscription(self) -> None:
        cfg = _make_config()
        with (
            patch(
                "switch_core.bridges.collaboration.google_chat.auth.GoogleAuthManager.get_service_account_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.get_subscription",
                new=AsyncMock(
                    side_effect=BridgeCredentialError(
                        "Pub/Sub subscription not found or inaccessible"
                    )
                ),
            ),
        ):
            with pytest.raises(
                BridgeCredentialError, match="Pub/Sub subscription not found"
            ):
                await GoogleChatAdapter.verify_credentials(
                    cfg.model_dump(), outbound_policy=OutboundPolicy.parse("")
                )

    @pytest.mark.asyncio
    async def test_verify_credentials_fails_on_disabled_chat_api(self) -> None:
        cfg = _make_config()
        with (
            patch(
                "switch_core.bridges.collaboration.google_chat.auth.GoogleAuthManager.get_service_account_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.get_subscription",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.list_spaces",
                new=AsyncMock(
                    side_effect=BridgeOperationError(
                        "Google Chat API has not been used in project"
                    )
                ),
            ),
        ):
            with pytest.raises(
                BridgeCredentialError, match="Google Chat API check failed"
            ):
                await GoogleChatAdapter.verify_credentials(
                    cfg.model_dump(), outbound_policy=OutboundPolicy.parse("")
                )

    @pytest.mark.asyncio
    async def test_a_project_with_no_chat_app_is_told_to_finish_configuring_it(
        self,
    ) -> None:
        cfg = _make_config()
        with (
            patch(
                "switch_core.bridges.collaboration.google_chat.auth.GoogleAuthManager.get_service_account_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.get_subscription",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "switch_core.bridges.collaboration.google_chat.client.GoogleChatClient.list_spaces",
                new=AsyncMock(
                    side_effect=BridgeOperationError(
                        "Google Chat could not list spaces: NOT_FOUND (HTTP 404): "
                        "Google Chat app not found."
                    )
                ),
            ),
        ):
            with pytest.raises(BridgeCredentialError) as raised:
                await GoogleChatAdapter.verify_credentials(
                    cfg.model_dump(), outbound_policy=OutboundPolicy.parse("")
                )

        assert str(raised.value) == (
            "Project test-project-123 has no Google Chat app yet. In the Google "
            "Cloud console, open the Google Chat API's Configuration page, fill "
            "it in and save it, then check again. Google said: Google Chat could "
            "not list spaces: NOT_FOUND (HTTP 404): Google Chat app not found."
        )

    def test_a_tenant_cannot_point_the_api_at_another_host(self) -> None:
        """The service-account token goes with every call, so the hosts are
        Google's whatever the connection config says."""
        properties = GoogleChatConnectionConfig.model_json_schema()["properties"]
        assert "api_base_url" not in properties
        assert "pubsub_base_url" not in properties
        adapter = GoogleChatAdapter(
            _make_config(
                api_base_url="http://10.0.0.5/v1",
                pubsub_base_url="http://10.0.0.5/pubsub",
            )
        )
        assert adapter.client.chat_api_base == CHAT_API_BASE
        assert adapter.client.pubsub_api_base == PUBSUB_API_BASE

    def test_the_adapters_api_calls_are_held_to_its_policy(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        with pytest.raises(RuntimeError, match="outbound policy"):
            adapter.client._http_client
        policy = OutboundPolicy.parse("10.0.0.0/8")
        adapter.set_outbound_policy(policy)
        assert adapter.client._http_client.policy is policy

    @pytest.mark.asyncio
    async def test_an_api_call_to_an_address_the_policy_blocks_is_refused(
        self,
    ) -> None:
        auth = GoogleAuthManager(
            {"client_email": TEST_CLIENT_EMAIL, "private_key": _TEST_PEM_KEY}
        )
        client = GoogleChatClient(auth, chat_api_base="http://127.0.0.1:9/v1")
        client.set_outbound_policy(OutboundPolicy.parse(""))
        with patch.object(
            GoogleAuthManager,
            "get_service_account_token",
            new=AsyncMock(return_value="fake-token"),
        ):
            with pytest.raises(BridgeOperationError, match="not a public address"):
                await client.list_spaces()
        await client.aclose()

    @pytest.mark.asyncio
    async def test_verification_calls_the_api_under_the_policy_given(self) -> None:
        policy = OutboundPolicy.parse("10.0.0.0/8")
        seen: list[tuple[OutboundPolicy, str]] = []

        async def fake_request(
            self: GuardedAsyncClient, method: str, url: str, **_: Any
        ) -> httpx.Response:
            seen.append((self.policy, url))
            return httpx.Response(200, json={})

        with (
            patch.object(
                GoogleAuthManager,
                "get_service_account_token",
                new=AsyncMock(return_value="fake-token"),
            ),
            patch.object(GuardedAsyncClient, "request", fake_request),
        ):
            await GoogleChatAdapter.verify_credentials(
                _make_config().model_dump(), outbound_policy=policy
            )

        [(pubsub_policy, pubsub_url), (chat_policy, chat_url)] = seen
        assert pubsub_url.startswith(PUBSUB_API_BASE)
        assert chat_url.startswith(CHAT_API_BASE)
        assert pubsub_policy is policy
        assert chat_policy is policy

    def test_classify_failure(self) -> None:
        assert (
            GoogleChatAdapter.classify_failure(BridgeCredentialError("bad"))
            == "auth_failed"
        )
        assert (
            GoogleChatAdapter.classify_failure(httpx.ConnectError("refused"))
            == "network"
        )
        assert (
            GoogleChatAdapter.classify_failure(BridgeOperationError("api error"))
            == "platform_error"
        )
        assert GoogleChatAdapter.classify_failure(RuntimeError("other")) is None


# ── 2. Inbound Event Consumer (Pub/Sub + Workspace Events) ───────────────────


class TestGoogleChatInboundConsumer:
    @pytest.mark.asyncio
    async def test_added_to_space_dispatches_app_join_and_subscribes(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        app_joined_event: Any = None

        async def on_app_joined(join: Any) -> None:
            nonlocal app_joined_event
            app_joined_event = join

        adapter.consumer.set_callbacks(on_app_joined=on_app_joined)
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()

        payload = {
            "type": "ADDED_TO_SPACE",
            "space": {
                "name": "spaces/AAAABBBB",
                "type": "SPACE",
                "displayName": "Engineering",
            },
            "user": {"name": "users/U7", "displayName": "Dana", "type": "HUMAN"},
        }

        success = await adapter.consumer._handle_interaction_event(payload, "evt-1")
        assert success is True
        assert app_joined_event is not None
        assert app_joined_event.channel_id == "spaces/AAAABBBB"
        assert app_joined_event.added_by_external_user_id == "users/U7"
        assert app_joined_event.channel_name == "Engineering"
        adapter.workspace_events_mgr.ensure_space_subscription.assert_called_once_with(
            "spaces/AAAABBBB"
        )

    @pytest.mark.asyncio
    async def test_mention_message_dispatches_inbound_message(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        inbound_msg: InboundMessage | None = None

        async def on_message(msg: InboundMessage) -> None:
            nonlocal inbound_msg
            inbound_msg = msg

        adapter.consumer.set_callbacks(on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {
                "name": "spaces/SPACE1",
                "type": "SPACE",
                "displayName": "General",
            },
            "message": {
                "name": "spaces/SPACE1/messages/MSG100",
                "text": "@SwitchBot hello assistant",
                "argumentText": " hello assistant",
                "sender": {
                    "name": "users/USER123",
                    "displayName": "Alice",
                    "type": "HUMAN",
                },
                "thread": {
                    "name": "spaces/SPACE1/threads/THREAD555",
                },
                "annotations": [
                    {
                        "type": "USER_MENTION",
                        "userMention": {
                            "user": {
                                "name": "users/app",
                                "displayName": "SwitchBot",
                                "type": "BOT",
                            }
                        },
                    }
                ],
            },
        }

        success = await adapter.consumer._handle_interaction_event(payload, "evt-2")
        assert success is True
        assert inbound_msg is not None
        assert inbound_msg.channel_id == "spaces/SPACE1"
        assert inbound_msg.content == "hello assistant"
        assert inbound_msg.sender_name == "Alice"
        assert inbound_msg.message_ref == "spaces/SPACE1/messages/MSG100"
        # Every Chat message names a thread; one that is not a reply in it is
        # top-level and has no root.
        assert inbound_msg.root_id is None
        assert inbound_msg.self_mention_token == "bot"

    @pytest.mark.asyncio
    async def test_a_thread_reply_names_the_message_that_started_the_thread(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        seen: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            seen.append(msg)

        adapter.consumer.set_callbacks(on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1", "type": "SPACE"},
            "message": {
                "name": "spaces/SPACE1/messages/THREAD555.REPLY9",
                "text": "a reply",
                "threadReply": True,
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
                "thread": {"name": "spaces/SPACE1/threads/THREAD555"},
            },
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-r")
        # The root is the ref the thread's first message was relayed under, so
        # core can find the room message it answers.
        assert seen[0].root_id == "spaces/SPACE1/messages/THREAD555.THREAD555"

    @pytest.mark.asyncio
    async def test_a_slash_command_runs_the_command_instead_of_reaching_agents(
        self,
    ) -> None:
        """Chat delivers a slash command as a MESSAGE carrying `slashCommand`."""
        adapter = GoogleChatAdapter(
            _make_config(slash_command_map={"1": "invite-agent"})
        )
        commands: list[InboundCommand] = []
        messages: list[InboundMessage] = []

        async def on_command(cmd: InboundCommand) -> None:
            commands.append(cmd)

        async def on_message(msg: InboundMessage) -> None:
            messages.append(msg)

        adapter.consumer.set_callbacks(on_command=on_command, on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1", "type": "SPACE", "displayName": "Eng"},
            "user": {"name": "users/U1", "displayName": "Bob", "type": "HUMAN"},
            "message": {
                "name": "spaces/SPACE1/messages/T1.T1",
                "text": "/invite-agent scout",
                "argumentText": " scout",
                "slashCommand": {"commandId": "1"},
                "sender": {"name": "users/U1", "displayName": "Bob", "type": "HUMAN"},
                "thread": {"name": "spaces/SPACE1/threads/T1"},
                "annotations": [
                    {
                        "type": "SLASH_COMMAND",
                        "startIndex": 0,
                        "length": 13,
                        "slashCommand": {
                            "commandName": "/invite-agent",
                            "commandId": "1",
                        },
                    }
                ],
            },
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-s")
        assert messages == []
        assert len(commands) == 1
        assert commands[0].command == "invite-agent"
        assert commands[0].args == "scout"
        assert commands[0].sender_id == "users/U1"
        assert commands[0].sender_name == "Bob"
        assert commands[0].root_id is None
        assert commands[0].channel_name == "Eng"
        # Chat shows the command to Bob alone and threads nothing under it.
        assert commands[0].message_ref is None
        assert commands[0].reply_ref == "users/U1"

        # Pub/Sub redelivers; the command runs once.
        assert await adapter.consumer._handle_interaction_event(payload, "evt-s2")
        assert len(commands) == 1

    @pytest.mark.asyncio
    async def test_a_slash_command_nobody_mapped_is_named_by_what_was_typed(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config(slash_command_map=None))
        commands: list[InboundCommand] = []

        async def on_command(cmd: InboundCommand) -> None:
            commands.append(cmd)

        adapter.consumer.set_callbacks(on_command=on_command)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1", "type": "SPACE"},
            "message": {
                "name": "spaces/SPACE1/messages/T2.T2",
                "text": "/invite-agent scout",
                "argumentText": " scout",
                "slashCommand": {"commandId": "7"},
                "sender": {"name": "users/U1", "displayName": "Bob", "type": "HUMAN"},
                "annotations": [
                    {
                        "type": "SLASH_COMMAND",
                        "slashCommand": {
                            "commandName": "/invite-agent",
                            "commandId": "7",
                        },
                    }
                ],
            },
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-u")
        assert commands[0].command == "invite-agent"
        assert commands[0].args == "scout"

    @pytest.mark.asyncio
    async def test_a_quick_command_runs_the_command(self) -> None:
        """A quick command arrives as APP_COMMAND with no message."""
        adapter = GoogleChatAdapter(_make_config(slash_command_map={"3": "help"}))
        commands: list[InboundCommand] = []

        async def on_command(cmd: InboundCommand) -> None:
            commands.append(cmd)

        adapter.consumer.set_callbacks(on_command=on_command)

        payload = {
            "type": "APP_COMMAND",
            "space": {"name": "spaces/SPACE1", "type": "SPACE"},
            "user": {"name": "users/U1", "displayName": "Bob", "type": "HUMAN"},
            "appCommandMetadata": {
                "appCommandId": 3,
                "appCommandType": "QUICK_COMMAND",
            },
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-q")
        assert len(commands) == 1
        assert commands[0].command == "help"
        assert commands[0].args == ""
        assert commands[0].sender_name == "Bob"
        # Nothing was posted in the space, so there is no post to answer under.
        assert commands[0].message_ref is None

        assert await adapter.consumer._handle_interaction_event(payload, "evt-q")
        assert len(commands) == 1

    @pytest.mark.asyncio
    async def test_bot_own_messages_ignored(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        called = False

        async def on_message(msg: InboundMessage) -> None:
            nonlocal called
            called = True

        adapter.consumer.set_callbacks(on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1"},
            "message": {
                "name": "spaces/SPACE1/messages/MSG101",
                "text": "echo from bot",
                "sender": {"name": "users/app", "type": "BOT"},
            },
        }

        success = await adapter.consumer._handle_interaction_event(payload, "evt-3")
        assert success is True
        assert called is False

    @pytest.mark.asyncio
    async def test_command_parsing_exclamation(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        cmd_event: InboundCommand | None = None

        async def on_command(cmd: InboundCommand) -> None:
            nonlocal cmd_event
            cmd_event = cmd

        adapter.consumer.set_callbacks(on_command=on_command)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1"},
            "message": {
                "name": "spaces/SPACE1/messages/MSG102",
                "text": "!help me please",
                "sender": {"name": "users/U1", "displayName": "Bob", "type": "HUMAN"},
            },
        }

        await adapter.consumer._handle_chat_message_event(
            payload, "spaces/SPACE1", "channel_public", "General", "e4"
        )
        assert cmd_event is not None
        assert cmd_event.command == "help"
        assert cmd_event.args == "me please"


# ── 3. Deduplication (Interaction Event vs Workspace CloudEvent) ─────────────


class TestGoogleChatDeduplication:
    @pytest.mark.asyncio
    async def test_duplicate_message_processed_only_once(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        message_count = 0

        async def on_message(msg: InboundMessage) -> None:
            nonlocal message_count
            message_count += 1

        adapter.consumer.set_callbacks(on_message=on_message)
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/S1", "spaceType": "SPACE"}
        )

        # 1. Delivery via Chat App Interaction Event (@mention)
        interaction_payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/SHARED_MSG_001",
                "text": "@SwitchBot hello world",
                "argumentText": " hello world",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        await adapter.consumer._handle_interaction_event(
            interaction_payload, "evt-interact-1"
        )
        assert message_count == 1

        # 2. Delivery of the SAME message via Google Workspace Events CloudEvent
        cloud_event = _pubsub_cloud_event(
            "google.workspace.chat.message.v1.created",
            {
                "space": {"name": "spaces/S1"},
                "message": {
                    "name": "spaces/S1/messages/SHARED_MSG_001",
                    "text": "@SwitchBot hello world",
                    "sender": {
                        "name": "users/U1",
                        "displayName": "Alice",
                        "type": "HUMAN",
                    },
                },
            },
            "ce-unique-999",
        )
        assert await _deliver_pubsub(adapter, cloud_event)

        # Second delivery should be deduplicated and dropped!
        assert message_count == 1


# ── 4. Pub/Sub Ack-After-Write, No-Ack on Failure & Lease Safety ─────────────


class TestGoogleChatPubSubAckAndLeaseSafety:
    @pytest.mark.asyncio
    async def test_ack_after_write_succeeds(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.acknowledge_pubsub_messages = AsyncMock()

        called = False

        async def on_message(msg: InboundMessage) -> None:
            nonlocal called
            called = True

        adapter.consumer.set_callbacks(on_message=on_message)

        body = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M1",
                "text": "test",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        raw_b64 = base64.b64encode(json.dumps(body).encode()).decode()
        msg_item = {"data": raw_b64, "messageId": "msg-id-1"}

        await adapter.consumer._process_single_pubsub_message("ack-123", msg_item)

        assert called is True
        adapter.client.acknowledge_pubsub_messages.assert_called_once_with(
            TEST_PROJECT_ID,
            TEST_SUBSCRIPTION_ID,
            ["ack-123"],
        )

    @pytest.mark.asyncio
    async def test_a_handler_that_fails_leaves_the_event_to_be_delivered_again(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.acknowledge_pubsub_messages = AsyncMock()
        heard: list[str] = []
        failures = [RuntimeError("Database transport down!")]

        async def on_message(msg: InboundMessage) -> None:
            if failures:
                raise failures.pop()
            heard.append(msg.content)

        adapter.consumer.set_callbacks(on_message=on_message)

        body = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M2",
                "text": "test",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        raw_b64 = base64.b64encode(json.dumps(body).encode()).decode()
        msg_item = {"data": raw_b64, "messageId": "msg-id-2"}

        await adapter.consumer._process_single_pubsub_message("ack-456", msg_item)
        adapter.client.acknowledge_pubsub_messages.assert_not_called()

        # Pub/Sub delivers what was not acked again, and this time it lands.
        await adapter.consumer._process_single_pubsub_message("ack-457", msg_item)
        assert heard == ["test"]
        adapter.client.acknowledge_pubsub_messages.assert_called_once_with(
            TEST_PROJECT_ID, TEST_SUBSCRIPTION_ID, ["ack-457"]
        )

    @pytest.mark.asyncio
    async def test_an_event_that_keeps_failing_is_given_up_on_and_said_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.acknowledge_pubsub_messages = AsyncMock()
        on_message = AsyncMock(side_effect=RuntimeError("never works"))
        adapter.consumer.set_callbacks(on_message=on_message)
        body = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/POISON",
                "text": "test",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        msg_item = {
            "data": base64.b64encode(json.dumps(body).encode()).decode(),
            "messageId": "msg-poison",
        }

        for _ in range(MAX_HANDLER_ATTEMPTS - 1):
            await adapter.consumer._process_single_pubsub_message("ack", msg_item)
        adapter.client.acknowledge_pubsub_messages.assert_not_called()

        await adapter.consumer._process_single_pubsub_message("ack-last", msg_item)

        assert on_message.await_count == MAX_HANDLER_ATTEMPTS
        adapter.client.acknowledge_pubsub_messages.assert_called_once()
        assert any(
            r.levelname == "ERROR"
            and "spaces/S1/messages/POISON" in r.getMessage()
            and "giving up" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_a_claim_another_pod_never_finished_is_handled_again(self) -> None:
        """A pod that stopped part way leaves a receipt that was never marked
        handled. The next pod handles the event; one marked handled is a
        duplicate."""
        receipts: dict[str, MagicMock] = {}
        store = MagicMock()

        async def claim(session: Any, *, platform: str, external_event_id: str) -> Any:
            if external_event_id in receipts:
                return None
            receipts[external_event_id] = MagicMock(
                id=f"receipt-{len(receipts)}",
                handled_at=None,
                received_at=datetime.now(UTC),
            )
            return receipts[external_event_id]

        async def find(session: Any, *, platform: str, external_event_id: str) -> Any:
            return receipts.get(external_event_id)

        async def mark_handled(session: Any, *, receipt_id: str) -> None:
            for receipt in receipts.values():
                if receipt.id == receipt_id:
                    receipt.handled_at = "now"

        store.claim = AsyncMock(side_effect=claim)
        store.find = AsyncMock(side_effect=find)
        store.mark_handled = AsyncMock(side_effect=mark_handled)
        store.prune = AsyncMock()
        session_factory = MagicMock()
        session_factory.return_value.__aenter__.return_value = AsyncMock()

        def pod(on_message: Any) -> GoogleChatAdapter:
            adapter = GoogleChatAdapter(_make_config())
            adapter.consumer.receipt_store = store
            adapter.set_tenant_id("tenant-1")
            adapter.set_bridge_id("bridge-1")
            adapter.set_session_factory(session_factory)
            adapter.consumer.set_callbacks(on_message=on_message)
            return adapter

        message = _pubsub_cloud_event(
            "google.workspace.chat.message.v1.created",
            {
                "message": {
                    "name": "spaces/S1/messages/M1",
                    "text": "hello",
                    "space": {"name": "spaces/S1", "spaceType": "SPACE"},
                    "sender": {"name": "users/U1", "displayName": "A", "type": "HUMAN"},
                }
            },
            "ce-1",
        )

        async def stopped_part_way(msg: InboundMessage) -> None:
            raise asyncio.CancelledError

        pod_a = pod(stopped_part_way)
        with pytest.raises(asyncio.CancelledError):
            await pod_a.consumer._process_single_pubsub_message("ack-a", message)
        assert [r.handled_at for r in receipts.values()] == [None]

        # So soon after the claim its owner may still be at work: the next
        # pod leaves the delivery unacked instead of handling it alongside.
        heard = AsyncMock()
        pod_b = pod(heard)
        assert not await _deliver_pubsub(pod_b, message)
        heard.assert_not_awaited()

        for receipt in receipts.values():
            receipt.received_at = datetime.now(UTC) - timedelta(minutes=10)
        assert await _deliver_pubsub(pod_b, message)
        heard.assert_awaited_once()
        assert [r.handled_at for r in receipts.values()] == ["now"]

        assert await _deliver_pubsub(pod_b, message)
        heard.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_event_handled_but_not_recorded_is_not_handled_twice(
        self,
    ) -> None:
        """The completion write can fail after the work is done. The delivery
        stays unacked and the next one only writes the completion."""
        receipt = MagicMock(id="r1", handled_at=None, received_at=datetime.now(UTC))
        store = MagicMock()
        store.claim = AsyncMock(side_effect=[receipt, None, None])
        store.find = AsyncMock(return_value=receipt)
        writes = [RuntimeError("database away"), None]

        async def mark_handled(session: Any, *, receipt_id: str) -> None:
            outcome = writes.pop(0)
            if outcome is not None:
                raise outcome
            receipt.handled_at = "now"

        store.mark_handled = AsyncMock(side_effect=mark_handled)
        store.prune = AsyncMock()
        session_factory = MagicMock()
        session_factory.return_value.__aenter__.return_value = AsyncMock()

        adapter = GoogleChatAdapter(_make_config())
        adapter.consumer.receipt_store = store
        adapter.set_tenant_id("tenant-1")
        adapter.set_bridge_id("bridge-1")
        adapter.set_session_factory(session_factory)
        work = AsyncMock()

        assert not await adapter.consumer._handle_claimed("k1", work)
        work.assert_awaited_once()
        assert await adapter.consumer._handle_claimed("k1", work)
        work.assert_awaited_once()
        assert receipt.handled_at == "now"
        assert await adapter.consumer._handle_claimed("k1", work)
        work.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_event_given_up_on_is_recorded_so_nobody_runs_it_again(
        self,
    ) -> None:
        receipt = MagicMock(id="r1", handled_at=None, received_at=datetime.now(UTC))
        store = MagicMock()
        store.claim = AsyncMock(side_effect=[receipt] + [None] * 10)
        store.find = AsyncMock(return_value=receipt)

        async def mark_handled(session: Any, *, receipt_id: str) -> None:
            receipt.handled_at = "now"

        store.mark_handled = AsyncMock(side_effect=mark_handled)
        store.prune = AsyncMock()
        session_factory = MagicMock()
        session_factory.return_value.__aenter__.return_value = AsyncMock()

        adapter = GoogleChatAdapter(_make_config())
        adapter.consumer.receipt_store = store
        adapter.set_tenant_id("tenant-1")
        adapter.set_bridge_id("bridge-1")
        adapter.set_session_factory(session_factory)
        work = AsyncMock(side_effect=RuntimeError("always fails"))

        # Its own failed claim is retried at once, with no wait for it to age.
        results = [await adapter.consumer._handle_claimed("k1", work) for _ in range(5)]
        assert results == [False, False, False, False, True]
        assert work.await_count == 5
        assert receipt.handled_at == "now"

        assert await adapter.consumer._handle_claimed("k1", work)
        assert work.await_count == 5

    @pytest.mark.asyncio
    async def test_failed_message_fetch_is_left_for_redelivery(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.acknowledge_pubsub_messages = AsyncMock()
        adapter.client.get_message = AsyncMock(
            side_effect=BridgeOperationError("503 backend unavailable")
        )
        on_message = AsyncMock()
        adapter.consumer.set_callbacks(on_message=on_message)

        body = {
            "specversion": "1.0",
            "id": "ce-fetch-1",
            "type": "google.workspace.chat.message.v1.created",
            "data": {"message": {"name": "spaces/S1/messages/NAME_ONLY"}},
        }
        raw_b64 = base64.b64encode(json.dumps(body).encode()).decode()
        await adapter.consumer._process_single_pubsub_message(
            "ack-fetch", {"data": raw_b64, "messageId": "msg-fetch"}
        )
        adapter.client.acknowledge_pubsub_messages.assert_not_called()
        on_message.assert_not_called()

        # The redelivery is not mistaken for a duplicate.
        adapter.client.get_message = AsyncMock(
            return_value={
                "name": "spaces/S1/messages/NAME_ONLY",
                "text": "hello",
                "space": {"name": "spaces/S1", "spaceType": "SPACE"},
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            }
        )
        await adapter.consumer._process_single_pubsub_message(
            "ack-fetch-2", {"data": raw_b64, "messageId": "msg-fetch"}
        )
        on_message.assert_called_once()
        adapter.client.acknowledge_pubsub_messages.assert_called_once()

    @pytest.mark.asyncio
    async def test_whole_batch_deadline_extended_on_pull(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        consumer = adapter.consumer
        extended: list[list[str]] = []
        seen_inflight: list[set[str]] = []

        async def pull(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            consumer._running = False
            return [
                {"ackId": "a1", "message": {}},
                {"ackId": "a2", "message": {}},
                {"ackId": "a3", "message": {}},
            ]

        async def modify(
            project: str, sub: str, ack_ids: list[str], **kwargs: Any
        ) -> None:
            extended.append(list(ack_ids))

        async def process(ack_id: str, message: dict[str, Any]) -> None:
            seen_inflight.append(set(consumer._inflight_ack_ids))

        adapter.client.pull_pubsub_messages = AsyncMock(side_effect=pull)
        adapter.client.modify_ack_deadline = AsyncMock(side_effect=modify)
        consumer._process_single_pubsub_message = process  # type: ignore[method-assign]
        consumer._running = True
        await consumer._pull_loop()

        assert extended == [["a1", "a2", "a3"]]
        # Messages still waiting their turn stay under the extender.
        assert seen_inflight[0] == {"a1", "a2", "a3"}
        assert seen_inflight[2] == {"a3"}
        assert consumer._inflight_ack_ids == set()

    @pytest.mark.asyncio
    async def test_keeps_quiet_unless_listening_lease_safety(self) -> None:
        cfg = _make_config()
        adapter = GoogleChatAdapter(cfg)
        adapter.consumer.start = MagicMock()
        adapter.workspace_events_mgr.start = MagicMock()

        # Quiet pod (listening = False)
        adapter.set_listening(False)
        await adapter.start(
            on_message=AsyncMock(),
            on_command=AsyncMock(),
            on_agent_joined=AsyncMock(),
            on_user_joined=AsyncMock(),
            on_app_joined=AsyncMock(),
        )
        adapter.consumer.start.assert_not_called()
        adapter.workspace_events_mgr.start.assert_not_called()

        # Active pod (listening = True)
        adapter.set_listening(True)
        await adapter.start(
            on_message=AsyncMock(),
            on_command=AsyncMock(),
            on_agent_joined=AsyncMock(),
            on_user_joined=AsyncMock(),
            on_app_joined=AsyncMock(),
        )
        adapter.consumer.start.assert_called_once()
        adapter.workspace_events_mgr.start.assert_called_once()

        await adapter.stop()


# ── 5. Attachments Inbound & Outbound ─────────────────────────────────────────


class TestGoogleChatAttachments:
    @pytest.mark.asyncio
    async def test_native_inbound_attachment_download(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.download_media = AsyncMock(return_value=b"file content bytes")

        received_msg: InboundMessage | None = None

        async def on_message(msg: InboundMessage) -> None:
            nonlocal received_msg
            received_msg = msg

        adapter.consumer.set_callbacks(on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/ATT_MSG",
                "text": "here is a file",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
                "attachment": [
                    {
                        "contentName": "report.pdf",
                        "contentType": "application/pdf",
                        "attachmentDataRef": {
                            "resourceName": "spaces/S1/messages/ATT_MSG/attachments/1"
                        },
                    }
                ],
            },
        }

        await adapter.consumer._handle_interaction_event(payload, "evt-att-1")
        assert received_msg is not None
        assert len(received_msg.attachments) == 1
        assert received_msg.attachments[0].filename == "report.pdf"
        assert received_msg.attachments[0].data == b"file content bytes"

    @pytest.mark.asyncio
    async def test_oversized_inbound_attachment_refusal(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.consumer.max_attachment_bytes = 1000
        adapter.client.download_media = AsyncMock(
            side_effect=ValueError("Attachment exceeds maximum allowed size")
        )

        received_msg: InboundMessage | None = None

        async def on_message(msg: InboundMessage) -> None:
            nonlocal received_msg
            received_msg = msg

        adapter.consumer.set_callbacks(on_message=on_message)

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/BIG_MSG",
                "text": "huge file",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
                "attachment": [
                    {
                        "contentName": "huge.zip",
                        "contentType": "application/zip",
                        "attachmentDataRef": {
                            "resourceName": "spaces/S1/messages/BIG_MSG/attachments/1"
                        },
                    }
                ],
            },
        }

        await adapter.consumer._handle_interaction_event(payload, "evt-att-2")
        assert received_msg is not None
        assert len(received_msg.attachments) == 0
        assert len(received_msg.attachment_failures) == 1
        assert received_msg.attachment_failures[0].filename == "huge.zip"
        assert "exceeds maximum" in received_msg.attachment_failures[0].reason

    @pytest.mark.asyncio
    async def test_outbound_attachment_is_disclosed_not_dropped(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_1"}
        )

        ref = await adapter.send_attachments(
            channel_id="spaces/S1",
            sender_name="Scout",
            files=[
                OutboundAttachment(
                    filename="analysis.csv", mimetype="text/csv", data=b"a,b\n1,2"
                )
            ],
            caption="Here are the results",
        )

        assert ref == "spaces/S1/messages/OUT_1"
        text_sent = adapter.client.create_message.call_args[1]["text"]
        assert "Here are the results" in text_sent
        assert (
            "📎 analysis.csv (7 bytes) wasn't sent to Google Chat. It's in the Switch room."
            in text_sent
        )

    @pytest.mark.asyncio
    async def test_several_files_of_one_send_are_one_notice(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_3"}
        )

        await adapter.send_attachments(
            channel_id="spaces/S1",
            sender_name="Scout",
            files=[
                OutboundAttachment(filename="a.csv", mimetype="text/csv", data=b"1"),
                OutboundAttachment(filename="b.csv", mimetype="text/csv", data=b"22"),
            ],
        )

        adapter.client.create_message.assert_awaited_once()
        text_sent = adapter.client.create_message.call_args[1]["text"]
        assert (
            "2 files weren't sent to Google Chat: a.csv (1 bytes), b.csv (2 bytes)"
            in (text_sent)
        )

    @pytest.mark.asyncio
    async def test_an_unrelayed_filename_cannot_mention_anyone(self) -> None:
        """The filename is the sender's text: an `@` in it stays legible but
        resolves to nobody, as in an agent's name."""
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_2"}
        )

        await adapter.send_unrelayed_attachment(
            "spaces/S1",
            "Scout",
            "@all-hands.csv",
            12,
            caption=None,
            thread_root_id=None,
        )

        text_sent = adapter.client.create_message.call_args[1]["text"]
        assert "📎 @\u200ball-hands.csv (12 bytes) wasn't sent" in text_sent


# ── 6. Formatting, Threading & Message Splitting ─────────────────────────────


class TestGoogleChatFormattingAndThreading:
    def test_markdown_is_sent_as_written_for_google_chat_to_draw(self) -> None:
        md = "This is **bold**, this is ~~strike~~, and [Google](https://google.com). Code: `inline` and ```\nblock\n```"

        assert GoogleChatAdapter(_make_config()).translate_outbound(md) == md

    @pytest.mark.asyncio
    async def test_a_raw_mention_in_agent_text_notifies_nobody(self) -> None:
        # Google Chat resolves `<users/…>` from the text alone, and
        # `<users/all>` reaches everyone in the space.
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_1"}
        )

        await adapter.send_message(
            channel_id="spaces/S1",
            sender_name="Scout",
            content=adapter.translate_outbound(
                "FYI <users/all> and <users/123456> and [x](users/all)"
            ),
        )

        text_sent = adapter.client.create_message.call_args[1]["text"]
        assert "<users/" not in text_sent
        assert "<\u200busers/all>" in text_sent
        assert "<\u200busers/123456>" in text_sent

    @pytest.mark.asyncio
    async def test_a_refusal_part_way_through_a_long_message_says_so(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            side_effect=[
                {"name": "spaces/S1/messages/PART_1"},
                BridgeOperationError("Google Chat refused create_message"),
                {"name": "spaces/S1/messages/NOTICE"},
            ]
        )

        with pytest.raises(MessagePartlySent) as raised:
            await adapter.send_message(
                channel_id="spaces/S1",
                sender_name="Scout",
                content="\n".join("word " * 20 for _ in range(1000)),
                thread_root_id="spaces/S1/threads/T123",
            )

        partial = raised.value
        assert (partial.first_ref, partial.delivered) == (
            "spaces/S1/messages/PART_1",
            1,
        )
        notice = adapter.client.create_message.call_args_list[-1][1]
        assert notice["text"] == (
            f"*Only 1 of {partial.total} parts of this message could be delivered; "
            "Google Chat refused the rest.*"
        )
        assert notice["thread_name"] == "spaces/S1/threads/T123"

    def test_split_long_messages_preserves_code_fences(self) -> None:
        long_code = "```python\n" + ("x = 1\n" * 500) + "```"
        chunks = split_message_chunks(long_code, max_bytes=1000)
        assert len(chunks) > 1
        # Each chunk should end or close code blocks appropriately
        for chunk in chunks:
            assert len(chunk.encode("utf-8")) <= 1200
            # Ensure balanced ``` fences
            assert chunk.count("```") % 2 == 0

    @pytest.mark.timeout(10)
    def test_a_language_tag_longer_than_a_chunk_is_not_reopened(self) -> None:
        # Reopening the fence with the whole tag left no room for the code, and
        # the splitter never returned.
        text = "```" + "a" * 5000 + "\nbody\n```"

        chunks = split_message_chunks(text, max_bytes=4096)

        assert all(len(c.encode("utf-8")) <= 4096 for c in chunks)
        assert all(c.startswith("```\n") for c in chunks[1:])
        assert "".join(chunks).count("a") == 5000
        assert chunks[-1].endswith("body\n```")

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("max_bytes", [8, 30, 1000])
    def test_multibyte_text_is_split_within_the_limit(self, max_bytes: int) -> None:
        # Every pass takes at least one character, however small the budget.
        text = "\U0001f600" * 3000

        chunks = split_message_chunks(text, max_bytes=max_bytes)

        assert "".join(chunks) == text
        if max_bytes > 10:
            assert all(len(c.encode("utf-8")) <= max_bytes for c in chunks)

    @pytest.mark.asyncio
    async def test_thread_reply_threading_parameters(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/REPLY_1"}
        )

        await adapter.send_message(
            channel_id="spaces/S1",
            sender_name="Scout",
            content="Replying to thread",
            thread_root_id="spaces/S1/threads/T123",
        )

        adapter.client.create_message.assert_called_once_with(
            space_id="spaces/S1",
            text="**Scout**: Replying to thread",
            thread_name="spaces/S1/threads/T123",
            line_breaks_kept=True,
        )

    @pytest.mark.asyncio
    async def test_a_reply_under_a_message_goes_to_that_message_s_thread(
        self,
    ) -> None:
        """Core names a thread by its root message; Chat wants the thread."""
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/T123.R1"}
        )
        adapter.client.get_message = AsyncMock()

        await adapter.send_message(
            channel_id="spaces/S1",
            sender_name="Scout",
            content="Replying",
            thread_root_id="spaces/S1/messages/T123.T123",
        )

        assert (
            adapter.client.create_message.call_args.kwargs["thread_name"]
            == "spaces/S1/threads/T123"
        )
        adapter.client.get_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_root_message_of_another_shape_is_asked_for_its_thread(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/x"}
        )
        adapter.client.get_message = AsyncMock(
            return_value={"thread": {"name": "spaces/S1/threads/T9"}}
        )

        await adapter.send_message(
            channel_id="spaces/S1",
            sender_name="Scout",
            content="Replying",
            thread_root_id="spaces/S1/messages/client-custom-id",
        )

        adapter.client.get_message.assert_awaited_once_with(
            "spaces/S1/messages/client-custom-id"
        )
        assert (
            adapter.client.create_message.call_args.kwargs["thread_name"]
            == "spaces/S1/threads/T9"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content",
        [
            "# Plan",
            "- one\n- two",
            "| a | b |\n|---|---|\n| 1 | 2 |",
            "```\nx\n```",
            "> quoted",
            "1. first",
        ],
    )
    async def test_a_message_that_opens_with_a_block_keeps_it_on_its_own_line(
        self, content: str
    ) -> None:
        """Behind the agent's name on one line, a heading shows its hashes and
        a table its pipes."""
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/T.T"}
        )

        await adapter.send_message("spaces/S1", "Scout", content)

        # The list's lines carry the hard break the adapter keeps them with.
        assert adapter.client.create_message.call_args.kwargs["text"] == (
            f"**Scout**:\n\n{keep_line_breaks(content)}"
        )

    @pytest.mark.asyncio
    async def test_channel_creation_unsupported(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        with pytest.raises(ChannelCreationUnsupported):
            await adapter.create_channel("new-space", "topic")


# ── 7. Cards v2 Approvals & Interactions ─────────────────────────────────────


class TestGoogleChatCardsV2AndInteractions:
    @pytest.mark.asyncio
    async def test_post_rich_turn_activity_and_request_card(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/CARD_1"}
        )

        turn = TurnUpsert(
            type="turn.upsert", turn_id="turn-1", status="running", command_id=None
        )
        activity = TurnActivity(items=[], turn=turn, elapsed_seconds=12.5)

        ref = await adapter.post_rich("spaces/S1", "Scout", activity)
        assert ref == "spaces/S1/messages/CARD_1"
        call_kwargs = adapter.client.create_message.call_args[1]
        cards = call_kwargs["cards_v2"]
        assert len(cards) == 1
        assert cards[0]["card"]["header"]["title"] == "Scout"

        # Approval Card
        req = SnapshotRequest(
            request_id="req-1",
            turn_id="turn-1",
            revision=1,
            state="open",
            content=ApprovalContent(
                kind="approval",
                title="Run shell command?",
                detail="rm -rf /tmp/test",
                options=[
                    ApprovalOption(
                        option_id="opt-allow", label="Allow", decision="accept"
                    ),
                    ApprovalOption(
                        option_id="opt-deny", label="Deny", decision="decline"
                    ),
                ],
            ),
            expires_at=None,
            result=None,
            decided_by=None,
        )
        card = RequestCard(
            request=req, reference=RequestReference(token="tok-secret", handle="a1")
        )
        ref2 = await adapter.post_rich("spaces/S1", "Scout", card)
        assert ref2 == "spaces/S1/messages/CARD_1"

    @pytest.mark.asyncio
    async def test_card_click_is_handed_to_core_without_settling(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.patch_message = AsyncMock(return_value={})

        interactions: list[InboundInteraction] = []

        async def on_interaction(inter: InboundInteraction) -> None:
            interactions.append(inter)

        adapter.consumer.set_callbacks(on_interaction=on_interaction)

        def press(action_id: str) -> dict[str, Any]:
            return {
                "type": "CARD_CLICKED",
                "space": {"name": "spaces/S1"},
                "user": {"name": "users/U1", "displayName": "Alice"},
                "message": {"name": "spaces/S1/messages/CARD_MSG"},
                "action": {
                    "parameters": [
                        {"key": "token", "value": "token-xyz-1"},
                        {"key": "action_id", "value": action_id},
                    ]
                },
            }

        payload = press("switch:request-option:1")
        assert await adapter.consumer._handle_interaction_event(payload, "evt-card-1")
        assert len(interactions) == 1
        assert interactions[0].value == "token-xyz-1"
        assert interactions[0].action_id == "switch:request-option:1"
        # Core redraws the card through update_rich when it accepts the answer.
        adapter.client.patch_message.assert_not_called()

        # A redelivery of the same Pub/Sub message is dropped.
        assert await adapter.consumer._handle_interaction_event(payload, "evt-card-1")
        assert len(interactions) == 1

        # A second press with the same token (e.g. after core refused the first)
        # still reaches core, and so does the Stop button.
        await adapter.consumer._handle_interaction_event(payload, "evt-card-2")
        await adapter.consumer._handle_interaction_event(
            press("switch:turn-interrupt"), "evt-card-3"
        )
        assert [i.action_id for i in interactions] == [
            "switch:request-option:1",
            "switch:request-option:1",
            "switch:turn-interrupt",
        ]
        adapter.client.patch_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_free_text_question_fallback(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/CARD_Q"}
        )

        req = SnapshotRequest(
            request_id="req-q1",
            turn_id="turn-1",
            revision=1,
            state="open",
            content=QuestionsContent(
                kind="questions",
                title="Input Needed",
                questions=[
                    Question(
                        question_id="q1",
                        title="Database Host",
                        prompt="Please provide the database host address:",
                        options=[],
                        multi_select=False,
                        allow_custom_answer=True,
                    )
                ],
            ),
            expires_at=None,
            result=None,
            decided_by=None,
        )
        card = RequestCard(
            request=req, reference=RequestReference(token="tok-q", handle="qhandle")
        )
        await adapter.post_rich("spaces/S1", "Scout", card)

        call_kwargs = adapter.client.create_message.call_args[1]
        sections = call_kwargs["cards_v2"][0]["card"]["sections"]
        widgets = sections[0]["widgets"]
        text_paragraphs = [
            w["textParagraph"]["text"] for w in widgets if "textParagraph" in w
        ]
        assert [w["textInput"]["name"] for w in widgets if "textInput" in w] == [
            "q1_text"
        ]
        assert text_paragraphs[-1] == (
            '<i>Or reply in this thread, mentioning the Switch app first in a space: <b>qhandle "your answer"</b></i>'
        )


# ── 8. Workspace Events Subscriptions Lifecycle ──────────────────────────────


class TestGoogleChatWorkspaceEventsLifecycle:
    @pytest.mark.asyncio
    async def test_subscription_creation_and_proactive_renewal(self) -> None:
        cfg = _make_config(
            user_client_id="user-cid",
            user_client_secret="user-sec",
            user_refresh_token="user-ref",
        )
        adapter = GoogleChatAdapter(cfg)
        answers = [
            httpx.Response(
                200,
                json=_operation(
                    _subscription(
                        "subscriptions/sub-12345",
                        "spaces/SPACE_XYZ",
                        expireTime="2026-11-02T16:00:00Z",
                    )
                ),
            ),
            httpx.Response(
                200,
                json=_operation(
                    _subscription(
                        "subscriptions/sub-12345",
                        "spaces/SPACE_XYZ",
                        expireTime="2026-11-02T20:00:00Z",
                    )
                ),
            ),
        ]
        adapter.client._request = AsyncMock(side_effect=answers)  # type: ignore[method-assign]

        # 1. Ensure space subscription
        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/SPACE_XYZ")
        made = adapter.workspace_events_mgr.active_subscriptions["spaces/SPACE_XYZ"]
        assert made.subscription_name == "subscriptions/sub-12345"
        created = adapter.client._request.call_args_list[0]
        assert created.args == (
            "POST",
            f"{adapter.client.workspace_events_api_base}/subscriptions",
        )
        assert created.kwargs["json_data"]["notificationEndpoint"] == {
            "pubsubTopic": TEST_TOPIC_PATH
        }

        # 2. Proactive renewal: artificially set expires_at close to now
        sub = adapter.workspace_events_mgr.active_subscriptions["spaces/SPACE_XYZ"]
        sub.expires_at = 100.0  # Expiring soon relative to current time
        await adapter.workspace_events_mgr.renew_expiring_subscriptions()
        renewed = adapter.client._request.call_args_list[1]
        assert renewed.args == (
            "PATCH",
            f"{adapter.client.workspace_events_api_base}/subscriptions/sub-12345",
        )
        assert renewed.kwargs["json_data"] == {"ttl": "14400s"}
        assert sub.expires_at == datetime(2026, 11, 2, 20, tzinfo=UTC).timestamp()

    @pytest.mark.asyncio
    async def test_subscription_adoption_and_reconciliation_on_startup_and_handoff(
        self,
    ) -> None:
        cfg = _make_config(
            user_client_id="user-cid",
            user_client_secret="user-sec",
            user_refresh_token="user-ref",
        )
        pod_b = GoogleChatAdapter(cfg)
        pod_b.client.list_workspace_events_subscriptions = AsyncMock(
            return_value=[
                _subscription("subscriptions/existing-sub-1", "spaces/SPACE_1")
            ]
        )
        pod_b.client.list_spaces = AsyncMock(
            return_value=[
                {"name": "spaces/SPACE_1"},
                {"name": "spaces/SPACE_2"},
            ]
        )
        pod_b.client.create_workspace_events_subscription = AsyncMock(
            return_value=_subscription("subscriptions/new-sub-2", "spaces/SPACE_2")
        )

        # 1. On startup / lease acquisition, reconcile existing subscriptions and joined spaces
        await pod_b.workspace_events_mgr.reconcile_subscriptions()

        # SPACE_1 was adopted from existing subscriptions, so create was NOT called for it
        assert "spaces/SPACE_1" in pod_b.workspace_events_mgr.active_subscriptions
        assert (
            pod_b.workspace_events_mgr.active_subscriptions[
                "spaces/SPACE_1"
            ].subscription_name
            == "subscriptions/existing-sub-1"
        )

        # SPACE_2 was missing a subscription, so create WAS called for it
        assert "spaces/SPACE_2" in pod_b.workspace_events_mgr.active_subscriptions
        assert (
            pod_b.workspace_events_mgr.active_subscriptions[
                "spaces/SPACE_2"
            ].subscription_name
            == "subscriptions/new-sub-2"
        )
        pod_b.client.create_workspace_events_subscription.assert_called_once_with(
            "spaces/SPACE_2",
            TEST_TOPIC_PATH,
            include_resource=True,
        )

        # 2. Database channels passed via ensure_channel_subscriptions
        pod_b.set_listening(True)
        pod_b.client.create_workspace_events_subscription.reset_mock()
        pod_b.client.create_workspace_events_subscription.return_value = _subscription(
            "subscriptions/new-sub-3", "spaces/SPACE_3"
        )
        await pod_b.ensure_channel_subscriptions([("spaces/SPACE_3", "channel_public")])
        assert "spaces/SPACE_3" in pod_b.workspace_events_mgr.active_subscriptions
        pod_b.client.create_workspace_events_subscription.assert_called_once_with(
            "spaces/SPACE_3",
            TEST_TOPIC_PATH,
            include_resource=True,
        )


# ── 9. Multi-Pod Lease Handoff Simulation ────────────────────────────────────


class TestGoogleChatMultiPodLeaseHandoff:
    @pytest.mark.asyncio
    async def test_lease_handoff_between_pods_no_duplicates(self) -> None:
        cfg = _make_config()
        pod_a = GoogleChatAdapter(cfg)
        pod_b = GoogleChatAdapter(cfg)

        dispatched_messages: list[str] = []

        async def record_message(msg: InboundMessage) -> None:
            dispatched_messages.append(msg.message_ref)

        pod_a.consumer.set_callbacks(on_message=record_message)
        pod_b.consumer.set_callbacks(on_message=record_message)

        # Pod A holds the lease initially
        pod_a.set_listening(True)
        pod_b.set_listening(False)

        await pod_a.start(
            record_message, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
        )
        await pod_b.start(
            record_message, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
        )

        # Pod A receives and processes a message
        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M_HANDOFF_1",
                "text": "first turn",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        await pod_a.consumer._handle_interaction_event(payload, "evt-h1")
        assert dispatched_messages == ["spaces/S1/messages/M_HANDOFF_1"]

        # Handoff: Pod A loses lease and stops, Pod B acquires lease and starts listening
        await pod_a.stop()
        pod_b.set_listening(True)
        pod_b.consumer.start()

        # New message arrives at Pod B
        payload2 = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M_HANDOFF_2",
                "text": "second turn",
                "sender": {"name": "users/U2", "displayName": "Bob", "type": "HUMAN"},
            },
        }
        await pod_b.consumer._handle_interaction_event(payload2, "evt-h2")
        assert dispatched_messages == [
            "spaces/S1/messages/M_HANDOFF_1",
            "spaces/S1/messages/M_HANDOFF_2",
        ]

        await pod_b.stop()

    @pytest.mark.asyncio
    async def test_lease_handoff_with_shared_receipt_store_prevents_duplicate(
        self,
    ) -> None:
        cfg = _make_config()
        pod_a = GoogleChatAdapter(cfg)
        pod_b = GoogleChatAdapter(cfg)

        # Shared MessagingEventReceiptStore between pods
        shared_claimed_receipts: set[str] = set()
        mock_receipt_store = MagicMock()

        async def fake_claim(
            session: Any, *, platform: str, external_event_id: str
        ) -> Any:
            key = f"{platform}:{external_event_id}"
            if key in shared_claimed_receipts:
                return None
            shared_claimed_receipts.add(key)
            receipt = MagicMock()
            receipt.id = f"rcpt-{uuid.uuid4().hex[:8]}"
            return receipt

        async def fake_find(
            session: Any, *, platform: str, external_event_id: str
        ) -> Any:
            return MagicMock(id="rcpt-taken", handled_at="handled")

        mock_receipt_store.claim = AsyncMock(side_effect=fake_claim)
        mock_receipt_store.find = AsyncMock(side_effect=fake_find)
        mock_receipt_store.mark_handled = AsyncMock()
        mock_receipt_store.prune = AsyncMock()

        pod_a.consumer.receipt_store = mock_receipt_store
        pod_b.consumer.receipt_store = mock_receipt_store

        fake_session_factory = MagicMock()
        fake_session = AsyncMock()
        fake_session_factory.return_value.__aenter__.return_value = fake_session

        pod_a.set_tenant_id("tenant-1")
        pod_a.set_bridge_id("bridge-1")
        pod_a.set_session_factory(fake_session_factory)
        pod_b.set_tenant_id("tenant-1")
        pod_b.set_bridge_id("bridge-1")
        pod_b.set_session_factory(fake_session_factory)
        pod_b.client.get_space = AsyncMock(
            return_value={"name": "spaces/S1", "spaceType": "SPACE"}
        )

        dispatched_messages: list[str] = []

        async def record_message(msg: InboundMessage) -> None:
            dispatched_messages.append(msg.message_ref)

        pod_a.consumer.set_callbacks(on_message=record_message)
        pod_b.consumer.set_callbacks(on_message=record_message)

        pod_a.set_listening(True)
        pod_b.set_listening(False)

        # 1. Pod A processes message M1
        payload1 = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M_HANDOFF_1",
                "text": "first turn",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        await pod_a.consumer._handle_interaction_event(payload1, "evt-1")
        assert dispatched_messages == ["spaces/S1/messages/M_HANDOFF_1"]
        mock_receipt_store.mark_handled.assert_called_once()

        # 2. Handover from Pod A to Pod B
        await pod_a.stop()
        pod_b.set_listening(True)
        pod_b.consumer.start()

        # 3. Pub/Sub redelivers M1 to Pod B after failover
        await pod_b.consumer._handle_interaction_event(payload1, "evt-1-retry")
        # Pod B claimed through shared receipt store, saw it was already taken, and dropped it!
        assert dispatched_messages == ["spaces/S1/messages/M_HANDOFF_1"]

        # 4. Workspace Events CloudEvent for M1 arrives at Pod B
        ce_message = _pubsub_cloud_event(
            "google.workspace.chat.message.v1.created",
            {
                "space": {"name": "spaces/S1"},
                "message": {
                    "name": "spaces/S1/messages/M_HANDOFF_1",
                    "text": "first turn",
                    "sender": {
                        "name": "users/U1",
                        "displayName": "Alice",
                        "type": "HUMAN",
                    },
                },
            },
            "ce-msg-1",
        )
        assert await _deliver_pubsub(pod_b, ce_message)
        # Still not dispatched again!
        assert dispatched_messages == ["spaces/S1/messages/M_HANDOFF_1"]

        # 5. Brand new message M2 arrives at Pod B
        payload2 = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1"},
            "message": {
                "name": "spaces/S1/messages/M_HANDOFF_2",
                "text": "second turn",
                "sender": {"name": "users/U2", "displayName": "Bob", "type": "HUMAN"},
            },
        }
        await pod_b.consumer._handle_interaction_event(payload2, "evt-2")
        assert dispatched_messages == [
            "spaces/S1/messages/M_HANDOFF_1",
            "spaces/S1/messages/M_HANDOFF_2",
        ]
        assert all(
            c.kwargs["external_event_id"].startswith("bridge-1:")
            for c in mock_receipt_store.claim.call_args_list
        )
        await pod_b.stop()


# ── Review follow-ups ────────────────────────────────────────────────────────

_BOT_MENTION = {
    "type": "USER_MENTION",
    "startIndex": 0,
    "length": 10,
    "userMention": {
        "user": {"name": "users/app", "displayName": "SwitchBot", "type": "BOT"},
        "type": "MENTION",
    },
}


class TestGoogleChatReviewFollowUps:
    def test_strip_bot_mention_leaves_other_mentions(self) -> None:
        text = "@SwitchBot @reviewer-agent please check"
        assert (
            strip_bot_mention(text, None, [_BOT_MENTION])
            == "@reviewer-agent please check"
        )
        # Without an annotation for the app, nothing is cut.
        assert (
            strip_bot_mention("@reviewer-agent please check", None, [])
            == "@reviewer-agent please check"
        )
        # A mention mid-sentence leaves one space behind, not two.
        mid = dict(_BOT_MENTION, startIndex=3)
        assert strip_bot_mention("hi @SwitchBot there", None, [mid]) == "hi there"

    @pytest.mark.asyncio
    async def test_workspace_event_builds_the_same_message_as_interaction(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        received: list[InboundMessage] = []
        commands: list[InboundCommand] = []

        async def on_message(msg: InboundMessage) -> None:
            received.append(msg)

        async def on_command(cmd: InboundCommand) -> None:
            commands.append(cmd)

        adapter.consumer.set_callbacks(on_message=on_message, on_command=on_command)

        def event(name: str, text: str) -> dict[str, Any]:
            return _pubsub_cloud_event(
                "google.workspace.chat.message.v1.created",
                {
                    "message": {
                        "name": f"spaces/DM1/messages/{name}",
                        "text": text,
                        "annotations": [_BOT_MENTION],
                        "space": {
                            "name": "spaces/DM1",
                            "spaceType": "DIRECT_MESSAGE",
                            "displayName": "Alice",
                        },
                        "sender": {
                            "name": "users/U1",
                            "displayName": "Alice",
                            "type": "HUMAN",
                        },
                    }
                },
                f"ce-{name}",
            )

        await _deliver_pubsub(adapter, event("M1", "@SwitchBot hello there"))
        msg = received[0]
        assert msg.channel_type == "direct"
        assert msg.content == "hello there"
        assert msg.self_mention_token == "bot"
        assert msg.channel_name == "Alice"

        await _deliver_pubsub(adapter, event("M2", "@SwitchBot !status now"))
        assert commands[0].command == "status"
        assert commands[0].args == "now"
        assert commands[0].channel_type == "direct"

    @pytest.mark.asyncio
    async def test_retire_channel_leaves_as_app_and_fails_loud(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        calls: list[tuple[str, str]] = []

        async def ok(method: str, url: str, **kwargs: Any) -> httpx.Response:
            calls.append((method, url))
            return httpx.Response(200, json={})

        adapter.client._request = AsyncMock(side_effect=ok)  # type: ignore[method-assign]
        outcome = await adapter.retire_channel("spaces/S1")
        assert outcome.outcome == "left"
        assert calls == [
            ("DELETE", f"{adapter.client.chat_api_base}/spaces/S1/members/app")
        ]

        adapter.client._request = AsyncMock(  # type: ignore[method-assign]
            return_value=httpx.Response(
                403,
                json={"error": {"message": "forbidden", "status": "PERMISSION_DENIED"}},
            )
        )
        outcome = await adapter.retire_channel("spaces/S1")
        assert outcome.outcome != "left"

    @pytest.mark.asyncio
    async def test_get_channel_type_does_not_hide_failures(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/D", "spaceType": "DIRECT_MESSAGE"}
        )
        assert await adapter.get_channel_type("spaces/D") == "direct"

        adapter.client.get_space = AsyncMock(
            side_effect=BridgeOperationError("403 forbidden")
        )
        with pytest.raises(BridgeOperationError):
            await adapter.get_channel_type("spaces/UNKNOWN")
        # A space's kind does not change, so one already read is not asked for.
        assert await adapter.get_channel_type("spaces/D") == "direct"

    @pytest.mark.asyncio
    async def test_receipts_are_scoped_to_the_bridge(self) -> None:
        claimed: set[str] = set()
        store = MagicMock()

        async def fake_claim(
            session: Any, *, platform: str, external_event_id: str
        ) -> Any:
            if external_event_id in claimed:
                return None
            claimed.add(external_event_id)
            receipt = MagicMock()
            receipt.id = external_event_id
            return receipt

        store.claim = AsyncMock(side_effect=fake_claim)
        store.mark_handled = AsyncMock()
        store.prune = AsyncMock()
        session_factory = MagicMock()
        session_factory.return_value.__aenter__.return_value = AsyncMock()

        received: list[str] = []

        async def on_message(msg: InboundMessage) -> None:
            received.append(msg.message_ref or "")

        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1", "spaceType": "SPACE"},
            "message": {
                "name": "spaces/S1/messages/SHARED",
                "text": "hi",
                "sender": {"name": "users/U1", "displayName": "Alice", "type": "HUMAN"},
            },
        }
        for bridge_id in ("bridge-a", "bridge-b"):
            adapter = GoogleChatAdapter(_make_config())
            adapter.consumer.receipt_store = store
            adapter.set_tenant_id("tenant-1")
            adapter.set_bridge_id(bridge_id)
            adapter.set_session_factory(session_factory)
            adapter.consumer.set_callbacks(on_message=on_message)
            await adapter.consumer._handle_interaction_event(payload, "evt")

        assert received == ["spaces/S1/messages/SHARED"] * 2


# ── Refusals, rate limits and what a space lets Switch hear ──────────────────


def _answering(responses: list[httpx.Response]) -> GoogleChatClient:
    """A client whose HTTP calls are answered with `responses`, in order."""
    auth = MagicMock(spec=GoogleAuthManager)
    auth.get_service_account_token = AsyncMock(return_value="token")
    http = MagicMock(spec=GuardedAsyncClient)
    http.request = AsyncMock(side_effect=responses)
    return GoogleChatClient(auth, http_client=http)


def _google_error(status: int, code: str, **headers: str) -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": {"code": status, "status": code, "message": "no"}},
        headers=headers,
    )


class TestGoogleChatRefusals:
    @pytest.mark.asyncio
    async def test_a_throttled_post_is_sent_again_after_the_wait_asked_for(
        self,
    ) -> None:
        client = _answering(
            [
                _google_error(429, "RESOURCE_EXHAUSTED", **{"Retry-After": "2"}),
                httpx.Response(200, json={"name": "spaces/S1/messages/T.T"}),
            ]
        )
        with patch(
            "switch_core.bridges.collaboration.google_chat.client.asyncio.sleep",
            new=AsyncMock(),
        ) as slept:
            res = await client.create_message("spaces/S1", text="hi")

        assert res["name"] == "spaces/S1/messages/T.T"
        slept.assert_awaited_once_with(2.0)

    @pytest.mark.asyncio
    async def test_a_post_still_throttled_is_handed_back_to_be_posted_later(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client = _answering(
            [_google_error(429, "RESOURCE_EXHAUSTED", **{"Retry-After": "40"})] * 3
        )
        with (
            patch(
                "switch_core.bridges.collaboration.google_chat.client.asyncio.sleep",
                new=AsyncMock(),
            ),
            pytest.raises(PlatformThrottled) as raised,
        ):
            await adapter.send_message("spaces/S1", "", "hi")

        assert raised.value.retry_after == 40.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "code", "reachable"),
        [
            (403, "PERMISSION_DENIED", False),
            (404, "NOT_FOUND", False),
            (400, "INVALID_ARGUMENT", True),
        ],
    )
    async def test_a_post_google_chat_declines_is_reported_as_refused(
        self, status: int, code: str, reachable: bool
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client = _answering([_google_error(status, code)])

        with pytest.raises(PlatformRefused) as raised:
            await adapter.send_message("spaces/S1", "", "hi")

        assert raised.value.channel_reachable is reachable

    @pytest.mark.asyncio
    async def test_a_failure_on_google_s_side_is_not_a_refusal(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client = _answering([_google_error(503, "UNAVAILABLE")])

        with pytest.raises(GoogleChatRefused) as raised:
            await adapter.send_message("spaces/S1", "", "hi")

        assert GoogleChatAdapter.classify_refusal(raised.value) == "transient"

    def test_refusals_are_told_apart_for_retrying(self) -> None:
        def kind(status: int) -> str:
            return GoogleChatAdapter.classify_refusal(
                GoogleChatRefused("no", status=status)
            )

        assert kind(429) == "transient"
        assert kind(500) == "transient"
        assert kind(403) == "bounded"
        assert kind(404) == "bounded"
        assert kind(400) == "permanent"
        assert GoogleChatAdapter.classify_refusal(RuntimeError("?")) == "transient"

    def test_two_bridges_cannot_pull_one_subscription(self) -> None:
        short = GoogleChatAdapter.exclusive_resource(
            {"project_id": "p1", "subscription_id": "sub"}
        )
        full = GoogleChatAdapter.exclusive_resource(
            {"project_id": "other", "subscription_id": "projects/p1/subscriptions/sub"}
        )
        assert short == full
        assert short is not None and "projects/p1/subscriptions/sub" in short
        assert (
            GoogleChatAdapter.exclusive_resource(
                {"project_id": "p1", "subscription_id": "another"}
            )
            != short
        )


class TestGoogleChatMentionOnlySpaces:
    @pytest.mark.asyncio
    async def test_a_space_without_a_subscription_hears_only_mentions(self) -> None:
        adapter = GoogleChatAdapter(_make_config())  # no user OAuth
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/S1", "spaceType": "SPACE"}
        )

        assert await adapter.sees_only_replies_and_commands("spaces/S1") is True
        greeting = await adapter.agent_greeting("spaces/S1", "scout", "tag me")
        assert "mention the Switch app and @scout together" in greeting

    @pytest.mark.asyncio
    async def test_a_direct_chat_with_the_app_hears_everything(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE"}
        )

        assert await adapter.sees_only_replies_and_commands("spaces/DM1") is False
        assert await adapter.agent_greeting("spaces/DM1", "scout", "tag me") == "tag me"

    @pytest.mark.asyncio
    async def test_a_subscribed_space_hears_everything_until_google_refuses_it(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(
            _make_config(
                user_client_id="id", user_client_secret="s", user_refresh_token="r"
            )
        )
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/S1", "spaceType": "SPACE"}
        )
        adapter.client.create_workspace_events_subscription = AsyncMock(
            return_value={"name": "subscriptions/1"}
        )
        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S1")
        assert await adapter.sees_only_replies_and_commands("spaces/S1") is False
        assert await adapter.attention() is None

        adapter.client.create_workspace_events_subscription = AsyncMock(
            side_effect=BridgeOperationError("PERMISSION_DENIED (HTTP 403): no")
        )
        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S2")
        assert await adapter.sees_only_replies_and_commands("spaces/S2") is True
        attention = await adapter.attention()
        assert attention is not None
        assert "1 space" in attention and "PERMISSION_DENIED" in attention
