"""Shared mention-only mode contract across Discord and Teams.

When a collaboration bridge can see only messages that @mention the Switch app
or bot (Discord shared connections without the message-content intent; Teams
group chats or uncaptured channels), `sees_only_replies_and_commands` must
return True, greetings must teach users to mention the app/bot together with
the agent, and the no-agents notice must offer the mention flow rather than
Telegram's reply-to-message flow. Where full message reading is available,
`sees_only_replies_and_commands` returns False and greetings keep their words.
"""

from __future__ import annotations

import pytest

from switch_core.bridges.collaboration.collaboration_core import _no_agents_notice

from .test_discord_mention_only import (
    AGENT_ROLE_ID as DISCORD_AGENT_ROLE_ID,
)
from .test_discord_mention_only import (
    BOT_USER_ID as DISCORD_BOT_USER_ID,
)
from .test_discord_mention_only import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_mention_only import (
    GREETING,
)
from .test_discord_mention_only import (
    _own_adapter as discord_own_adapter,
)
from .test_discord_mention_only import (
    _shared_adapter as discord_shared_adapter,
)
from .test_teams_mention_only import (
    _CHANNEL as TEAMS_CHANNEL,
)
from .test_teams_mention_only import (
    _GROUP_CHAT as TEAMS_GROUP_CHAT,
)
from .test_teams_mention_only import (
    _PERSONAL as TEAMS_PERSONAL,
)
from .test_teams_mention_only import (
    _adapter as teams_adapter,
)

PLATFORMS = ("discord", "teams")


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_mention_only_mode_reports_sees_only_replies_and_commands_true(
    platform: str,
) -> None:
    if platform == "discord":
        adapter, _ = discord_shared_adapter(message_content=False)
        assert (
            await adapter.sees_only_replies_and_commands(str(DISCORD_CHANNEL_ID))
            is True
        )
    else:
        adapter = teams_adapter()
        assert await adapter.sees_only_replies_and_commands(TEAMS_GROUP_CHAT) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_full_read_mode_reports_sees_only_replies_and_commands_false(
    platform: str,
) -> None:
    if platform == "discord":
        shared, _ = discord_shared_adapter(message_content=True)
        own = discord_own_adapter()
        assert (
            await shared.sees_only_replies_and_commands(str(DISCORD_CHANNEL_ID))
            is False
        )
        assert (
            await own.sees_only_replies_and_commands(str(DISCORD_CHANNEL_ID)) is False
        )
    else:
        adapter = teams_adapter()
        assert await adapter.sees_only_replies_and_commands(TEAMS_PERSONAL) is False
        assert await adapter.sees_only_replies_and_commands(TEAMS_CHANNEL) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_mention_only_greeting_says_to_mention_app_with_agent(
    platform: str,
) -> None:
    if platform == "discord":
        adapter, _ = discord_shared_adapter(message_content=False)
        adapter._agent_role_ids["reviewer"] = DISCORD_AGENT_ROLE_ID
        greeting = await adapter.agent_greeting(
            str(DISCORD_CHANNEL_ID), "reviewer", GREETING
        )
        assert greeting != GREETING
        assert f"mention <@{DISCORD_BOT_USER_ID}> and @reviewer together" in greeting
        rendered = adapter.translate_outbound(greeting)
        assert f"<@{DISCORD_BOT_USER_ID}>" in rendered
        assert f"<@&{DISCORD_AGENT_ROLE_ID}>" in rendered
    else:
        greeting = await teams_adapter().agent_greeting(
            TEAMS_GROUP_CHAT, "reviewer", GREETING
        )
        assert greeting == (
            "Hi! I'm reviewer. Switch only sees messages here that mention the "
            "Switch app, so mention the Switch app and @reviewer together when you "
            "need me."
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_full_read_greeting_keeps_its_words(platform: str) -> None:
    if platform == "discord":
        hint = "When I'm done, right-click your message → Apps → View activity"
        shared_adapter, _ = discord_shared_adapter(message_content=True)
        shared = await shared_adapter.agent_greeting(
            str(DISCORD_CHANNEL_ID), "reviewer", GREETING
        )
        own = await discord_own_adapter().agent_greeting(
            str(DISCORD_CHANNEL_ID), "reviewer", GREETING
        )
        for greeting in (shared, own):
            assert greeting.startswith(f"{GREETING} ")
            assert hint in greeting
    else:
        adapter = teams_adapter()
        for channel in (TEAMS_CHANNEL, TEAMS_PERSONAL):
            assert (
                await adapter.agent_greeting(channel, "reviewer", GREETING) == GREETING
            )


@pytest.mark.parametrize("platform", PLATFORMS)
def test_no_agents_notice_offers_mention_not_reply(platform: str) -> None:
    if platform == "discord":
        adapter, _ = discord_shared_adapter(message_content=False)
        notice = _no_agents_notice(
            adapter.slash_invite_hint("C1"), adapter.replies_and_commands_hint()
        )
        assert "`/invite-agent agent:agent-name`" in notice
        assert "!invite-agent" not in notice
        assert (
            f"mention <@{DISCORD_BOT_USER_ID}> together with the agent's @name"
            in notice
        )
        assert "reply to its messages" not in notice
    else:
        adapter = teams_adapter()
        for slash_hint in (adapter.slash_invite_hint(TEAMS_GROUP_CHAT), None):
            notice = _no_agents_notice(slash_hint, adapter.replies_and_commands_hint())
            assert (
                "mention the Switch app and type `!invite-agent @agent-name`" in notice
            )
            assert "together with the agent's @name" in notice
            assert "reply to its messages" not in notice
            assert "@-mention it here and it'll pick up" not in notice
