"""GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE: unset follows the deployment."""

import pytest

from switch_core.config import SwitchConfig

_BASE_KWARGS = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
)


@pytest.mark.parametrize(
    ("flags", "managed_by_console", "setting", "expected"),
    [
        ("switch_cloud", False, None, True),
        ("", False, None, False),
        ("", True, None, False),
        ("", False, True, True),
        ("switch_cloud", False, False, False),
    ],
)
def test_unset_follows_the_deployment_and_an_explicit_value_wins(
    monkeypatch: pytest.MonkeyPatch,
    flags: str,
    managed_by_console: bool,
    setting: bool | None,
    expected: bool,
) -> None:
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", flags)
    monkeypatch.delenv("GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE", raising=False)
    explicit = (
        {} if setting is None else {"gateway_one_organization_one_workspace": setting}
    )
    config = SwitchConfig(  # type: ignore[arg-type]
        **_BASE_KWARGS,
        db_password="placeholder",  # gitleaks:allow
        gateway_admin_password="placeholder",  # gitleaks:allow
        managed_by_console=managed_by_console,
        **explicit,
    )
    assert config.one_organization_one_workspace is expected


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False)])
def test_the_environment_overrides_the_deployment(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool
) -> None:
    monkeypatch.setenv("FEATURE_FLAGS_ENABLED", "" if expected else "switch_cloud")
    monkeypatch.setenv("GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE", raw)
    config = SwitchConfig(  # type: ignore[arg-type]
        **_BASE_KWARGS,
        db_password="placeholder",  # gitleaks:allow
        gateway_admin_password="placeholder",  # gitleaks:allow
    )
    assert config.one_organization_one_workspace is expected
