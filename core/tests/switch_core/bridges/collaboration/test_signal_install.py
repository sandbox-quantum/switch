"""The official Signal app's installer: releasing an account, the start
guard's account, the shared daemon handed to each bridge, and disconnecting
through the install service, and the own-daemon check the guided form asks.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from switch_core.bridges.collaboration import install_service as install_service_module
from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import (
    MessagingInstallerRegistry,
    MessagingInstallService,
)
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal import install as signal_install_module
from switch_core.bridges.collaboration.signal.adapter import (
    SignalAdapter,
    SignalConnectionConfig,
)
from switch_core.bridges.collaboration.signal.install import SignalInstaller
from switch_core.config import SwitchConfig
from switch_core.db.models import MessagingDaemonAccount
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.messaging_link_lease_store import SERVER_DAEMON
from switch_core.gateway.collaborations import check_signal_daemon
from switch_core.gateway.schemas import SignalDaemonCheck
from switch_core.outbound import OutboundPolicy
from switch_core.purge_organization import messaging_installers
from tests.conftest import RLSHarness

from .signal_fakes import FakeSignalCli
from .signal_world import ACI_A, ACI_B, KEYRING, NUMBER_A, PRIVATE, World, make_world

_SIGNAL_DOCS = (
    Path(__file__).resolve().parents[5] / "docs/messaging-platforms/signal.md"
)

#: What signal-cli 0.14.11 answers `deleteLocalAccountData` for an account
#: whose files it could not load.
_COULD_NOT_LOAD = (-32602, "Failed to load the given account", None)


@pytest.fixture
def fake() -> FakeSignalCli:
    return FakeSignalCli()


async def _daemon_row(world: World, aci: str) -> MessagingDaemonAccount | None:
    async with world.factory() as session:
        return await session.get(MessagingDaemonAccount, (SERVER_DAEMON, aci))


def installer(fake: FakeSignalCli) -> SignalInstaller:
    return SignalInstaller(
        daemon=fake.daemon(),
        session_factory=None,  # type: ignore[arg-type]
        installs=MessagingInstallStore(),
    )


class TestRelease:
    async def test_it_deletes_the_daemons_copy_even_while_registered(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        fake.add_account(ACI_A, NUMBER_A)
        assert await world.installer.release(external_workspace_id=ACI_A) is None
        assert fake.sent("deleteLocalAccountData") == [
            {"ignoreRegistered": True, "account": ACI_A}
        ]
        assert ACI_A not in fake.accounts
        assert await _daemon_row(world, ACI_A) is None, "nothing left to delete"

    async def test_releasing_twice_is_done_once(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        fake.add_account(ACI_A, NUMBER_A)
        fake.add_account(ACI_B, None)
        app = (await make_world(rls_harness, fake)).installer
        await app.release(external_workspace_id=ACI_A)
        await app.release(external_workspace_id=ACI_A)
        assert ACI_A not in fake.accounts
        assert ACI_B in fake.accounts, "never another account in its place"

    async def test_one_the_daemon_could_not_load_is_left_to_delete_on_sight(
        self,
        rls_harness: RLSHarness,
        fake: FakeSignalCli,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """signal-cli could not open the account's files to delete them, and
        doesn't hold it: nothing was deleted. The disconnect goes ahead and
        says so, the operator is warned by ACI alone and sent first to
        removing the files by hand, and the account is kept for the upkeep
        to delete."""
        world = await make_world(rls_harness, fake)
        fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
        caplog.set_level(logging.WARNING, logger=signal_install_module.__name__)

        left = await world.installer.release(external_workspace_id=ACI_A)

        assert left is not None and "may still be on the daemon" in left
        assert "Switch or the server's operator deletes it" in left
        row = await _daemon_row(world, ACI_A)
        assert row is not None and row.delete_on_sight_since is not None
        assert row.linked_at is not None, "Switch's, for the sweep"
        [warning] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and ACI_A in record.getMessage()
        ]
        assert NUMBER_A not in warning
        sections = re.findall(r"'([A-Z][^']+)'", warning)
        assert sections == [
            "A corrupt account stops the daemon",
            "An account missing from the daemon",
        ], warning
        for section in sections:
            assert f"\n### {section}\n" in _SIGNAL_DOCS.read_text()

    async def test_a_refusal_keeps_the_disconnect_from_succeeding(
        self, fake: FakeSignalCli
    ) -> None:
        fake.add_account(ACI_A, NUMBER_A)
        fake.answer("deleteLocalAccountData", error=(-1, "Disk full", None))
        with pytest.raises(MessagingInstallError, match="disconnect again"):
            await installer(fake).release(external_workspace_id=ACI_A)
        assert ACI_A in fake.accounts

    async def test_an_unreachable_daemon_keeps_it_too(
        self, fake: FakeSignalCli
    ) -> None:
        fake.unreachable = True
        with pytest.raises(MessagingInstallError, match="could not be reached"):
            await installer(fake).release(external_workspace_id=ACI_A)


class TestTheBridgesAccount:
    def test_a_shared_bridge_starts_only_for_its_accounts_install(
        self, fake: FakeSignalCli
    ) -> None:
        app = installer(fake)
        assert (
            app.workspace_of_bridge(
                {"event_delivery": "shared", "account": ACI_A.upper()}
            )
            == ACI_A
        )
        assert app.workspace_of_bridge({"event_delivery": "own_connection"}) is None
        with pytest.raises(MessagingInstallError):
            app.workspace_of_bridge({"event_delivery": "shared", "account": NUMBER_A})

    def test_only_a_shared_bridge_is_handed_the_daemon(
        self, fake: FakeSignalCli
    ) -> None:
        app = installer(fake)
        shared = SignalAdapter(
            config=SignalConnectionConfig.model_validate(
                {"event_delivery": "shared", "account": ACI_A, "number": None}
            )
        )
        own = SignalAdapter(
            config=SignalConnectionConfig.model_validate(
                {
                    "event_delivery": "own_connection",
                    "daemon_url": "http://127.0.0.1:8080",
                    "daemon_secret": None,
                    "account": NUMBER_A,
                }
            )
        )
        app.attach_if_shared(shared)
        app.attach_if_shared(own)
        assert shared._daemon is app.daemon
        assert shared._relink_check is not None
        assert shared._install_check is not None
        assert own._daemon is None
        assert own._install_check is None


class TestWhoHoldsTheAccount:
    """What a running shared bridge asks before it opens its account's
    stream or deletes the account: whether its own install still holds it."""

    async def test_its_own_install_while_that_points_at_it_or_at_none_yet(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        bridge_a = await _bridge(world, world.tenant_a, ACI_A)
        await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge_a
        )
        await world.install(world.tenant_b, ACI_B, user_id=world.admin_b)
        bridge_b = await _bridge(world, world.tenant_b, ACI_B)
        holder_of = world.installer.holder_of

        assert await holder_of(world.tenant_a, ACI_A.upper(), bridge_a) == (
            "this_connection"
        )
        assert await holder_of(world.tenant_b, ACI_B, bridge_b) == "this_connection"

    async def test_another_connection_once_the_install_points_elsewhere(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        old = await _bridge(world, world.tenant_a, ACI_A)
        new = await _bridge(world, world.tenant_a, ACI_A)
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=new)
        holder_of = world.installer.holder_of

        assert await holder_of(world.tenant_a, ACI_A, old) == "another_connection"
        assert await holder_of(world.tenant_b, ACI_A, old) == ("another_connection"), (
            "another workspace's install of the account"
        )

    async def test_with_no_bridge_yet_only_the_one_made_for_the_install(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        """While the install flow registers the install's connection, a
        connection an earlier install left on the same account, still
        running because removing it failed, must not take the account: it
        would read it beside the new one, and delete it when removed."""
        world = await make_world(rls_harness, fake)
        leftover = await _bridge(world, world.tenant_a, ACI_A)
        await world.install(world.tenant_a, ACI_A, user_id=world.admin_a)
        holder_of = world.installer.holder_of

        assert await holder_of(world.tenant_a, ACI_A, leftover) == (
            "another_connection"
        )

        made = await _bridge(world, world.tenant_a, ACI_A)

        assert await holder_of(world.tenant_a, ACI_A, made) == "this_connection"
        assert await holder_of(world.tenant_a, ACI_A, leftover) == (
            "another_connection"
        )

    async def test_nobody_once_the_install_has_ended(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        bridge = await _bridge(world, world.tenant_a, ACI_A)
        install_id = await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge
        )
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.end(
                session, install_id=install_id, status="disconnected"
            )
            await session.commit()

        assert await world.installer.holder_of(world.tenant_a, ACI_A, bridge) == (
            "nobody"
        )

    async def test_deleting_while_the_daemon_could_not_delete_it(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        """The disconnect ended the install, but the daemon couldn't open the
        account's files to delete them: the account, and everyone on it, is
        still there, which a leftover connection's erasure must not take
        for gone."""
        world = await make_world(rls_harness, fake)
        bridge = await _bridge(world, world.tenant_a, ACI_A)
        install_id = await world.install(
            world.tenant_a, ACI_A, user_id=world.admin_a, bridge_id=bridge
        )
        fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)
        await world.installer.release(external_workspace_id=ACI_A)
        async with tenant_session(world.factory, world.tenant_a) as session:
            await world.installs.end(
                session, install_id=install_id, status="disconnected"
            )
            await session.commit()

        assert await world.installer.holder_of(world.tenant_a, ACI_A, bridge) == (
            "deleting"
        )
        assert await world.installer.holder_of(world.tenant_b, ACI_A, bridge) == (
            "deleting"
        )


async def _bridge(world: World, tenant_id: str, aci: str) -> str:
    return await world.shared_bridge(
        tenant_id, aci, issued_at=datetime.now(UTC), confirmed=True
    )


class TestDisconnecting:
    async def test_disconnecting_deletes_the_account_with_its_bridge_running(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        """A bridge letting go as it is removed is only logged when it
        fails, so the installer deletes the account first and a failure
        refuses the disconnect."""
        world = await make_world(rls_harness, fake)
        fake.next_link = (ACI_A, NUMBER_A)
        await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.settle()
        (install,) = await world.active_installs(world.tenant_a)
        service = _service(world, _registered(world))

        fake.answer("deleteLocalAccountData", error=(-1, "Disk full", None))
        with pytest.raises(MessagingInstallError):
            await service.disconnect(tenant_id=world.tenant_a, install_id=install.id)
        assert [i.id for i in await world.active_installs(world.tenant_a)] == [
            install.id
        ]

        ended = await service.disconnect(
            tenant_id=world.tenant_a, install_id=install.id
        )

        assert ended.install.status == "disconnected"
        assert ended.left_behind is None
        assert ACI_A not in fake.accounts
        assert world.lifecycle.removed == [install.bridge_id]

    async def test_disconnecting_one_the_daemon_could_not_load_says_so(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        """The install ends, since the upkeep deletes the account later, but
        the admin isn't told it was deleted."""
        world = await make_world(rls_harness, fake)
        fake.next_link = (ACI_A, NUMBER_A)
        await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.settle()
        (install,) = await world.active_installs(world.tenant_a)
        service = _service(world, _registered(world))
        fake.accounts.pop(ACI_A)
        fake.answer("deleteLocalAccountData", error=_COULD_NOT_LOAD)

        ended = await service.disconnect(
            tenant_id=world.tenant_a, install_id=install.id
        )

        assert ended.install.status == "disconnected"
        assert "may still be on the daemon" in (ended.left_behind or "")
        assert world.lifecycle.removed == [install.bridge_id]

    async def test_with_the_app_turned_off_it_ends_and_says_what_stays(
        self,
        rls_harness: RLSHarness,
        fake: FakeSignalCli,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The operator turned the official app off after the workspace
        linked: the install still ends and its connection goes, and the
        admin is told the old daemon keeps its copy of the account."""
        world = await make_world(rls_harness, fake)
        fake.next_link = (ACI_A, NUMBER_A)
        await world.links.start(
            tenant_id=world.tenant_a, user_id=world.admin_a, target=None
        )
        await world.settle()
        (install,) = await world.active_installs(world.tenant_a)
        service = _service(world, MessagingInstallerRegistry())

        with caplog.at_level(logging.WARNING, logger=install_service_module.__name__):
            ended = await service.disconnect(
                tenant_id=world.tenant_a, install_id=install.id
            )

        assert ended.install.status == "disconnected"
        assert world.lifecycle.removed == [install.bridge_id]
        assert ACI_A in fake.accounts
        assert fake.sent("deleteLocalAccountData") == []
        assert "was not deleted" in (ended.left_behind or "")
        assert any(
            "without its app" in record.getMessage() for record in caplog.records
        )

    async def test_another_platform_without_its_app_is_still_refused(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        install_id = await world.install(world.tenant_a, "T0001", user_id=world.admin_a)
        async with tenant_session(world.factory, world.tenant_a) as session:
            install = await world.installs.get(session, install_id=install_id)
            install.platform = "slack"
            await session.commit()
        service = _service(world, MessagingInstallerRegistry())

        with pytest.raises(MessagingInstallError, match="no slack app"):
            await service.disconnect(tenant_id=world.tenant_a, install_id=install_id)
        assert (
            install_service_module.left_behind(MessagingInstallerRegistry(), "slack")
            is None
        )
        assert (await world.install_row(world.tenant_a, install_id)).status == (
            "active"
        )

    async def test_a_link_platform_has_no_sign_in(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        with pytest.raises(MessagingInstallError, match="linking a phone"):
            await _service(world, _registered(world)).begin(
                None,  # type: ignore[arg-type]
                platform="signal",
                user_id=world.admin_a,
            )


def _registered(world: World) -> MessagingInstallerRegistry:
    installers = MessagingInstallerRegistry()
    installers.register(world.installer)
    return installers


def _service(
    world: World, installers: MessagingInstallerRegistry
) -> MessagingInstallService:
    service = MessagingInstallService(
        session_factory=world.factory,
        store=MessagingInstallStore(),
        receipts=MessagingEventReceiptStore(),
        installers=installers,
        lifecycle=world.lifecycle,  # type: ignore[arg-type]
        public_origin=None,
        keyring=KEYRING,
    )
    return service


class TestOwnDaemonCheck:
    """`POST /gateway/collaborations/setup/signal/check`: the version and
    accounts, or what to fix, in words."""

    @pytest.fixture
    def own(self, monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
        own = FakeSignalCli()
        own.add_account(ACI_A, NUMBER_A)
        own.add_account(ACI_B, None)
        monkeypatch.setattr(
            daemon_module,
            "guarded_async_client",
            lambda policy, **kwargs: own.client(**kwargs),
        )
        return own

    async def _check(
        self,
        url: str,
        secret: str | None,
        *,
        policy: OutboundPolicy = PRIVATE,
        offered: bool = True,
    ) -> Any:
        async def unclaimed(bridge_type: str, **claims: Any) -> None:
            """No connection claims any daemon here."""

        lifecycle = SimpleNamespace(
            adapter_class=lambda platform: SignalAdapter if offered else None,
            reject_held_claims=unclaimed,
        )
        return await check_signal_daemon(
            SignalDaemonCheck(daemon_url=url, daemon_secret=secret),
            None,  # type: ignore[arg-type]
            SimpleNamespace(outbound_policy=policy),  # type: ignore[arg-type]
            lifecycle,  # type: ignore[arg-type]
        )

    async def test_a_good_daemon_lists_its_accounts(self, own: FakeSignalCli) -> None:
        checked = await self._check("http://127.0.0.1:8080/", own.secret)
        assert checked.version == "0.14.11"
        assert sorted((a.aci, a.number) for a in checked.accounts) == [
            (ACI_A, NUMBER_A),
            (ACI_B, None),
        ]

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"secret": "wrong"}, "refused the secret"),
            ({"host_rule": True}, "Host rule"),
            ({"version": "0.14.10"}, r"0\.14\.11 or later"),
            ({"multi_account": False}, "started for one account"),
            ({"unreachable": True}, "Could not reach"),
        ],
        ids=["secret", "host-rule", "too-old", "single-account", "unreachable"],
    )
    async def test_each_refusal_says_what_to_fix(
        self, own: FakeSignalCli, change: dict[str, object], reason: str
    ) -> None:
        secret = str(change.pop("secret", own.secret))
        for name, value in change.items():
            setattr(own, name, value)
        with pytest.raises(HTTPException) as refused:
            await self._check("http://127.0.0.1:8080", secret)
        assert refused.value.status_code == 422
        assert re.search(reason, refused.value.detail)

    async def test_an_address_the_server_will_not_reach(
        self, own: FakeSignalCli
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._check(
                "http://127.0.0.1:8080", own.secret, policy=OutboundPolicy.parse("")
            )
        assert refused.value.status_code == 422
        assert "won't connect" in refused.value.detail

    @pytest.mark.parametrize(
        "url", ["", "   ", "ftp://signal.example.test", "http://127.0.0.1:8080/api/v1"]
    )
    async def test_an_address_that_is_not_one(
        self, own: FakeSignalCli, url: str
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._check(url, own.secret)
        assert refused.value.status_code == 422

    async def test_not_offered_while_signal_is_off(self, own: FakeSignalCli) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._check("http://127.0.0.1:8080", own.secret, offered=False)
        assert refused.value.status_code == 404


class TestTheServersApp:
    """A server offers the official app, and its purge releases accounts,
    exactly when it has a daemon; and a server whose only app is Signal
    needs no public address, since nothing redirects to it."""

    @staticmethod
    def _config(**overrides: object) -> SwitchConfig:
        return SwitchConfig(  # type: ignore[arg-type]
            db_host="db",
            db_port="5432",
            db_user="postgres",
            db_password="pw",
            db_name="switch",
            id_server_name="switch.local",
            agent_registration_token="token",
            secret_keys="test:" + "x" * 40,
            gateway_admin_email="admin@example.com",
            gateway_admin_password="pw",
            **overrides,
        )

    async def test_the_purge_releases_signal_accounts_where_there_is_a_daemon(
        self,
    ) -> None:
        config = self._config(
            signal_daemon_url="http://signal-daemon.test:8080",
            signal_daemon_secret="s" * 40,
        )
        assert config.messaging_public_url is None
        try:
            registry = await messaging_installers(config, None)  # type: ignore[arg-type]
            installer = registry.get("signal")
            assert isinstance(installer, SignalInstaller)
            assert installer.installs_by_link
            await installer.daemon.aclose()
        finally:
            daemon_module._server_daemons.clear()

    async def test_no_daemon_no_signal(self) -> None:
        registry = await messaging_installers(self._config(), None)  # type: ignore[arg-type]
        assert "signal" not in registry.platforms()

    async def test_a_sign_in_install_still_needs_the_public_address(
        self, rls_harness: RLSHarness, fake: FakeSignalCli
    ) -> None:
        world = await make_world(rls_harness, fake)
        service = _service(world, _registered(world))
        with pytest.raises(MessagingInstallError):
            service._redirect_uri("slack")
