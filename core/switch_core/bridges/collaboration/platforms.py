"""Every messaging platform this build ships.

Adding a platform is one line in `PLATFORMS`: its key, its adapter and its
connection config. Everything else Switch needs to know about it — its name,
icon, docs page, capabilities and how to read its failures — the adapter
declares itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.matrix.adapter import (
    MatrixAdapter,
    MatrixConnectionConfig,
)
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import BridgeConnectionConfig
from switch_core.bridges.collaboration.rocketchat.adapter import (
    RocketChatAdapter,
    RocketChatConnectionConfig,
)
from switch_core.bridges.collaboration.signal.adapter import (
    SignalAdapter,
    SignalConnectionConfig,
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
from switch_core.bridges.collaboration.webex.adapter import (
    WebexAdapter,
    WebexConnectionConfig,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
)
from switch_core.bridges.collaboration.zulip.adapter import (
    ZulipAdapter,
    ZulipConnectionConfig,
)
from switch_core.feature_flags import (
    ADDITIONAL_MESSAGING_PLATFORMS,
    SIGNAL_MESSAGING,
    ZULIP_MESSAGING,
)

if TYPE_CHECKING:
    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )


class PlatformRegistration(NamedTuple):
    #: The platform's key: a bridge's `type`, a telemetry value, a surface in
    #: the session contract. See `messaging_platforms.PLATFORM_KEY_PATTERN`.
    key: str
    adapter: type[PlatformAdapter]
    config: type[BridgeConnectionConfig]
    #: The feature flags that offer the platform, any one of them enough;
    #: empty when every deployment has it.
    flags: frozenset[str]


_EVERYWHERE: frozenset[str] = frozenset()
_ADDITIONAL = frozenset({ADDITIONAL_MESSAGING_PLATFORMS})

PLATFORMS: tuple[PlatformRegistration, ...] = (
    PlatformRegistration(
        "mattermost", MattermostAdapter, MattermostConnectionConfig, _EVERYWHERE
    ),
    PlatformRegistration("slack", SlackAdapter, SlackConnectionConfig, _EVERYWHERE),
    PlatformRegistration("teams", TeamsAdapter, TeamsConnectionConfig, _EVERYWHERE),
    PlatformRegistration(
        "discord", DiscordAdapter, DiscordConnectionConfig, _EVERYWHERE
    ),
    PlatformRegistration(
        "telegram", TelegramAdapter, TelegramConnectionConfig, _EVERYWHERE
    ),
    PlatformRegistration(
        "whatsapp",
        WhatsAppAdapter,
        WhatsAppConnectionConfig,
        _ADDITIONAL,
    ),
    PlatformRegistration(
        "google_chat",
        GoogleChatAdapter,
        GoogleChatConnectionConfig,
        _ADDITIONAL,
    ),
    PlatformRegistration(
        "zulip",
        ZulipAdapter,
        ZulipConnectionConfig,
        frozenset({ZULIP_MESSAGING, ADDITIONAL_MESSAGING_PLATFORMS}),
    ),
    PlatformRegistration(
        "signal", SignalAdapter, SignalConnectionConfig, frozenset({SIGNAL_MESSAGING})
    ),
    PlatformRegistration("matrix", MatrixAdapter, MatrixConnectionConfig, _ADDITIONAL),
    PlatformRegistration(
        "rocketchat",
        RocketChatAdapter,
        RocketChatConnectionConfig,
        _ADDITIONAL,
    ),
    PlatformRegistration("webex", WebexAdapter, WebexConnectionConfig, _ADDITIONAL),
)


_ADAPTERS: dict[str, type[PlatformAdapter]] = {
    platform.key: platform.adapter for platform in PLATFORMS
}


def shipped_adapter(bridge_type: str) -> type[PlatformAdapter] | None:
    """The adapter this build ships for `bridge_type`, whether or not its
    flag offers it here; None for a type the build doesn't know."""
    return _ADAPTERS.get(bridge_type)


def is_shared_account(bridge_type: str, external_user_id: str) -> bool:
    """Whether an account on a platform is one several people post as (a
    Telegram group's anonymous admins, a Slack app, a Mattermost webhook),
    which its adapter therefore refuses to link: no single person."""
    adapter = _ADAPTERS.get(bridge_type)
    return (
        adapter is not None
        and adapter.unlinkable_account_reason(external_user_id) is not None
    )


def register_platforms(
    lifecycle: CollaborationBridgeLifecycleService, flags: Mapping[str, bool]
) -> None:
    """Make every platform in `PLATFORMS` that one of its flags offers (or
    that needs none) available to `lifecycle`, and tell it which of the rest
    would need which flags."""
    for platform in PLATFORMS:
        if not platform.flags or any(flags[flag] for flag in platform.flags):
            lifecycle.register_adapter(platform.key, platform.adapter, platform.config)
        else:
            lifecycle.register_unoffered(
                platform.key,
                platform.adapter.describe(platform.key).display_name,
                platform.flags,
            )
