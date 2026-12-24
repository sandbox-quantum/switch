"""Box requests' advisory locks are taken in one order by every path, so the
provisioner's claim and the sweep's bind timeouts can run at once without a
deadlock, and a claim that loses a deadlock anyway is tried once more."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import ServerAuditEvent
from switch_core.db.stores.hosted_machine_store import _advisory_lock
from switch_core.gateway import hosted_provisioner
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_provision import (
    ACTION,
    claim_provision,
    expire_binds,
)

# Ids in the opposite order to the requests' ages, as random ids often are.
OLDER, NEWER = "b-older-bind", "a-newer-bind"


async def _two_finished_binds(
    factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    async with factory() as session:
        for request_id, age in ((OLDER, 5), (NEWER, 4)):
            at = now - timedelta(minutes=age)
            machine = f"machine-{request_id}"
            session.add(
                ServerAuditEvent(
                    id=request_id,
                    occurred_at=at,
                    action=ACTION,
                    target_type="box",
                    details={
                        "phase": "requested",
                        "kind": "bind",
                        "machine_id": machine,
                    },
                )
            )
            session.add(
                ServerAuditEvent(
                    occurred_at=at + timedelta(seconds=30),
                    action=ACTION,
                    target_type="box",
                    details={
                        "phase": "result",
                        "result": "done",
                        "linked_to": request_id,
                        "machine_id": machine,
                    },
                )
            )
        await session.commit()


async def _waiters(factory: async_sessionmaker[AsyncSession], count: int) -> None:
    """Until `count` sessions are waiting on a request's lock."""
    keys = [f"box-provision:{OLDER}", f"box-provision:{NEWER}"]
    for _ in range(200):
        async with factory() as session:
            waiting = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND NOT granted AND ((classid::bigint << 32) | objid::bigint) "
                    "IN (SELECT hashtextextended(k, 0) FROM unnest(CAST(:keys AS text[])) k)"
                ),
                {"keys": keys},
            )
        if waiting == count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"never saw {count} waiting")


async def test_a_claim_and_the_bind_timeouts_at_once_dont_deadlock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The claim walks requests oldest first and the sweep walks them by id.
    With the older request's lock held elsewhere, both queue behind it; once
    it's let go, each must find the other's locks in the same order."""
    now = datetime.now(UTC)
    with no_tenant():
        await _two_finished_binds(session_factory, now)

        async def claim() -> None:
            async with session_factory() as session:
                await claim_provision(session, now, capabilities=frozenset({"bind"}))
                await session.commit()

        async def timeouts() -> None:
            async with session_factory() as session:
                await expire_binds(session, now)
                await session.commit()

        async with session_factory() as gate:
            await _advisory_lock(gate, f"box-provision:{OLDER}")
            claiming = asyncio.create_task(claim())
            await _waiters(session_factory, 1)
            sweeping = asyncio.create_task(timeouts())
            await _waiters(session_factory, 2)
            await gate.commit()
        await asyncio.wait_for(asyncio.gather(claiming, sweeping), timeout=10)


class _Deadlock(Exception):
    sqlstate = "40P01"


class _Session:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _claims_failing(monkeypatch: pytest.MonkeyPatch, times: int) -> list[int]:
    calls: list[int] = []

    async def claim(*_args: Any, **_kwargs: Any) -> None:
        calls.append(1)
        if len(calls) <= times:
            raise DBAPIError("SELECT 1", None, _Deadlock())

    monkeypatch.setattr(hosted_provisioner, "claim_provision", claim)
    return calls


async def _claim_once(session: _Session) -> object:
    return await hosted_provisioner._claim_once(
        session,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        frozenset(),
        None,
    )


async def test_a_claim_that_loses_a_deadlock_is_tried_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _claims_failing(monkeypatch, times=1)
    session = _Session()
    assert await _claim_once(session) is None
    assert (len(calls), session.rollbacks, session.commits) == (2, 1, 1)


async def test_a_claim_that_loses_two_deadlocks_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _claims_failing(monkeypatch, times=2)
    with pytest.raises(DBAPIError):
        await _claim_once(_Session())
    assert len(calls) == 2
