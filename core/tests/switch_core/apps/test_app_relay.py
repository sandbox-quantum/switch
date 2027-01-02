"""Agents' requests to a app's store, forwarded by Switch's relay: what
goes through, what is forwarded and what comes back, and that nothing that
comes back can act in a browser."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from switch_core.apps.items import KnownApp
from switch_core.apps.manifest import ItemType
from switch_core.apps.passes import PassClaims, sign_pass
from switch_core.apps.relay import create_app_relay_router, let_through, relay_url
from switch_core.outbound import OutboundURLRefused

SECRET = "s" * 43
APP = KnownApp(
    id="p1",
    tenant_id="t1",
    slug="playground",
    name="Design playground",
    base_url="https://designs.tailnet.example",
    secret=SECRET,
    item_types=[
        ItemType(name="design", instructions="", accesses=("read", "write"), kind=None)
    ],
    relay_url="http://store.ns.svc.cluster.local:8300",
    open_paths=("/publish.py",),
    self_checked_paths=("/v/",),
    kept=False,
)
PREFIX = "/apps/v1/stores/p1"
STORE = "http://store.ns.svc.cluster.local:8300"


def a_pass(**overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "app": "p1",
        "app_slug": "playground",
        "tenant": "t1",
        "room": "r1",
        "item": "i1",
        "ref": "design-1",
        "type": "design",
        "access": "write",
        "sub": "a1",
        "sub_kind": "agent",
        "iat": now,
        "exp": now + 300,
        **overrides,
    }
    return sign_pass(SECRET, PassClaims(**claims))


class FakeItems:
    def __init__(self, app: KnownApp | None) -> None:
        self.app = app

    async def app_by_id(self, app_id: str) -> KnownApp | None:
        return self.app if self.app and self.app.id == app_id else None


Store = Callable[[httpx.Request], httpx.Response]


def relay_client(
    store: Store, *, app: KnownApp | None = APP, max_bytes: int = 1024
) -> httpx.AsyncClient:
    web = FastAPI()
    web.include_router(
        create_app_relay_router(
            FakeItems(app),  # type: ignore[arg-type]
            httpx.AsyncClient(transport=httpx.MockTransport(store)),
            max_bytes,
        )
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="https://switch.example"
    )


@pytest.fixture
def seen() -> list[httpx.Request]:
    return []


def recording(seen: list[httpx.Request], answer: Callable[[], httpx.Response]) -> Store:
    def store(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return answer()

    return store


def test_the_relay_address_is_on_switch_at_the_callers_address() -> None:
    assert relay_url("http://10.0.0.5:8000/", "p1", frozenset()) == (
        "http://10.0.0.5:8000/apps/v1/stores/p1"
    )


def test_a_host_reached_over_tls_ended_in_front_gets_https() -> None:
    hosts = frozenset({"switch.private.example"})
    assert relay_url("http://Switch.Private.example", "p1", hosts) == (
        "https://Switch.Private.example/apps/v1/stores/p1"
    )
    assert relay_url("http://switch.private.example:80", "p1", hosts) == (
        "https://switch.private.example/apps/v1/stores/p1"
    )
    assert relay_url("http://elsewhere.example", "p1", hosts) == (
        "http://elsewhere.example/apps/v1/stores/p1"
    )
    assert relay_url("https://elsewhere.example", "p1", hosts) == (
        "https://elsewhere.example/apps/v1/stores/p1"
    )


async def test_a_write_with_a_pass_is_forwarded_and_answered_inert(
    seen: list[httpx.Request],
) -> None:
    token = a_pass()
    answer = httpx.Response(
        201,
        json={"version": 2},
        headers={
            "Content-Security-Policy": "frame-ancestors https://play.example",
            "Access-Control-Allow-Origin": "*",
            "X-Frame-Options": "ALLOW",
            "Set-Cookie": "store=1",
            "ETag": '"v2"',
        },
    )
    async with relay_client(recording(seen, lambda: answer)) as client:
        response = await client.post(
            f"{PREFIX}/items/design-1/versions?draft=1",
            content=b"zip bytes",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/zip",
                "X-Other": "kept out",
            },
        )
    assert response.status_code == 201, response.text
    assert response.json() == {"version": 2}
    [forwarded] = seen
    assert forwarded.method == "POST"
    assert str(forwarded.url) == f"{STORE}/items/design-1/versions?draft=1"
    assert forwarded.content == b"zip bytes"
    assert forwarded.headers["authorization"] == f"Bearer {token}"
    assert forwarded.headers["content-type"] == "application/zip"
    assert "x-other" not in forwarded.headers
    assert response.headers["content-security-policy"] == "sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["etag"] == '"v2"'
    for dropped in ("access-control-allow-origin", "x-frame-options", "set-cookie"):
        assert dropped not in response.headers


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-a-pass"},
        {"Authorization": f"Bearer {a_pass(app='p2')}"},
        {"Authorization": f"Bearer {a_pass(tenant='t2')}"},
        {"Authorization": f"Bearer {a_pass(exp=int(time.time()) - 10)}"},
    ],
)
async def test_a_request_without_a_good_pass_never_reaches_the_store(
    seen: list[httpx.Request], headers: dict[str, str]
) -> None:
    async with relay_client(recording(seen, lambda: httpx.Response(200))) as client:
        response = await client.post(
            f"{PREFIX}/items/design-1/versions", content=b"x", headers=headers
        )
    assert response.status_code == 401, response.text
    assert response.headers["content-security-policy"] == "sandbox"
    assert seen == []


async def test_a_pass_signed_with_another_secret_is_refused(
    seen: list[httpx.Request],
) -> None:
    other = replace(APP, secret="o" * 43)
    async with relay_client(
        recording(seen, lambda: httpx.Response(200)), app=other
    ) as client:
        response = await client.get(
            f"{PREFIX}/items/design-1", headers={"Authorization": f"Bearer {a_pass()}"}
        )
    assert response.status_code == 401
    assert seen == []


async def test_open_paths_and_self_checked_prefixes_take_no_pass_for_a_get(
    seen: list[httpx.Request],
) -> None:
    async with relay_client(
        recording(seen, lambda: httpx.Response(200, text="ok"))
    ) as client:
        script = await client.get(f"{PREFIX}/publish.py")
        page = await client.get(f"{PREFIX}/v/store-token/index.html")
        posted = await client.post(f"{PREFIX}/publish.py", content=b"x")
        near = await client.get(f"{PREFIX}/publish.py.bak")
    assert (script.status_code, page.status_code) == (200, 200)
    assert (posted.status_code, near.status_code) == (401, 401)
    assert [str(r.url) for r in seen] == [
        f"{STORE}/publish.py",
        f"{STORE}/v/store-token/index.html",
    ]


async def test_a_self_checked_prefix_without_trailing_slash_refuses_sibling_paths(
    seen: list[httpx.Request],
) -> None:
    app = replace(APP, self_checked_paths=("/webhook",))
    async with relay_client(
        recording(seen, lambda: httpx.Response(200, text="ok")), app=app
    ) as client:
        exact = await client.get(f"{PREFIX}/webhook")
        subpath = await client.get(f"{PREFIX}/webhook/item")
        sibling = await client.get(f"{PREFIX}/webhook_admin")
        plural = await client.get(f"{PREFIX}/webhooks/internal")
    assert (exact.status_code, subpath.status_code) == (200, 200)
    assert (sibling.status_code, plural.status_code) == (401, 401)
    assert [str(r.url) for r in seen] == [
        f"{STORE}/webhook",
        f"{STORE}/webhook/item",
    ]


async def test_a_pass_in_the_path_lets_a_view_through_and_redirects_stay_on_the_relay(
    seen: list[httpx.Request],
) -> None:
    token = a_pass(access="read")
    answer = httpx.Response(307, headers={"Location": "/v/store-token/"})
    async with relay_client(recording(seen, lambda: answer)) as client:
        response = await client.get(f"{PREFIX}/view/{token}/")
    assert response.status_code == 307
    assert response.headers["location"] == f"{PREFIX}/v/store-token/"
    assert str(seen[0].url) == f"{STORE}/view/{token}/"


async def test_a_redirect_to_the_stores_whole_address_is_pointed_at_the_relay() -> None:
    answer = httpx.Response(302, headers={"Location": f"{STORE}/v/t/"})
    async with relay_client(lambda request: answer) as client:
        response = await client.get(f"{PREFIX}/publish.py")
    assert response.headers["location"] == f"{PREFIX}/v/t/"


async def test_a_signed_in_browser_is_refused(seen: list[httpx.Request]) -> None:
    async with relay_client(recording(seen, lambda: httpx.Response(200))) as client:
        response = await client.get(
            f"{PREFIX}/publish.py", cookies={"switch_auth": "session"}
        )
    assert response.status_code == 400
    assert seen == []


async def test_an_unknown_app_and_dot_segments_are_refused(
    seen: list[httpx.Request],
) -> None:
    token = a_pass()
    async with relay_client(recording(seen, lambda: httpx.Response(200))) as client:
        unknown = await client.get("/apps/v1/stores/p9/publish.py")
        dotted = await client.get(
            f"{PREFIX}/v/%2E%2E/admin", headers={"Authorization": f"Bearer {token}"}
        )
        double_encoded = await client.get(f"{PREFIX}/v/%252e%252e/admin")
        pass_traversal = await client.post(
            f"{PREFIX}/{token}/%252e%252e/internal/endpoint"
        )
        encoded_slash = await client.get(f"{PREFIX}/v/foo%252f..%252fadmin")
        encoded_backslash = await client.get(f"{PREFIX}/v/%255cadmin")
        encoded_hash = await client.get(f"{PREFIX}/admin%23/{token}")
        encoded_query = await client.get(f"{PREFIX}/admin%3f/{token}")
    assert unknown.status_code == 404
    for refused in (
        dotted,
        double_encoded,
        pass_traversal,
        encoded_slash,
        encoded_backslash,
        encoded_hash,
        encoded_query,
    ):
        assert refused.status_code == 400
    assert seen == []
    assert (
        let_through(APP, "GET", "/v/%2e%2e/admin", None, int(time.time()))
        is not None
    )


async def test_an_answer_over_the_limit_is_not_passed_on() -> None:
    answer = httpx.Response(200, content=b"x" * 2048)
    async with relay_client(lambda request: answer, max_bytes=1024) as client:
        response = await client.get(f"{PREFIX}/publish.py")
    assert response.status_code == 502


async def test_a_store_the_outbound_policy_refuses_is_said() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise OutboundURLRefused("10.0.0.9 is a private address")

    async with relay_client(refused) as client:
        response = await client.get(f"{PREFIX}/publish.py")
    assert response.status_code == 502
    assert "must allow its address" in response.json()["detail"]
