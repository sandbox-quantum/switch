"""Turning the distributed Teams app on at startup, and off at shutdown."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable
from typing import Any

import pytest

from switch_core import main as main_module
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.install import MessagingInstallerRegistry
from switch_core.bridges.collaboration.teams.install import TeamsAppInstaller
from switch_core.bridges.collaboration.teams.shared_app import TeamsSharedApp
from switch_core.main import _distributed_teams_app, _shutdown
from tests.switch_core.test_config_teams_app import _APP, _config


class _Lifecycle:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.starting_listeners: list[Callable[[PlatformAdapter], None]] = []

    def add_bridge_starting_listener(
        self, listener: Callable[[PlatformAdapter], None]
    ) -> None:
        self.starting_listeners.append(listener)

    async def stop_all(self) -> None:
        self.calls.append("bridges stopped")


def test_a_deployment_without_the_app_offers_no_teams_install() -> None:
    installers = MessagingInstallerRegistry()
    lifecycle = _Lifecycle([])

    app = _distributed_teams_app(_config(), installers, lifecycle)  # type: ignore[arg-type]

    assert app is None
    assert "teams" not in installers.platforms()
    assert lifecycle.starting_listeners == []


async def test_a_configured_deployment_offers_the_install_and_hands_bridges_the_app() -> (
    None
):
    installers = MessagingInstallerRegistry()
    lifecycle = _Lifecycle([])

    app = _distributed_teams_app(_config(**_APP), installers, lifecycle)  # type: ignore[arg-type]

    assert isinstance(app, TeamsSharedApp)
    installer = installers.get("teams")
    assert isinstance(installer, TeamsAppInstaller)
    assert installer.package.manifest_id == _APP["teams_app_client_id"]
    assert lifecycle.starting_listeners == [app.attach_if_teams]
    await app.aclose()


async def test_the_apps_client_is_closed_only_after_the_bridges_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every bridge on the app borrows its HTTP client until it stops."""
    calls: list[str] = []

    class _Stoppable:
        def __init__(self, name: str) -> None:
            self._name = name

        async def stop_all(self) -> None:
            calls.append(f"{self._name} stopped")

        async def close(self) -> None:
            calls.append(f"{self._name} closed")

    class _TeamsApp:
        async def aclose(self) -> None:
            calls.append("teams app closed")

    class _Controllers:
        def begin_shutdown(self) -> None:
            calls.append("controllers told")

    async def released() -> None:
        # What `main` releases first: the work this process owns, handed
        # over, then its connections and its lease.
        calls.append("owned work handed over")

    class _Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise _Exited

    async def no_grace(seconds: float) -> None:
        return None

    monkeypatch.setattr(main_module.os, "_exit", fake_exit)
    monkeypatch.setattr(main_module.asyncio, "sleep", no_grace)
    server: Any = type("Server", (), {"should_exit": False})()

    with pytest.raises(_Exited):
        await _shutdown(
            server=server,
            begin_draining=lambda: None,
            release=released,
            drain_seconds=0.0,
            controllers=_Controllers(),  # type: ignore[arg-type]
            client_lifecycle=_Stoppable("clients"),  # type: ignore[arg-type]
            collab_lifecycle=_Lifecycle(calls),  # type: ignore[arg-type]
            provisioning=_Stoppable("provisioning"),  # type: ignore[arg-type]
            discord_gateway=None,
            teams_app=_TeamsApp(),  # type: ignore[arg-type]
            telegram_app=None,
            telegram_app_task=None,
            signal_links=None,
            signal_installer=None,
        )

    assert calls.index("bridges stopped") < calls.index("teams app closed")
    # The work this process owns is handed over before anything it runs is
    # stopped, so the other processes take it over at once.
    assert calls.index("owned work handed over") < calls.index("bridges stopped")
    assert server.should_exit is True


async def test_the_package_carries_the_environments_app_name_and_partner_id() -> None:
    installers = MessagingInstallerRegistry()

    app = _distributed_teams_app(
        _config(
            **_APP, teams_app_name="Switch Rooms (dev)", teams_app_partner_id="1234567"
        ),
        installers,
        _Lifecycle([]),  # type: ignore[arg-type]
    )

    installer = installers.get("teams")
    assert isinstance(installer, TeamsAppInstaller)
    manifest = json.loads(
        zipfile.ZipFile(io.BytesIO(installer.package.archive)).read("manifest.json")
    )
    assert manifest["name"]["short"] == "Switch Rooms (dev)"
    assert manifest["developer"]["mpnId"] == "1234567"
    assert app is not None
    await app.aclose()


async def test_shutdown_drains_before_it_closes_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness fails first, and with several replicas the process keeps
    serving, still owning its work and its lease, for the drain window while
    the Service moves its traffic elsewhere. Only then is the lease released,
    and the sockets close right after it: once the lease reads stopped, every
    other process counts this one's agent and controller connections as gone,
    so a socket left open past it is an agent that reads offline while it is
    still connected here."""
    calls: list[str] = []

    class _Stoppable:
        def __init__(self, name: str) -> None:
            self._name = name

        async def stop_all(self) -> None:
            calls.append(f"{self._name} stopped")

        async def close(self) -> None:
            calls.append(f"{self._name} closed")

    class _Controllers:
        def begin_shutdown(self) -> None:
            calls.append("controllers told")

    class _Server:
        def __setattr__(self, name: str, value: object) -> None:
            if name == "should_exit" and value:
                calls.append("sockets closing")
            object.__setattr__(self, name, value)

    class _Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise _Exited

    async def sleep(seconds: float) -> None:
        calls.append(f"slept {seconds:g}")

    async def release() -> None:
        calls.append("lease released")

    monkeypatch.setattr(main_module.os, "_exit", fake_exit)
    monkeypatch.setattr(main_module.asyncio, "sleep", sleep)

    with pytest.raises(_Exited):
        await _shutdown(
            server=_Server(),  # type: ignore[arg-type]
            begin_draining=lambda: calls.append("not ready"),
            release=release,
            drain_seconds=5.0,
            controllers=_Controllers(),  # type: ignore[arg-type]
            client_lifecycle=_Stoppable("clients"),  # type: ignore[arg-type]
            collab_lifecycle=_Lifecycle(calls),  # type: ignore[arg-type]
            provisioning=_Stoppable("provisioning"),  # type: ignore[arg-type]
            discord_gateway=None,
            teams_app=None,
            telegram_app=None,
            telegram_app_task=None,
            signal_links=None,
            signal_installer=None,
        )

    assert calls[:5] == [
        "not ready",
        "controllers told",
        "slept 5",
        "lease released",
        "sockets closing",
    ]


async def test_the_signal_daemons_client_is_closed_after_the_links_and_bridges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The links let go of their leases first, and every Signal bridge and
    link borrows the daemon's client until it stops, so that client closes
    last of the three."""
    calls: list[str] = []

    class _Stoppable:
        def __init__(self, name: str) -> None:
            self._name = name

        async def stop_all(self) -> None:
            calls.append(f"{self._name} stopped")

        async def close(self) -> None:
            calls.append(f"{self._name} closed")

    class _Controllers:
        def begin_shutdown(self) -> None:
            pass

    class _SignalLinks:
        async def aclose(self) -> None:
            calls.append("signal links closed")

    class _SignalDaemon:
        async def aclose(self) -> None:
            calls.append("signal daemon closed")

    class _SignalInstaller:
        daemon = _SignalDaemon()

    class _Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        raise _Exited

    async def no_grace(seconds: float) -> None:
        return None

    async def released() -> None:
        calls.append("owned work handed over")

    monkeypatch.setattr(main_module.os, "_exit", fake_exit)
    monkeypatch.setattr(main_module.asyncio, "sleep", no_grace)
    server: Any = type("Server", (), {"should_exit": False})()

    with pytest.raises(_Exited):
        await _shutdown(
            server=server,
            begin_draining=lambda: None,
            release=released,
            drain_seconds=0.0,
            controllers=_Controllers(),  # type: ignore[arg-type]
            client_lifecycle=_Stoppable("clients"),  # type: ignore[arg-type]
            collab_lifecycle=_Lifecycle(calls),  # type: ignore[arg-type]
            provisioning=_Stoppable("provisioning"),  # type: ignore[arg-type]
            discord_gateway=None,
            teams_app=None,
            telegram_app=None,
            telegram_app_task=None,
            signal_links=_SignalLinks(),  # type: ignore[arg-type]
            signal_installer=_SignalInstaller(),  # type: ignore[arg-type]
        )

    assert calls.index("owned work handed over") < calls.index("bridges stopped")
    assert calls.index("bridges stopped") < calls.index("signal daemon closed")
    assert calls.index("signal links closed") < calls.index("signal daemon closed")
