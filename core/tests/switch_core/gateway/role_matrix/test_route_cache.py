"""The gateway `build_gateway` makes from cached routes (`route_cache`) is the
gateway it makes without them, route for route."""

from __future__ import annotations

import contextlib
import inspect
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.switch_core.gateway.role_matrix import harness
from tests.switch_core.gateway.role_matrix.route_cache import cached_routes


def _named(call: Any) -> Any:
    """A function by where it is defined: an app's own closures (its
    `/openapi.json` handler, say) are new objects in every app."""
    if inspect.isfunction(call):
        return (call.__module__, call.__qualname__)
    return call


def _dependencies(dependant: Dependant) -> list[Any]:
    """Each dependency a route runs, with what it reads, in order, all the way down."""
    return [
        (
            _named(dependency.call),
            dependency.name,
            dependency.use_cache,
            [field.name for field in dependency.path_params],
            [field.name for field in dependency.query_params],
            [field.name for field in dependency.header_params],
            [field.name for field in dependency.cookie_params],
            [field.name for field in dependency.body_params],
            _dependencies(dependency),
        )
        for dependency in dependant.dependencies
    ]


def _route(route: Any, app: FastAPI) -> tuple[Any, ...]:
    shape = (
        type(route),
        route.path,
        getattr(route, "methods", None),
        route.name,
        _named(route.endpoint),
    )
    if isinstance(route, APIRoute):
        assert route.dependency_overrides_provider is app, route.path
        return (
            *shape,
            route.status_code,
            route.response_model,
            route.response_class,
            route.tags,
            route.dependencies,
            route.include_in_schema,
            route.unique_id,
            [field.name for field in route.dependant.body_params],
            _dependencies(route.dependant),
        )
    if isinstance(route, APIWebSocketRoute):
        return (*shape, route.dependencies, _dependencies(route.dependant))
    return shape


def _calls(dependant: Dependant) -> list[Any]:
    return [
        call
        for dependency in dependant.dependencies
        for call in (dependency.call, *_calls(dependency))
    ]


def _objects(app: FastAPI) -> list[Any]:
    """Every endpoint and dependency an app's routes call, flattened."""
    return [
        call
        for route in app.router.routes
        for call in (
            route.endpoint,  # type: ignore[attr-defined]
            *(_calls(route.dependant) if hasattr(route, "dependant") else []),
        )
    ]


def _routes(app: FastAPI) -> list[tuple[Any, ...]]:
    return [_route(route, app) for route in app.router.routes]


def test_cached_routes_are_the_routes(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    cached = harness.build_gateway(session_factory)
    again = harness.build_gateway(session_factory)
    with monkeypatch.context() as uncached:
        uncached.setattr(harness, "cached_routes", contextlib.nullcontext)
        fresh = harness.build_gateway(session_factory)

    api_routes = [r for r in again.router.routes if isinstance(r, APIRoute)]
    assert len(api_routes) > 100
    # The second build took the first one's analysis, not its own.
    assert all(
        mine.dependant is theirs.dependant
        for mine, theirs in zip(
            api_routes,
            (r for r in cached.router.routes if isinstance(r, APIRoute)),
            strict=True,
        )
    )
    assert _routes(again) == _routes(fresh)
    # And an app's own closures are its own: whatever two apps built without
    # the cache share, they share with it, and nothing else.
    first, second, third = _objects(cached), _objects(again), _objects(fresh)
    assert len(first) == len(second) == len(third)
    assert [a is b for a, b in zip(first, second, strict=True)] == [
        a is c for a, c in zip(first, third, strict=True)
    ]
    assert again.router.on_startup == fresh.router.on_startup
    assert again.router.on_shutdown == fresh.router.on_shutdown
    assert again.openapi() == fresh.openapi()


def _who() -> str:
    return "nobody"


def _started() -> None:
    pass


def test_each_app_answers_to_its_own_overrides() -> None:
    """The gateway has no startup handlers and no app-level overrides at
    build time, so what the comparison above cannot see is checked here."""
    router = APIRouter(on_startup=[_started])

    @router.get("/who")
    def who(name: str = Depends(_who)) -> str:
        return name

    with cached_routes():
        first, second = FastAPI(), FastAPI()
        first.include_router(router, prefix="/a")
        second.include_router(router, prefix="/a")
    first.dependency_overrides[_who] = lambda: "first"

    assert TestClient(first).get("/a/who").json() == "first"
    assert TestClient(second).get("/a/who").json() == "nobody"
    assert _started in first.router.on_startup
    assert _started in second.router.on_startup

    @router.get("/later")
    def later() -> str:
        return "later"

    with cached_routes():
        third = FastAPI()
        third.include_router(router, prefix="/a")
    assert TestClient(third).get("/a/later").json() == "later"
