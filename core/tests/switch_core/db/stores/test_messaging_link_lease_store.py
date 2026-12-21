"""Link leases: one link at a time per daemon, taken without waiting, renewed
and let go only by their holder, and free to take once lapsed."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import MessagingLinkLease
from switch_core.db.stores.messaging_link_lease_store import (
    SERVER_DAEMON,
    MessagingLinkLeaseStore,
)
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant

_TTL = timedelta(minutes=3)


def _daemon() -> str:
    return f"https://daemon-{uuid.uuid4().hex[:8]}.example.test"


async def _take(harness: RLSHarness, daemon: str, flow_id: str, holder: str) -> bool:
    store = MessagingLinkLeaseStore()
    async with harness.restricted() as session:
        taken = await store.try_acquire(
            session,
            daemon=daemon,
            flow_id=flow_id,
            holder=holder,
            tenant_id=None,
            ttl=_TTL,
        )
        await session.commit()
        return taken


async def test_a_free_daemon_is_taken_and_then_held(rls_harness: RLSHarness) -> None:
    daemon = _daemon()

    assert await _take(rls_harness, daemon, "flow-1", "process-a") is True
    assert await _take(rls_harness, daemon, "flow-2", "process-b") is False

    async with rls_harness.restricted() as session:
        lease = await MessagingLinkLeaseStore().get(session, daemon)
        held = await MessagingLinkLeaseStore().held_for(session, daemon)
    assert lease is not None
    assert (lease.flow_id, lease.holder) == ("flow-1", "process-a")
    assert held is not None and timedelta(0) < held <= _TTL


async def test_daemons_are_leased_apart(rls_harness: RLSHarness) -> None:
    assert await _take(rls_harness, SERVER_DAEMON + uuid.uuid4().hex, "f1", "a")
    assert await _take(rls_harness, _daemon(), "f2", "a")


async def test_a_lapsed_lease_is_taken_over(rls_harness: RLSHarness) -> None:
    daemon = _daemon()
    await _take(rls_harness, daemon, "flow-1", "process-a")
    async with rls_harness.owner() as session:
        await session.execute(
            update(MessagingLinkLease)
            .where(MessagingLinkLease.daemon == daemon)
            .values(expires_at=text("now() - interval '1 second'"))
        )
        await session.commit()

    store = MessagingLinkLeaseStore()
    async with rls_harness.restricted() as session:
        assert await store.held_for(session, daemon) is None
    assert await _take(rls_harness, daemon, "flow-2", "process-b") is True

    async with rls_harness.restricted() as session:
        lease = await store.get(session, daemon)
        assert lease is not None
        assert (lease.flow_id, lease.holder) == ("flow-2", "process-b")
        # The old holder can neither renew nor let go of it any more.
        assert not await store.renew(
            session, daemon=daemon, flow_id="flow-1", holder="process-a", ttl=_TTL
        )
        assert not await store.release(
            session, daemon=daemon, flow_id="flow-1", holder="process-a"
        )


async def test_the_holder_renews_and_lets_go(rls_harness: RLSHarness) -> None:
    daemon = _daemon()
    store = MessagingLinkLeaseStore()
    await _take(rls_harness, daemon, "flow-1", "process-a")

    async with rls_harness.restricted() as session:
        assert await store.renew(
            session, daemon=daemon, flow_id="flow-1", holder="process-a", ttl=_TTL
        )
        assert await store.release(
            session, daemon=daemon, flow_id="flow-1", holder="process-a"
        )
        await session.commit()

    assert await _take(rls_harness, daemon, "flow-2", "process-b") is True


async def test_a_renewal_never_shortens_a_longer_hold(rls_harness: RLSHarness) -> None:
    """A link holds the daemon until signal-cli gives up on its code; its
    heartbeat's shorter renewals must not cut that short."""
    daemon = _daemon()
    store = MessagingLinkLeaseStore()
    await _take(rls_harness, daemon, "flow-1", "process-a")

    async with rls_harness.restricted() as session:
        assert await store.renew(
            session,
            daemon=daemon,
            flow_id="flow-1",
            holder="process-a",
            ttl=timedelta(minutes=10),
        )
        assert await store.renew(
            session,
            daemon=daemon,
            flow_id="flow-1",
            holder="process-a",
            ttl=timedelta(seconds=30),
        )
        held = await store.held_for(session, daemon)
        await session.commit()

    assert held is not None and held > timedelta(minutes=9)


async def test_taking_does_not_wait_on_a_taker_not_yet_committed(
    rls_harness: RLSHarness,
) -> None:
    """A link holds its transaction open while the daemon makes its code; a
    second link asking meanwhile is turned away at once rather than kept
    waiting on it."""
    daemon = _daemon()
    store = MessagingLinkLeaseStore()
    first: AsyncSession = rls_harness.restricted()
    try:
        assert await store.try_acquire(
            first,
            daemon=daemon,
            flow_id="flow-1",
            holder="process-a",
            tenant_id=None,
            ttl=_TTL,
        )
        second_took = await asyncio.wait_for(
            _take(rls_harness, daemon, "flow-2", "process-b"), timeout=5
        )
        assert second_took is False
        await first.commit()
    finally:
        await first.close()

    assert await _take(rls_harness, daemon, "flow-3", "process-c") is False


async def test_racing_takers_get_one_lease(rls_harness: RLSHarness) -> None:
    daemon = _daemon()

    outcomes = await asyncio.gather(
        *(_take(rls_harness, daemon, f"flow-{n}", f"process-{n}") for n in range(5))
    )

    assert outcomes.count(True) == 1


async def test_a_rolled_back_take_leaves_the_daemon_free(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    store = MessagingLinkLeaseStore()
    async with rls_harness.restricted() as session:
        assert await store.try_acquire(
            session,
            daemon=daemon,
            flow_id="flow-1",
            holder="process-a",
            tenant_id=None,
            ttl=_TTL,
        )
        await session.rollback()

    assert await _take(rls_harness, daemon, "flow-2", "process-b") is True
