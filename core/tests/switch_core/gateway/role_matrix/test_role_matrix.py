"""Every gateway route, asked by every persona, answers as `routes.py` says.

This is the server's half of "no route relies on the UI to hide an action":
whatever a page offers or hides, the route itself refuses whoever may not use
it. The table is held to the committed route snapshot, which CI keeps equal to
the routes the server mounts (`scripts/e2e_surface.py --check`), so a route
cannot be added without saying here who may use it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from switch_core import box_cluster
from switch_core.db.engine import create_session_factory
from switch_core.db.models import TENANT_ZERO_ID
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.switch_core.gateway.role_matrix.access import Expected, matches
from tests.switch_core.gateway.role_matrix.harness import (
    REPO_ROOT,
    SURFACE,
    People,
    Persona,
    build_gateway,
    client,
    seed_people,
    socket_status,
    stream_status,
)
from tests.switch_core.gateway.role_matrix.routes import (
    ROUTES,
    STREAMS,
    UNAUTHENTICATED,
    Ask,
)
from tests.switch_core.gateway.role_matrix.world import World

SNAPSHOT = REPO_ROOT / "console" / "tooling-e2e" / "surface" / "server-surface.json"
_MODULE_ASYNC = pytest.mark.asyncio(loop_scope="module")
_PERSONA_PLACEHOLDERS = ("{self_id}", "{email_domain}")


@pytest.fixture(autouse=True)
def _no_box_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """`build_gateway` runs once per module and sets box_cluster off; keep it
    off after conftest's per-test `_box_cluster_on` runs."""
    monkeypatch.setattr(box_cluster, "_process_on", False)


def _uses_persona_placeholder(ask: Ask) -> bool:
    parts: list[str] = [ask.path, *ask.params.values()]
    if ask.json is not None:
        parts.append(json.dumps(ask.json))
    return any(p in text for p in _PERSONA_PLACEHOLDERS for text in parts)


class _MatrixEnv:
    def __init__(
        self,
        engine: AsyncEngine,
        session_factory: async_sessionmaker[AsyncSession],
        gateway: FastAPI,
    ) -> None:
        self.engine = engine
        self.session_factory = session_factory
        self.gateway = gateway
        self.people: People | None = None
        self.dirty = True
        self._counter = 0

    def next_tag(self) -> str:
        self._counter += 1
        return f"r{self._counter}"

    async def reset(self) -> People:
        await empty_the_database(self.engine)
        self.gateway.state.matrix_lifecycle.agents.clear()
        self.people = await seed_people(self.session_factory)
        self.dirty = False
        return self.people

    async def ready_people(self, *, read_only: bool) -> People:
        if read_only and not self.dirty and self.people is not None:
            return self.people
        people = await self.reset()
        if not read_only:
            self.dirty = True
        return people


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def matrix_env(postgres_schema: str) -> AsyncIterator[_MatrixEnv]:
    engine = create_async_engine(postgres_schema)
    session_factory = create_session_factory(engine)
    gateway = build_gateway(session_factory)
    try:
        with tenant_scope(TENANT_ZERO_ID):
            yield _MatrixEnv(engine, session_factory, gateway)
    finally:
        await engine.dispose()


def _shown(expected: Expected) -> str:
    return str(sorted(expected)) if isinstance(expected, frozenset) else str(expected)


def _snapshot() -> dict[str, str]:
    routes = json.loads(SNAPSHOT.read_text())["gatewayRoutes"]
    return {route["route"]: route["auth"] for route in routes}


def test_the_table_says_who_may_use_every_route_the_server_mounts() -> None:
    snapshot = _snapshot()
    tables = (ROUTES, STREAMS, UNAUTHENTICATED)
    named = [key for table in tables for key in table]
    assert len(named) == len(set(named)), "a route is in two tables"
    assert set(named) - set(snapshot) == set(), "routes the server no longer mounts"
    assert set(snapshot) - set(named) == set(), "routes nobody said who may use"
    assert set(UNAUTHENTICATED) == {
        key for key, auth in snapshot.items() if auth != "session"
    }


@_MODULE_ASYNC
async def test_the_matrix_asks_the_app_the_server_mounts(
    matrix_env: _MatrixEnv,
) -> None:
    """Every route in the snapshot is mounted on the app the matrix asks, so
    an answer here is the answer a deployment gives."""
    assert set(SURFACE._routes_by_key(matrix_env.gateway)) == set(_snapshot())


@_MODULE_ASYNC
@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_each_route_answers_each_persona_as_it_should(
    matrix_env: _MatrixEnv, route: str
) -> None:
    case = ROUTES[route]
    read_only = case.ask.method == "GET" and not _uses_persona_placeholder(case.ask)
    people = await matrix_env.ready_people(read_only=read_only)
    wrong: list[str] = []
    async with client(matrix_env.gateway) as http:
        shared_ask: Ask | None = None
        if read_only:
            shared_world = World(
                matrix_env.session_factory,
                people,
                matrix_env.next_tag(),
                http,
                matrix_env.gateway,
            )
            shared_ask = await shared_world.fill(case.ask)
        for persona in Persona:
            if shared_ask is not None:
                ask = shared_ask
            else:
                world = World(
                    matrix_env.session_factory,
                    people,
                    persona.value,
                    http,
                    matrix_env.gateway,
                )
                ask = await world.fill(case.ask)
            response = await http.request(
                ask.method,
                ask.path,
                json=ask.json,
                params=ask.params,
                headers=people.headers(persona),
            )
            expected = case.expect[persona]
            if not matches(expected, response.status_code):
                wrong.append(
                    f"{persona.value}: expected {_shown(expected)}, got "
                    f"{response.status_code} {response.text[:300]}"
                )
    assert not wrong, f"{route} ({case.why or 'plain rule'}):\n" + "\n".join(wrong)


@_MODULE_ASYNC
async def test_streams_answer_whom_they_should(
    matrix_env: _MatrixEnv,
) -> None:
    """The routes whose answer is a stream or a socket: each persona may open
    their own, and nobody may without a session."""
    people = await matrix_env.ready_people(read_only=False)
    opened: dict[str, dict[str, int]] = {}
    for route, opens in (
        ("GET /gateway/chats/events", stream_status),
        ("GET /gateway/chats/activity/events", stream_status),
        ("WS /gateway/changes/ws", socket_status),
    ):
        path = STREAMS[route].ask.path
        opened[route] = {
            persona.value: await opens(
                matrix_env.gateway, path, people.headers(persona)
            )
            for persona in Persona
        }
        opened[route]["nobody"] = await opens(matrix_env.gateway, path, {})
    everyone = [persona.value for persona in Persona]
    assert opened == {
        "GET /gateway/chats/events": {**dict.fromkeys(everyone, 200), "nobody": 401},
        "GET /gateway/chats/activity/events": {
            **dict.fromkeys(everyone, 200),
            "nobody": 401,
        },
        "WS /gateway/changes/ws": {**dict.fromkeys(everyone, 101), "nobody": 401},
    }


@_MODULE_ASYNC
async def test_only_the_people_in_a_chat_may_upload_to_it(
    matrix_env: _MatrixEnv,
) -> None:
    people = await matrix_env.ready_people(read_only=False)
    answers: dict[str, int] = {}
    async with client(matrix_env.gateway) as http:
        for persona in Persona:
            world = World(
                matrix_env.session_factory,
                people,
                persona.value,
                http,
                matrix_env.gateway,
            )
            ask = await world.fill(
                STREAMS["POST /gateway/chats/{room_id}/attachments"].ask
            )
            response = await http.post(
                ask.path,
                data={"uploadId": f"{persona.value}-upload"},
                files={"file": ("note.txt", b"hello", "text/plain")},
                headers=people.headers(persona),
            )
            answers[persona.value] = response.status_code
    # The chat is private: not there for those who may not see it, and refused
    # to the operator, who sees every room but is not in this one.
    assert answers == {
        **dict.fromkeys(
            (Persona.ORG_ADMIN, Persona.WORKSPACE_ADMIN, Persona.MEMBER), 404
        ),
        Persona.OPERATOR: 403,
        Persona.OWNER: 200,
    }


@_MODULE_ASYNC
@pytest.mark.parametrize("route", sorted(UNAUTHENTICATED))
async def test_a_route_without_a_session_answers_everyone_alike(
    matrix_env: _MatrixEnv, route: str
) -> None:
    """It reads no session, so being signed in, and as whom, changes nothing."""
    method, path = route.split(" ", 1)
    path = path.replace("{service}", "github").replace(
        "{machine_id}", "no-such-machine"
    )
    people = await matrix_env.ready_people(read_only=(method == "GET"))
    async with client(matrix_env.gateway) as http:
        answers = {
            persona.value: (
                await http.request(method, path, headers=people.headers(persona))
            ).status_code
            for persona in Persona
        }
        nobody = (await http.request(method, path)).status_code
    assert set(answers.values()) == {nobody}, answers


@_MODULE_ASYNC
@pytest.mark.parametrize("action", ["bulk-delete", "bulk-archive"])
async def test_bulk_room_actions_touch_only_rooms_the_caller_may(
    matrix_env: _MatrixEnv, action: str
) -> None:
    """They answer everyone, skipping each room the caller may not delete or
    change, so what each persona was let do is in the count, and naming each
    room they skipped with the reason the route for that room would give: a
    room they may not see is not found, as an unknown id is."""
    people = await matrix_env.ready_people(read_only=False)
    counts: dict[str, int] = {}
    refused: dict[str, list[dict[str, str]]] = {}
    room_ids: dict[str, str] = {}
    readable_ids: dict[str, str] = {}
    async with client(matrix_env.gateway) as http:
        for persona in Persona:
            world = World(
                matrix_env.session_factory,
                people,
                persona.value,
                http,
                matrix_env.gateway,
            )
            room_ids[persona.value] = await world.room()
            readable_ids[persona.value] = await world.readable_room()
            body: dict[str, object] = {
                "room_ids": [
                    room_ids[persona.value],
                    readable_ids[persona.value],
                    "no-such-room",
                ]
            }
            if action == "bulk-archive":
                body["archived"] = True
            response = await http.post(
                f"/gateway/rooms/{action}", json=body, headers=people.headers(persona)
            )
            assert response.status_code == 200, response.text
            counted = response.json()
            counts[persona.value] = counted[
                "deleted" if action == "bulk-delete" else "updated"
            ]
            refused[persona.value] = counted["refused"]
    # Administering the workspace lets nobody delete or change someone
    # else's room; the operator still may.
    let_through = {Persona.OWNER, Persona.OPERATOR}
    assert counts == {
        persona.value: 2 if persona in let_through else 0 for persona in Persona
    }
    gone = {"room_id": "no-such-room", "reason": "Room not found"}
    why = {
        "bulk-delete": "Only the room's owner can delete this room.",
        "bulk-archive": (
            "Only the room's owner or a room admin can archive or unarchive this room."
        ),
    }[action]
    assert refused == {
        persona.value: [gone]
        if persona in let_through
        else [
            {"room_id": room_ids[persona.value], "reason": "Room not found"},
            {"room_id": readable_ids[persona.value], "reason": why},
            gone,
        ]
        for persona in Persona
    }
