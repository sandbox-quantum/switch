"""Tests for first-result confirmation prompt and feedback recording."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from switch_core.first_result_feedback import (
    FIRST_RESULT_ANSWER_META,
    FIRST_RESULT_NO_ID,
    FIRST_RESULT_YES_ID,
    build_first_result_extra_content,
    build_first_result_ui_spec,
    first_result_settled_label,
    is_substantive_first_reply,
    normalize_feedback_surface,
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
        ("Hi! I'm here to help — mention @dev-catchup anytime.", False),
        ("I finished without replying.", False),
        ("Here is your morning brief across GitHub and Jira.", True),
    ],
)
def test_is_substantive_first_reply(body: str | None, expected: bool) -> None:
    assert is_substantive_first_reply(body) is expected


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
    agent = SimpleNamespace(metadata_={"buddy_first_agent": True})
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
    telemetry.emit.assert_called_once_with(
        "first_useful_result", helpful=True, surface="slack"
    )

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
