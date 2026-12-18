"""`LINKED_PLATFORMS` names the platforms whose installer `installs_by_link`,
so an install linked while the app ran can still be ended once it is off. A
platform in one and not the other is a disconnect that stalls with its app
turned off."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterator

import switch_core.bridges.collaboration as collaboration
from switch_core.bridges.collaboration.install import (
    LINKED_PLATFORMS,
    MessagingAppInstaller,
)


def _subclasses(cls: type[MessagingAppInstaller]) -> Iterator[type]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def _installers() -> list[type[MessagingAppInstaller]]:
    for info in pkgutil.walk_packages(
        collaboration.__path__, collaboration.__name__ + "."
    ):
        importlib.import_module(info.name)
    return [
        cls
        for cls in _subclasses(MessagingAppInstaller)
        if cls.__module__.startswith(collaboration.__name__ + ".")
    ]


def test_linked_platforms_are_those_whose_installer_installs_by_link() -> None:
    installers = _installers()

    assert "signal" in {cls.platform for cls in installers}
    assert {cls.platform for cls in installers if cls.installs_by_link} == (
        LINKED_PLATFORMS
    )
