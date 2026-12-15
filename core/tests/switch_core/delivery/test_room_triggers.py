"""Unit tests for deterministic room triggers (`delivery/room_triggers.py`)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    PLATFORM_MARKER,
)
from switch_core.delivery.room_triggers import (
    KNOWN_URL_PATTERNS,
    SANDBOX_SAMPLE_EVENT_KEY,
    WORKFLOW_HANDOFF_KEY,
    WORKFLOW_KICKOFF_KEY,
    HandoffTriggerConfig,
    RoomTriggerConfig,
    TriggerDeduplicator,
    canonicalize_reaction,
    evaluate_message_triggers,
    evaluate_reaction_triggers,
    is_echo_suppressed,
    match_url_pattern,
    validate_schedule_trigger,
    validate_url_pattern,
)


class TestURLPatternMatchers:
    def test_known_registry_covers_all_rfc_patterns(self) -> None:
        assert {
            "github_pr",
            "linear_issue",
            "pagerduty_incident",
            "sentry_issue",
            "datadog_monitor",
        } <= KNOWN_URL_PATTERNS

    def test_github_pr_matcher_extracts_owner_repo_and_number(self) -> None:
        text = (
            "Please review https://github.com/acme-org/switch-api/pull/412/files?w=1."
        )
        matches = match_url_pattern("github_pr", text)
        assert len(matches) == 1
        m = matches[0]
        assert m.pattern == "github_pr"
        assert m.service == "github"
        assert m.groups == {"owner": "acme-org", "repo": "switch-api", "number": "412"}
        assert m.dedupe_key == "github_pr:acme-org/switch-api/412"

    def test_linear_issue_matcher(self) -> None:
        text = "Tracking in https://linear.app/acme/issue/ENG-142/fix-checkout-5xx)"
        matches = match_url_pattern("linear_issue", text)
        assert len(matches) == 1
        assert matches[0].groups == {"workspace": "acme", "issue_key": "ENG-142"}
        assert matches[0].dedupe_key == "linear_issue:acme/eng-142"

    def test_pagerduty_incident_matcher(self) -> None:
        text = "Alert fired: https://acme-ops.pagerduty.com/incidents/Q2A9B8C7D6"
        matches = match_url_pattern("pagerduty_incident", text)
        assert len(matches) == 1
        assert matches[0].groups == {
            "subdomain": "acme-ops",
            "incident_id": "Q2A9B8C7D6",
        }
        assert matches[0].dedupe_key == "pagerduty_incident:acme-ops/q2a9b8c7d6"

    def test_sentry_issue_matcher_supports_subdomain_and_org_path(self) -> None:
        text = (
            "Primary: https://acme.sentry.io/issues/99887766/ "
            "and legacy: https://sentry.io/organizations/beta-org/issues/11223344/"
        )
        matches = match_url_pattern("sentry_issue", text)
        assert len(matches) == 2
        assert matches[0].groups == {"org": "acme", "issue_id": "99887766"}
        assert matches[1].groups == {"org": "beta-org", "issue_id": "11223344"}

    def test_datadog_monitor_matcher_supports_regional_sites(self) -> None:
        text = (
            "US1: https://app.datadoghq.com/monitors/12345678 "
            "EU: https://app.datadoghq.eu/monitors/87654321 "
            "US5: https://app.us5.datadoghq.com/monitors/55555"
        )
        matches = match_url_pattern("datadog_monitor", text)
        assert len(matches) == 3
        assert matches[0].groups == {"site": "datadoghq.com", "monitor_id": "12345678"}
        assert matches[1].groups == {"site": "datadoghq.eu", "monitor_id": "87654321"}
        assert matches[2].groups == {
            "site": "us5.datadoghq.com",
            "monitor_id": "55555",
        }

    def test_same_entity_repeated_in_one_message_deduplicates(self) -> None:
        text = (
            "Check https://github.com/Acme/Repo/pull/7 and also "
            "https://github.com/acme/repo/pull/7/commits"
        )
        matches = match_url_pattern("github_pr", text)
        assert len(matches) == 1

    def test_unknown_pattern_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown url_pattern"):
            validate_url_pattern("not_a_real_pattern")


class TestCanonicalReactions:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("🚨", "rotating_light"),
            ("rotating_light", "rotating_light"),
            (":rotating_light:", "rotating_light"),
            ("siren", "rotating_light"),
            ("👀", "eyes"),
            (":eyes:", "eyes"),
            ("👍", "thumbsup"),
            ("+1::skin-tone-3", "thumbsup"),
            ("✅", "check"),
            ("white_check_mark", "check"),
            ("🛡️", "shield"),
            ("🚀", "rocket"),
        ],
    )
    def test_normalizes_unicode_and_short_names(self, raw: str, expected: str) -> None:
        assert canonicalize_reaction(raw) == expected

    def test_custom_reaction_strips_colons(self) -> None:
        assert canonicalize_reaction(":ship_it:", custom=True) == "ship_it"

    def test_empty_reaction_raises(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            canonicalize_reaction("   ")


class TestScheduleValidation:
    def test_valid_cron_returns_next_utc_run(self) -> None:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        nxt = validate_schedule_trigger("0 9 * * 1-5", "America/New_York", now=now)
        assert nxt > now
        assert nxt.tzinfo == UTC

    def test_invalid_cron_raises(self) -> None:
        with pytest.raises(ValueError, match="not a cron rule"):
            validate_schedule_trigger("not a cron", "UTC")

    def test_invalid_timezone_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown timezone"):
            validate_schedule_trigger("0 9 * * *", "Mars/Olympus")


class TestEchoSuppressionAndDeduplication:
    def test_echo_suppression_blocks_agents_and_system_markers(self) -> None:
        assert is_echo_suppressed(sender_kind="agent") is True
        assert is_echo_suppressed(sender_kind="system") is True
        assert is_echo_suppressed(sender_kind="bot") is True
        assert (
            is_echo_suppressed(sender_kind="human", content={ADMIN_MARKER: True})
            is True
        )
        assert (
            is_echo_suppressed(sender_kind="human", content={PLATFORM_MARKER: True})
            is True
        )
        assert (
            is_echo_suppressed(sender_kind="human", content={AUTO_REPLY_FLAG: True})
            is True
        )
        assert (
            is_echo_suppressed(
                sender_kind="human", content={WORKFLOW_KICKOFF_KEY: True}
            )
            is True
        )
        assert (
            is_echo_suppressed(
                sender_kind="human", content={WORKFLOW_HANDOFF_KEY: True}
            )
            is True
        )

    def test_human_messages_and_sandbox_sample_events_are_not_suppressed(self) -> None:
        assert is_echo_suppressed(sender_kind="human", content={"body": "hi"}) is False
        assert (
            is_echo_suppressed(
                sender_kind="system",
                content={SANDBOX_SAMPLE_EVENT_KEY: True},
            )
            is False
        )

    def test_deduplicator_window_and_expiry(self) -> None:
        now = [100.0]
        dedupe = TriggerDeduplicator(
            window_seconds=60.0, max_entries=2, clock=lambda: now[0]
        )

        assert dedupe.claim("room-1", "url_pattern", "github_pr:a/b/1") is True
        assert dedupe.claim("room-1", "url_pattern", "github_pr:a/b/1") is False
        # Different room is independent.
        assert dedupe.claim("room-2", "url_pattern", "github_pr:a/b/1") is True

        # Advance past TTL window -> allowed again.
        now[0] = 161.0
        assert dedupe.claim("room-1", "url_pattern", "github_pr:a/b/1") is True

    def test_evaluate_message_triggers_respects_echo_and_dedupe(self) -> None:
        now = [10.0]
        dedupe = TriggerDeduplicator(window_seconds=60.0, clock=lambda: now[0])
        triggers = [RoomTriggerConfig(kind="url_pattern", pattern="pagerduty_incident")]

        # Agent echo suppressed.
        assert (
            evaluate_message_triggers(
                room_id="rm-1",
                body="https://acme.pagerduty.com/incidents/P12345",
                triggers=triggers,
                sender_kind="agent",
                deduplicator=dedupe,
            )
            == []
        )

        # Human message fires once, duplicate within window is suppressed.
        first = evaluate_message_triggers(
            room_id="rm-1",
            body="https://acme.pagerduty.com/incidents/P12345",
            triggers=triggers,
            sender_kind="human",
            deduplicator=dedupe,
        )
        assert len(first) == 1
        assert first[0].pattern == "pagerduty_incident"

        second = evaluate_message_triggers(
            room_id="rm-1",
            body="Re-pasting https://acme.pagerduty.com/incidents/P12345",
            triggers=triggers,
            sender_kind="human",
            deduplicator=dedupe,
        )
        assert second == []

    def test_evaluate_reaction_triggers_and_deterministic_handoffs(self) -> None:
        dedupe = TriggerDeduplicator(window_seconds=60.0)
        triggers = [
            RoomTriggerConfig(kind="reaction", emojis=("rotating_light", "eyes"))
        ]
        handoffs = [
            HandoffTriggerConfig(
                from_room="triage",
                to_room="incident",
                label="when 5xx > 2% or 🚨",
                deterministic_reactions=("rotating_light",),
            )
        ]

        # Reaction removal never fires.
        t_rem, h_rem = evaluate_reaction_triggers(
            room_id="rm-triage",
            message_ref="evt-1",
            raw_reaction="🚨",
            added=False,
            triggers=triggers,
            handoffs=handoffs,
            deduplicator=dedupe,
        )
        assert t_rem == []
        assert h_rem == []

        # Reaction addition fires both room trigger and deterministic handoff.
        t_add, h_add = evaluate_reaction_triggers(
            room_id="rm-triage",
            message_ref="evt-1",
            raw_reaction="🚨",
            added=True,
            triggers=triggers,
            handoffs=handoffs,
            deduplicator=dedupe,
        )
        assert len(t_add) == 1
        assert t_add[0].reaction == "rotating_light"
        assert len(h_add) == 1
        assert h_add[0].from_room == "triage"
        assert h_add[0].to_room == "incident"

        # Duplicate reaction on same message is deduplicated.
        t_dup, h_dup = evaluate_reaction_triggers(
            room_id="rm-triage",
            message_ref="evt-1",
            raw_reaction=":rotating_light:",
            added=True,
            triggers=triggers,
            handoffs=handoffs,
            deduplicator=dedupe,
        )
        assert t_dup == []
        assert h_dup == []


class TestCrossPlatformEmojiAndUrlEdgeCases:
    def test_recheck_and_status_circles_canonicalize_across_platforms(self) -> None:
        from switch_core.bridges.collaboration.reactions import (
            to_slack_shortcode,
            to_unicode_emoji,
        )

        # 🔄 <-> arrows_counterclockwise (Slack vs Discord re-check trigger)
        assert canonicalize_reaction("🔄") == "arrows_counterclockwise"
        assert canonicalize_reaction("🔄️") == "arrows_counterclockwise"
        assert (
            canonicalize_reaction("arrows_counterclockwise")
            == "arrows_counterclockwise"
        )
        assert (
            canonicalize_reaction(":arrows_counterclockwise:")
            == "arrows_counterclockwise"
        )
        assert to_slack_shortcode("🔄") == "arrows_counterclockwise"
        assert to_unicode_emoji("arrows_counterclockwise") == "🔄"
        assert to_unicode_emoji(":arrows_counterclockwise:") == "🔄"

        # Status circles match between Unicode (Discord) and shortcodes (Slack)
        for glyph, short in (
            ("🔵", "large_blue_circle"),
            ("🟡", "large_yellow_circle"),
            ("🔴", "red_circle"),
            ("🟢", "large_green_circle"),
        ):
            assert canonicalize_reaction(glyph) == short
            assert canonicalize_reaction(short) == short
            assert to_slack_shortcode(glyph) == short
            assert to_unicode_emoji(short) == glyph

        # Variation-selector & skin-tone normalization prevents key drift
        assert to_unicode_emoji("⚠") == "⚠️"
        assert to_unicode_emoji(":warning:") == "⚠️"
        assert to_unicode_emoji("+1::skin-tone-2") == "👍"
        assert to_slack_shortcode("👍🏽") == "thumbsup"
        assert to_slack_shortcode("🐛") == "bug"
        assert to_unicode_emoji("bug") == "🐛"

    def test_url_triggers_match_trailing_punctuation_and_slash(self) -> None:
        for text in (
            "Please review https://github.com/acme/api/pull/42.",
            "Can you check https://github.com/acme/api/pull/42?",
            "Urgent https://github.com/acme/api/pull/42!",
            "https://github.com/acme/api/pull/42/",
        ):
            matches = match_url_pattern("github_pr", text)
            assert len(matches) == 1, f"Expected match for {text!r}"
            assert matches[0].dedupe_key == "github_pr:acme/api/42"

    def test_evaluate_message_triggers_commit_false_does_not_consume_dedupe(
        self,
    ) -> None:
        dedupe = TriggerDeduplicator()
        triggers = [RoomTriggerConfig(kind="url_pattern", pattern="github_pr")]
        body = "https://github.com/acme/api/pull/99"

        first = evaluate_message_triggers(
            room_id="rm-1",
            body=body,
            triggers=triggers,
            deduplicator=dedupe,
            commit=False,
        )
        second = evaluate_message_triggers(
            room_id="rm-1",
            body=body,
            triggers=triggers,
            deduplicator=dedupe,
            commit=False,
        )
        assert len(first) == 1
        assert len(second) == 1
        assert not dedupe.is_duplicate("rm-1", "url_pattern", first[0].dedupe_key)

        assert dedupe.claim("rm-1", "url_pattern", first[0].dedupe_key)
        third = evaluate_message_triggers(
            room_id="rm-1",
            body=body,
            triggers=triggers,
            deduplicator=dedupe,
            commit=False,
        )
        assert third == []

    def test_format_handoff_body_prepends_target_agent_mentions(self) -> None:
        from switch_core.bridges.agent.operations.workflows import _format_handoff_body

        body = _format_handoff_body(
            source_room_name="alerts-triage",
            summary="5xx spike on checkout",
            severity="sev1",
            correlation_id="inc-42",
            hop_depth=1,
            target_handles=["deploy-investigator", "postmortem-scribe"],
        )
        assert body.startswith(
            "@deploy-investigator @postmortem-scribe [Handoff from alerts-triage] [SEV1]"
        )

    def test_slack_post_text_preserves_rich_text_link_urls_in_app_alerts(self) -> None:
        from switch_core.bridges.collaboration.slack.adapter import SlackAdapter

        adapter = SlackAdapter.__new__(SlackAdapter)
        msg: dict[str, object] = {
            "bot_id": "B123",
            "text": "Triggered: High 5xx rate",
            "blocks": [
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_section",
                            "elements": [
                                {"type": "text", "text": "Open "},
                                {
                                    "type": "link",
                                    "url": "https://acme.pagerduty.com/incidents/P98765",
                                    "text": "Incident P98765",
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        extracted = adapter._post_text(msg)
        assert "https://acme.pagerduty.com/incidents/P98765" in extracted
