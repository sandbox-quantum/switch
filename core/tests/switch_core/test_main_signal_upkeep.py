"""The Signal upkeep runs wherever phones are linked or the server runs a
daemon of its own, Signal offered or not: the accounts already on the daemon
still need their health checked and the unconfirmed ones deleted. A daemon
with Signal not offered is one no workspace can connect to, and says so."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.main import _signal_upkeep

_FACTORY: Any = object()
_LINKS: Any = SimpleNamespace()


def _installer() -> Any:
    return SimpleNamespace(daemon=object())


def test_a_daemon_with_signal_not_offered_still_gets_its_upkeep_and_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    installer = _installer()
    caplog.set_level(logging.WARNING, logger="switch_core.main")

    upkeep = _signal_upkeep(links=None, installer=installer, session_factory=_FACTORY)

    assert upkeep is not None
    assert upkeep._daemon is installer.daemon
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "SIGNAL_DAEMON_URL is set" in warning.getMessage()
    assert "signal_messaging" in warning.getMessage()


def test_signal_offered_with_a_daemon_is_not_warned_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    installer = _installer()
    caplog.set_level(logging.WARNING, logger="switch_core.main")

    upkeep = _signal_upkeep(
        links=_LINKS,
        installer=installer,
        session_factory=_FACTORY,
    )

    assert upkeep is not None and upkeep._daemon is installer.daemon
    assert caplog.records == []


def test_links_without_a_daemon_get_an_upkeep_that_only_tidies_links(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="switch_core.main")

    upkeep = _signal_upkeep(
        links=_LINKS,
        installer=None,
        session_factory=_FACTORY,
    )

    assert upkeep is not None and upkeep._daemon is None
    assert caplog.records == []


def test_no_signal_at_all_gets_none() -> None:
    assert _signal_upkeep(links=None, installer=None, session_factory=_FACTORY) is None
