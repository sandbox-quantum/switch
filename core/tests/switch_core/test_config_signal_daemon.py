"""The server's Signal daemon is configured whole or not at all.

The address without the token is a daemon Switch cannot use; the token without
the address is nothing to send it to. The token is the daemon's whole access
control, so it is held to the same 32-character floor as the other secrets a
deployment chooses, and to the characters its token proxy accepts. Blank counts
as unset, since the standalone compose file forwards both as `${KEY:-}`.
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

_SECRET = "signal" * 6
_DAEMON = dict(signal_daemon_url="http://signal:8080", signal_daemon_secret=_SECRET)


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE_KWARGS, **overrides})  # type: ignore[arg-type]


def test_setting_neither_is_the_ordinary_case() -> None:
    config = _config()
    assert config.signal_daemon_url is None
    assert config.signal_daemon_secret is None


def test_setting_both_is_accepted_and_the_secret_kept_out_of_reprs() -> None:
    config = _config(**_DAEMON)
    assert config.signal_daemon_url == "http://signal:8080"
    assert config.signal_daemon_secret is not None
    assert config.signal_daemon_secret.get_secret_value() == _SECRET
    assert _SECRET not in repr(config)


@pytest.mark.parametrize("missing", sorted(_DAEMON))
def test_setting_one_raises(missing: str) -> None:
    partial = {key: value for key, value in _DAEMON.items() if key != missing}
    with pytest.raises(ValueError, match="Partial Signal daemon config"):
        _config(**partial)


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_is_unset(blank: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNAL_DAEMON_URL", blank)
    monkeypatch.setenv("SIGNAL_DAEMON_SECRET", blank)
    config = _config()
    assert config.signal_daemon_url is None
    assert config.signal_daemon_secret is None


def test_a_blank_secret_beside_an_address_is_partial() -> None:
    with pytest.raises(ValueError, match="Partial Signal daemon config"):
        _config(signal_daemon_url="http://signal:8080", signal_daemon_secret="")


def test_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNAL_DAEMON_URL", "https://signal.example:8443")
    monkeypatch.setenv("SIGNAL_DAEMON_SECRET", _SECRET)
    config = _config()
    assert config.signal_daemon_url == "https://signal.example:8443"
    assert config.signal_daemon_secret is not None
    assert config.signal_daemon_secret.get_secret_value() == _SECRET


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("signal:8080", "http or https URL"),
        ("ftp://signal:8080", "http or https URL"),
        ("http://", "http or https URL"),
        ("http://user:pw@signal:8080", "must not carry credentials"),
        ("http://user@signal:8080", "must not carry credentials"),
        ("http://signal:8080/?token=x", "query or fragment"),
        ("http://signal:8080/#x", "query or fragment"),
        ("http://signal:99999", "invalid port"),
    ],
)
def test_an_address_switch_cannot_use_raises(url: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _config(signal_daemon_url=url, signal_daemon_secret=_SECRET)


def test_a_short_secret_raises() -> None:
    with pytest.raises(ValueError, match="at least 32 characters"):
        _config(signal_daemon_url="http://signal:8080", signal_daemon_secret="x" * 31)


@pytest.mark.parametrize(
    "secret",
    [_SECRET + "*", _SECRET + " x", _SECRET + '"', "=" + _SECRET, "ü" * 32],
)
def test_a_secret_the_proxy_would_refuse_raises(secret: str) -> None:
    with pytest.raises(ValueError, match="SIGNAL_DAEMON_SECRET may hold only"):
        _config(signal_daemon_url="http://signal:8080", signal_daemon_secret=secret)


@pytest.mark.parametrize(
    "secret", [_SECRET, "A-b.c_d~e+f/g" * 3, _SECRET + "==", "Zm9v" * 8 + "="]
)
def test_bearer_token_characters_are_accepted(secret: str) -> None:
    config = _config(
        signal_daemon_url="http://signal:8080", signal_daemon_secret=secret
    )
    assert config.signal_daemon_secret is not None
