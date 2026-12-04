"""Snowflake: a sign-in at the account its app pins, and the user its token
response names. Snowflake's answers are as its documentation gives them; the
hand QA on a real account records what was measured."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest

from switch_core.connections.adapters import ServiceAdapterError
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.loader import CATALOG

PINS = {
    "account": "myorg-myaccount",
    "database": "SALES",
    "schema": "PUBLIC",
    "server": "SWITCH_MCP",
}
HOST = "myorg-myaccount.snowflakecomputing.com"
CLIENT_ID = "synthetic-snowflake-client"
CLIENT_SECRET = "synthetic-snowflake-secret"
REDIRECT = (
    "https://switch.example.test/gateway/service-connections/snowflake/flows/callback"
)


class FakeSnowflake:
    """One account's OAuth endpoints, as Snowflake documents their answers."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: dict[str, object] = {
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-refresh",
            "token_type": "Bearer",
            "expires_in": 600,
            "refresh_token_expires_in": 7776000,
            "username": "ADA",
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == HOST and request.url.path == "/oauth/token-request":
            return httpx.Response(200, json=self.answer)
        return httpx.Response(404)


@pytest.fixture
def snowflake() -> FakeSnowflake:
    return FakeSnowflake()


def _adapter(snowflake: FakeSnowflake) -> OAuthAdapter:
    return OAuthAdapter(
        CATALOG["snowflake"].definition,
        StaticClient(
            OAuthClientCredentials(
                CLIENT_ID, CLIENT_SECRET, authentication=None, pinned_choices=PINS
            )
        ),
        httpx.AsyncClient(transport=httpx.MockTransport(snowflake.handle)),
    )


async def _signed_in(adapter: OAuthAdapter):
    return await adapter.exchange_code(
        code="synthetic-code",
        verifier="synthetic-verifier",
        redirect_uri=REDIRECT,
        scopes=["refresh_token", "session:role:all"],
        choices={},
    )


async def test_signs_in_at_the_pinned_accounts_own_endpoints(snowflake):
    adapter = _adapter(snowflake)
    endpoints = await adapter.endpoints({})
    assert endpoints.authorization == f"https://{HOST}/oauth/authorize"
    signed_in = await _signed_in(adapter)
    [request] = snowflake.requests
    assert str(request.url) == f"https://{HOST}/oauth/token-request"
    form = parse_qs(request.content.decode())
    assert form["client_id"] == [CLIENT_ID]
    assert form["client_secret"] == [CLIENT_SECRET]
    assert form["redirect_uri"] == [REDIRECT]
    assert signed_in.secret.values["choices"] == PINS
    # The tokens stay in the secret; only the user's name is kept beside it.
    assert signed_in.answer == {"username": "ADA"}
    assert "ADA" not in repr(signed_in)


async def test_the_user_is_the_one_the_token_response_names(snowflake):
    adapter = _adapter(snowflake)
    identity = await adapter.identify_sign_in(await _signed_in(adapter), {})
    assert identity.account_id == f"{HOST}:ADA"
    assert identity.label == f"ADA ({HOST})"
    # Nothing else is asked: the token response was enough.
    assert len(snowflake.requests) == 1


async def test_a_token_response_naming_no_user_is_refused(snowflake):
    del snowflake.answer["username"]
    adapter = _adapter(snowflake)
    with pytest.raises(ServiceAdapterError, match="did not name the account"):
        await adapter.identify_sign_in(await _signed_in(adapter), {})


async def test_a_token_alone_cannot_say_whose_it_is(snowflake):
    with pytest.raises(ServiceAdapterError, match="names its user only when"):
        await _adapter(snowflake).identify("synthetic-access", {})
    assert snowflake.requests == []


async def test_the_mcp_server_is_at_the_pinned_database_schema_and_name(snowflake):
    adapter = _adapter(snowflake)
    definition = CATALOG["snowflake"].definition
    assert definition.mcp is not None
    checked = adapter.checked_choices({})
    url = definition.mcp.servers[0].url
    for name, value in checked.items():
        url = url.replace("{" + name + "}", value)
    assert url == (
        f"https://{HOST}/api/v2/databases/SALES/schemas/PUBLIC/mcp-servers/SWITCH_MCP"
    )
