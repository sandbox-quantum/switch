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


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(  # type: ignore[arg-type]
        **{
            **_BASE_KWARGS,
            "db_password": "placeholder",  # gitleaks:allow
            "gateway_admin_password": "placeholder",  # gitleaks:allow
            **overrides,
        }
    )


def test_no_app_is_in_review_unless_named() -> None:
    assert _config().service_apps_in_review == []


def test_apps_in_review_are_read_from_the_environment_as_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICE_APPS_IN_REVIEW", '["google-workspace", "bigquery"]')
    assert _config().service_apps_in_review == ["google-workspace", "bigquery"]


def test_a_malformed_app_in_review_stops_the_server() -> None:
    with pytest.raises(ValueError, match="SERVICE_APPS_IN_REVIEW names an invalid"):
        _config(service_apps_in_review=["Google Workspace"])
