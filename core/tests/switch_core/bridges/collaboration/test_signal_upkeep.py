"""The official Signal app's upkeep, against Postgres under row-level
security and a signal-cli daemon faked over HTTP.

The health check tells the operator first and the workspace second, and
never ends an install, nor counts an account the upkeep deleted on purpose.
The sweep deletes only accounts a link of Switch's made that nothing uses,
even once that link's workspace is gone: never one any workspace installed,
never one a link is busy with or ended recently, never while a link holds
the daemon or may start beside it (and links wait for it, not it for them),
never on a partial answer from the daemon or the database, and only a few in
a pass, the longest due first. An account a phone made after Switch stopped
waiting is traced to the one link it can have come from, whichever process
runs the upkeep, and never by guessing between links. An unconfirmed account
is deleted only for the connection its install belongs to, and only while it
is still unconfirmed.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from switch_core.accounts.workspace_deletion import delete_workspace
from switch_core.bridges.collaboration.device_links import LinkBusy
from switch_core.bridges.collaboration.signal import upkeep as upkeep_module
from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    RELINK_NEEDED_SINCE,
    UNCONFIRMED_DELETED_AT,
)
from switch_core.bridges.collaboration.signal.upkeep import (
    ASK_AGAIN_AFTER,
    KEPT_MISSING,
    MAX_DELETIONS_PER_PASS,
    UNBRIDGED_ERROR,
    SignalUpkeep,
    own_signal_upkeep,
)
from switch_core.db.models import (
    CollaborationBridge,
    MessagingDaemonAccount,
    MessagingDaemonUpkeep,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_install_store import INSTALL_DISCONNECTED
from switch_core.db.stores.messaging_link_lease_store import UPKEEP_HOLDER
from switch_core.observability.catalogue import (
    SIGNAL_ACCOUNTS_DELETED,
    SIGNAL_ACCOUNTS_MISSING,
    SIGNAL_DAEMON_REACHABLE,
)
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from tests.conftest import RLSHarness

from .signal_fakes import FakeAccount, FakeSignalCli
from .signal_world import (
    ACI_A,
    ACI_B,
    ACI_C,
    ACI_D,
    NUMBER_A,
    NUMBER_B,
    World,
    make_world,
)

_SIGNAL_DOCS = (
    Path(__file__).resolve().parents[5] / "docs/messaging-platforms/signal.md"
)


@pytest.fixture(autouse=True)
def _quick_sweep_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upkeep_module, "SWEEP_WAIT", timedelta(seconds=0.3))
    monkeypatch.setattr(upkeep_module, "SWEEP_POLL_SECONDS", 0.05)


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


def another_process(world: World) -> SignalUpkeep:
    """The upkeep on another process: the same database and daemon, and
    nothing of this one's memory."""
    return SignalUpkeep(
        daemon=world.installer.daemon,
        session_factory=world.factory,
        installs=world.installs,
        flows=world.flows,
        leases=world.leases,
        accounts=world.daemon_accounts,
    )


async def linked_by_switch(world: World) -> dict[str, datetime]:
    async with world.factory() as session:
        return await world.daemon_accounts.linked(session, daemon="server")


async def date_record(world: World, aci: str, ago: timedelta) -> None:
    """Move when the daemon's accounts were recorded and listed back."""
    async with world.harness.owner() as session:
        await session.execute(
            update(MessagingDaemonAccount)
            .where(MessagingDaemonAccount.aci == aci)
            .values(
                linked_at=MessagingDaemonAccount.linked_at - ago,
                listed_since=MessagingDaemonAccount.listed_since - ago,
                appeared_after=MessagingDaemonAccount.appeared_after - ago,
            )
        )
        await session.commit()


async def date_missing(world: World, aci: str, ago: timedelta) -> None:
    """Move when listings started leaving the account out back."""
    async with world.harness.owner() as session:
        await session.execute(
            update(MessagingDaemonAccount)
            .where(MessagingDaemonAccount.aci == aci)
            .values(missing_since=MessagingDaemonAccount.missing_since - ago)
        )
        await session.commit()


async def date_marked(world: World, aci: str, ago: timedelta) -> None:
    """Move when Switch last asked the daemon to delete the account back."""
    async with world.harness.owner() as session:
        await session.execute(
            update(MessagingDaemonAccount)
            .where(MessagingDaemonAccount.aci == aci)
            .values(
                delete_on_sight_since=MessagingDaemonAccount.delete_on_sight_since - ago
            )
        )
        await session.commit()


def runbook_sections(warning: str) -> list[str]:
    """The Signal docs' sections a warning names, in order; each one there."""
    sections = re.findall(r"'([A-Z][^']+)'", warning)
    docs = _SIGNAL_DOCS.read_text()
    for section in sections:
        assert f"\n### {section}\n" in docs, section
    return sections


async def daemon_row(world: World, aci: str) -> MessagingDaemonAccount | None:
    async with world.factory() as session:
        return await session.get(MessagingDaemonAccount, ("server", aci))


async def date_last_listing(world: World, ago: timedelta) -> None:
    async with world.harness.owner() as session:
        await session.execute(
            update(MessagingDaemonUpkeep).values(
                listed_at=MessagingDaemonUpkeep.listed_at - ago
            )
        )
        await session.commit()


async def overdue_connection(
    world: World, tenant_id: str, user_id: str, aci: str
) -> str:
    """An official connection whose phone never confirmed `aci`, a day and an
    hour on, and its install; the account on the daemon. Its install's id."""
    world.fake.add_account(aci, None)
    bridge_id = await world.shared_bridge(
        tenant_id,
        aci,
        issued_at=datetime.now(UTC) - timedelta(hours=25),
        confirmed=False,
    )
    return await world.install(tenant_id, aci, user_id=user_id, bridge_id=bridge_id)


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

    async def test_the_operator_is_told_how_to_find_it_in_the_daemons_log(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The daemon's log masks numbers and ids, so the ACI can't be
        searched for there: the error says so and names the runbook step
        that matches the two. That comes before any restart, which takes
        Signal down for every workspace and helps only an account that
        failed to load."""
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        caplog.set_level(logging.ERROR, logger=upkeep_module.__name__)

        await world.upkeep.run_once()

        [error] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.ERROR and ACI_A in record.getMessage()
        ]
        assert "--scrub-log" in error
        step = re.search(r"'(An account missing from the daemon)'", error)
        assert step, error
        assert f"\n### {step[1]}\n" in _SIGNAL_DOCS.read_text()
        assert error.index(step[0]) < error.index("restart"), error
        assert "restart the daemon only if" in error, error

    async def test_an_account_no_workspace_installed_is_the_operators_when_it_goes(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No install misses it, so nothing else tells of it, and once the
        daemon has left it out for `KEPT_MISSING` Switch forgets that a link
        of its made it. Named by its ACI alone, once, with the runbook step
        that finds it in the daemon's log and the time left to restart."""
        world.fake.add_account(ACI_A, NUMBER_A)
        world.fake.add_account(ACI_B, NUMBER_B)
        async with world.factory() as session:
            await world.daemon_accounts.record_linked(
                session, daemon="server", aci=ACI_A
            )
            await session.commit()
        await world.install(world.tenant_b, ACI_B, user_id=world.admin_b)
        assert (await world.upkeep.run_once()).left_out == []
        caplog.set_level(logging.WARNING, logger=upkeep_module.__name__)

        world.fake.accounts.clear()
        done = await world.upkeep.run_once()

        assert done.left_out == [ACI_A], "the installed one is the health check's"
        assert done.missing == [ACI_B]
        [warning] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and ACI_A in record.getMessage()
        ]
        assert ACI_B not in warning
        assert NUMBER_A not in warning
        assert str(KEPT_MISSING) in warning
        step = re.search(r"'(An account missing from the daemon)'", warning)
        assert step, warning
        assert f"\n### {step[1]}\n" in _SIGNAL_DOCS.read_text()
        assert ACI_A in await linked_by_switch(world)

        assert (await world.upkeep.run_once()).left_out == [], "only once"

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

    async def test_an_account_deleted_as_unconfirmed_is_not_missing(
        self, world: World
    ) -> None:
        """The upkeep deleted it on purpose: no error telling the operator
        to restart the daemon every workspace shares, no link again, and
        the gauge stays at nought on every pass after."""
        install_id = await overdue_connection(
            world, world.tenant_a, world.admin_a, ACI_A
        )
        world.upkeep._running = True

        assert (await world.upkeep.run_once()).deleted_unconfirmed == [ACI_A]
        for _ in range(2):
            done = await world.upkeep.run_once()
            assert (done.missing, done.relink_needed) == ([], [])
            readings = {r.spec.name: r.value for r in world.upkeep.readings()}
            assert readings[SIGNAL_ACCOUNTS_MISSING.name] == 0.0

        row = await world.install_row(world.tenant_a, install_id)
        assert row.platform_data.get(UNCONFIRMED_DELETED_AT)
        assert row.platform_data.get(ACCOUNT_MISSING_SINCE) is None
        assert not await world.installer.relink_needed(world.tenant_a, ACI_A)

    async def test_each_workspace_counts_only_its_own_installs(
        self, world: World
    ) -> None:
        """On a connection row-level security does not narrow (the owner's),
        each workspace read in turn hands back every workspace's installs:
        each is still counted once, under its own workspace."""
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.install(world.tenant_b, ACI_B, user_id=world.admin_b)
        upkeep = SignalUpkeep(
            daemon=world.installer.daemon,
            session_factory=world.harness.owner,
            installs=world.installs,
            flows=world.flows,
            leases=world.leases,
            accounts=world.daemon_accounts,
        )

        installs, complete = await upkeep._active_installs()

        assert complete
        assert sorted((install.tenant_id, install.aci) for install in installs) == (
            sorted([(world.tenant_a, ACI_A), (world.tenant_b, ACI_B)])
        )


class TestAccountsSwitchDeleted:
    """An account Switch deleted from the daemon, that no workspace holds
    after: the daemon leaving it out is what Switch asked for, so nobody is
    told to look into it. What is known of it is kept as long as of any
    account the daemon leaves out, from the deletion on."""

    async def _linked(self, world: World, aci: str) -> None:
        world.fake.add_account(aci, NUMBER_A)
        async with world.factory() as session:
            await world.daemon_accounts.record_linked(session, daemon="server", aci=aci)
            await session.commit()

    async def test_on_disconnect(self, world: World) -> None:
        await self._linked(world, ACI_A)
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.upkeep.run_once()

        await world.installer.release(external_workspace_id=ACI_A)
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.end(
                session, install_id=install_id, status=INSTALL_DISCONNECTED
            )
            await session.commit()

        assert deleted(world.fake) == [ACI_A]
        assert (await world.upkeep.run_once()).left_out == []
        assert ACI_A in await linked_by_switch(world)

    async def test_once_a_link_it_stopped_waiting_on_made_it(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.fake.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=started.id)
        world.fake.link_gate.set()
        await world.settle()

        assert deleted(world.fake) == [ACI_A]
        assert (await world.upkeep.run_once()).left_out == []
        assert ACI_A in await linked_by_switch(world)

    async def test_by_the_sweep(self, world: World) -> None:
        await self._linked(world, ACI_A)
        await date_record(world, ACI_A, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

        assert (await world.upkeep.run_once()).left_out == []
        assert ACI_A in await linked_by_switch(world)

    async def test_and_forgotten_once_it_has_been_gone_a_while(
        self, world: World
    ) -> None:
        """Deleted as asked, nothing is kept of it past `KEPT_MISSING`."""
        await self._linked(world, ACI_A)
        await world.installer.release(external_workspace_id=ACI_A)
        await world.upkeep.run_once()
        assert ACI_A in await linked_by_switch(world)

        await date_missing(world, ACI_A, KEPT_MISSING)
        await world.upkeep.run_once()

        assert await daemon_row(world, ACI_A) is None


#: What signal-cli 0.14.11 answers `deleteLocalAccountData` for an account
#: whose files it could not load.
_COULD_NOT_LOAD = (-32602, "Failed to load the given account", None)


class TestAccountsTheDaemonCouldNotDelete:
    """Switch ended an account the daemon held unloaded and could not load
    to delete, so its files may still be on the volume: never forgotten,
    however long the daemon leaves it out, and deleted once the daemon lists
    it again, or once asking again while it does not deletes it."""

    async def _disconnected_unloaded(self, world: World) -> FakeAccount:
        """Workspace A's account, which the daemon stopped listing, then
        could not load when its install was disconnected; the account's
        files, for the daemon to load again."""
        world.fake.add_account(ACI_A, NUMBER_A)
        async with world.factory() as session:
            await world.daemon_accounts.record_linked(
                session, daemon="server", aci=ACI_A
            )
            await session.commit()
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        await world.upkeep.run_once()
        unloaded = world.fake.accounts.pop(ACI_A)
        assert (await world.upkeep.run_once()).missing == [ACI_A]

        world.fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
        assert await world.installer.release(external_workspace_id=ACI_A)
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.end(
                session, install_id=install_id, status=INSTALL_DISCONNECTED
            )
            await session.commit()
        return unloaded

    async def test_it_is_not_forgotten_however_long_it_is_left_out(
        self, world: World
    ) -> None:
        await self._disconnected_unloaded(world)
        await date_missing(world, ACI_A, KEPT_MISSING + timedelta(days=30))

        done = await world.upkeep.run_once()

        assert done.left_out == [], "Switch ended it: no news"
        assert ACI_A in await linked_by_switch(world)

    async def test_listed_again_it_is_deleted_and_the_mark_goes(
        self, world: World, registry: MetricsRegistry
    ) -> None:
        account = await self._disconnected_unloaded(world)
        await date_missing(world, ACI_A, KEPT_MISSING + timedelta(days=30))
        await world.upkeep.run_once()

        world.fake.accounts[ACI_A] = account
        await date_record(world, ACI_A, timedelta(hours=2))
        done = await world.upkeep.run_once()

        assert done.deleted_abandoned == [ACI_A]
        assert ACI_A not in world.fake.accounts
        assert deletions(registry) == {"abandoned_link": 1}
        row = await daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is None

    async def test_one_the_sweep_could_not_load_is_kept_the_same_way(
        self,
        world: World,
        registry: MetricsRegistry,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The daemon restarted between the pass's listing and its deletion,
        and could not load the account: not counted as deleted, the operator
        warned, and deleted once it is listed again."""
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        unloaded: list[FakeAccount] = []
        delete = world.upkeep._daemon.delete_local_account_data

        async def restarted_first(account: str) -> str:
            if not unloaded:
                unloaded.append(world.fake.accounts.pop(account))
                world.fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
            return await delete(account)

        monkeypatch.setattr(
            world.upkeep._daemon, "delete_local_account_data", restarted_first
        )
        caplog.set_level(logging.WARNING, logger=upkeep_module.__name__)

        done = await world.upkeep.run_once()

        assert done.deleted_abandoned == []
        assert deletions(registry) == {}
        [warning] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and ACI_A in record.getMessage()
        ]
        assert runbook_sections(warning) == [
            "A corrupt account stops the daemon",
            "An account missing from the daemon",
        ], warning
        row = await daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is not None
        await date_missing(world, ACI_A, KEPT_MISSING + timedelta(days=30))
        await world.upkeep.run_once()
        assert ACI_A in await linked_by_switch(world)

        world.fake.accounts[ACI_A] = unloaded[0]
        await date_record(world, ACI_A, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_once_its_files_are_moved_off_the_volume_it_is_forgotten(
        self,
        world: World,
        registry: MetricsRegistry,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The operator moved the account's files out by hand, so no listing
        names it again. Asked again, signal-cli makes an empty account in
        their place and deletes that: the mark goes, and the row with it
        once it has been gone a while."""
        await self._disconnected_unloaded(world)
        caplog.set_level(logging.WARNING, logger=upkeep_module.__name__)
        caplog.clear()
        assert (await world.upkeep.run_once()).deleted_unlisted == []
        assert deleted(world.fake) == [ACI_A], "asked again only after a while"

        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)
        done = await world.upkeep.run_once()

        assert done.deleted_unlisted == [ACI_A]
        assert deleted(world.fake) == [ACI_A, ACI_A]
        assert deletions(registry) == {"delete_on_sight": 1}
        row = await daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is None
        [warning] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and ACI_A in record.getMessage()
        ]
        assert NUMBER_A not in warning
        assert "nothing of it is left" not in warning
        assert "moved aside by hand, delete them too" in warning, warning
        await date_missing(world, ACI_A, KEPT_MISSING)
        await world.upkeep.run_once()
        assert await daemon_row(world, ACI_A) is None

    async def test_a_transient_failure_is_asked_again_until_it_deletes(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """signal-cli could not take the account's files for a moment, at
        the disconnect and again the first time it is asked again. Asked
        again no sooner than `ASK_AGAIN_AFTER`, it deletes them. Still not
        deleting is no news to the operator, who was warned already."""
        await self._disconnected_unloaded(world)
        caplog.set_level(logging.INFO, logger=upkeep_module.__name__)
        caplog.clear()
        world.fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)

        first = await world.upkeep.run_once()

        assert first.deleted_unlisted == []
        assert deleted(world.fake) == [ACI_A, ACI_A]
        assert not [
            record
            for record in caplog.records
            if record.levelno >= logging.WARNING and ACI_A in record.getMessage()
        ]
        row = await daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is not None
        await world.upkeep.run_once()
        assert deleted(world.fake) == [ACI_A, ACI_A], "not asked again yet"

        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)
        assert (await world.upkeep.run_once()).deleted_unlisted == [ACI_A]
        row = await daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is None

    async def test_never_asked_again_while_a_workspace_installed_it(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing changed hands during the pass: the install was there
        before it, so the operator is not told it moved, hour after hour."""
        await self._disconnected_unloaded(world)
        await world.install(world.tenant_b, ACI_A, user_id=world.admin_b)
        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)
        caplog.set_level(logging.INFO, logger=upkeep_module.__name__)
        caplog.clear()

        done = await world.upkeep.run_once()

        assert done.deleted_unlisted == []
        assert deleted(world.fake) == [ACI_A], "only the disconnect's"
        assert not [
            record
            for record in caplog.records
            if record.levelno >= logging.WARNING and ACI_A in record.getMessage()
        ], caplog.text
        assert f"while workspace {world.tenant_b}'s install holds it" in caplog.text

    async def test_never_asked_again_while_a_link_holds_the_daemon(
        self, world: World
    ) -> None:
        await self._disconnected_unloaded(world)
        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="busy",
                holder="process-2",
                tenant_id=None,
                ttl=timedelta(seconds=60),
            )
            await session.commit()

        done = await world.upkeep.run_once()

        assert done.daemon_busy
        assert deleted(world.fake) == [ACI_A], "only the disconnect's"

    async def test_asking_again_counts_toward_a_passs_deletions(
        self, world: World
    ) -> None:
        await self._disconnected_unloaded(world)
        await date_marked(world, ACI_A, ASK_AGAIN_AFTER)
        abandoned = [ACI_B, ACI_C, ACI_D][:MAX_DELETIONS_PER_PASS]
        for aci in abandoned:
            world.fake.add_account(aci, None)
            await world.ended_flow(
                world.tenant_a, aci, user_id=world.admin_a, ago=timedelta(hours=2)
            )

        first = await world.upkeep.run_once()

        assert sorted(first.deleted_abandoned) == sorted(abandoned)
        assert first.deleted_unlisted == []
        assert (await world.upkeep.run_once()).deleted_unlisted == [ACI_A]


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
                tenant_id=None,
                ttl=timedelta(seconds=-1),
            )
            await session.commit()
        done = await world.upkeep.run_once()
        assert done.lapsed_leases == ["server"]
        assert (await world.lease()) is None

    async def test_a_link_whose_connection_was_since_disconnected_is_left_as_it_was(
        self, world: World
    ) -> None:
        """Disconnecting deletes the connection, which clears the link's
        `bridge_id`. The link still made it, and is not rewritten as one
        whose process stopped while making it."""
        world.fake.next_link = (ACI_A, NUMBER_A)
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.settle()
        (install,) = await world.active_installs(world.tenant_a)
        assert install.bridge_id is not None
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.end(
                session, install_id=install.id, status="disconnected"
            )
            await session.commit()
        async with world.harness.owner() as session:
            bridge = await session.get(CollaborationBridge, install.bridge_id)
            await session.delete(bridge)
            await session.commit()
        await world.date_flow(started.id, timedelta(days=1))

        done = await world.upkeep.run_once()

        assert (done.failed_links, done.bridged_links) == ([], [])
        flow = await world.flow(world.tenant_a, started.id)
        assert (flow.status, flow.error, flow.bridge_id) == ("linked", None, None)


class TestAServerWithoutADaemon:
    """Own daemons only: no account sweep, but links still end and go."""

    async def test_abandoned_links_are_ended_and_old_ones_pruned(
        self, world: World
    ) -> None:
        upkeep = SignalUpkeep(
            daemon=None,
            session_factory=world.factory,
            installs=world.installs,
            flows=world.flows,
            leases=world.leases,
            accounts=world.daemon_accounts,
        )
        waiting = await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            mode="own",
            status="waiting_for_scan",
            ago=timedelta(minutes=5),
        )
        await world.ended_flow(
            world.tenant_b,
            None,
            user_id=world.admin_b,
            mode="own",
            ago=timedelta(days=4),
        )
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="http://127.0.0.1:8080",
                flow_id=waiting,
                holder="dead-process",
                tenant_id=world.tenant_a,
                ttl=timedelta(seconds=-1),
            )
            await session.commit()

        done = await upkeep.run_once()

        assert done.expired_links == [waiting]
        assert done.lapsed_leases == ["http://127.0.0.1:8080"]
        assert done.pruned_links == 1
        assert not done.reachable and world.fake.calls == []
        upkeep._running = True
        assert list(upkeep.readings()) == []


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
                tenant_id=None,
                ttl=timedelta(seconds=60),
            )
            await session.commit()

        done = await world.upkeep.run_once()

        assert done.daemon_busy
        assert deleted(world.fake) == []
        async with world.factory() as session:
            assert (
                await world.daemon_accounts.sweep_wanted_for(session, "server") is None
            )

    async def test_no_link_starts_while_the_pass_deletes(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pass holds the daemon's lease from deciding until its last
        deletion, so a link cannot start, and make an account, meanwhile."""
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        seen: list[object] = []
        delete = world.upkeep._daemon.delete_local_account_data

        async def deleting(account: str) -> str:
            lease = await world.lease()
            seen.append(None if lease is None else lease.holder)
            with pytest.raises(LinkBusy, match="tidying up"):
                await world.links.start(
                    tenant_id=world.tenant_b, user_id=world.admin_b, target=None
                )
            return await delete(account)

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

    async def test_more_due_than_one_pass_may_delete_go_over_several_passes(
        self, world: World
    ) -> None:
        """A few a pass, unconfirmed ones counted too, the longest due first;
        the rest on the next pass, never all of them refused for good."""
        abandoned = [ACI_A, ACI_B, ACI_C]
        for hours, aci in zip((5, 4, 3), abandoned, strict=True):
            world.fake.add_account(aci, None)
            await world.ended_flow(
                world.tenant_a, aci, user_id=world.admin_a, ago=timedelta(hours=hours)
            )
        # Due an hour ago: after the three above.
        await overdue_connection(world, world.tenant_b, world.admin_b, ACI_D)
        assert len(abandoned) + 1 > MAX_DELETIONS_PER_PASS

        first = await world.upkeep.run_once()

        assert first.deleted_abandoned == abandoned[:MAX_DELETIONS_PER_PASS]
        assert first.deferred == [ACI_D]
        second = await world.upkeep.run_once()
        assert second.deleted_unconfirmed == [ACI_D]
        assert sorted(deleted(world.fake)) == sorted([*abandoned, ACI_D])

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

    async def test_never_one_confirmed_while_the_pass_runs(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The phone sends its code after the pass read the connection and
        before it deletes: the account is kept."""
        await overdue_connection(world, world.tenant_a, world.admin_a, ACI_A)
        real = upkeep_module.tenant_of_messaging_install

        async def confirmed_meanwhile(*args: object) -> str | None:
            async with world.harness.owner() as session:
                bridge = (
                    await session.scalars(
                        select(CollaborationBridge).where(
                            CollaborationBridge.type == "signal"
                        )
                    )
                ).one()
                stored = dict((bridge.adapter_state or {})["confirmation"])
                stored["confirmed_at"] = datetime.now(UTC).isoformat()
                bridge.adapter_state = {"confirmation": stored}
                await session.commit()
            return await real(*args)  # type: ignore[arg-type]

        monkeypatch.setattr(
            upkeep_module, "tenant_of_messaging_install", confirmed_meanwhile
        )

        done = await world.upkeep.run_once()

        assert done.deleted_unconfirmed == []
        assert ACI_A in world.fake.accounts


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

    async def test_it_is_recorded_as_switchs_and_deleted_after_the_grace(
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
        assert ACI_A in await linked_by_switch(world)
        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.account_aci, flow.account_number) == (None, None), (
            "nothing is written on a link its workspace never saw finish"
        )
        assert deleted(world.fake) == [], "not before the grace"

        await date_record(world, ACI_A, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_after_the_upkeep_changes_hands(self, world: World) -> None:
        """The process that ran the last pass stopped (a deploy, a crash) and
        another runs the next: an account the phone finished in between is
        still traced."""
        await world.upkeep.run_once()
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=60),
        )
        world.fake.add_account(ACI_A, None)

        done = await another_process(world).run_once()

        assert done.attributed == [ACI_A]

    async def test_not_while_a_link_that_could_have_made_it_still_waits(
        self, world: World
    ) -> None:
        """Workspace B's link is still waiting when the account shows up, and
        may be the one that made it: nothing is traced to workspace A's link,
        then or once B's ends with no account of its own."""
        await world.upkeep.run_once()
        theirs = await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=90),
        )
        waiting = await world.ended_flow(
            world.tenant_b,
            None,
            user_id=world.admin_b,
            status="waiting_for_scan",
            ago=timedelta(seconds=30),
        )
        await world.keep_waiting(waiting)
        world.fake.add_account(ACI_A, NUMBER_A)

        assert (await world.upkeep.run_once()).attributed == []
        async with tenant_session(world.factory, world.tenant_b) as session:
            await world.flows.expire(session, waiting)
            await session.commit()
        assert (await world.upkeep.run_once()).attributed == []

        assert ACI_A not in await linked_by_switch(world)
        assert (await world.flow(world.tenant_a, theirs)).account_aci is None

    async def test_not_one_that_showed_up_while_nobody_ran_the_upkeep(
        self, world: World
    ) -> None:
        """The last listing is two days old: the account may have come at any
        time since, so no one link can be said to have made it."""
        await world.upkeep.run_once()
        await date_last_listing(world, timedelta(days=2))
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=60),
        )
        world.fake.add_account(ACI_A, None)

        assert (await world.upkeep.run_once()).attributed == []
        assert (await world.upkeep.run_once()).attributed == []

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

    async def test_not_one_given_up_on_that_the_daemon_left_out_for_a_while(
        self, world: World
    ) -> None:
        """Two links could have made it, so it was left alone for good. Then
        the daemon failed to load it as it restarted, and listed it again
        once restarted: it did not just show up, so a link that ended
        meanwhile is not taken for the one that made it."""
        await world.upkeep.run_once()
        earlier = [
            await world.ended_flow(
                tenant_id,
                None,
                user_id=admin,
                status="expired",
                ago=timedelta(seconds=60),
            )
            for tenant_id, admin in (
                (world.tenant_a, world.admin_a),
                (world.tenant_b, world.admin_b),
            )
        ]
        world.fake.add_account(ACI_A, None)
        assert (await world.upkeep.run_once()).attributed == []
        for flow_id in earlier:
            await world.date_flow(flow_id, timedelta(hours=1))

        account = world.fake.accounts.pop(ACI_A)
        assert (await world.upkeep.run_once()).left_out == [ACI_A]
        await world.ended_flow(
            world.tenant_a,
            None,
            user_id=world.admin_a,
            status="expired",
            ago=timedelta(seconds=30),
        )
        world.fake.accounts[ACI_A] = account

        assert (await world.upkeep.run_once()).attributed == []
        assert ACI_A not in await linked_by_switch(world)

    async def test_not_one_already_there_at_the_first_listing(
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


class TestAWorkspaceDeleted:
    """Deleting a workspace deletes its link flows. Switch's own record of
    the accounts its links made on the daemon outlives them."""

    async def _delete(self, world: World, tenant_id: str, owner: str) -> None:
        async with tenant_session(world.factory, tenant_id) as session:
            await delete_workspace(
                session, tenant_id, owner, owner, members_block_deletion=False
            )
            await session.commit()

    async def test_an_account_its_link_left_behind_is_still_deleted(
        self, world: World
    ) -> None:
        """The phone finished a link that was cancelled, and deleting what it
        made failed; then the workspace was deleted, its link with it."""
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.fake.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=started.id)
        world.fake.answer(
            "deleteLocalAccountData", error=(-1, "Failed to delete account", None)
        )
        world.fake.link_gate.set()
        await world.settle()
        assert ACI_A in world.fake.accounts

        await self._delete(world, world.tenant_a, world.admin_a)
        await world.upkeep.run_once()
        assert ACI_A in world.fake.accounts, "not before the grace"

        await date_record(world, ACI_A, timedelta(hours=2))
        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_and_after_a_listing_that_left_it_out(self, world: World) -> None:
        """It failed its check as the daemon started, so one listing left it
        out, and it came back when the daemon was restarted."""
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.fake.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=started.id)
        world.fake.answer(
            "deleteLocalAccountData", error=(-1, "Failed to delete account", None)
        )
        world.fake.link_gate.set()
        await world.settle()
        await self._delete(world, world.tenant_a, world.admin_a)

        account = world.fake.accounts.pop(ACI_A)
        await world.upkeep.run_once()
        world.fake.accounts[ACI_A] = account
        await date_record(world, ACI_A, timedelta(hours=2))

        assert (await world.upkeep.run_once()).deleted_abandoned == [ACI_A]

    async def test_a_link_finishing_after_it_went_deletes_what_it_made(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.fake.finishing.wait()

        await self._delete(world, world.tenant_a, world.admin_a)
        world.fake.link_gate.set()
        await world.settle()

        assert ACI_A not in world.fake.accounts
        assert deleted(world.fake) == [ACI_A]
        assert ACI_A in await linked_by_switch(world), (
            "recorded first, for the sweep, had the deletion failed"
        )


async def until_a_sweep_waits(world: World) -> None:
    for _ in range(250):
        async with world.factory() as session:
            if await world.daemon_accounts.sweep_wanted_for(session, "server"):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("the pass never waited for the daemon")


class TestLinksWaitForTheSweep:
    async def test_a_pass_waits_for_the_link_on_the_daemon_and_no_new_one_starts(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A link holds the daemon as the pass comes to delete: the pass
        waits for it to let go, and a link started meanwhile is turned away
        rather than taking the daemon first, so links cannot keep the sweep
        off it for good."""
        monkeypatch.setattr(upkeep_module, "SWEEP_WAIT", timedelta(seconds=10))
        monkeypatch.setattr(upkeep_module, "SWEEP_POLL_SECONDS", 1.0)
        world.fake.add_account(ACI_A, None)
        await world.ended_flow(world.tenant_a, ACI_A, user_id=world.admin_a)
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="busy",
                holder="process-2",
                tenant_id=world.tenant_b,
                ttl=timedelta(seconds=60),
            )
            await session.commit()

        sweeping = asyncio.create_task(world.upkeep.run_once())
        await until_a_sweep_waits(world)
        async with world.factory() as session:
            assert await world.leases.release(
                session, daemon="server", flow_id="busy", holder="process-2"
            )
            await session.commit()
        with pytest.raises(LinkBusy, match="about to tidy up"):
            await world.links.start(
                tenant_id=world.tenant_b, user_id=world.admin_b, target=None
            )

        done = await asyncio.wait_for(sweeping, timeout=15)

        assert done.daemon_busy
        assert done.deleted_abandoned == [ACI_A]
        assert world.fake.sent("startLink") == []
        async with world.factory() as session:
            assert (
                await world.daemon_accounts.sweep_wanted_for(session, "server") is None
            )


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
