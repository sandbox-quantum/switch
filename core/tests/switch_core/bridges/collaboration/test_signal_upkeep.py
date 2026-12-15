"""The official Signal app's upkeep, against Postgres under row-level
security and a signal-cli daemon faked over HTTP.

The health check tells the operator first and the workspace second, and
never ends an install. The sweep deletes only accounts a link of Switch's
made that nothing uses: never one any workspace installed, never one a link
is busy with or ended recently, never while a link holds the daemon or may
start beside it, never on a partial answer from the daemon or the database,
and never many at once. An account a phone made after Switch stopped
waiting is traced to the one link it can have come from. An unconfirmed
account is deleted only for the connection its install belongs to.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from switch_core.bridges.collaboration.device_links import LinkBusy
from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    RELINK_NEEDED_SINCE,
)
from switch_core.bridges.collaboration.signal.upkeep import (
    MAX_DELETIONS_PER_PASS,
    UNBRIDGED_ERROR,
    own_signal_upkeep,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_link_lease_store import UPKEEP_HOLDER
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
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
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
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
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

        done = await world.upkeep.run_once()

        assert done.daemon_busy
        assert deleted(world.fake) == []

    async def test_no_link_starts_while_the_pass_deletes(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pass holds the daemon's lease from deciding until its last
        deletion, so a link cannot start, and make an account, meanwhile."""
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        seen: list[object] = []
        delete = world.upkeep._daemon.delete_local_account_data

        async def deleting(account: str) -> None:
            lease = await world.lease()
            seen.append(None if lease is None else lease.holder)
            with pytest.raises(LinkBusy, match="tidying up"):
                await world.links.start(
                    tenant_id=world.tenant_b, user_id=world.admin_b, target=None
                )
            await delete(account)

        monkeypatch.setattr(world.upkeep._daemon, "delete_local_account_data", deleting)

        done = await world.upkeep.run_once()

        assert done.deleted_abandoned == [ACI_A]
        assert seen == [UPKEEP_HOLDER]
        assert (await world.lease()) is None, "let go once the pass is done"
        assert world.fake.sent("startLink") == []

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
        bridge_id = await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=False,
        )
        await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge_id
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
        bridge_id = await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - age,
            confirmed=confirmed,
        )
        await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge_id
        )
        await world.upkeep.run_once()
        assert deleted(world.fake) == []

    async def test_never_an_account_another_workspace_installed(
        self, world: World
    ) -> None:
        """Workspace A's connection never confirmed the account and is left
        over; workspace B has since installed it, confirmed, on its own
        connection. A's overdue code is not a reason to take B's account."""
        world.fake.add_account(ACI_A, None)
        await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=False,
        )
        theirs = await world.shared_bridge(
            world.tenant_b,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=True,
        )
        await world.install(
            world.tenant_b, ACI_A, user_id=world.admin_b, bridge_id=theirs
        )

        done = await world.upkeep.run_once()

        assert done.deleted_unconfirmed == []
        assert deleted(world.fake) == []

    async def test_never_for_a_connection_its_install_does_not_point_at(
        self, world: World
    ) -> None:
        world.fake.add_account(ACI_A, None)
        await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=False,
        )
        current = await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=2),
            confirmed=True,
        )
        await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=current
        )

        await world.upkeep.run_once()

        assert deleted(world.fake) == []

    async def test_never_an_account_no_install_holds(self, world: World) -> None:
        world.fake.add_account(ACI_A, None)
        await world.shared_bridge(
            world.tenant_a,
            ACI_A,
            issued_at=datetime.now(UTC) - timedelta(hours=25),
            confirmed=False,
        )
        await world.upkeep.run_once()
        assert deleted(world.fake) == []


class TestLinksThatNamedNoConnection:
    """A crash between the phone finishing an official link and its
    connection being recorded on it leaves the link linked with none."""

    async def _unbridged(self, world: World, aci: str, ago: timedelta) -> str:
        world.fake.add_account(aci, None)
        return await world.ended_flow(
            world.tenant_a, aci, user_id=world.admin_a, status="linked", ago=ago
        )

    async def test_it_is_given_the_connection_its_install_has(
        self, world: World
    ) -> None:
        flow_id = await self._unbridged(world, ACI_A, timedelta(minutes=10))
        bridge_id = await world.shared_bridge(
            world.tenant_a, ACI_A, issued_at=datetime.now(UTC), confirmed=False
        )
        await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge_id
        )

        done = await world.upkeep.run_once()

        assert done.bridged_links == [flow_id]
        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.status, flow.bridge_id) == ("linked", bridge_id)

    async def test_it_fails_where_no_connection_was_made(self, world: World) -> None:
        flow_id = await self._unbridged(world, ACI_A, timedelta(minutes=10))

        done = await world.upkeep.run_once()

        assert done.failed_links == [flow_id]
        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.status, flow.error) == ("failed", UNBRIDGED_ERROR)
        # Its account is the abandoned-link rule's, once the grace passes.
        assert ACI_A in world.fake.accounts
        await world.date_flow(flow_id, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_one_still_being_made_is_left_alone(self, world: World) -> None:
        flow_id = await self._unbridged(world, ACI_A, timedelta(minutes=2))

        done = await world.upkeep.run_once()

        assert (done.bridged_links, done.failed_links) == ([], [])
        assert (await world.flow(world.tenant_a, flow_id)).status == "linked"


class TestAccountsALinkLeftBehind:
    """A phone finishing a link after Switch stopped waiting on it (the
    process stopped; signal-cli kept the code) leaves an account no link
    recorded. It is traced to the one link that can have made it."""

    async def test_it_is_recorded_on_that_link_and_deleted_after_the_grace(
        self, world: World
    ) -> None:
        await world.upkeep.run_once()
        flow_id = await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=60),
        )
        world.fake.add_account(ACI_A, NUMBER_A)

        done = await world.upkeep.run_once()

        assert done.attributed == [ACI_A]
        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.account_aci, flow.account_number) == (ACI_A, NUMBER_A)
        assert deleted(world.fake) == [], "not before the grace"

        await world.date_flow(flow_id, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_not_when_two_links_could_have_made_it(self, world: World) -> None:
        await world.upkeep.run_once()
        for tenant_id, admin in (
            (world.tenant_a, world.admin_a),
            (world.tenant_b, world.admin_b),
        ):
            await world.ended_flow(
                tenant_id,
                None,
                user_id=admin,
                status="expired",
                ago=timedelta(seconds=60),
            )
        world.fake.add_account(ACI_A, None)

        done = await world.upkeep.run_once()

        assert done.attributed == []
        flows = [
            *await world.flows_of(world.tenant_a),
            *await world.flows_of(world.tenant_b),
        ]
        assert [flow.account_aci for flow in flows] == [None, None]

    async def test_not_one_already_there_when_this_process_first_looked(
        self, world: World
    ) -> None:
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=60),
        )
        assert (await world.upkeep.run_once()).attributed == []
        assert (await world.upkeep.run_once()).attributed == []

    async def test_not_one_that_showed_up_long_after_the_link(
        self, world: World
    ) -> None:
        await world.upkeep.run_once()
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(minutes=10),
        )
        world.fake.add_account(ACI_A, None)

        assert (await world.upkeep.run_once()).attributed == []

    async def test_not_from_a_link_to_an_own_daemon(self, world: World) -> None:
        await world.upkeep.run_once()
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            mode="own",
            status="expired",
            ago=timedelta(seconds=60),
        )
        world.fake.add_account(ACI_A, None)

        assert (await world.upkeep.run_once()).attributed == []


class TestPruning:
    async def test_ended_links_go_after_a_few_days_unless_their_account_is_still_there(
        self, world: World
    ) -> None:
        old = timedelta(days=4)
        world.fake.add_account(ACI_A, None)
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        on_daemon = await world.ended_flow(
            world.tenant_a, ACI_A, user_id=world.admin_a, ago=old
        )
        gone = await world.ended_flow(
            world.tenant_a, ACI_B, user_id=world.admin_a, ago=old
        )
        no_account = await world.ended_flow(
            world.tenant_b, None, user_id=world.admin_b, ago=old
        )
        recent = await world.ended_flow(
            world.tenant_b, None, user_id=world.admin_b, ago=timedelta(days=1)
        )

        done = await world.upkeep.run_once()

        assert done.pruned_links == 2
        assert [f.id for f in await world.flows_of(world.tenant_a)] == [on_daemon]
        assert [f.id for f in await world.flows_of(world.tenant_b)] == [recent]
        assert gone and no_account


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
