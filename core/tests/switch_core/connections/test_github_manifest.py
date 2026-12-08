from switch_core.connections.github_manifest import (
    NAME_LIMIT,
    ManifestOrganization,
    app_name,
)

URL = "https://app.switch-hosted.com"


def test_the_servers_own_app_is_named_for_the_server() -> None:
    assert app_name(URL, None) == "Switch (app.switch-hosted.com)"


def test_two_organizations_on_one_server_get_different_names() -> None:
    """GitHub keeps App names unique across all of GitHub: a name every
    organization shared would be taken for all but the first."""
    acme = app_name(URL, ManifestOrganization("1a2b3c4d-0000", "Acme"))
    other = app_name(URL, ManifestOrganization("9f8e7d6c-0000", "Acme"))
    assert acme == "Switch for Acme (1a2b3c)"
    assert other == "Switch for Acme (9f8e7d)"


def test_a_long_organization_name_is_cut_to_githubs_limit() -> None:
    name = app_name(URL, ManifestOrganization("1a2b3c4d", "A" * 80))
    assert len(name) == NAME_LIMIT
    assert name.endswith("… (1a2b3c)")
