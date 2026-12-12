"""Layer 1 & Layer 2 Wave 0 connector foundation tests:
- Beta umbrella feature flag (`beta_connectors`) gating
- 3-tier tool classification (`read`, `write`, `destructive`, `never`) & contract snapshots
- Styled OAuth callback HTML safety & XSS escaping
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.loader import (
    CATALOG,
    Connection,
    ConnectionDefinition,
    ConnectionTools,
)
from switch_core.connections.registry import ClientRegistration, build_adapters
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import BETA_CONNECTORS, KNOWN_FEATURE_FLAGS
from switch_core.gateway.service_flows import _page
from switch_core.keys import Keyring, MasterKey

SNAPSHOTS_DIR = Path(__file__).parent / "snapshots"


def _minimal_oauth_definition(**overrides: Any) -> ConnectionDefinition:
    base: dict[str, Any] = {
        "slug": "example-svc",
        "name": "Example",
        "category": "Deployment",
        "description": "Inspect and manage Example resources.",
        "enabled": True,
        "publisher": "Example Inc",
        "links": {
            "documentation": "https://docs.example.test/mcp",
            "support": "https://support.example.test/",
            "privacy": "https://example.test/privacy",
        },
        "adapter": "oauth",
        "auth": {
            "type": "oauth",
            "refresh": "rotating",
            "oauth": {
                "registration": "dynamic",
                "redirect": ["loopback", "core"],
                "revocation_discovered": True,
            },
            "identity": {
                "mcp_tool": "whoami",
                "account_id": "id",
                "label": "email",
            },
        },
        "token": {"kind": "pass_through", "max_lifetime": 3600},
        "mcp": {
            "servers": [{"name": "example", "url": "https://mcp.example.test/mcp"}]
        },
        "access": {
            "read": {"scopes": ["read"]},
            "write": {"scopes": ["read", "write"]},
        },
        "tools": {
            "mode": "classified",
            "read": ["override_read"],
            "write": ["override_write"],
            "destructive": ["override_destroy"],
            "never": ["hard_blocked"],
        },
    }
    base.update(overrides)
    return ConnectionDefinition.model_validate(base)


class TestBetaConnectorFeatureFlag:
    def test_flag_is_registered_and_off_by_default(self) -> None:
        assert BETA_CONNECTORS in KNOWN_FEATURE_FLAGS

    def test_unknown_feature_flag_rejected_by_loader(self) -> None:
        with pytest.raises(ValidationError, match="unknown feature flag"):
            _minimal_oauth_definition(feature_flag="not_a_real_flag")

    def test_marketo_snowflake_and_stripe_are_gated_by_beta_connectors(self) -> None:
        for slug in ("marketo", "snowflake", "stripe"):
            assert CATALOG[slug].definition.feature_flag == BETA_CONNECTORS

    def test_beta_connector_hidden_when_flag_off_and_active_when_on(
        self,
    ) -> None:
        definition = _minimal_oauth_definition(feature_flag=BETA_CONNECTORS)
        catalog = {definition.slug: Connection(definition=definition, skill_files={})}
        keyring = Keyring(
            keys=(MasterKey("k1", b"test-secret-key-for-wave0-tests!!"),),
            legacy_secret=None,
        )
        reg = ClientRegistration(
            session_factory=None,  # type: ignore[arg-type]
            keyring=keyring,
            public_url="https://switch.example.test",
            server_name="switch.example.test",
        )
        http = httpx.AsyncClient()

        adapters_off = build_adapters(
            catalog,
            github_app=None,
            oauth_clients={},
            http=http,
            registration=reg,
            feature_flags={BETA_CONNECTORS: False},
        )
        assert definition.slug not in adapters_off

        broker_off = ServiceBroker(
            session_factory=None,  # type: ignore[arg-type]
            keyring=keyring,
            catalog=catalog,
            adapters=adapters_off,
            organization_apps=None,
            disabled={},
            store=ServiceConnectionStore(),
            token_retention=timedelta(days=1),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url="https://switch.example.test",
            allow_non_expiring_keys=False,
            feature_flags={BETA_CONNECTORS: False},
        )
        assert broker_off.is_enabled(definition.slug) is False
        assert broker_off.is_beta(definition.slug) is False
        with pytest.raises(ServiceError) as err:
            broker_off._entry(definition.slug)
        assert err.value.status_code == 404

        adapters_on = build_adapters(
            catalog,
            github_app=None,
            oauth_clients={},
            http=http,
            registration=reg,
            feature_flags={BETA_CONNECTORS: True},
        )
        assert definition.slug in adapters_on

        broker_on = ServiceBroker(
            session_factory=None,  # type: ignore[arg-type]
            keyring=keyring,
            catalog=catalog,
            adapters=adapters_on,
            organization_apps=None,
            disabled={},
            store=ServiceConnectionStore(),
            token_retention=timedelta(days=1),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url="https://switch.example.test",
            allow_non_expiring_keys=False,
            feature_flags={BETA_CONNECTORS: True},
        )
        assert broker_on.is_enabled(definition.slug) is True
        assert broker_on.is_beta(definition.slug) is True


class TestThreeTierToolClassification:
    def test_classified_overrides_take_precedence_over_vendor_hints(self) -> None:
        definition = _minimal_oauth_definition()
        assert definition.tools_by_level is True
        assert definition.uses_vendor_tool_labels is True

        # `never` always blocks regardless of hints
        assert (
            definition.classify_tool(
                "hard_blocked", read_only_hint=True, destructive_hint=False
            )
            is None
        )
        # Catalog overrides beat vendor hints
        assert (
            definition.classify_tool(
                "override_read", read_only_hint=False, destructive_hint=True
            )
            == "read"
        )
        assert (
            definition.classify_tool(
                "override_write", read_only_hint=True, destructive_hint=False
            )
            == "write"
        )
        assert (
            definition.classify_tool(
                "override_destroy", read_only_hint=True, destructive_hint=False
            )
            == "destructive"
        )
        # Vendor hints when no override applies
        assert (
            definition.classify_tool(
                "list_items", read_only_hint=True, destructive_hint=False
            )
            == "read"
        )
        assert (
            definition.classify_tool(
                "delete_item", read_only_hint=False, destructive_hint=True
            )
            == "destructive"
        )
        # Unlabeled tools safely default to `write`
        assert (
            definition.classify_tool(
                "unlabeled_tool", read_only_hint=False, destructive_hint=False
            )
            == "write"
        )

    def test_classified_rejects_overlapping_buckets(self) -> None:
        with pytest.raises(ValidationError, match="tools listed under both"):
            ConnectionTools(
                mode="classified",
                destructive=["drop_db"],
                never=["drop_db"],
            )

    @pytest.mark.parametrize(
        "snapshot_path", sorted(SNAPSHOTS_DIR.glob("*.tools.json"))
    )
    def test_layer1_contract_snapshots(self, snapshot_path: Path) -> None:
        payload = json.loads(snapshot_path.read_text("utf-8"))
        slug = payload["service"]
        assert slug in CATALOG, (
            f"Snapshot {snapshot_path.name} references unknown connector {slug!r}"
        )
        definition = CATALOG[slug].definition
        assert definition.enabled, f"Snapshotted connector {slug!r} must be enabled"
        assert definition.uses_vendor_tool_labels, (
            f"Snapshotted connector {slug!r} must use vendor_labels or classified mode"
        )
        for tool in payload["tools"]:
            actual = definition.classify_tool(
                tool["name"],
                read_only_hint=bool(tool.get("readOnlyHint", False)),
                destructive_hint=bool(tool.get("destructiveHint", False)),
            )
            expected = (
                None if tool["expected_tier"] == "never" else tool["expected_tier"]
            )
            assert actual == expected, (
                f"{slug}.{tool['name']}: expected tier {tool['expected_tier']!r}, got {actual!r}"
            )


class TestStyledOAuthCallbackPage:
    def test_callback_page_styles_and_escapes_html(self) -> None:
        resp = _page("Vercel<script>", "Connected <img src=x onerror=alert(1)>", 200)
        body = resp.body.decode("utf-8")
        assert "<script>" not in body
        assert "<img src=x" not in body
        assert "Vercel&lt;script&gt; connected" in body
        assert "prefers-color-scheme:dark" in body
        csp = resp.headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "style-src 'sha256-" in csp
        assert "unsafe-inline" not in csp
        assert "form-action 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "base-uri 'none'" in csp


class TestHostCapabilityEnforcement:
    def _broker_for(
        self, definition: ConnectionDefinition, feature_flags: dict[str, bool]
    ) -> ServiceBroker:
        keyring = Keyring(
            keys=(MasterKey("k1", b"test-secret-key-for-wave0-tests!!"),),
            legacy_secret=None,
        )
        return ServiceBroker(
            session_factory=None,  # type: ignore[arg-type]
            keyring=keyring,
            catalog={
                definition.slug: Connection(definition=definition, skill_files={})
            },
            adapters={},
            organization_apps=None,
            disabled={},
            store=ServiceConnectionStore(),
            token_retention=timedelta(days=1),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url="https://switch.example.test",
            allow_non_expiring_keys=False,
            feature_flags=feature_flags,
        )

    def test_older_host_without_destructive_tiers_is_refused(self) -> None:
        definition = _minimal_oauth_definition(slug="demo-classified")
        broker = self._broker_for(definition, {})

        # Older host sends tool_levels=True but destructive_tiers=False -> 403
        with pytest.raises(ServiceError) as exc:
            broker.require_level_enforcement(
                "demo-classified", enforces=True, enforces_destructive=False
            )
        assert exc.value.status_code == 403

        # Updated host sends both -> allowed
        broker.require_level_enforcement(
            "demo-classified", enforces=True, enforces_destructive=True
        )

    @pytest.mark.parametrize(
        "snapshot_path", sorted(SNAPSHOTS_DIR.glob("*.tools.json"))
    )
    def test_snapshot_connectors_enforce_host_capabilities(
        self, snapshot_path: Path
    ) -> None:
        payload = json.loads(snapshot_path.read_text("utf-8"))
        slug = payload["service"]
        definition = CATALOG[slug].definition
        flags = (
            {definition.feature_flag: True}
            if definition.feature_flag is not None
            else {}
        )
        broker = self._broker_for(definition, flags)

        # Host without tool_levels=True is ALWAYS refused (403)
        with pytest.raises(ServiceError) as exc:
            broker.require_level_enforcement(
                slug, enforces=False, enforces_destructive=False
            )
        assert exc.value.status_code == 403

        needs_destructive = definition.tools is not None and (
            definition.tools.mode == "classified" or bool(definition.tools.destructive)
        )
        if needs_destructive:
            with pytest.raises(ServiceError) as exc2:
                broker.require_level_enforcement(
                    slug, enforces=True, enforces_destructive=False
                )
            assert exc2.value.status_code == 403
        else:
            # Non-destructive vendor_labels connector remains compatible with older hosts
            broker.require_level_enforcement(
                slug, enforces=True, enforces_destructive=False
            )

        # Host with both capabilities succeeds
        broker.require_level_enforcement(
            slug, enforces=True, enforces_destructive=True
        )

    def test_replace_adapter_refuses_flag_gated_service_when_flag_off(self) -> None:
        definition = _minimal_oauth_definition(
            slug="demo-beta", feature_flag=BETA_CONNECTORS
        )
        broker = self._broker_for(definition, {BETA_CONNECTORS: False})
        broker.replace_adapter("demo-beta", object())  # type: ignore[arg-type]
        assert "demo-beta" not in broker._adapters


class TestPastedParamsUnwrapping:
    def test_direct_and_wrapped_loopback_redirect_to(self) -> None:
        from switch_core.connections.flows import pasted_params

        direct = pasted_params(
            "http://127.0.0.1:39235/switch-services/callback?code=abc%3A123&state=st1"
        )
        assert direct == {"code": "abc:123", "state": "st1"}

        wrapped = pasted_params(
            "https://mcp.vendor.test/callback/success?"
            "redirectTo=http%3A%2F%2F127.0.0.1%3A39235%2Fswitch-services%2Fcallback"
            "%3Fcode%3Dabc%253A123%26state%3Dst1"
        )
        assert wrapped == {"code": "abc:123", "state": "st1"}

        # Rejects non-loopback outer URL with no loopback redirectTo
        assert pasted_params("https://evil.example.test/cb?code=abc&state=st1") is None
        # Rejects redirectTo pointing to a non-loopback host
        assert (
            pasted_params(
                "https://mcp.vendor.test/callback/success?"
                "redirectTo=https%3A%2F%2Fevil.example.test%2Fcb%3Fcode%3Dabc%26state%3Dst1"
            )
            is None
        )
