"""FEATURE_FLAGS_ENABLED: which flags this deployment turns on."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from switch_core.config import SwitchConfig
from switch_core.feature_flags import (
    ALWAYS_ON_FEATURE_FLAGS,
    BUDDY_SLACK_HANDOFF,
    DECISION_ROUTING,
    ECOSYSTEM_SHOW_OWNERS,
    FOLLOW_THE_CONVERSATION,
    FOLLOWING_FEATURE_FLAGS,
    GATEWAY_CHATS,
    GATEWAY_ONBOARDING,
    HOSTED_AGENTS,
    KNOWN_FEATURE_FLAGS,
    LOCAL_APPS,
    ORGANIZATION_CONNECTOR_APPS,
    SERVICE_CONNECTIONS,
    SWITCH_BUDDY,
)

_BASE_KWARGS = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_password="pw",
    db_name="switch",
    matrix_server_name="switch.local",
    agent_registration_token="token",
    jwt_secret_key="jwt",
    gateway_admin_email="admin@example.com",
    gateway_admin_password="pw",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
)


def test_unset_leaves_every_flag_off_but_the_always_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FEATURE_FLAGS_ENABLED", raising=False)
    assert SwitchConfig(**_BASE_KWARGS).feature_flags == {  # type: ignore[arg-type]
        key: key in ALWAYS_ON_FEATURE_FLAGS for key in KNOWN_FEATURE_FLAGS
    }


def test_listed_flags_are_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", f" {ECOSYSTEM_SHOW_OWNERS} ,")
    assert SwitchConfig(**_BASE_KWARGS).feature_flags == {  # type: ignore[arg-type]
        key: key == ECOSYSTEM_SHOW_OWNERS or key in ALWAYS_ON_FEATURE_FLAGS
        for key in KNOWN_FEATURE_FLAGS
    }


def test_always_on_flags_listed_by_an_old_config_still_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "FEATURE_FLAGS_ENABLED", ",".join(sorted(ALWAYS_ON_FEATURE_FLAGS))
    )
    flags = SwitchConfig(**_BASE_KWARGS).feature_flags  # type: ignore[arg-type]
    assert all(flags[key] for key in ALWAYS_ON_FEATURE_FLAGS)
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", "")
    flags = SwitchConfig(**_BASE_KWARGS).feature_flags  # type: ignore[arg-type]
    assert all(flags[key] for key in ALWAYS_ON_FEATURE_FLAGS)


def test_retired_flags_are_always_on() -> None:
    assert {
        SERVICE_CONNECTIONS,
        FOLLOW_THE_CONVERSATION,
        DECISION_ROUTING,
        SWITCH_BUDDY,
        BUDDY_SLACK_HANDOFF,
        ORGANIZATION_CONNECTOR_APPS,
        GATEWAY_CHATS,
    } <= ALWAYS_ON_FEATURE_FLAGS


def test_local_apps_is_off_by_default_and_turns_on_when_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FEATURE_FLAGS_ENABLED", raising=False)
    assert SwitchConfig(**_BASE_KWARGS).feature_flags[LOCAL_APPS] is False  # type: ignore[arg-type]
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", LOCAL_APPS)
    assert SwitchConfig(**_BASE_KWARGS).feature_flags[LOCAL_APPS] is True  # type: ignore[arg-type]


def test_an_unknown_flag_is_a_startup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", "ecosystem.show_ownres")
    with pytest.raises(ValidationError, match="ecosystem.show_ownres"):
        SwitchConfig(**_BASE_KWARGS)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("enabled", "on"),
    [
        ("", False),
        (GATEWAY_ONBOARDING, False),
        (HOSTED_AGENTS, True),
        (f"{GATEWAY_ONBOARDING},{HOSTED_AGENTS}", True),
    ],
)
def test_getting_started_follows_cloud_machines(
    monkeypatch: pytest.MonkeyPatch, enabled: str, on: bool
) -> None:
    assert FOLLOWING_FEATURE_FLAGS == {GATEWAY_ONBOARDING: HOSTED_AGENTS}
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", enabled)
    flags = SwitchConfig(**_BASE_KWARGS).feature_flags  # type: ignore[arg-type]
    assert flags[GATEWAY_ONBOARDING] is on
    assert flags[HOSTED_AGENTS] is on


@pytest.mark.parametrize(
    ("flags", "managed_by_console", "kind"),
    [
        ("", False, "self_hosted"),
        ("", True, "managed_by_console"),
        ("switch_cloud", False, "switch_cloud"),
        # The Cloud flag decides even if the managed setting is stray.
        ("switch_cloud", True, "switch_cloud"),
    ],
)
def test_the_deployment_kind_follows_the_cloud_flag_then_console(
    monkeypatch: pytest.MonkeyPatch, flags: str, managed_by_console: bool, kind: str
) -> None:
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", flags)
    config = SwitchConfig(**_BASE_KWARGS, managed_by_console=managed_by_console)  # type: ignore[arg-type]
    assert config.deployment_kind == kind
