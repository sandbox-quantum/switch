"""Half-configuring the official WhatsApp app has to be a startup error.

The four values only work together: the app id and secret make the code
exchange and sign every webhook, the configuration id names the Embedded
Signup flow the page runs, and the verify token answers Meta's check of the
webhook address. And the signup page and the webhook are both served from the
public origin, which Meta must find listed with the app.
"""

import pytest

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

_APP = dict(
    whatsapp_app_id="2345678901234567",
    whatsapp_app_secret="placeholder-official-app-secret",
    whatsapp_app_configuration_id="3456789012345678",
    whatsapp_app_verify_token="placeholder-official-verify-token",
)

_ORIGIN = "https://switch.example"


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE_KWARGS, **overrides})  # type: ignore[arg-type]


def test_setting_none_is_the_ordinary_case() -> None:
    assert _config().whatsapp_app_id is None


def test_all_four_blank_is_none_set() -> None:
    """The standalone compose file passes each one through, empty when unset."""
    config = _config(**{key: "" for key in _APP})
    assert not config.whatsapp_app_id


def test_setting_all_with_a_public_origin_is_accepted() -> None:
    config = _config(**_APP, messaging_public_url=_ORIGIN)
    assert config.whatsapp_app_configuration_id == _APP["whatsapp_app_configuration_id"]


@pytest.mark.parametrize("missing", sorted(_APP))
def test_leaving_one_out_names_it(missing: str) -> None:
    partial = {key: value for key, value in _APP.items() if key != missing}
    with pytest.raises(
        ValueError, match="Partial official WhatsApp app config"
    ) as caught:
        _config(**partial, messaging_public_url=_ORIGIN)
    assert f"Missing: {missing.upper()}" in str(caught.value)


def test_an_app_with_no_public_origin_raises() -> None:
    with pytest.raises(ValueError, match="MESSAGING_PUBLIC_URL"):
        _config(**_APP)
