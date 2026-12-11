"""Each platform's reactions reach the bridge as one `InboundReaction`, in the
form its posts' refs take, and the marks the bridge's own bot adds do not."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import discord
import pytest
from telegram import Update

from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.discord.connection import DiscordConnection
from switch_core.bridges.collaboration.discord.gateway import DiscordGatewayClient
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundReaction
from switch_core.bridges.collaboration.own_app_setup import SLACK_BOT_EVENTS
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.teams.adapter import _teams_reaction
from switch_core.bridges.collaboration.telegram import adapter as telegram_module
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.app_client import ALLOWED_UPDATES
from switch_core.bridges.collaboration.telegram.install import _chat_of

from .test_discord_takebacks import (
    BOT_USER_ID,
    CHANNEL_ID,
    GUILD_ID,
    OTHER_GUILD_ID,
    THREAD_ID,
    _Channel,
    _Client,
    _InstallService,
    _Thread,
)
from .test_teams_capture import _adapter as _teams_adapter
from .test_teams_capture import _make_key_and_cert


def _capture(adapter: Any) -> list[InboundReaction]:
    seen: list[InboundReaction] = []

    async def on_reaction(event: InboundReaction) -> None:
        seen.append(event)

    adapter.set_reaction_handler(on_reaction)
    return seen


def _reaction(
    channel_id: str,
    message_ref: str,
    sender_id: str,
    reaction: str,
    *,
    added: bool = True,
    custom: bool = False,
) -> InboundReaction:
    return InboundReaction(
        channel_id=channel_id,
        message_ref=message_ref,
        sender_id=sender_id,
        reaction=reaction,
        custom=custom,
        added=added,
    )


# ── Slack ────────────────────────────────────────────────────────────────────


def _slack() -> SlackAdapter:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test", app_token="xapp-test", workspace_id="T123"
        )
    )
    adapter._bot_user_id = "UBOT"
    return adapter


def _slack_event(event_type: str, user: str, item_type: str = "message") -> Any:
    return {
        "event": {
            "type": event_type,
            "user": user,
            "reaction": "+1::skin-tone-2",
            "item": {"type": item_type, "channel": "C123", "ts": "400.4"},
        }
    }


class TestSlack:
    async def test_added_and_removed_reach_the_bridge_by_channel_and_ts(
        self,
    ) -> None:
        adapter = _slack()
        seen = _capture(adapter)

        for event_type in ("reaction_added", "reaction_removed"):
            await adapter.dispatch_event(
                envelope_type="events_api", payload=_slack_event(event_type, "U1")
            )

        assert seen == [
            _reaction("C123", "C123:400.4", "U1", "+1::skin-tone-2"),
            _reaction("C123", "C123:400.4", "U1", "+1::skin-tone-2", added=False),
        ]

    async def test_the_bots_own_marks_and_reactions_on_files_are_left_out(
        self,
    ) -> None:
        adapter = _slack()
        seen = _capture(adapter)

        await adapter.dispatch_event(
            envelope_type="events_api", payload=_slack_event("reaction_added", "UBOT")
        )
        await adapter.dispatch_event(
            envelope_type="events_api",
            payload=_slack_event("reaction_added", "U1", item_type="file"),
        )

        assert seen == []

    def test_the_app_subscribes_to_reactions(self) -> None:
        assert {"reaction_added", "reaction_removed"} <= set(SLACK_BOT_EVENTS)


# ── Mattermost ───────────────────────────────────────────────────────────────


async def _mattermost() -> MattermostAdapter:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm", admin_user="admin", admin_password="pw", team_name="team"
        )
    )
    adapter._bridge_bot_ids.add("bridge-bot-id")
    adapter._main_loop = asyncio.get_running_loop()
    return adapter


def _mattermost_event(event_type: str, user_id: str) -> dict[str, Any]:
    reaction = {
        "user_id": user_id,
        "post_id": "post-1",
        "emoji_name": "white_check_mark",
        "create_at": 1700000000000,
        "delete_at": 0,
        "channel_id": "chan-1",
    }
    return {
        "event": event_type,
        "data": {"reaction": json.dumps(reaction)},
        "broadcast": {"channel_id": "chan-1"},
    }


async def _deliver(adapter: MattermostAdapter, event: dict[str, Any]) -> None:
    await adapter._ws_handler(json.dumps(event), "some-agent")
    for _ in range(5):
        await asyncio.sleep(0)


class TestMattermost:
    async def test_each_reaction_is_reported_once_whichever_bot_heard_it(
        self,
    ) -> None:
        adapter = await _mattermost()
        seen = _capture(adapter)

        await _deliver(adapter, _mattermost_event("reaction_added", "user-1"))
        await _deliver(adapter, _mattermost_event("reaction_added", "user-1"))
        await _deliver(adapter, _mattermost_event("reaction_removed", "user-1"))

        assert seen == [
            _reaction("chan-1", "post-1", "user-1", "white_check_mark"),
            _reaction("chan-1", "post-1", "user-1", "white_check_mark", added=False),
        ]

    async def test_the_bridges_own_bots_are_left_out(self) -> None:
        adapter = await _mattermost()
        seen = _capture(adapter)

        await _deliver(adapter, _mattermost_event("reaction_added", "bridge-bot-id"))

        assert seen == []


# ── Discord ──────────────────────────────────────────────────────────────────


def _discord_reaction(
    *,
    user_id: int = 7,
    channel_id: int = CHANNEL_ID,
    guild_id: int = GUILD_ID,
    emoji: discord.PartialEmoji | None = None,
) -> discord.RawReactionActionEvent:
    return discord.RawReactionActionEvent(
        {  # type: ignore[typeddict-item]
            "message_id": "1000",
            "channel_id": str(channel_id),
            "user_id": str(user_id),
            "guild_id": str(guild_id),
            "type": 0,
        },
        emoji or discord.PartialEmoji(name="👍"),
        "REACTION_ADD",
    )


def _discord(channels: list[Any]) -> DiscordAdapter:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    connection = adapter._require_connection()
    connection._bot_user_id = BOT_USER_ID
    connection._client = _Client(channels)  # type: ignore[assignment]
    return adapter


class TestDiscord:
    async def test_a_standard_emoji_is_named_by_its_character(self) -> None:
        adapter = _discord([_Channel()])
        seen = _capture(adapter)

        await adapter.dispatch_reaction(_discord_reaction(), added=True)
        await adapter.dispatch_reaction(_discord_reaction(), added=False)

        ref = f"{CHANNEL_ID}:1000"
        assert seen == [
            _reaction(str(CHANNEL_ID), ref, "7", "👍"),
            _reaction(str(CHANNEL_ID), ref, "7", "👍", added=False),
        ]

    async def test_a_servers_own_emoji_is_custom_and_a_thread_is_its_parents(
        self,
    ) -> None:
        parent = _Channel()
        adapter = _discord([parent, _Thread(parent)])
        seen = _capture(adapter)

        await adapter.dispatch_reaction(
            _discord_reaction(
                channel_id=THREAD_ID,
                emoji=discord.PartialEmoji(name="partyparrot", id=555),
            ),
            added=True,
        )

        assert seen == [
            _reaction(
                str(CHANNEL_ID), f"{THREAD_ID}:1000", "7", "partyparrot", custom=True
            )
        ]

    async def test_the_bots_own_and_another_guilds_are_left_out(self) -> None:
        adapter = _discord([_Channel()])
        seen = _capture(adapter)

        await adapter.dispatch_reaction(
            _discord_reaction(user_id=BOT_USER_ID), added=True
        )
        await adapter.dispatch_reaction(
            _discord_reaction(guild_id=OTHER_GUILD_ID), added=True
        )

        assert seen == []

    async def test_the_connection_routes_both_events_to_its_handler(self) -> None:
        connection = DiscordConnection(
            bot_token="token", intents=discord.Intents.none(), command_guild_id=None
        )
        routed: list[tuple[Any, bool]] = []

        async def handler(payload: Any, added: bool) -> None:
            routed.append((payload, added))

        events = {e.__name__: e for e in connection._make_reaction_events()}
        await events["on_raw_reaction_add"]("unrouted")
        connection.set_reaction_handler(handler)
        await events["on_raw_reaction_add"]("a")
        await events["on_raw_reaction_remove"]("r")

        assert routed == [("a", True), ("r", False)]

    async def test_the_shared_connection_routes_to_the_guilds_bridge(self) -> None:
        adapter = DiscordAdapter(
            config=DiscordConnectionConfig(
                guild_id=str(GUILD_ID), event_delivery="shared"
            )
        )
        seen = _capture(adapter)
        service = _InstallService(adapter)

        async def on_connected(connection: DiscordConnection) -> None: ...

        gateway = DiscordGatewayClient(
            bot_token="bot-token",
            message_content=False,
            members=False,
            install_service=service,  # type: ignore[arg-type]
            on_connected=on_connected,
            feature_flags={},
        )
        gateway.connection._bot_user_id = BOT_USER_ID
        gateway.connection._client = _Client([_Channel()])  # type: ignore[assignment]

        await gateway._on_reaction(_discord_reaction(), True)
        await gateway._on_reaction(_discord_reaction(user_id=BOT_USER_ID), True)

        assert service.calls == [str(GUILD_ID)]
        assert [event.reaction for event in seen] == ["👍"]

        # A guild's bridge is read once a minute for reactions, not each time.
        await gateway._on_reaction(_discord_reaction(), False)
        assert service.calls == [str(GUILD_ID)]
        assert len(seen) == 2

    def test_reactions_are_asked_for_and_none_is_privileged(self) -> None:
        shared = DiscordGatewayClient._build_intents(
            message_content=False, members=False
        )
        own = DiscordAdapter._build_intents()

        assert shared.guild_reactions is True
        assert shared.dm_reactions is False
        assert own.guild_reactions is True
        assert own.dm_reactions is True


# ── Teams ────────────────────────────────────────────────────────────────────

TEAMS_CHANNEL = "19:c@thread.tacv2"


def _teams_activity(sender_id: str, **fields: Any) -> dict[str, Any]:
    activity: dict[str, Any] = {
        "type": "messageReaction",
        "id": "act-1",
        "replyToId": "m1",
        "serviceUrl": "https://smba.trafficmanager.net/amer/",
        "from": {"id": sender_id, "aadObjectId": "aad-u"},
        "conversation": {
            "id": f"{TEAMS_CHANNEL};messageid=m1",
            "conversationType": "channel",
        },
        "channelData": {"channel": {"id": TEAMS_CHANNEL}},
    }
    activity.update(fields)
    return activity


class TestTeams:
    @pytest.fixture(scope="class")
    def keys(self) -> tuple[str, str]:
        key_pem, cert_pem, _ = _make_key_and_cert()
        return key_pem, cert_pem

    async def test_each_reaction_added_or_removed_is_reported_once(
        self, keys: tuple[str, str]
    ) -> None:
        adapter = _teams_adapter(*keys)
        seen = _capture(adapter)
        activity = _teams_activity(
            "29:user",
            reactionsAdded=[{"type": "like"}, {"type": "1f525_fire"}],
            reactionsRemoved=[{"type": "heart"}],
        )

        await adapter._dispatch_activity(activity)
        await adapter._dispatch_activity(activity)

        assert seen == [
            _reaction(TEAMS_CHANNEL, "m1", "aad-u", "like"),
            _reaction(TEAMS_CHANNEL, "m1", "aad-u", "🔥"),
            _reaction(TEAMS_CHANNEL, "m1", "aad-u", "heart", added=False),
        ]

    async def test_the_bots_own_are_left_out(self, keys: tuple[str, str]) -> None:
        adapter = _teams_adapter(*keys)
        seen = _capture(adapter)

        await adapter._dispatch_activity(
            _teams_activity("28:app-123", reactionsAdded=[{"type": "like"}])
        )

        assert seen == []

    @pytest.mark.parametrize(
        ("kind", "read_as"),
        [
            ("like", "like"),
            ("1f44d_thumbsup", "👍"),
            ("1f469-200d-1f4bb_womantechnologist", "👩‍💻"),
            ("zz_not-hex", "zz_not-hex"),
        ],
    )
    def test_a_reaction_type_is_read_back_to_its_emoji(
        self, kind: str, read_as: str
    ) -> None:
        assert _teams_reaction(kind) == read_as


# ── Telegram ─────────────────────────────────────────────────────────────────

TELEGRAM_BOT_ID = 42
CHAT_ID = -1001


def _telegram() -> TelegramAdapter:
    adapter = TelegramAdapter(
        config=TelegramConnectionConfig(bot_token="token", bot_username="the_bot")
    )
    adapter._bot_user_id = TELEGRAM_BOT_ID
    return adapter


def _telegram_update(
    old: list[dict[str, Any]], new: list[dict[str, Any]], user_id: int = 7
) -> Update:
    update = Update.de_json(
        {
            "update_id": 1,
            "message_reaction": {
                "chat": {"id": CHAT_ID, "type": "supergroup", "title": "Team"},
                "message_id": 11,
                "user": {"id": user_id, "is_bot": False, "first_name": "Ada"},
                "date": 1700000000,
                "old_reaction": old,
                "new_reaction": new,
            },
        },
        None,
    )
    assert update is not None
    return update


class TestTelegram:
    async def test_the_change_between_the_old_and_new_set_is_reported(
        self,
    ) -> None:
        adapter = _telegram()
        seen = _capture(adapter)

        await adapter._handle_update(
            _telegram_update(
                old=[{"type": "emoji", "emoji": "👍"}],
                new=[
                    {"type": "emoji", "emoji": "🔥"},
                    {"type": "custom_emoji", "custom_emoji_id": "5368"},
                ],
            )
        )

        ref = f"{CHAT_ID}:11"
        assert seen == [
            _reaction(str(CHAT_ID), ref, "7", "🔥"),
            _reaction(str(CHAT_ID), ref, "7", "5368", custom=True),
            _reaction(str(CHAT_ID), ref, "7", "👍", added=False),
        ]

    async def test_the_bots_own_are_left_out(self) -> None:
        adapter = _telegram()
        seen = _capture(adapter)

        await adapter._handle_update(
            _telegram_update(
                old=[], new=[{"type": "emoji", "emoji": "👀"}], user_id=TELEGRAM_BOT_ID
            )
        )

        assert seen == []

    def test_reactions_are_asked_for_and_routed_by_their_chat(self) -> None:
        assert "message_reaction" in ALLOWED_UPDATES
        assert "message_reaction" in telegram_module._ALLOWED_UPDATES
        assert _chat_of({"message_reaction": {"chat": {"id": CHAT_ID}}}) == {
            "id": CHAT_ID
        }
