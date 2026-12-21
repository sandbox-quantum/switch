"""Which workspace a run's admin session is bound to, against a fake gateway."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

import seed  # noqa: E402
from seed import Admin, NoWorkspace, RequestIds, prefix  # noqa: E402

HOME = {"id": "home", "slug": "home", "name": "Main"}
LOAD = {"id": "load", "slug": "load-tests", "name": "load-tests"}


class Gateway:
    """Answers the routes `use_workspace` and `refuse_bridges` call, and
    records each request with the session cookie it carried."""

    def __init__(self, workspaces: list[dict], bridges: list[dict] | None = None):
        self.workspaces = workspaces
        self.bridges = bridges or []
        self.seen: list[tuple[str, str, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "").removeprefix("switch_auth=")
        path = request.url.path.removeprefix("/gateway")
        self.seen.append((request.method, path, cookie or None))
        if (request.method, path) == ("GET", "/tenants/current"):
            return httpx.Response(200, json=HOME)
        if (request.method, path) == ("GET", "/tenants"):
            return httpx.Response(200, json=self.workspaces)
        if request.method == "POST" and path.startswith("/tenants/"):
            tenant = path.split("/")[2]
            return httpx.Response(200, json={}, headers=_cookie(tenant))
        if (request.method, path) == ("POST", "/organizations"):
            body = {"organization": {"id": "org"}, "workspace": LOAD}
            return httpx.Response(201, json=body, headers=_cookie("load"))
        if (request.method, path) == ("GET", "/collaborations"):
            return httpx.Response(200, json=self.bridges)
        return httpx.Response(404)


def _cookie(tenant: str) -> dict[str, str]:
    return {"set-cookie": f"switch_auth=cookie-{tenant}; Path=/; HttpOnly; Secure"}


def _admin(gateway: Gateway) -> Admin:
    admin = Admin("https://gateway.test", RequestIds("t"))
    admin.http = httpx.AsyncClient(
        base_url="https://gateway.test", transport=httpx.MockTransport(gateway)
    )
    admin._cookie = "cookie-home"
    return admin


def test_switches_into_the_workspace_and_puts_the_admins_selection_back() -> None:
    gateway = Gateway([HOME, LOAD])
    admin = _admin(gateway)

    async def go() -> dict:
        found = await admin.use_workspace("load-tests")
        await admin.call("GET", "/agents")
        return found

    assert asyncio.run(go()) == {"id": "load", "name": "load-tests", "made": False}
    assert gateway.seen[2:] == [
        ("POST", "/tenants/load/switch", "cookie-home"),
        ("POST", "/tenants/home/switch", "cookie-load"),
        # The session stays in the workspace; the admin's selection went back.
        ("GET", "/agents", "cookie-load"),
    ]


def test_makes_the_workspace_when_the_admin_has_none_of_that_name() -> None:
    gateway = Gateway([HOME])
    admin = _admin(gateway)

    assert asyncio.run(admin.use_workspace("load-tests")) == {
        "id": "load",
        "name": "load-tests",
        "made": True,
    }
    assert ("POST", "/organizations", "cookie-home") in gateway.seen
    assert gateway.seen[-1] == ("POST", "/tenants/home/switch", "cookie-load")
    assert admin._cookie == "cookie-load"


def test_a_run_reusing_kept_agents_never_makes_the_workspace() -> None:
    # Ten reusing workers started together would each make one otherwise.
    gateway = Gateway([HOME])
    admin = _admin(gateway)

    with pytest.raises(NoWorkspace, match="no workspace named load-tests"):
        asyncio.run(admin.use_workspace("load-tests", create=False))
    assert ("POST", "/organizations", "cookie-home") not in gateway.seen


def test_refuses_a_name_two_workspaces_share() -> None:
    admin = _admin(Gateway([HOME, LOAD, {**LOAD, "id": "load-2"}]))

    with pytest.raises(RuntimeError, match="2 workspaces named load-tests"):
        asyncio.run(admin.use_workspace("load-tests"))


def test_refuses_a_workspace_with_an_active_bridge() -> None:
    slack = {"bridge_type": "slack", "display_name": "Team", "status": "active"}
    paused = {"bridge_type": "mattermost", "display_name": "MM", "status": "inactive"}

    with pytest.raises(RuntimeError, match="slack 'Team'"):
        asyncio.run(_admin(Gateway([HOME], [slack, paused])).refuse_bridges())
    asyncio.run(_admin(Gateway([HOME], [paused])).refuse_bridges())


class BusyGateway:
    """One unrevoked controller of run `r1`, behind a server that turns the
    first `busy` requests away as a busy one does."""

    def __init__(self, busy: int) -> None:
        self.busy = busy
        self.revoked = False
        self.answers = [429, 503]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.busy:
            self.busy -= 1
            self.answers.reverse()
            return httpx.Response(self.answers[0], json={"detail": "Try again."})
        path = request.url.path.removeprefix("/gateway")
        if (request.method, path) == ("GET", "/management/controllers"):
            at = "2026-12-17T00:00:00Z" if self.revoked else None
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "c1",
                        "name": prefix("r1") + "c001",
                        "description": "load test r1, removed when the run ends",
                        "revoked_at": at,
                    }
                ],
            )
        if (request.method, path) == ("DELETE", "/management/controllers/c1"):
            self.revoked = True
            return httpx.Response(204)
        return httpx.Response(404)


def test_teardown_waits_out_a_busy_server(monkeypatch) -> None:
    # A run tears down right after the step that broke the server.
    monkeypatch.setattr(seed, "BUSY_WAITS", (0, 0, 0))
    gateway = BusyGateway(busy=3)

    done = asyncio.run(seed.revoke_controllers(_admin(gateway), "r1"))

    assert done == {"controllers_revoked": 1, "errors": 0, "left_controllers": 0}


def test_teardown_gives_up_on_a_server_that_stays_busy(monkeypatch) -> None:
    monkeypatch.setattr(seed, "BUSY_WAITS", (0, 0))

    with pytest.raises(RuntimeError, match="listing controllers: HTTP"):
        asyncio.run(seed.revoke_controllers(_admin(BusyGateway(busy=99)), "r1"))
