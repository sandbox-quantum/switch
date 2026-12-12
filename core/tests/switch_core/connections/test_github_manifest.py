from switch_core.connections.github_manifest import (
    NAME_LIMIT,
    ManifestOrganization,
    app_name,
    github_app_manifest,
)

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


def test_manifest_includes_checks_read_for_ci_status() -> None:
    example_url = "https://switch.example.com"
    manifest = github_app_manifest(
        public_url=example_url,
        callback_url=f"{example_url}/callback",
        redirect_url=f"{example_url}/redirect",
        only_owner=False,
        organization=None,
        name_tag="a1b2c3",
    )
    assert manifest["default_permissions"] == {
        "contents": "write",
        "pull_requests": "write",
        "checks": "read",
    }
