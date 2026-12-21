"""Turning the shared Google Chat app on at startup."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.main import _shared_google_chat_app
from tests.switch_core.test_config_google_chat_app import _APP, _ORIGIN, _config


class _Lifecycle:
    def __init__(self) -> None:
        self.starting_listeners: list[Callable[[PlatformAdapter], None]] = []
        self.reserved: dict[str, str] = {}

    def add_bridge_starting_listener(
        self, listener: Callable[[PlatformAdapter], None]
    ) -> None:
        self.starting_listeners.append(listener)

    def reserve_resource(self, resource: str, holder: str) -> None:
        self.reserved[resource] = holder


def _start(config: Any, lifecycle: _Lifecycle) -> Any:
    return _shared_google_chat_app(config, object(), lifecycle)  # type: ignore[arg-type]


def test_a_deployment_without_the_app_has_no_shared_google_chat_app() -> None:
    lifecycle = _Lifecycle()

    assert _start(_config(), lifecycle) is None
    assert lifecycle.starting_listeners == []
    assert lifecycle.reserved == {}


def test_every_starting_bridge_on_the_shared_app_is_handed_its_sign_in() -> None:
    lifecycle = _Lifecycle()
    app = _start(_config(**_APP, messaging_public_url=_ORIGIN), lifecycle)

    bridge = GoogleChatAdapter(
        GoogleChatConnectionConfig(event_delivery="shared", customer_id="C03g7vnki")
    )
    for listener in lifecycle.starting_listeners:
        listener(bridge)

    assert bridge.auth_manager is app.connection.auth_manager


def test_no_bridge_on_its_own_app_can_pull_the_shared_apps_subscription() -> None:
    """It would take some of every organisation's events."""
    lifecycle = _Lifecycle()
    _start(_config(**_APP, messaging_public_url=_ORIGIN), lifecycle)

    own_app_naming_it = GoogleChatAdapter.exclusive_resource(
        {
            "project_id": _APP["google_chat_app_project_id"],
            "subscription_id": _APP["google_chat_app_subscription_id"],
        }
    )
    assert lifecycle.reserved == {own_app_naming_it: "the shared Google Chat app"}
