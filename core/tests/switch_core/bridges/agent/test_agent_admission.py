"""Agent bridge requests take turns per caller and per process, long polls are
capped per agent with a ceiling on their wait, and lookups of unknown tokens
are bounded (`bridges/agent/admission.py`, `long_polls.py`). Fake apps stand
in for the routes, so a request runs exactly as long as a test holds it."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.types import Receive, Scope, Send

from switch_core.bridges.agent import admission
from switch_core.bridges.agent.admission import (
    AgentAdmission,
    TokenLookups,
    caller_of,
    counted,
)
from switch_core.bridges.agent.api import handlers
from switch_core.bridges.agent.api_key_cache import ApiKeyCache
from switch_core.bridges.agent.app import log_http_exceptions
from switch_core.bridges.agent.auth import BearerAuthMiddleware
from switch_core.bridges.agent.long_polls import LongPolls, get_long_polls
from switch_core.db.models import Agent, ApiKey


class _Routes:
    """An app whose requests to `/agents/*/hold` run until the test lets them
    finish."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.release = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        self.started.append(path)
        if path.endswith("/hold") or path.endswith("/notifications"):
            await self.release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _client(app: Any, token: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"} if token else None,
    )


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admission, "WAIT_S", 0.3)


async def _until(condition: Any) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never held")


def _busy(response: httpx.Response) -> dict[str, Any]:
    assert response.headers["retry-after"] == "1"
    detail: dict[str, Any] = response.json()["detail"]
    assert detail["code"] == "busy"
    return detail


async def test_one_token_past_its_share_waits_then_is_refused_while_another_is_served() -> (
    None
):
    routes = _Routes()
    app = AgentAdmission(routes, limit=10, per_caller=1)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a, _client(app, "token-b") as b:
        held = asyncio.create_task(a.post("/agents/a1/hold"))
        await _until(lambda: len(routes.started) == 1)

        other = await b.post("/agents/b1/message")
        refused = await a.post("/agents/a1/message")

        assert other.status_code == 200
        assert refused.status_code == 429
        assert "1 requests running" in _busy(refused)["message"]
        routes.release.set()
        assert (await held).status_code == 200
    assert routes.started == ["/agents/a1/hold", "/agents/b1/message"]


async def test_a_turn_freed_in_time_is_taken_by_the_one_waiting() -> None:
    routes = _Routes()
    app = AgentAdmission(routes, limit=10, per_caller=1)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a:
        held = asyncio.create_task(a.post("/agents/a1/hold"))
        await _until(lambda: len(routes.started) == 1)
        waiting = asyncio.create_task(a.post("/agents/a1/message"))
        await asyncio.sleep(0.05)
        assert routes.started == ["/agents/a1/hold"]
        routes.release.set()
        assert [r.status_code for r in await asyncio.gather(held, waiting)] == [
            200,
            200,
        ]


async def test_the_process_share_turns_away_every_caller_past_it() -> None:
    routes = _Routes()
    app = AgentAdmission(routes, limit=1, per_caller=4)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a, _client(app, "token-b") as b:
        held = asyncio.create_task(a.post("/agents/a1/hold"))
        await _until(lambda: len(routes.started) == 1)

        refused = await b.post("/agents/b1/message")

        assert refused.status_code == 503
        assert "as many requests" in _busy(refused)["message"]
        routes.release.set()
        await held
    assert app._callers == {}


async def test_refused_requests_do_not_release_a_callers_held_turns() -> None:
    routes = _Routes()
    app = AgentAdmission(routes, limit=10, per_caller=2)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a:
        held = [
            asyncio.create_task(a.post("/agents/a1/hold")),
            asyncio.create_task(a.post("/agents/a1/hold")),
        ]
        await _until(lambda: len(routes.started) == 2)

        refused_batch = await asyncio.gather(
            a.post("/agents/a1/message"),
            a.post("/agents/a1/message"),
        )
        assert [r.status_code for r in refused_batch] == [429, 429]

        still_refused = await a.post("/agents/a1/message")
        assert still_refused.status_code == 429

        routes.release.set()
        assert [r.status_code for r in await asyncio.gather(*held)] == [200, 200]
        assert app._callers == {}
        assert (await a.post("/agents/a1/message")).status_code == 200
    assert app._callers == {}


async def test_long_polls_sockets_and_other_apps_are_not_counted() -> None:
    routes = _Routes()
    app = AgentAdmission(routes, limit=1, per_caller=1)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a:
        held = asyncio.create_task(a.post("/agents/a1/hold"))
        await _until(lambda: len(routes.started) == 1)
        poll = asyncio.create_task(a.get("/agents/a1/notifications"))
        await _until(lambda: len(routes.started) == 2)
        page = await a.get("/gateway/agents")
        assert page.status_code == 200
        routes.release.set()
        assert [r.status_code for r in await asyncio.gather(held, poll)] == [200, 200]

    assert not counted({"type": "websocket", "path": "/agents/a1/connection/ws"})
    assert not counted({"type": "http", "method": "GET", "path": "/mcp"})
    assert counted({"type": "http", "method": "POST", "path": "/mcp"})
    assert counted({"type": "http", "method": "PUT", "path": "/v1/management/x"})


def test_a_controller_acting_for_agents_waits_in_a_line_for_each() -> None:
    def scope(path: str) -> dict[str, Any]:
        return {"path": path, "headers": [(b"authorization", b"Bearer controller")]}

    first = caller_of(scope("/agents/a1/message"))
    second = caller_of(scope("/agents/a2/message"))
    assert first != second
    assert first.startswith("token:") and first.endswith(":a1")
    assert caller_of(scope("/v1/management/controllers/c1/status")).count(":") == 1
    anonymous = caller_of({"path": "/agents/a1/x", "client": ("192.0.2.7", 1)})
    assert anonymous == "address:192.0.2.7"


# ── Long polls ───────────────────────────────────────────────────────────────


class _Polling:
    """`AgentCore.poll_notifications`, held until the test lets it answer."""

    def __init__(self) -> None:
        self.asked: list[float] = []
        self.release = asyncio.Event()

    async def poll_notifications(self, agent_id: str, *, timeout: float) -> list[Any]:
        self.asked.append(timeout)
        await self.release.wait()
        return []


def _poll_app(protocol: _Polling, polls: LongPolls) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(HTTPException, log_http_exceptions)  # type: ignore[arg-type]
    app.include_router(handlers.router, prefix="/agents")
    agent = Agent(id="a1", name="a1", tenant_id="t1")
    app.dependency_overrides[handlers.get_agent_from_scope] = lambda: agent
    app.dependency_overrides[handlers.get_protocol] = lambda: protocol
    app.dependency_overrides[get_long_polls] = lambda: polls
    return app


async def test_an_agent_past_its_long_polls_is_told_to_come_back() -> None:
    protocol = _Polling()
    app = _poll_app(protocol, LongPolls(per_agent=1, max_timeout_s=30))
    async with _client(app) as client:
        held = asyncio.create_task(client.get("/agents/a1/notifications"))
        await _until(lambda: len(protocol.asked) == 1)

        refused = await client.get("/agents/a1/notifications")

        assert refused.status_code == 429
        assert "1 long polls waiting" in _busy(refused)["message"]
        protocol.release.set()
        assert (await held).status_code == 204
        # The held one gave its place back.
        assert (await client.get("/agents/a1/notifications")).status_code == 204


async def test_a_long_poll_waits_no_longer_than_the_ceiling() -> None:
    protocol = _Polling()
    protocol.release.set()
    app = _poll_app(protocol, LongPolls(per_agent=4, max_timeout_s=30))
    async with _client(app) as client:
        for asked in ("600", "5", "-1", "nan"):
            assert (
                await client.get("/agents/a1/notifications", params={"timeout": asked})
            ).status_code == 204
        assert (await client.get("/agents/a1/notifications")).status_code == 204
    assert protocol.asked == [30.0, 5.0, 0.0, 0.0, 10.0]


# ── Unknown tokens ───────────────────────────────────────────────────────────

_KNOWN = "known-token"


class _Lookups(BearerAuthMiddleware):
    """The bearer middleware with its database lookup faked: `_KNOWN` resolves
    to an agent, anything else to nothing, and every lookup waits until the
    test lets it finish."""

    release: asyncio.Event
    running: int

    async def _look_up(self, token_hash: str) -> tuple[ApiKey, Agent | None] | None:
        self.running += 1
        try:
            await self.release.wait()
        finally:
            self.running -= 1
        if token_hash != _hash(_KNOWN):
            return None
        agent = Agent(id="a1", name="a1", tenant_id="t1")
        return ApiKey(tenant_id="t1", type="agent", key_hash=token_hash), agent


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _bearer(limit: int, wait_s: float = 0.05) -> _Lookups:
    async def served(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = _Lookups(
        served,
        agent_store=SimpleNamespace(),  # type: ignore[arg-type]
        api_key_store=SimpleNamespace(),  # type: ignore[arg-type]
        # Off, so a known token is looked up each time, as one is once the
        # cache has let it go.
        api_key_cache=ApiKeyCache(ttl_seconds=0, max_entries=16),
        session_factory=SimpleNamespace(),  # type: ignore[arg-type]
        token_lookups=TokenLookups(limit=limit, wait_s=wait_s),
    )
    middleware.release = asyncio.Event()
    middleware.running = 0
    return middleware


async def test_made_up_tokens_past_the_bound_are_refused_and_a_known_one_is_not() -> (
    None
):
    bearer = _bearer(limit=1)
    bearer.release.set()
    async with _client(bearer, _KNOWN) as known:
        # Seen to succeed once: vouched for from now on.
        assert (await known.get("/agents/a1/x")).status_code == 200
    bearer.release.clear()

    async with (
        _client(bearer, "made-up-1") as first,
        _client(bearer, "made-up-2") as second,
        _client(bearer, _KNOWN) as known,
    ):
        held = asyncio.create_task(first.get("/agents/a1/x"))
        await _until(lambda: bearer.running == 1)

        refused = await second.get("/agents/a1/x")
        assert refused.status_code == 503
        assert "unknown credentials" in _busy(refused)["message"]

        served = asyncio.create_task(known.get("/agents/a1/x"))
        await _until(lambda: bearer.running == 2)
        bearer.release.set()
        assert (await served).status_code == 200
        assert (await held).status_code == 401


async def test_unseen_tokens_past_the_bound_wait_their_turn_rather_than_fail() -> None:
    """After a restart no token has been seen, and the agents reconnecting all
    at once are looked up a few at a time."""
    bearer = _bearer(limit=1, wait_s=5.0)
    async with _client(bearer, _KNOWN) as first, _client(bearer, _KNOWN) as second:
        held = asyncio.create_task(first.get("/agents/a1/x"))
        await _until(lambda: bearer.running == 1)
        waiting = asyncio.create_task(second.get("/agents/a1/x"))
        await asyncio.sleep(0.05)
        assert bearer.running == 1 and not waiting.done()
        bearer.release.set()
        assert (await held).status_code == 200
        assert (await waiting).status_code == 200


async def test_a_token_that_stops_resolving_is_no_longer_vouched_for() -> None:
    lookups = TokenLookups(limit=1, wait_s=0)
    lookups.vouch("h")
    assert lookups.vouched("h")
    lookups.forget("h")
    assert not lookups.vouched("h")


# ── One agent, as it behaves ─────────────────────────────────────────────────


async def test_a_single_well_behaved_agent_is_never_held_back() -> None:
    routes = _Routes()
    app = AgentAdmission(routes, limit=20, per_caller=4)  # type: ignore[arg-type]
    async with _client(app, "token-a") as a:
        for n in range(50):
            assert (await a.post(f"/agents/a1/message/{n}")).status_code == 200
        poll = asyncio.create_task(a.get("/agents/a1/notifications"))
        assert (await a.post("/agents/a1/typing")).status_code == 200
        routes.release.set()
        await poll
