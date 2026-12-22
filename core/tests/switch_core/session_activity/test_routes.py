from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from switch_core.bridges.agent.api.activity_routes import router
from switch_core.bridges.agent.auth import get_agent_from_scope
from switch_core.bridges.agent.dependencies import (
    get_activity_allowance,
    get_session_factory,
    get_telemetry,
)
from switch_core.db.models import Agent, ApprovalRequest, TenantUsage
from switch_core.session_activity.allowance import ActivityAllowance
from switch_core.session_activity.service import ApprovalOption, PlatformPerson
from switch_core.sessions.contract import Answer, QuestionsResult
from switch_core.sessions.errors import SessionError
from switch_core.sessions.http import session_error_response
from tests.telemetry_records import recording_telemetry

from .conftest import AGENT, make_agent, pick

SESSION = "session-demo"


def _app(session_factory, allowance: ActivityAllowance) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(SessionError, session_error_response)
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_activity_allowance] = lambda: allowance
    app.dependency_overrides[get_agent_from_scope] = lambda: Agent(id=AGENT)
    return app


@pytest.fixture
async def client(service, session_factory):
    generous = ActivityAllowance(
        burst=1000, per_second=100, max_rows_per_agent=1000, max_rows_per_session=1000
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session_factory, generous)),
        base_url="http://test",
    ) as http:
        yield http


def _activity(**overrides):
    body = {
        "turn_id": "turn-1",
        "item_id": "tool-1",
        "kind": "tool-activity",
        "revision": 1,
        "status": "in-progress",
        "title": "Ran `pytest`",
        "text": "12 passed",
        "command_id": None,
        "room_id": None,
        "thread_id": None,
        "message_id": None,
        "occurred_at": "2026-09-23T12:00:00Z",
    }
    body.update(overrides)
    return body


def _approval(**overrides):
    body = {
        "request_id": "req-1",
        "turn_id": "turn-1",
        "kind": "approval",
        "title": "Run `rm -rf build`?",
        "detail": None,
        "options": [
            {"id": "allow", "label": "Allow", "decision": "accept"},
            {"id": "deny", "label": "Deny", "decision": "decline"},
        ],
        "questions": [],
        "room_id": None,
        "thread_id": None,
        "expires_at": None,
    }
    body.update(overrides)
    return body


async def test_a_status_that_is_not_the_kinds_is_a_422_with_its_code(client):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity", json=_activity(status="running")
    )
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_EVENT"


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "tool.exploded"},
        {"revision": -1},
        {"title": "x" * 501},
        {"text": "x" * 8001},
        {"unexpected": 1},
        {"kind": "user-message", "status": "completed", "delivery": "sideways"},
        {"delivery": "steered"},
        {"description": "x" * 501},
        {"tool": "x" * 501},
        {"output_tokens": -1},
        {"kind": "user-message", "status": "completed", "description": "Asks"},
        {"kind": "user-message", "status": "completed", "tool": "Bash"},
        {"output_tokens": 12},
    ],
)
async def test_malformed_activity_is_a_422(client, overrides):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity", json=_activity(**overrides)
    )
    assert response.status_code == 422


async def test_a_message_steered_mid_turn_is_recorded_as_such(client, service):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_activity(
            item_id="user-correction",
            kind="user-message",
            status="completed",
            title="",
            text="Use the other file",
            delivery="steered",
        ),
    )
    assert response.json() == {"recorded": True}
    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    assert [(row.item_id, row.delivery) for row in rows] == [
        ("user-correction", "steered")
    ]


async def test_a_calls_description_and_the_turns_tokens_are_recorded(client, service):
    turn = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_activity(
            item_id="turn",
            kind="turn",
            status="running",
            title="",
            text="",
            command_id="command-1",
            output_tokens=356,
        ),
    )
    call = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_activity(description="Run the unit tests"),
    )
    assert turn.json() == {"recorded": True}
    assert call.json() == {"recorded": True}
    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    assert {row.item_id: (row.description, row.output_tokens) for row in rows} == {
        "turn": (None, 356),
        "tool-1": ("Run the unit tests", None),
    }


async def test_the_tool_a_call_used_is_recorded(client, service):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity", json=_activity(tool="Bash")
    )
    assert response.json() == {"recorded": True}
    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    assert [(row.item_id, row.tool) for row in rows] == [("tool-1", "Bash")]


async def test_a_turns_background_work_is_recorded(client, service):
    background = [{"task_id": "b1", "description": "Watch the build", "kind": "shell"}]
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_activity(
            item_id="turn",
            kind="turn",
            status="running",
            title="",
            text="",
            command_id="command-1",
            background=background,
        ),
    )
    assert response.json() == {"recorded": True}
    [row] = await service.turn_items(AGENT, SESSION, "turn-1")
    assert row.background == background


async def test_background_work_of_an_unknown_kind_is_refused(client):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_activity(
            item_id="turn",
            kind="turn",
            status="running",
            title="",
            text="",
            command_id="command-1",
            background=[{"task_id": "b1", "description": "x", "kind": "daemon"}],
        ),
    )
    assert response.status_code == 422


_USAGE = {
    "model": "big",
    "input_tokens": 10,
    "output_tokens": 2,
    "cache_read_tokens": 300,
    "cache_write_tokens": 0,
}


def _ended_turn(**overrides):
    return _activity(
        **{
            "item_id": "turn",
            "kind": "turn",
            "status": "completed",
            "title": "",
            "text": "",
            **overrides,
        }
    )


async def test_an_ended_turn_row_carries_what_the_turn_spent(client, session_factory):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity", json=_ended_turn(usage=[_USAGE])
    )
    assert response.json() == {"recorded": True}
    async with session_factory() as db:
        rows = (await db.execute(select(TenantUsage.metric, TenantUsage.amount))).all()
    assert sorted(rows) == [
        ("cache_read_tokens", 300),
        ("input_tokens", 10),
        ("output_tokens", 2),
        ("turns", 1),
    ]


@pytest.mark.parametrize(
    "body",
    [
        _activity(usage=[_USAGE]),
        _ended_turn(status="running", usage=[_USAGE]),
        _ended_turn(usage=[{**_USAGE, "input_tokens": -1}]),
        _ended_turn(usage=[{**_USAGE, "input_tokens": 2**53}]),
        _ended_turn(usage=[{**_USAGE, "reasoning_tokens": 1}]),
    ],
)
async def test_usage_anywhere_but_an_ended_turn_or_malformed_is_a_422(client, body):
    response = await client.post(f"/agent-sessions/{SESSION}/activity", json=body)
    assert response.status_code == 422


async def test_a_failed_turn_says_why_and_the_reason_reaches_its_telemetry(
    service, session_factory
):
    telemetry, sink = recording_telemetry()
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(SessionError, session_error_response)
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_activity_allowance] = lambda: ActivityAllowance(
        burst=1000, per_second=100, max_rows_per_agent=1000, max_rows_per_session=1000
    )
    app.dependency_overrides[get_agent_from_scope] = lambda: Agent(id=AGENT)
    app.dependency_overrides[get_telemetry] = lambda: telemetry
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.post(
            f"/agent-sessions/{SESSION}/activity",
            json=_ended_turn(status="error", error_kind="rate_limited"),
        )
    assert response.json() == {"recorded": True}
    [ended] = sink.events("turn_ended")
    assert (ended["outcome"], ended["error_kind"]) == ("error", "rate_limited")


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (_ended_turn(error_kind="auth"), 422),
        (_activity(error_kind="auth"), 422),
        (_ended_turn(status="error", error_kind="it broke"), 422),
    ],
)
async def test_an_error_kind_anywhere_but_a_failed_turn_or_unknown_is_a_422(
    client, body, status
):
    response = await client.post(f"/agent-sessions/{SESSION}/activity", json=body)
    assert response.status_code == status


async def test_an_ended_turn_reports_how_full_it_left_the_context(client):
    response = await client.post(
        f"/agent-sessions/{SESSION}/activity",
        json=_ended_turn(
            context={"used_tokens": 82_000, "window_tokens": 200_000},
            compactions=[
                {"trigger": "auto", "tokens_before": 190_000, "tokens_after": None}
            ],
        ),
    )
    assert response.json() == {"recorded": True}


@pytest.mark.parametrize(
    "body",
    [
        _activity(context={"used_tokens": 1, "window_tokens": None}),
        _ended_turn(context={"used_tokens": -1, "window_tokens": None}),
        _ended_turn(context={"used_tokens": 1, "window_tokens": 0}),
        _ended_turn(
            compactions=[
                {"trigger": "whenever", "tokens_before": None, "tokens_after": None}
            ]
        ),
    ],
)
async def test_context_figures_anywhere_but_an_ended_turn_or_malformed_are_a_422(
    client, body
):
    response = await client.post(f"/agent-sessions/{SESSION}/activity", json=body)
    assert response.status_code == 422


async def test_a_questions_request_over_http(client, service, people):
    opened = await client.post(
        f"/agent-sessions/{SESSION}/approvals",
        json=_approval(
            kind="questions",
            options=[],
            questions=[
                {
                    "id": "q-env",
                    "title": "Environment",
                    "prompt": "Where should it go?",
                    "options": [
                        {"id": "staging", "label": "Staging", "description": None},
                        {"id": "prod", "label": "Production", "description": "Live"},
                    ],
                    "multi_select": False,
                    "allow_custom_answer": True,
                }
            ],
        ),
    )
    assert opened.status_code == 200
    assert opened.json()["kind"] == "questions"
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=QuestionsResult(
            kind="questions",
            answers=[
                Answer(
                    question_id="q-env",
                    selected_option_ids=["prod"],
                    custom_text=None,
                )
            ],
        ),
        answerer=PlatformPerson(people.owner),
    )
    [owed] = (await client.get("/agent-sessions/approvals/outcomes")).json()
    assert owed["kind"] == "questions"
    assert owed["answer"] is None
    assert owed["answers"] == [
        {"question_id": "q-env", "selected_option_ids": ["prod"], "custom_text": None}
    ]


async def test_approval_round_trip_over_http(client, service, people):
    opened = await client.post(f"/agent-sessions/{SESSION}/approvals", json=_approval())
    assert opened.status_code == 200
    assert opened.json()["state"] == "open"
    assert opened.json()["requestId"] == "req-1"

    outcomes = await client.get("/agent-sessions/approvals/outcomes")
    assert outcomes.json() == []

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    [owed] = (await client.get("/agent-sessions/approvals/outcomes")).json()
    assert (owed["kind"], owed["state"], owed["answer"], owed["answeredBy"]) == (
        "approval",
        "answered",
        "allow",
        people.owner,
    )
    assert owed["answers"] is None

    delivered = await client.post(
        f"/agent-sessions/{SESSION}/approvals/req-1/delivered"
    )
    assert delivered.status_code == 200
    assert delivered.json()["deliveredAt"] is not None
    assert (await client.get("/agent-sessions/approvals/outcomes")).json() == []


async def test_closing_an_open_request(client):
    await client.post(f"/agent-sessions/{SESSION}/approvals", json=_approval())
    closed = await client.post(f"/agent-sessions/{SESSION}/approvals/req-1/close")
    assert closed.json()["state"] == "closed"


async def test_delivering_an_open_request_is_refused(client):
    await client.post(f"/agent-sessions/{SESSION}/approvals", json=_approval())
    response = await client.post(f"/agent-sessions/{SESSION}/approvals/req-1/delivered")
    assert response.status_code == 409
    assert response.json()["code"] == "REQUEST_OPEN"


async def test_a_host_only_sees_its_own_agents_requests(
    client, service, session_factory
):
    async with session_factory() as db, db.begin():
        await make_agent(db, "other-agent")
    await service.open_approval(
        "other-agent",
        SESSION,
        request_id="theirs",
        turn_id="turn-1",
        kind="approval",
        title="Theirs?",
        detail=None,
        questions=[],
        options=[ApprovalOption("ok", "OK", "accept")],
        room_id=None,
        thread_id=None,
        expires_at=None,
    )
    response = await client.post(f"/agent-sessions/{SESSION}/approvals/theirs/close")
    assert response.status_code == 404
    async with session_factory() as db:
        state = await db.scalar(
            select(ApprovalRequest.state).where(ApprovalRequest.request_id == "theirs")
        )
    assert state == "open"


async def test_a_new_row_past_the_agents_allowance_is_a_429_with_its_code(
    service, session_factory
):
    tight = ActivityAllowance(
        burst=1,
        per_second=0.001,
        max_rows_per_agent=1000,
        max_rows_per_session=1000,
    )
    url = f"/agent-sessions/{SESSION}/activity"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session_factory, tight)),
        base_url="http://test",
    ) as http:
        first = await http.post(url, json=_activity())
        # A newer revision of a row already stored is never counted.
        revised = await http.post(url, json=_activity(revision=2, status="completed"))
        refused = await http.post(url, json=_activity(item_id="tool-2"))

    assert (first.status_code, revised.status_code) == (200, 200)
    assert refused.status_code == 429
    assert refused.json()["code"] == "RATE_LIMITED"


async def test_a_new_row_past_a_row_cap_is_left_out_and_said_not_recorded(
    service, session_factory
):
    """Not a 429: installed session hosts send a report again for as long as
    they get one, and a cap does not lift for days."""
    capped = ActivityAllowance(
        burst=1000, per_second=100, max_rows_per_agent=1, max_rows_per_session=1000
    )
    url = f"/agent-sessions/{SESSION}/activity"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session_factory, capped)),
        base_url="http://test",
    ) as http:
        first = await http.post(url, json=_activity())
        past = await http.post(url, json=_activity(item_id="tool-2"))
        # The row already held still takes its newer revision.
        revised = await http.post(url, json=_activity(revision=2, status="completed"))

    assert (first.status_code, first.json()["recorded"]) == (200, True)
    assert (past.status_code, past.json()["recorded"]) == (200, False)
    assert revised.status_code == 200


async def test_a_question_or_an_approval_is_stored_past_a_row_cap(
    service, session_factory
):
    """Questions and approvals travel on their own route, which no row cap
    holds back: a step left out at the cap never takes one with it."""
    capped = ActivityAllowance(
        burst=1000, per_second=100, max_rows_per_agent=1, max_rows_per_session=1
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session_factory, capped)),
        base_url="http://test",
    ) as http:
        url = f"/agent-sessions/{SESSION}/activity"
        await http.post(url, json=_activity())
        past = await http.post(url, json=_activity(item_id="tool-2"))
        approval = await http.post(
            f"/agent-sessions/{SESSION}/approvals", json=_approval()
        )
        questions = await http.post(
            f"/agent-sessions/{SESSION}/approvals",
            json=_approval(
                request_id="req-2",
                kind="questions",
                options=[],
                questions=[
                    {
                        "id": "q-env",
                        "title": "Environment",
                        "prompt": "Where should it go?",
                        "options": [],
                        "multi_select": False,
                        "allow_custom_answer": True,
                    }
                ],
            ),
        )

    assert past.json()["recorded"] is False
    assert (approval.status_code, approval.json()["state"]) == (200, "open")
    assert (questions.status_code, questions.json()["state"]) == (200, "open")
