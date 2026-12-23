"""The apps address: what the setting takes, and which requests came to it."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from switch_core.bridges.agent.auth import _is_public_path
from switch_core.config import SwitchConfig
from switch_core.plugins.apps_address import (
    check_apps_url,
    hosted_url,
    is_apps_host,
    kept_url,
    preview_url,
)

APPS = "https://apps.example.com"


def _config(**overrides: Any) -> SwitchConfig:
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
        **overrides,
    )


@pytest.mark.parametrize(
    ("entry", "origin"),
    [
        ("https://apps.example.com", "https://apps.example.com"),
        ("https://Apps.Example.com/", "https://apps.example.com"),
        ("https://apps.example.com:443", "https://apps.example.com"),
        ("https://apps.example.com:8443", "https://apps.example.com:8443"),
        ("http://localhost:8001", "http://localhost:8001"),
        ("http://127.0.0.1:8001/", "http://127.0.0.1:8001"),
    ],
)
def test_the_apps_address_is_an_origin(entry: str, origin: str) -> None:
    assert check_apps_url(entry) == origin


@pytest.mark.parametrize(
    "entry",
    [
        "apps.example.com",
        "ftp://apps.example.com",
        "https://apps.example.com/apps/",
        "https://apps.example.com?x=1",
        "https://apps.example.com/#top",
        "https://user@apps.example.com",
        "http://apps.example.com",
    ],
)
def test_anything_but_an_https_origin_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="PLUGIN_APPS_URL"):
        check_apps_url(entry)


def test_the_setting_is_read_checked_and_may_be_left_out() -> None:
    assert _config().plugin_apps_url is None
    assert _config(plugin_apps_url="").plugin_apps_url is None
    assert _config(plugin_apps_url="https://Apps.example.com/").plugin_apps_url == APPS
    with pytest.raises(ValidationError, match="PLUGIN_APPS_URL"):
        _config(plugin_apps_url="http://apps.example.com")


@pytest.mark.parametrize(
    ("host", "apps_url", "there"),
    [
        ("apps.example.com", APPS, True),
        ("APPS.example.com", APPS, True),
        ("apps.example.com:443", APPS, True),
        ("apps.example.com:8443", APPS, False),
        ("switch.example.com", APPS, False),
        ("apps.example.com.evil.example", APPS, False),
        ("evil.example/apps.example.com", APPS, False),
        ("", APPS, False),
        (None, APPS, False),
        ("apps.example.com", None, False),
        # In local development only the port tells the two apart.
        ("localhost:8001", "http://localhost:8001", True),
        ("localhost:5173", "http://localhost:8001", False),
        ("localhost", "http://localhost:8001", False),
        ("localhost", "http://localhost", True),
        ("localhost:notaport", "http://localhost:8001", False),
    ],
)
def test_a_request_came_to_the_apps_address_by_its_host_and_port(
    host: str | None, apps_url: str | None, there: bool
) -> None:
    assert is_apps_host(host, apps_url) is there


def test_the_addresses_on_the_apps_host() -> None:
    assert hosted_url(APPS, "t1", "studio") == f"{APPS}/apps/t1/studio/"
    assert preview_url(APPS, "t1", "studio", 3) == f"{APPS}/apps/t1/studio/@3/"
    assert kept_url(APPS, "p1") == f"{APPS}/plugins/v1/kept/p1"


@pytest.mark.parametrize(
    "path",
    ["/apps/t1/studio/", "/apps/t1/studio/assets/app.js", "/plugins/v1/kept/p1/v/x/"],
)
def test_browsers_reach_hosted_screens_and_kept_stores_with_no_agent_key(
    path: str,
) -> None:
    assert _is_public_path(path)


def test_only_the_apps_prefix_itself_is_public() -> None:
    assert not _is_public_path("/appsettings")
