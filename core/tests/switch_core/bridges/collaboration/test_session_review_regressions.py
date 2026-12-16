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
from .test_slack_status_line import _listed, _remarks


@pytest.mark.parametrize(
    ("status", "title", "counted"),
    [
        ("running", "Thinking · 1m 30s", "60 tool calls"),
        ("completed", "Worked for 1m 30s", "Switch session"),
    ],
)
def test_a_long_turn_draws_where_it_stands_and_counts_every_call(
    status, title, counted
):
    """A turn's finished calls fold into one done card that counts every call
    and lists only the newest, saying inside it how many it left out. The
    header says nothing of lines left out: a running turn's session card counts
    every call it made."""
    items = [
        _item(itemId=f"step-{i}", title=f"cmd {i}", description=f"Step {i}")
        for i in range(60)
    ]

    plan = render_activity_plan(items, _turn(status), elapsed_seconds=90).blocks[0]

    assert title in plan["title"]
    assert "not shown" not in plan["title"]
    assert [task["task_id"] for task in plan["tasks"]][-2:] == [
        "switch-done",
        "switch-session",
    ]
    assert plan["tasks"][-1]["title"] == counted
    done = plan["tasks"][-2]
    assert done["title"] == "Done: 60 tool calls"
    listing, remark = done["details"]["elements"]
    assert [line["elements"][0]["text"] for line in listing["elements"]] == [
        f"Step {i}" for i in range(59, 29, -1)
    ]
    assert remark["elements"][0]["text"] == "30 more not shown"


@pytest.mark.parametrize("render", [render_activity_plan, render_activity_stream])
def test_sixty_open_calls_list_only_the_newest_on_the_now_card(render):
    """Calls open at once are listed on the now card rather than drawn as
    cards of their own, so sixty of them are one card listing the newest and
    saying how many it left out."""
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

    now, session = plan["tasks"]
    assert (now["title"], now["status"]) == ("Running 60 tool calls", "in_progress")
    assert _listed(now) == [f"Step {i}" for i in range(59, 29, -1)]
    assert _remarks(now) == ["30 more not shown"]
    assert session["title"] == "60 tool calls"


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
