"""TRUST_APP_URL: the Switch Trust the dashboard's product switcher opens."""

import pytest

from switch_core.config import PUBLIC_TRUST_API_URL, PUBLIC_TRUST_APP_URL, SwitchConfig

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


@pytest.mark.parametrize("unset", [{}, {"trust_app_url": ""}, {"trust_app_url": " "}])
def test_unset_or_blank_is_the_public_app(unset: dict[str, str]) -> None:
    assert _config(**unset).trust_app_url == PUBLIC_TRUST_APP_URL


def test_another_trust_is_kept_without_a_trailing_slash() -> None:
    config = _config(trust_app_url="https://trust.example.test/")
    assert config.trust_app_url == "https://trust.example.test"


@pytest.mark.parametrize(
    "url", ["http://trust.example.test", "trust.example.test", "https://"]
)
def test_anything_but_an_https_address_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="TRUST_APP_URL must be an https:// address"):
        _config(trust_app_url=url)


@pytest.mark.parametrize("unset", [{}, {"trust_api_url": ""}, {"trust_api_url": " "}])
def test_unset_or_blank_api_url_is_the_public_api(unset: dict[str, str]) -> None:
    assert _config(**unset).trust_api_url == PUBLIC_TRUST_API_URL


def test_another_trust_api_is_kept_without_a_trailing_slash() -> None:
    config = _config(trust_api_url="https://api.dev.switchagents.ai/")
    assert config.trust_api_url == "https://api.dev.switchagents.ai"


@pytest.mark.parametrize(
    "url", ["http://api.dev.switchagents.ai", "api.dev.switchagents.ai", "https://"]
)
def test_anything_but_an_https_api_address_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="TRUST_API_URL must be an https:// address"):
        _config(trust_api_url=url)
