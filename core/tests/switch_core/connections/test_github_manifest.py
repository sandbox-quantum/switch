from switch_core.connections.app_checks import (
    github_optional_permissions,
    github_permissions_needed,
)
from switch_core.connections.github_manifest import (
    NAME_LIMIT,
    ManifestOrganization,
    app_name,
    github_app_manifest,
)
from switch_core.connections.loader import CATALOG

URL = "https://app.switch-hosted.com"


def test_the_servers_own_app_is_named_for_the_server() -> None:
    assert app_name(URL, None, "a1b2c3") == "Switch (app.switch-hosted.com)"


def test_an_organizations_app_carries_the_tag_it_was_made_with() -> None:
    """GitHub keeps App names unique across all of GitHub, and keeps a deleted
    App's name for a while: a name fixed for the organization would be taken
    the second time it made its App."""
    acme = ManifestOrganization("1a2b3c4d-0000", "Acme")
    assert app_name(URL, acme, "1a2b3c") == "Switch for Acme (1a2b3c)"
    assert app_name(URL, acme, "9f8e7d") == "Switch for Acme (9f8e7d)"


def test_a_long_organization_name_is_cut_to_githubs_limit() -> None:
    name = app_name(URL, ManifestOrganization("1a2b3c4d", "A" * 80), "1a2b3c")
    assert len(name) == NAME_LIMIT
    assert name.endswith("… (1a2b3c)")


def test_a_new_app_asks_for_every_permission_the_catalog_uses() -> None:
    """Required and optional alike, so an App made from it gives agents
    everything without anyone changing its settings later."""
    manifest = github_app_manifest(
        public_url="https://switch.example",
        redirect_url="https://switch.example/back",
        callback_url="https://switch.example/callback",
        only_owner=False,
        organization=None,
        name_tag="",
    )
    wanted = {
        **github_permissions_needed(CATALOG["github"].definition),
        **github_optional_permissions(CATALOG["github"].definition),
    }
    assert manifest["default_permissions"] == wanted
