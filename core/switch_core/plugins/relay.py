"""Agents' requests to a plug-in's store, forwarded by Switch.

A plug-in's store may be reachable only from inside the network Switch runs
in, while its agents run anywhere Switch is reachable from: a cloud box, a
laptop. So `get_item_pass` hands an agent an address on Switch,
`<the address it reached Switch at>/plugins/v1/stores/<plugin id>`, and
Switch forwards what the agent sends there to the store, at its `relay_url`
(or its `base_url`). People's browsers keep the store's own address.

A request goes through when it carries a pass Switch signed for that plug-in,
as `Authorization: Bearer <pass>` or as one segment of its path (a view page's
address), or when it is a GET the plug-in's manifest lets through: an exact
`openPaths` entry (its publish script, say), or a path under a
`selfCheckedPaths` prefix, where the store checks a token of its own. The
store checks the pass itself as well.

Forwarded: the method, the rest of the path, the query, the body (at most
`PLUGIN_RELAY_MAX_BYTES`, refused before it is read by `body_limit.py`) and a
short list of headers. Answered: the store's status, its body (at most the
same) and a short list of its headers, never a cookie or its framing and CORS
headers. A redirect into the store, whole address or path, is pointed at the
relay instead.

What comes back may be a page agents wrote, scripts and all, served from
Switch's own address, where the dashboard's session lives. Every answer is
made inert to a browser: `Content-Security-Policy: sandbox` with nothing
allowed gives it no origin of its own, and nosniff keeps it the type it says.
A request that carries the dashboard's session cookie is refused outright: no
browser of a signed-in person has a reason to come here.

Every forward goes through the server's outbound policy (`outbound.py`), so a
store at a private address is reached only where the operator listed its host
in `OUTBOUND_ALLOWED_PRIVATE_HOSTS`; otherwise a workspace admin could point a
plug-in at any service inside the network and read it through here.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from switch_core.body_limit import PLUGIN_RELAY_PREFIX
from switch_core.gateway.origin_check import COOKIE
from switch_core.outbound import OutboundURLRefused
from switch_core.plugins.apps_address import KEPT_PREFIX
from switch_core.plugins.passes import PassInvalid, verify_pass

if TYPE_CHECKING:
    from switch_core.plugins.items import KnownPlugin, RoomItems

logger = logging.getLogger(__name__)

METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
TIMEOUT_SECONDS = 60.0

# What a request takes to the store, and what an answer brings back.
FORWARDED_REQUEST_HEADERS = (
    "authorization",
    "content-type",
    "content-encoding",
    "accept",
    "if-none-match",
    "if-modified-since",
)
# The answer comes back decoded, so its encoding is not passed on, and the
# store is not asked for one.
FORWARDED_ANSWER_HEADERS = (
    "content-type",
    "content-disposition",
    "cache-control",
    "etag",
    "last-modified",
    "location",
)
INERT_HEADERS = {
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def address_on_switch(switch_url: str, https_hosts: frozenset[str]) -> str:
    """`switch_url`, the address a caller reached Switch at, as the caller
    names it, with no trailing slash. A request on one of `https_hosts` came
    over TLS ended in front of Switch, so it looks like http here: its
    address is https (`SwitchConfig.https_hosts`)."""
    parts = urlsplit(switch_url.rstrip("/"))
    scheme, netloc = parts.scheme, parts.netloc
    if scheme == "http" and parts.hostname and parts.hostname.lower() in https_hosts:
        scheme = "https"
        if parts.port == 80:
            netloc = netloc.rsplit(":", 1)[0]
    return f"{scheme}://{netloc}{parts.path}"


def relay_url(switch_url: str, plugin_id: str, https_hosts: frozenset[str]) -> str:
    """Where an agent that reached Switch at `switch_url` reaches the store
    of the plug-in `plugin_id`."""
    return (
        f"{address_on_switch(switch_url, https_hosts)}{PLUGIN_RELAY_PREFIX}{plugin_id}"
    )


def kept_store_url(switch_url: str, plugin_id: str, https_hosts: frozenset[str]) -> str:
    """Where an agent that reached Switch at `switch_url` reaches the store
    Switch keeps for the plug-in `plugin_id` (`kept_store.py`)."""
    return f"{address_on_switch(switch_url, https_hosts)}{KEPT_PREFIX}{plugin_id}"


def _refusal(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"detail": message}, headers=INERT_HEADERS
    )


def _bearer(request: Request) -> str | None:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


_MAX_UNQUOTE_PASSES = 10


def _unquote_all(value: str) -> tuple[str, bool]:
    """Decode percent-encoding up to `_MAX_UNQUOTE_PASSES` times, returning
    the decoded string and whether decoding stabilized within the bound."""
    for _ in range(_MAX_UNQUOTE_PASSES):
        decoded = unquote(value)
        if decoded == value:
            return value, True
        value = decoded
    return value, unquote(value) == value


def _is_store_path(path: str) -> bool:
    """Whether `path` names a path inside a store, with no `.` or `..`
    segment, backslash, query, fragment or control character, encoded or not."""
    decoded, fully_decoded = _unquote_all(path)
    if not fully_decoded:
        return False
    return (
        path.startswith("/")
        and not any(bad in path or bad in decoded for bad in ("//", "\\", "?", "#"))
        and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded)
        and not any(
            segment in ("..", ".") or "/" in _unquote_all(segment)[0]
            for segment in path.split("/")
        )
        and not any(segment in ("..", ".") for segment in decoded.split("/"))
    )


def _passes_in(path: str) -> list[str]:
    """The segments of `path` that look like a pass, for a view page's
    address."""
    return [segment for segment in path.split("/") if segment.startswith("v1.")]


def let_through(
    plugin: KnownPlugin, method: str, path: str, bearer: str | None, now: int
) -> str | None:
    """None when the request may go to the store, else why not. `path` is
    the store's path, starting with `/`."""
    if not _is_store_path(path):
        return "The address names no path inside the store."
    if method in ("GET", "HEAD"):
        if path in plugin.open_paths:
            return None
        if any(
            prefix and (path == prefix or path.startswith(prefix.rstrip("/") + "/"))
            for prefix in plugin.self_checked_paths
        ):
            return None
    candidates = ([bearer] if bearer else []) + _passes_in(path)
    if not candidates:
        return (
            "Send a pass from get_item_pass, as `Authorization: Bearer <pass>` "
            "or in the address the item's instructions give."
        )
    reason = "The pass is not one Switch signed for this plug-in."
    for token in candidates:
        try:
            claims = verify_pass(plugin.secret, token, now)
        except PassInvalid as error:
            reason = str(error)
            continue
        if claims.plugin == plugin.id and claims.tenant == plugin.tenant_id:
            return None
    return reason


def _location(value: str, store: str, prefix: str) -> str:
    """A redirect the store answered, pointed at the relay when it points
    into the store."""
    base = store.rstrip("/")
    if value == base or value.startswith(base + "/"):
        return prefix + value[len(base) :]
    if value.startswith("/") and not value.startswith("//"):
        return prefix + value
    return value


def create_plugin_relay_router(
    room_items: RoomItems, client: httpx.AsyncClient, max_bytes: int
) -> APIRouter:
    """The relay's route, on the public side of Switch beside the change
    notices. `client` reaches only what the outbound policy allows."""
    router = APIRouter()

    @router.api_route(
        PLUGIN_RELAY_PREFIX + "{plugin_id}/{path:path}",
        methods=METHODS,
        include_in_schema=False,
    )
    async def relay(plugin_id: str, path: str, request: Request) -> Response:
        if COOKIE in request.cookies:
            return _refusal(
                400,
                "This address is for agents; it takes no signed-in browser. "
                "Open the item from Switch instead.",
            )
        plugin = await room_items.plugin_by_id(plugin_id)
        if plugin is None:
            return _refusal(404, f"There is no plug-in {plugin_id!r} with a store.")
        if plugin.kept:
            return _refusal(
                404,
                f"Switch keeps plug-in {plugin.slug!r}'s items itself, so there "
                "is no store to forward to: use the address get_item_pass "
                "answers.",
            )
        store_path = "/" + path
        if not _is_store_path(store_path):
            return _refusal(400, "The address names no path inside the store.")
        refusal = let_through(
            plugin, request.method, store_path, _bearer(request), int(time.time())
        )
        if refusal is not None:
            return _refusal(401, refusal)

        target = plugin.relay_url.rstrip("/") + store_path
        if request.url.query:
            target += "?" + request.url.query
        headers = {
            name: value
            for name, value in request.headers.items()
            if name in FORWARDED_REQUEST_HEADERS
        }
        outgoing = client.build_request(
            request.method,
            target,
            headers=headers,
            content=request.stream() if request.method not in ("GET", "HEAD") else None,
            timeout=TIMEOUT_SECONDS,
        )
        try:
            answer = await client.send(outgoing, stream=True)
        except OutboundURLRefused as error:
            logger.error(
                "The relay may not reach plug-in %s's store at %s: %s. List its "
                "host in OUTBOUND_ALLOWED_PRIVATE_HOSTS to allow it.",
                plugin.slug,
                plugin.relay_url,
                error,
            )
            return _refusal(
                502,
                f"Switch may not reach plug-in {plugin.slug!r}'s store; whoever "
                "runs Switch must allow its address.",
            )
        except httpx.HTTPError as error:
            logger.warning(
                "The relay could not reach plug-in %s's store at %s: %s",
                plugin.slug,
                plugin.relay_url,
                error,
            )
            return _refusal(502, f"Plug-in {plugin.slug!r}'s store did not answer.")

        declared = answer.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > max_bytes:
            await answer.aclose()
            logger.warning(
                "Plug-in %s's store answered %s bytes to the relay, over its "
                "limit of %d",
                plugin.slug,
                declared,
                max_bytes,
            )
            return _refusal(502, "The store's answer is larger than Switch passes on.")

        prefix = PLUGIN_RELAY_PREFIX + plugin_id
        out_headers = {
            name: (
                _location(value, plugin.relay_url, prefix)
                if name == "location"
                else value
            )
            for name, value in answer.headers.items()
            if name in FORWARDED_ANSWER_HEADERS
        }
        out_headers.update(INERT_HEADERS)

        async def body() -> AsyncIterator[bytes]:
            sent = 0
            try:
                async for chunk in answer.aiter_bytes():
                    sent += len(chunk)
                    if sent > max_bytes:
                        logger.warning(
                            "Plug-in %s's store answered the relay more than %d "
                            "bytes; cut it off",
                            plugin.slug,
                            max_bytes,
                        )
                        return
                    yield chunk
            finally:
                await answer.aclose()

        return StreamingResponse(
            body(), status_code=answer.status_code, headers=out_headers
        )

    return router
