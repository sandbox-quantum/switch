"""TELEMETRY_ENVIRONMENT picks the Amplitude project a deployment's usage lands in.

The relay files an event under the project its `switch_trust.env` names, and drops one
naming an environment it has no project for — answering 200 either way. So the
setting is held to the four the relay knows, and an unknown value stops the
server at startup rather than quietly losing its usage.
"""

import pytest
from pydantic import ValidationError

from switch_core.config import SwitchConfig
from switch_core.telemetry.setup import telemetry_environment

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


def test_a_development_build_that_says_nothing_reports_as_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build of main is not a release, so it must not land in production."""
    monkeypatch.delenv("TELEMETRY_ENVIRONMENT", raising=False)
    config = SwitchConfig(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert telemetry_environment(config, "0.31.1.dev345") == "dev"
    assert telemetry_environment(config, "0.31.0") == "prod"
    assert telemetry_environment(config, None) == "prod"


@pytest.mark.parametrize("environment", ["prod", "staging", "dev", "local"])
def test_each_environment_the_relay_knows_is_accepted_and_wins_over_a_development_version(
    environment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEMETRY_ENVIRONMENT", environment)
    config = SwitchConfig(**_BASE_KWARGS)  # type: ignore[arg-type]

    assert config.telemetry_environment == environment
    assert telemetry_environment(config, "0.31.1.dev345") == environment


@pytest.mark.parametrize("environment", ["qa", "production", "development", "Dev"])
def test_an_environment_the_relay_does_not_know_is_refused(
    environment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEMETRY_ENVIRONMENT", environment)

    with pytest.raises(ValidationError, match="telemetry_environment"):
        SwitchConfig(**_BASE_KWARGS)  # type: ignore[arg-type]


def test_a_deployment_is_not_the_companys_own_unless_it_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TELEMETRY_INTERNAL", raising=False)

    assert SwitchConfig(**_BASE_KWARGS).telemetry_internal is False  # type: ignore[arg-type]

    monkeypatch.setenv("TELEMETRY_INTERNAL", "true")

    assert SwitchConfig(**_BASE_KWARGS).telemetry_internal is True  # type: ignore[arg-type]
