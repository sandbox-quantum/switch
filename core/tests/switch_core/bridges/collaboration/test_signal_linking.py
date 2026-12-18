"""Linking a Signal account, official and own, against Postgres under
row-level security and a signal-cli daemon faked over HTTP.

What a link promises: one at a time per workspace and per daemon, a capped
number an hour, an install keyed by the account's ACI with its bridge, the
same account linked again refreshing what is there, and never an account
another workspace holds or a second account for one that has one. Every
account a link made on the server's daemon and nothing is to use is deleted,
and so is one it linked over another workspace's install, which that
workspace must not read. The daemon stays taken until signal-cli stops
waiting on a code, whatever becomes of the process.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import func, select, update

from switch_core.bridges.collaboration.device_links import (
    LinkBusy,
    LinkNotFound,
    LinkRateLimited,
    LinkRefused,
    LinkUnreachable,
    OwnConnection,
    OwnDaemon,
)
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal import linking as linking_module
from switch_core.bridges.collaboration.signal.adapter import SignalAdapter
from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    RELINK_NEEDED_SINCE,
)
from switch_core.bridges.collaboration.signal.linking import (
    OFFICIAL_LINKS_PER_HOUR,
    OFFICIAL_LINKS_PER_PERSON_PER_HOUR,
    OWN_LINKS_PER_HOUR,
    SignalLinks,
)
from switch_core.bridges.collaboration.signal.upkeep import KEPT_MISSING
from switch_core.db.models import (
    AuditEvent,
    CollaborationBridge,
    MessagingDaemonAccount,
    MessagingLinkLease,
    TenantMember,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_link_lease_store import UPKEEP_HOLDER
from switch_core.gateway.collaborations import check_signal_daemon
from switch_core.gateway.messaging_installs import (
    LinkStart,
    OwnDaemonBody,
    begin_link,
    installable_platforms,
    read_link,
)
from switch_core.gateway.schemas import SignalDaemonCheck
from switch_core.outbound import OutboundPolicy
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness

from .signal_fakes import (
    DATA_PATH,
    DEVICE_LIMIT,
    LINK_TIMED_OUT,
    LINKING_RATE_LIMITED,
    VERIFICATION_FAILED,
    FakeSignalCli,
)
from .signal_world import (
    ACI_A,
    ACI_B,
    ACI_C,
    NUMBER_A,
    NUMBER_B,
    PRIVATE,
    World,
    make_world,
)

OWN_URL = "http://127.0.0.1:8080"

#: What signal-cli 0.14.11 answers `deleteLocalAccountData` for an account
#: whose files it could not load.
_COULD_NOT_LOAD = (-32602, "Failed to load the given account", None)
REMOVE_DEVICE = (
    "Switch deletes what this link made from its daemon, so remove the new "
    "“Switch” device under Linked devices on the phone."
)


@pytest.fixture(autouse=True)
def _quick_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linking_module, "HEARTBEAT_SECONDS", 0.02)


@pytest.fixture
def fake() -> FakeSignalCli:
    return FakeSignalCli()


@pytest.fixture
async def world(rls_harness: RLSHarness, fake: FakeSignalCli) -> World:
    return await make_world(rls_harness, fake)


async def link(world: World, tenant_id: str, user_id: str, **kwargs: Any) -> str:
    started = await world.links.start(
        tenant_id=tenant_id, user_id=user_id, target=kwargs.get("target")
    )
    return started.id


async def beaten(world: World, tenant_id: str, flow_id: str) -> None:
    """Wait until the task waiting on the phone has renewed the lease and the
    heartbeat at least once, so what is read after is what renewals leave."""
    for _ in range(250):
        flow = await world.flow(tenant_id, flow_id)
        if flow.heartbeat_at > flow.created_at:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"Signal link {flow_id} never renewed its heartbeat")


async def linked(world: World, aci: str, number: str | None = NUMBER_A) -> str:
    """Link `aci` into workspace A on the official app, and wait for it."""
    world.fake.next_link = (aci, number)
    flow_id = await link(world, world.tenant_a, world.admin_a)
    await world.settle()
    return flow_id


class TestOfficialLink:
    async def test_the_account_becomes_the_workspaces_install_and_bridge(
        self, world: World
    ) -> None:
        world.fake.next_link = (ACI_A, NUMBER_A)
        started = await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        assert started.status == "waiting_for_scan"
        assert started.qr_svg.startswith("<svg")
        assert "http" not in started.qr_svg.replace("http://www.w3.org/2000/svg", ""), (
            "the code must reference nothing outside itself"
        )
        assert started.expires_at - datetime.now(UTC) <= timedelta(seconds=91)

        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=started.id)
        assert view.status == "linked"
        assert view.error is None
        assert view.account is not None
        assert (view.account.aci, view.account.number) == (ACI_A, NUMBER_A)
        assert view.bridge_id is not None
        (install,) = await world.active_installs(world.tenant_a)
        assert install.external_workspace_id == ACI_A
        assert install.bridge_id == view.bridge_id
        assert NUMBER_A not in str(install.platform_data)
        bridge = await world.bridge(world.tenant_a, view.bridge_id)
        assert bridge.connection_config == {
            "event_delivery": "shared",
            "account": ACI_A,
            "number": NUMBER_A,
        }
        assert bridge.display_name == NUMBER_A
        assert (await world.lease()) is None

    async def test_it_is_audited_from_start_to_connection(self, world: World) -> None:
        await linked(world, ACI_A)
        async with tenant_session(world.factory, world.tenant_a) as session:
            events = list(
                await session.scalars(
                    select(AuditEvent).order_by(AuditEvent.occurred_at)
                )
            )
        assert [(event.action, event.actor_user_id) for event in events] == [
            ("messaging_install.started", world.admin_a),
            ("messaging_install.connected", world.admin_a),
        ]
        connected = events[-1].details
        assert connected["external_workspace_id"] == ACI_A
        assert connected["workspace_name"] == "Signal account aaaaaaaa"
        assert NUMBER_A not in str(connected), (
            "audit rows outlive the account, so they keep no phone number"
        )

    async def test_an_account_with_no_number_is_named_by_its_aci(
        self, world: World
    ) -> None:
        flow_id = await linked(world, ACI_A, number=None)
        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.bridge_id is not None
        bridge = await world.bridge(world.tenant_a, view.bridge_id)
        assert bridge.display_name == "Signal account aaaaaaaa"
        assert bridge.connection_config["number"] is None

    async def test_the_phones_confirmation_is_read_from_the_bridge(
        self, world: World
    ) -> None:
        flow_id = await linked(world, ACI_A)
        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.confirmation is None
        assert view.bridge_id is not None
        async with world.harness.owner() as session:
            bridge = await session.get(CollaborationBridge, view.bridge_id)
            assert bridge is not None
            bridge.adapter_state = {
                "confirmation": {
                    "code": "654321",
                    "account": ACI_A,
                    "issued_at": datetime.now(UTC).isoformat(),
                    "confirmed_at": None,
                }
            }
            await session.commit()
        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.confirmation is not None
        assert (view.confirmation.code, view.confirmation.confirmed) == (
            "654321",
            False,
        )

    async def test_a_bridge_that_cannot_be_made_ends_the_install_and_the_account(
        self, world: World
    ) -> None:
        world.lifecycle.fail_next = RuntimeError("no room for it")
        flow_id = await linked(world, ACI_A)
        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error is not None and "no room for it" in flow.error
        assert flow.error.endswith(REMOVE_DEVICE)
        assert await world.active_installs(world.tenant_a) == []
        assert ACI_A not in world.fake.accounts

    async def test_a_bridge_its_install_cant_point_at_goes_with_the_install(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The bridge registered, then pointing the install at it failed: the
        bridge must not run on with no install pointing at it, beside the
        next link's."""

        async def refuse(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("the database went away")

        monkeypatch.setattr(world.installs, "attach_bridge", refuse)
        flow_id = await linked(world, ACI_A)

        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error is not None and "the database went away" in flow.error
        assert await world.active_installs(world.tenant_a) == []
        assert len(world.lifecycle.registered) == 1
        assert len(world.lifecycle.removed) == 1
        async with tenant_session(world.factory, world.tenant_a) as session:
            assert (
                await session.get(CollaborationBridge, world.lifecycle.removed[0])
                is None
            )
        assert ACI_A not in world.fake.accounts


async def refused_with(world: World, code: int, message: str) -> Any:
    """The flow of an official link whose `finishLink` signal-cli answers
    with that JSON-RPC error."""
    world.fake.answer("finishLink", error=(code, message, None))
    flow_id = await link(world, world.tenant_a, world.admin_a)
    await world.settle()
    return await world.flow(world.tenant_a, flow_id)


class TestOutcomes:
    """What becomes of a link `finishLink` refuses, told apart by
    signal-cli's own words, which never reach the admin as they are."""

    async def test_a_code_nobody_scans_expires(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.fake.next_link = None
        with caplog.at_level(logging.INFO, logger=linking_module.__name__):
            flow_id = await link(world, world.tenant_a, world.admin_a)
            await world.settle()
        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.status, flow.error) == ("expired", None)
        assert (await world.lease()) is None
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    async def test_signal_clis_own_timeout_expires_too(self, world: World) -> None:
        flow = await refused_with(world, *LINK_TIMED_OUT)
        assert (flow.status, flow.error) == ("expired", None)

    async def test_an_account_the_daemon_already_has_is_refused_in_plain_words(
        self, world: World
    ) -> None:
        world.fake.add_account(ACI_A, NUMBER_A)
        world.fake.next_link = (ACI_A, NUMBER_A)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.settle()
        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error == (
            "That Signal account is already connected to Switch on this server."
        )

    async def test_a_numberless_account_the_daemon_has_is_refused_the_same(
        self, world: World
    ) -> None:
        world.fake.add_account(ACI_A, None)
        world.fake.next_link = (ACI_A, None)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.settle()
        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.error == (
            "That Signal account is already connected to Switch on this server."
        )

    async def test_a_phone_at_its_linked_device_limit_is_told_so(
        self, world: World
    ) -> None:
        flow = await refused_with(world, *DEVICE_LIMIT)
        assert flow.status == "failed"
        assert flow.error == (
            "That phone already has as many linked devices as Signal allows. "
            "Remove one under Signal → Settings → Linked devices, then get a "
            "new code."
        )

    async def test_signals_linking_rate_limit_is_told_so(self, world: World) -> None:
        flow = await refused_with(world, *LINKING_RATE_LIMITED)
        assert flow.status == "failed"
        assert flow.error == (
            "Signal is limiting how often that phone can link devices. Wait a "
            "while, then get a new code."
        )

    async def test_another_failure_after_the_scan_says_why_in_plain_words(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=linking_module.__name__):
            flow = await refused_with(world, *VERIFICATION_FAILED)
        assert flow.status == "failed"
        assert flow.error == (
            "Signal couldn't finish linking the phone: Device verification "
            "failed. Get a new code and try again."
        )
        (ended,) = [r for r in caplog.records if "ended failed" in r.getMessage()]
        assert ended.levelno == logging.WARNING

    @pytest.mark.parametrize(
        ("code", "message", "shown"),
        [
            (
                -1,
                f'Could not link {NUMBER_B}: "{DATA_PATH}/412345" is locked\n'
                "second line",
                "Could not link [number]: [path] is locked",
            ),
            (
                -3,
                f"Link request error: {DATA_PATH}/412345.d/account.db: No space "
                "left on device (FileSystemException)",
                "[path]: No space left on device",
            ),
            (
                -3,
                "Link request error: Failed to initialize pool: "
                f"jdbc:sqlite:{DATA_PATH}/412345.d/account.db (SQLiteException)",
                "Failed to initialize pool: jdbc:sqlite:[path]",
            ),
            (
                -3,
                f"Link request error: file:{DATA_PATH}/412345.d/account.db is "
                "locked (IOException)",
                "file:[path] is locked",
            ),
            (
                -3,
                f"Link request error: file://{DATA_PATH}/412345.d/account.db is "
                "locked (IOException)",
                "file://[path] is locked",
            ),
            (
                -3,
                "Link request error: Failed to connect to "
                "https://chat.signal.org/v1/devices (IOException)",
                "Failed to connect to https://chat.signal.org/v1/devices",
            ),
        ],
    )
    async def test_what_signal_cli_says_is_never_shown_as_it_comes(
        self, world: World, code: int, message: str, shown: str
    ) -> None:
        flow = await refused_with(world, code, message)
        assert flow.status == "failed"
        assert flow.error == (
            f"Signal couldn't finish linking the phone: {shown}. Get a new code "
            "and try again."
        )

    async def test_a_daemon_that_will_not_start_a_link_is_a_refusal(
        self, world: World
    ) -> None:
        world.fake.answer("startLink", error=(-1, "Not now", None))
        with pytest.raises(LinkRefused, match="Not now"):
            await link(world, world.tenant_a, world.admin_a)
        assert (await world.lease()) is None
        assert await world.flows_of(world.tenant_a) == []

    async def test_an_unreachable_daemon_is_said_so(self, world: World) -> None:
        world.fake.unreachable = True
        with pytest.raises(LinkUnreachable):
            await link(world, world.tenant_a, world.admin_a)
        assert (await world.lease()) is None


class TestOneAtATime:
    async def test_a_workspace_waits_for_its_own_pending_link(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        await link(world, world.tenant_a, world.admin_a)
        with pytest.raises(LinkBusy) as busy:
            await link(world, world.tenant_a, world.admin_a)
        assert busy.value.reason == "workspace"
        assert 0 < busy.value.retry_after_seconds <= 91
        world.fake.link_gate.set()
        await world.settle()

    async def test_two_workspaces_take_turns_on_the_servers_daemon(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        await link(world, world.tenant_a, world.admin_a)
        with pytest.raises(LinkBusy) as busy:
            await link(world, world.tenant_b, world.admin_b)
        assert busy.value.reason == "daemon"
        assert busy.value.retry_after_seconds > 0
        world.fake.link_gate.set()
        await world.settle()
        world.fake.link_gate = None
        await link(world, world.tenant_b, world.admin_b)
        await world.settle()

    @pytest.mark.parametrize("same_workspace", [True, False])
    async def test_two_starts_at_once_on_two_processes_let_one_through(
        self, world: World, same_workspace: bool
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        other = world.links_for("process-2")
        second = world.tenant_a if same_workspace else world.tenant_b
        results = await asyncio.gather(
            world.links.start(
                tenant_id=world.tenant_a, user_id=world.admin_a, target=None
            ),
            other.start(
                tenant_id=second,
                user_id=world.admin_a if same_workspace else world.admin_b,
                target=None,
            ),
            return_exceptions=True,
        )
        refused = [r for r in results if isinstance(r, BaseException)]
        assert len(refused) == 1
        assert isinstance(refused[0], LinkBusy)
        assert world.fake.sent("startLink") == [{}]
        world.fake.link_gate.set()
        await world.settle()
        await world.settle(other)


class TestTheHourlyCap:
    async def test_a_workspace_over_the_cap_is_told_when_it_may_try_again(
        self, world: World
    ) -> None:
        for _ in range(OFFICIAL_LINKS_PER_HOUR):
            await world.ended_flow(
                world.tenant_a,
                None,
                user_id=world.admin_a,
                status="cancelled",
                ago=timedelta(minutes=30),
            )
        with pytest.raises(LinkRateLimited) as limited:
            await link(world, world.tenant_a, world.admin_a)
        assert 25 * 60 <= limited.value.retry_after_seconds <= 31 * 60
        assert world.fake.sent("startLink") == []

    async def test_another_workspace_is_not_held_to_it(self, world: World) -> None:
        for _ in range(OFFICIAL_LINKS_PER_HOUR):
            await world.ended_flow(
                world.tenant_a, None, user_id=world.admin_a, status="cancelled"
            )
        world.fake.next_link = (ACI_B, None)
        await link(world, world.tenant_b, world.admin_b)
        await world.settle()

    async def test_links_older_than_an_hour_do_not_count(self, world: World) -> None:
        for _ in range(OFFICIAL_LINKS_PER_HOUR):
            await world.ended_flow(
                world.tenant_a,
                None,
                user_id=world.admin_a,
                status="cancelled",
                ago=timedelta(hours=2),
            )
        await linked(world, ACI_A)
        assert len(await world.active_installs(world.tenant_a)) == 1

    async def test_links_to_an_own_daemon_have_a_cap_of_their_own(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        own = _own_fake(monkeypatch)
        daemon = OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret)
        for _ in range(OFFICIAL_LINKS_PER_HOUR):
            await world.ended_flow(
                world.tenant_a,
                None,
                user_id=world.admin_a,
                status="cancelled",
                ago=timedelta(minutes=30),
            )
        own.next_link = (ACI_B, None)
        await link(world, world.tenant_a, world.admin_a, target=daemon)
        await world.settle()

        for _ in range(OWN_LINKS_PER_HOUR - 1):
            await world.ended_flow(
                world.tenant_a,
                None,
                user_id=world.admin_a,
                mode="own",
                status="cancelled",
                ago=timedelta(minutes=30),
            )
        with pytest.raises(LinkRateLimited, match="to your own daemon"):
            await link(world, world.tenant_a, world.admin_a, target=daemon)


class TestOnePersonsCap:
    """One person starting links to the server's app from several of their
    workspaces is held to one cap across them, so nobody keeps the daemon
    every workspace shares to themselves."""

    async def _admin_of_both(self, world: World) -> None:
        async with world.harness.owner() as session:
            session.add(
                TenantMember(
                    tenant_id=world.tenant_b, user_id=world.admin_a, role="admin"
                )
            )
            await session.commit()

    async def test_links_from_all_their_workspaces_count(self, world: World) -> None:
        await self._admin_of_both(world)
        each = OFFICIAL_LINKS_PER_PERSON_PER_HOUR // 2
        assert each < OFFICIAL_LINKS_PER_HOUR
        for tenant_id in (world.tenant_a, world.tenant_b):
            for _ in range(each):
                await world.ended_flow(
                    tenant_id,
                    None,
                    user_id=world.admin_a,
                    status="cancelled",
                    ago=timedelta(minutes=30),
                )

        with pytest.raises(
            LinkRateLimited, match="as many as one person may"
        ) as limited:
            await link(world, world.tenant_b, world.admin_a)
        assert 25 * 60 <= limited.value.retry_after_seconds <= 31 * 60
        assert world.fake.sent("startLink") == []

        # Another admin of that workspace is not held to it.
        world.fake.next_link = (ACI_B, None)
        await link(world, world.tenant_b, world.admin_b)
        await world.settle()

    async def test_links_to_their_own_daemons_do_not_count(self, world: World) -> None:
        for _ in range(OFFICIAL_LINKS_PER_PERSON_PER_HOUR):
            await world.ended_flow(
                world.tenant_b,
                None,
                user_id=world.admin_b,
                mode="own",
                status="cancelled",
                ago=timedelta(minutes=30),
            )
        world.fake.next_link = (ACI_B, None)
        await link(world, world.tenant_b, world.admin_b)
        await world.settle()


class TestCancelling:
    async def test_a_cancelled_link_deletes_the_account_the_phone_still_made(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()

        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)

        assert (await world.flow(world.tenant_a, flow_id)).status == "cancelled"
        # signal-cli still holds the pending link, so the daemon stays taken.
        assert (await world.lease()) is not None
        world.fake.link_gate.set()
        await world.settle()
        assert (await world.flow(world.tenant_a, flow_id)).status == "cancelled"
        assert ACI_A not in world.fake.accounts
        assert world.fake.sent("deleteLocalAccountData") == [
            {"ignoreRegistered": True, "account": ACI_A}
        ]
        assert await world.active_installs(world.tenant_a) == []
        assert (await world.lease()) is None
        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "cancelled"
        assert view.error == (
            f"The phone finished linking after this link ended. {REMOVE_DEVICE}"
        )

    async def test_one_the_daemon_could_not_delete_is_left_to_delete_on_sight(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """signal-cli could not open the files of the account the cancelled
        link made, and doesn't hold it: nothing was deleted. The operator is
        warned by ACI alone, and the account is kept for the upkeep to
        delete however long the daemon leaves it out."""
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)
        world.fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
        world.fake.answer("listAccounts", result=[])
        caplog.set_level(logging.INFO, logger=linking_module.__name__)

        world.fake.link_gate.set()
        await world.settle()

        assert world.fake.sent("deleteLocalAccountData") == [
            {"ignoreRegistered": True, "account": ACI_A}
        ]
        async with world.factory() as session:
            row = await session.get(MessagingDaemonAccount, ("server", ACI_A))
        assert row is not None and row.delete_on_sight_since is not None
        [warning] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
            and ACI_A in record.getMessage()
            and "deleted nothing" in record.getMessage()
        ]
        assert NUMBER_A not in warning
        assert re.findall(r"'([A-Z][^']+)'", warning) == [
            "A corrupt account stops the daemon",
            "An account missing from the daemon",
        ], warning
        assert not [
            record
            for record in caplog.records
            if record.getMessage().startswith("Deleted Signal account")
        ]

        world.fake.accounts.pop(ACI_A)
        async with world.harness.owner() as session:
            await session.execute(
                update(MessagingDaemonAccount)
                .where(MessagingDaemonAccount.aci == ACI_A)
                .values(
                    missing_since=MessagingDaemonAccount.missing_since
                    - KEPT_MISSING
                    - timedelta(days=1)
                )
            )
            await session.commit()
        await world.upkeep.run_once()
        async with world.factory() as session:
            kept = await session.get(
                MessagingDaemonAccount, ("server", ACI_A), populate_existing=True
            )
        assert kept is not None and kept.delete_on_sight_since is not None

    async def test_a_cancelled_link_refused_as_the_phone_finished_says_why(
        self, world: World
    ) -> None:
        """Cancelled as the phone finished, then refused before it counted
        as linked: the account goes, so the flow still says so."""
        await linked(world, ACI_A)
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_B, None)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()

        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)
        world.fake.link_gate.set()
        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "cancelled"
        assert view.error == (
            "This workspace's Signal connection uses a different account. "
            f"Disconnect Signal first to switch accounts. {REMOVE_DEVICE}"
        )
        assert ACI_B not in world.fake.accounts
        assert ACI_A in world.fake.accounts

    async def test_a_cancelled_link_of_the_account_the_workspace_holds_keeps_it(
        self, world: World
    ) -> None:
        """Linking its own account again, cancelled as the phone finished:
        the account is the install's, and the phone's new device is the one
        it uses, so nothing tells the admin to remove it."""
        await linked(world, ACI_A)
        world.fake.revoked.add(ACI_A)
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()

        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)
        world.fake.link_gate.set()
        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "cancelled"
        assert view.account is not None and view.account.aci == ACI_A
        assert view.error is None
        assert ACI_A in world.fake.accounts
        assert world.fake.sent("deleteLocalAccountData") == []

    async def test_another_workspace_cannot_read_or_cancel_it(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        flow_id = await link(world, world.tenant_a, world.admin_a)
        with pytest.raises(LinkNotFound):
            await world.links.read(tenant_id=world.tenant_b, flow_id=flow_id)
        with pytest.raises(LinkNotFound):
            await world.links.cancel(tenant_id=world.tenant_b, flow_id=flow_id)
        assert (await world.flow(world.tenant_a, flow_id)).status == "waiting_for_scan"
        world.fake.link_gate.set()
        await world.settle()

    async def test_a_link_is_read_from_any_process(self, world: World) -> None:
        world.fake.link_gate = asyncio.Event()
        flow_id = await link(world, world.tenant_a, world.admin_a)
        view = await world.links_for("process-2").read(
            tenant_id=world.tenant_a, flow_id=flow_id
        )
        assert view.status == "waiting_for_scan"
        world.fake.link_gate.set()
        await world.settle()

    async def test_stopping_the_process_keeps_the_daemon_until_signal_cli_gives_up(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()
        await beaten(world, world.tenant_a, flow_id)
        await world.links.aclose()

        # signal-cli still waits on the code, so no other link may start yet.
        assert (await world.lease()) is not None
        async with world.factory() as session:
            held = await world.leases.held_for(session, "server")
        assert held is not None and timedelta(seconds=100) < held <= timedelta(
            seconds=126
        )
        with pytest.raises(LinkBusy):
            await link(world, world.tenant_b, world.admin_b)
        # The flow is left waiting; the sweep ends it once its heartbeat stops.
        assert (await world.flow(world.tenant_a, flow_id)).status == "waiting_for_scan"


class TestAWaitThatFails:
    async def test_a_heartbeat_that_fails_keeps_waiting_on_the_phone(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The database failing under the heartbeat does not end the wait:
        signal-cli still holds the code and may link the phone, and only the
        waiting task can record what it links. The lease holds meanwhile,
        until signal-cli gives up on the code."""
        world.fake.link_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        failed = asyncio.Event()

        async def broken(link: object) -> bool:
            failed.set()
            raise RuntimeError("database went away")

        monkeypatch.setattr(world.links, "_beat", broken)
        with caplog.at_level(logging.WARNING, logger=linking_module.__name__):
            flow_id = await link(world, world.tenant_a, world.admin_a)
            await asyncio.wait_for(failed.wait(), 5)
            await asyncio.sleep(linking_module.HEARTBEAT_SECONDS * 3)

            assert (
                await world.flow(world.tenant_a, flow_id)
            ).status == "waiting_for_scan"
            async with world.factory() as session:
                held = await world.leases.held_for(session, "server")
            assert held is not None and held > timedelta(seconds=100)

            world.fake.link_gate.set()
            await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "linked"
        assert view.bridge_id is not None
        assert ACI_A in world.fake.accounts
        assert (await world.lease()) is None
        assert any("Could not renew" in r.getMessage() for r in caplog.records)


class TestLinkingAgain:
    async def test_the_same_account_refreshes_the_install_it_has(
        self, world: World
    ) -> None:
        first = await linked(world, ACI_A)
        first_view = await world.links.read(tenant_id=world.tenant_a, flow_id=first)
        (install,) = await world.active_installs(world.tenant_a)
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.remember(
                session,
                install_id=install.id,
                platform_data={
                    ACCOUNT_MISSING_SINCE: "2026-01-01T00:00:00+00:00",
                    RELINK_NEEDED_SINCE: "2026-01-01T00:03:00+00:00",
                },
            )
            await session.commit()
        assert await world.installer.relink_needed(world.tenant_a, ACI_A)
        # The daemon lost it: that is why it is linked again.
        del world.fake.accounts[ACI_A]

        again = await linked(world, ACI_A)

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=again)
        assert view.status == "linked"
        assert view.bridge_id == first_view.bridge_id
        (still,) = await world.active_installs(world.tenant_a)
        assert still.id == install.id
        assert still.platform_data.get(ACCOUNT_MISSING_SINCE) is None
        assert still.platform_data.get(RELINK_NEEDED_SINCE) is None
        assert not await world.installer.relink_needed(world.tenant_a, ACI_A)
        assert world.lifecycle.restarted == [first_view.bridge_id]
        assert len(world.lifecycle.registered) == 1

    async def test_a_bridge_already_on_the_account_is_taken_not_doubled(
        self, world: World
    ) -> None:
        """A link that stopped between registering the bridge and pointing
        the install at it left both: the next link points the install at
        that bridge, and never registers a second on the same account."""
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        stray = await world.shared_bridge(
            world.tenant_a, ACI_A, issued_at=datetime.now(UTC), confirmed=True
        )

        flow_id = await linked(world, ACI_A)

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "linked"
        assert view.bridge_id == stray
        assert (await world.install_row(world.tenant_a, install_id)).bridge_id == stray
        assert world.lifecycle.registered == []
        assert world.lifecycle.restarted == [stray]

    async def test_a_bridge_taken_that_will_not_restart_fails_the_link(
        self, world: World
    ) -> None:
        """The admin is told the connection could not restart, not shown a
        link that succeeded. The install points at the connection, so
        restarting it is enough."""
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        stray = await world.shared_bridge(
            world.tenant_a, ACI_A, issued_at=datetime.now(UTC), confirmed=True
        )

        async def broken_restart(bridge_id: str) -> None:
            raise RuntimeError("adapter would not start")

        world.lifecycle.restart = broken_restart  # type: ignore[method-assign]

        flow_id = await linked(world, ACI_A)

        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error is not None
        assert "could not restart" in flow.error
        assert flow.bridge_id is None
        assert (await world.install_row(world.tenant_a, install_id)).bridge_id == stray
        assert world.lifecycle.registered == []
        assert ACI_A in world.fake.accounts

    async def test_a_bridge_an_earlier_install_left_is_not_taken(
        self, world: World
    ) -> None:
        """A connection older than the install is an earlier install's that
        could not be removed: it is not the one this install is to point
        at, so a new one is made and the old one stays out of the account."""
        leftover = await world.shared_bridge(
            world.tenant_a, ACI_A, issued_at=datetime.now(UTC), confirmed=True
        )
        install_id = await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)

        flow_id = await linked(world, ACI_A)

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "linked"
        assert view.bridge_id not in (None, leftover)
        assert len(world.lifecycle.registered) == 1
        assert world.lifecycle.restarted == []
        pointed = (await world.install_row(world.tenant_a, install_id)).bridge_id
        assert pointed == view.bridge_id
        assert await world.installer.holder_of(world.tenant_a, ACI_A, leftover) == (
            "another_connection"
        )

    async def test_a_different_account_is_refused_and_deleted(
        self, world: World
    ) -> None:
        await linked(world, ACI_A)
        (install,) = await world.active_installs(world.tenant_a)

        flow_id = await linked(world, ACI_B, number=None)

        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error == (
            "This workspace's Signal connection uses a different account. "
            f"Disconnect Signal first to switch accounts. {REMOVE_DEVICE}"
        )
        assert flow.account_aci == ACI_B
        assert ACI_B not in world.fake.accounts
        assert ACI_A in world.fake.accounts
        (still,) = await world.active_installs(world.tenant_a)
        assert (still.id, still.external_workspace_id) == (install.id, ACI_A)

    async def test_a_connection_never_confirmed_in_time_is_started_over(
        self, world: World
    ) -> None:
        first = await linked(world, ACI_A)
        view = await world.links.read(tenant_id=world.tenant_a, flow_id=first)
        assert view.bridge_id is not None
        long_ago = datetime.now(UTC) - timedelta(days=2)
        async with world.harness.owner() as session:
            bridge = await session.get(CollaborationBridge, view.bridge_id)
            assert bridge is not None
            bridge.adapter_state = {
                "confirmation": {
                    "code": "123456",
                    "account": ACI_A,
                    "issued_at": long_ago.isoformat(),
                    "confirmed_at": None,
                }
            }
            await session.commit()
        del world.fake.accounts[ACI_A]

        again = await linked(world, ACI_A)

        flow = await world.flow(world.tenant_a, again)
        assert flow.status == "failed"
        assert flow.error is not None and "start over" in flow.error
        assert ACI_A in world.fake.accounts, "its install still holds it"
        assert "Linked devices" not in flow.error
        assert world.lifecycle.restarted == []


TAKEN = (
    "That Signal account is already connected to another Switch workspace on "
    f"this server. {REMOVE_DEVICE}"
)


class TestAnotherWorkspacesAccount:
    async def test_it_fails_the_link_and_removes_what_the_link_made(
        self, world: World
    ) -> None:
        await linked(world, ACI_A)
        (theirs,) = await world.active_installs(world.tenant_a)
        # Gone from the daemon, so the phone can link it again, here.
        del world.fake.accounts[ACI_A]
        world.fake.next_link = (ACI_A, NUMBER_A)

        flow_id = await link(world, world.tenant_b, world.admin_b)
        await world.settle()

        flow = await world.flow(world.tenant_b, flow_id)
        assert flow.status == "failed"
        assert flow.error == TAKEN
        assert await world.active_installs(world.tenant_b) == []
        (still,) = await world.active_installs(world.tenant_a)
        assert (still.id, still.bridge_id, still.status) == (
            theirs.id,
            theirs.bridge_id,
            "active",
        )
        # What B's link made is not A's to read, though A's install names it.
        assert ACI_A not in world.fake.accounts
        assert world.fake.sent("deleteLocalAccountData") == [
            {"ignoreRegistered": True, "account": ACI_A}
        ]

    async def test_a_phone_that_removed_switch_is_not_handed_back_to_that_workspace(
        self, world: World
    ) -> None:
        """Workspace A's account, its device removed from the phone, and the
        phone then scanning workspace B's code: signal-cli links it again over
        A's copy. B is refused, and A must not read it either: what B's link
        made is deleted, and A's install is told to link again."""
        await linked(world, ACI_A)
        world.fake.revoked.add(ACI_A)
        world.fake.next_link = (ACI_A, NUMBER_A)

        flow_id = await link(world, world.tenant_b, world.admin_b)
        await world.settle()

        assert (await world.flow(world.tenant_b, flow_id)).error == TAKEN
        assert ACI_A not in world.fake.accounts
        assert await world.active_installs(world.tenant_b) == []
        await world.upkeep.run_once()
        second = await world.upkeep.run_once()
        assert second.relink_needed == [ACI_A]
        assert await world.installer.relink_needed(world.tenant_a, ACI_A)

    async def test_this_workspaces_own_account_linked_again_is_kept(
        self, world: World
    ) -> None:
        """The same rule never deletes the account for the workspace that
        holds it: that is linking its own connection again."""
        await linked(world, ACI_A)
        world.fake.revoked.add(ACI_A)

        again = await linked(world, ACI_A)

        assert (await world.flow(world.tenant_a, again)).status == "linked"
        assert ACI_A in world.fake.accounts
        assert world.fake.sent("deleteLocalAccountData") == []


class TestOwnDaemon:
    @pytest.fixture
    def own(self, monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
        own = FakeSignalCli()
        monkeypatch.setattr(
            daemon_module,
            "guarded_async_client",
            lambda policy, **kwargs: own.client(**kwargs),
        )
        return own

    async def test_an_own_link_records_only_the_account(
        self, world: World, own: FakeSignalCli
    ) -> None:
        own.next_link = (ACI_B, None)
        flow_id = await link(
            world,
            world.tenant_a,
            world.admin_a,
            target=OwnDaemon(daemon_url=f" {OWN_URL}/ ", daemon_secret=own.secret),
        )
        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=flow_id)
        assert view.status == "linked"
        assert view.account is not None and view.account.aci == ACI_B
        assert view.bridge_id is None
        assert await world.active_installs(world.tenant_a) == []
        assert world.lifecycle.registered == []
        assert world.fake.calls == [], "the server's daemon is not touched"
        async with world.factory() as session:
            assert await world.leases.get(session, OWN_URL) is None

    async def test_an_account_the_daemon_already_has_is_picked_not_linked(
        self, world: World, own: FakeSignalCli
    ) -> None:
        own.add_account(ACI_B, NUMBER_B)
        own.next_link = (ACI_B, NUMBER_B)
        flow_id = await link(
            world,
            world.tenant_a,
            world.admin_a,
            target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
        )
        await world.settle()
        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.status == "failed"
        assert flow.error == (
            "Your daemon already has that Signal account. Pick it from the "
            "daemon's accounts instead of linking it again."
        )

    @pytest.mark.parametrize(
        "spelling", [OWN_URL, f"{OWN_URL}/", "HTTP://127.0.0.1:8080"]
    )
    async def test_a_daemon_another_workspace_connected_is_refused_unasked(
        self, world: World, own: FakeSignalCli, spelling: str
    ) -> None:
        await world.own_bridge(
            world.tenant_b, account=NUMBER_B, daemon_url=OWN_URL, secret=own.secret
        )
        with pytest.raises(LinkRefused) as refused:
            await link(
                world,
                world.tenant_a,
                world.admin_a,
                target=OwnDaemon(daemon_url=spelling, daemon_secret=own.secret),
            )
        assert str(refused.value) == (
            "signal-cli daemon http://127.0.0.1:8080 is already claimed by a "
            "signal bridge on this instance and cannot be shared. This is an "
            "instance-wide limit, not specific to your workspace; an operator "
            "can see which bridge holds it."
        )
        assert own.calls == [], "their daemon is never asked for its accounts"
        assert await world.flows_of(world.tenant_a) == []

    async def test_a_daemon_this_workspace_connected_names_that_connection(
        self, world: World, own: FakeSignalCli
    ) -> None:
        await world.own_bridge(
            world.tenant_a, account=NUMBER_A, daemon_url=OWN_URL, secret=own.secret
        )
        with pytest.raises(LinkRefused, match="'Team Signal' already uses"):
            await link(
                world,
                world.tenant_a,
                world.admin_a,
                target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
            )
        assert own.calls == []

    async def test_an_own_daemon_has_its_own_lease(
        self, world: World, own: FakeSignalCli
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        await link(world, world.tenant_b, world.admin_b)
        own.next_link = (ACI_B, None)
        await link(
            world,
            world.tenant_a,
            world.admin_a,
            target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
        )
        world.fake.link_gate.set()
        await world.settle()

    async def test_an_own_daemon_that_cannot_link_is_refused(
        self, world: World, own: FakeSignalCli
    ) -> None:
        own.multi_account = False
        with pytest.raises(LinkRefused, match="started for one account"):
            await link(
                world,
                world.tenant_a,
                world.admin_a,
                target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
            )
        assert await world.flows_of(world.tenant_a) == []

    async def test_an_address_the_server_will_not_reach_is_refused(
        self, world: World, own: FakeSignalCli
    ) -> None:
        world.links._policy = OutboundPolicy.parse("")
        with pytest.raises(LinkRefused, match="won't connect"):
            await link(
                world,
                world.tenant_a,
                world.admin_a,
                target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
            )

    async def test_a_malformed_address_is_refused(
        self, world: World, own: FakeSignalCli
    ) -> None:
        with pytest.raises(LinkRefused, match="without /api/v1"):
            await link(
                world,
                world.tenant_a,
                world.admin_a,
                target=OwnDaemon(
                    daemon_url=f"{OWN_URL}/api/v1/rpc", daemon_secret=own.secret
                ),
            )

    async def test_a_cancelled_own_link_leaves_what_the_phone_made_on_the_daemon(
        self, world: World, own: FakeSignalCli
    ) -> None:
        own.link_gate = asyncio.Event()
        own.next_link = (ACI_B, None)
        flow_id = await link(
            world,
            world.tenant_a,
            world.admin_a,
            target=OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret),
        )
        await own.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)
        own.link_gate.set()
        await world.settle()

        flow = await world.flow(world.tenant_a, flow_id)
        assert (flow.status, flow.error) == ("cancelled", None)
        assert ACI_B in own.accounts
        assert own.sent("deleteLocalAccountData") == []


def _own_fake(monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
    own = FakeSignalCli()
    monkeypatch.setattr(
        daemon_module,
        "guarded_async_client",
        lambda policy, **kwargs: own.client(**kwargs),
    )
    return own


class TestLinkingAnOwnConnectionAgain:
    """Link again on a connection to the workspace's own daemon: the daemon
    is read from the connection, and only the account it uses may come back."""

    @pytest.fixture
    def own(self, monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
        return _own_fake(monkeypatch)

    async def _bridge(self, world: World, own: FakeSignalCli, tenant_id: str) -> str:
        return await world.own_bridge(
            tenant_id, account=NUMBER_A, daemon_url=OWN_URL, secret=own.secret
        )

    async def test_the_account_comes_back_and_its_connection_restarts(
        self, world: World, own: FakeSignalCli
    ) -> None:
        bridge_id = await self._bridge(world, own, world.tenant_a)
        own.next_link = (ACI_A, NUMBER_A)

        started = await world.links.start(
            tenant_id=world.tenant_a,
            user_id=world.admin_a,
            target=OwnConnection(bridge_id=bridge_id),
        )
        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=started.id)
        assert view.status == "linked"
        assert view.account is not None and view.account.aci == ACI_A
        assert view.bridge_id == bridge_id
        assert world.lifecycle.restarted == [bridge_id]
        assert world.lifecycle.registered == []
        assert await world.active_installs(world.tenant_a) == []
        assert ACI_A in own.accounts
        assert world.fake.calls == [], "the server's daemon is not touched"

    async def test_an_account_the_daemon_still_has_needs_only_a_restart(
        self, world: World, own: FakeSignalCli
    ) -> None:
        bridge_id = await self._bridge(world, own, world.tenant_a)
        own.add_account(ACI_A, NUMBER_A)
        own.next_link = (ACI_A, NUMBER_A)

        started = await world.links.start(
            tenant_id=world.tenant_a,
            user_id=world.admin_a,
            target=OwnConnection(bridge_id=bridge_id),
        )
        await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=started.id)
        assert view.status == "failed"
        assert view.error == (
            "Your daemon already has the Signal account that phone holds, so it "
            "doesn't need linking again. Restart this connection to pick it up."
        )

    async def test_another_account_is_refused_and_left_on_the_daemon(
        self, world: World, own: FakeSignalCli, caplog: pytest.LogCaptureFixture
    ) -> None:
        bridge_id = await self._bridge(world, own, world.tenant_a)
        own.next_link = (ACI_B, NUMBER_B)

        with caplog.at_level(logging.DEBUG):
            started = await world.links.start(
                tenant_id=world.tenant_a,
                user_id=world.admin_a,
                target=OwnConnection(bridge_id=bridge_id),
            )
            await world.settle()

        view = await world.links.read(tenant_id=world.tenant_a, flow_id=started.id)
        assert view.status == "failed"
        assert view.error == (
            f"That phone linked Signal account {NUMBER_B}, but this connection "
            f"uses {NUMBER_A}. Switch left {NUMBER_B} on your daemon; remove it "
            f"there if you don't need it, and link again from the phone that "
            f"holds {NUMBER_A}."
        )
        assert view.bridge_id is None
        assert world.lifecycle.restarted == []
        assert ACI_B in own.accounts
        assert own.sent("deleteLocalAccountData") == []
        (refused,) = [r for r in caplog.records if "was refused" in r.getMessage()]
        assert refused.getMessage() == (
            f"Signal link {started.id} linked account {ACI_B} and was refused "
            "(another_account)"
        )
        for number in (NUMBER_A, NUMBER_B):
            assert number not in caplog.text, "a phone number reached the log"

    async def test_another_workspaces_connection_is_not_found(
        self, world: World, own: FakeSignalCli
    ) -> None:
        theirs = await self._bridge(world, own, world.tenant_b)
        with pytest.raises(LinkNotFound):
            await world.links.start(
                tenant_id=world.tenant_a,
                user_id=world.admin_a,
                target=OwnConnection(bridge_id=theirs),
            )
        assert own.calls == [], "their daemon is never asked"
        assert await world.flows_of(world.tenant_a) == []

    async def test_a_connection_on_the_servers_app_is_refused(
        self, world: World, own: FakeSignalCli
    ) -> None:
        official = await world.shared_bridge(
            world.tenant_a, ACI_A, issued_at=datetime.now(UTC), confirmed=True
        )
        with pytest.raises(LinkRefused, match="uses this server's Signal app"):
            await world.links.start(
                tenant_id=world.tenant_a,
                user_id=world.admin_a,
                target=OwnConnection(bridge_id=official),
            )
        assert own.calls == []
        assert world.fake.calls == []
        assert await world.flows_of(world.tenant_a) == []


class TestAServerWithoutADaemon:
    """Signal offered and no SIGNAL_DAEMON_URL: the server has no app of its
    own and no install service, and a workspace still checks a daemon of its
    own, links a phone to it and gets the account back, through the gateway's
    routes. Nothing sweeps links there, and nothing has to."""

    @pytest.fixture
    def own(self, monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
        return _own_fake(monkeypatch)

    @pytest.fixture
    def links(self, world: World) -> SignalLinks:
        return world.links_for("process-1", server_daemon=False)

    def _gateway(
        self, world: World, links: SignalLinks
    ) -> tuple[dict[str, SignalLinks], SimpleNamespace]:
        lifecycle = SimpleNamespace(
            adapter_class=lambda platform: (
                SignalAdapter if platform == "signal" else None
            ),
            reject_held_claims=world.lifecycle.reject_held_claims,
        )
        return {"signal": links}, lifecycle

    async def test_an_own_daemon_is_checked_linked_and_its_account_handed_back(
        self, world: World, own: FakeSignalCli, links: SignalLinks
    ) -> None:
        device_links, lifecycle = self._gateway(world, links)
        checked = await check_signal_daemon(
            SignalDaemonCheck(daemon_url=OWN_URL, daemon_secret=own.secret),
            None,  # type: ignore[arg-type]
            SimpleNamespace(outbound_policy=PRIVATE),  # type: ignore[arg-type]
            lifecycle,  # type: ignore[arg-type]
        )
        assert checked.accounts == []
        offered = await installable_platforms(
            None,  # type: ignore[arg-type]
            None,
            lifecycle,  # type: ignore[arg-type]
            True,
        )
        assert offered.linkable == [], "the server's own app is not offered"

        own.next_link = (ACI_B, None)
        with tenant_scope(world.tenant_a):
            started = await begin_link(
                "signal",
                LinkStart(
                    own_daemon=OwnDaemonBody(
                        daemon_url=OWN_URL, daemon_secret=own.secret
                    )
                ),
                device_links,
                lifecycle,  # type: ignore[arg-type]
                SimpleNamespace(id=world.admin_a),  # type: ignore[arg-type]
                True,
            )
        await world.settle(links)
        with tenant_scope(world.tenant_a):
            status = await read_link(
                "signal",
                started.id,
                Response(),
                device_links,
                lifecycle,  # type: ignore[arg-type]
                True,
            )

        assert status.status == "linked"
        assert status.account is not None and status.account.aci == ACI_B
        assert status.bridge_id is None
        assert world.fake.calls == []

    async def test_the_servers_own_app_is_refused_in_plain_words(
        self, world: World, links: SignalLinks
    ) -> None:
        device_links, lifecycle = self._gateway(world, links)
        with tenant_scope(world.tenant_a), pytest.raises(HTTPException) as refused:
            await begin_link(
                "signal",
                LinkStart(),
                device_links,
                lifecycle,  # type: ignore[arg-type]
                SimpleNamespace(id=world.admin_a),  # type: ignore[arg-type]
                True,
            )
        assert refused.value.status_code == 422
        assert refused.value.detail == (
            "This server doesn't run a Signal daemon of its own, so it can't link "
            "a phone to Switch's Signal app. Link the phone to your team's own "
            "signal-cli daemon instead."
        )
        assert await world.flows_of(world.tenant_a) == []
        assert world.fake.calls == []

    async def _check(self, world: World, links: SignalLinks, tenant_id: str) -> Any:
        _, lifecycle = self._gateway(world, links)
        with tenant_scope(tenant_id):
            return await check_signal_daemon(
                SignalDaemonCheck(daemon_url=OWN_URL, daemon_secret=None),
                None,  # type: ignore[arg-type]
                SimpleNamespace(outbound_policy=PRIVATE),  # type: ignore[arg-type]
                lifecycle,  # type: ignore[arg-type]
            )

    async def test_a_daemon_another_workspace_connected_is_never_listed(
        self, world: World, links: SignalLinks
    ) -> None:
        theirs = FakeSignalCli(secret=None)
        theirs.add_account(ACI_B, NUMBER_B)
        await world.own_bridge(
            world.tenant_b, account=NUMBER_B, daemon_url=OWN_URL, secret=None
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                daemon_module,
                "guarded_async_client",
                lambda policy, **kwargs: theirs.client(**kwargs),
            )
            with pytest.raises(HTTPException) as refused:
                await self._check(world, links, world.tenant_a)
            assert refused.value.status_code == 422
            assert refused.value.detail == (
                "signal-cli daemon http://127.0.0.1:8080 is already claimed by a "
                "signal bridge on this instance and cannot be shared. This is an "
                "instance-wide limit, not specific to your workspace; an "
                "operator can see which bridge holds it."
            )
            assert theirs.calls == [], "their accounts are never asked for"

    async def test_a_daemon_this_workspace_connected_names_that_connection(
        self, world: World, own: FakeSignalCli, links: SignalLinks
    ) -> None:
        await world.own_bridge(
            world.tenant_a, account=NUMBER_A, daemon_url=OWN_URL, secret=own.secret
        )
        with pytest.raises(HTTPException) as refused:
            await self._check(world, links, world.tenant_a)
        assert refused.value.status_code == 422
        assert refused.value.detail.startswith(
            "'Team Signal' already uses signal-cli daemon http://127.0.0.1:8080 "
            "on this instance, and a workspace can be connected only once."
        )
        assert own.calls == []

    async def test_a_link_whose_process_died_does_not_hold_the_workspace(
        self, world: World, own: FakeSignalCli, links: SignalLinks
    ) -> None:
        daemon = OwnDaemon(daemon_url=OWN_URL, daemon_secret=own.secret)
        own.link_gate = asyncio.Event()
        stale = (
            await links.start(
                tenant_id=world.tenant_a, user_id=world.admin_a, target=daemon
            )
        ).id
        await own.finishing.wait()
        # The process dies holding both: its tasks stop without letting go.
        for task in list(links._tasks):
            task.cancel()
        async with world.harness.owner() as session:
            await session.execute(
                update(MessagingLinkLease).values(
                    holder="gone", expires_at=func.now() - timedelta(seconds=1)
                )
            )
            await session.commit()
        await world.date_flow(stale, timedelta(minutes=5))

        own.link_gate = None
        own.next_link = (ACI_B, None)
        fresh = await world.links_for("process-2", server_daemon=False).start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=daemon
        )

        assert (await world.flow(world.tenant_a, stale)).status == "expired"
        assert (await world.flow(world.tenant_a, fresh.id)).status in (
            "waiting_for_scan",
            "linked",
        )


class TestNewCodeAfterCancelling:
    async def test_it_says_signal_still_holds_the_cancelled_code_and_how_long(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.fake.finishing.wait()
        await world.links.cancel(tenant_id=world.tenant_a, flow_id=flow_id)

        with pytest.raises(LinkBusy) as busy:
            await link(world, world.tenant_a, world.admin_a)

        assert str(busy.value) == (
            "Signal is still waiting for a phone to scan the code you cancelled, "
            "and keeps waiting for up to two minutes after a code is made. A new "
            "code can be made as soon as it stops."
        )
        assert busy.value.reason == "daemon"
        # Until signal-cli gives up on that code, not the lease's next renewal.
        assert 110 <= busy.value.retry_after_seconds <= 126
        world.fake.link_gate.set()
        await world.settle()

    async def test_another_workspaces_link_is_not_called_theirs(
        self, world: World
    ) -> None:
        world.fake.link_gate = asyncio.Event()
        theirs = await link(world, world.tenant_b, world.admin_b)
        await beaten(world, world.tenant_b, theirs)
        with pytest.raises(LinkBusy) as busy:
            await link(world, world.tenant_a, world.admin_a)
        assert str(busy.value) == (
            "The server's Signal daemon is linking a phone for another "
            "workspace, and links one phone at a time. A new code can be made "
            "as soon as it's done."
        )
        # Until signal-cli gives up on their code, not the lease's next renewal.
        assert 100 <= busy.value.retry_after_seconds <= 126
        world.fake.link_gate.set()
        await world.settle()

    async def test_a_start_in_this_workspace_is_not_called_another_workspaces(
        self, world: World
    ) -> None:
        """Another admin of this workspace, or a retried request, took the
        daemon a moment ago and its link is not recorded yet."""
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="not-yet-recorded",
                holder="process-2",
                tenant_id=world.tenant_a,
                ttl=timedelta(seconds=30),
            )
            await session.commit()

        with pytest.raises(LinkBusy) as ours:
            await link(world, world.tenant_a, world.admin_a)
        assert str(ours.value) == (
            "Someone in this workspace is starting a Signal link just now. "
            "Try again in a moment."
        )
        with pytest.raises(LinkBusy, match="for another workspace"):
            await link(world, world.tenant_b, world.admin_b)

    async def test_the_daemons_upkeep_holding_it_is_said_so(self, world: World) -> None:
        async with world.factory() as session:
            assert await world.leases.try_acquire(
                session,
                daemon="server",
                flow_id="upkeep-pass",
                holder=UPKEEP_HOLDER,
                tenant_id=None,
                ttl=timedelta(seconds=30),
            )
            await session.commit()
        with pytest.raises(LinkBusy) as busy:
            await link(world, world.tenant_a, world.admin_a)
        assert str(busy.value) == (
            "Switch is tidying up the server's Signal daemon. Try again in a moment."
        )
        assert busy.value.retry_after_seconds <= 30


class TestStoppingWhileTheConnectionIsMade:
    async def test_the_install_and_its_connection_are_finished_together(
        self, world: World
    ) -> None:
        """Shutdown arriving while the connection is registered: both the
        install and the connection are made and point at each other, never
        an install holding the account with no connection."""
        world.lifecycle.register_gate = asyncio.Event()
        world.fake.next_link = (ACI_A, NUMBER_A)
        flow_id = await link(world, world.tenant_a, world.admin_a)
        await world.lifecycle.registering.wait()

        closing = asyncio.create_task(world.links.aclose())
        await asyncio.sleep(0.05)
        world.lifecycle.register_gate.set()
        await asyncio.wait_for(closing, timeout=10)

        (install,) = await world.active_installs(world.tenant_a)
        assert install.bridge_id is not None
        flow = await world.flow(world.tenant_a, flow_id)
        assert flow.bridge_id == install.bridge_id
        assert len(world.lifecycle.registered) == 1


class TestPruningOnStart:
    async def test_starting_a_link_prunes_this_workspaces_old_ended_links(
        self, world: World
    ) -> None:
        """Where no upkeep runs, starting a link is what prunes: old links
        with no account or on an own daemon go; an official one that linked
        an account stays, since only the upkeep can tell whether that account
        is still on the daemon."""
        old = timedelta(days=4)
        no_account = await world.ended_flow(
            world.tenant_a, None, user_id=world.admin_a, ago=old
        )
        own = await world.ended_flow(
            world.tenant_a, ACI_B, user_id=world.admin_a, mode="own", ago=old
        )
        official = await world.ended_flow(
            world.tenant_a, ACI_C, user_id=world.admin_a, ago=old
        )
        recent = await world.ended_flow(
            world.tenant_a, None, user_id=world.admin_a, ago=timedelta(days=1)
        )
        theirs = await world.ended_flow(
            world.tenant_b, None, user_id=world.admin_b, ago=old
        )

        started = await linked(world, ACI_A)

        kept = {flow.id for flow in await world.flows_of(world.tenant_a)}
        assert kept == {official, recent, started}
        assert no_account not in kept and own not in kept
        assert [flow.id for flow in await world.flows_of(world.tenant_b)] == [theirs]
