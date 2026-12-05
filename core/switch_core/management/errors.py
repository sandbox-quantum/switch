"""The error envelope every management route answers with.

`{"error": {"code", "message", "retryable"}}`, with `code` from
`reason_codes`. Routes raise `ManagementError`; `ManagementRoute` turns it,
and a request that fails validation, into that envelope, so neither the agent
bridge's nor the gateway's own `{"detail": ...}` handlers are involved.
"""

from __future__ import annotations

import logging
import re
import time
import types
import typing
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from switch_core.management import reason_codes
from switch_core.observability.hosted import record_credential_refusal, route_kind

logger = logging.getLogger(__name__)


class ManagementError(Exception):
    def __init__(
        self, status_code: int, code: str, message: str, *, retryable: bool = False
    ) -> None:
        super().__init__(message)
        if code not in reason_codes.ALL_REASON_CODES:
            raise ValueError(f"Unknown reason code: {code!r}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable

    def body(self) -> dict[str, Any]:
        return error_body(self.code, self.message, retryable=self.retryable)


def error_body(code: str, message: str, *, retryable: bool) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "retryable": retryable}}


def not_found(what: str) -> ManagementError:
    return ManagementError(404, reason_codes.NOT_FOUND, f"{what} not found")


def _describe_validation(exc: RequestValidationError) -> str:
    parts = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        parts.append(f"{location}: {error.get('msg', 'invalid')}")
    return "; ".join(parts) or "invalid request"


#: The longest part of a logged location; anything longer is cut.
MAX_LOGGED_PART = 64
#: A location part the route doesn't declare: a key the client chose.
EXTRA_PART = "<extra>"
#: A list position, so a long list can't make each failure a new line.
INDEX_PART = "<index>"

_LOCATION_PARAMS = {
    "body": "body_params",
    "query": "query_params",
    "path": "path_params",
    "header": "header_params",
    "cookie": "cookie_params",
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _unwrapped(annotation: Any) -> list[Any]:
    """`annotation` with Optional, Union and Annotated taken apart."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType, typing.Annotated):
        args = typing.get_args(annotation)
        if origin is typing.Annotated:
            args = args[:1]
        return [t for arg in args for t in _unwrapped(arg)]
    return [annotation]


def _step(candidates: list[Any], part: Any) -> tuple[str, list[Any]]:
    """How `part` is logged, given the types it may index into, and the types
    under it. Only a field a model declares is logged by name, and a list
    position as `<index>`; anything else (a map's key, a key the model
    doesn't declare) is `<extra>`, and nothing under it is followed."""
    for candidate in (t for c in candidates for t in _unwrapped(c)):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            if isinstance(part, str):
                for name, field in candidate.model_fields.items():
                    if part in (name, field.alias):
                        return name, [field.annotation]
            continue
        origin = typing.get_origin(candidate)
        args = typing.get_args(candidate)
        if isinstance(part, int) and origin in (list, tuple, set, frozenset):
            return INDEX_PART, [a for a in args if a is not Ellipsis]
    if isinstance(part, int):
        return INDEX_PART, []
    return EXTRA_PART, []


def _location(loc: tuple[Any, ...], route: Any) -> str:
    if not loc:
        return "<request>"
    root, rest = loc[0], loc[1:]
    attr = _LOCATION_PARAMS.get(root) if isinstance(root, str) else None
    if attr is None:
        return EXTRA_PART
    labels = [root]
    dependant = getattr(route, "dependant", None)
    params = [] if dependant is None else list(getattr(dependant, attr))
    candidates: list[Any] = []
    if rest and isinstance(rest[0], str):
        named = [p for p in params if rest[0] in (p.name, p.alias)]
        if named:
            labels.append(named[0].name)
            candidates = [named[0].field_info.annotation]
            rest = rest[1:]
        elif root == "body" and len(params) == 1:
            candidates = [params[0].field_info.annotation]
    for part in rest:
        label, candidates = _step(candidates, part)
        labels.append(label)
    return ".".join(_CONTROL.sub("", label)[:MAX_LOGGED_PART] for label in labels)


def _validation_shape(exc: RequestValidationError, route: Any) -> str:
    """Where each field failed and how (`body.proof.code: missing`), never the
    value sent (an enrolment's body carries its one-time code), and never a
    key the client chose: a location part the route doesn't declare at that
    place is `<extra>`, and a list position `<index>`. Control characters are
    taken out, so no part can start a line of its own."""
    parts = []
    for error in exc.errors():
        location = _location(tuple(error.get("loc", ())), route)
        kind = _CONTROL.sub("", str(error.get("type", "invalid")))[:MAX_LOGGED_PART]
        parts.append(f"{location}: {kind}")
    return "; ".join(parts) or "invalid request"


#: One log line per route and failure shape in this window; the rest are
#: counted into the next line, so a client repeating a bad body every few
#: seconds can't flood the log.
INVALID_LOG_WINDOW_S = 600.0
#: How many (method, route, shape) entries the cap remembers; the oldest goes.
INVALID_LOG_KEYS = 256


class _InvalidRequestLog:
    """When each (method, route, shape) was last logged, and how many of it
    went unlogged since. Per process, and at most `INVALID_LOG_KEYS` entries:
    no value or key the client chose is part of the key, and the oldest entry
    goes first."""

    def __init__(self) -> None:
        self._last: OrderedDict[tuple[str, str, str], tuple[float, int]] = OrderedDict()

    def note(self, method: str, route: str, shape: str, now: float) -> None:
        key = (method, route, shape)
        last = self._last.get(key)
        if last is not None and now - last[0] < INVALID_LOG_WINDOW_S:
            self._last[key] = (last[0], last[1] + 1)
            return
        unlogged = 0 if last is None else last[1]
        self._last[key] = (now, 0)
        self._last.move_to_end(key)
        while len(self._last) > INVALID_LOG_KEYS:
            self._last.popitem(last=False)
        logger.warning(
            "Management request refused as invalid (422): %s %s: %s%s",
            method,
            route,
            shape,
            f" (and {unlogged} more since the last line)" if unlogged else "",
        )

    def reset(self) -> None:
        self._last.clear()


invalid_request_log = _InvalidRequestLog()


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unknown"


class ManagementRoute(APIRoute):
    """An APIRoute that answers failures in the management error envelope."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def envelope(request: Request) -> Response:
            try:
                return await handler(request)
            except ManagementError as exc:
                if exc.status_code == 401:
                    # A refused credential, counted by its code and kind of
                    # route only: `controller` on the controller routes (a
                    # bearer token, as the agent routes count it), else
                    # `management` (token exchange, enrolment, the gateway's).
                    kind = route_kind(request.url.path)
                    record_credential_refusal(
                        exc.code, "controller" if kind == "controller" else "management"
                    )
                return JSONResponse(exc.body(), status_code=exc.status_code)
            except RequestValidationError as exc:
                invalid_request_log.note(
                    request.method,
                    _route_template(request),
                    _validation_shape(exc, request.scope.get("route")),
                    time.monotonic(),
                )
                return JSONResponse(
                    error_body(
                        reason_codes.VALIDATION_ERROR,
                        _describe_validation(exc),
                        retryable=False,
                    ),
                    status_code=422,
                )

        return envelope
