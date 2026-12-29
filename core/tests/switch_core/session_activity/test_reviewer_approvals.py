from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from switch_core.addressing import AddressingPolicy
from switch_core.approver_mention import role_approvers_in
from switch_core.db.models import ApprovalRequest, User
from switch_core.db.stores.room_reviewer_store import RoomReviewerStore
from switch_core.session_activity.service import (
    ApprovalOption,
    SwitchUser,
)
from switch_core.sessions.errors import SessionError

from .conftest import make_agent, make_room, pick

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


@pytest.mark.asyncio
async def test_room_reviewer_role_enforced_and_requester_cannot_self_approve(
    service, session_factory
):
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        owner_id = await make_agent(
            db, agent_id, policy=AddressingPolicy(mode="anyone")
        )
        room_id = await make_room(db, member=agent_id)
        requester_id = await _make_user(db, "requester")
        non_reviewer_id = await _make_user(db, "bystander")
        reviewer_id = await _make_user(db, "reviewer")
        store = RoomReviewerStore()
        # Even if the requester also holds the reviewer role, exclude_requester blocks them.
        await store.add(db, room_id=room_id, role_name="art-lead", user_id=requester_id)
        await store.add(db, room_id=room_id, role_name="art-lead", user_id=reviewer_id)

    req = await service.open_approval(
        agent_id,
        "sess-1",
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Approve Blender save",
        detail="Save hero_prop.blend",
        options=OPTIONS,
        questions=[],
        room_id=room_id,
        thread_id="thread-1",
        expires_at=None,
        approver_role="art-lead",
        exclude_requester=True,
        requester_user_id=requester_id,
    )
    assert req.state == "open"

    # Bystander (not in art-lead) is rejected; request stays open.
    with pytest.raises(SessionError) as exc:
        await service.answer_approval(
            agent_id,
            "sess-1",
            "req-1",
            answer=pick("approve"),
            answerer=SwitchUser(user_id=non_reviewer_id),
        )
    assert exc.value.code == "NOT_AUTHORIZED"

    # Owner (not in art-lead) is also rejected when scoped to art-lead.
    with pytest.raises(SessionError) as exc:
        await service.answer_approval(
            agent_id,
            "sess-1",
            "req-1",
            answer=pick("approve"),
            answerer=SwitchUser(user_id=owner_id),
        )
    assert exc.value.code == "NOT_AUTHORIZED"

    # Requester cannot self-approve even though they hold art-lead.
    with pytest.raises(SessionError) as exc:
        await service.answer_approval(
            agent_id,
            "sess-1",
            "req-1",
            answer=pick("approve"),
            answerer=SwitchUser(user_id=requester_id),
        )
    assert exc.value.code == "NOT_AUTHORIZED"

    # Designated reviewer settles the request.
    settled = await service.answer_approval(
        agent_id,
        "sess-1",
        "req-1",
        answer=pick("approve"),
        answerer=SwitchUser(user_id=reviewer_id),
    )
    assert settled.state == "answered"
    assert settled.answer == "approve"

    # Mention resolution finds both room-level art-leads.
    async with session_factory() as db:
        approvers = await role_approvers_in(db, room_id, "art-lead", bridge_id=None)
        assert len(approvers) == 2


@pytest.mark.asyncio
async def test_role_holder_allowed_when_allowed_approver_ids_also_set(
    service, session_factory
):
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        await make_agent(db, agent_id, policy=AddressingPolicy(mode="anyone"))
        room_id = await make_room(db, member=agent_id)
        listed_user = await _make_user(db, "listed")
        role_user = await _make_user(db, "roleholder")
        await RoomReviewerStore().add(
            db, room_id=room_id, role_name="art-lead", user_id=role_user
        )

    await service.open_approval(
        agent_id,
        "sess-or",
        request_id="req-or",
        turn_id="turn-or",
        kind="approval",
        title="Approve export",
        detail=None,
        options=OPTIONS,
        questions=[],
        room_id=room_id,
        thread_id=None,
        expires_at=None,
        approver_role="art-lead",
        allowed_approver_ids=[listed_user],
        exclude_requester=False,
        requester_user_id=None,
    )

    settled = await service.answer_approval(
        agent_id,
        "sess-or",
        "req-or",
        answer=pick("approve"),
        answerer=SwitchUser(user_id=role_user),
    )
    assert settled.state == "answered"
    assert settled.answer == "approve"


@pytest.mark.asyncio
async def test_non_reviewer_answering_expired_request_still_records_expiry(
    service, session_factory
):
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        await make_agent(db, agent_id, policy=AddressingPolicy(mode="anyone"))
        room_id = await make_room(db, member=agent_id)
        bystander_id = await _make_user(db, "bystander")

    await service.open_approval(
        agent_id,
        "sess-exp",
        request_id="req-exp",
        turn_id="turn-exp",
        kind="approval",
        title="Expired save",
        detail=None,
        options=OPTIONS,
        questions=[],
        room_id=room_id,
        thread_id=None,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        approver_role="art-lead",
        exclude_requester=False,
        requester_user_id=None,
    )
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.request_id == "req-exp")
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=10))
        )

    with pytest.raises(SessionError) as exc:
        await service.answer_approval(
            agent_id,
            "sess-exp",
            "req-exp",
            answer=pick("approve"),
            answerer=SwitchUser(user_id=bystander_id),
        )
    assert exc.value.code == "NOT_AUTHORIZED"

    async with session_factory() as db:
        row = await service._approvals.get(
            db, agent_id, "sess-exp", "req-exp", for_update=False
        )
        assert row is not None
        assert row.state == "expired"
