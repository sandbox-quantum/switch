"""The official Signal app's upkeep, against Postgres under row-level
security and a signal-cli daemon faked over HTTP.

The health check tells the operator first and the workspace second, and
never ends an install. The sweep deletes only accounts a link of Switch's
made that nothing uses: never one any workspace installed, never one a link
is busy with or ended recently, never on a partial answer from the daemon or
the database, and never many at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    RELINK_NEEDED_SINCE,
)
from switch_core.bridges.collaboration.signal.upkeep import (
    MAX_DELETIONS_PER_PASS,
    own_signal_upkeep,
)
from switch_core.db.session_scope import tenant_session
from switch_core.observability.catalogue import (
    SIGNAL_ACCOUNTS_DELETED,
    SIGNAL_ACCOUNTS_MISSING,
    SIGNAL_DAEMON_REACHABLE,
)
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from tests.conftest import RLSHarness

from .signal_fakes import FakeSignalCli
from .signal_world import ACI_A, ACI_B, ACI_C, ACI_D, NUMBER_A, World, make_world


@pytest.fixture
def fake() -> FakeSignalCli:
    return FakeSignalCli()


@pytest.fixture
async def world(rls_harness: RLSHarness, fake: FakeSignalCli) -> World:
    return await make_world(rls_harness, fake)


@pytest.fixture
def registry() -> Iterator[MetricsRegistry]:
    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


def deleted(fake: FakeSignalCli) -> list[str]:
    return [params["account"] for params in fake.sent("deleteLocalAccountData")]


def deletions(registry: MetricsRegistry) -> dict[str, float]:
    payloads = {p.name: p for p in registry.collect()}
    payload = payloads.get(SIGNAL_ACCOUNTS_DELETED.name)
    if payload is None:
        return {}
    return {point.attributes["reason"]: point.value for point in payload.numbers}


class TestHealth:
    async def test_a_missing_account_is_the_operators_first_and_the_workspaces_next(
        self, world: World
    ) -> None:
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)

        first = await world.upkeep.run_once()
        assert first.missing == [ACI_A]
        assert first.relink_needed == []
        row = await world.install_row(world.tenant_a, install_id)
        assert row.platform_data.get(ACCOUNT_MISSING_SINCE)
        assert row.platform_data.get(RELINK_NEEDED_SINCE) is None
        assert not await world.installer.relink_needed(world.tenant_a, ACI_A)

        second = await world.upkeep.run_once()
        assert second.relink_needed == [ACI_A]
        row = await world.install_row(world.tenant_a, install_id)
        assert row.platform_data.get(RELINK_NEEDED_SINCE)
        assert row.status == "active", "the install stays, to be linked again"
        assert await world.installer.relink_needed(world.tenant_a, ACI_A)

        world.fake.add_account(ACI_A, NUMBER_A)
        third = await world.upkeep.run_once()
        assert third.recovered == [ACI_A]
        row = await world.install_row(world.tenant_a, install_id)
        assert row.platform_data.get(ACCOUNT_MISSING_SINCE) is None
        assert row.platform_data.get(RELINK_NEEDED_SINCE) is None
        assert not await world.installer.relink_needed(world.tenant_a, ACI_A)

    async def test_an_account_on_the_daemon_is_left_as_it_is(
        self, world: World
    ) -> None:
        world.fake.add_account(ACI_A, NUMBER_A)
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        done = await world.upkeep.run_once()
        assert (done.missing, done.recovered) == ([], [])
        row = await world.install_row(world.tenant_a, install_id)
        assert dict(row.platform_data) == {}

    async def test_an_unreachable_daemon_is_the_operators_alone(
        self, world: World
    ) -> None:
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        world.fake.unreachable = True
        for _ in range(2):
            done = await world.upkeep.run_once()
            assert not done.reachable
        row = await world.install_row(world.tenant_a, install_id)
        assert dict(row.platform_data) == {}

    async def test_the_gauges_follow_the_last_pass(self, world: World) -> None:
        world.upkeep._running = True
        assert list(world.upkeep.readings()) == []
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.upkeep.run_once()
        readings = {r.spec.name: r.value for r in world.upkeep.readings()}
        assert readings == {
            SIGNAL_DAEMON_REACHABLE.name: 1.0,
            SIGNAL_ACCOUNTS_MISSING.name: 1.0,
        }
        world.fake.unreachable = True
        await world.upkeep.run_once()
        readings = {r.spec.name: r.value for r in world.upkeep.readings()}
        assert readings == {SIGNAL_DAEMON_REACHABLE.name: 0.0}


class TestAbandonedLinks:
    async def test_a_link_whose_process_stopped_is_ended(self, world: World) -> None:
        flow_id = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, own_daemon=None
        )
        # The process waiting on it died: its task is gone and nothing beats.
        for task in list(world.links._tasks):
            task.cancel()
        await asyncio.gather(*world.links._tasks, return_exceptions=True)
        await world.date_flow(flow_id.id, timedelta(minutes=5))

        done = await world.upkeep.run_once()

        assert done.expired_links == [flow_id.id]
        assert (await world.flow(world.tenant_a, flow_id.id)).status == "expired"

    async def test_a_link_still_beating_is_left_waiting(self, world: World) -> None:
        world.fake.link_gate = asyncio.Event()
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, own_daemon=None
        )
        done = await world.upkeep.run_once()
        assert done.expired_links == []
        assert (await world.flow(world.tenant_a, started.id)).status == (
            "waiting_for_scan"
        )
        world.fake.link_gate.set()
        await world.settle()

    async def test_a_lapsed_lease_is_removed(self, world: World) -> None:
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="gone",
                holder="dead-process",
                ttl=timedelta(seconds=-1),
            )
            await session.commit()
        done = await world.upkeep.run_once()
        assert done.lapsed_leases == ["server"]
        assert (await world.lease()) is None


class TestDeletingAbandonedAccounts:
    async def test_an_account_a_link_made_and_nothing_uses_is_deleted(
        self, world: World, registry: MetricsRegistry
    ) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)

        done = await world.upkeep.run_once()

        assert done.deleted_abandoned == [ACI_A]
        assert ACI_A not in world.fake.accounts
        assert deletions(registry) == {"abandoned_link": 1}

    async def test_never_an_account_any_workspace_installed(self, world: World) -> None:
        """Every workspace is read: the link was workspace A's, the install
        is workspace B's."""
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.install(world.tenant_b, ACI_A, user_id=world.admin_b)

        done = await world.upkeep.run_once()

        assert done.deleted_abandoned == []
        assert deleted(world.fake) == []

    async def test_never_while_a_link_for_it_ended_recently(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.ended_flow(
            world.tenant_b, ACI_A, user_id=world.admin_b, ago=timedelta(minutes=10)
        )

        await world.upkeep.run_once()

        assert deleted(world.fake) == []

    async def test_never_while_a_link_for_it_is_in_progress(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        waiting = await world.ended_flow(
            world.tenant_b, ACI_A, user_id=world.admin_b, status="waiting_for_scan"
        )
        await world.keep_waiting(waiting)

        await world.upkeep.run_once()

        assert deleted(world.fake) == []
        assert (await world.flow(world.tenant_b, waiting)).status == "waiting_for_scan"

    async def test_never_while_a_link_holds_the_daemon(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="busy",
                holder="process-2",
                ttl=timedelta(seconds=60),
            )
            await session.commit()

        await world.upkeep.run_once()

        assert deleted(world.fake) == []

    async def test_never_an_account_no_link_made(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.upkeep.run_once()
        assert deleted(world.fake) == []

    async def test_never_an_account_only_an_own_link_made(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a, mode="own")
        await world.upkeep.run_once()
        assert deleted(world.fake) == []

    async def test_never_on_a_listing_with_an_entry_it_cannot_read(
        self, world: World
    ) -> None:
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        world.fake.answer(
            "listAccounts",
            result=[{"number": None, "aci": ACI_A}, {"number": "+15550100009"}],
        )
        await world.upkeep.run_once()
        assert deleted(world.fake) == []

    async def test_never_more_than_a_few_in_one_pass(self, world: World) -> None:
        many = [ACI_A, ACI_B, ACI_C, ACI_D]
        assert len(many) > MAX_DELETIONS_PER_PASS
        for aci in many:
            world.fake.add_account(aci, None)
            await world.ended_flow(world.tenant_a, aci, user_id=world.admin_a)

        done = await world.upkeep.run_once()

        assert sorted(done.refused) == sorted(many)
        assert deleted(world.fake) == []

    async def test_a_link_that_failed_to_delete_its_account_is_finished_later(
        self, world: World
    ) -> None:
        """The cross-workspace refusal keeps the account for its holder; once
        that install ends and the grace passes, nothing holds it."""
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        install_id = await world.install(world.tenant_b, ACI_A, user_id=world.admin_b)
        await world.upkeep.run_once()
        assert deleted(world.fake) == []

        async with tenant_session(world.factory, world.tenant_b) as session:
            await world.installs.end(
                session, install_id=install_id, status="disconnected"
            )
            await session.commit()
        await world.upkeep.run_once()
        assert deleted(world.fake) == [ACI_A]


class TestDeletingUnconfirmedAccounts:
    async def test_an_account_never_confirmed_within_a_day_is_deleted(
        self, world: World, registry: MetricsRegistry
    ) -> None:
        world.fake.add_account(ACI_A, None)
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=False,
        )

        done = await world.upkeep.run_once()

        assert done.deleted_unconfirmed == [ACI_A]
        assert ACI_A not in world.fake.accounts
        assert deletions(registry) == {"unconfirmed": 1}

    @pytest.mark.parametrize(
        ("age", "confirmed"),
        [(timedelta(hours=25), True), (timedelta(hours=2), False)],
        ids=["confirmed", "still-in-time"],
    )
    async def test_a_confirmed_or_recent_account_is_kept(
        self, world: World, age: timedelta, confirmed: bool
    ) -> None:
        world.fake.add_account(ACI_A, None)
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - age,
            confirmed=confirmed,
        )
        await world.upkeep.run_once()
        assert deleted(world.fake) == []


class TestOwnership:
    async def test_the_upkeep_runs_only_while_this_process_holds_it(
        self, world: World
    ) -> None:
        started: dict[str, object] = {}

        class _Ownership:
            def kind(self, name: str, *, start: object, stop: object) -> object:
                started["start"], started["stop"] = start, stop

                class _Kind:
                    def want(self, key: str) -> None:
                        started["key"] = key

                return _Kind()

        own_signal_upkeep(_Ownership(), world.upkeep)  # type: ignore[arg-type]
        assert started["key"] == "server"
        await started["start"]("server", None)  # type: ignore[operator]
        await asyncio.sleep(0.05)
        assert world.upkeep._running
        await started["stop"]("server")  # type: ignore[operator]
        assert not world.upkeep._running
        assert list(world.upkeep.readings()) == []
