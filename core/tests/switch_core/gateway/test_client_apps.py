"""Which web apps besides the dashboard a single sign-on may land in, and
which addresses count as theirs. No database."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from switch_core.config import SwitchConfig
from switch_core.gateway.client_apps import (
    MAX_CLIENT_APPS,
    NEXT_MAX_LENGTH,
    check_app_url,
    client_app_location,
)
from switch_core.plugins.bundle import PluginManifest, check_basics
from switch_core.plugins.manifest import PluginError

PLAYGROUND = "http://localhost:5174/"
UNDER_A_PATH = "https://switch.example.com/playground/"


def _manifest(urls: list[str]) -> dict[str, object]:
    return {
        "slug": "playground",
        "name": "Playground",
        "screens": {"urls": urls},
    }


def _config(urls: list[str]) -> SwitchConfig:
    return SwitchConfig(
        db_host="h",
        db_port="5432",
        db_user="u",
        db_password="p",
        db_name="d",
        id_server_name="m",
        agent_registration_token="t",
        secret_keys="test:" + "x" * 40,
        gateway_admin_email="a@b.c",
        gateway_admin_password="pw",
        feature_flags_enabled="plugins",
        switch_plugins=[_manifest(urls)],
    )


# ── A plug-in's screens' URLs ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("entry", "kept"),
    [
        (PLAYGROUND, PLAYGROUND),
        ("http://127.0.0.1:5174/", "http://127.0.0.1:5174/"),
        ("http://[::1]:5174/app/", "http://[::1]:5174/app/"),
        (UNDER_A_PATH, UNDER_A_PATH),
        ("HTTPS://Switch.Example.COM:443/playground/", UNDER_A_PATH),
        ("https://switch.example.com:8443/", "https://switch.example.com:8443/"),
    ],
)
def test_a_base_url_is_kept_with_scheme_and_host_in_lower_case(
    entry: str, kept: str
) -> None:
    assert check_app_url(entry) == kept


@pytest.mark.parametrize(
    "entry",
    [
        # No trailing slash: `/playground` would also match `/playgroundevil`.
        "https://switch.example.com/playground",
        "http://localhost:5174",
        "http://switch.example.com/",
        "ftp://switch.example.com/",
        "switch.example.com/",
        "/playground/",
        "https://user@switch.example.com/",
        "https://user:pw@switch.example.com/",
        "https://switch.example.com/?x=1",
        "https://switch.example.com/?",
        "https://switch.example.com/#top",
        "https://switch.example.com/a/../",
        "https://switch.example.com/a/%2e%2e/",
        "https://switch.example.com/./",
        "https://switch.example.com\\@evil.example/",
        "https://switch.example.com/\t/",
        " https://switch.example.com/",
        "https://switch.example.com:99999/",
        "http://localhost:5174.evil.example/",
    ],
)
def test_a_bad_base_url_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="App URL"):
        check_app_url(entry)


def test_the_config_refuses_a_declared_plugins_bad_url_at_start() -> None:
    with pytest.raises(ValidationError, match="loopback"):
        _config(["http://switch.example.com/"])


def test_a_plugins_screens_are_served_at_a_limited_number_of_urls() -> None:
    urls = [f"https://app{i}.example.com/" for i in range(MAX_CLIENT_APPS + 1)]
    with pytest.raises(PluginError, match="at most"):
        check_basics(PluginManifest.model_validate(_manifest(urls)))
    with pytest.raises(ValidationError, match="at most"):
        _config(urls)
    [declared] = _config(urls[:MAX_CLIENT_APPS]).switch_plugins
    assert declared.screens is not None
    assert declared.screens.urls == urls[:MAX_CLIENT_APPS]


# ── A sign-in's `next` ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "landing"),
    [
        (PLAYGROUND, PLAYGROUND),
        ("http://localhost:5174/designs/d1", "http://localhost:5174/designs/d1"),
        ("http://localhost:5174/?design=d1", "http://localhost:5174/?design=d1"),
        ("http://localhost:5174/#top", PLAYGROUND),
        ("HTTP://LOCALHOST:5174/designs", "http://localhost:5174/designs"),
        (UNDER_A_PATH, UNDER_A_PATH),
        (
            "https://switch.example.com:443/playground/d?x=1",
            "https://switch.example.com/playground/d?x=1",
        ),
    ],
)
def test_an_address_under_a_base_is_a_landing(value: str, landing: str) -> None:
    assert client_app_location(value, [PLAYGROUND, UNDER_A_PATH]) == landing


@pytest.mark.parametrize(
    "value",
    [
        # Another port, scheme or host.
        "http://localhost:5175/",
        "https://localhost:5174/",
        "http://127.0.0.1:5174/",
        "http://evil.example/",
        # Lookalikes.
        "http://localhost:5174.evil.example/",
        "http://localhost.evil.example:5174/",
        "https://switch.example.com/playgroundevil",
        "https://switch.example.com/playground",
        "https://switch.example.com/",
        "https://switch.example.com.evil.example/playground/",
        # A user, which may hide the real host.
        "http://user@localhost:5174/",
        "http://localhost:5174@evil.example/",
        "https://user:pw@switch.example.com/playground/",
        # Backslashes, read as slashes.
        "http://localhost:5174\\@evil.example/",
        "http://localhost:5174/\\evil.example",
        # Dot segments, which leave the base.
        "https://switch.example.com/playground/../admin",
        "https://switch.example.com/playground/%2e%2e/admin",
        "https://switch.example.com/playground/%2E%2E%2Fadmin",
        "https://switch.example.com/playground/./x",
        # Control characters and spaces, which a browser drops.
        "http://localhost:5174/\t",
        "http://localhost:5174/\x00",
        "http://local\nhost:5174/",
        "http://localhost:5174/ x",
        # Not an absolute http(s) URL.
        "javascript:alert(1)",
        "//localhost:5174/",
        "localhost:5174/",
        "rooms",
        "",
        # Too long.
        "http://localhost:5174/" + "a" * NEXT_MAX_LENGTH,
    ],
)
def test_anything_else_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="next"):
        client_app_location(value, [PLAYGROUND, UNDER_A_PATH])


def test_with_no_client_apps_nothing_is_a_landing() -> None:
    with pytest.raises(ValueError, match="installed app"):
        client_app_location(PLAYGROUND, [])
