"""The shipped Asana entry against Asana's MCP server as the identity call sees it."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from switch_core.connections.adapters import ServiceAdapterError, oauth
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.loader import CATALOG
from switch_core.outbound import OutboundPolicy, guarded_async_client

ASANA = CATALOG["asana"].definition

# get_me as Asana's tools reference describes it: one of the read tools,
# taking no arguments and describing the signed-in user.
GET_ME_TOOL = {
    "name": "get_me",
    "description": "Get the current authenticated user.",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}
# get_user takes an optional user, so the entry never names it.
GET_USER_TOOL = {
    "name": "get_user",
    "inputSchema": {
        "type": "object",
        "properties": {"user": {"type": "string"}},
    },
    "annotations": {"readOnlyHint": True},
}
DELETE_TOOL = {
    "name": "delete_task",
    "inputSchema": {
        "type": "object",
        "properties": {"task": {"type": "string"}},
        "required": ["task"],
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True},
}


class _AsanaMcp:
    """Asana's MCP server over MockTransport: initialize, tools/list, tools/call."""

    def __init__(self, tools: list[dict[str, Any]], answer: dict[str, Any]) -> None:
        self.tools = tools
        self.answer = answer
        self.calls: list[dict[str, Any]] = []
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "asana-mcp", "version": "0.0.0"},
            }
        elif method == "tools/list":
            result = {"tools": self.tools}
        elif method == "tools/call":
            self.calls.append(message)
            result = self.answer
        else:
            return httpx.Response(404)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
        )


def _me(data: dict[str, Any]) -> dict[str, Any]:
    body = {"data": data}
    return {
        "content": [{"type": "text", "text": json.dumps(body)}],
        "structuredContent": body,
    }


USER = {
    "gid": "1200000000000001",
    "name": "Ada Example",
    "email": "ada@example.test",
    "workspaces": [{"gid": "1100000000000001", "name": "Example workspace"}],
}


async def _identify(monkeypatch, vendor: _AsanaMcp) -> oauth.Identity:
    monkeypatch.setattr(
        oauth, "guarded_transport", lambda policy, **kw: httpx.MockTransport(vendor)
    )
    async with guarded_async_client(OutboundPolicy.parse("")) as http:
        adapter = OAuthAdapter(
            ASANA,
            StaticClient(
                OAuthClientCredentials(
                    "synthetic-client", None, None, pinned_choices={}
                )
            ),
            http,
        )
        return await adapter.identify("example-bearer-value", {})


async def test_get_me_names_the_account_by_its_gid(monkeypatch):
    vendor = _AsanaMcp([DELETE_TOOL, GET_USER_TOOL, GET_ME_TOOL], _me(USER))
    identity = await _identify(monkeypatch, vendor)
    assert (identity.account_id, identity.label) == (
        "1200000000000001",
        "ada@example.test",
    )
    [call] = vendor.calls
    assert call["params"] == {"name": "get_me", "arguments": {}}
    assert {url for url in vendor.urls} == {"https://mcp.asana.com/v2/mcp"}


async def test_get_me_with_no_email_is_labelled_by_its_gid(monkeypatch):
    answer = _me({**USER, "email": ""})
    identity = await _identify(monkeypatch, _AsanaMcp([GET_ME_TOOL], answer))
    assert (identity.account_id, identity.label) == (
        "1200000000000001",
        "1200000000000001",
    )


@pytest.mark.parametrize("read_only", [False, None])
async def test_get_me_that_is_not_read_only_is_never_called(monkeypatch, read_only):
    tool = {**GET_ME_TOOL, "annotations": {"readOnlyHint": read_only}}
    vendor = _AsanaMcp([tool], _me(USER))
    with pytest.raises(ServiceAdapterError):
        await _identify(monkeypatch, vendor)
    assert vendor.calls == []


async def test_get_me_that_needs_an_argument_is_never_called(monkeypatch):
    tool = {
        **GET_ME_TOOL,
        "inputSchema": {
            "type": "object",
            "properties": {"user": {"type": "string"}},
            "required": ["user"],
        },
    }
    vendor = _AsanaMcp([tool], _me(USER))
    with pytest.raises(ServiceAdapterError):
        await _identify(monkeypatch, vendor)
    assert vendor.calls == []


@pytest.mark.parametrize(
    "data",
    [
        [USER, {**USER, "gid": "1200000000000002"}],
        {"name": "Ada Example"},
        {"gid": ""},
    ],
)
async def test_get_me_without_exactly_one_gid_fails_the_sign_in(monkeypatch, data):
    answer = {"structuredContent": {"data": data}, "content": []}
    with pytest.raises(ServiceAdapterError):
        await _identify(monkeypatch, _AsanaMcp([GET_ME_TOOL], answer))


async def test_a_get_me_tool_error_fails_the_sign_in(monkeypatch):
    # Asana answers a token it no longer takes with a tool error.
    answer = {
        "isError": True,
        "content": [{"type": "text", "text": json.dumps({"error": "unauthorized"})}],
    }
    with pytest.raises(ServiceAdapterError):
        await _identify(monkeypatch, _AsanaMcp([GET_ME_TOOL], answer))
