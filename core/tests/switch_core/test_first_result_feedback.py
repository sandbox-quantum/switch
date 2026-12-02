"""Tests for first-result confirmation prompt and feedback recording."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from switch_core.bridges.agent.commands import AGENT_GREETINGS
from switch_core.first_result_feedback import (
    BUDDY_FIRST_AGENT_META,
    FIRST_RESULT_ANSWER_META,
    FIRST_RESULT_FEEDBACK_KEY,
    FIRST_RESULT_NO_ID,
    FIRST_RESULT_PROMPTED_META,
    FIRST_RESULT_YES_ID,
    build_first_result_extra_content,
    build_first_result_ui_spec,
    first_result_settled_label,
    is_substantive_first_reply,
    normalize_feedback_surface,
    preserve_first_result_metadata,
    record_first_result_feedback,
)
from switch_core.ui_spec import (
    UI_CONTENT_KEY,
    button_action,
    card_buttons,
    parse_ui_spec,
    pressed_button,
)


def test_first_result_ui_spec_is_valid_rich_card_with_both_buttons() -> None:
    raw = build_first_result_ui_spec("agent-123")
    spec = parse_ui_spec(raw)
    assert spec is not None

    buttons = card_buttons(spec)
    assert [b.id for b in buttons] == [FIRST_RESULT_YES_ID, FIRST_RESULT_NO_ID]
    yes_action, yes_value = button_action(buttons[0])
    no_action, no_value = button_action(buttons[1])
    yes_btn = pressed_button(spec, yes_action, yes_value)
    no_btn = pressed_button(spec, no_action, no_value)
    assert yes_btn is not None and yes_btn.label == "Yes, useful"
    assert no_btn is not None and no_btn.label == "Not quite"


def test_build_extra_content_includes_ui_and_feedback_metadata() -> None:
    extra = build_first_result_extra_content(
        agent_id="agent-123", agent_name="Daily Catch-up"
    )
    assert UI_CONTENT_KEY in extra
    assert extra["com.switch.first_result_feedback"] == {
        "kind": "first_result",
        "agent_id": "agent-123",
        "agent_name": "Daily Catch-up",
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("I finished without replying.", False),
        ("I finished without replying. The turn failed: rate limit.", False),
        ("Was this first answer useful?", False),
        ("Here is your morning brief across GitHub and Jira.", True),
    ],
)
def test_is_substantive_first_reply(body: str | None, expected: bool) -> None:
    assert is_substantive_first_reply(body, agent_name="dev-catchup") is expected


def test_every_agent_greeting_is_excluded_from_substantive_replies() -> None:
    for template in AGENT_GREETINGS:
        greeting = template.format(name="dev-catchup")
        assert is_substantive_first_reply(greeting, agent_name="dev-catchup") is False
        assert is_substantive_first_reply(greeting) is False


def test_preserve_first_result_metadata_survives_reregistration() -> None:
    existing = {
        BUDDY_FIRST_AGENT_META: True,
        FIRST_RESULT_PROMPTED_META: True,
        FIRST_RESULT_ANSWER_META: "yes",
        "other": "old",
    }
    merged = preserve_first_result_metadata(existing, {"provider": "claude"})
    assert merged == {
        "provider": "claude",
        BUDDY_FIRST_AGENT_META: True,
        FIRST_RESULT_PROMPTED_META: True,
        FIRST_RESULT_ANSWER_META: "yes",
    }
    assert preserve_first_result_metadata(None, {"provider": "claude"}) == {
        "provider": "claude"
    }


def test_normalize_feedback_surface() -> None:
    assert normalize_feedback_surface("Slack") == "slack"
    assert normalize_feedback_surface("web") == "web"
    assert normalize_feedback_surface("console") == "console"
    assert normalize_feedback_surface("unknown_bridge") == "other"
    assert normalize_feedback_surface(None) == "other"


def test_settled_labels() -> None:
    assert "glad that helped" in first_result_settled_label(True, "Daily Catch-up")
    no_label = first_result_settled_label(False, "Daily Catch-up")
    assert "Daily Catch-up" in no_label
    assert "switch-buddy" in no_label


async def test_record_first_result_feedback_is_idempotent(monkeypatch) -> None:
    class _FakeSession:
        def __init__(self) -> None:
            self.flushed = 0

        async def flush(self) -> None:
            self.flushed += 1

    monkeypatch.setattr(
        "switch_core.first_result_feedback.flag_modified", lambda _obj, _attr: None
    )
    agent = SimpleNamespace(
        metadata_={"buddy_first_agent": True},
        created_at=datetime.now(UTC) - timedelta(seconds=120),
    )
    telemetry = MagicMock()
    telemetry.enabled = True
    session = _FakeSession()

    newly, answer = await record_first_result_feedback(
        session,  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        helpful=True,
        surface="slack",
        telemetry=telemetry,
    )
    assert (newly, answer) == (True, "yes")
    assert agent.metadata_[FIRST_RESULT_ANSWER_META] == "yes"
    assert session.flushed == 1
    assert telemetry.emit.call_count == 1
    event_name = telemetry.emit.call_args.args[0]
    event_props = telemetry.emit.call_args.kwargs
    assert event_name == "first_useful_result"
    assert event_props["helpful"] is True
    assert event_props["surface"] == "slack"
    assert 100.0 <= event_props["seconds_since_agent_created"] <= 150.0

    # Second click does not overwrite or double-emit.
    newly_again, answer_again = await record_first_result_feedback(
        session,  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        helpful=False,
        surface="web",
        telemetry=telemetry,
    )
    assert (newly_again, answer_again) == (False, "yes")
    assert agent.metadata_[FIRST_RESULT_ANSWER_META] == "yes"
    assert telemetry.emit.call_count == 1


async def test_gateway_feedback_route_emits_telemetry_and_enforces_owner(
    monkeypatch,
) -> None:
    from contextlib import asynccontextmanager

    from switch_core.gateway.chats import (
        FirstResultFeedbackRequest,
        answer_first_result_feedback,
    )

    owner_agent = SimpleNamespace(
        id="agent-1",
        owner_id="user-owner",
        metadata_={BUDDY_FIRST_AGENT_META: True},
        created_at=datetime.now(UTC) - timedelta(seconds=60),
    )
    msg = SimpleNamespace(
        content={
            FIRST_RESULT_FEEDBACK_KEY: {
                "kind": "first_result",
                "agent_id": "agent-1",
                "agent_name": "Daily Catch-up",
            }
        }
    )

    class _FakeExecResult:
        def scalar_one_or_none(self):
            return msg

    class _FakeSession:
        async def execute(self, _stmt):
            return _FakeExecResult()

        async def get(self, _model, _pk):
            return owner_agent

        async def flush(self):
            pass

        async def commit(self):
            pass

    @asynccontextmanager
    async def _fake_tenant_session(_sf, _tid):
        yield _FakeSession()

    telemetry = MagicMock()
    telemetry.enabled = True
    monkeypatch.setattr("switch_core.gateway.chats.require_tenant_id", lambda: "t-1")
    monkeypatch.setattr(
        "switch_core.gateway.chats.tenant_session", _fake_tenant_session
    )
    monkeypatch.setattr(
        "switch_core.gateway.dependencies.current_telemetry", lambda: telemetry
    )
    monkeypatch.setattr(
        "switch_core.first_result_feedback.flag_modified", lambda _obj, _attr: None
    )

    service = SimpleNamespace(
        session_factory=None,
        require_member=AsyncMock(return_value=(SimpleNamespace(id="room-1"), None)),
    )

    # Non-owner gets 403 and no telemetry is emitted.
    with pytest.raises(HTTPException) as exc_info:
        await answer_first_result_feedback(
            room_id="room-1",
            message_id="ev-1",
            req=FirstResultFeedbackRequest(helpful=True, surface="web"),
            user=SimpleNamespace(id="user-teammate"),  # type: ignore[arg-type]
            service=service,  # type: ignore[arg-type]
        )
    assert exc_info.value.status_code == 403
    assert telemetry.emit.call_count == 0

    # Owner succeeds and emits first_useful_result via current_telemetry().
    resp = await answer_first_result_feedback(
        room_id="room-1",
        message_id="ev-1",
        req=FirstResultFeedbackRequest(helpful=True, surface="console"),
        user=SimpleNamespace(id="user-owner"),  # type: ignore[arg-type]
        service=service,  # type: ignore[arg-type]
    )
    assert resp.answer == "yes"
    assert telemetry.emit.call_count == 1
    assert telemetry.emit.call_args.args[0] == "first_useful_result"
    assert telemetry.emit.call_args.kwargs["helpful"] is True
    assert telemetry.emit.call_args.kwargs["surface"] == "console"
    assert telemetry.emit.call_args.kwargs["seconds_since_agent_created"] >= 50.0


@pytest.mark.asyncio
async def test_mark_buddy_first_agent_if_eligible_only_marks_first() -> None:
    from unittest.mock import patch

    from switch_core.first_result_feedback import (
        BUDDY_FIRST_AGENT_META,
        mark_buddy_first_agent_if_eligible,
    )

    agent = SimpleNamespace(id="agent-1", metadata_={})

    session = MagicMock()
    session.get = AsyncMock(return_value=agent)
    session.flush = AsyncMock()
    exec_none = MagicMock()
    exec_none.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=exec_none)

    with (
        patch(
            "switch_core.telemetry.origins.is_buddy", new=AsyncMock(return_value=True)
        ),
        patch("switch_core.first_result_feedback.flag_modified"),
    ):
        marked = await mark_buddy_first_agent_if_eligible(
            session,
            agent_id="agent-1",
            owner_id="owner-1",
            creator_agent_id="buddy-1",
        )
    assert marked is True
    assert agent.metadata_[BUDDY_FIRST_AGENT_META] is True

    exec_existing = MagicMock()
    exec_existing.scalar_one_or_none.return_value = "agent-1"
    session.execute = AsyncMock(return_value=exec_existing)
    with patch(
        "switch_core.telemetry.origins.is_buddy", new=AsyncMock(return_value=True)
    ):
        marked_second = await mark_buddy_first_agent_if_eligible(
            session,
            agent_id="agent-2",
            owner_id="owner-1",
            creator_agent_id="buddy-1",
        )
    assert marked_second is False


@pytest.mark.asyncio
async def test_report_activity_completed_turn_triggers_first_result_feedback() -> None:
    from datetime import UTC, datetime
    from unittest.mock import patch

    from switch_core.bridges.agent.api.activity_routes import (
        ActivityReport,
        report_activity,
    )

    agent = SimpleNamespace(id="agent-1")
    protocol = MagicMock()
    protocol.maybe_post_first_result_feedback_for_room = AsyncMock()

    body = ActivityReport(
        turn_id="turn-1",
        item_id="turn",
        kind="turn",
        revision=2,
        status="completed",
        title="",
        text="",
        command_id=None,
        room_id="room-1",
        thread_id="sw_user_msg",
        message_id="sw_user_msg",
        occurred_at=datetime.now(UTC),
    )
    with patch(
        "switch_core.bridges.agent.api.activity_routes.AgentSessionActivityService"
    ) as svc_cls:
        svc_cls.return_value.report_item = AsyncMock(return_value=True)
        receipt = await report_activity(
            session_id="sess-1",
            body=body,
            agent=agent,  # type: ignore[arg-type]
            factory=MagicMock(),
            announcer=None,
            protocol=protocol,
        )

    assert receipt.recorded is True
    protocol.maybe_post_first_result_feedback_for_room.assert_awaited_once_with(
        agent_id="agent-1",
        room_id="room-1",
    )


@pytest.mark.asyncio
async def test_report_activity_swallows_feedback_hook_errors() -> None:
    from datetime import UTC, datetime
    from unittest.mock import patch

    from switch_core.bridges.agent.api.activity_routes import (
        ActivityReport,
        report_activity,
    )

    agent = SimpleNamespace(id="agent-1")
    protocol = MagicMock()
    protocol.maybe_post_first_result_feedback_for_room = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    body = ActivityReport(
        turn_id="turn-1",
        item_id="turn",
        kind="turn",
        revision=2,
        status="completed",
        title="",
        text="",
        command_id=None,
        room_id="room-1",
        thread_id="sw_user_msg",
        message_id="sw_user_msg",
        occurred_at=datetime.now(UTC),
    )
    with patch(
        "switch_core.bridges.agent.api.activity_routes.AgentSessionActivityService"
    ) as svc_cls:
        svc_cls.return_value.report_item = AsyncMock(return_value=True)
        receipt = await report_activity(
            session_id="sess-1",
            body=body,
            agent=agent,  # type: ignore[arg-type]
            factory=MagicMock(),
            announcer=None,
            protocol=protocol,
        )
    assert receipt.recorded is True
