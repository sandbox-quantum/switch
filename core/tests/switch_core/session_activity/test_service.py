from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, update

from switch_core.addressing import owner_only_policy
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ApprovalRequest,
    TenantUsage,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.session_activity_store import AgentSessionActivityStore
from switch_core.session_activity import service as activity_service
from switch_core.session_activity.bridge_turns import turn_view
from switch_core.session_activity.service import (
    ApprovalOption,
    PlatformPerson,
    Question,
    QuestionOption,
    SwitchUser,
    TokenSpend,
)
from switch_core.sessions.contract import (
    Answer,
    QuestionsResult,
    TurnCompaction,
    TurnContext,
)
from switch_core.sessions.errors import SessionError

from .conftest import AGENT, make_agent, make_person, make_room, pick

SESSION = "session-demo"
OPTIONS = [
    ApprovalOption("allow", "Allow", "accept"),
    ApprovalOption("deny", "Deny", "decline"),
]
QUESTIONS = [
    Question(
        id="q-env",
        title="Environment",
        prompt="Where should it go?",
        options=[
            QuestionOption("staging", "Staging", None),
            QuestionOption("prod", "Production", "Live traffic"),
        ],
        multi_select=False,
        allow_custom_answer=True,
    ),
    Question(
        id="q-checks",
        title="Checks",
        prompt="Which checks first?",
        options=[
            QuestionOption("lint", "Lint", None),
            QuestionOption("tests", "Tests", None),
        ],
        multi_select=True,
        allow_custom_answer=False,
    ),
]


def _step(**overrides):
    values = dict(
        turn_id="turn-1",
        item_id="tool-1",
        kind="tool-activity",
        revision=1,
        status="in-progress",
        title="Ran `pytest`",
        text="12 passed",
        command_id=None,
        room_id=None,
        thread_id=None,
        message_id=None,
        occurred_at=datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        usage=[],
    )
    values.update(overrides)
    return values


def _message(**overrides):
    return _step(kind="assistant-message", **overrides)


async def _open(service, request_id="req-1", **overrides):
    values = dict(
        request_id=request_id,
        turn_id="turn-1",
        kind="approval",
        title="Run `rm -rf build`?",
        detail=None,
        options=OPTIONS,
        questions=[],
        room_id=None,
        thread_id=None,
        expires_at=None,
    )
    values.update(overrides)
    return await service.open_approval(AGENT, SESSION, **values)


def _answers(*entries: tuple[str, list[str], str | None]) -> QuestionsResult:
    return QuestionsResult(
        kind="questions",
        answers=[
            Answer(question_id=q, selected_option_ids=picked, custom_text=custom)
            for q, picked, custom in entries
        ],
    )


# ── Turn steps ───────────────────────────────────────────────────────────────


async def test_a_step_is_upserted_by_revision_and_announced_by_turn(service, changes):
    assert await service.report_item(AGENT, SESSION, **_message()) is True
    assert await service.report_item(AGENT, SESSION, **_message()) is False
    assert (
        await service.report_item(
            AGENT, SESSION, **_message(revision=2, status="completed", text="done")
        )
        is True
    )
    assert (
        await service.report_item(AGENT, SESSION, **_message(revision=1, text="stale"))
        is False
    )
    [step] = await service.turn_items(AGENT, SESSION, "turn-1")
    assert (step.revision, step.status, step.text) == (2, "completed", "done")
    announced = await changes.expect([("activity", "turn-1"), ("activity", "turn-1")])
    assert all(change.row is None for change in announced)
    assert all(change.room_id is None for change in announced)


async def test_a_step_in_a_room_is_announced_with_its_room(
    service, session_factory, changes
):
    async with session_factory() as db, db.begin():
        room = await make_room(db, member=AGENT)
    await service.report_item(AGENT, SESSION, **_step(room_id=room))
    [change] = await changes.expect([("activity", "turn-1")])
    assert change.room_id == room


async def test_a_step_for_a_room_deleted_mid_report_is_not_found(service, monkeypatch):
    async def member(*args, **kwargs):
        return None

    monkeypatch.setattr(service, "_require_member", member)
    with pytest.raises(SessionError) as error:
        await service.report_item(
            AGENT, SESSION, **_step(room_id="00000000-0000-0000-0000-00000000dead")
        )
    assert error.value.code == "NOT_FOUND"


def _turn(turn_id: str, revision: int, status: str, usage=()):
    return _step(
        turn_id=turn_id,
        item_id="turn",
        kind="turn",
        revision=revision,
        status=status,
        title="",
        text="",
        usage=list(usage),
    )


async def _turns_counted(session_factory) -> int:
    async with session_factory() as db:
        rows = await db.scalars(
            select(TenantUsage.amount).where(TenantUsage.metric == "turns")
        )
        return sum(rows)


async def test_a_turn_is_counted_once_when_first_reported(service, session_factory):
    # A turn is spent once it exists: its later statuses, a retried report and
    # its steps are the same turn, and one that errors still cost model time.
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 1, "running"))
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 1, "running"))
    await service.report_item(AGENT, SESSION, **_step(revision=2))
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 3, "error"))
    assert await _turns_counted(session_factory) == 1

    await service.report_item(AGENT, SESSION, **_turn("turn-2", 4, "completed"))
    assert await _turns_counted(session_factory) == 2


def _spend(model: str, input_tokens: int) -> TokenSpend:
    return TokenSpend(
        model=model,
        input_tokens=input_tokens,
        output_tokens=1,
        cache_read_tokens=0,
        cache_write_tokens=0,
    )


async def _tokens_counted(session_factory) -> list[tuple[str, str, int]]:
    async with session_factory() as db:
        rows = await db.execute(
            select(TenantUsage.metric, TenantUsage.model, TenantUsage.amount).where(
                TenantUsage.metric != "turns"
            )
        )
        return sorted(tuple(row) for row in rows)


async def test_models_past_the_hourly_bound_are_counted_under_one_name(
    service, session_factory, monkeypatch
):
    monkeypatch.setattr(activity_service, "MAX_MODELS_PER_AGENT_PER_HOUR", 2)
    await service.report_item(
        AGENT,
        SESSION,
        **_turn("turn-1", 1, "completed", [_spend("a", 1), _spend("b", 2)]),
    )
    await service.report_item(
        AGENT,
        SESSION,
        **_turn(
            "turn-2", 1, "completed", [_spend("a", 3), _spend("c", 4), _spend("d", 5)]
        ),
    )
    assert await _tokens_counted(session_factory) == [
        ("input_tokens", activity_service.OTHER_MODELS, 9),
        ("input_tokens", "a", 4),
        ("input_tokens", "b", 2),
        ("output_tokens", activity_service.OTHER_MODELS, 2),
        ("output_tokens", "a", 2),
        ("output_tokens", "b", 1),
    ]


async def test_a_turns_tokens_are_counted_once_when_it_first_ends(
    service, session_factory
):
    spent = [_spend("small", 7), _spend("big", 10)]
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 1, "running"))
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 2, "completed", spent))
    # A retried report, and a later revision of an ended turn, spend nothing new.
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 2, "completed", spent))
    await service.report_item(
        AGENT, SESSION, **_turn("turn-1", 3, "interrupted", spent)
    )
    assert await _tokens_counted(session_factory) == [
        ("input_tokens", "big", 10),
        ("input_tokens", "small", 7),
        ("output_tokens", "big", 1),
        ("output_tokens", "small", 1),
    ]


@pytest.mark.parametrize("cluster", [True, False])
async def test_a_late_running_report_reopens_an_ended_turn_only_without_a_box_cluster(
    service, monkeypatch, cluster
):
    """With a box cluster, an ended turn stays ended, since the restart sweep
    may have closed it for a box that went away. Without one (v1 machines and
    desktop on a server with no boxes), a later revision is taken as before."""
    from switch_core import box_cluster

    monkeypatch.setattr(box_cluster, "_process_on", cluster)
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 1, "completed"))
    moved = await service.report_item(AGENT, SESSION, **_turn("turn-1", 2, "running"))
    assert moved is (not cluster)


async def test_usage_on_a_turn_that_has_not_ended_is_refused(service):
    with pytest.raises(SessionError, match="ended turn"):
        await service.report_item(
            AGENT, SESSION, **_turn("turn-1", 1, "running", [_spend("big", 1)])
        )


async def test_an_ended_turn_keeps_how_full_it_left_the_context(
    service, session_factory
):
    await service.report_item(
        AGENT,
        SESSION,
        **_turn("turn-1", 1, "completed"),
        context=TurnContext(used_tokens=82_000, window_tokens=200_000),
        compactions=[
            TurnCompaction(trigger="auto", tokens_before=190_000, tokens_after=31_000)
        ],
    )
    async with session_factory() as db:
        row = await db.scalar(
            select(AgentSessionActivityItem).where(
                AgentSessionActivityItem.turn_id == "turn-1"
            )
        )
    assert row is not None
    assert (row.context_used_tokens, row.context_window_tokens) == (82_000, 200_000)
    assert row.compactions == [
        {"trigger": "auto", "tokens_before": 190_000, "tokens_after": 31_000}
    ]


async def test_a_turn_without_context_figures_keeps_none(service, session_factory):
    await service.report_item(AGENT, SESSION, **_turn("turn-1", 1, "completed"))
    async with session_factory() as db:
        row = await db.scalar(
            select(AgentSessionActivityItem).where(
                AgentSessionActivityItem.turn_id == "turn-1"
            )
        )
    assert row is not None
    assert (row.context_used_tokens, row.context_window_tokens, row.compactions) == (
        None,
        None,
        None,
    )


async def test_context_figures_on_a_turn_that_has_not_ended_are_refused(service):
    with pytest.raises(SessionError, match="ended turn"):
        await service.report_item(
            AGENT,
            SESSION,
            **_turn("turn-1", 1, "running"),
            context=TurnContext(used_tokens=1, window_tokens=None),
        )
    with pytest.raises(SessionError, match="ended turn"):
        await service.report_item(
            AGENT,
            SESSION,
            **_step(item_id="m-1", kind="assistant-message", status="completed"),
            compactions=[
                TurnCompaction(trigger="auto", tokens_before=None, tokens_after=None)
            ],
        )


async def test_a_turns_steps_are_read_in_the_order_first_reported(service):
    for item_id, kind, status in [
        ("turn", "turn", "running"),
        ("m-1", "assistant-message", "completed"),
        ("tool-1", "tool-activity", "in-progress"),
    ]:
        await service.report_item(
            AGENT, SESSION, **_step(item_id=item_id, kind=kind, status=status)
        )
    await service.report_item(
        AGENT,
        SESSION,
        **_step(
            item_id="m-1", kind="assistant-message", status="completed", revision=5
        ),
    )
    steps = await service.turn_items(AGENT, SESSION, "turn-1")
    assert [step.item_id for step in steps] == ["turn", "m-1", "tool-1"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"kind": "tool.exploded"}, "Unknown activity kind"),
        ({"kind": "user-message", "subagent": True}, "Only tool activity"),
        ({"delivery": "steered"}, "Only a person's message says how it was delivered"),
        (
            {"kind": "user-message", "status": "completed", "delivery": "sideways"},
            "Only a person's message says how it was delivered",
        ),
        ({"status": "running"}, "not a status"),
        ({"item_id": "turn"}, "Only the turn's own row"),
        ({"kind": "turn", "status": "running"}, "Only the turn's own row"),
        ({"kind": "notice", "status": "info"}, "starts with"),
        ({"command_id": "c-1"}, "carries a command id"),
        ({"title": "x" * 501}, "at most"),
        (
            {"kind": "user-message", "status": "completed", "description": "Asks"},
            "Only a tool call carries the agent's description",
        ),
        ({"description": "x" * 501}, "description is at most"),
        (
            {"kind": "user-message", "status": "completed", "tool": "Bash"},
            "Only a tool call names the tool it called",
        ),
        ({"tool": "x" * 501}, "A tool's name is at most"),
        ({"output_tokens": 12}, "Only the turn's own row counts the tokens"),
        (
            {
                "item_id": "turn",
                "kind": "turn",
                "status": "running",
                "title": "",
                "text": "",
                "output_tokens": -1,
            },
            "never negative",
        ),
        (
            {
                "background": [
                    {"task_id": "b1", "description": "Watch the build", "kind": "shell"}
                ]
            },
            "Only the turn's own row carries the background work",
        ),
        (
            {
                "item_id": "turn",
                "kind": "turn",
                "status": "running",
                "title": "",
                "text": "",
                "background": [
                    {"task_id": f"t{n}", "description": "x", "kind": "shell"}
                    for n in range(21)
                ],
            },
            "At most 20 background tasks",
        ),
    ],
)
async def test_malformed_steps_are_refused(service, overrides, message):
    with pytest.raises(SessionError, match=message) as error:
        await service.report_item(AGENT, SESSION, **_step(**overrides))
    assert error.value.code == "INVALID_EVENT"


async def test_a_step_for_a_room_the_agent_is_not_in_is_refused(
    service, session_factory
):
    async with session_factory() as db, db.begin():
        joined = await make_room(db, member=AGENT)
        foreign = await make_room(db, member=None)

    assert await service.report_item(AGENT, SESSION, **_step(room_id=joined))
    with pytest.raises(SessionError) as error:
        await service.report_item(
            AGENT, SESSION, **_step(item_id="tool-2", room_id=foreign)
        )
    assert error.value.code == "NOT_AUTHORIZED"


async def test_old_steps_are_pruned(service):
    await service.report_item(AGENT, SESSION, **_step())
    assert await service.prune_activity(timedelta(days=1)) == 0
    assert await service.prune_activity(timedelta(seconds=-1)) == 1
    assert await service.turn_items(AGENT, SESSION, "turn-1") == []


# ── Approval requests ────────────────────────────────────────────────────────


async def test_opening_is_idempotent_and_announced_once(service, changes):
    first = await _open(service)
    again = await _open(service)
    assert (first.state, again.state) == ("open", "open")
    assert again.options == [
        {"id": "allow", "label": "Allow", "decision": "accept"},
        {"id": "deny", "label": "Deny", "decision": "decline"},
    ]
    await changes.expect([("approval.open", "req-1")])


async def test_reopening_with_different_content_is_refused(service):
    await _open(service)
    with pytest.raises(SessionError) as error:
        await _open(service, title="Something else?")
    assert error.value.code == "REQUEST_CONFLICT"


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": " "},
        {"options": []},
        {
            "options": [
                ApprovalOption("a", "A", "accept"),
                ApprovalOption("a", "B", "decline"),
            ]
        },
        {"options": [ApprovalOption("a", "", "accept")]},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        {"expires_at": datetime.now(UTC) + timedelta(hours=25)},
    ],
)
async def test_malformed_requests_are_refused(service, overrides):
    with pytest.raises(SessionError) as error:
        await _open(service, **overrides)
    assert error.value.code == "INVALID_EVENT"


async def test_an_answer_is_recorded_and_owed_to_the_agent(service, changes, people):
    await _open(service)
    answered = await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    assert (answered.state, answered.answer, answered.answered_by) == (
        "answered",
        "allow",
        people.owner,
    )
    assert answered.answered_at is not None
    _, answered_change = await changes.expect(
        [("approval.open", "req-1"), ("approval.answered", "req-1")]
    )
    assert answered_change.row["answer"] == "allow"
    [owed] = await service.undelivered_outcomes(AGENT)
    assert owed.request_id == "req-1"


async def test_the_same_answer_twice_is_a_no_op(service, changes, people):
    await _open(service)
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    await changes.expect([("approval.open", "req-1"), ("approval.answered", "req-1")])


async def test_a_second_answer_is_refused(service, people):
    await _open(service)
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("deny"),
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "REQUEST_CLOSED"


async def test_an_answer_that_is_not_an_option_is_refused(service, people):
    await _open(service)
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("maybe"),
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "INVALID_ANSWER"


async def test_answering_an_unknown_request_is_not_found(service, people):
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "nope",
            answer=pick("allow"),
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "NOT_FOUND"


async def _backdate(session_factory, request_id: str) -> None:
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.request_id == request_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_a_late_answer_is_refused_and_the_expiry_is_kept(
    service, session_factory, changes, people
):
    await _open(service, expires_at=datetime.now(UTC) + timedelta(minutes=5))
    await _backdate(session_factory, "req-1")

    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("allow"),
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "REQUEST_CLOSED"

    [owed] = await service.undelivered_outcomes(AGENT)
    assert owed.state == "expired"
    await changes.expect([("approval.open", "req-1"), ("approval.expired", "req-1")])


async def test_overdue_requests_expire_on_the_timer(service, session_factory, changes):
    await _open(service, "due", expires_at=datetime.now(UTC) + timedelta(minutes=5))
    await _open(service, "not-due", expires_at=datetime.now(UTC) + timedelta(minutes=5))
    await _open(service, "no-deadline")
    await _backdate(session_factory, "due")

    expired = await service.expire_due()
    assert [row.request_id for row in expired] == ["due"]
    await changes.expect(
        [
            ("approval.open", "due"),
            ("approval.open", "not-due"),
            ("approval.open", "no-deadline"),
            ("approval.expired", "due"),
        ]
    )
    assert await service.expire_due() == []


async def test_closing_an_open_request_and_a_settled_one(service, changes, people):
    await _open(service, "open-one")
    await _open(service, "answered-one")
    await service.answer_approval(
        AGENT,
        SESSION,
        "answered-one",
        answer=pick("deny"),
        answerer=PlatformPerson(people.owner),
    )

    assert (await service.close_approval(AGENT, SESSION, "open-one")).state == "closed"
    assert (
        await service.close_approval(AGENT, SESSION, "answered-one")
    ).state == "answered"
    await changes.expect(
        [
            ("approval.open", "open-one"),
            ("approval.open", "answered-one"),
            ("approval.answered", "answered-one"),
            ("approval.closed", "open-one"),
        ]
    )


async def test_delivery_is_marked_once_and_only_for_an_outcome(service, people):
    await _open(service)
    with pytest.raises(SessionError) as error:
        await service.mark_delivered(AGENT, SESSION, "req-1")
    assert error.value.code == "REQUEST_OPEN"

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    first = await service.mark_delivered(AGENT, SESSION, "req-1")
    again = await service.mark_delivered(AGENT, SESSION, "req-1")
    assert first.delivered_at is not None
    assert again.delivered_at == first.delivered_at
    assert await service.undelivered_outcomes(AGENT) == []


async def test_nothing_is_announced_when_the_transaction_rolls_back(
    service, session_factory, changes
):
    async with session_factory() as db, db.begin():
        room = await make_room(db, member=None)
    with pytest.raises(SessionError):
        await _open(service, room_id=room)
    await changes.expect([])


# ── Who may answer ───────────────────────────────────────────────────────────


async def test_outside_a_room_only_the_owner_may_answer(service, people):
    await _open(service)
    for sender in (people.stranger, "@nobody:example.test"):
        with pytest.raises(SessionError) as error:
            await service.answer_approval(
                AGENT,
                SESSION,
                "req-1",
                answer=pick("allow"),
                answerer=PlatformPerson(sender),
            )
        assert error.value.code == "NOT_AUTHORIZED"
    answered = await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    assert answered.state == "answered"


async def test_in_a_room_an_open_policy_lets_anyone_answer(
    service, session_factory, people
):
    async with session_factory() as db, db.begin():
        room = await make_room(db, member=AGENT)
    await _open(service, room_id=room)
    answered = await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("deny"),
        answerer=PlatformPerson(people.stranger),
    )
    assert answered.answered_by == people.stranger


async def test_in_a_room_the_agents_policy_decides(service, session_factory):
    async with session_factory() as db, db.begin():
        owner_id = await make_agent(db, "guarded", policy=owner_only_policy([]))
        owner = await make_person(db, claimed_by=owner_id)
        stranger = await make_person(db, claimed_by=None)
        room = await make_room(db, member="guarded")
    await service.open_approval(
        "guarded",
        SESSION,
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Deploy?",
        detail=None,
        questions=[],
        options=OPTIONS,
        room_id=room,
        thread_id=None,
        expires_at=None,
    )
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            "guarded",
            SESSION,
            "req-1",
            answer=pick("allow"),
            answerer=PlatformPerson(stranger),
        )
    assert error.value.code == "NOT_AUTHORIZED"
    answered = await service.answer_approval(
        "guarded",
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(owner),
    )
    assert answered.state == "answered"


async def test_a_refused_answerer_leaves_the_request_open(service, people, changes):
    await _open(service)
    with pytest.raises(SessionError):
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("allow"),
            answerer=PlatformPerson(people.stranger),
        )
    await changes.expect([("approval.open", "req-1")])
    assert await service.undelivered_outcomes(AGENT) == []


async def test_a_row_too_large_to_announce_is_announced_by_key(
    service, session_factory, changes
):
    async with session_factory() as db, db.begin():
        room = await make_room(db, member=AGENT)
    await _open(service, detail="é" * 3990, room_id=room)
    [change] = await changes.expect([("approval.changed", "req-1")])
    assert change.row is None
    assert (change.agent_id, change.session_id, change.room_id) == (
        AGENT,
        SESSION,
        room,
    )


async def test_a_signed_in_user_is_judged_by_the_rooms_policy(service, session_factory):
    async with session_factory() as db, db.begin():
        owner_id = await make_agent(db, "guarded", policy=owner_only_policy([]))
        room = await make_room(db, member="guarded")
    await service.open_approval(
        "guarded",
        SESSION,
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Deploy?",
        detail=None,
        questions=[],
        options=OPTIONS,
        room_id=room,
        thread_id=None,
        expires_at=None,
    )
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            "guarded",
            SESSION,
            "req-1",
            answer=pick("deny"),
            answerer=SwitchUser("stranger"),
        )
    assert error.value.code == "NOT_AUTHORIZED"
    answered = await service.answer_approval(
        "guarded", SESSION, "req-1", answer=pick("deny"), answerer=SwitchUser(owner_id)
    )
    assert answered.state == "answered"


# ── Questions ────────────────────────────────────────────────────────────────


async def test_a_questions_request_is_answered_per_question(service, people, changes):
    opened = await _open(service, kind="questions", options=[], questions=QUESTIONS)
    assert opened.questions[0]["options"][1] == {
        "id": "prod",
        "label": "Production",
        "description": "Live traffic",
    }
    answered = await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=_answers(
            ("q-checks", ["tests", "lint"], None), ("q-env", [], "  canary  ")
        ),
        answerer=PlatformPerson(people.owner),
    )
    assert answered.answer is None
    assert answered.answers == [
        {"question_id": "q-env", "selected_option_ids": [], "custom_text": "canary"},
        {
            "question_id": "q-checks",
            "selected_option_ids": ["lint", "tests"],
            "custom_text": None,
        },
    ]
    _, change = await changes.expect(
        [("approval.open", "req-1"), ("approval.answered", "req-1")]
    )
    assert change.row["answers"] == answered.answers


@pytest.mark.parametrize(
    "answer",
    [
        pick("staging"),
        _answers(("q-env", ["staging"], None)),
        _answers(("q-env", ["staging", "prod"], None), ("q-checks", ["lint"], None)),
        _answers(("q-env", ["staging"], None), ("q-checks", [], "anything")),
        _answers(("q-env", ["nope"], None), ("q-checks", ["lint"], None)),
        _answers(("q-env", [], None), ("q-checks", ["lint"], None)),
        _answers(
            ("q-env", ["staging"], None),
            ("q-env", ["prod"], None),
            ("q-checks", ["lint"], None),
        ),
    ],
)
async def test_an_answer_that_does_not_fit_the_questions_is_refused(
    service, people, answer
):
    await _open(service, kind="questions", options=[], questions=QUESTIONS)
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=answer,
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "INVALID_ANSWER"


async def test_an_approval_answered_as_questions_is_refused(service, people):
    await _open(service)
    with pytest.raises(SessionError) as error:
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=_answers(("q-env", ["staging"], None)),
            answerer=PlatformPerson(people.owner),
        )
    assert error.value.code == "INVALID_ANSWER"


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "questions", "options": [], "questions": []},
        {"kind": "questions", "options": OPTIONS, "questions": QUESTIONS},
        {"kind": "approval", "options": OPTIONS, "questions": QUESTIONS},
        {"kind": "survey"},
    ],
)
async def test_a_request_of_the_wrong_shape_for_its_kind_is_refused(service, overrides):
    with pytest.raises(SessionError) as error:
        await _open(service, **overrides)
    assert error.value.code == "INVALID_EVENT"


async def test_long_question_text_is_cut_rather_than_refused(service):
    long = Question(
        id="q-long",
        title="t" * 900,
        prompt="p" * 9000,
        options=[QuestionOption("o", "l" * 900, "d" * 5000)],
        multi_select=False,
        allow_custom_answer=False,
    )
    row = await _open(service, kind="questions", options=[], questions=[long])
    [stored] = row.questions
    assert len(stored["title"]) == 500 and stored["title"].endswith("…")
    assert len(stored["prompt"]) == 4000
    assert len(stored["options"][0]["label"]) == 500
    assert len(stored["options"][0]["description"]) == 1000


# ── Room controls ────────────────────────────────────────────────────────────


async def test_a_room_control_takes_the_agents_addressing_policy(
    service, session_factory
):
    async with session_factory() as db, db.begin():
        owner_id = await make_agent(db, "guarded", policy=owner_only_policy([]))
        owner = await make_person(db, claimed_by=owner_id)
        stranger = await make_person(db, claimed_by=None)
        room = await make_room(db, member="guarded")
    await service.authorize_room_control(
        "guarded", room, PlatformPerson(owner), doing="stop it"
    )
    with pytest.raises(SessionError, match="may not stop it") as error:
        await service.authorize_room_control(
            "guarded", room, PlatformPerson(stranger), doing="stop it"
        )
    assert error.value.code == "NOT_AUTHORIZED"


_KEY = "sk-" + "q" * 24


async def _tool_text(service, room_id) -> str:
    """The text stored for a fresh tool call reported now."""
    item_id = f"tool-{uuid.uuid4().hex}"
    await service.report_item(
        AGENT,
        SESSION,
        **_step(
            item_id=item_id,
            room_id=room_id,
            text=f"Input: $ deploy --token={_KEY}\nOutput:\nok",
        ),
    )
    steps = await service.turn_items(AGENT, SESSION, "turn-1")
    return next(step.text for step in steps if step.item_id == item_id)


async def _set(session_factory, *, room=None, room_value=None, agent_value=None):
    async with session_factory() as db, db.begin():
        if room is not None:
            await RoomStore().set_tool_details(db, room, room_value)
        await db.execute(
            update(Agent).where(Agent.id == AGENT).values(tool_details=agent_value)
        )


async def _new_room(session_factory) -> str:
    async with session_factory() as db, db.begin():
        return await make_room(db, member=AGENT)


async def test_tool_text_is_dropped_when_neither_room_nor_agent_asked_for_it(
    service, session_factory
):
    room = await _new_room(session_factory)
    assert await _tool_text(service, room) == ""


async def test_tool_text_outside_a_room_follows_the_agent(service, session_factory):
    assert await _tool_text(service, None) == ""
    await _set(session_factory, agent_value=True)
    assert "[REDACTED]" in await _tool_text(service, None)


async def test_the_rooms_setting_turns_tool_text_on_and_masks_it(
    service, session_factory
):
    room = await _new_room(session_factory)
    await _set(session_factory, room=room, room_value=True)
    text = await _tool_text(service, room)
    assert _KEY not in text
    assert text == "Input: $ deploy --token=[REDACTED]\nOutput:\nok"


async def test_the_agents_setting_turns_tool_text_on_in_every_room(
    service, session_factory
):
    first, second = await _new_room(session_factory), await _new_room(session_factory)
    await _set(session_factory, agent_value=True)
    assert "[REDACTED]" in await _tool_text(service, first)
    assert "[REDACTED]" in await _tool_text(service, second)


async def test_a_room_that_says_off_blocks_an_agent_that_says_on(
    service, session_factory
):
    blocked, open_room = (
        await _new_room(session_factory),
        await _new_room(session_factory),
    )
    await _set(session_factory, room=blocked, room_value=False, agent_value=True)
    assert await _tool_text(service, blocked) == ""
    assert "[REDACTED]" in await _tool_text(service, open_room)


async def test_tool_text_stops_when_the_setting_is_turned_off(service, session_factory):
    room = await _new_room(session_factory)
    await _set(session_factory, room=room, room_value=True)
    assert await _tool_text(service, room) != ""
    await _set(session_factory, room=room, room_value=None)
    assert await _tool_text(service, room) == ""


async def test_turning_the_setting_off_empties_what_was_stored_while_it_was_on(
    service, session_factory
):
    room = await _new_room(session_factory)
    other = await _new_room(session_factory)
    await _set(session_factory, room=room, room_value=True)
    await _set(session_factory, room=other, room_value=True)
    assert await _tool_text(service, room) != ""
    assert await _tool_text(service, other) != ""

    async with session_factory() as db, db.begin():
        await RoomStore().set_tool_details(db, room, False)
        await AgentSessionActivityStore().scrub_hidden_tool_text(
            db, room_id=room, agent_id=None
        )

    steps = await service.turn_items(AGENT, SESSION, "turn-1")
    assert sorted(bool(step.text) for step in steps) == [False, True]


async def test_clearing_the_rooms_setting_leaves_text_the_agent_still_shows(
    service, session_factory
):
    room = await _new_room(session_factory)
    await _set(session_factory, room=room, room_value=True, agent_value=True)
    assert await _tool_text(service, room) != ""

    async with session_factory() as db, db.begin():
        await RoomStore().set_tool_details(db, room, None)
        await AgentSessionActivityStore().scrub_hidden_tool_text(
            db, room_id=room, agent_id=None
        )
    [step] = await service.turn_items(AGENT, SESSION, "turn-1")
    assert step.text != ""

    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent).where(Agent.id == AGENT).values(tool_details=False)
        )
        await AgentSessionActivityStore().scrub_hidden_tool_text(
            db, room_id=None, agent_id=AGENT
        )
    [step] = await service.turn_items(AGENT, SESSION, "turn-1")
    assert step.text == ""


async def test_scrub_hidden_tool_text_empties_in_bounded_batches(
    service, session_factory
):
    room = await _new_room(session_factory)
    await _set(session_factory, room=room, room_value=True)
    for _ in range(5):
        assert await _tool_text(service, room) != ""

    async with session_factory() as db, db.begin():
        await RoomStore().set_tool_details(db, room, False)
        assert (
            await AgentSessionActivityStore().scrub_hidden_tool_text(
                db, room_id=room, agent_id=None, batch_size=2
            )
            == 2
        )
        assert (
            await AgentSessionActivityStore().scrub_hidden_tool_text(
                db, room_id=room, agent_id=None, batch_size=2
            )
            == 2
        )
        assert (
            await AgentSessionActivityStore().scrub_hidden_tool_text(
                db, room_id=room, agent_id=None, batch_size=2
            )
            == 1
        )
        assert (
            await AgentSessionActivityStore().scrub_hidden_tool_text(
                db, room_id=room, agent_id=None, batch_size=2
            )
            == 0
        )

    steps = await service.turn_items(AGENT, SESSION, "turn-1")
    assert all(step.text == "" for step in steps)


async def test_a_message_sent_mid_turn_keeps_how_it_was_delivered(service):
    values = _step(
        item_id="user-correction",
        kind="user-message",
        status="completed",
        title="",
        delivery="steered",
    )
    assert await service.report_item(AGENT, SESSION, **values)
    assert await service.report_item(
        AGENT,
        SESSION,
        **_step(item_id="user-plain", kind="user-message", status="completed"),
    )
    rows = {
        row.item_id: row for row in await service.turn_items(AGENT, SESSION, "turn-1")
    }
    assert rows["user-correction"].delivery == "steered"
    assert rows["user-plain"].delivery is None


async def test_a_calls_description_and_the_turns_tokens_are_kept(service):
    await service.report_item(
        AGENT,
        SESSION,
        **_step(
            item_id="turn",
            kind="turn",
            status="running",
            title="",
            text="",
            output_tokens=12_345,
        ),
    )
    await service.report_item(
        AGENT, SESSION, **_step(item_id="tool-1", description="Run the unit tests")
    )
    await service.report_item(AGENT, SESSION, **_step(item_id="tool-2"))

    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    stored = {row.item_id: (row.description, row.output_tokens) for row in rows}
    assert stored == {
        "turn": (None, 12_345),
        "tool-1": ("Run the unit tests", None),
        "tool-2": (None, None),
    }
    view = turn_view(rows)
    assert view is not None
    assert view.turn.output_tokens == 12_345
    assert [item.description for item in view.items] == ["Run the unit tests", None]


async def test_the_tool_a_call_used_is_kept(service):
    await service.report_item(
        AGENT,
        SESSION,
        **_step(item_id="turn", kind="turn", status="running", title="", text=""),
    )
    await service.report_item(AGENT, SESSION, **_step(item_id="tool-1", tool="Bash"))
    await service.report_item(AGENT, SESSION, **_step(item_id="tool-2"))

    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    assert {row.item_id: row.tool for row in rows} == {
        "turn": None,
        "tool-1": "Bash",
        "tool-2": None,
    }
    view = turn_view(rows)
    assert view is not None
    assert [item.tool for item in view.items] == ["Bash", None]


async def test_a_turns_background_work_is_kept(service):
    background = [{"task_id": "b1", "description": "Watch the build", "kind": "shell"}]
    await service.report_item(
        AGENT,
        SESSION,
        **_step(
            item_id="turn",
            kind="turn",
            status="completed",
            title="",
            text="",
            background=background,
        ),
    )

    view = turn_view(await service.turn_items(AGENT, SESSION, "turn-1"))
    assert view is not None
    assert [task.model_dump() for task in view.turn.background or []] == background
    assert view.in_background


async def _report_watched_build(service, *, ended_background):
    await service.report_item(
        AGENT,
        SESSION,
        **_step(item_id="tool-a", status="completed", description="Watch the build"),
    )
    await service.report_item(
        AGENT,
        SESSION,
        **_step(item_id="tool-b", status="completed", description="Run the tests"),
    )
    turn = dict(item_id="turn", kind="turn", status="running", title="", text="")
    await service.report_item(
        AGENT,
        SESSION,
        **_step(
            **turn,
            background=[
                {"task_id": "b1", "description": "Watch the build", "kind": "shell"}
            ],
        ),
    )
    await service.report_item(
        AGENT, SESSION, **_step(**turn, revision=2, background=ended_background)
    )
    view = turn_view(await service.turn_items(AGENT, SESSION, "turn-1"))
    assert view is not None
    finished = {
        item_id: ended
        for item_id, (_, ended) in view.step_times.items()
        if ended is not None
    }
    return tuple(sorted(finished, key=lambda item_id: finished[item_id]))


async def test_a_call_finishes_when_the_background_work_it_started_ends(service):
    assert await _report_watched_build(service, ended_background=[]) == (
        "tool-b",
        "tool-a",
    )


async def test_a_turn_reported_without_its_background_finishes_nothing(service):
    assert await _report_watched_build(service, ended_background=None) == (
        "tool-a",
        "tool-b",
    )


async def test_subagent_progress_survives_duplicate_and_out_of_order_reports(service):
    values = _step(
        item_id="child-a",
        kind="tool-activity",
        subagent=True,
        title="Reviewer: Check changes",
    )
    assert await service.report_item(AGENT, SESSION, **values)
    assert await service.report_item(
        AGENT, SESSION, **{**values, "revision": 3, "status": "completed"}
    )
    assert not await service.report_item(AGENT, SESSION, **values)
    assert not await service.report_item(
        AGENT, SESSION, **{**values, "revision": 2, "status": "in-progress"}
    )
    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    child = next(row for row in rows if row.item_id == "child-a")
    assert (child.kind, child.status, child.revision, child.subagent) == (
        "tool-activity",
        "completed",
        3,
        True,
    )


async def test_subagent_migration_preserves_activity_on_downgrade_and_accepts_new_rows(
    service, session_factory
):
    migration = import_module(
        "switch_core.migrations.versions.ab802e19c401_subagent_activity"
    )
    values = _step(
        item_id="child-migration",
        kind="tool-activity",
        subagent=True,
        title="Review changes",
    )
    await service.report_item(AGENT, SESSION, **values)

    def run(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, direction)()

    async with session_factory() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(run, "downgrade")
        assert (
            await db.scalar(
                select(AgentSessionActivityItem.kind).where(
                    AgentSessionActivityItem.item_id == "child-migration"
                )
            )
            == "tool-activity"
        )
        await connection.run_sync(run, "upgrade")

    assert await service.report_item(
        AGENT, SESSION, **{**values, "revision": 2, "status": "completed"}
    )
    rows = await service.turn_items(AGENT, SESSION, "turn-1")
    child = next(row for row in rows if row.item_id == "child-migration")
    assert (child.kind, child.status, child.subagent) == (
        "tool-activity",
        "completed",
        True,
    )
