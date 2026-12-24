from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)
from switch_core.bridges.collaboration.webhook.adapter import (
    WebhookAdapter,
    WebhookConnectionConfig,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
)
from switch_core.gateway.collaborations import list_bridge_types
from switch_core.keys import Keyring
from tests.ownership import SoleOwner
from tests.switch_core.bridges.collaboration.test_lifecycle_tenant_binding import (
    _StubAdapter,
    _StubConfig,
)


def _service() -> CollaborationBridgeLifecycleService:
    """A service instance for exercising the adapter registry only.

    get_registered_types / get_config_schema touch just the in-memory
    registries populated by register_adapter, so the heavy collaborators are
    irrelevant here and passed as None. The config is not one of them: the
    shared callback listener is constructed up front, from it.
    """
    config = MagicMock()
    config.collaboration_callback_host = "127.0.0.1"
    config.collaboration_callback_port = 0
    config.keyring = Keyring.parse("test:" + "x" * 40, legacy_secret=None)
    return CollaborationBridgeLifecycleService(
        bridge_store=None,  # type: ignore[arg-type]
        external_user_store=None,  # type: ignore[arg-type]
        bridge_message_map_store=None,  # type: ignore[arg-type]
        room_store=None,  # type: ignore[arg-type]
        agent_store=None,  # type: ignore[arg-type]
        client_store=None,  # type: ignore[arg-type]
        client_lifecycle=None,  # type: ignore[arg-type]
        room_service=None,  # type: ignore[arg-type]
        provisioning=None,  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        config=config,
        client_factory=None,  # type: ignore[arg-type]
        session_activity_listener=None,  # type: ignore[arg-type]
        session_activity_service=None,  # type: ignore[arg-type]
        connections=None,  # type: ignore[arg-type]
        ownership=SoleOwner(),
        cursor_writer=SoleOwner.cursor_writer(None),
    )


def test_get_registered_types_lists_registered() -> None:
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter(
        "mattermost", MattermostAdapter, MattermostConnectionConfig
    )

    assert sorted(service.get_registered_types()) == ["mattermost", "slack"]


def test_discord_adapter_registers_with_expected_required_fields() -> None:
    service = _service()
    service.register_adapter("discord", DiscordAdapter, DiscordConnectionConfig)

    assert service.get_registered_types() == ["discord"]
    schema = service.get_config_schema("discord")
    # agent_roles is offered but not required: it needs Manage Roles and room
    # under Discord's 250-role cap, so a connection stays valid without it.
    # event_delivery is hidden (SkipJsonSchema): it is written by the install
    # flow, not chosen on the form.
    assert set(schema["properties"]) == {"bot_token", "guild_id", "agent_roles"}
    # bot_token is required on the form, which only creates a self-registered
    # bridge: it opens its own connection and receives nothing without one.
    # The model still accepts it absent for a shared-connection bridge (the
    # distributed app), which the install flow writes; the validator decides.
    assert set(schema["required"]) == {"bot_token", "guild_id"}
    DiscordConnectionConfig.model_validate(
        {"guild_id": "123", "event_delivery": "shared"}
    )
    with pytest.raises(PydanticValidationError, match="bot_token is required"):
        DiscordConnectionConfig.model_validate({"guild_id": "123"})


def test_telegram_adapter_registers_with_expected_required_fields() -> None:
    service = _service()
    service.register_adapter("telegram", TelegramAdapter, TelegramConnectionConfig)

    assert service.get_registered_types() == ["telegram"]
    schema = service.get_config_schema("telegram")
    # bot_username is required alongside the token because every t.me link the
    # bridge hands out is built from it, with no API call to fall back on.
    assert set(schema["properties"]) == {"bot_token", "bot_username"}
    assert set(schema["required"]) == {"bot_token", "bot_username"}


def test_webhook_adapter_registers_with_expected_required_fields() -> None:
    service = _service()
    service.register_adapter("webhook", WebhookAdapter, WebhookConnectionConfig)

    assert service.get_registered_types() == ["webhook"]
    schema = service.get_config_schema("webhook")
    assert set(schema["properties"]) == {
        "outbound_url",
        "signing_secret",
        "inbound_token",
    }
    assert set(schema["required"]) == {
        "outbound_url",
        "signing_secret",
        "inbound_token",
    }
    assert service.supports_channel_creation("webhook") is False


def test_get_config_schema_exposes_required_fields() -> None:
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)

    schema = service.get_config_schema("slack")

    # agent_usergroups is offered but not required: it needs a paid plan and an
    # admin-granted permission, so a connection stays valid without it.
    assert set(schema["properties"]) == {
        "bot_token",
        "app_token",
        "workspace_id",
        "home_workspace_id",
        "agent_usergroups",
    }
    # app_token is offered but not required by the schema: a bridge whose
    # events arrive over HTTP has none. What enforces it for a Socket Mode
    # bridge — which receives nothing at all without one — is the model
    # validator, not this form.
    assert set(schema["required"]) == {"bot_token", "workspace_id"}


@pytest.mark.parametrize(
    "flag",
    [
        "redraws_for_elapsed_time",
        "removes_finished_status",
        "removes_cleared_attention",
        "removes_answered_cards",
    ],
)
def test_an_adapter_that_cannot_edit_but_asks_for_edits_is_refused(flag: str) -> None:
    contradictory = type(
        "Contradictory", (_StubAdapter,), {"edits_messages": False, flag: True}
    )
    service = _service()

    with pytest.raises(ValueError, match=flag):
        service.register_adapter("contradictory", contradictory, _StubConfig)

    assert service.get_registered_types() == []


def test_an_adapter_that_cannot_edit_registers_on_its_own() -> None:
    uneditable = type("Uneditable", (_StubAdapter,), {"edits_messages": False})
    service = _service()

    service.register_adapter("uneditable", uneditable, _StubConfig)

    assert service.get_registered_types() == ["uneditable"]


def test_get_config_schema_unknown_type_raises() -> None:
    service = _service()
    with pytest.raises(ValueError, match="Unknown bridge type"):
        service.get_config_schema("does-not-exist")


# ── Channel-creation capability ──────────────────────────────────────────────


def test_only_telegram_cannot_create_channels() -> None:
    # A platform fact, not a preference. Telegram's Bot API has no call to make
    # a chat; every other platform Switch bridges to does.
    assert TelegramAdapter.supports_channel_creation is False
    for adapter in (SlackAdapter, MattermostAdapter, DiscordAdapter, TeamsAdapter):
        assert adapter.supports_channel_creation is True


def test_capability_is_answerable_without_a_running_bridge() -> None:
    # Read from the registered class, not a live adapter, because the operator
    # needs the answer while registering a connection and while one is stopped.
    service = _service()
    service.register_adapter("telegram", TelegramAdapter, TelegramConnectionConfig)
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)

    assert service.supports_channel_creation("telegram") is False
    assert service.supports_channel_creation("slack") is True


def test_private_channels_are_reported_per_platform() -> None:
    # Teams can make one now that Switch names an owner. Telegram makes no
    # chats at all. Whether one needs a linked account follows from this: every
    # private channel does, so the person asking can be put in it.
    service = _service()
    service.register_adapter("telegram", TelegramAdapter, TelegramConnectionConfig)
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter("teams", TeamsAdapter, TeamsConnectionConfig)

    assert service.supports_private_channels("telegram") is False
    assert service.supports_private_channels("slack") is True
    assert service.supports_private_channels("teams") is True


def test_a_public_channel_puts_its_creator_in_except_on_teams() -> None:
    # On Teams a standard channel's members are the whole team's.
    service = _service()
    service.register_adapter("telegram", TelegramAdapter, TelegramConnectionConfig)
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter("teams", TeamsAdapter, TeamsConnectionConfig)

    assert service.adds_creator_to_public_channel("slack") is True
    assert service.adds_creator_to_public_channel("teams") is False
    assert service.adds_creator_to_public_channel("telegram") is False


def test_a_platform_that_takes_no_files_is_named_for_the_agent() -> None:
    """Teams shows a notice naming an agent's files, so a send there is told
    which platform did not get them; Slack uploads them, and a type nobody
    registered is not claimed to fall short."""
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter("teams", TeamsAdapter, TeamsConnectionConfig)

    assert service.file_relay_gap("teams") == "Microsoft Teams"
    assert service.file_relay_gap("slack") is None
    assert service.file_relay_gap("unregistered") is None


def test_a_teams_connection_with_no_default_team_cannot_create_a_channel_yet() -> None:
    """Asked of the stored config, so a stopped bridge and every process answer
    alike."""
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter("teams", TeamsAdapter, TeamsConnectionConfig)

    shared = {"event_delivery": "shared", "tenant_id": "org"}
    assert service.channel_creation_blocker("teams", shared) is not None
    assert (
        service.channel_creation_blocker("teams", {**shared, "team_id": "team-1"})
        is None
    )
    assert service.channel_creation_blocker("slack", {}) is None
    assert service.channel_creation_blocker("nonexistent", {}) is None


def test_an_unregistered_type_is_not_reported_as_incapable() -> None:
    # Registration rejects an unknown type by name, which is a better error than
    # a capability claim about a platform Switch does not have.
    assert _service().supports_channel_creation("does-not-exist") is True


async def test_registering_telegram_cannot_grant_channel_creation() -> None:
    # The operator switch only ever narrows the platform's ceiling. Storing
    # "allowed" here would be a claim the connection could never honour.
    service = _service()
    service.register_adapter("telegram", TelegramAdapter, TelegramConnectionConfig)

    with pytest.raises(ValueError, match="cannot create channels"):
        await service.register(
            bridge_type="telegram",
            display_name="Acme Telegram",
            connection_config={"bot_token": "t", "bot_username": "b"},
            channel_creation_enabled=True,
            preconfigured=False,
        )


def test_teams_adapter_registers_with_expected_required_fields() -> None:
    service = _service()
    service.register_adapter("teams", TeamsAdapter, TeamsConnectionConfig)

    assert "teams" in service.get_registered_types()

    schema = service.get_config_schema("teams")
    # Every field on the form is a value the operator has to fetch from Azure,
    # and all of them are required — there is no such thing as a half-configured
    # Teams bridge.
    assert set(schema["required"]) == {
        "app_id",
        "app_password",
        "tenant_id",
        "team_id",
        "public_base_url",
    }
    assert set(schema["properties"]) == set(schema["required"])
    # Switch-internal fields are hidden: the listener bind and the
    # runtime-learned serviceUrl, plus everything Switch generates for itself —
    # the clientState shared secret and the Graph encryption trio. Asking an
    # operator to invent a secret or paste PEMs is three ways to get a silently
    # broken bridge.
    for hidden in (
        "listen_host",
        "listen_port",
        "service_url",
        "client_state",
        "encryption_certificate_id",
        "encryption_public_certificate",
        "encryption_private_key",
        "channel_teams",
    ):
        assert hidden not in schema["properties"]


# ── Connection config validation ─────────────────────────────────────────────


def test_validate_connection_config_accepts_a_valid_edit() -> None:
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)

    service.validate_connection_config(
        "slack",
        {
            "bot_token": "xoxb-1",
            "app_token": "xapp-1",
            "workspace_id": "T1",
            "agent_usergroups": True,
        },
    )


def test_validate_connection_config_rejects_a_broken_edit() -> None:
    # Editing a connection is checked before it is stored: a config the adapter
    # cannot parse would otherwise take the bridge down at its next start, long
    # after the request that caused it.
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)

    with pytest.raises(PydanticValidationError):
        service.validate_connection_config("slack", {"bot_token": "xoxb-1"})


def test_validate_connection_config_unknown_type_raises() -> None:
    service = _service()
    with pytest.raises(ValueError, match="Unknown bridge type"):
        service.validate_connection_config("does-not-exist", {})


@pytest.mark.parametrize(
    ("public_url", "expected"),
    [("https://switch.example.com", True), (None, False)],
)
async def test_a_webhook_platform_says_whether_the_server_has_a_public_address(
    public_url: str | None, expected: bool
) -> None:
    service = _service()
    service.register_adapter("slack", SlackAdapter, SlackConnectionConfig)
    service.register_adapter("whatsapp", WhatsAppAdapter, WhatsAppConnectionConfig)

    types = await list_bridge_types(
        collab_lifecycle=service,
        config=SimpleNamespace(messaging_public_url=public_url),  # type: ignore[arg-type]
        _user=None,  # type: ignore[arg-type]
    )

    public = {t.key: t.public_address for t in types}
    assert public == {"slack": None, "whatsapp": expected}
