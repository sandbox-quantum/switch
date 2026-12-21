"""The install service is built wherever this server has an app to install
with, and also where Signal is offered without the server's own daemon: an
install linked while that daemon ran is still listed, and an admin must be
able to disconnect it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from switch_core.bridges.collaboration.install import MessagingInstallerRegistry
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.platforms import register_platforms
from switch_core.feature_flags import (
    ADDITIONAL_MESSAGING_PLATFORMS,
    SIGNAL_MESSAGING,
    ZULIP_MESSAGING,
)
from switch_core.main import _offers_installs
from tests.ownership import SoleOwner


def _lifecycle(*, signal: bool) -> CollaborationBridgeLifecycleService:
    lifecycle = CollaborationBridgeLifecycleService(
        bridge_store=MagicMock(),
        external_user_store=MagicMock(),
        bridge_message_map_store=MagicMock(),
        room_store=MagicMock(),
        agent_store=MagicMock(),
        client_store=MagicMock(),
        client_lifecycle=MagicMock(),
        room_service=MagicMock(),
        provisioning=MagicMock(),
        session_factory=MagicMock(),
        config=MagicMock(),
        client_factory=MagicMock(),
        session_activity_listener=MagicMock(),
        session_activity_service=MagicMock(),
        connections=MagicMock(),
        ownership=SoleOwner(),
        cursor_writer=SoleOwner.cursor_writer(MagicMock()),
    )
    register_platforms(
        lifecycle,
        {
            ADDITIONAL_MESSAGING_PLATFORMS: False,
            ZULIP_MESSAGING: False,
            SIGNAL_MESSAGING: signal,
        },
    )
    return lifecycle


def test_signal_offered_without_its_app_still_gets_installs() -> None:
    assert _offers_installs(MessagingInstallerRegistry(), _lifecycle(signal=True))


def test_no_app_and_no_linked_platform_gets_none() -> None:
    assert not _offers_installs(MessagingInstallerRegistry(), _lifecycle(signal=False))


def test_an_app_to_install_with_gets_installs() -> None:
    installers = MessagingInstallerRegistry()
    installers.register(SimpleNamespace(platform="slack"))  # type: ignore[arg-type]

    assert _offers_installs(installers, _lifecycle(signal=False))
