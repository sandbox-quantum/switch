from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.inbound_limits import DEFAULT_INBOUND_LIMITS
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)
from switch_core.invite_offers import InviteOffer, invite_offers_in

# When the Switch app is invited to (or addressed in) a bridged channel that has
# no room yet, a room is auto-created even if no agent can be associated with it
# (Slack is a single-app bridge). In that agentless case the bridge posts an
# admin notice into the channel explaining the room has no agents and how to
# invite one — posted after create_room returns, so it follows the bridge
# client's invite into the room.


def _fake_bridge(  # noqa: ANN202
    *,
    agent_ids: list[str],
    slash_hint: str | None = None,
    mention_only: bool = False,
    suggested: list[InviteOffer] | None = None,
    owner_id: str | None = None,
    invite_follows_add: bool = False,
    already_told: bool = False,
):
    notices: list[tuple[str, str, str | None]] = []
    claimed: list[str] = []
    announced: list[str] = []
    invite_notices: list[tuple[str, str, list[InviteOffer]]] = []
    asked: list[tuple[str, str | None, str | None]] = []
    room = SimpleNamespace(
        id="room-uuid", tenant_id="tenant-1", transport_room_id="!m:switch.local"
    )

    class _Adapter:
        rooms_only_for_linked_members = False

        def invite_may_follow_the_add(self) -> bool:
            return invite_follows_add

        def slash_invite_hint(self, channel_id: str) -> str | None:
            return slash_hint

        async def sees_only_replies_and_commands(self, channel_id: str) -> bool:
            return mention_only

        def replies_and_commands_hint(self) -> str:
            return PlatformAdapter.replies_and_commands_hint(self)  # type: ignore[arg-type]

        async def admin_message(
            self,
            channel_id: str,
            content: str,
            thread_root_id: str | None = None,
            *,
            message_type: str | None = None,
        ) -> str:
            notices.append((channel_id, content, message_type))
            return "C123:999.9"

    class _RoomService:
        def __init__(self) -> None:
            self.configs: list[Any] = []

        async def create_room(self, config: Any) -> SimpleNamespace:
            self.configs.append(config)
            return SimpleNamespace(room=room)

        async def room_for_channel_elsewhere(
            self, bridge_id: str, external_channel_id: str
        ) -> None:
            return None

    async def _resolve_agents_for_channel(
        channel_id: str, channel_type: str
    ) -> list[str]:
        return agent_ids

    def add_room_mapping(
        room_id: str, transport_room_id: str, channel_id: str, tenant_id: str
    ) -> None:
        bridge._channel_to_room[channel_id] = (room_id, transport_room_id)

    class _Admin:
        """The workspace's system client: what it posts in the room, by the
        channel the room is bridged to."""

        async def send_admin(
            self,
            room_id: str,
            body: str,
            *,
            message_type: str,
            thread_root_id: str | None,
            extra_content: dict[str, object] | None = None,
        ) -> str:
            channel = next(
                c for c, (_r, t) in bridge._channel_to_room.items() if t == room_id
            )
            notices.append((channel, body, message_type))
            offers = invite_offers_in(extra_content or {})
            if offers:
                invite_notices.append((channel, body, offers))
            return "$notice"

    async def _room_tenant(room_id: str) -> str:
        return "tenant-1"

    async def _owner_from_platform_account(
        external_user_id: str | None, channel_id: str
    ) -> str | None:
        return owner_id

    async def _suggested_invites(
        room_id: str, added_by: str | None
    ) -> list[InviteOffer]:
        asked.append((room_id, added_by))
        return list(suggested or [])

    async def _adopt_existing_room(channel_id: str) -> tuple[str, str] | None:
        return None

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def commit(self) -> None:
            return None

    class _ConnectionNotices:
        """Which channels were told they are connected to Switch."""

        async def get(
            self, session: object, bridge_id: str, channel_id: str
        ) -> object | None:
            return object() if already_told or channel_id in claimed else None

        async def claim(self, session: object, bridge_id: str, channel_id: str) -> bool:
            claimed.append(channel_id)
            return True

    async def announce_connection(channel_id: str) -> bool:
        announced.append(channel_id)
        return True

    bridge = SimpleNamespace(
        _channel_connection_notice_store=_ConnectionNotices(),
        _session_factory=lambda: _Session(),
        _bridge_tenant_id="tenant-1",
        announce_connection=announce_connection,
        claimed=claimed,
        announced=announced,
        _adapter=_Adapter(),
        _room_service=_RoomService(),
        _resolve_agents_for_channel=_resolve_agents_for_channel,
        _adopt_existing_room=_adopt_existing_room,
        _owner_from_platform_account=_owner_from_platform_account,
        _suggested_invites=_suggested_invites,
        _admin_actor=lambda tenant_id: _Admin(),
        _room_tenant=_room_tenant,
        add_room_mapping=add_room_mapping,
        _provisioning_channels=set(),
        _sync_members_soon=lambda channel_ids: None,
        _channel_to_room={},
        _room_tenants={},
        _bridge_display_name="Switch",
        _bridge_id="bridge-1",
        _bridge_type="slack",
        _inbound_limits=DEFAULT_INBOUND_LIMITS,
        notices=notices,
        invite_notices=invite_notices,
        asked=asked,
        soon=[],
    )
    bridge.log_scope = lambda channel_id=None: CollaborationCore.log_scope(
        bridge, channel_id
    )
    bridge._post_no_agents_notice = (
        lambda room_id, channel_id, added_by, announcing_connection=False: (
            CollaborationCore._post_no_agents_notice(
                bridge,
                room_id,
                channel_id,
                added_by,
                announcing_connection=announcing_connection,
            )
        )
    )
    bridge._post_first_notice = lambda room_id, channel_id, added_by: (
        CollaborationCore._post_first_notice(bridge, room_id, channel_id, added_by)
    )
    bridge._no_agents_notice_soon = lambda room_id, channel_id, added_by: (
        bridge.soon.append((room_id, channel_id, added_by))
    )
    return bridge


async def test_agentless_auto_create_posts_notice() -> None:
    bridge = _fake_bridge(agent_ids=[])

    result = await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C0BGC39BFSR",
        channel_type="channel_public",
        channel_name="general",
    )

    assert result == ("room-uuid", "!m:switch.local")
    # A room was still created despite having no agents (no hard failure).
    assert len(bridge._room_service.configs) == 1
    assert bridge._room_service.configs[0].agent_ids == []
    # The no-agents notice is posted to the originating channel.
    assert len(bridge.notices) == 1
    channel_id, content, message_type = bridge.notices[0]
    assert channel_id == "C0BGC39BFSR"
    assert message_type == "no_agents"
    assert "no agents" in content.lower()
    assert "!invite-agent" in content


async def test_notice_carries_this_bridge_s_own_slash_syntax() -> None:
    bridge = _fake_bridge(
        agent_ids=[],
        slash_hint="`/invite-agent agent:agent-name` — the Discord slash command",
    )

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
    )

    content = bridge.notices[0][1]
    assert "• `/invite-agent agent:agent-name` — the Discord slash command." in content
    # The typed form is still offered alongside it.
    assert "• `!invite-agent @agent-name` — type it here in the channel, or" in content


async def test_a_mention_only_chat_is_offered_only_what_reaches_the_bot() -> None:
    """A Telegram group with Group Privacy on hands the bot replies and
    commands, nothing else: a typed `!invite-agent` or an @-mention of an
    agent never arrives, so neither is offered."""
    hint = "`/invite_agent @agent-name` — the Telegram slash command"
    bridge = _fake_bridge(agent_ids=[], slash_hint=hint, mention_only=True)

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="-100",
        channel_type="channel_private",
        channel_name="team",
    )

    content = bridge.notices[0][1]
    assert f"• {hint}." in content
    assert "from the menu" in content
    assert "!invite-agent" not in content
    assert "@-mention" not in content
    assert "reply to its messages" in content


async def test_notice_omits_the_slash_form_where_there_is_none() -> None:
    # Mattermost and Teams register no slash commands, so advertising one
    # would point the user at something that does not exist.
    bridge = _fake_bridge(agent_ids=[], slash_hint=None)

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
    )

    content = bridge.notices[0][1]
    assert "/invite-agent" not in content
    # The remaining bullet closes the sentence rather than dangling on "or".
    assert "• `!invite-agent @agent-name` — type it here in the channel." in content
    assert ", or" not in content


def test_each_adapter_advertises_a_syntax_it_actually_accepts() -> None:
    discord_adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="t", guild_id="1")
    )
    hint = discord_adapter.slash_invite_hint("C1")
    # Discord names each argument, and the name has to be the one actually
    # registered — `agent:`, not the command's own name.
    assert hint is not None
    assert "agent:agent-name" in hint
    assert "Discord slash command" in hint
    assert "@agent-name" not in hint

    telegram_adapter = TelegramAdapter(
        config=TelegramConnectionConfig(bot_token="t", bot_username="b")
    )
    telegram_hint = telegram_adapter.slash_invite_hint("-100")
    # Telegram passes a command's whole tail through as text, so the argument is
    # spelled exactly as in the `!` form — no named fields.
    assert telegram_hint is not None
    assert "Telegram slash command" in telegram_hint
    # The underscore spelling leads, because it is the only one Telegram will
    # register and therefore the only one its menu offers. Advertising the
    # hyphenated form first sent people to the one spelling the client will not
    # autocomplete.
    assert "`/invite_agent @agent-name`" in telegram_hint
    assert telegram_hint.index("/invite_agent") < telegram_hint.index("/invite-agent")
    # Both are still named, since the hyphenated form is what every other
    # platform and the docs use, and Telegram does accept it when typed.
    assert "`/invite-agent`" in telegram_hint


async def test_auto_create_with_agents_posts_no_notice() -> None:
    bridge = _fake_bridge(agent_ids=["a1"])

    result = await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C0BGC39BFSR",
        channel_type="channel_public",
        channel_name="general",
    )

    assert result == ("room-uuid", "!m:switch.local")
    assert bridge._room_service.configs[0].agent_ids == ["a1"]
    assert bridge.notices == []


async def test_a_room_made_by_an_invite_does_not_say_it_has_no_agents() -> None:
    """The agent the invite names is a moment away; "no agents in it yet" would
    be the first, and wrong, thing said in the new room."""
    bridge = _fake_bridge(agent_ids=[])

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C0BGC39BFSR",
        channel_type="channel_public",
        channel_name="general",
        inviting_an_agent=True,
    )

    assert bridge.notices == []


async def test_a_channel_the_app_was_just_added_to_waits_before_saying_it_has_no_agents() -> (
    None
):
    """Telegram's one-tap add invites an agent with the add, and the join
    arrives first: the notice waits rather than greeting the group wrongly.
    The channel is told it is connected meanwhile, by room creation."""
    bridge = _fake_bridge(agent_ids=[], invite_follows_add=True)

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C0BGC39BFSR",
        channel_type="channel_public",
        channel_name="general",
        app_joined=True,
    )

    assert bridge.notices == []
    assert bridge.soon == [("room-uuid", "C0BGC39BFSR", None)]
    assert bridge._room_service.configs[0].announce_connection is True


async def test_a_channel_the_app_was_added_to_is_told_everything_in_one_post() -> None:
    """Where no invite can follow the add there is nothing to wait for: that
    the channel is connected and that its room has no agents go out together,
    at once, and room creation does not post the connection notice as well."""
    bridge = _fake_bridge(agent_ids=[])

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
        app_joined=True,
    )

    assert bridge.soon == []
    assert bridge._room_service.configs[0].announce_connection is False
    [(channel, content, message_type)] = bridge.notices
    assert (channel, message_type) == ("C1", "no_agents")
    assert collaboration_core.CONNECTION_NOTICE in content
    assert "no agents" in content.lower()
    assert "!invite-agent" in content
    # Recorded as told, so the start sweep does not tell it again.
    assert bridge.claimed == ["C1"]


async def test_a_channel_already_told_is_not_told_again_it_is_connected() -> None:
    """A channel bound before, whose app was added back to a new room."""
    bridge = _fake_bridge(agent_ids=[], already_told=True)

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
        app_joined=True,
    )

    [(_channel, content, _type)] = bridge.notices
    assert collaboration_core.CONNECTION_NOTICE not in content
    assert "no agents" in content.lower()
    assert bridge.claimed == []


async def test_a_first_post_that_fails_still_tells_the_channel_it_is_connected() -> (
    None
):
    bridge = _fake_bridge(agent_ids=[])

    async def _fails(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the room took no post")

    bridge._post_no_agents_notice = _fails

    result = await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
        app_joined=True,
    )

    assert result == ("room-uuid", "!m:switch.local")
    assert bridge.claimed == []
    assert bridge.announced == ["C1"]


def test_only_telegram_s_add_can_carry_an_invite() -> None:
    assert TelegramAdapter(
        config=TelegramConnectionConfig(bot_token="t", bot_username="b")
    ).invite_may_follow_the_add()
    assert not DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="t", guild_id="1")
    ).invite_may_follow_the_add()


async def test_the_welcome_offers_the_agents_it_suggests_as_invite_buttons() -> None:
    """Whoever added Switch is who the suggestions are for: the account the
    platform named."""
    offer = InviteOffer(agent_id="agent-1", agent_label="Helper", message_id=None)
    bridge = _fake_bridge(agent_ids=[], suggested=[offer])

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
        added_by_external_user_id="U1",
        app_joined=True,
    )

    assert bridge.asked == [("room-uuid", "U1")]
    [(channel, content, offers)] = bridge.invite_notices
    assert channel == "C1"
    assert offers == [offer]
    # The typed forms stay, for a client that shows no buttons.
    assert "!invite-agent" in content


async def test_the_welcome_has_no_buttons_when_nothing_is_suggested() -> None:
    bridge = _fake_bridge(agent_ids=[], suggested=[])

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
    )

    assert bridge.invite_notices == []
    assert len(bridge.notices) == 1


async def test_with_no_system_client_the_welcome_goes_straight_to_the_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without the room's poster it is still said, without its buttons, and
    the log says why."""
    offer = InviteOffer(agent_id="agent-1", agent_label="Helper", message_id=None)
    bridge = _fake_bridge(agent_ids=[], suggested=[offer])
    bridge._admin_actor = lambda tenant_id: None

    await CollaborationCore._create_room_for_channel(
        bridge,
        acting_sender_id=None,
        channel_id="C1",
        channel_type="channel_public",
        channel_name="general",
    )

    assert bridge.invite_notices == []
    [(channel, _content, message_type)] = bridge.notices
    assert (channel, message_type) == ("C1", "no_agents")
    assert "no admin client is running" in caplog.text


async def _waited(agent_ids: list[str]) -> list[tuple[str, str, str | None]]:
    bridge = _fake_bridge(agent_ids=[])

    class _Rooms:
        async def get_agent_ids(self, session: object, room_id: str) -> list[str]:
            return agent_ids

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    bridge._room_store = _Rooms()
    bridge._channel_to_room["C1"] = ("room-uuid", "!m:switch.local")
    bridge._bridge_tenant_id = "tenant-1"
    bridge._session_factory = lambda: _Session()
    await CollaborationCore._run_no_agents_notice(bridge, "room-uuid", "C1", None)
    return bridge.notices


async def test_the_wait_ends_quietly_when_an_agent_arrived(monkeypatch) -> None:
    monkeypatch.setattr(collaboration_core, "NO_AGENTS_NOTICE_GRACE_SECONDS", 0)
    assert await _waited(["agent-1"]) == []


async def test_the_wait_ends_with_the_notice_when_none_did(monkeypatch) -> None:
    monkeypatch.setattr(collaboration_core, "NO_AGENTS_NOTICE_GRACE_SECONDS", 0)
    notices = await _waited([])
    assert len(notices) == 1 and notices[0][2] == "no_agents"


async def test_suggestions_judge_the_adder_as_the_invite_rule_will(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """By the account's record and everyone who linked it, as a press from it
    is judged; an account Switch has not seen is nobody known."""
    judged: list[tuple[str, str | None, list[str]]] = []

    async def suggested(
        session: object,
        *,
        tenant_id: str,
        room_id: str,
        sender_id: str | None,
        claimant_ids: list[str],
    ) -> list[InviteOffer]:
        judged.append((tenant_id, sender_id, claimant_ids))
        return []

    class _Accounts:
        async def get_by_external_id(
            self, session: object, bridge_id: str, external_id: str
        ) -> object:
            assert bridge_id == "bridge-1"
            return SimpleNamespace(id="ext-row-1") if external_id == "U1" else None

        async def claimant_ids(self, session: object, account_id: str) -> list[str]:
            assert account_id == "ext-row-1"
            return ["user-1", "user-2"]

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(collaboration_core, "suggested_invites", suggested)
    bridge = SimpleNamespace(
        _bridge_id="bridge-1",
        _bridge_tenant_id="tenant-1",
        _session_factory=lambda: _Session(),
        _external_user_store=_Accounts(),
    )

    for added_by in ("U1", "U-never-seen", None):
        await CollaborationCore._suggested_invites(bridge, "room-uuid", added_by)

    assert judged == [
        ("tenant-1", "ext-row-1", ["user-1", "user-2"]),
        ("tenant-1", None, []),
        ("tenant-1", None, []),
    ]
