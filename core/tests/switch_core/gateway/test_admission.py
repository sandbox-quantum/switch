"""Gateway requests take turns per caller and per process, and reads run under
a statement timeout (`gateway/admission.py`). A fake app stands in for the
gateway, so a request runs exactly as long as a test holds it."""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute
from starlette.types import Receive, Scope, Send

import switch_core.gateway
from switch_core.config import SwitchConfig
from switch_core.db.statement_timeout import current_statement_timeout
from switch_core.gateway import admission
from switch_core.gateway.admission import (
    GatewayAdmission,
    _Turns,
    caller_key,
    writes_on_get,
)
from switch_core.gateway.auth import create_jwt
from switch_core.keys import Keyring

_KEYRING = Keyring.parse("test:" + secrets.token_hex(32), legacy_secret=None)


def _session(user_id: str, keyring: Keyring = _KEYRING) -> str:
    return create_jwt(
        user_id,
        f"{user_id}@example.com",
        "user",
        keyring,
        None,
        session_version=0,
        auth_time=datetime.now(UTC),
        session_id=f"session-{user_id}",
        identity_session=None,
    )


class _Gateway:
    """An app whose requests run until the test lets them finish."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.release = asyncio.Event()
        self.raise_on: dict[str, BaseException] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        self.started.append(path)
        if path in self.raise_on:
            raise self.raise_on[path]
        if path.startswith("/hold"):
            await self.release.wait()
        body = (current_statement_timeout() or "none").encode()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})


_CONTROLLER_TOKEN = "controller-" + secrets.token_hex(8)


def _admission(
    gateway: _Gateway,
    *,
    limit: int = 10,
    per_caller: int = 2,
    caller_burst: int | None = None,
    anonymous: int = 5,
    body_timeout_s: float = 10.0,
) -> GatewayAdmission:
    return GatewayAdmission(
        gateway,  # type: ignore[arg-type]
        limit=limit,
        per_caller=per_caller,
        # No burst unless a test asks for one.
        caller_burst=per_caller if caller_burst is None else caller_burst,
        anonymous=anonymous,
        body_timeout_s=body_timeout_s,
        read_timeout="10s",
        keyring=_KEYRING,
        controller_token=_CONTROLLER_TOKEN,
    )


def _client(
    app: Any, session: str | None = None, address: str = "127.0.0.1"
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 123)),
        base_url="http://test",
        cookies={"switch_auth": session} if session else None,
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


async def test_a_callers_requests_past_its_share_wait_their_turn() -> None:
    gateway = _Gateway()
    app = _admission(gateway, per_caller=2)
    async with _client(app, _session("ada")) as client:
        first = [asyncio.create_task(client.get(f"/hold/{i}")) for i in range(2)]
        await _until(lambda: len(gateway.started) == 2)
        third = asyncio.create_task(client.get("/third"))
        await asyncio.sleep(0.05)
        assert gateway.started == ["/hold/0", "/hold/1"]
        gateway.release.set()
        answers = await asyncio.gather(*first, third)

    assert [a.status_code for a in answers] == [200, 200, 200]
    assert gateway.started[-1] == "/third"


async def test_past_the_wait_a_caller_is_answered_429_and_nothing_runs() -> None:
    gateway = _Gateway()
    app = _admission(gateway, per_caller=1)
    async with _client(app, _session("ada")) as client:
        held = asyncio.create_task(client.get("/hold"))
        await _until(lambda: gateway.started == ["/hold"])
        refused = await client.get("/more")
        gateway.release.set()
        await held

    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "1"
    assert "too many requests" in refused.json()["detail"]
    assert gateway.started == ["/hold"]


async def test_one_caller_does_not_hold_back_another() -> None:
    gateway = _Gateway()
    app = _admission(gateway, per_caller=1)
    async with (
        _client(app, _session("ada")) as ada,
        _client(app, _session("bob")) as bob,
    ):
        held = asyncio.create_task(ada.get("/hold"))
        await _until(lambda: gateway.started == ["/hold"])
        answer = await bob.get("/rooms")
        gateway.release.set()
        await held

    assert answer.status_code == 200


async def test_the_process_turns_away_past_its_limit_with_503() -> None:
    gateway = _Gateway()
    app = _admission(gateway, limit=2, per_caller=5)
    async with (
        _client(app, _session("ada")) as ada,
        _client(app, _session("bob")) as bob,
        _client(app, _session("cy")) as cy,
    ):
        held = [
            asyncio.create_task(ada.get("/hold/a")),
            asyncio.create_task(bob.get("/hold/b")),
        ]
        await _until(lambda: len(gateway.started) == 2)
        refused = await cy.get("/rooms")
        gateway.release.set()
        await asyncio.gather(*held)

    assert refused.status_code == 503
    assert "busy" in refused.json()["detail"]
    assert "/rooms" not in gateway.started


async def test_streams_are_not_counted() -> None:
    gateway = _Gateway()
    app = _admission(gateway, limit=1, per_caller=1)
    async with _client(app, _session("ada")) as client:
        held = asyncio.create_task(client.get("/hold"))
        await _until(lambda: gateway.started == ["/hold"])
        streams = [
            await client.get("/chats/events"),
            await client.get("/chats/activity/events"),
        ]
        gateway.release.set()
        await held

    assert [s.status_code for s in streams] == [200, 200]


async def test_a_session_is_counted_against_its_person_and_a_forged_one_is_not() -> (
    None
):
    gateway = _Gateway()
    app = _admission(gateway, per_caller=1)
    forged = _session(
        "ada", Keyring.parse("test:" + secrets.token_hex(32), legacy_secret=None)
    )
    async with (
        _client(app, _session("ada")) as ada,
        _client(app, _session("ada")) as ada_again,
        _client(app, forged) as impostor,
    ):
        held = asyncio.create_task(ada.get("/hold"))
        await _until(lambda: gateway.started == ["/hold"])
        # Another session of the same person shares their turns.
        same_person = await ada_again.get("/rooms")
        # A token signed with another key names nobody: it is counted
        # against its address, and cannot use up anyone else's turns.
        not_ada = await impostor.get("/rooms")
        gateway.release.set()
        await held

    assert same_person.status_code == 429
    assert not_ada.status_code == 200


async def test_a_new_bearer_token_each_request_still_waits_in_its_address_line() -> (
    None
):
    gateway = _Gateway()
    app = _admission(gateway, per_caller=1)
    async with _client(app) as client:

        def bearer() -> dict[str, str]:
            return {"authorization": f"Bearer {secrets.token_hex(16)}"}

        held = asyncio.create_task(client.get("/hold", headers=bearer()))
        await _until(lambda: gateway.started == ["/hold"])
        # A token no gateway route takes names nobody, however new it is.
        second = await client.get("/auth/login", headers=bearer())
        gateway.release.set()
        await held

    assert second.status_code == 429


async def test_the_cloud_controllers_token_runs_in_a_line_of_its_own() -> None:
    gateway = _Gateway()
    app = _admission(gateway, per_caller=1)
    async with _client(app) as client:
        held = asyncio.create_task(
            client.get("/hold", headers={"authorization": "Bearer guess"})
        )
        await _until(lambda: gateway.started == ["/hold"])
        controller = await client.get(
            "/hosted-controller/machines",
            headers={"authorization": f"Bearer {_CONTROLLER_TOKEN}"},
        )
        gateway.release.set()
        await held

    assert controller.status_code == 200


async def test_callers_with_nothing_running_are_forgotten() -> None:
    gateway = _Gateway()
    gateway.release.set()
    app = _admission(gateway)
    for name in ("ada", "bob", "cy"):
        async with _client(app, _session(name)) as client:
            assert (await client.get("/rooms")).status_code == 200

    assert app._turns.running == {}
    assert app._turns.idle


async def test_reads_run_under_the_statement_timeout_and_writes_do_not() -> None:
    gateway = _Gateway()
    gateway.release.set()
    app = _admission(gateway)
    async with _client(app, _session("ada")) as client:
        read = await client.get("/rooms")
        write = await client.post("/rooms")

    assert (read.text, write.text) == ("10s", "none")


class _Cancelled(Exception):
    sqlstate = "57014"


async def test_a_request_a_statement_timeout_stopped_is_answered_503() -> None:
    gateway = _Gateway()
    timed_out = _Cancelled("canceling statement due to statement timeout")
    gateway.raise_on["/slow"] = timed_out
    app = _admission(gateway)
    async with _client(app, _session("ada")) as client:
        read = await client.get("/slow")
        # A write runs without the read timeout, but one Postgres stopped all
        # the same (a callback, or a limit set on the role) is no 500 either.
        write = await client.post("/slow")

    assert (read.status_code, write.status_code) == (503, 503)
    assert "took longer than Switch allows" in read.json()["detail"]
    assert app._turns.idle


async def test_any_other_error_still_reaches_the_server() -> None:
    gateway = _Gateway()
    gateway.raise_on["/broken"] = _Cancelled("canceling statement due to user request")
    app = _admission(gateway)
    async with _client(app, _session("ada")) as client:
        with pytest.raises(_Cancelled):
            await client.get("/broken")


async def test_a_turn_handed_to_a_request_that_went_away_passes_to_the_next() -> None:
    turns = _Turns(limit=1, share=1, burst=1, anonymous=1)
    assert await turns.take("ada", 1.0)
    leaving = asyncio.create_task(turns.take("bob", 1.0))
    staying = asyncio.create_task(turns.take("cy", 1.0))
    await asyncio.sleep(0.01)
    leaving.cancel()
    await asyncio.sleep(0.01)
    turns.give_back("ada")

    assert await staying
    with pytest.raises(asyncio.CancelledError):
        await leaving
    turns.give_back("cy")
    assert turns.idle


# Sharing turns past a caller's share (`caller_burst`).


async def test_a_caller_alone_runs_past_its_share_up_to_its_burst() -> None:
    gateway = _Gateway()
    app = _admission(gateway, limit=10, per_caller=2, caller_burst=4)
    async with _client(app, _session("ada")) as ada:
        held = [asyncio.create_task(ada.get(f"/hold/{i}")) for i in range(5)]
        await _until(lambda: len(gateway.started) == 4)
        await asyncio.sleep(0.05)
        # Four run with nobody else waiting; the fifth waits for one of them.
        assert len(gateway.started) == 4
        gateway.release.set()
        answers = await asyncio.gather(*held)

    assert [a.status_code for a in answers] == [200] * 5


async def test_a_caller_that_arrives_goes_ahead_of_one_past_its_share() -> None:
    turns = _Turns(limit=4, share=1, burst=3, anonymous=4)
    for _ in range(3):
        assert await turns.take("ada", 0)
    assert await turns.take("cy", 0)
    # The process is full: ada's fourth and then bob's first both wait.
    ada_more = asyncio.create_task(turns.take("ada", 1.0))
    await asyncio.sleep(0.01)
    bob = asyncio.create_task(turns.take("bob", 1.0))
    await asyncio.sleep(0.01)

    turns.give_back("ada")

    # The turn goes to bob, who had none running, though ada asked first.
    assert await bob
    assert not ada_more.done()
    # And ada, past her share with others running, waits until she is back
    # under her share.
    turns.give_back("ada")
    assert not ada_more.done()
    turns.give_back("ada")
    assert await ada_more
    assert turns.running == {"ada": 1, "cy": 1, "bob": 1}


async def test_a_caller_past_its_share_never_keeps_another_from_a_free_turn() -> None:
    turns = _Turns(limit=10, share=1, burst=5, anonymous=10)
    assert await turns.take("ada", 0)
    assert await turns.take("ada", 0)  # alone: past her share, within burst
    # Free turns are left, so bob runs at once.
    assert await turns.take("bob", 0)
    # With nobody waiting ada may still go on bursting.
    assert await turns.take("ada", 0)
    assert turns.running == {"ada": 3, "bob": 1}


async def test_an_address_never_runs_past_its_share() -> None:
    # The defaults: 30 turns, a share of 4, a burst of 15, 7 for addresses.
    turns = _Turns(limit=30, share=4, burst=15, anonymous=7)
    for _ in range(4):
        assert await turns.take("address:10.0.0.1", 0)
    # Alone, with nobody waiting, and still held to its share.
    assert not await turns.take("address:10.0.0.1", 0)
    # So a second address finds the rest of the anonymous budget.
    for _ in range(3):
        assert await turns.take("address:10.0.0.2", 0)
    assert turns.anonymous_full("address:10.0.0.2")
    # A signed-in person still finds a turn.
    assert await turns.take("user:ada", 0)


async def test_callers_past_their_share_leave_a_newcomer_its_share() -> None:
    turns = _Turns(limit=30, share=4, burst=15, anonymous=7)
    taken = {"user:ada": 0, "user:bob": 0}
    for caller in taken:
        while await turns.take(caller, 0):
            taken[caller] += 1
    # Ada reaches her burst; bob stops where a whole share is still free.
    assert taken == {"user:ada": 15, "user:bob": 11}
    for _ in range(4):
        assert await turns.take("user:cy", 0)
    assert turns.running_total == 30


async def test_a_caller_never_runs_past_its_burst() -> None:
    gateway = _Gateway()
    app = _admission(gateway, limit=10, per_caller=1, caller_burst=2)
    async with _client(app, _session("ada")) as ada:
        held = [asyncio.create_task(ada.get(f"/hold/{i}")) for i in range(2)]
        await _until(lambda: len(gateway.started) == 2)
        refused = await ada.get("/more")
        gateway.release.set()
        await asyncio.gather(*held)

    # Turned away as her own, not the process's: 8 turns were still free.
    assert refused.status_code == 429


# A body that does not arrive in time.


def _posting_app() -> FastAPI:
    api = FastAPI()

    @api.post("/rooms")
    async def create(body: dict[str, str]) -> dict[str, str]:
        return body

    return api


async def _trickle(stop: asyncio.Event) -> AsyncIterator[bytes]:
    yield b'{"name": '
    await stop.wait()
    yield b'"late"}'


async def test_a_body_that_trickles_in_loses_its_turn() -> None:
    app = _admission(_posting_app(), per_caller=1, body_timeout_s=0.2)  # type: ignore[arg-type]
    stop = asyncio.Event()
    async with _client(app, _session("ada")) as client:
        slow = await client.post(
            "/rooms",
            content=_trickle(stop),
            headers={"content-type": "application/json"},
        )
        stop.set()
        # Its turn was given back: the caller's next request is served.
        after = await client.post("/rooms", json={"name": "on time"})

    assert slow.status_code == 408
    assert "did not finish arriving within 0.2 seconds" in slow.json()["detail"]
    assert after.status_code == 200
    assert app._turns.idle


async def test_an_app_reading_the_body_itself_is_answered_408_too() -> None:
    async def reader(scope: Scope, receive: Receive, send: Send) -> None:
        while (await receive()).get("more_body"):
            pass
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = _admission(reader, body_timeout_s=0.2)  # type: ignore[arg-type]
    stop = asyncio.Event()
    async with _client(app, _session("ada")) as client:
        slow = await client.post("/upload", content=_trickle(stop))
        stop.set()

    assert slow.status_code == 408
    assert app._turns.idle


async def test_a_body_that_arrives_in_time_is_served() -> None:
    async def in_parts() -> AsyncIterator[bytes]:
        for part in (b'{"name": ', b'"on ', b'time"}'):
            await asyncio.sleep(0.02)
            yield part

    app = _admission(_posting_app(), body_timeout_s=1.0)  # type: ignore[arg-type]
    async with _client(app, _session("ada")) as client:
        answer = await client.post(
            "/rooms", content=in_parts(), headers={"content-type": "application/json"}
        )

    assert answer.status_code == 200
    assert answer.json() == {"name": "on time"}


# Requests without a session, and how many callers it takes to fill the share.


async def test_requests_without_a_session_at_their_budget_leave_signed_in_people_served() -> (
    None
):
    gateway = _Gateway()
    app = _admission(gateway, limit=4, per_caller=1, anonymous=2)
    async with (
        _client(app, address="192.0.2.1") as first,
        _client(app, address="192.0.2.2") as second,
        _client(app, address="192.0.2.3") as third,
        _client(app, _session("ada"), address="192.0.2.4") as ada,
    ):
        held = [
            asyncio.create_task(first.get("/hold/1")),
            asyncio.create_task(second.get("/hold/2")),
        ]
        await _until(lambda: len(gateway.started) == 2)
        # A new address is a new caller, but not a new budget.
        refused = await third.get("/auth/login")
        served = await ada.get("/rooms")
        gateway.release.set()
        await asyncio.gather(*held)

    assert refused.status_code == 503
    assert "not signed in" in refused.json()["detail"]
    assert "/auth/login" not in gateway.started
    assert served.status_code == 200
    assert app._turns.idle


async def test_completed_requests_without_a_session_give_back_their_anonymous_turns() -> (
    None
):
    gateway = _Gateway()
    gateway.release.set()
    app = _admission(gateway, limit=4, per_caller=1, anonymous=2)
    async with (
        _client(app, address="192.0.2.1") as first,
        _client(app, address="192.0.2.2") as second,
    ):
        statuses = [
            (await client.get("/auth/login")).status_code
            for client in (first, second) * 3
        ]

    assert statuses == [200] * 6
    assert app._turns.running_anonymous == 0
    assert not app._turns.anonymous_full("address:192.0.2.1")
    assert app._turns.idle


async def test_callers_at_their_share_leave_room_for_one_more() -> None:
    defaults = SwitchConfig.model_fields
    pool = defaults["db_pool_size"].default + defaults["db_max_overflow"].default
    limit = int(pool * defaults["gateway_pool_share"].default)
    each = defaults["gateway_requests_per_caller"].default
    callers = (limit - 1) // each
    gateway = _Gateway()
    app = _admission(gateway, limit=limit, per_caller=each)
    clients = [_client(app, _session(f"user-{n}")) for n in range(callers + 1)]
    held = [
        asyncio.create_task(client.get(f"/hold/{n}/{i}"))
        for n, client in enumerate(clients[:-1])
        for i in range(each)
    ]
    await _until(lambda: len(gateway.started) == callers * each)
    one_more = await clients[-1].get("/rooms")
    gateway.release.set()
    await asyncio.gather(*held)
    await asyncio.gather(*(c.aclose() for c in clients))

    assert callers >= 7
    assert one_more.status_code == 200


def _from(address: str) -> Scope:
    return {"type": "http", "headers": [], "client": (address, 123)}


def test_two_addresses_in_one_ipv6_64_are_one_caller() -> None:
    def key(address: str) -> str:
        return caller_key(_from(address), _KEYRING)

    assert key("2001:db8:1:2::1") == key("2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert key("2001:db8:1:2::1") == "address:2001:db8:1:2::/64"
    assert key("2001:db8:1:3::1") != key("2001:db8:1:2::1")
    assert key("::ffff:192.0.2.10") == key("192.0.2.10") == "address:192.0.2.10"
    assert key("testclient") == "address:testclient"


# GET routes that write (`writes_on_get`).


async def test_a_get_route_that_writes_runs_without_the_read_timeout() -> None:
    seen: dict[str, str | None] = {}

    async def a_session() -> None:
        # Stands for the route's own dependencies, such as its database
        # session: they run after the marker, before any transaction begins.
        seen["dependency"] = current_statement_timeout()

    api = FastAPI()

    @api.get("/callback", dependencies=[Depends(writes_on_get)])
    async def callback(_: None = Depends(a_session)) -> dict[str, str | None]:
        return {"limit": current_statement_timeout()}

    @api.get("/rooms")
    async def rooms() -> dict[str, str | None]:
        return {"limit": current_statement_timeout()}

    app = _admission(api)  # type: ignore[arg-type]
    async with _client(app, _session("ada")) as client:
        callback_answer = (await client.get("/callback")).json()
        read_answer = (await client.get("/rooms")).json()

    assert seen["dependency"] is None
    assert callback_answer == {"limit": None}
    assert read_answer == {"limit": "10s"}
    # Lifted for that request only.
    assert current_statement_timeout() is None


def _gateway_routes() -> list[APIRoute]:
    routes: list[APIRoute] = []
    for module in pkgutil.walk_packages(
        switch_core.gateway.__path__, switch_core.gateway.__name__ + "."
    ):
        for value in vars(importlib.import_module(module.name)).values():
            if isinstance(value, APIRouter):
                routes += [r for r in value.routes if isinstance(r, APIRoute)]
    return routes


def test_every_gateway_callback_is_marked_as_a_get_that_writes() -> None:
    """A sign-in provider sends the browser back to a callback with a GET, and
    the callback stores the sign-in or connection: under the read timeout it
    could be stopped part way. A new callback without the marker fails here."""
    callbacks = [
        r
        for r in _gateway_routes()
        if "GET" in r.methods and r.path.rstrip("/").endswith("/callback")
    ]
    assert {r.path for r in callbacks} >= {
        "/auth/oidc/callback",
        "/service-connections/{service}/flows/callback",
        "/provider-connections/github/callback",
    }
    for route in callbacks:
        marked = [d.call for d in route.dependant.dependencies]
        assert writes_on_get in marked, route.path
