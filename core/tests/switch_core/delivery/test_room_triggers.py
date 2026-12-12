"""Unit tests for deterministic room triggers (URL patterns & emoji reactions)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    SENDER_IS_APP_MARKER,
)
from switch_core.decision.routing import RoutingMode
from switch_core.delivery.conversation import (
    ConversationMessage,
    ConversationRoute,
    ConversationRules,
    ConversationSettings,
    may_follow,
)
from switch_core.delivery.room_triggers import (
    REACTION_TRIGGER_MARKER,
    ROOM_TRIGGERS_KEY,
    ReactionDeduper,
    extract_github_prs,
    format_reaction_trigger_message,
    matching_reaction_trigger_agents,
    matching_url_trigger_agents,
    normalize_trigger_emoji,
    room_triggers_in,
)


class TestRoomTriggersParsing:
    def test_empty_or_missing_metadata_returns_empty_triggers(self) -> None:
        assert room_triggers_in(None).empty
        assert room_triggers_in({}).empty
        assert room_triggers_in({ROOM_TRIGGERS_KEY: {}}).empty

    def test_parses_valid_url_and_reaction_triggers_and_ignores_unknowns(self) -> None:
        meta = {
            ROOM_TRIGGERS_KEY: {
                "url_patterns": [
                    {"agent_id": "agent-1", "pattern": "github_pr"},
                    {"agent_id": "agent-2", "pattern": "arbitrary_regex_.*"},
                    {"agent_id": "", "pattern": "github_pr"},
                ],
                "reactions": [
                    {
                        "agent_id": "agent-1",
                        "emojis": ["👀", "octagonal_sign", "🧵", "eyes"],
                    },
                    {"agent_id": "agent-3", "emojis": ["nonexistent_custom_xyz"]},
                ],
            }
        }
        triggers = room_triggers_in(meta)
        assert len(triggers.url_patterns) == 1
        assert triggers.url_patterns[0].agent_id == "agent-1"
        assert triggers.url_patterns[0].pattern == "github_pr"

        assert len(triggers.reactions) == 1
        assert triggers.reactions[0].agent_id == "agent-1"
        assert triggers.reactions[0].emojis == ("eyes", "stop", "thread")
        assert triggers.reactions[0].on_remove is False


class TestUrlTriggers:
    def test_extracts_github_prs_and_deduplicates(self) -> None:
        body = (
            "Please review https://github.com/acme/payments-api/pull/1482 "
            "and also https://github.com/acme/payments-api/pull/1482#discussion_r1 "
            "plus http://github.com/acme/web-ui/pull/99"
        )
        assert extract_github_prs(body) == [
            ("acme/payments-api", 1482),
            ("acme/web-ui", 99),
        ]

    def test_matches_github_pr_url_and_ignores_non_pr_urls(self) -> None:
        triggers = room_triggers_in(
            {
                ROOM_TRIGGERS_KEY: {
                    "url_patterns": [{"agent_id": "triage-1", "pattern": "github_pr"}]
                }
            }
        )
        assert matching_url_trigger_agents(
            triggers, "PR ready: https://github.com/acme/payments-api/pull/1482"
        ) == {"triage-1"}
        assert (
            matching_url_trigger_agents(
                triggers, "Issue link: https://github.com/acme/payments-api/issues/1482"
            )
            == set()
        )

    async def test_conversation_wakes_url_trigger_agent_even_in_mentions_only_room(
        self,
    ) -> None:
        triggers = room_triggers_in(
            {
                ROOM_TRIGGERS_KEY: {
                    "url_patterns": [{"agent_id": "triage-1", "pattern": "github_pr"}]
                }
            }
        )
        rules = ConversationRules(
            settings=ConversationSettings(
                window_seconds=300, default_routing=RoutingMode.MENTIONS_ONLY
            ),
            message_store=AsyncMock(),
            room_store=AsyncMock(),
            agent_store=AsyncMock(),
            room_role_store=AsyncMock(),
        )
        addressing = AsyncMock()
        addressing.resolve_sender = AsyncMock(return_value=SimpleNamespace(kind="user"))
        msg = ConversationMessage(
            event_id="$ev1",
            sender="@alice:switch",
            body="Can someone look at https://github.com/acme/payments-api/pull/1482?",
            content={
                "body": "Can someone look at https://github.com/acme/payments-api/pull/1482?"
            },
            thread_root_id=None,
            sent_at=datetime.now(UTC),
        )
        conv = rules.for_message(
            addressing=addressing,
            room_id="room-1",
            channel_type="channel_public",
            mode=RoutingMode.MENTIONS_ONLY,
            agent_id=None,
            message=msg,
            triggers=triggers,
        )
        triage = SimpleNamespace(id="triage-1")
        other = SimpleNamespace(id="other-agent")

        d_triage = await conv.decide(
            AsyncMock(), agent=triage, agent_user_id="@triage:s"
        )  # type: ignore[arg-type]
        d_other = await conv.decide(AsyncMock(), agent=other, agent_user_id="@other:s")  # type: ignore[arg-type]

        assert d_triage.route is ConversationRoute.URL_TRIGGER
        assert d_other.route is None

    async def test_url_trigger_never_fires_for_non_human_sender(self) -> None:
        triggers = room_triggers_in(
            {
                ROOM_TRIGGERS_KEY: {
                    "url_patterns": [{"agent_id": "triage-1", "pattern": "github_pr"}]
                }
            }
        )
        rules = ConversationRules(
            settings=ConversationSettings(
                window_seconds=300, default_routing=RoutingMode.MENTIONS_ONLY
            ),
            message_store=AsyncMock(),
            room_store=AsyncMock(),
            agent_store=AsyncMock(),
            room_role_store=AsyncMock(),
        )
        addressing = AsyncMock()
        addressing.resolve_sender = AsyncMock(
            return_value=SimpleNamespace(kind="agent")
        )
        msg = ConversationMessage(
            event_id="$ev2",
            sender="@bot:switch",
            body="https://github.com/acme/payments-api/pull/1482",
            content={"body": "https://github.com/acme/payments-api/pull/1482"},
            thread_root_id=None,
            sent_at=datetime.now(UTC),
        )
        conv = rules.for_message(
            addressing=addressing,
            room_id="room-1",
            channel_type="channel_public",
            mode=RoutingMode.MENTIONS_ONLY,
            agent_id=None,
            message=msg,
            triggers=triggers,
        )
        decision = await conv.decide(
            AsyncMock(),
            agent=SimpleNamespace(id="triage-1"),
            agent_user_id="@triage:s",  # type: ignore[arg-type]
        )
        assert decision.route is None

    @pytest.mark.parametrize(
        "marker",
        [ADMIN_MARKER, AUTO_REPLY_FLAG, SENDER_IS_APP_MARKER, REACTION_TRIGGER_MARKER],
    )
    def test_may_follow_rejects_system_and_reaction_trigger_messages(
        self, marker: str
    ) -> None:
        msg = ConversationMessage(
            event_id="$ev3",
            sender="@alice:switch",
            body="https://github.com/acme/payments-api/pull/1482",
            content={marker: True},
            thread_root_id=None,
            sent_at=datetime.now(UTC),
        )
        assert not may_follow(
            ConversationSettings(
                window_seconds=300, default_routing=RoutingMode.MENTIONS_ONLY
            ),
            channel_type="channel_public",
            message=msg,
        )


class TestReactionTriggers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("👀", "eyes"),
            ("eyes", "eyes"),
            (":eyes:", "eyes"),
            ("🛑", "stop"),
            ("octagonal_sign", "stop"),
            ("🧵", "thread"),
            ("thread", "thread"),
            ("✅", "check"),
            ("white_check_mark", "check"),
        ],
    )
    def test_emoji_normalization(self, raw: str, expected: str) -> None:
        assert normalize_trigger_emoji(raw) == expected

    def test_matches_opted_in_reactions_only_on_add_by_default(self) -> None:
        triggers = room_triggers_in(
            {
                ROOM_TRIGGERS_KEY: {
                    "reactions": [
                        {"agent_id": "triage-1", "emojis": ["eyes", "stop", "thread"]}
                    ]
                }
            }
        )
        emoji, agents = matching_reaction_trigger_agents(
            triggers, raw_reaction="👀", custom=False, added=True
        )
        assert emoji == "eyes"
        assert agents == ["triage-1"]

        _, removed_agents = matching_reaction_trigger_agents(
            triggers, raw_reaction="👀", custom=False, added=False
        )
        assert removed_agents == []

        _, custom_agents = matching_reaction_trigger_agents(
            triggers, raw_reaction="eyes", custom=True, added=True
        )
        assert custom_agents == []

    def test_reaction_deduper_blocks_duplicates_within_ttl_and_allows_after(
        self,
    ) -> None:
        deduper = ReactionDeduper(ttl_seconds=60.0, max_entries=4)
        assert not deduper.is_duplicate(
            room_id="r1",
            message_ref="m1",
            sender_id="u1",
            emoji="eyes",
            added=True,
            now=100.0,
        )
        assert deduper.is_duplicate(
            room_id="r1",
            message_ref="m1",
            sender_id="u1",
            emoji="eyes",
            added=True,
            now=120.0,
        )
        assert not deduper.is_duplicate(
            room_id="r1",
            message_ref="m1",
            sender_id="u1",
            emoji="eyes",
            added=True,
            now=161.0,
        )
        # Different sender on same message is NOT a duplicate.
        assert not deduper.is_duplicate(
            room_id="r1",
            message_ref="m1",
            sender_id="u2",
            emoji="eyes",
            added=True,
            now=162.0,
        )

    def test_format_reaction_trigger_message_mentions_agents_and_actor(self) -> None:
        text = format_reaction_trigger_message(
            agent_names=["pr-triage"],
            actor_label="Maya Chen",
            emoji="eyes",
            added=True,
            target_event_id="$ev99",
        )
        assert "@pr-triage" in text
        assert "Maya Chen" in text
        assert ":eyes:" in text
        assert "$ev99" in text
