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


@pytest.mark.parametrize("wait", [0, -1])
def test_a_password_check_wait_of_zero_or_less_is_refused(wait: float) -> None:
    """A wait of 0 would refuse every sign-in, a free slot included."""
    with pytest.raises(ValidationError, match="gateway_password_check_wait_seconds"):
        _config(gateway_password_check_wait_seconds=wait)


def test_a_short_wait_is_taken() -> None:
    assert (
        _config(
            gateway_password_check_wait_seconds=0.1
        ).gateway_password_check_wait_seconds
        == 0.1
    )
