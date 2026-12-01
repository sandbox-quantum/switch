"""Box update deadlines and the critical-update stop."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, CloudMachine, User
from switch_core.db.session_scope import tenant_session
from switch_core.visibility.box_updates import (
    CRITICAL_NOTICE,
    UpdateTarget,
    due,
    stop_for_update,
)
from tests.switch_core.hosted_machine_helpers import seed_machine

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("severity", "window"),
    [
        ("high", timedelta(hours=72)),
        ("medium", timedelta(days=14)),
    ],
)
def test_a_box_is_flagged_only_past_its_deadline(severity, window) -> None:
    target = UpdateTarget("img@sha256:aa", severity, T0)
    assert due(target, T0 + window - timedelta(seconds=1), None) == "none"
    assert due(target, T0 + window, None) == "flag"


def test_a_low_update_waits_for_the_next_sleep_however_long() -> None:
    target = UpdateTarget("img@sha256:aa", "low", T0)
    assert target.deadline() is None
    assert due(target, T0 + timedelta(days=365), None) == "none"


def test_a_critical_update_tells_the_owner_then_stops_at_the_deadline() -> None:
    target = UpdateTarget("img@sha256:aa", "critical", T0)
    deadline = T0 + timedelta(hours=24)
    notice_from = deadline - CRITICAL_NOTICE
    assert due(target, notice_from - timedelta(seconds=1), None) == "none"
    assert due(target, notice_from, None) == "notify"
    assert due(target, notice_from, notice_from) == "none"
    assert due(target, deadline - timedelta(seconds=1), notice_from) == "none"
    assert due(target, deadline, notice_from) == "stop"


def test_a_critical_box_is_stopped_within_24_hours_even_untold() -> None:
    """The stop is due at the deadline, 24 hours, never later, told or not."""
    target = UpdateTarget("img@sha256:aa", "critical", T0)
    stop_at = next(
        T0 + timedelta(minutes=m)
        for m in range(0, 26 * 60)
        if due(target, T0 + timedelta(minutes=m), None) == "stop"
    )
    assert stop_at - T0 <= timedelta(hours=24)
    assert stop_at - T0 == timedelta(hours=24)


async def _box(session_factory, stop_reason=None, desired="running") -> str:
    async with session_factory() as session:
        user = User(
            name="u",
            email=f"u-{uuid.uuid4().hex[:8]}@example.test",
            role="user",
        )
        session.add(user)
        await session.commit()
        user_id = user.id
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        machine = await seed_machine(
            session,
            owner_id=user_id,
            state="ready",
            desired_state=desired,
            stop_reason=stop_reason,
            revision=1,
            backend="box",
        )
        await session.commit()
        return machine.id


async def test_the_stop_is_an_ordinary_sleep_a_message_wakes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    async with session_factory() as session:
        assert await stop_for_update(session, machine_id, T0)
        await session.commit()
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
        assert machine.revision == 2


@pytest.mark.parametrize("held", ["paused", "suspended", "admin", "turned_off"])
async def test_the_stop_never_replaces_a_hold(
    session_factory: async_sessionmaker[AsyncSession], held: str
) -> None:
    machine_id = await _box(session_factory, stop_reason=held, desired="stopped")
    async with session_factory() as session:
        assert not await stop_for_update(session, machine_id, T0)
        await session.commit()
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine.stop_reason == held
