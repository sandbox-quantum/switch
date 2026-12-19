"""Change notices: a plugin telling Switch one of its items changed.

`POST /plugins/v1/items/changed`, on the public side of Switch (beside the
messaging webhooks), with no session: the plugin proves the request with the
secret it shares with Switch.

    X-Switch-Plugin:    <plugin id, or plugin slug>
    X-Switch-Timestamp: <Unix seconds>
    X-Switch-Signature: v1=<hex HMAC-SHA256(key = the shared secret as UTF-8,
                                            message = timestamp + "." + body)>

    {"item": <room item id>, "revision": <int>,
     "summary": {...} (optional), "title": <str> (optional)}

`X-Switch-Plugin` names the plugin by its id, or by its slug, which is how a
plugin declared in configuration (`plugins/declared.py`) is known in every
workspace at once: a value that is no plugin's id is taken as a slug, and the
plugin is then the one with that slug in the workspace of the item the body
names, whose secret must have signed it.

A missing or wrong signature, or a timestamp more than `SKEW_SECONDS` away
from Switch's clock, is a 401; an unknown plugin a 404, and so is an item the
plugin does not keep. A notice is applied
only when its revision is newer than the one Switch holds, so a replayed or
late notice changes nothing (`{"applied": false}`); together with the
timestamp, a captured notice cannot be played back to undo a later change.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from switch_core.plugins.manifest import SLUG_PATTERN, PluginError

if TYPE_CHECKING:
    from switch_core.plugins.items import KnownPlugin, RoomItems

logger = logging.getLogger(__name__)

PUBLIC_PATH_PREFIX = "/plugins"
CHANGED_PATH = f"{PUBLIC_PATH_PREFIX}/v1/items/changed"
SKEW_SECONDS = 300
PLUGIN_HEADER = "x-switch-plugin"
TIMESTAMP_HEADER = "x-switch-timestamp"
SIGNATURE_HEADER = "x-switch-signature"
SIGNATURE_PREFIX = "v1="
BODY_MAX_BYTES = 16 * 1024


class NoticeUnauthenticated(ValueError):
    """A notice whose signature or timestamp does not hold."""


def notice_signature(secret: str, timestamp: str, body: bytes) -> str:
    """The `X-Switch-Signature` value for `body` sent at `timestamp`."""
    digest = hmac.new(
        secret.encode(), timestamp.encode("ascii") + b"." + body, hashlib.sha256
    ).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def check_notice(
    secret: str, timestamp: str, signature: str, body: bytes, now: int
) -> None:
    """Raise `NoticeUnauthenticated` unless `signature` is `secret`'s over
    `timestamp` and `body`, and `timestamp` is within `SKEW_SECONDS` of `now`."""
    try:
        sent = int(timestamp)
    except ValueError as error:
        raise NoticeUnauthenticated("The timestamp is not Unix seconds.") from error
    if abs(now - sent) > SKEW_SECONDS:
        raise NoticeUnauthenticated(
            f"The timestamp is more than {SKEW_SECONDS} seconds from Switch's clock."
        )
    if not hmac.compare_digest(
        signature.encode(), notice_signature(secret, timestamp, body).encode()
    ):
        raise NoticeUnauthenticated("The signature is not this plugin's.")


def _refused(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"detail": {"code": code, "message": message}}
    )


def _changed_body(body: bytes) -> tuple[str, int, dict[str, Any] | None, str | None]:
    try:
        parsed = json.loads(body)
    except ValueError as error:
        raise PluginError(422, "INVALID_NOTICE", "The body is not JSON.") from error
    if not isinstance(parsed, dict):
        raise PluginError(422, "INVALID_NOTICE", "The body is a JSON object.")
    item = parsed.get("item")
    revision = parsed.get("revision")
    summary = parsed.get("summary")
    title = parsed.get("title")
    if not isinstance(item, str) or not item:
        raise PluginError(422, "INVALID_NOTICE", "`item` is the room item's id.")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise PluginError(
            422, "INVALID_NOTICE", "`revision` is a non-negative integer."
        )
    if summary is not None and not isinstance(summary, dict):
        raise PluginError(422, "INVALID_NOTICE", "`summary` is a JSON object.")
    if title is not None and not isinstance(title, str):
        raise PluginError(422, "INVALID_NOTICE", "`title` is a string.")
    return item, revision, summary, title


async def _named_plugin(items: RoomItems, named: str, body: bytes) -> KnownPlugin:
    """The plugin `X-Switch-Plugin` names: by id, or else by slug, in the
    workspace of the item the body is about."""
    plugin = await items.plugin_by_id(named)
    if plugin is not None:
        return plugin
    if not SLUG_PATTERN.fullmatch(named):
        raise PluginError(404, "NO_SUCH_PLUGIN", "There is no such plugin.")
    item_id, _, _, _ = _changed_body(body)
    return await items.plugin_by_slug_for_item(named, item_id)


def create_plugin_notice_router(items: RoomItems) -> APIRouter:
    """`POST /plugins/v1/items/changed`, mounted where the outside world
    reaches Switch."""
    router = APIRouter()

    @router.post(CHANGED_PATH)
    async def item_changed(request: Request) -> JSONResponse:
        named = request.headers.get(PLUGIN_HEADER)
        timestamp = request.headers.get(TIMESTAMP_HEADER)
        signature = request.headers.get(SIGNATURE_HEADER)
        if not named or not timestamp or not signature:
            return _refused(
                401,
                "UNSIGNED",
                "A change notice carries X-Switch-Plugin, X-Switch-Timestamp "
                "and X-Switch-Signature.",
            )
        body = await request.body()
        if len(body) > BODY_MAX_BYTES:
            return _refused(
                413, "NOTICE_TOO_LARGE", f"At most {BODY_MAX_BYTES:,} bytes."
            )
        try:
            plugin = await _named_plugin(items, named, body)
        except PluginError as error:
            return _refused(error.status, error.code, error.message)
        try:
            check_notice(
                plugin.secret, timestamp, signature, body, now=int(time.time())
            )
        except NoticeUnauthenticated as error:
            logger.warning(
                "Refused a change notice for plugin %s (%s) in workspace %s: %s",
                plugin.slug,
                plugin.id,
                plugin.tenant_id,
                error,
            )
            return _refused(401, "BAD_SIGNATURE", str(error))
        try:
            item_id, revision, summary, title = _changed_body(body)
            applied = await items.apply_change(
                plugin,
                item_id=item_id,
                revision=revision,
                summary=summary,
                title=title,
            )
        except PluginError as error:
            return _refused(error.status, error.code, error.message)
        return JSONResponse({"applied": applied})

    return router
