"""Custom connectors' checks at the trust boundary, and what Core learns of a
server before it is added: its sign-in and its icon, over a faked network."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable

import httpx
import pytest

from switch_core import outbound
from switch_core.connections.custom import (
    MAX_ICON_BYTES,
    CustomConnectorError,
    CustomConnectors,
    address_problem,
    definition_of,
    described,
    fetch_icon,
    icon_from_data_url,
    keyless,
    suggested_name,
)
from switch_core.outbound import GuardedAsyncClient, OutboundPolicy

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
ICO = b"\x00\x00\x01\x00" + b"\x00" * 24
URL = "https://mcp.example.com/mcp"

Handler = Callable[[httpx.Request], httpx.Response]


def _client(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> GuardedAsyncClient:
    monkeypatch.setattr(
        outbound, "guarded_transport", lambda policy, **_: httpx.MockTransport(handler)
    )
    return GuardedAsyncClient(OutboundPolicy.parse(""), verify=True)


def _routes(routes: dict[str, httpx.Response]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))

    return handler


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/mcp",
        "https://example.com",
        "https://a-b.example.co.uk/v1/mcp?x=1",
    ],
)
def test_an_https_dns_address_is_taken(url: str) -> None:
    assert address_problem(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://mcp.example.com/mcp",
        "https://mcp.example.com:8443/mcp",
        "https://user@mcp.example.com/mcp",
        "https://localhost/mcp",
        "https://192.0.2.1/mcp",
        "https://[2001:db8::1]/mcp",
        "https://xn--e1afmkfd.example.com/mcp",
        "https://mcp.example.com/{token}",
        "https://mcp.example.com/mcp#x",
        "https://mcp.example.com/a b",
        "https://mcp.exämple.com/mcp",
        "https://" + "a" * 2048 + ".example.com",
    ],
)
def test_an_address_the_host_would_refuse_is_refused(url: str) -> None:
    assert address_problem(url) is not None


def test_a_name_is_suggested_from_the_host() -> None:
    assert suggested_name("https://mcp.acme-tools.example/mcp") == "Acme Tools"
    assert suggested_name("https://api.example.com") == "Example"


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def test_an_uploaded_raster_icon_is_taken() -> None:
    assert icon_from_data_url(_data_url("image/png", PNG)) == (PNG, "image/png")
    assert icon_from_data_url(_data_url("image/vnd.microsoft.icon", ICO)) == (
        ICO,
        "image/x-icon",
    )


@pytest.mark.parametrize(
    "value",
    [
        _data_url("image/svg+xml", b"<svg/>"),
        _data_url("image/jpeg", PNG),
        _data_url("image/png", PNG + b"\x00" * MAX_ICON_BYTES),
        "data:image/png;base64,not base64!",
        "https://example.com/icon.png",
    ],
)
def test_an_icon_that_is_not_a_small_raster_of_its_type_is_refused(
    value: str,
) -> None:
    with pytest.raises(CustomConnectorError):
        icon_from_data_url(value)


async def test_the_icon_is_the_parent_domains_where_the_host_has_none(
    monkeypatch,
) -> None:
    handler = _routes(
        {
            "https://example.com/favicon.ico": httpx.Response(
                200, content=ICO, headers={"content-type": "image/x-icon"}
            )
        }
    )
    async with _client(monkeypatch, handler) as http:
        assert await fetch_icon(http, URL) == (ICO, "image/x-icon")


async def test_the_icon_is_the_pages_link_where_there_is_no_favicon(
    monkeypatch,
) -> None:
    page = '<html><head><link rel="icon" href="/static/i.png"></head></html>'
    handler = _routes(
        {
            "https://mcp.example.com/": httpx.Response(
                200, text=page, headers={"content-type": "text/html"}
            ),
            "https://mcp.example.com/static/i.png": httpx.Response(
                200, content=PNG, headers={"content-type": "image/png"}
            ),
        }
    )
    async with _client(monkeypatch, handler) as http:
        assert await fetch_icon(http, URL) == (PNG, "image/png")


async def test_an_icon_too_large_or_not_raster_is_not_taken(monkeypatch) -> None:
    handler = _routes(
        {
            "https://mcp.example.com/favicon.ico": httpx.Response(
                200, content=PNG + b"\x00" * MAX_ICON_BYTES
            ),
            "https://example.com/favicon.ico": httpx.Response(
                200, content=b"<svg/>", headers={"content-type": "image/svg+xml"}
            ),
        }
    )
    async with _client(monkeypatch, handler) as http:
        assert await fetch_icon(http, URL) is None


def _registry(http: GuardedAsyncClient) -> CustomConnectors:
    return CustomConnectors(
        session_factory=None,  # type: ignore[arg-type]
        http=http,
        registration=None,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            httpx.Response(
                401,
                headers={
                    "www-authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"'
                },
            ),
            "oauth",
        ),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}), "none"),
        (httpx.Response(401), None),
        (httpx.Response(400), None),
    ],
)
async def test_the_sign_in_is_told_from_the_servers_answer(
    monkeypatch, response: httpx.Response, expected: str | None
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url) == URL:
            return response
        return httpx.Response(404)

    async with _client(monkeypatch, handler) as http:
        assert await _registry(http).detect(URL) == (expected, None)


async def test_a_server_that_describes_itself_over_sse_suggests_a_description(
    monkeypatch,
) -> None:
    answer = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "serverInfo": {"name": "example", "title": "Example"},
            "instructions": "Example docs\nfor any repo.\n\nTools: search.",
        },
    }
    handler = _routes(
        {
            URL: httpx.Response(
                200,
                text=f"event: message\ndata: {json.dumps(answer)}\n\n",
                headers={"content-type": "text/event-stream"},
            )
        }
    )
    async with _client(monkeypatch, handler) as http:
        assert await _registry(http).detect(URL) == (
            "none",
            "Example docs for any repo.",
        )


def test_a_suggested_description_is_one_line_within_the_limit() -> None:
    assert described({"serverInfo": {"title": "Example"}}) == "Example"
    assert described({"instructions": "  ", "serverInfo": {}}) is None
    long = described({"instructions": "word " * 100})
    assert long is not None and len(long) == 200 and long.endswith("\u2026")


async def test_oauth_is_told_from_protected_resource_metadata(monkeypatch) -> None:
    handler = _routes(
        {
            URL: httpx.Response(401),
            "https://mcp.example.com/.well-known/oauth-protected-resource/mcp": httpx.Response(
                200, json={"authorization_servers": ["https://auth.example.com"]}
            ),
        }
    )
    async with _client(monkeypatch, handler) as http:
        assert await _registry(http).detect(URL) == ("oauth", None)


async def test_an_address_nothing_answers_at_is_refused(monkeypatch) -> None:
    async with _client(monkeypatch, _routes({})) as http:
        with pytest.raises(
            CustomConnectorError,
            match=r"No connector answers at this address \(HTTP 404\)",
        ):
            await _registry(http).detect(URL)


def _definition(auth_type, header_name=None, header_prefix=None):
    return definition_of(
        slug="custom-0000abcd",
        name="Example",
        description="Example tools.",
        category="Productivity",
        url=URL,
        auth_type=auth_type,
        header_name=header_name,
        header_prefix=header_prefix,
    )


def test_a_key_goes_in_its_header_after_its_prefix() -> None:
    definition = _definition("api_key", "Authorization", "Bearer ")
    assert definition.mcp is not None
    assert definition.mcp.servers[0].headers == {"Authorization": "Bearer {api_key}"}
    assert not keyless(definition)


def test_a_server_that_takes_nothing_is_sent_no_header() -> None:
    definition = _definition("none")
    assert keyless(definition)
    assert definition.mcp is not None
    assert definition.mcp.servers[0].headers == {}
    assert definition.token is not None
    assert definition.token.kind == "pass_through"


def test_a_single_label_host_is_not_called_an_ip_address() -> None:
    problem = address_problem("https://localhost/mcp")
    assert problem is not None
    assert "mcp.example.com" in problem
