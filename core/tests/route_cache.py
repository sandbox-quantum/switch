"""Building FastAPI apps without analysing their routes again for every test.

The role-matrix gateway tests (`role_matrix/harness.build_gateway`), the
management harness (`management/harness.build_harness`) and the surface
snapshot tests (`test_e2e_surface.py`, whose every render builds the gateway
once per feature flag) each build many apps, and most of that time is
FastAPI's `include_router` analysing the same few hundred routes again: their
signatures, dependencies and response models, none of which differ from one
app to the next. Inside `cached_routes()`, `include_router`
analyses each router once per process and gives every later app a shallow copy
of each route, rebound to that app so its `dependency_overrides` apply to it
alone.

A router is analysed again if it is not the same object or no longer has the
same number of routes; the arguments it is included with, and the including
app's own route defaults, are part of the key.
`gateway/role_matrix/test_route_cache.py` checks that an app built this way
has the routes one built without it has, and `test_e2e_surface.py` that a
surface rendered this way is the one rendered without it.

It reaches into FastAPI's routing internals; if one of them goes, the import
below fails, rather than the cache doing something else.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.routing import (
    APIRoute,
    APIWebSocketRoute,
    _merge_lifespan_context,
    get_websocket_app,
    request_response,
    websocket_session,
)
from starlette.routing import BaseRoute


@dataclass(frozen=True)
class _Analysed:
    router: APIRouter
    route_count: int
    routes: list[BaseRoute]


_ANALYSED: dict[tuple[int, str], _Analysed] = {}


@contextlib.contextmanager
def cached_routes() -> Iterator[None]:
    """`FastAPI.include_router` from the cache, for the length of the block."""
    original = FastAPI.include_router
    FastAPI.include_router = _include_router  # type: ignore[method-assign,assignment]
    try:
        yield
    finally:
        FastAPI.include_router = original  # type: ignore[method-assign]


def _app_defaults(app: FastAPI) -> dict[str, Any]:
    """What `APIRouter.include_router` takes from the router it adds to."""
    return {
        "default_response_class": app.router.default_response_class,
        "generate_unique_id_function": app.router.generate_unique_id_function,
        "deprecated": app.router.deprecated,
        "include_in_schema": app.router.include_in_schema,
        "strict_content_type": app.router.strict_content_type,
    }


def _key(
    router: APIRouter, kwargs: dict[str, Any], defaults: dict[str, Any]
) -> tuple[int, str]:
    return (id(router), repr((sorted(kwargs.items()), sorted(defaults.items()))))


def _analysed(
    router: APIRouter, kwargs: dict[str, Any], defaults: dict[str, Any]
) -> _Analysed:
    key = _key(router, kwargs, defaults)
    hit = _ANALYSED.get(key)
    if hit is None or hit.router is not router or hit.route_count != len(router.routes):
        holder = APIRouter(**defaults)
        holder.include_router(router, **kwargs)
        hit = _Analysed(
            router=router, route_count=len(router.routes), routes=holder.routes
        )
        _ANALYSED[key] = hit
    return hit


def _include_router(self: FastAPI, router: APIRouter, **kwargs: Any) -> None:
    for route in _analysed(router, kwargs, _app_defaults(self)).routes:
        mine = copy.copy(route)
        if isinstance(mine, APIRoute):
            mine.dependency_overrides_provider = self
            mine.app = request_response(mine.get_route_handler())
        elif isinstance(mine, APIWebSocketRoute):
            mine.dependency_overrides_provider = self
            mine.app = websocket_session(
                get_websocket_app(
                    dependant=mine.dependant,
                    dependency_overrides_provider=self,
                    embed_body_fields=mine._embed_body_fields,
                )
            )
        self.router.routes.append(mine)
    for handler in router.on_startup:
        self.router.add_event_handler("startup", handler)
    for handler in router.on_shutdown:
        self.router.add_event_handler("shutdown", handler)
    self.router.lifespan_context = _merge_lifespan_context(
        self.router.lifespan_context, router.lifespan_context
    )
