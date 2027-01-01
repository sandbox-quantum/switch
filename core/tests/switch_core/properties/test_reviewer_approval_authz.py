from __future__ import annotations

import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from switch_core.addressing import AddressingPolicy
from switch_core.db.models import User
from switch_core.db.stores.room_reviewer_store import RoomReviewerStore
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    ApprovalOption,
    SwitchUser,
)
from switch_core.sessions.errors import SessionError
from tests.switch_core.session_activity.conftest import make_agent, make_room, pick

OPTIONS = [
    ApprovalOption("approve", "Approve & Save", "accept"),
    ApprovalOption("discard", "Discard & Revert", "decline"),
]


async def _make_user(db, prefix: str) -> str:
    suffix = uuid.uuid4().hex[:8]
    uid = f"{prefix}-{suffix}"
    db.add(
        User(
            id=uid,
            name=f"{prefix.title()} {suffix}",
            email=f"{uid}@example.test",
            role="user",
        )
    )
    await db.flush()
    return uid


@pytest.mark.property("session.reviewer-approval-authz")
@pytest.mark.asyncio
@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    exclude_requester=st.booleans(),
    requester_is_reviewer=st.booleans(),
    order=st.permutations(["requester", "bystander", "reviewer_a", "reviewer_b"]),
)
async def test_property_reviewer_approval_authz(
    session_factory,
    exclude_requester: bool,
    requester_is_reviewer: bool,
    order: list[str],
):
    service = AgentSessionActivityService(session_factory, telemetry=None)
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    req_id = f"req-{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        await make_agent(db, agent_id, policy=AddressingPolicy(mode="anyone"))
        room_id = await make_room(db, member=agent_id)
        principals = {
            "requester": await _make_user(db, "req"),
            "bystander": await _make_user(db, "bys"),
            "reviewer_a": await _make_user(db, "reva"),
            "reviewer_b": await _make_user(db, "revb"),
        }
        store = RoomReviewerStore()
        await store.add(
            db, room_id=room_id, role_name="reviewer", user_id=principals["reviewer_a"]
        )
        await store.add(
            db, room_id=room_id, role_name="reviewer", user_id=principals["reviewer_b"]
        )
        if requester_is_reviewer:
            await store.add(
                db,
                room_id=room_id,
                role_name="reviewer",
                user_id=principals["requester"],
            )

    await service.open_approval(
        agent_id,
        "sess-prop",
        request_id=req_id,
        turn_id="turn-prop",
        kind="approval",
        title="Approve asset commit",
        detail=None,
        options=OPTIONS,
        questions=[],
        room_id=room_id,
        thread_id=None,
        expires_at=None,
        approver_role="reviewer",
        exclude_requester=exclude_requester,
        requester_user_id=principals["requester"],
    )

    winner: str | None = None
    for role_key in order:
        uid = principals[role_key]
        is_reviewer = role_key in ("reviewer_a", "reviewer_b") or (
            role_key == "requester" and requester_is_reviewer
        )
        blocked_self = exclude_requester and role_key == "requester"
        expected_allowed = is_reviewer and not blocked_self

        if winner is None and expected_allowed:
            row = await service.answer_approval(
                agent_id,
                "sess-prop",
                req_id,
                answer=pick("approve"),
                answerer=SwitchUser(user_id=uid),
            )
            assert row.state == "answered"
            winner = role_key
        else:
            with pytest.raises(SessionError) as exc:
                await service.answer_approval(
                    agent_id,
                    "sess-prop",
                    req_id,
                    answer=pick("discard"),
                    answerer=SwitchUser(user_id=uid),
                )
            if not expected_allowed:
                assert exc.value.code == "NOT_AUTHORIZED"
            else:
                assert exc.value.code == "REQUEST_CLOSED"

    assert winner is not None
