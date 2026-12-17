"""Planted-bug tests for `properties/history/session_activity.py`."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    Room,
    User,
    room_agents,
)
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.session_activity.service import (
    ORPHANED_TURN_TEXT,
    AgentSessionActivityService,
    ApprovalOption,
    SwitchUser,
)
from switch_core.sessions.contract import ApprovalResult
from switch_core.tenant_context import tenant_scope

_PATH = Path(__file__).parents[4] / "properties" / "history" / "session_activity.py"
_SPEC = importlib.util.spec_from_file_location("history_session_activity", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
history_sa = importlib.util.module_from_spec(_SPEC)
sys.modules["history_session_activity"] = history_sa
_SPEC.loader.exec_module(history_sa)


async def _seed(url: str) -> tuple[str, str, str]:
    engine = create_async_engine(url, poolclass=NullPool)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        engine, expire_on_commit=False
    )
    suffix = uuid.uuid4().hex[:8]
    agent_id = f"agent-{suffix}"
    owner_id = f"owner-{suffix}"
    session_id = f"sess-{suffix}"
    turn_id = f"turn-{suffix}"
    try:
        with tenant_scope(TENANT_ZERO_ID):
            async with factory() as db, db.begin():
                await db.execute(
                    text(
                        "INSERT INTO tenants (id, name, slug) "
                        "VALUES (:tid, 'test', 'test') ON CONFLICT DO NOTHING"
                    ),
                    {"tid": TENANT_ZERO_ID},
                )
                db.add(
                    User(
                        id=owner_id,
                        name="Owner",
                        email=f"{owner_id}@example.test",
                        role="user",
                    )
                )
                await db.flush()
                key = ApiKey(
                    user_id=owner_id,
                    key_hash=uuid.uuid4().hex,
                    encrypted_key="",
                    label="hist",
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
                        description="history test agent",
                        agent_type="session_addressable",
                        connector_type="codex",
                        integration_profile={},
                        client_id=client.id,
                        api_key_id=key.id,
                        owner_id=owner_id,
                    )
                )
                room = Room(
                    transport_room_id=f"!{suffix}:test",
                    name=f"room-{suffix}",
                    description="",
                )
                db.add(room)
                await db.flush()
                await db.execute(
                    insert(room_agents).values(room_id=room.id, agent_id=agent_id)
                )
                room_id = room.id

            service = AgentSessionActivityService(factory, None)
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
                message_id="m-0",
                occurred_at=now,
                usage=[],
            )
            await service.report_item(
                agent_id,
                session_id,
                turn_id=turn_id,
                item_id="msg-1",
                kind="user-message",
                revision=1,
                status="completed",
                title="",
                text="steered once",
                command_id=None,
                room_id=room_id,
                thread_id=None,
                message_id="m-steer-1",
                occurred_at=now,
                usage=[],
                delivery="steered",
            )
            await service.open_approval(
                agent_id,
                session_id,
                request_id="req-open",
                turn_id=turn_id,
                kind="approval",
                title="Open?",
                detail="",
                options=[ApprovalOption("yes", "Yes", "accept")],
                questions=[],
                room_id=room_id,
                thread_id=None,
                expires_at=now + timedelta(hours=1),
            )
            await service.open_approval(
                agent_id,
                session_id,
                request_id="req-done",
                turn_id=turn_id,
                kind="approval",
                title="Done?",
                detail="",
                options=[ApprovalOption("yes", "Yes", "accept")],
                questions=[],
                room_id=room_id,
                thread_id=None,
                expires_at=now + timedelta(hours=1),
            )
            await service.answer_approval(
                agent_id,
                session_id,
                "req-done",
                answer=ApprovalResult(kind="approval", option_id="yes"),
                answerer=SwitchUser(user_id=owner_id),
            )
    finally:
        await engine.dispose()
    return agent_id, session_id, turn_id


def _run_check(url: str, mutate: str | None) -> list[str]:
    async def go() -> list[str]:
        await _seed(url)
        conn = await asyncpg.connect(
            url.replace("postgresql+asyncpg://", "postgresql://")
        )
        try:
            if mutate is not None:
                changed = await conn.execute(mutate)
                assert not changed.endswith(" 0"), f"mutation changed no row: {changed}"
            hist = await history_sa.load(conn, None)
        finally:
            await conn.close()
        return history_sa.violations(hist)

    found: list[str] = asyncio.run(go())
    return found


def test_clean_session_activity_history_passes(postgres_schema: str) -> None:
    assert _run_check(postgres_schema, None) == []


@pytest.mark.parametrize(
    ("property_id", "mutation"),
    [
        (
            "steering.order-preserved",
            "INSERT INTO session_activity_items "
            "(tenant_id, agent_id, session_id, turn_id, item_id, kind, subagent, "
            "revision, status, title, text, message_id, delivery, occurred_at) "
            "SELECT tenant_id, agent_id, session_id, turn_id, 'msg-dup', kind, "
            "subagent, revision, status, title, text, message_id, delivery, occurred_at "
            "FROM session_activity_items WHERE item_id = 'msg-1' LIMIT 1",
        ),
        (
            "steering.order-preserved",
            "INSERT INTO session_activity_items "
            "(tenant_id, agent_id, session_id, turn_id, item_id, kind, subagent, "
            "revision, status, title, text, message_id, delivery, occurred_at, created_at) "
            "SELECT tenant_id, agent_id, session_id, turn_id, 'msg-2', kind, "
            "subagent, revision, status, title, text, 'm-steer-0', delivery, "
            "occurred_at - interval '1 minute', created_at + interval '1 second' "
            "FROM session_activity_items WHERE item_id = 'msg-1' LIMIT 1",
        ),
        (
            "session.orphaned-turn-reaped-only-offline",
            f"UPDATE session_activity_items SET status = 'interrupted', "
            f"text = '{ORPHANED_TURN_TEXT.replace(chr(39), chr(39) * 2)}' "
            "WHERE item_id = 'turn'",
        ),
        (
            "session.approval-single-settlement",
            "UPDATE approval_requests SET answer = 'not-an-option' "
            "WHERE request_id = 'req-done'",
        ),
        (
            "session.approval-single-settlement",
            "UPDATE approval_requests SET answered_at = expires_at + interval '1 minute' "
            "WHERE request_id = 'req-done'",
        ),
        (
            "session.approval-single-settlement",
            "UPDATE approval_requests SET answered_by = 'someone' "
            "WHERE request_id = 'req-open'",
        ),
    ],
)
def test_each_session_activity_check_fails_on_its_bug(
    postgres_schema: str, property_id: str, mutation: str
) -> None:
    found: list[Any] = _run_check(postgres_schema, mutation)
    assert any(line.startswith(f"{property_id}: ") for line in found), found
