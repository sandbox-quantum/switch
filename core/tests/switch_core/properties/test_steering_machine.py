"""Code-level property tests for mid-turn steering, turn & item lifecycle,
orphaned-turn reaping, and interactive approval authorization & settlement,
run against real PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import insert, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import switch_core.box_cluster as box_cluster_mod
from switch_core.addressing import AddressingPolicy, owner_only_policy
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentConnectionRecord,
    AgentSession,
    AgentSessionActivityItem,
    AgentSessionPlacement,
    ApiKey,
    ApprovalRequest,
    Client,
    Room,
    SwitchCoreProcess,
    User,
    room_agents,
)
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.session_activity.bridge_turns import turn_view
from switch_core.session_activity.maintenance import end_orphaned_turns_once
from switch_core.session_activity.service import (
    ORPHANED_TURN_QUIET,
    ORPHANED_TURN_TEXT,
    AgentSessionActivityService,
    ApprovalOption,
    SwitchUser,
)
from switch_core.sessions.contract import TURN_ENDED, ApprovalResult
from switch_core.sessions.errors import SessionError
from switch_core.tenant_context import current_tenant_id, tenant_scope


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


def _session_factory(url: str) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(url, poolclass=NullPool)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed_agent_and_room(
    factory: async_sessionmaker[AsyncSession],
    *,
    policy: AddressingPolicy | None,
) -> tuple[str, str, str, str]:
    """Create owner, stranger, agent, and room; return (agent_id, room_id, owner_id, stranger_id)."""
    suffix = uuid.uuid4().hex[:8]
    agent_id = f"agent-{suffix}"
    owner_id = f"owner-{suffix}"
    stranger_id = f"stranger-{suffix}"
    async with factory() as db, db.begin():
        await db.execute(
            text(
                "INSERT INTO tenants (id, name, slug) "
                "VALUES (:tid, 'test', 'test') ON CONFLICT DO NOTHING"
            ),
            {"tid": TENANT_ZERO_ID},
        )
        db.add_all(
            [
                User(
                    id=owner_id,
                    name="Owner",
                    email=f"{owner_id}@example.test",
                    role="user",
                ),
                User(
                    id=stranger_id,
                    name="Stranger",
                    email=f"{stranger_id}@example.test",
                    role="user",
                ),
            ]
        )
        await db.flush()
        key = ApiKey(
            user_id=owner_id,
            key_hash=uuid.uuid4().hex,
            encrypted_key="",
            label="prop",
            type="agent",
        )
        client = Client(
            transport_user_id=f"@{agent_id}:example.test",
            display_name=agent_id,
            type="agent",
        )
        db.add_all([key, client])
        await db.flush()
        db.add(
            Agent(
                id=agent_id,
                name=agent_id,
                description="property test agent",
                agent_type="session_addressable",
                connector_type="codex",
                integration_profile={},
                client_id=client.id,
                api_key_id=key.id,
                owner_id=owner_id,
                addressing_policy=policy.model_dump() if policy is not None else None,
            )
        )
        room = Room(
            transport_room_id=f"!{suffix}:test",
            name=f"room-{suffix}",
            description="",
        )
        db.add(room)
        await db.flush()
        await db.execute(insert(room_agents).values(room_id=room.id, agent_id=agent_id))
        room_id = room.id
    return agent_id, room_id, owner_id, stranger_id


@pytest.mark.property("steering.capability-respected")
@pytest.mark.property("steering.order-preserved")
@pytest.mark.property("steering.turn-end-race-no-loss")
@pytest.mark.property("steering.work-markers-cleared")
@given(
    steered_ids=st.lists(
        st.text(
            alphabet=st.characters(whitelist_categories=("Ll", "Nd")),
            min_size=2,
            max_size=8,
        ),
        min_size=1,
        max_size=5,
        unique=True,
    ),
    terminal=st.sampled_from(["completed", "interrupted", "error"]),
    bad_kind=st.sampled_from(["turn", "assistant-message", "tool-activity", "notice"]),
)
def test_steered_order_capability_and_work_markers(
    postgres_schema: str,
    steered_ids: list[str],
    terminal: str,
    bad_kind: str,
) -> None:
    async def go() -> None:
        engine, factory = _session_factory(postgres_schema)
        try:
            with tenant_scope(TENANT_ZERO_ID):
                agent_id, room_id, _, _ = await _seed_agent_and_room(
                    factory, policy=None
                )
                service = AgentSessionActivityService(factory, None)
                session_id = f"sess-{uuid.uuid4().hex[:6]}"
                turn_id = f"turn-{uuid.uuid4().hex[:6]}"
                now = datetime.now(UTC)

                # Non-user-message items carrying a delivery value are rejected.
                with pytest.raises(SessionError):
                    await service.report_item(
                        agent_id,
                        session_id,
                        turn_id=turn_id,
                        item_id="notice:bad" if bad_kind == "notice" else "bad-1",
                        kind=bad_kind,
                        revision=1,
                        status="running"
                        if bad_kind == "turn"
                        else ("info" if bad_kind == "notice" else "in-progress"),
                        title="",
                        text="",
                        command_id=None,
                        room_id=room_id,
                        thread_id=None,
                        message_id="m-bad",
                        occurred_at=now,
                        usage=[],
                        delivery="steered",
                    )

                await service.report_item(
                    agent_id,
                    session_id,
                    turn_id=turn_id,
                    item_id=TURN_ITEM_ID,
                    kind="turn",
                    revision=1,
                    status="running",
                    title="",
                    text="",
                    command_id=None,
                    room_id=room_id,
                    thread_id=None,
                    message_id="m-root",
                    occurred_at=now,
                    usage=[],
                )

                for idx, mid in enumerate(steered_ids, start=1):
                    item_id = f"msg-{idx:02d}"
                    # Report steered item, then replay duplicate revision: must not duplicate.
                    assert await service.report_item(
                        agent_id,
                        session_id,
                        turn_id=turn_id,
                        item_id=item_id,
                        kind="user-message",
                        revision=1,
                        status="completed",
                        title="",
                        text=f"steer {mid}",
                        command_id=None,
                        room_id=room_id,
                        thread_id=None,
                        message_id=mid,
                        occurred_at=now + timedelta(milliseconds=idx),
                        usage=[],
                        delivery="steered",
                    )
                    assert not await service.report_item(
                        agent_id,
                        session_id,
                        turn_id=turn_id,
                        item_id=item_id,
                        kind="user-message",
                        revision=1,
                        status="completed",
                        title="",
                        text=f"steer {mid}",
                        command_id=None,
                        room_id=room_id,
                        thread_id=None,
                        message_id=mid,
                        occurred_at=now + timedelta(milliseconds=idx),
                        usage=[],
                        delivery="steered",
                    )

                rows_active = await service.turn_items(agent_id, session_id, turn_id)
                view_active = turn_view(rows_active)
                assert view_active is not None
                assert not view_active.ended
                assert view_active.steered_messages == steered_ids

                # End turn with any terminal status: view becomes ended (work markers clear).
                assert await service.report_item(
                    agent_id,
                    session_id,
                    turn_id=turn_id,
                    item_id=TURN_ITEM_ID,
                    kind="turn",
                    revision=2,
                    status=terminal,
                    title="",
                    text="",
                    command_id=None,
                    room_id=room_id,
                    thread_id=None,
                    message_id="m-root",
                    occurred_at=now + timedelta(seconds=1),
                    usage=[],
                )
                rows_ended = await service.turn_items(agent_id, session_id, turn_id)
                view_ended = turn_view(rows_ended)
                assert view_ended is not None
                assert view_ended.ended
                assert view_ended.steered_messages == steered_ids
        finally:
            await engine.dispose()

    _run_async(go())


@pytest.mark.property("session.item-revision-monotonic")
@pytest.mark.property("session.turn-ended-terminal")
@given(
    revisions=st.lists(st.integers(min_value=0, max_value=12), min_size=2, max_size=12),
    terminal=st.sampled_from(sorted(TURN_ENDED)),
)
def test_item_revision_monotonic_and_turn_ended_terminal(
    postgres_schema: str,
    revisions: list[int],
    terminal: str,
) -> None:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(box_cluster_mod, "_process_on", True)
        _run_async(_run_revision_and_terminal(postgres_schema, revisions, terminal))


async def _run_revision_and_terminal(
    postgres_schema: str,
    revisions: list[int],
    terminal: str,
) -> None:
    engine, factory = _session_factory(postgres_schema)
    try:
        with tenant_scope(TENANT_ZERO_ID):
            agent_id, room_id, _, _ = await _seed_agent_and_room(factory, policy=None)
            service = AgentSessionActivityService(factory, None)
            session_id = f"sess-{uuid.uuid4().hex[:6]}"
            turn_id = f"turn-{uuid.uuid4().hex[:6]}"
            now = datetime.now(UTC)

            highest = -1
            for rev in revisions:
                moved = await service.report_item(
                    agent_id,
                    session_id,
                    turn_id=turn_id,
                    item_id="tool-1",
                    kind="tool-activity",
                    revision=rev,
                    status="completed" if rev % 2 == 0 else "in-progress",
                    title=f"rev-{rev}",
                    text=f"body-{rev}",
                    command_id=None,
                    room_id=room_id,
                    thread_id=None,
                    message_id=None,
                    occurred_at=now,
                    usage=[],
                )
                if rev > highest:
                    assert moved is True
                    highest = rev
                else:
                    assert moved is False

            rows = await service.turn_items(agent_id, session_id, turn_id)
            tool_row = next(r for r in rows if r.item_id == "tool-1")
            assert tool_row.revision == highest
            assert tool_row.title == f"rev-{highest}"

            # End the turn, then attempt to reopen it with a higher revision:
            # under terminal fencing (box cluster), non-terminal transition is rejected.
            assert await service.report_item(
                agent_id,
                session_id,
                turn_id=turn_id,
                item_id=TURN_ITEM_ID,
                kind="turn",
                revision=1,
                status=terminal,
                title="",
                text="",
                command_id=None,
                room_id=room_id,
                thread_id=None,
                message_id=None,
                occurred_at=now,
                usage=[],
            )
            reopened = await service.report_item(
                agent_id,
                session_id,
                turn_id=turn_id,
                item_id=TURN_ITEM_ID,
                kind="turn",
                revision=2,
                status="running",
                title="",
                text="",
                command_id=None,
                room_id=room_id,
                thread_id=None,
                message_id=None,
                occurred_at=now + timedelta(seconds=1),
                usage=[],
            )
            assert reopened is False

            rows_after = await service.turn_items(agent_id, session_id, turn_id)
            view = turn_view(rows_after)
            assert view is not None
            assert view.turn.status == terminal
            elapsed = view.elapsed_seconds(now + timedelta(seconds=2))
            assert elapsed is None or elapsed >= 0
    finally:
        await engine.dispose()


@pytest.mark.property("session.orphaned-turn-reaped-only-offline")
@given(
    placed_live=st.booleans(),
    fresh_heartbeat=st.booleans(),
    open_approval=st.booleans(),
    quiet_minutes=st.sampled_from([0, 5, 11, 35]),
)
def test_orphaned_turn_reaped_only_when_offline_and_quiet(
    postgres_schema: str,
    placed_live: bool,
    fresh_heartbeat: bool,
    open_approval: bool,
    quiet_minutes: int,
) -> None:
    async def go() -> None:
        engine, factory = _session_factory(postgres_schema)
        try:
            with tenant_scope(TENANT_ZERO_ID):
                agent_id, room_id, _, _ = await _seed_agent_and_room(
                    factory, policy=None
                )
                service = AgentSessionActivityService(factory, None)
                session_id = f"sess-{uuid.uuid4().hex[:6]}"
                turn_id = f"turn-{uuid.uuid4().hex[:6]}"
                now = datetime.now(UTC)

                await service.report_item(
                    agent_id,
                    session_id,
                    turn_id=turn_id,
                    item_id=TURN_ITEM_ID,
                    kind="turn",
                    revision=1,
                    status="running",
                    title="",
                    text="",
                    command_id=None,
                    room_id=room_id,
                    thread_id=None,
                    message_id=None,
                    occurred_at=now,
                    usage=[],
                )

                if open_approval:
                    await service.open_approval(
                        agent_id,
                        session_id,
                        request_id=f"req-{uuid.uuid4().hex[:6]}",
                        turn_id=turn_id,
                        kind="approval",
                        title="Proceed?",
                        detail="",
                        options=[ApprovalOption("yes", "Yes", "accept")],
                        questions=[],
                        room_id=room_id,
                        thread_id=None,
                        expires_at=now + timedelta(hours=1),
                    )

                async with factory() as db, db.begin():
                    if placed_live:
                        proc_id = f"proc-{uuid.uuid4().hex[:6]}"
                        conn_id = f"conn-{uuid.uuid4().hex[:6]}"
                        db.add(
                            SwitchCoreProcess(
                                id=proc_id,
                                beat_at=now,
                                stopped_at=None,
                            )
                        )
                        await db.flush()
                        db.add(
                            AgentConnectionRecord(
                                id=conn_id,
                                tenant_id=current_tenant_id(),
                                agent_id=agent_id,
                                process_id=proc_id,
                                incarnation=1,
                                scope="all",
                                delivery_filter="addressed",
                                spawn_capable=False,
                                transport="sse",
                                closed_at=None,
                            )
                        )
                        await db.flush()
                        db.add(
                            AgentSessionPlacement(
                                tenant_id=current_tenant_id(),
                                agent_id=agent_id,
                                session_id=session_id,
                                room_id=room_id,
                                connection_id=conn_id,
                            )
                        )
                    if fresh_heartbeat:
                        db.add(
                            AgentSession(
                                tenant_id=current_tenant_id(),
                                agent_id=agent_id,
                                room_id=room_id,
                                lifecycle="heartbeat",
                                last_seen_at=now,
                            )
                        )
                    if quiet_minutes > 0:
                        await db.execute(
                            update(AgentSessionActivityItem)
                            .where(
                                AgentSessionActivityItem.agent_id == agent_id,
                                AgentSessionActivityItem.session_id == session_id,
                                AgentSessionActivityItem.turn_id == turn_id,
                            )
                            .values(
                                updated_at=text(
                                    f"now() - interval '{quiet_minutes} minutes'"
                                )
                            )
                        )

                await end_orphaned_turns_once(factory)

                rows = await service.turn_items(agent_id, session_id, turn_id)
                turn_row = next(r for r in rows if r.item_id == TURN_ITEM_ID)
                should_reap = (
                    not placed_live
                    and not fresh_heartbeat
                    and not open_approval
                    and timedelta(minutes=quiet_minutes) >= ORPHANED_TURN_QUIET
                )
                if should_reap:
                    assert turn_row.status == "interrupted"
                    assert turn_row.text == ORPHANED_TURN_TEXT
                else:
                    assert turn_row.status == "running"
        finally:
            await engine.dispose()

    _run_async(go())


@pytest.mark.property("session.approval-authz")
@pytest.mark.property("session.approval-single-settlement")
@given(
    policy_mode=st.sampled_from(["owner_only", "anyone"]),
    first_actor=st.sampled_from(["owner", "stranger"]),
    option_id=st.sampled_from(["yes", "no", "invalid-opt"]),
    expired=st.booleans(),
)
def test_approval_authz_and_single_settlement(
    postgres_schema: str,
    policy_mode: str,
    first_actor: str,
    option_id: str,
    expired: bool,
) -> None:
    async def go() -> None:
        engine, factory = _session_factory(postgres_schema)
        try:
            with tenant_scope(TENANT_ZERO_ID):
                policy = (
                    owner_only_policy([])
                    if policy_mode == "owner_only"
                    else AddressingPolicy(rules=[])
                )
                agent_id, room_id, owner_id, stranger_id = await _seed_agent_and_room(
                    factory, policy=policy
                )
                service = AgentSessionActivityService(factory, None)
                session_id = f"sess-{uuid.uuid4().hex[:6]}"
                turn_id = f"turn-{uuid.uuid4().hex[:6]}"
                req_id = f"req-{uuid.uuid4().hex[:6]}"
                now = datetime.now(UTC)

                await service.open_approval(
                    agent_id,
                    session_id,
                    request_id=req_id,
                    turn_id=turn_id,
                    kind="approval",
                    title="Approve action?",
                    detail="",
                    options=[
                        ApprovalOption("yes", "Yes", "accept"),
                        ApprovalOption("no", "No", "decline"),
                    ],
                    questions=[],
                    room_id=room_id,
                    thread_id=None,
                    expires_at=now + timedelta(hours=1),
                )

                if expired:
                    async with factory() as db, db.begin():
                        await db.execute(
                            update(ApprovalRequest)
                            .where(
                                ApprovalRequest.agent_id == agent_id,
                                ApprovalRequest.session_id == session_id,
                                ApprovalRequest.request_id == req_id,
                            )
                            .values(expires_at=now - timedelta(minutes=1))
                        )

                actor_id = owner_id if first_actor == "owner" else stranger_id
                authorized = first_actor == "owner" or policy_mode == "anyone"
                valid_option = option_id in ("yes", "no")
                answer = ApprovalResult(kind="approval", option_id=option_id)

                if authorized and valid_option and not expired:
                    settled = await service.answer_approval(
                        agent_id,
                        session_id,
                        req_id,
                        answer=answer,
                        answerer=SwitchUser(user_id=actor_id),
                    )
                    assert settled.state == "answered"
                    # A second, different answer must be rejected (single settlement).
                    other_opt = "no" if option_id == "yes" else "yes"
                    with pytest.raises(SessionError):
                        await service.answer_approval(
                            agent_id,
                            session_id,
                            req_id,
                            answer=ApprovalResult(kind="approval", option_id=other_opt),
                            answerer=SwitchUser(user_id=owner_id),
                        )
                else:
                    with pytest.raises(SessionError):
                        await service.answer_approval(
                            agent_id,
                            session_id,
                            req_id,
                            answer=answer,
                            answerer=SwitchUser(user_id=actor_id),
                        )
        finally:
            await engine.dispose()

    _run_async(go())
