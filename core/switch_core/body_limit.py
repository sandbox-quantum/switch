"""Caps the size of a request body before anything reads or parses it.

One pod serves every tenant, and several routes read the whole body into
memory before they check a thing: a public webhook before its signature, a
controller's token exchange before authentication, an upload before its size
limit. This middleware sits outside every other layer of the app, so it runs
before the refusal breaker and the bearer check.

A request whose `Content-Length` is over the cap for its route is answered 413
without reaching the app. A body with no `Content-Length` is counted as it is
read, and the read that passes the cap raises `BodyTooLarge` instead of
handing the bytes on; whatever the app then answers is dropped and the caller
gets the same 413. The body itself is never read here, so a handler that needs
it (a webhook checking its signature) reads it exactly as before.

The two upload routes get the upload cap, and the plug-in relay
(`plugins/relay.py`), the stores Switch keeps for plug-ins
(`plugins/kept_store.py`) and the upload of a plug-in's package, by a person
(`gateway/plugins.py`) or by an agent (`plugins/publishing.py`), their own;
every other route, JSON, webhooks and controller routes alike, gets the
request cap.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence

from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switch_core.skill_limits import get_skill_limits

logger = logging.getLogger(__name__)

# Agents' requests to a plug-in's store through Switch (`plugins/relay.py`).
PLUGIN_RELAY_PREFIX = "/plugins/v1/stores/"
# An item's version sent to a store Switch keeps (`plugins/kept_store.py`),
# and a hosted plug-in's package (`gateway/plugins.py`): both as large as what
# the relay passes on. The package comes as multipart, hence the allowance.
_PLUGIN_KEPT_PREFIX = "/plugins/v1/kept/"
# A hosted plug-in's package sent by an agent, as the request's whole body
# (`plugins/publishing.py`).
PLUGIN_PUBLISH_ROUTE = "/plugins/v1/packages"
_PLUGIN_PACKAGE_ROUTE = "/gateway/plugins/packages"
_MULTIPART_FRAMING_BYTES = 64 * 1024

_UPLOAD_ROUTES = (
    re.compile(r"^/agents/[^/]+/rooms/[^/]+/media$"),
    re.compile(r"^/gateway/chats/[^/]+/attachments$"),
)
# Skill import / re-import accept up to `SkillLimits.upload_max_bytes` (plus multipart framing).
_SKILL_IMPORT_ROUTES = (
    re.compile(r"^/gateway/skills/import$"),
    re.compile(r"^/gateway/skills/[^/]+/reimport$"),
)
# Controllers read refusals from the management error envelope; everything
# else on this app reads FastAPI's `detail`.
_MANAGEMENT_PREFIX = "/v1/management/"
_VALIDATION_ERROR = "validation_error"
_READ_CHUNK_BYTES = 64 * 1024


class BodyTooLarge(HTTPException):
    def __init__(self, limit: int) -> None:
        super().__init__(413, too_large_message(limit))


class PartTooLarge(ValueError):
    """An uploaded file passed its size limit while it was being read."""

    def __init__(self, filename: str, limit: int) -> None:
        super().__init__(f"'{filename}' is over the {limit}-byte limit")
        self.filename = filename
        self.limit = limit


class PostTooLarge(ValueError):
    """A post's files together passed its size limit while they were read."""

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"this post's files come to more than the {limit}-byte limit for "
            "one post; send them in several posts"
        )
        self.limit = limit


def too_large_message(limit: int) -> str:
    return (
        f"The request body is over the {limit}-byte limit for this route. "
        "Send less in one request."
    )


def is_upload_route(method: str, path: str) -> bool:
    return method == "POST" and any(route.match(path) for route in _UPLOAD_ROUTES)


def is_skill_import_route(method: str, path: str) -> bool:
    return method == "POST" and any(route.match(path) for route in _SKILL_IMPORT_ROUTES)


class BodyLimit:
    def __init__(
        self,
        app: ASGIApp,
        *,
        request_max_bytes: int,
        upload_max_bytes: int,
        skill_import_max_bytes: int | None = None,
        plugin_relay_max_bytes: int | None = None,
    ) -> None:
        self.app = app
        self._request_max_bytes = request_max_bytes
        self._upload_max_bytes = upload_max_bytes
        self._skill_import_max_bytes = skill_import_max_bytes
        self._plugin_relay_max_bytes = plugin_relay_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        if is_upload_route(method, path):
            limit = self._upload_max_bytes
        elif self._plugin_relay_max_bytes is not None and path.startswith(
            (PLUGIN_RELAY_PREFIX, _PLUGIN_KEPT_PREFIX)
        ):
            limit = self._plugin_relay_max_bytes
        elif self._plugin_relay_max_bytes is not None and (
            method == "POST" and path == PLUGIN_PUBLISH_ROUTE
        ):
            limit = self._plugin_relay_max_bytes
        elif self._plugin_relay_max_bytes is not None and (
            method == "POST" and path == _PLUGIN_PACKAGE_ROUTE
        ):
            limit = self._plugin_relay_max_bytes + _MULTIPART_FRAMING_BYTES
        elif is_skill_import_route(method, path):
            configured = (
                self._skill_import_max_bytes
                if self._skill_import_max_bytes is not None
                else get_skill_limits().import_body_max_bytes
            )
            limit = max(self._request_max_bytes, configured)
        else:
            limit = self._request_max_bytes
        declared = _content_length(scope)
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            _log_refusal(method, limit)
            await _too_large(send, path, limit)
            return

        received = 0
        cut = False
        started = False

        async def counted_receive() -> Message:
            nonlocal received, cut
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    cut = True
                    raise BodyTooLarge(limit)
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if cut:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not cut:
                raise
        if cut:
            _log_refusal(method, limit)
            if not started:
                await _too_large(send, path, limit)


async def read_part(upload: UploadFile, limit: int) -> bytes:
    """An uploaded file's bytes, read a chunk at a time. Raises `PartTooLarge`
    as soon as it passes `limit`, so an oversize file is never held whole."""
    [data] = await read_parts([upload], part_limit=limit, total_limit=limit)
    return data


async def read_parts(
    uploads: Sequence[UploadFile], *, part_limit: int, total_limit: int
) -> list[bytes]:
    """Each uploaded file's bytes, read a chunk at a time. Raises
    `PartTooLarge` as soon as one file passes `part_limit`, or `PostTooLarge`
    as soon as all of them together pass `total_limit`, so an oversize post is
    never held whole."""
    parts: list[bytes] = []
    total = 0
    for upload in uploads:
        chunks: list[bytes] = []
        size = 0
        while chunk := await upload.read(_READ_CHUNK_BYTES):
            size += len(chunk)
            total += len(chunk)
            if size > part_limit:
                raise PartTooLarge(upload.filename or "attachment", part_limit)
            if total > total_limit:
                raise PostTooLarge(total_limit)
            chunks.append(chunk)
        parts.append(b"".join(chunks))
    return parts


def _content_length(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            declared: str = value.decode("latin-1").strip()
            return declared
    return None


def _log_refusal(method: str, limit: int) -> None:
    logger.warning(
        "A %s request body over the %d-byte limit was refused (413)", method, limit
    )


async def _too_large(send: Send, path: str, limit: int) -> None:
    message = too_large_message(limit)
    body: dict[str, object]
    if path.startswith(_MANAGEMENT_PREFIX):
        body = {
            "error": {
                "code": _VALIDATION_ERROR,
                "message": message,
                "retryable": False,
            }
        }
    else:
        body = {"detail": message}
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})
