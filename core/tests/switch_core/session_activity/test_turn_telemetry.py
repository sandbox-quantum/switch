"""What a session's turns and requests report to telemetry: `turn_ended`,
`approval_requested` and `approval_answered`, on the real database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from switch_core.clients.admin_messages import SAID_FOR_AGENT_FLAG
from switch_core.db.models import Agent, ApprovalRequest, Client, ExternalUser, Message
from switch_core.db.stores.message_store import MessageStore
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    ApprovalOption,
    PlatformPerson,
    SwitchUser,
    TokenSpend,
)
from switch_core.session_activity.turn_telemetry import forget_model_families
from switch_core.sessions.contract import Answer, QuestionsResult
from switch_core.sessions.errors import SessionError
from switch_core.telemetry.attribution import attributed, chat_account_key
from switch_core.telemetry.pseudonyms import DEVICE_ID_ATTRIBUTE, Pseudonyms
from tests.telemetry_records import recording_telemetry

from .conftest import AGENT, make_room, pick
from .test_service import QUESTIONS

SESSION = "session-telemetry"
ASKED_AT = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
OPTIONS = [
    ApprovalOption("allow", "Allow", "accept"),
    ApprovalOption("always", "Always", "acceptForSession"),
    ApprovalOption("deny", "Deny", "decline"),
]


@pytest.fixture(autouse=True)
def _fresh_families():
    forget_model_families()
    yield
    forget_model_families()


@pytest.fixture
def recorded(session_factory, people):
    telemetry, sink = recording_telemetry()
    return AgentSessionActivityService(session_factory, telemetry), sink


def _user_id(record) -> str | None:
    return record.identity.get("user_id")


def _ids(person: str) -> str:
    return Pseudonyms(bytes(32)).of(person).user_id


async def _agent(session_factory) -> Agent:
    async with session_factory() as db:
        agent = await db.get(Agent, AGENT)
        assert agent is not None
        return agent


async def _post(
    session_factory,
    room_id: str,
    *,
    sender_client_id: str | None,
    extra: dict | None = None,
    sent_at: datetime | None = None,
) -> str:
    event_id = f"$evt-{uuid.uuid4().hex[:12]}"
    async with session_factory() as db, db.begin():
        message = Message(
            room_id=room_id,
            transport_event_id=event_id,
            sender_id="@someone:test",
            sender_client_id=sender_client_id,
            event_type="m.room.message",
            msgtype="m.text",
            body="words",
            content={"msgtype": "m.text", "body": "words", **(extra or {})},
        )
        if sent_at is not None:
            message.sent_at = sent_at  # type: ignore[assignment]
        await MessageStore().create(db, message, [])
    return event_id


def _turn(status: str, revision: int, **overrides):
    values = dict(
        turn_id="turn-1",
        item_id="turn",
        kind="turn",
        revision=revision,
        status=status,
        title="",
        text="",
        command_id="turn-1",
        room_id=None,
        thread_id=None,
        message_id=None,
        occurred_at=ASKED_AT + timedelta(seconds=42),
        usage=[],
    )
    values.update(overrides)
    return values


def _spent(model: str) -> TokenSpend:
    return TokenSpend(
        model=model,
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=0,
        cache_write_tokens=0,
    )


async def _room_turn(service, session_factory, room_id: str) -> str:
    asked = await _post(
        session_factory, room_id, sender_client_id=None, sent_at=ASKED_AT
    )
    await service.report_item(
        AGENT, SESSION, **_turn("running", 1, room_id=room_id, message_id=asked)
    )
    return asked


# ── turn_ended ───────────────────────────────────────────────────────────────


async def test_a_turn_that_posted_in_its_room_replied_and_is_counted_once(
    recorded, session_factory
):
    service, sink = recorded
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
    asked = await _room_turn(service, session_factory, room_id)
    agent = await _agent(session_factory)
    await _post(session_factory, room_id, sender_client_id=agent.client_id)

    ended = _turn(
        "completed",
        2,
        room_id=room_id,
        message_id=asked,
        usage=[_spent(""), _spent("claude-sonnet-4-5-20250929")],
    )
    with attributed("agent", person=None):
        await service.report_item(AGENT, SESSION, **ended)
        await service.report_item(AGENT, SESSION, **{**ended, "revision": 3})

    assert sink.events("turn_ended") == [
        {
            "agent_ref": Pseudonyms(bytes(32)).ref("agent", agent.id),
            "known_agent_type": "none",
            "agent_origin": "other",
            "placement": "none",
            "model_family": "sonnet",
            "outcome": "replied",
            "error_kind": "none",
            "seconds_since_asked": 42.0,
            "steered_count": 0,
            "queued_count": 0,
        }
    ]
    (record,) = [r for r in sink.sent if r.name == "switch_core.turn_ended"]
    assert _user_id(record) == _ids(agent.owner_id)
    assert record.properties["source"] == "agent"
    # The agent's turn, never the owner being active: on their behalf.
    assert record.properties["on_behalf"] is True


async def test_a_turn_that_left_only_the_hosts_line_posted_ended_without_a_reply(
    recorded, session_factory
):
    service, sink = recorded
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
    asked = await _room_turn(service, session_factory, room_id)
    agent = await _agent(session_factory)
    await _post(
        session_factory,
        room_id,
        sender_client_id=agent.client_id,
        extra={SAID_FOR_AGENT_FLAG: True},
    )

    await service.report_item(
        AGENT, SESSION, **_turn("completed", 2, room_id=room_id, message_id=asked)
    )

    [event] = sink.events("turn_ended")
    assert (event["outcome"], event["model_family"]) == ("no_reply", "default")


async def test_a_failed_turn_says_why_and_counts_what_was_steered_into_it(
    recorded, session_factory
):
    service, sink = recorded
    await service.report_item(AGENT, SESSION, **_turn("running", 1))
    for index in range(2):
        await service.report_item(
            AGENT,
            SESSION,
            turn_id="turn-1",
            item_id=f"user-{index}",
            kind="user-message",
            revision=1,
            status="completed",
            title="",
            text="also this",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=ASKED_AT,
            usage=[],
            delivery="steered",
        )

    await service.report_item(
        AGENT, SESSION, **_turn("error", 2, error_kind="overloaded")
    )

    [event] = sink.events("turn_ended")
    assert event["outcome"] == "error"
    assert event["error_kind"] == "overloaded"
    assert "seconds_since_asked" not in event
    assert (event["steered_count"], event["queued_count"]) == (2, 0)


async def test_a_failed_turn_from_a_host_that_predates_error_kinds_is_other(
    recorded,
):
    service, sink = recorded
    await service.report_item(AGENT, SESSION, **_turn("error", 1))
    await service.report_item(
        AGENT, SESSION, **_turn("interrupted", 1, turn_id="turn-2", command_id="turn-2")
    )

    assert [(e["outcome"], e["error_kind"]) for e in sink.events("turn_ended")] == [
        ("error", "other"),
        ("interrupted", "none"),
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "completed", "error_kind": "auth"},
        {"status": "error", "error_kind": "the provider's own words"},
    ],
)
async def test_an_error_kind_belongs_only_to_a_failed_turn_and_is_a_known_word(
    recorded, overrides
):
    service, _ = recorded
    with pytest.raises(SessionError, match="says why it failed"):
        await service.report_item(AGENT, SESSION, **_turn(revision=1, **overrides))


async def test_nothing_is_read_or_sent_while_telemetry_is_off(session_factory, people):
    service = AgentSessionActivityService(session_factory, None)
    assert await service.report_item(AGENT, SESSION, **_turn("completed", 1)) is True


# ── approvals ────────────────────────────────────────────────────────────────


async def _chat_device(session_factory, transport_user_id: str) -> str:
    """The telemetry device id of the chat account behind a platform person."""
    async with session_factory() as db:
        account = (
            await db.execute(
                select(ExternalUser)
                .join(Client, Client.id == ExternalUser.client_id)
                .where(Client.transport_user_id == transport_user_id)
            )
        ).scalar_one()
    return Pseudonyms(bytes(32)).chat_device_id(
        chat_account_key(account.bridge_id, account.external_user_id)
    )


async def _open(service, request_id: str, **overrides):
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


async def test_a_request_is_counted_once_with_the_model_its_session_last_ran(
    recorded, session_factory
):
    service, sink = recorded
    await service.report_item(
        AGENT, SESSION, **_turn("completed", 1, usage=[_spent("gpt-5-codex")])
    )

    await _open(service, "req-1")
    await _open(service, "req-1")

    assert sink.events("approval_requested") == [
        {
            "kind": "approval",
            "known_agent_type": "none",
            "agent_origin": "other",
            "model_family": "gpt-codex",
            "in_room": False,
        }
    ]
    (record,) = [r for r in sink.sent if r.name == "switch_core.approval_requested"]
    assert _user_id(record) == _ids((await _agent(session_factory)).owner_id)


async def test_a_platform_answer_is_the_room_s_and_the_linked_person_s(
    recorded, people, session_factory
):
    service, sink = recorded
    await _open(service, "req-1")
    await _open(service, "req-2")

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("always"),
        answerer=PlatformPerson(people.owner),
    )
    # The same answer again is not a second one.
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("always"),
        answerer=PlatformPerson(people.owner),
    )
    owner_id = (await _agent(session_factory)).owner_id
    with attributed("console", person=owner_id):
        await service.answer_approval(
            AGENT, SESSION, "req-2", answer=pick("deny"), answerer=SwitchUser(owner_id)
        )

    answered = sink.events("approval_answered")
    assert [(e["decision"], e["answered_via"]) for e in answered] == [
        ("accept_for_session", "room"),
        ("decline", "console_chat"),
    ]
    assert all("seconds_to_answer" in e for e in answered)
    records = [r for r in sink.sent if r.name == "switch_core.approval_answered"]
    assert [r.properties["source"] for r in records] == ["messaging_app", "console"]
    assert [_user_id(r) for r in records] == [_ids(owner_id)] * 2
    # With the chat account it was answered from, so Amplitude ties the two.
    assert records[0].identity[DEVICE_ID_ATTRIBUTE] == await _chat_device(
        session_factory, people.owner
    )


async def test_an_unlinked_answerer_is_nobody_and_a_web_answer_is_the_web_s(
    recorded, people, session_factory
):
    service, sink = recorded
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
    await _open(service, "req-1", room_id=room_id)
    await _open(service, "req-2")

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.stranger),
    )
    owner_id = (await _agent(session_factory)).owner_id
    with attributed("web", person=owner_id):
        await service.answer_approval(
            AGENT, SESSION, "req-2", answer=pick("allow"), answerer=SwitchUser(owner_id)
        )

    assert [
        (e["decision"], e["answered_via"]) for e in sink.events("approval_answered")
    ] == [("accept", "room"), ("accept", "web")]
    records = [r for r in sink.sent if r.name == "switch_core.approval_answered"]
    assert [_user_id(r) for r in records] == [None, _ids(owner_id)]
    # Someone with no Switch account is still one person, by their chat account.
    assert records[0].identity == {
        DEVICE_ID_ATTRIBUTE: await _chat_device(session_factory, people.stranger)
    }
    assert [e["in_room"] for e in sink.events("approval_requested")] == [True, False]


async def test_questions_are_answered_closed_requests_are_the_sessions_and_expiry_is_nobodys(
    recorded, people, session_factory
):
    service, sink = recorded
    await _open(service, "req-q", kind="questions", options=[], questions=QUESTIONS)
    await _open(service, "req-closed")
    await _open(service, "req-late", expires_at=datetime.now(UTC) + timedelta(hours=1))

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-q",
        answer=QuestionsResult(kind="questions", answers=_question_answers()),
        answerer=PlatformPerson(people.owner),
    )
    await service.close_approval(AGENT, SESSION, "req-closed")
    await service.close_approval(AGENT, SESSION, "req-closed")
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.request_id == "req-late")
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    [expired] = await service.expire_due()
    assert expired.request_id == "req-late"

    answered = sink.events("approval_answered")
    assert [
        (
            e["kind"],
            e["decision"],
            e["answered_via"],
            e.get("seconds_to_answer") is None,
        )
        for e in answered
    ] == [
        ("questions", "answered", "room", False),
        ("approval", "closed", "console_session", True),
        ("approval", "expired", "none", True),
    ]
    owner_id = (await _agent(session_factory)).owner_id
    records = [r for r in sink.sent if r.name == "switch_core.approval_answered"]
    assert [_user_id(r) for r in records] == [_ids(owner_id)] * 3


async def test_an_answer_that_finds_its_request_expired_reports_the_expiry(
    recorded, people, session_factory
):
    service, sink = recorded
    await _open(service, "req-1", expires_at=datetime.now(UTC) + timedelta(hours=1))
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.request_id == "req-1")
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )

    with pytest.raises(SessionError, match="expired"):
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("allow"),
            answerer=PlatformPerson(people.owner),
        )
    async with session_factory() as db:
        state = await db.scalar(
            select(ApprovalRequest.state).where(ApprovalRequest.request_id == "req-1")
        )
    assert state == "expired"
    assert await service.expire_due() == []

    assert [e["decision"] for e in sink.events("approval_answered")] == ["expired"]


def _question_answers() -> list[Answer]:
    return [
        Answer(question_id="q-env", selected_option_ids=["staging"], custom_text=None),
        Answer(question_id="q-checks", selected_option_ids=["lint"], custom_text=None),
    ]
