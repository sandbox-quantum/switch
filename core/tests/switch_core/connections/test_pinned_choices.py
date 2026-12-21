"""Choices an entry's app pins: the account a static client was made in,
typed to a pattern when the app is saved, never by the people who sign in."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.connections.adapters import (
    ConnectionSecret,
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.app_checks import check_oauth_client
from switch_core.connections.app_credentials import (
    AppLoadError,
    AppSpec,
    AppValues,
    load_saved_app,
)
from switch_core.connections.broker import _pins_changed
from switch_core.connections.loader import (
    CatalogError,
    ChoicesError,
    ConnectionDefinition,
)
from switch_core.db.models import ServiceConnection
from switch_core.gateway.service_connections import _sign_in_choices
from tests.switch_core.connections.test_loader import catalog_with_extras

PINNED = """\
slug: example
name: Example
category: Data
description: Query Example warehouses.
enabled: true
publisher: Example
links:
  documentation: https://docs.example.test/mcp
  support: https://support.example.test
  privacy: https://example.test/privacy
adapter: oauth
auth:
  type: oauth
  refresh: rotating
  oauth:
    registration: static
    client_settings: EXAMPLE
    redirect: [loopback, core]
    authorization_url: https://{account}.example.test/oauth/authorize
    token_url: https://{account}.example.test/oauth/token
    remove_access: Remove Switch under Integrations in Example.
    choices:
      - name: account
        label: Account
        secret: false
        pattern: "[a-z0-9]+(-[a-z0-9]+)+"
      - name: database
        label: Database
        secret: false
        pattern: "[A-Za-z_][A-Za-z0-9_]{0,254}"
  identity:
    url: https://{account}.example.test/api/me
    account_id: user.name
    label: user.name
token: { kind: pass_through, max_lifetime: 3600 }
mcp:
  servers:
    - { name: example, url: "https://{account}.example.test/api/databases/{database}/mcp" }
access:
  read: { scopes: ["session:role:READER"] }
tools: { mode: pass_through }
"""

PINS = {"account": "acme-xy123", "database": "SALES"}
CLIENT_ID = "pinned-client"
CLIENT_SECRET = "pinned-client-secret"


def _load(tmp_path, text: str = PINNED) -> ConnectionDefinition:
    root = tmp_path / "catalog"
    directory = root / "example"
    directory.mkdir(parents=True)
    (directory / "connection.yaml").write_text(text)
    skill = directory / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: Query Example.\n---\n\nUse the tools.\n"
    )
    return catalog_with_extras(root)["example"].definition


@pytest.fixture
def definition(tmp_path) -> ConnectionDefinition:
    return _load(tmp_path)


def _client(pins: dict[str, str]) -> StaticClient:
    return StaticClient(
        OAuthClientCredentials(
            CLIENT_ID, CLIENT_SECRET, authentication=None, pinned_choices=pins
        )
    )


# ── The catalog ──────────────────────────────────────────────────────────────


def test_a_static_entry_may_pin_choices_in_a_host_label_and_a_path(definition):
    oauth = definition.auth.oauth
    assert oauth is not None
    assert oauth.pinned_names() == {"account", "database"}


def test_a_dynamically_registered_client_pins_nothing(tmp_path):
    text = PINNED.replace(
        "    registration: static\n    client_settings: EXAMPLE\n",
        "    registration: dynamic\n",
    ).replace(
        "    authorization_url: https://{account}.example.test/oauth/authorize\n"
        "    token_url: https://{account}.example.test/oauth/token\n",
        "",
    )
    with pytest.raises(CatalogError, match="only a static client takes one"):
        _load(tmp_path, text)


@pytest.mark.parametrize(
    ("url", "where"),
    [
        # Part of a label, which could end the host early.
        ("https://x{account}.example.test/oauth/token", "token endpoint"),
        # A domain of one label: the value would pick the vendor.
        ("https://{account}.test/oauth/token", "token endpoint"),
        # Beside a fixed segment, or in the query.
        ("https://{account}.example.test/oauth/tok{database}", "token endpoint"),
        ("https://{account}.example.test/oauth/token?db={database}", "token endpoint"),
        # User info or a port: the host is then another name than it looks.
        ("https://{account}.example.test@evil.test/oauth/token", "token endpoint"),
        ("https://{account}.example.test:8443/oauth/token", "token endpoint"),
    ],
)
def test_a_pinned_choice_goes_only_where_it_cannot_change_the_host(
    tmp_path, url, where
):
    text = PINNED.replace("https://{account}.example.test/oauth/token", url)
    with pytest.raises(CatalogError, match=f"{where}'s URL may hold field"):
        _load(tmp_path, text)


def test_a_pinned_choice_must_not_match_an_empty_value(tmp_path):
    text = PINNED.replace('"[a-z0-9]+(-[a-z0-9]+)+"', '"[a-z0-9-]*"')
    with pytest.raises(CatalogError, match="matches an empty value"):
        _load(tmp_path, text)


@pytest.mark.parametrize(
    ("pins", "says"),
    [
        ({"account": "acme-xy123"}, "Enter the Database"),
        ({**PINS, "region": "eu"}, "no setting region"),
        ({**PINS, "account": "evil.test"}, "Account is not in the form"),
        ({**PINS, "account": "acme.example.test.evil-io"}, "Account is not"),
        ({**PINS, "account": "xn--acme-9ta"}, "Account is not"),
        ({**PINS, "account": "acme-xy123:8443"}, "Account is not"),
        ({**PINS, "account": "user@acme-xy123"}, "Account is not"),
        ({**PINS, "account": "ACME-XY123"}, "Account is not"),
        ({**PINS, "database": ".."}, "Database is not"),
        ({**PINS, "database": "%2e%2e"}, "Database is not"),
        ({**PINS, "database": "SALES/../ADMIN"}, "Database is not"),
        ({**PINS, "database": 12}, "Database is not"),
    ],
)
def test_an_apps_pins_are_held_to_pattern_and_place(definition, pins, says):
    with pytest.raises(ChoicesError, match=says):
        definition.checked_pins(pins)


def test_the_placement_check_refuses_a_look_alike_label_whatever_the_pattern(
    tmp_path,
):
    loose = _load(tmp_path, PINNED.replace('"[a-z0-9]+(-[a-z0-9]+)+"', '".+"'))
    for value in ("xn--acme-9ta", "XN--acme-9ta", "a.b", "-acme", "a" * 64):
        with pytest.raises(ChoicesError):
            loose.checked_pins({**PINS, "account": value})
    assert loose.checked_pins(PINS) == PINS


def test_the_pinned_values_are_the_only_ones_a_sign_in_takes(definition):
    oauth = definition.auth.oauth
    assert oauth is not None
    assert oauth.checked_choices({}, PINS) == PINS
    assert oauth.checked_choices({"account": "acme-xy123"}, PINS) == PINS
    with pytest.raises(ChoicesError, match="set by the app that signs people in"):
        oauth.checked_choices({"account": "other-acct"}, PINS)
    with pytest.raises(ChoicesError, match="sets no Account"):
        oauth.checked_choices({}, {})


def test_the_account_is_named_by_its_host(definition):
    assert definition.tenant_of(PINS) == "acme-xy123.example.test"


# ── The adapter ──────────────────────────────────────────────────────────────


class Tenant:
    """Example's per-account host, as the vendor answers it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_status = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "acme-xy123.example.test":
            return httpx.Response(599)
        if request.url.path == "/oauth/token":
            if self.token_status != 200:
                return httpx.Response(
                    self.token_status,
                    headers={"Location": "https://elsewhere.test/oauth/token"},
                )
            return httpx.Response(
                200,
                json={
                    "access_token": "pinned-access",
                    "refresh_token": "pinned-refresh",
                    "expires_in": 600,
                    "token_type": "Bearer",
                },
            )
        if request.url.path == "/api/me":
            return httpx.Response(200, json={"user": {"name": "ADA"}})
        return httpx.Response(404)


@pytest.fixture
def tenant() -> Tenant:
    return Tenant()


def _adapter(
    definition: ConnectionDefinition, tenant: Tenant, pins: dict[str, str]
) -> OAuthAdapter:
    http = httpx.AsyncClient(transport=httpx.MockTransport(tenant.handle))
    return OAuthAdapter(definition, _client(pins), http)


async def test_a_sign_in_goes_to_the_pinned_account_only(definition, tenant):
    adapter = _adapter(definition, tenant, PINS)
    endpoints = await adapter.endpoints({})
    assert endpoints.authorization == (
        "https://acme-xy123.example.test/oauth/authorize"
    )
    signed_in = await adapter.exchange_code(
        code="code",
        verifier="verifier",
        redirect_uri="http://127.0.0.1:8000/callback",
        scopes=["session:role:READER"],
        choices={},
    )
    assert signed_in.secret.values["choices"] == PINS
    [request] = tenant.requests
    assert str(request.url) == "https://acme-xy123.example.test/oauth/token"
    assert parse_qs(request.content.decode())["client_secret"] == [CLIENT_SECRET]


async def test_a_person_cannot_pick_another_account(definition, tenant):
    adapter = _adapter(definition, tenant, PINS)
    with pytest.raises(ServiceAdapterError, match="set by the app"):
        await adapter.endpoints({"account": "evil"})
    assert tenant.requests == []


async def test_a_tampered_pin_reaches_no_host(definition, tenant):
    # As if a stored app's settings were changed behind the save's check.
    adapter = _adapter(definition, tenant, {**PINS, "account": "a.evil.test"})
    with pytest.raises(ServiceAdapterError, match="Account is not in the form"):
        await adapter.endpoints({})
    assert tenant.requests == []


async def test_the_token_endpoint_is_not_followed_elsewhere(definition, tenant):
    tenant.token_status = 302
    adapter = _adapter(definition, tenant, PINS)
    with pytest.raises(ServiceAdapterError):
        await adapter.exchange_code(
            code="code",
            verifier="verifier",
            redirect_uri="http://127.0.0.1:8000/callback",
            scopes=[],
            choices={},
        )
    assert {request.url.host for request in tenant.requests} == {
        "acme-xy123.example.test"
    }


async def test_the_account_id_holds_the_accounts_host(definition, tenant):
    identity = await _adapter(definition, tenant, PINS).identify("pinned-access", {})
    assert identity.account_id == "acme-xy123.example.test:ADA"
    assert identity.label == "ADA (acme-xy123.example.test)"
    [request] = tenant.requests
    assert urlsplit(str(request.url)).netloc == "acme-xy123.example.test"


async def test_a_connection_made_in_another_account_must_be_made_again(
    definition, tenant
):
    adapter = _adapter(definition, tenant, PINS)
    secret = ConnectionSecret(
        {
            "access_token": "old",
            "refresh_token": "old-refresh",
            "expires_at": 0,
            "choices": {**PINS, "account": "old-acct"},
        }
    )
    with pytest.raises(ReauthorizationRequiredError, match="no longer offers"):
        await adapter.refresh(secret)
    assert tenant.requests == []


# ── The app ──────────────────────────────────────────────────────────────────

SPEC = AppSpec("example", "Example", "oauth_client", ("EXAMPLE_CLIENT_CONFIG_PATH",))


def test_a_saved_app_carries_its_pins_to_its_client(definition):
    loaded = load_saved_app(
        SPEC,
        definition=definition,
        client_id=CLIENT_ID,
        settings={"choices": PINS},
        secrets=lambda: {"client_secret": CLIENT_SECRET},
        public_url=None,
    )
    assert loaded.oauth_client is not None
    assert loaded.oauth_client.pinned_choices == PINS


@pytest.mark.parametrize(
    "settings", [{}, {"choices": {"account": "evil.test"}}, {"choices": ["x"]}]
)
def test_a_saved_app_without_good_pins_cannot_be_used(definition, settings):
    with pytest.raises(AppLoadError):
        load_saved_app(
            SPEC,
            definition=definition,
            client_id=CLIENT_ID,
            settings=settings,
            secrets=lambda: {"client_secret": CLIENT_SECRET},
            public_url=None,
        )


async def test_saving_an_app_checks_it_at_its_own_account(definition):
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(400, json={"error": "invalid_grant"})

    result = await check_oauth_client(
        httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        definition,
        AppValues(CLIENT_ID, {"choices": PINS}, {"client_secret": CLIENT_SECRET}),
        "https://switch.example.test/callback",
    )
    assert result.ok
    assert result.settings == {"choices": PINS}
    [check] = result.checks
    assert check.note is None
    [request] = asked
    assert str(request.url) == "https://acme-xy123.example.test/oauth/token"


@pytest.mark.parametrize(
    ("pins", "says"),
    [
        ({**PINS, "account": "evil.test"}, "Account is not in the form Example uses"),
        (["acme-xy123"], "Example's saved settings are not in the form"),
    ],
)
async def test_saving_an_app_with_a_bad_pin_asks_no_one(definition, pins, says):
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(400, json={"error": "invalid_grant"})

    result = await check_oauth_client(
        httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        definition,
        AppValues(CLIENT_ID, {"choices": pins}, {"client_secret": CLIENT_SECRET}),
        "https://switch.example.test/callback",
    )
    [check] = result.checks
    assert (check.ok, check.field) == (False, "choices")
    assert says in check.message
    assert asked == []


# ── The connections made for them ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("made_for", "changed"),
    [
        (PINS, False),
        ({**PINS, "database": "OTHER"}, True),
        ({"database": "SALES"}, True),
    ],
)
def test_a_connection_for_other_pins_must_reconnect(
    definition, tenant, made_for, changed
):
    connection = ServiceConnection(service="example", choices=made_for)
    assert _pins_changed(connection, _adapter(definition, tenant, PINS)) is changed
    assert _pins_changed(connection, None) is False


# ── What people see ──────────────────────────────────────────────────────────


def test_people_see_the_pinned_account_as_its_one_value(definition, tenant):
    [account, database] = _sign_in_choices(
        definition, _adapter(definition, tenant, PINS)
    ) or [None, None]
    assert account is not None and database is not None
    assert (account["choices"], account["pinned"]) == (["acme-xy123"], True)
    assert database["choices"] == ["SALES"]
    assert _sign_in_choices(definition, None) == []
