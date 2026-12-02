"""Decision routing's settings: the `decision_routing` flag, the server
default decision service's endpoint, key and timeout, whether workspaces may
use their own endpoint (not on Switch Cloud), how long a decision may wait,
the breaker in front of the decision service, and the server's default
routing mode."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from switch_core.config import SwitchConfig, deprecated_env_names
from switch_core.decision.gate import DecisionGate
from switch_core.decision.routing import RoutingMode
from switch_core.decision.setup import build_decision_client
from switch_core.feature_flags import (
    DECISION_ROUTING,
    FOLLOW_THE_CONVERSATION,
    SWITCH_CLOUD,
)

_BASE_KWARGS = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_password="pw",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
    gateway_admin_password="pw",
)

_BOTH = f"{FOLLOW_THE_CONVERSATION},{DECISION_ROUTING}"

# The client reads no settings until it decides, which these tests never do.
_NO_DB: Any = None


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "FEATURE_FLAGS_ENABLED",
        "DECISION_ENDPOINT_URL",
        "DECISION_API_KEY",
        "DECISION_TIMEOUT_SECONDS",
        "DECISION_PENDING_MAX_AGE_SECONDS",
        "DECISION_AUTO_ROUTE_DEFAULT_ON",
        "DECISION_BREAKER_FAILURES",
        "DECISION_BREAKER_COOLOFF_S",
        "DECISION_DEFAULT_ROUTING",
    ):
        monkeypatch.delenv(name, raising=False)


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE_KWARGS, **overrides})  # type: ignore[arg-type]


def test_off_by_default_with_nothing_configured() -> None:
    config = _config()

    assert not config.decision_routing_enabled
    assert config.decision_endpoint_url is None
    assert config.decision_api_key is None
    # The decision service's own deadline (6 s by default) plus about a
    # second for the queue and the network.
    assert config.decision_timeout_seconds == 7.0
    assert config.decision_breaker_failures == 5
    assert config.decision_breaker_cooloff_s == 300.0
    assert config.decision_pending_max_age_seconds == 120
    assert config.decision_sweep_concurrency == 4
    assert config.decision_default_routing is None
    assert config.decision_auto_route_default_on is None
    # Auto-route could not act on a server without decision routing.
    assert config.default_routing is RoutingMode.FOLLOW_UPS
    client = build_decision_client(config, _NO_DB, None)
    assert client.availability.enabled is False
    assert client.availability.default_routing is RoutingMode.FOLLOW_UPS
    assert client.server.configured is False
    assert client.server.endpoint_allowed is True


class TestTheDefaultRouting:
    def test_auto_route_by_default_with_decision_routing(self) -> None:
        config = _config(feature_flags_enabled=_BOTH)

        assert config.default_routing is RoutingMode.AUTO_ROUTE
        client = build_decision_client(config, _NO_DB, None)
        assert client.availability.default_routing is RoutingMode.AUTO_ROUTE
        assert deprecated_env_names() == []

    @pytest.mark.parametrize("mode", ["auto_route", "follow_ups", "mentions_only"])
    def test_each_default_mode(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        monkeypatch.setenv("DECISION_DEFAULT_ROUTING", mode)
        config = _config(feature_flags_enabled=_BOTH)

        assert config.default_routing is RoutingMode(mode)

    def test_one_agent_is_not_a_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DECISION_DEFAULT_ROUTING", "one_agent")

        with pytest.raises(ValidationError, match="decision_default_routing"):
            _config(feature_flags_enabled=_BOTH)

    def test_blank_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DECISION_DEFAULT_ROUTING", " ")

        assert _config(feature_flags_enabled=_BOTH).default_routing is (
            RoutingMode.AUTO_ROUTE
        )

    def test_without_decision_routing_auto_route_reads_as_follow_ups(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DECISION_DEFAULT_ROUTING", "auto_route")

        assert _config(
            feature_flags_enabled=FOLLOW_THE_CONVERSATION
        ).default_routing is (RoutingMode.FOLLOW_UPS)

    def test_the_deprecated_switch_off_is_follow_ups_with_a_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DECISION_AUTO_ROUTE_DEFAULT_ON", "false")
        config = _config(feature_flags_enabled=_BOTH)

        assert config.default_routing is RoutingMode.FOLLOW_UPS
        [warning] = deprecated_env_names()
        assert "DECISION_AUTO_ROUTE_DEFAULT_ON is deprecated" in warning
        assert "DECISION_DEFAULT_ROUTING" in warning

    def test_the_deprecated_switch_on_is_auto_route(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DECISION_AUTO_ROUTE_DEFAULT_ON", "true")

        assert _config(feature_flags_enabled=_BOTH).default_routing is (
            RoutingMode.AUTO_ROUTE
        )

    def test_the_new_setting_wins_and_the_old_is_called_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DECISION_AUTO_ROUTE_DEFAULT_ON", "false")
        monkeypatch.setenv("DECISION_DEFAULT_ROUTING", "mentions_only")
        config = _config(feature_flags_enabled=_BOTH)

        assert config.default_routing is RoutingMode.MENTIONS_ONLY
        [warning] = deprecated_env_names()
        assert "ignored while DECISION_DEFAULT_ROUTING is set" in warning


def test_the_flag_needs_follow_the_conversation() -> None:
    with pytest.raises(ValidationError, match=FOLLOW_THE_CONVERSATION):
        _config(feature_flags_enabled=DECISION_ROUTING)


def test_on_with_follow_the_conversation() -> None:
    config = _config(
        feature_flags_enabled=_BOTH,
        decision_endpoint_url="http://127.0.0.1:8100/decide",
        decision_api_key="placeholder",
        decision_timeout_seconds=2.5,
    )

    assert config.decision_routing_enabled
    assert config.decision_endpoint_url == "http://127.0.0.1:8100/decide"
    assert config.decision_api_key == "placeholder"
    client = build_decision_client(config, _NO_DB, None)
    assert client.availability.enabled
    assert client.server.endpoint_url == "http://127.0.0.1:8100/decide"
    assert client.server.api_key == "placeholder"
    assert client.timeout_seconds == 2.5
    assert client.server.configured and client.server.endpoint_allowed


def test_switch_cloud_allows_no_workspace_endpoint() -> None:
    config = _config(
        feature_flags_enabled=f"{_BOTH},{SWITCH_CLOUD}",
        decision_endpoint_url="http://127.0.0.1:8100/decide",
    )

    client = build_decision_client(config, _NO_DB, None)
    assert client.server.configured and not client.server.endpoint_allowed


def test_the_wait_is_a_setting() -> None:
    config = _config(
        feature_flags_enabled=_BOTH,
        decision_endpoint_url="http://127.0.0.1:8100/decide",
        decision_pending_max_age_seconds=30,
    )

    assert config.decision_pending_max_age_seconds == 30


@pytest.mark.parametrize("seconds", [0, 3601])
def test_the_wait_is_bounded(seconds: int) -> None:
    with pytest.raises(ValidationError, match="decision_pending_max_age_seconds"):
        _config(decision_pending_max_age_seconds=seconds)


@pytest.mark.parametrize("tenants", [0, 65])
def test_the_sweep_concurrency_is_bounded(tenants: int) -> None:
    with pytest.raises(ValidationError, match="decision_sweep_concurrency"):
        _config(decision_sweep_concurrency=tenants)


@pytest.mark.parametrize("timeout", [0, -1])
def test_a_non_positive_timeout_is_refused(timeout: float) -> None:
    with pytest.raises(ValidationError, match="DECISION_TIMEOUT_SECONDS"):
        _config(decision_timeout_seconds=timeout)


def test_an_endpoint_that_is_not_http_is_refused() -> None:
    with pytest.raises(ValidationError, match="DECISION_ENDPOINT_URL"):
        _config(decision_endpoint_url="127.0.0.1:8100/decide")


def test_blank_settings_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECISION_ENDPOINT_URL", "")
    monkeypatch.setenv("DECISION_API_KEY", " ")

    config = _config()

    assert config.decision_endpoint_url is None
    assert config.decision_api_key is None


def test_the_flag_without_an_endpoint_says_workspaces_must_choose(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _config(feature_flags_enabled=_BOTH)

    with caplog.at_level("WARNING"):
        client = build_decision_client(config, _NO_DB, None)

    assert client.server.configured is False
    assert "DECISION_ENDPOINT_URL is not set" in caplog.text
    assert "Settings → Message routing" in caplog.text


def test_the_breaker_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DECISION_BREAKER_FAILURES", "3")
    monkeypatch.setenv("DECISION_BREAKER_COOLOFF_S", "60")
    config = _config()

    assert config.decision_breaker_failures == 3
    assert config.decision_breaker_cooloff_s == 60.0
    gate = DecisionGate.from_config(config)
    for _ in range(3):
        gate.record_failure("timeout")
    assert gate.state == "open"


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("decision_breaker_failures", 0),
        ("decision_breaker_cooloff_s", 0),
        ("decision_breaker_cooloff_s", -5),
    ],
)
def test_the_breaker_settings_are_bounded(setting: str, value: float) -> None:
    with pytest.raises(ValidationError, match=setting):
        _config(**{setting: value})
