from __future__ import annotations

from datetime import UTC, datetime

import pytest

from switch_core.session_activity.allowance import ActivityAllowance
from switch_core.sessions.errors import SessionError
from switch_core.tenant_context import current_tenant_id

from .conftest import AGENT

SESSION = "session-demo"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _allowance(clock: _Clock, **limits: float) -> ActivityAllowance:
    values: dict[str, float] = dict(
        burst=100, per_second=1, max_rows_per_agent=100, max_rows_per_session=100
    )
    values.update(limits)
    return ActivityAllowance(
        burst=int(values["burst"]),
        per_second=values["per_second"],
        max_rows_per_agent=int(values["max_rows_per_agent"]),
        max_rows_per_session=int(values["max_rows_per_session"]),
        clock=clock,
    )


async def _report(allowance, service, session_factory, item_id, session_id=SESSION):
    """What the route does: admit, then record."""
    tenant_id = current_tenant_id()
    assert tenant_id is not None
    await allowance.admit(
        session_factory,
        tenant_id=tenant_id,
        agent_id=AGENT,
        session_id=session_id,
        turn_id="turn-1",
        item_id=item_id,
    )
    await service.report_item(
        AGENT,
        session_id,
        turn_id="turn-1",
        item_id=item_id,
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


async def test_only_a_report_that_adds_a_row_is_charged(service, session_factory):
    clock = _Clock()
    allowance = _allowance(clock, burst=1, per_second=0.5)
    await _report(allowance, service, session_factory, "tool-1")
    # Its row is stored: a host replaying it is never refused.
    for _ in range(5):
        await _report(allowance, service, session_factory, "tool-1")

    with pytest.raises(SessionError) as refused:
        await _report(allowance, service, session_factory, "tool-2")
    assert refused.value.code == "RATE_LIMITED"
    assert "Report this step again in 2 s" in str(refused.value)

    clock.now += 2
    await _report(allowance, service, session_factory, "tool-2")


async def test_a_session_holds_at_most_its_cap(service, session_factory):
    allowance = _allowance(_Clock(), max_rows_per_session=2)
    await _report(allowance, service, session_factory, "tool-1")
    await _report(allowance, service, session_factory, "tool-2")

    with pytest.raises(SessionError) as refused:
        await _report(allowance, service, session_factory, "tool-3")
    assert refused.value.code == "LIMIT_REACHED"
    assert SESSION in str(refused.value)
    # Another session of the agent has room of its own.
    await _report(allowance, service, session_factory, "tool-1", "session-two")


async def test_an_agent_holds_at_most_its_cap_across_its_sessions(
    service, session_factory
):
    allowance = _allowance(_Clock(), max_rows_per_agent=3)
    await _report(allowance, service, session_factory, "tool-1", "one")
    await _report(allowance, service, session_factory, "tool-2", "one")
    await _report(allowance, service, session_factory, "tool-1", "two")

    with pytest.raises(SessionError) as refused:
        await _report(allowance, service, session_factory, "tool-1", "three")
    assert refused.value.code == "LIMIT_REACHED"
    assert "this agent" in str(refused.value).lower()


async def test_the_caps_are_counted_from_the_database_not_only_this_process(
    service, session_factory
):
    """Rows another process added count: a fresh allowance reads them."""
    first = _allowance(_Clock())
    await _report(first, service, session_factory, "tool-1")
    await _report(first, service, session_factory, "tool-2")

    second = _allowance(_Clock(), max_rows_per_session=2)
    with pytest.raises(SessionError) as refused:
        await _report(second, service, session_factory, "tool-3")
    assert refused.value.code == "LIMIT_REACHED"
