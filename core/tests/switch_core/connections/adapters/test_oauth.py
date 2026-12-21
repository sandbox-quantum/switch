"""The generic OAuth/MCP adapter against a fake vendor's HTTP side.

These are the conformance tests a pass-through OAuth vendor's catalog entry
is held to: discovery, sign-in with PKCE, the account's id, refresh as the
vendor rotates or keeps its refresh tokens, a token handed out that the
vendor's MCP server accepts and Switch never revokes, and disconnect. Only
the vendor's HTTP side is faked.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import Principal, ServiceBroker
from switch_core.connections.loader import CATALOG, ConnectionDefinition
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_vendor import (
    IDENTITY_URL,
    ISSUER,
    MCP_URL,
    STATIC_CLIENT_ID,
    STATIC_CLIENT_SECRET,
    FakeOAuthServer,
    FakeSites,
    s256,
)
from tests.switch_core.connections.test_broker import _user, pass_through_catalog
from tests.switch_core.connections.test_loader import (
    CHOICES_ENTRY,
    CLI_ENTRY,
    OAUTH_ENTRY,
)
from tests.switch_core.gateway.agent_route_harness import add_agent

STATIC = OAUTH_ENTRY.replace(
    "    registration: dynamic\n",
    "    registration: static\n    client_settings: EXAMPLE\n",
)
STORE = ServiceConnectionStore()
REDIRECT = "http://127.0.0.1:43123/callback"


def _definition(text: str = STATIC) -> ConnectionDefinition:
    return ConnectionDefinition.model_validate(yaml.safe_load(text))


def _adapter(
    vendor: FakeOAuthServer, text: str = STATIC
) -> tuple[OAuthAdapter, httpx.AsyncClient]:
    http = vendor.client()
    client = StaticClient(
        OAuthClientCredentials(
            STATIC_CLIENT_ID,
            STATIC_CLIENT_SECRET,
            authentication=None,
            pinned_choices={},
        )
    )
    return OAuthAdapter(_definition(text), client, http), http


def _request(resources: dict | None = None) -> IssueRequest:
    return IssueRequest(
        service="example",
        access="write",
        reach={"scopes": ["read:items", "write:items"]},
        resources=resources or {},
        pasted=False,
    )


async def _sign_in(adapter: OAuthAdapter, vendor: FakeOAuthServer) -> ConnectionSecret:
    verifier = secrets.token_urlsafe(48)
    url = await adapter.authorization_url(
        redirect_uri=REDIRECT,
        state="state-1",
        code_challenge=s256(verifier),
        scopes=["read:items", "write:items"],
        choices={},
    )
    back = parse_qs(urlsplit(vendor.authorize(url)).query)
    signed_in = await adapter.exchange_code(
        code=back["code"][0],
        verifier=verifier,
        redirect_uri=REDIRECT,
        scopes=["read:items", "write:items"],
        choices={},
    )
    return signed_in.secret


@pytest.fixture
def vendor() -> FakeOAuthServer:
    return FakeOAuthServer()


class TestDiscovery:
    async def test_finds_the_endpoints_from_the_mcp_servers_metadata(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(vendor)
        endpoints = await adapter.endpoints({})
        assert endpoints.authorization == f"{ISSUER}/authorize"
        assert endpoints.token == f"{ISSUER}/token"
        assert endpoints.registration == f"{ISSUER}/register"
        assert endpoints.resource == MCP_URL
        await adapter.endpoints({})
        assert (
            vendor.paths.count(f"{ISSUER}/.well-known/oauth-authorization-server") == 1
        )

    async def test_the_catalogs_endpoints_need_no_discovery(self, vendor) -> None:
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                "    client_settings: EXAMPLE\n"
                f"    authorization_url: {ISSUER}/authorize\n"
                f"    token_url: {ISSUER}/token\n",
            ),
        )
        endpoints = await adapter.endpoints({})
        assert (endpoints.token, endpoints.resource) == (f"{ISSUER}/token", None)
        assert vendor.paths == []

    async def test_refuses_metadata_over_64_kib(self, vendor) -> None:
        vendor.metadata["padding"] = "x" * (64 * 1024)
        adapter, _ = _adapter(vendor)
        with pytest.raises(ServiceAdapterError, match="too large"):
            await adapter.endpoints({})

    async def test_refuses_a_server_without_pkce(self, vendor) -> None:
        vendor.metadata["code_challenge_methods_supported"] = ["plain"]
        adapter, _ = _adapter(vendor)
        with pytest.raises(ServiceAdapterError, match="S256"):
            await adapter.endpoints({})

    async def test_refuses_an_endpoint_that_is_not_https(self, vendor) -> None:
        vendor.metadata["token_endpoint"] = "http://auth.example.test/token"
        adapter, _ = _adapter(vendor)
        with pytest.raises(ServiceAdapterError, match="token endpoint is not an https"):
            await adapter.endpoints({})

    async def test_a_vendor_that_is_down_is_unavailable(self, vendor) -> None:
        vendor.fail[f"{ISSUER}/.well-known/oauth-authorization-server"] = (503, {})
        adapter, _ = _adapter(vendor)
        with pytest.raises(ServiceUnavailableError):
            await adapter.endpoints({})


class TestSignIn:
    async def test_signs_in_with_pkce_for_the_mcp_server(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        verifier = secrets.token_urlsafe(48)
        url = await adapter.authorization_url(
            redirect_uri=REDIRECT,
            state="state-1",
            code_challenge=s256(verifier),
            scopes=["read:items", "write:items"],
            choices={},
        )
        query = parse_qs(urlsplit(url).query)
        assert query["client_id"] == [STATIC_CLIENT_ID]
        assert query["redirect_uri"] == [REDIRECT]
        assert query["scope"] == ["read:items write:items"]
        assert query["state"] == ["state-1"]
        assert query["code_challenge_method"] == ["S256"]
        assert query["resource"] == [MCP_URL]
        assert "client_secret" not in url

        back = parse_qs(urlsplit(vendor.authorize(url)).query)
        signed_in = await adapter.exchange_code(
            code=back["code"][0],
            verifier=verifier,
            redirect_uri=REDIRECT,
            scopes=["read:items", "write:items"],
            choices={},
        )
        secret = signed_in.secret
        assert secret.access_token in vendor.live_access
        assert secret.values["refresh_token"] in vendor.live_refresh
        assert secret.expires_at == pytest.approx(time.time() + 3600, abs=5)
        assert signed_in.granted_scopes == ["read:items", "write:items"]

    async def test_a_code_with_the_wrong_verifier_is_refused(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        url = await adapter.authorization_url(
            redirect_uri=REDIRECT,
            state="s",
            code_challenge=s256("the-real-verifier"),
            scopes=["read:items"],
            choices={},
        )
        back = parse_qs(urlsplit(vendor.authorize(url)).query)
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.exchange_code(
                code=back["code"][0],
                verifier="another-verifier",
                redirect_uri=REDIRECT,
                scopes=["read:items"],
                choices={},
            )

    async def test_reads_the_accounts_id_and_label(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("acct-1", "ada@example.test")

    async def test_a_numeric_account_id_is_read_as_text(self, vendor) -> None:
        vendor.account = {"id": 1001}
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("1001", "1001")

    async def test_an_account_without_an_id_is_refused(self, vendor) -> None:
        vendor.account = {"email": "ada@example.test"}
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="did not name the account"):
            await adapter.identify(secret.access_token or "", {})


INTROSPECTED = STATIC.replace(
    "    url: https://api.example.test/me\n"
    "    account_id: account.id\n"
    "    label: account.email\n",
    "    introspection: true\n"
    "    account_id: [workspace_id, user_id]\n"
    "    label: username\n",
)


class TestIntrospection:
    async def test_reads_the_workspace_and_user_the_vendor_says_the_token_is(
        self, vendor
    ) -> None:
        vendor.introspected["username"] = "Ada"
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("ws-1:user-1", "Ada")
        assert vendor.paths.count(f"{ISSUER}/introspect") == 1
        assert IDENTITY_URL not in vendor.paths

    async def test_asks_as_the_client_does_at_the_token_endpoint(self, vendor) -> None:
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        await adapter.identify(secret.access_token or "", {})
        [asked] = vendor.introspections
        assert asked == {
            "token": secret.access_token,
            "token_type_hint": "access_token",
            "client_id": STATIC_CLIENT_ID,
            "client_secret": STATIC_CLIENT_SECRET,
        }

    async def test_a_public_client_sends_only_its_id(self, vendor) -> None:
        vendor.clients["public-client"] = None
        http = vendor.client()
        adapter = OAuthAdapter(
            _definition(INTROSPECTED),
            StaticClient(
                OAuthClientCredentials(
                    "public-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert identity.account_id == "ws-1:user-1"
        [asked] = vendor.introspections
        assert set(asked) == {"token", "token_type_hint", "client_id"}

    async def test_an_inactive_token_names_no_account(self, vendor) -> None:
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        vendor.live_access.clear()
        with pytest.raises(ReauthorizationRequiredError, match="not active"):
            await adapter.identify(secret.access_token or "", {})

    @pytest.mark.parametrize("active", ["missing", "true", 1, None])
    async def test_only_active_true_names_an_account(self, vendor, active) -> None:
        if active == "missing":
            vendor.introspect_without_active = True
        else:
            vendor.introspected["active"] = active
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ReauthorizationRequiredError, match="not active"):
            await adapter.identify(secret.access_token or "", {})

    async def test_the_ids_in_the_token_response_are_never_read(self, vendor) -> None:
        vendor.token_extras = {"workspace_id": "from-token", "user_id": "from-token"}
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        assert "workspace_id" not in secret.values
        identity = await adapter.identify(secret.access_token or "", {})
        assert identity.account_id == "ws-1:user-1"

    async def test_asks_with_basic_where_the_vendor_takes_only_that(
        self, vendor
    ) -> None:
        vendor.metadata["token_endpoint_auth_methods_supported"] = [
            "client_secret_basic"
        ]
        sent: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return vendor.handle(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(record))
        client = StaticClient(
            OAuthClientCredentials(
                STATIC_CLIENT_ID,
                STATIC_CLIENT_SECRET,
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(_definition(INTROSPECTED), client, http)
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert identity.account_id == "ws-1:user-1"
        [asked] = [r for r in sent if r.url.path == "/introspect"]
        assert asked.headers["authorization"].startswith("Basic ")
        [form] = vendor.introspections
        assert "client_secret" not in form

    @pytest.mark.parametrize("missing", ["workspace_id", "user_id"])
    async def test_an_answer_without_both_ids_is_refused(self, vendor, missing) -> None:
        del vendor.introspected[missing]
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="did not name the account"):
            await adapter.identify(secret.access_token or "", {})

    @pytest.mark.parametrize("value", ["", "   ", True, None, ["ws-1"], {"id": "ws-1"}])
    async def test_an_id_that_is_not_one_value_is_refused(self, vendor, value) -> None:
        vendor.introspected["workspace_id"] = value
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="did not name the account"):
            await adapter.identify(secret.access_token or "", {})

    async def test_a_separator_inside_an_id_names_no_other_account(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        vendor.introspected.update(workspace_id="a:b", user_id="c")
        first = await adapter.identify(secret.access_token or "", {})
        vendor.introspected.update(workspace_id="a", user_id="b:c")
        second = await adapter.identify(secret.access_token or "", {})
        assert (first.account_id, second.account_id) == ("a%3Ab:c", "a:b%3Ac")

    async def test_without_an_advertised_endpoint_no_account_is_named(
        self, vendor
    ) -> None:
        secret = await _sign_in(_adapter(vendor, INTROSPECTED)[0], vendor)
        del vendor.metadata["introspection_endpoint"]
        adapter, _ = _adapter(vendor, INTROSPECTED)
        with pytest.raises(ServiceAdapterError, match="offers no token introspection"):
            await adapter.identify(secret.access_token or "", {})
        assert vendor.introspections == []

    async def test_a_sign_in_without_introspection_is_refused_before_consent(
        self, vendor
    ) -> None:
        revocable = INTROSPECTED.replace(
            "    client_settings: EXAMPLE\n",
            "    client_settings: EXAMPLE\n    revocation_discovered: true\n",
        )
        secret = await _sign_in(_adapter(vendor, revocable)[0], vendor)
        del vendor.metadata["introspection_endpoint"]
        adapter, _ = _adapter(vendor, revocable)
        with pytest.raises(ServiceAdapterError, match="offers no token introspection"):
            await adapter.authorization_url(
                redirect_uri=REDIRECT,
                state="state-1",
                code_challenge=s256(secrets.token_urlsafe(48)),
                scopes=["read:items", "write:items"],
                choices={},
            )
        renewed = await adapter.refresh(secret)
        assert renewed.access_token in vendor.live_access
        await adapter.revoke_connection(renewed, "oauth")
        assert renewed.values["refresh_token"] not in vendor.live_refresh

    async def test_an_endpoint_that_is_not_https_is_refused(self, vendor) -> None:
        vendor.metadata["introspection_endpoint"] = "http://auth.example.test/x"
        adapter, _ = _adapter(vendor, INTROSPECTED)
        with pytest.raises(ServiceAdapterError, match="introspection endpoint"):
            await adapter.endpoints({})

    async def test_a_refused_client_is_an_error_not_a_lapsed_sign_in(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(vendor, INTROSPECTED)
        secret = await _sign_in(adapter, vendor)
        vendor.clients[STATIC_CLIENT_ID] = "SYNTHETIC-ROTATED-SECRET"
        with pytest.raises(ServiceAdapterError, match="HTTP 401") as raised:
            await adapter.identify(secret.access_token or "", {})
        assert not isinstance(raised.value, ReauthorizationRequiredError)

    async def test_a_get_identity_reads_several_paths_too(self, vendor) -> None:
        vendor.account = {"id": 7, "org": "org-1", "email": "ada@example.test"}
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    account_id: account.id\n",
                "    account_id: [account.org, account.id]\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("org-1:7", "ada@example.test")
        assert vendor.introspections == []


class TestRevocationDomain:
    """From #1747: a vendor that revokes only on each customer's own host."""

    INSTANCE = "https://acme.my.example.test"
    ENTRY = STATIC.replace(
        "    registration: static\n",
        "    registration: static\n"
        f"    revocation_url: {ISSUER}/revoke\n"
        "    revocation_domain: example.test\n",
    )
    SHARED = STATIC.replace(
        "    registration: static\n",
        f"    registration: static\n    revocation_url: {ISSUER}/revoke\n",
    )

    async def test_revokes_on_the_customers_host(self, vendor) -> None:
        vendor.instance_url = self.INSTANCE
        adapter, _ = _adapter(vendor, self.ENTRY)
        secret = await _sign_in(adapter, vendor)
        assert secret.values["instance_url"] == self.INSTANCE
        assert await adapter.revoke_connection(secret, "oauth") is True
        assert [r["token"] for r in vendor.revoked] == [secret.values["refresh_token"]]

    async def test_keeps_the_host_through_a_refresh_that_names_none(
        self, vendor
    ) -> None:
        vendor.instance_url = self.INSTANCE
        adapter, _ = _adapter(vendor, self.ENTRY)
        secret = await _sign_in(adapter, vendor)
        vendor.instance_url = None
        renewed = await adapter.refresh(secret)
        assert renewed.values["instance_url"] == self.INSTANCE

    @pytest.mark.parametrize(
        ("instance", "says"),
        [
            ("https://attacker.test", "outside example.test"),
            ("https://example.test.attacker.test", "outside example.test"),
            ("http://acme.my.example.test", "https"),
            ("https://attacker.test\\.example.test", "outside example.test"),
            ("https://attacker.test%2F.example.test", "outside example.test"),
        ],
        ids=[
            "another domain",
            "the domain as a prefix",
            "plain http",
            "a backslash in the host",
            "an escaped slash in the host",
        ],
    )
    async def test_refuses_any_other_host_at_sign_in(
        self, vendor, instance: str, says: str
    ) -> None:
        vendor.instance_url = instance
        adapter, _ = _adapter(vendor, self.ENTRY)
        with pytest.raises(ServiceAdapterError, match=says):
            await _sign_in(adapter, vendor)

    async def test_refuses_a_refresh_that_names_another_host(self, vendor) -> None:
        vendor.instance_url = self.INSTANCE
        adapter, _ = _adapter(vendor, self.ENTRY)
        secret = await _sign_in(adapter, vendor)
        vendor.instance_url = "https://attacker.test"
        with pytest.raises(ServiceAdapterError, match="outside example.test"):
            await adapter.refresh(secret)

    async def test_sends_nothing_to_a_stored_host_outside_the_domain(
        self, vendor
    ) -> None:
        vendor.instance_url = self.INSTANCE
        adapter, _ = _adapter(vendor, self.ENTRY)
        secret = await _sign_in(adapter, vendor)
        tampered = ConnectionSecret(
            {**secret.values, "instance_url": "https://attacker.test"}
        )
        with pytest.raises(ServiceAdapterError, match="outside example.test"):
            await adapter.revoke_connection(tampered, "oauth")
        assert vendor.revoked == []

    async def test_a_redirect_from_the_shared_host_is_not_a_revocation(
        self, vendor
    ) -> None:
        vendor.instance_url = self.INSTANCE
        adapter, _ = _adapter(vendor, self.SHARED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="302"):
            await adapter.revoke_connection(secret, "oauth")
        assert vendor.revoked == []


LISTED = STATIC.replace(
    "    account_id: account.id\n    label: account.email\n",
    "    account_id: 0.id\n    label: 0.name\n",
)


class TestAnAccountInAList:
    async def test_reads_the_one_account_the_list_holds(self, vendor) -> None:
        vendor.identity_answer = [{"id": "org-1", "name": "Ada's org"}]
        adapter, _ = _adapter(vendor, LISTED)
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("org-1", "Ada's org")

    @pytest.mark.parametrize("count", [0, 2])
    async def test_a_list_without_exactly_one_account_is_refused(
        self, vendor, count
    ) -> None:
        vendor.identity_answer = [
            {"id": f"org-{n}", "name": f"Org {n}"} for n in range(count)
        ]
        adapter, _ = _adapter(vendor, LISTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(
            ServiceAdapterError, match=f"answered with {count} accounts"
        ):
            await adapter.identify(secret.access_token or "", {})

    async def test_an_object_where_a_list_is_named_names_no_account(
        self, vendor
    ) -> None:
        vendor.identity_answer = {"id": "org-1", "name": "Ada's org"}
        adapter, _ = _adapter(vendor, LISTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="did not name the account"):
            await adapter.identify(secret.access_token or "", {})

    async def test_a_list_inside_the_answer_is_indexed_too(self, vendor) -> None:
        vendor.identity_answer = {"data": {"orgs": [{"id": 42, "name": "Ada"}]}}
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    account_id: account.id\n    label: account.email\n",
                "    account_id: data.orgs.0.id\n    label: data.orgs.0.name\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        identity = await adapter.identify(secret.access_token or "", {})
        assert (identity.account_id, identity.label) == ("42", "Ada")

    async def test_an_answer_that_is_neither_object_nor_list_is_refused(
        self, vendor
    ) -> None:
        vendor.identity_answer = "org-1"
        adapter, _ = _adapter(vendor, LISTED)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="not a JSON object or list"):
            await adapter.identify(secret.access_token or "", {})


class TestRefresh:
    async def test_a_rotating_refresh_spends_the_old_token(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        renewed = await adapter.refresh(secret)
        assert renewed.access_token != secret.access_token
        assert renewed.values["refresh_token"] != secret.values["refresh_token"]
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.refresh(secret)
        assert vendor.token_requests[-1]["resource"] == MCP_URL

    async def test_sends_the_secret_as_basic_where_the_vendor_takes_only_that(
        self, vendor
    ) -> None:
        vendor.metadata["token_endpoint_auth_methods_supported"] = [
            "client_secret_basic",
            "none",
        ]
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        await adapter.refresh(secret)
        assert len(vendor.token_requests) == 2
        assert not any("client_secret" in form for form in vendor.token_requests)

    async def test_sends_the_secret_in_the_body_where_the_vendor_lists_that(
        self, vendor
    ) -> None:
        vendor.metadata["token_endpoint_auth_methods_supported"] = [
            "client_secret_basic",
            "client_secret_post",
        ]
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        await adapter.refresh(secret)
        assert [form.get("client_secret") for form in vendor.token_requests] == [
            STATIC_CLIENT_SECRET,
            STATIC_CLIENT_SECRET,
        ]

    async def test_metadata_listing_no_methods_means_basic(self, vendor) -> None:
        del vendor.metadata["token_endpoint_auth_methods_supported"]
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        await adapter.refresh(secret)
        assert len(vendor.token_requests) == 2
        assert not any("client_secret" in form for form in vendor.token_requests)

    async def test_a_basic_secret_is_form_urlencoded(self, vendor) -> None:
        unusual = "a+b/c:d%e f="
        vendor.clients[STATIC_CLIENT_ID] = unusual
        vendor.metadata["token_endpoint_auth_methods_supported"] = [
            "client_secret_basic"
        ]
        client = StaticClient(
            OAuthClientCredentials(
                STATIC_CLIENT_ID, unusual, authentication=None, pinned_choices={}
            )
        )
        adapter = OAuthAdapter(_definition(), client, vendor.client())
        secret = await _sign_in(adapter, vendor)
        assert (await adapter.refresh(secret)).access_token in vendor.live_access

    async def test_a_reusable_refresh_token_is_kept(self) -> None:
        vendor = FakeOAuthServer(rotating=False)
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        renewed = await adapter.refresh(secret)
        assert renewed.access_token != secret.access_token
        assert renewed.values["refresh_token"] == secret.values["refresh_token"]
        assert (await adapter.refresh(renewed)).access_token is not None

    async def test_a_vendor_that_is_down_is_retried_later(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        vendor.fail[f"{ISSUER}/token"] = (502, {})
        with pytest.raises(ServiceUnavailableError):
            await adapter.refresh(secret)

    async def test_a_response_without_an_expiry_is_refused(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        vendor.fail[f"{ISSUER}/token"] = (
            200,
            {"access_token": "x", "token_type": "Bearer", "refresh_token": "y"},
        )
        with pytest.raises(ServiceAdapterError, match="when its access token expires"):
            await adapter.refresh(secret)


class TestIssue:
    async def test_hands_out_the_owners_token_which_the_mcp_server_takes(
        self, vendor
    ) -> None:
        adapter, http = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        expires_at = datetime.now(UTC) + timedelta(minutes=50)
        issued = await adapter.issue(
            AccessToken(secret.access_token or "", expires_at), _request()
        )
        assert issued.token == secret.access_token
        assert (issued.expires_at, issued.resources, issued.revocable) == (
            expires_at,
            {},
            False,
        )
        response = await http.post(
            MCP_URL,
            headers={"Authorization": f"Bearer {issued.token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert response.json()["result"]["tools"][0]["name"] == "search_items"
        refused = await http.post(
            MCP_URL, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert refused.status_code == 401
        assert "resource_metadata" in refused.headers["www-authenticate"]

    async def test_a_grant_names_no_resources(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        assert await adapter.check_grant("token", _request()) == {}
        with pytest.raises(ServiceAdapterError, match="names no resources"):
            await adapter.check_grant("token", _request({"project": "ABC"}))

    async def test_never_revokes_one_issued_token(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        with pytest.raises(ServiceAdapterError, match="cannot be revoked alone"):
            await adapter.revoke_issued("token")
        assert vendor.revoked == []

    def test_says_the_grant_acts_as_the_owner(self, vendor) -> None:
        adapter, _ = _adapter(vendor)
        assert adapter.summary("Planner", "write", {}) == (
            "Planner reads and writes Example as you."
        )
        assert adapter.summary("Planner", "read", {}) == "Planner reads Example as you."


class TestCommandLineTool:
    """An entry whose tool is the vendor's CLI has no MCP server to discover
    from: it signs in and revokes where the catalog says."""

    async def test_signs_in_and_revokes_at_the_catalogs_endpoints(self, vendor) -> None:
        adapter, _ = _adapter(vendor, CLI_ENTRY)
        secret = await _sign_in(adapter, vendor)
        [authorization] = vendor.authorizations
        assert "resource" not in authorization
        assert "resource" not in vendor.token_requests[0]
        await adapter.revoke_connection(secret, "oauth")
        assert [r["token"] for r in vendor.revoked] == [secret.values["refresh_token"]]
        assert not any("mcp.example.test" in path for path in vendor.paths)


UNDATED = CLI_ENTRY.replace(
    "    token_url: https://auth.example.test/token\n",
    "    token_url: https://auth.example.test/token\n"
    f"    introspection_url: {ISSUER}/introspect\n"
    "    token_expiry: introspection\n",
)


class TestExpiryFromIntrospection:
    """A vendor whose token answer names no expiry (Salesforce's opaque
    tokens): the token's `exp` is asked for at the introspection endpoint."""

    async def test_a_sign_in_takes_its_expiry_from_introspection(self, vendor) -> None:
        vendor.undated = True
        adapter, _ = _adapter(vendor, UNDATED)
        before = time.time()
        secret = await _sign_in(adapter, vendor)
        assert before + 3590 < secret.expires_at < time.time() + 3601
        [asked] = vendor.introspections
        assert asked["token"] == secret.access_token
        assert asked["client_id"] == STATIC_CLIENT_ID

    async def test_a_refresh_asks_again_for_the_new_token(self, vendor) -> None:
        vendor.undated = True
        adapter, _ = _adapter(vendor, UNDATED)
        secret = await _sign_in(adapter, vendor)
        renewed = await adapter.refresh(secret)
        assert [asked["token"] for asked in vendor.introspections] == [
            secret.access_token,
            renewed.access_token,
        ]
        assert renewed.expires_at > time.time() + 3590

    async def test_a_token_answer_that_names_its_expiry_is_refused(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(vendor, UNDATED)
        with pytest.raises(ServiceAdapterError, match="says when its access token"):
            await _sign_in(adapter, vendor)
        assert vendor.introspections == []

    async def test_an_answer_without_an_expiry_is_refused(self, vendor) -> None:
        vendor.undated = True
        vendor.introspected["exp"] = "soon"
        adapter, _ = _adapter(vendor, UNDATED)
        with pytest.raises(ServiceAdapterError, match="did not say when"):
            await _sign_in(adapter, vendor)

    async def test_an_expiry_already_past_is_refused(self, vendor) -> None:
        vendor.undated = True
        vendor.introspected["exp"] = int(time.time()) - 5
        adapter, _ = _adapter(vendor, UNDATED)
        with pytest.raises(ServiceAdapterError, match="did not say when"):
            await _sign_in(adapter, vendor)

    async def test_a_refused_introspection_is_said(self, vendor) -> None:
        vendor.undated = True
        vendor.fail[f"{ISSUER}/introspect"] = (403, {"error": "forbidden"})
        adapter, _ = _adapter(vendor, UNDATED)
        with pytest.raises(ServiceAdapterError, match="would not say when"):
            await _sign_in(adapter, vendor)


class TestChoices:
    """An entry whose URLs name a choice calls the vendor where each sign-in,
    and each connection made with it, chose."""

    def _adapter(self, text: str = CHOICES_ENTRY) -> tuple[OAuthAdapter, FakeSites]:
        sites = FakeSites("example.test", "eu.example.test")
        client = StaticClient(
            OAuthClientCredentials(
                STATIC_CLIENT_ID,
                STATIC_CLIENT_SECRET,
                authentication=None,
                pinned_choices={},
            )
        )
        definition = _definition(
            text.replace(
                "    registration: dynamic\n",
                "    registration: static\n    client_settings: EXAMPLE\n",
            )
        )
        return OAuthAdapter(definition, client, sites.client()), sites

    async def test_discovers_each_sites_endpoints_once(self) -> None:
        adapter, sites = self._adapter()
        here = await adapter.endpoints({"site": "example.test"})
        there = await adapter.endpoints({"site": "eu.example.test"})
        assert (here.token, here.resource) == (
            "https://auth.example.test/token",
            "https://mcp.example.test/v1/mcp",
        )
        assert (there.token, there.resource) == (
            "https://auth.eu.example.test/token",
            "https://mcp.eu.example.test/v1/mcp",
        )
        await adapter.endpoints({"site": "eu.example.test"})
        metadata = "https://auth.eu.example.test/.well-known/oauth-authorization-server"
        assert sites["eu.example.test"].paths.count(metadata) == 1

    async def test_names_the_catalogs_endpoints_for_the_choice(self) -> None:
        adapter, sites = self._adapter(
            CHOICES_ENTRY.replace(
                "    redirect: [loopback, core]\n",
                "    redirect: [loopback, core]\n"
                "    authorization_url: https://auth.{site}/authorize\n"
                "    token_url: https://auth.{site}/token\n",
            )
        )
        endpoints = await adapter.endpoints({"site": "eu.example.test"})
        assert (endpoints.authorization, endpoints.token) == (
            "https://auth.eu.example.test/authorize",
            "https://auth.eu.example.test/token",
        )
        assert all(sites[site].paths == [] for site in sites.sites)

    async def test_a_sign_in_needs_a_choice_the_entry_offers(self) -> None:
        adapter, sites = self._adapter()
        with pytest.raises(ServiceAdapterError, match="Example site is required"):
            await adapter.endpoints({})
        with pytest.raises(ServiceAdapterError, match="must be one of"):
            await adapter.client_id({"site": "elsewhere.test"})
        assert all(sites[site].paths == [] for site in sites.sites)

    async def test_a_connection_for_a_choice_no_longer_offered_must_reconnect(
        self,
    ) -> None:
        adapter, sites = self._adapter()
        secret = ConnectionSecret(
            {"refresh_token": "kept", "choices": {"site": "gone.example.test"}}
        )
        with pytest.raises(ReauthorizationRequiredError, match="no longer offers"):
            await adapter.refresh(secret)
        assert all(sites[site].paths == [] for site in sites.sites)


class TestDisconnect:
    async def test_revokes_the_sign_in_where_the_catalog_names_how(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                f"    client_settings: EXAMPLE\n    revocation_url: {ISSUER}/revoke\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        assert await adapter.revoke_connection(secret, "oauth") is True
        [revoked] = vendor.revoked
        assert revoked["token"] == secret.values["refresh_token"]
        assert revoked["token_type_hint"] == "refresh_token"

    async def test_says_it_ended_nothing_where_the_vendor_knew_no_such_token(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                f"    client_settings: EXAMPLE\n    revocation_url: {ISSUER}/revoke\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        vendor.fail[f"{ISSUER}/revoke"] = (400, {"error": "invalid_token"})
        assert await adapter.revoke_connection(secret, "oauth") is False

    async def test_says_it_ended_nothing_where_there_was_no_token(self, vendor) -> None:
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                f"    client_settings: EXAMPLE\n    revocation_url: {ISSUER}/revoke\n",
            ),
        )
        assert await adapter.revoke_connection(ConnectionSecret({}), "oauth") is False
        assert not any(path == f"{ISSUER}/revoke" for path in vendor.paths)

    async def test_says_it_cannot_revoke_where_the_vendor_offers_no_revocation(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(vendor)
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(
            ConnectionNotRevocable,
            match="^Remove Switch under Connected apps in Example.$",
        ):
            await adapter.revoke_connection(secret, "oauth")
        assert vendor.revoked == []

    async def test_revokes_at_the_advertised_endpoint_where_the_catalog_says_to(
        self, vendor
    ) -> None:
        vendor.metadata["revocation_endpoint"] = f"{ISSUER}/revoke"
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                "    client_settings: EXAMPLE\n    revocation_discovered: true\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        await adapter.revoke_connection(secret, "oauth")
        [revoked] = vendor.revoked
        assert revoked["token"] == secret.values["refresh_token"]
        assert secret.values["refresh_token"] not in vendor.live_refresh

    async def test_says_so_where_the_advertised_endpoint_is_missing(
        self, vendor
    ) -> None:
        del vendor.metadata["revocation_endpoint"]
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                "    client_settings: EXAMPLE\n    revocation_discovered: true\n",
            ),
        )
        secret = await _sign_in(adapter, vendor)
        with pytest.raises(ServiceAdapterError, match="no way to revoke") as raised:
            await adapter.revoke_connection(secret, "oauth")
        assert not isinstance(raised.value, ConnectionNotRevocable)


class TestWhereTheMetadataIs:
    async def test_follows_the_metadata_the_servers_401_names(self, vendor) -> None:
        vendor.resource_metadata_path = "/resource-metadata/v1"
        adapter, _ = _adapter(vendor)
        endpoints = await adapter.endpoints({})
        assert endpoints.token == f"{ISSUER}/token"
        assert "https://mcp.example.test/resource-metadata/v1" in vendor.paths
        # Never the host's root metadata, which describes another server.
        assert (
            "https://mcp.example.test/.well-known/oauth-protected-resource"
            not in vendor.paths
        )

    async def test_falls_back_to_the_well_known_address(self, vendor) -> None:
        vendor.advertise = False
        adapter, _ = _adapter(vendor)
        endpoints = await adapter.endpoints({})
        assert endpoints.token == f"{ISSUER}/token"
        assert (
            "https://mcp.example.test/.well-known/oauth-protected-resource/v1/mcp"
            in vendor.paths
        )

    @pytest.mark.parametrize(
        "metadata_url",
        [
            "https://attacker.example/metadata.json",
            "https://mcp.example.test:8443/resource-metadata/v1",
            "https://mcp.example.test:99999/resource-metadata/v1",
        ],
    )
    async def test_refuses_resource_metadata_on_another_origin(
        self, vendor, metadata_url
    ) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if (
                f"{request.url.scheme}://{request.url.host}{request.url.path}"
                == MCP_URL
            ):
                vendor.paths.append(MCP_URL)
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}"'
                    },
                )
            return vendor.handle(request)

        base, _ = _adapter(vendor)
        adapter = OAuthAdapter(
            _definition(),
            base._client,
            httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )
        with pytest.raises(
            ServiceAdapterError, match="names resource metadata on another origin"
        ) as raised:
            await adapter.endpoints({})
        assert metadata_url not in str(raised.value)
        assert vendor.paths == [MCP_URL]

    async def test_accepts_resource_metadata_with_default_port_and_uppercase_host(
        self, vendor
    ) -> None:
        vendor.resource_metadata_path = "/resource-metadata/v1"

        def respond(request: httpx.Request) -> httpx.Response:
            if (
                f"{request.url.scheme}://{request.url.host}{request.url.path}"
                == MCP_URL
            ):
                vendor.paths.append(MCP_URL)
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Bearer resource_metadata="https://MCP.EXAMPLE.TEST:443/resource-metadata/v1"'
                        )
                    },
                )
            return vendor.handle(request)

        base, _ = _adapter(vendor)
        adapter = OAuthAdapter(
            _definition(),
            base._client,
            httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )
        endpoints = await adapter.endpoints({})
        assert endpoints.token == f"{ISSUER}/token"
        assert "https://mcp.example.test/resource-metadata/v1" in vendor.paths

    async def test_asks_for_consent_where_the_catalog_says_to(self, vendor) -> None:
        adapter, _ = _adapter(
            vendor,
            STATIC.replace(
                "    client_settings: EXAMPLE\n",
                "    client_settings: EXAMPLE\n    prompt: consent\n",
            ),
        )
        await _sign_in(adapter, vendor)
        assert vendor.authorizations[-1]["prompt"] == "consent"
        plain, _ = _adapter(vendor)
        await _sign_in(plain, vendor)
        assert "prompt" not in vendor.authorizations[-1]

    async def test_sends_the_catalogs_extra_parameters_with_every_authorization(
        self, vendor
    ) -> None:
        adapter, _ = _adapter(
            vendor,
            CLI_ENTRY.replace(
                "    client_settings: EXAMPLE\n",
                "    client_settings: EXAMPLE\n"
                "    authorization_params:\n"
                "      access_type: offline\n"
                "      include_granted_scopes: 'false'\n",
            ),
        )
        await _sign_in(adapter, vendor)
        await _sign_in(adapter, vendor)
        for authorization in vendor.authorizations:
            assert authorization["access_type"] == "offline"
            assert authorization["include_granted_scopes"] == "false"
            assert authorization["redirect_uri"] == REDIRECT
        plain, _ = _adapter(vendor, CLI_ENTRY)
        await _sign_in(plain, vendor)
        assert "access_type" not in vendor.authorizations[-1]


_UNSET = object()


def _advertising(vendor: FakeOAuthServer, resource: object) -> httpx.AsyncClient:
    """The vendor, with its MCP server's metadata naming `resource`, or no
    `resource` where it is `_UNSET`."""

    def respond(request: httpx.Request) -> httpx.Response:
        response = vendor.handle(request)
        if request.url.path != vendor.resource_metadata_path:
            return response
        body = response.json()
        if resource is _UNSET:
            del body["resource"]
        else:
            body["resource"] = resource
        return httpx.Response(response.status_code, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


def _advertising_adapter(vendor: FakeOAuthServer, resource: object) -> OAuthAdapter:
    adapter, _ = _adapter(vendor)
    return OAuthAdapter(_definition(), adapter._client, _advertising(vendor, resource))


class TestAdvertisedResource:
    @pytest.mark.parametrize(
        "advertised",
        [
            MCP_URL,
            f"{MCP_URL}/",
            "https://mcp.example.test/v1",
            "https://mcp.example.test",
            "https://MCP.EXAMPLE.TEST/v1",
            "https://mcp.example.test:443/v1/mcp",
            "https://mcp.example.test:443",
        ],
    )
    async def test_accepts_a_resource_that_covers_the_server(
        self, vendor, advertised
    ) -> None:
        endpoints = await _advertising_adapter(vendor, advertised).endpoints({})
        assert endpoints.resource == advertised

    @pytest.mark.parametrize(
        "advertised",
        [
            "https://api.other.example/v1/mcp",
            "https://mcp.example.test:8443/v1/mcp",
            "https://mcp.example.test:0/v1/mcp",
            "https://mcp.example.test:99999/v1/mcp",
            f"{MCP_URL}?tenant=1",
            f"{MCP_URL}?",
            f"{MCP_URL}#part",
            f"{MCP_URL}2",
            "https://mcp.example.test/v1/mc",
            f"{MCP_URL}/tools",
            "https://mcp.example.test/v0",
        ],
    )
    async def test_refuses_a_resource_for_another_server(
        self, vendor, advertised
    ) -> None:
        adapter = _advertising_adapter(vendor, advertised)
        with pytest.raises(
            ServiceAdapterError, match="names another server as its resource"
        ) as raised:
            await adapter.endpoints({})
        assert advertised not in str(raised.value)
        assert f"{ISSUER}/.well-known/oauth-authorization-server" not in vendor.paths

    @pytest.mark.parametrize(
        "advertised",
        [
            "http://mcp.example.test",
            "file:///tmp/resource",
            "https://",
            "https://user:pass@mcp.example.test",
            None,
        ],
    )
    async def test_refuses_a_resource_that_is_not_an_https_url(
        self, vendor, advertised
    ) -> None:
        adapter = _advertising_adapter(vendor, advertised)
        with pytest.raises(ServiceAdapterError, match="resource identifier"):
            await adapter.endpoints({})

    async def test_refuses_the_hosts_root_metadata_for_another_server(
        self, vendor
    ) -> None:
        vendor.advertise = False
        vendor.fail[
            "https://mcp.example.test/.well-known/oauth-protected-resource/v1/mcp"
        ] = (404, {})
        adapter, _ = _adapter(vendor)
        with pytest.raises(
            ServiceAdapterError, match="names another server as its resource"
        ):
            await adapter.endpoints({})
        assert (
            "https://mcp.example.test/.well-known/oauth-protected-resource"
            in vendor.paths
        )
        assert not any("legacy.example.test" in path for path in vendor.paths)

    async def test_sends_an_origin_resource_in_every_request(self, vendor) -> None:
        origin = "https://mcp.example.test"
        adapter = _advertising_adapter(vendor, origin)
        secret = await _sign_in(adapter, vendor)
        await adapter.refresh(secret)
        assert vendor.authorizations[-1]["resource"] == origin
        assert vendor.token_requests[0]["grant_type"] == "authorization_code"
        assert vendor.token_requests[0]["resource"] == origin
        assert vendor.token_requests[-1]["grant_type"] == "refresh_token"
        assert vendor.token_requests[-1]["resource"] == origin

    async def test_uses_the_mcp_url_where_no_resource_is_advertised(
        self, vendor
    ) -> None:
        endpoints = await _advertising_adapter(vendor, _UNSET).endpoints({})
        assert endpoints.resource == MCP_URL

    async def test_names_no_resource_where_the_entry_omits_it(self, vendor) -> None:
        adapter = OAuthAdapter(
            _definition(
                STATIC.replace(
                    "    redirect: [loopback, core]\n",
                    "    redirect: [loopback, core]\n    omit_resource: true\n",
                )
            ),
            _adapter(vendor)[0]._client,
            _advertising(vendor, "https://mcp.example.test"),
        )
        assert (await adapter.endpoints({})).resource is None
        secret = await _sign_in(adapter, vendor)
        await adapter.refresh(secret)
        assert "resource" not in vendor.authorizations[-1]
        assert [request.get("resource") for request in vendor.token_requests] == [
            None,
            None,
        ]


class TestThroughTheBroker:
    async def test_agents_renewing_at_once_refresh_a_rotating_sign_in_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        vendor,
        tmp_path: Path,
    ) -> None:
        adapter, _ = _adapter(vendor)
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=pass_through_catalog(tmp_path / "catalog"),
            adapters={"example": adapter},
            organization_apps=None,
            disabled={},
            store=STORE,
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=None,
            allow_non_expiring_keys=False,
        )
        secret = await _sign_in(adapter, vendor)
        # Due for renewal: inside the fifteen minutes a pass-through keeps.
        values = {**secret.values, "expires_at": time.time() + 600}
        async with session_factory() as session:
            owner = await _user(session, "ada")
            agents = [
                await add_agent(session, name=f"planner{i}", owner_id=owner.id)
                for i in range(3)
            ]
            await STORE.save_connection(
                session,
                user_id=owner.id,
                service="example",
                consent="write",
                granted_scopes=["read:items", "write:items"],
                account_id="acct-1",
                external_identity="ada@example.test",
                encrypted_secret=TEST_KEYRING.encrypt(json.dumps(values)),
                oauth_client_id=None,
                method="oauth",
                choices={},
            )
            for agent in agents:
                await STORE.save_grant(
                    session,
                    agent_id=agent.id,
                    owner_id=owner.id,
                    service="example",
                    access="write",
                    tool_mode="deny",
                    tools=[],
                    resources={},
                    chosen_resources={},
                    account_id="acct-1",
                    created_by=owner.id,
                    destructive_mode="off",
                    allowed_destructive_tools=[],
                )
            await session.commit()

        async def issue(agent_id: str):
            async with session_factory() as session:
                return await broker.issue(
                    session, agent_id, Principal.agent_key(), "example"
                )

        tokens = await asyncio.gather(*(issue(agent.id) for agent in agents))
        refreshes = [
            request
            for request in vendor.token_requests
            if request["grant_type"] == "refresh_token"
        ]
        assert len(refreshes) == 1
        assert len({token.token for token in tokens}) == 1
        assert tokens[0].token in vendor.live_access
        assert tokens[0].token != secret.access_token
        assert tokens[0].use_until <= datetime.now(UTC) + timedelta(hours=1)

        async with session_factory() as session:
            connection = await STORE.get_connection(session, owner.id, "example")
            assert connection is not None
            stored = json.loads(TEST_KEYRING.decrypt(connection.encrypted_secret))
        assert stored["refresh_token"] in vendor.live_refresh
        assert stored["access_token"] == tokens[0].token
        assert IDENTITY_URL not in vendor.paths

    async def test_disconnecting_a_vendor_without_revocation_says_so_plainly(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        vendor,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        adapter, _ = _adapter(vendor)
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=pass_through_catalog(tmp_path / "catalog"),
            adapters={"example": adapter},
            organization_apps=None,
            disabled={},
            store=STORE,
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=None,
            allow_non_expiring_keys=False,
        )
        secret = await _sign_in(adapter, vendor)
        async with session_factory() as session:
            owner = await _user(session, "ada")
            await STORE.save_connection(
                session,
                user_id=owner.id,
                service="example",
                consent="write",
                granted_scopes=["read:items", "write:items"],
                account_id="acct-1",
                external_identity="ada@example.test",
                encrypted_secret=TEST_KEYRING.encrypt(json.dumps(secret.values)),
                oauth_client_id=None,
                method="oauth",
                choices={},
            )
            await session.commit()

        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "example")

        assert warning is not None
        assert warning == "Remove Switch under Connected apps in Example."
        assert "could not revoke" not in warning
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        assert vendor.revoked == []
        async with session_factory() as session:
            assert await STORE.get_connection(session, owner.id, "example") is None


class TestTheShippedGitLabEntry:
    """GitLab's token must also reach the REST API (the identity read, and
    the calls its MCP tools make), so no sign-in names the MCP server as its
    `resource`."""

    async def test_no_sign_in_request_names_a_resource(self) -> None:
        sent: list[httpx.Request] = []

        def gitlab(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if request.url.path == "/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "example-access",
                        "token_type": "Bearer",
                        "expires_in": 7200,
                        "refresh_token": "example-refresh",
                        "scope": "mcp api read_user",
                    },
                )
            return httpx.Response(404)

        definition = CATALOG["gitlab"].definition
        assert definition.access is not None and definition.access.write is not None
        adapter = OAuthAdapter(
            definition,
            StaticClient(
                OAuthClientCredentials(
                    STATIC_CLIENT_ID,
                    STATIC_CLIENT_SECRET,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            httpx.AsyncClient(transport=httpx.MockTransport(gitlab)),
        )
        scopes = definition.access.write.scopes
        assert scopes is not None
        url = await adapter.authorization_url(
            redirect_uri=REDIRECT,
            state="s",
            code_challenge=s256("verifier"),
            scopes=scopes,
            choices={},
        )
        query = parse_qs(urlsplit(url).query)
        assert url.startswith("https://gitlab.com/oauth/authorize?")
        assert query["scope"] == [" ".join(scopes)]
        assert "resource" not in query
        signed_in = await adapter.exchange_code(
            code="example-code",
            verifier="verifier",
            redirect_uri=REDIRECT,
            scopes=scopes,
            choices={},
        )
        await adapter.refresh(signed_in.secret)
        assert [str(request.url) for request in sent] == [
            "https://gitlab.com/oauth/token"
        ] * 2
        for request in sent:
            assert "resource" not in parse_qs(request.content.decode())
