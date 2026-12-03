"""The api_key adapter on its own: fields, the identity call, the token."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    IssueRequest,
    ServiceAdapterError,
)
from switch_core.connections.adapters.api_key import (
    ApiKeyAdapter,
    InvalidKeyError,
    key_token,
    render,
)
from switch_core.connections.loader import ConnectionDefinition

ENTRY = {
    "slug": "example",
    "name": "Example",
    "category": "Observability",
    "description": "Query Example telemetry.",
    "enabled": True,
    "adapter": "api_key",
    "auth": {
        "type": "api_key",
        "refresh": "none",
        "api_key": {
            "fields": [
                {"name": "api_key", "label": "User key", "secret": True},
                {
                    "name": "region",
                    "label": "Region",
                    "secret": False,
                    "choices": ["us.example.test", "eu.example.test"],
                },
            ],
            "identity": {
                "method": "POST",
                "url": "https://api.{region}/graphql",
                "headers": {"API-Key": "{api_key}"},
                "body": {"query": "{ actor { user { id email } } }"},
                "account_id": "data.actor.user.id",
                "label": "data.actor.user.email",
            },
        },
    },
    "token": {"kind": "pass_through", "max_lifetime": None},
    "mcp": {
        "servers": [
            {
                "name": "example",
                "url": "https://mcp.{region}/mcp",
                "headers": {"API-Key": "{api_key}"},
            }
        ]
    },
    "tools": {"mode": "pass_through"},
}
FIELDS = {"api_key": "SYNTHETIC-USER-KEY", "region": "eu.example.test"}


def _adapter(handler) -> ApiKeyAdapter:
    definition = ConnectionDefinition.model_validate(ENTRY)
    return ApiKeyAdapter(
        definition, httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_a_post_identity_call_names_the_account() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"data": {"actor": {"user": {"id": 42, "email": "ada@example.test"}}}},
        )

    identity = await _adapter(handler).identify(FIELDS)

    assert (identity.account_id, identity.label) == ("42", "ada@example.test")
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.eu.example.test/graphql"
    assert request.headers["API-Key"] == "SYNTHETIC-USER-KEY"
    assert json.loads(request.content) == {"query": "{ actor { user { id email } } }"}


async def test_an_answer_that_names_no_account_is_refused() -> None:
    adapter = _adapter(lambda request: httpx.Response(200, json={"data": {}}))
    with pytest.raises(InvalidKeyError, match="did not name"):
        await adapter.identify(FIELDS)


async def test_a_vendor_outage_is_not_blamed_on_the_key() -> None:
    adapter = _adapter(lambda request: httpx.Response(503))
    with pytest.raises(Exception, match="unavailable") as raised:
        await adapter.identify(FIELDS)
    assert not isinstance(raised.value, InvalidKeyError)


def test_the_token_splits_secret_from_public_fields_and_templates_fill_in() -> None:
    sign_in = ConnectionDefinition.model_validate(ENTRY).auth.api_key
    assert sign_in is not None
    token = key_token(sign_in, FIELDS)
    assert " " not in token
    assert json.loads(token) == {
        "secret": {"api_key": "SYNTHETIC-USER-KEY"},
        "public": {"region": "eu.example.test"},
    }
    assert (
        render("https://mcp.{region}/mcp", FIELDS) == "https://mcp.eu.example.test/mcp"
    )


def test_the_connection_keeps_the_fields_picked_from_a_list_as_its_choices() -> None:
    adapter = _adapter(lambda request: httpx.Response(200))
    assert adapter.choices(FIELDS) == {"region": "eu.example.test"}


async def test_disconnecting_says_only_the_vendor_can_revoke_a_key() -> None:
    adapter = _adapter(lambda request: httpx.Response(200))
    with pytest.raises(ConnectionNotRevocable, match="Revoke it in Example"):
        await adapter.revoke_connection(adapter.secret(FIELDS), "keys")


async def test_a_key_is_never_issued_to_an_agent() -> None:
    adapter = _adapter(lambda request: httpx.Response(200))
    assert adapter.can_issue is False
    key = adapter.secret(FIELDS).access_token
    assert key is not None
    with pytest.raises(ServiceAdapterError, match="never handed to an agent"):
        await adapter.issue(
            AccessToken(key, datetime.now(UTC) + timedelta(hours=1)),
            IssueRequest(
                service="example",
                access="write",
                reach={},
                resources={},
                pasted=True,
            ),
        )


def _pattern_adapter() -> ApiKeyAdapter:
    entry = {
        **ENTRY,
        "auth": {
            **ENTRY["auth"],
            "api_key": {
                **ENTRY["auth"]["api_key"],
                "fields": [
                    {"name": "api_key", "label": "User key", "secret": True},
                    {
                        "name": "account",
                        "label": "Account",
                        "secret": False,
                        "pattern": "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$",
                    },
                ],
                "identity": {
                    **ENTRY["auth"]["api_key"]["identity"],
                    "url": "https://{account}.example.test/graphql",
                },
            },
        },
        "mcp": {
            "servers": [
                {
                    "name": "example",
                    "url": "https://mcp.{account}.example.test/mcp",
                    "headers": {"API-Key": "{api_key}"},
                }
            ]
        },
    }
    definition = ConnectionDefinition.model_validate(entry)
    return ApiKeyAdapter(
        definition,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ),
    )


def test_a_pattern_field_takes_text_matching_its_pattern() -> None:
    adapter = _pattern_adapter()
    values = adapter.checked_fields(
        {"api_key": "SYNTHETIC-USER-KEY", "account": "acme-prod-1"}
    )
    assert values["account"] == "acme-prod-1"
    assert adapter.choices(values) == {"account": "acme-prod-1"}


@pytest.mark.parametrize(
    "account",
    [
        "acme@evil.test",  # @: userinfo, another host
        "acme/evil",  # /: another path
        "acme\\evil",  # backslash
        "..",  # parent segment
        "acme..evil",  # empty label
        "acme%2fevil",  # encoded slash
        "acme:8443",  # a port
        "acme.evil.test.",  # trailing dot
        "acme evil",  # space
        "acme\tevil",  # control character
        "-acme",  # leading hyphen, against the field's own pattern
        "acme_evil",  # underscore, against the field's own pattern
    ],
)
def test_a_pattern_field_refuses_a_value_that_reshapes_its_url(account: str) -> None:
    with pytest.raises(InvalidKeyError, match="not valid"):
        _pattern_adapter().checked_fields(
            {"api_key": "SYNTHETIC-USER-KEY", "account": account}
        )


async def test_a_key_that_lapses_at_the_vendor_is_handed_out_as_it_is() -> None:
    entry = {
        **ENTRY,
        "token": {"kind": "pass_through", "max_lifetime": 86400},
    }
    definition = ConnectionDefinition.model_validate(entry)
    adapter = ApiKeyAdapter(
        definition,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ),
    )
    assert adapter.can_issue is True
    key = adapter.secret(FIELDS).access_token
    assert key is not None
    issued = await adapter.issue(
        AccessToken(key, None),
        IssueRequest(
            service="example", access="write", reach={}, resources={}, pasted=True
        ),
    )
    assert issued.token == key
    assert issued.expires_at is None
    assert issued.revocable is False
