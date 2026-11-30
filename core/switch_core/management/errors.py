"""The error envelope every management route answers with.

`{"error": {"code", "message", "retryable"}}`, with `code` from
`reason_codes`. Routes raise `ManagementError`; `ManagementRoute` turns it,
and a request that fails validation, into that envelope, so neither the agent
bridge's nor the gateway's own `{"detail": ...}` handlers are involved.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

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


def _validation_shape(exc: RequestValidationError) -> str:
    """Where each field failed and how (`proof.code: missing`), never the value
    sent: an enrolment's body carries its one-time code."""
    parts = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        parts.append(f"{location}: {error.get('type', 'invalid')}")
    return "; ".join(parts) or "invalid request"


#: One log line per route and failure shape in this window; the rest are
#: counted into the next line, so a client repeating a bad body every few
#: seconds can't flood the log.
INVALID_LOG_WINDOW_S = 600.0


class _InvalidRequestLog:
    """When each (method, route, shape) was last logged, and how many of it
    went unlogged since. Per process; bounded by the routes and shapes there
    are, since no value sent is part of the key."""

    def __init__(self) -> None:
        self._last: dict[tuple[str, str, str], tuple[float, int]] = {}

    def note(self, method: str, route: str, shape: str, now: float) -> None:
        key = (method, route, shape)
        last = self._last.get(key)
        if last is not None and now - last[0] < INVALID_LOG_WINDOW_S:
            self._last[key] = (last[0], last[1] + 1)
            return
        unlogged = 0 if last is None else last[1]
        self._last[key] = (now, 0)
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
    return getattr(route, "path", None) or request.url.path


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
                    _validation_shape(exc),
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
