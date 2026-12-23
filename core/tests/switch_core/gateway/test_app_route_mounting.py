"""The gateway app is the one place every router is wired together.

A router that is built and tested on its own (`teams_placements.router`, say)
still has to actually be mounted for a request to reach it. This is the one
place that checks the mounting itself rather than the handlers behind it.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from switch_core.feature_flags import AGENT_SECRETS, CUSTOM_CONNECTORS, PLUGINS
from switch_core.gateway.app import create_gateway_app
from switch_core.organization_directory import LocalDirectory
from tests.switch_core.test_config_teams_app import _config


def _app(**overrides: object) -> object:
    # A real config rather than a mock: the app reads whatever settings it
    # needs, and a mock answers every one with a truthy stand-in.
    # The gateway refuses to start with no server origins.
    config = _config(
        **{"gateway_public_url": "https://switch.example.com", **overrides}
    )
    return create_gateway_app(
        agent_store=MagicMock(),
        room_store=MagicMock(),
        room_group_store=MagicMock(),
        room_service=MagicMock(),
        chat_service=MagicMock(),
        bridge_store=MagicMock(),
        client_lifecycle=MagicMock(),
        collab_lifecycle=MagicMock(),
        event_buffer=MagicMock(),
        session_factory=MagicMock(),
        user_store=MagicMock(),
        user_changes=MagicMock(),
        external_user_store=MagicMock(),
        api_key_store=MagicMock(),
        invitation_store=MagicMock(),
        join_domain_store=MagicMock(),
        organization_store=MagicMock(),
        organization_directory=LocalDirectory(),
        template_store=MagicMock(),
        usage_store=MagicMock(),
        budget_store=MagicMock(),
        resource_service=MagicMock(),
        protocol=MagicMock(),
        install_service=None,
        invite_mailer=None,
        connector_apps=MagicMock(**{"github_app.return_value": None}),
        config=config,
        trust_connection_check=MagicMock(),
    )


def test_the_teams_placement_routes_are_mounted_under_gateway_collaborations() -> None:
    app = _app()
    paths = {route.path for route in app.routes}  # type: ignore[attr-defined]

    assert "/collaborations/{bridge_id}/teams" in paths
    assert "/collaborations/{bridge_id}/teams/{team_id}" in paths
    assert "/collaborations/{bridge_id}/teams-package" in paths


def test_it_shares_the_prefix_with_the_ordinary_collaborations_routes() -> None:
    """Both routers answer under the same `/collaborations` prefix a bridge id
    is already namespaced under, rather than a prefix of their own."""
    app = _app()
    paths = {route.path for route in app.routes}  # type: ignore[attr-defined]

    assert "/collaborations/{bridge_id}" in paths  # the ordinary update route
    assert "/collaborations/{bridge_id}/teams" in paths  # the placement route


ALWAYS_MOUNTED = {
    "/service-connections",
    "/service-connections/{service}/key",
    "/agents/{agent_id}/service-grants",
    "/service-connections/{service}/flows",
    "/service-connections/{service}/agents",
    "/service-connections/{service}/workspace",
    "/service-connections/{service}/people/{user_id}",
    "/workspace/services",
    "/workspace/services/{service}",
    "/connector-apps",
    "/connector-apps/{service}",
    "/organizations/current/connector-apps",
    "/organizations/current/connector-apps/{service}",
    "/organizations/current/services",
    "/organizations/current/services/{service}",
    "/provider-connections/github",
    "/decision-settings",
    "/decision-settings/test",
    "/rooms/{room_id}/auto-route",
}


def test_connections_and_auto_route_are_mounted_with_no_flags() -> None:
    paths = {route.path for route in _app().routes}  # type: ignore[attr-defined]

    assert ALWAYS_MOUNTED <= paths


def test_custom_connector_routes_are_mounted_only_with_their_flag() -> None:
    def paths(**overrides: object) -> set[str]:
        return {route.path for route in _app(**overrides).routes}  # type: ignore[attr-defined]

    assert not {p for p in paths() if p.startswith("/custom-connectors")}
    assert "/custom-connectors" in paths(feature_flags_enabled=CUSTOM_CONNECTORS)


def test_the_skills_routes_are_mounted_only_with_the_skills_flag() -> None:
    def paths(app: object) -> set[str]:
        return {route.path for route in app.routes}  # type: ignore[attr-defined]

    skill_paths = {
        "/skills",
        "/skills/limits",
        "/skills/sharing-setting",
        "/skills/removal-notices",
        "/skills/removal-notices/{notice_id}",
        "/skills/{skill_id}/removal-preview",
        "/skills/{skill_id}/remove-from-workspace",
        "/skills/import",
        "/skills/{skill_id}/reimport",
        "/skills/{skill_id}/share",
        "/skills/{skill_id}/unshare",
        "/skills/{skill_id}/duplicate",
        "/agents/{agent_id}/skills",
        "/agents/{agent_id}/room-skills",
        "/rooms/{room_id}/skills",
        "/skills/{skill_id}/room-candidates",
        "/rooms/{room_id}/skills/{skill_id}",
    }
    off = paths(_app())
    assert skill_paths.isdisjoint(off)
    on = paths(_app(feature_flags_enabled="skills"))
    assert skill_paths <= on


def test_the_agent_secrets_routes_are_mounted_only_with_their_flag() -> None:
    def paths(**overrides: object) -> set[str]:
        return {route.path for route in _app(**overrides).routes}  # type: ignore[attr-defined]

    assert not {p for p in paths() if p.startswith("/agent-secrets")}
    assert "/agent-secrets" in paths(feature_flags_enabled=AGENT_SECRETS)


def test_the_plugin_routes_are_mounted_only_with_their_flag() -> None:
    def paths(**overrides: object) -> set[str]:
        return {route.path for route in _app(**overrides).routes}  # type: ignore[attr-defined]

    plugin_paths = {"/plugins", "/plugins/{slug}", "/chats/{room_id}/items"}
    assert plugin_paths.isdisjoint(paths())
    assert plugin_paths <= paths(feature_flags_enabled=PLUGINS)
