"""The hosts callers reach Switch at over TLS ended in front of it."""

import pytest
from pydantic import ValidationError

from switch_core.config import SwitchConfig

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


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE_KWARGS, **overrides})  # type: ignore[arg-type]


def test_listed_hosts_and_the_https_public_address_count() -> None:
    config = _config(
        tls_terminated_hosts=["Switch.Private.example"],
        gateway_public_url="https://switch.tailnet.example",
    )
    assert config.https_hosts == frozenset(
        {"switch.private.example", "switch.tailnet.example"}
    )


def test_an_http_public_address_does_not_count() -> None:
    assert _config(gateway_public_url="http://localhost:8000").https_hosts == (
        frozenset()
    )


@pytest.mark.parametrize("host", ["https://switch.example", "switch.example/x", ""])
def test_only_host_names_are_listed(host: str) -> None:
    with pytest.raises(ValidationError, match="TLS_TERMINATED_HOSTS"):
        _config(tls_terminated_hosts=[host])
