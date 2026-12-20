"""Regression cases from the Slack activity and permission review."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from switch_core.bridges.collaboration import cooldown as cooldown_module
from switch_core.bridges.collaboration.adapter import RichContentThrottled, TurnActivity
from switch_core.bridges.collaboration.session.renderers.slack import (
    render_activity_plan,
    render_activity_stream,
    render_request,
)
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.sessions.contract import (
    Answer,
    ApprovalContent,
    ApprovalOption,
    ApprovalResult,
    QuestionsResult,
)

from .session_fixtures import _item, _turn
from .test_session_questions_cards import FORM, _requests


@pytest.mark.parametrize(
    ("status", "title"),
    [("running", "Thinking"), ("completed", "Worked for 1m 30s")],
)
def test_a_long_turn_lists_its_newest_calls_and_says_how_many_it_dropped(status, title):
    """A turn with more calls than Slack takes cards keeps the newest, each a
    card of its own, under a first card counting the ones left out."""
    items = [
        _item(itemId=f"step-{i}", title=f"cmd {i}", description=f"Step {i}")
        for i in range(60)
    ]

    plan = render_activity_plan(items, _turn(status), elapsed_seconds=90).blocks[0]

    assert title in plan["title"]
    titles = [task["title"] for task in plan["tasks"]]
    assert len(titles) == 50
    kept = [title for title in titles if title.startswith("Step ")]
    assert kept == [f"Step {i} · OK" for i in range(60 - len(kept), 60)]
    assert titles[0] == f"{60 - len(kept)} earlier steps not shown"


@pytest.mark.parametrize("render", [render_activity_plan, render_activity_stream])
def test_sixty_open_calls_are_a_card_each_up_to_what_slack_takes(render):
    """Calls open at once are each a spinning card: the newest leads the
    status, and a first card counts the ones left out."""
    items = [
        _item(
            itemId=f"step-{i}",
            title=f"cmd {i}",
            description=f"Step {i}",
            status="in-progress",
        )
        for i in range(60)
    ]

    plan = render(items, _turn("running"), elapsed_seconds=90).blocks[0]

    assert plan["title"] == "Step 59 · 1m"
    dropped, *running = plan["tasks"]
    assert dropped["title"] == "11 earlier steps not shown"
    assert [(task["title"], task["status"]) for task in running] == [
        (f"Step {i}", "in_progress") for i in range(11, 60)
    ]


def test_a_finished_plan_counts_the_steps_it_ran_not_the_ones_it_shows():
    items = [
        _item(itemId=f"step-{i}", title=f"cmd {i}", description=f"Step {i}")
        for i in range(60)
    ]

    plan = render_activity_plan(items, _turn("completed"), elapsed_seconds=90).blocks[0]

    assert "60 tool calls" in plan["title"]


def text_size(value):
    if isinstance(value, dict):
        return len(value.get("text", "")) + sum(
            text_size(v) for k, v in value.items() if k != "text"
        )
    if isinstance(value, list):
        return sum(text_size(v) for v in value)
    return 0


@pytest.mark.parametrize("kind", ["approval", "questions"])
def test_resolved_details_have_a_combined_budget_and_keep_the_answer(kind):
    request = _requests("formAnswerLifecycle")["request-form"]
    if kind == "approval":
        request = request.model_copy(
            update={
                "content": ApprovalContent(
                    kind="approval",
                    title="command " * 1000,
                    detail="description " * 1000,
                    options=[
                        ApprovalOption(
                            option_id="yes", label="ALLOW " * 100, decision="accept"
                        )
                    ],
                ),
                "result": request.result.model_copy(
                    update={"result": ApprovalResult(kind="approval", option_id="yes")}
                ),
            }
        )
    else:
        questions = [
            request.content.questions[i % 3].model_copy(
                update={
                    "question_id": f"q{i}",
                    "title": "title " * 40,
                    "prompt": "prompt " * 1000,
                }
            )
            for i in range(20)
        ]
        request = request.model_copy(
            update={
                "content": request.content.model_copy(
                    update={"title": "context " * 1000, "questions": questions}
                ),
                "result": request.result.model_copy(
                    update={
                        "result": QuestionsResult(
                            kind="questions",
                            answers=[
                                Answer(
                                    question_id=q.question_id,
                                    selected_option_ids=[],
                                    custom_text="ANSWER " * 100,
                                )
                                for q in questions
                            ],
                        )
                    }
                ),
            }
        )
    message = render_request(
        request, FORM, responder_external_id="UOWNER", responder_name="Owner"
    )
    details = message.blocks[0]["tasks"][0]["details"]
    assert text_size(details) <= 2800
    assert "ALLOW" in str(details) if kind == "approval" else "ANSWER" in str(details)
    assert "UOWNER" in str(details)


async def test_slack_update_cooldown_honors_retry_after_across_messages(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(
        cooldown_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="test", app_token="test", workspace_id="T1"
        )
    )
    response = SlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/chat.update",
        req_args={},
        data={"ok": False, "error": "ratelimited"},
        headers={"Retry-After": "17"},
        status_code=429,
    )
    update = AsyncMock(side_effect=[SlackApiError("rate limited", response), None])
    monkeypatch.setattr(adapter, "update_blocks", update)
    content = TurnActivity([], _turn(), status_only=True)
    with pytest.raises(RichContentThrottled) as first:
        await adapter.update_rich("C1", "Agent", "C1:1", content, None)
    assert first.value.retry_after == 17
    clock[0] += 16
    with pytest.raises(RichContentThrottled):
        await adapter.update_rich("C1", "Agent", "C1:2", content, None)
    assert update.await_count == 1
    clock[0] += 1
    await adapter.update_rich("C1", "Agent", "C1:2", content, None)
    assert update.await_count == 2


@pytest.mark.parametrize("limit", [0, 1, 5])
def test_truncate_respects_even_empty_budget(limit):
    from switch_core.bridges.collaboration.session.renderers.slack import _truncate

    assert len(_truncate("x" * 1000, limit)) == limit
