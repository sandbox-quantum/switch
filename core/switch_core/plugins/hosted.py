"""The screens of plug-ins Switch hosts, served from their uploaded packages.

A plug-in whose manifest says `"screens": {"hosted": true}` has no web server:
its built app is uploaded as a package (`packages.py`), each upload a version
kept as files (`db/stores/plugin_file_store.py`, under `ui:<slug>`), and
served here:

    GET /apps/{tenant_id}/{slug}/{path}        the version that is live
    GET /apps/{tenant_id}/{slug}/@{n}/{path}   version n, live or not

Version n by its number is a preview, for whoever decides what goes live: it
is served only to a person signed in on the apps address who administers the
workspace (`workspace_admins`), or to the holder of a ticket the gateway gave
an admin (`preview_tickets.py`). A ticket comes in the address the dashboard
opens (`?ticket=`); it is kept as a cookie for that version's path alone and
the address answered again without it, so the draft's own code never sees it. What is live is served to anyone, as any web
app's files are; what it shows comes from the gateway, which asks who is
signed in.

A path that names no file and has no dot in its last part is answered the
version's `index.html`, as a single-page app's routes need.

**Only on the apps address** (`apps_address.py`): a request whose `Host` is
any other is answered 404, as if nothing were here. This is the boundary.
What is served is a workspace's own code, which acts in a browser as whoever
is signed in on the host it is served from, and on some deployments the
dashboard is served from the API's host.

The app calls `/gateway` on its own host, which this same process answers;
its address is the plug-in's one URL, so the Origin check and the sign-in
landing take it as they take any plug-in's screens.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.plugin_file_store import (
    PluginFileStore,
    PluginVersionStore,
    ui_owner,
)
from switch_core.db.stores.plugin_store import PluginStore
from switch_core.gateway.auth import signed_in_user
from switch_core.plugins.apps_address import HOSTED_PREFIX, is_apps_host
from switch_core.plugins.manifest import SLUG_PATTERN
from switch_core.plugins.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_COOKIE,
    TICKET_PARAM,
    ticket_opens,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.config import SwitchConfig
    from switch_core.db.stores.user_store import UserStore
    from switch_core.keys import Keyring

INDEX = "index.html"
HASHED_PREFIX = "assets/"
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"
# A preview is one person's to see: no shared cache keeps it.
PREVIEW = "private, no-cache"
_TENANT_ID = re.compile(r"^[0-9a-fA-F-]{1,64}$")
_VERSION_SEGMENT = re.compile(r"^@([1-9][0-9]{0,8})$")


class Viewer(Enum):
    """Who asks for a preview, as far as a preview cares."""

    SIGNED_OUT = "signed out"
    MEMBER = "not an admin"
    ADMIN = "admin"


# Who a request is, to the workspace whose id is given.
ViewerOf = Callable[[Request, str], Awaitable[Viewer]]


def workspace_admins(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> ViewerOf:
    """Who a request is by the dashboard's session cookie, which a person
    signed in on the apps address carries there: read as the gateway reads it
    (`gateway.auth.signed_in_user`), then asked whether they administer the
    workspace."""

    async def viewer(request: Request, tenant_id: str) -> Viewer:
        async with tenant_session(session_factory, tenant_id) as session:
            user = await signed_in_user(request, session, user_store, config)
            if user is None:
                return Viewer.SIGNED_OUT
            if await user_store.administers(session, user):
                return Viewer.ADMIN
        return Viewer.MEMBER

    return viewer


def _not_here() -> Response:
    """What any path with no route is answered."""
    return JSONResponse(status_code=404, content={"detail": "Not Found"})


def _not_found(message: str) -> Response:
    return _plain(404, message)


def _plain(status: int, message: str) -> Response:
    return Response(
        status_code=status,
        content=message,
        media_type="text/plain; charset=utf-8",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


def _etag_matches(request: Request, etag: str) -> bool:
    asked = request.headers.get("if-none-match", "")
    return any(
        candidate.strip().removeprefix("W/") == etag for candidate in asked.split(",")
    )


def create_hosted_router(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    apps_url: str | None,
    keyring: Keyring,
    viewer_of: ViewerOf,
) -> APIRouter:
    """The hosted screens' routes, on the root app. `apps_url` is the apps
    address, the one host they are served on; `viewer_of` says who asks for
    a preview (`workspace_admins`)."""
    router = APIRouter()
    plugins = PluginStore()
    versions = PluginVersionStore()
    files = PluginFileStore()
    prefix = HOSTED_PREFIX + "{tenant_id}/{slug}"

    def on_apps_host(request: Request) -> bool:
        return is_apps_host(request.headers.get("host"), apps_url)

    @router.get(prefix, include_in_schema=False)
    async def add_slash(tenant_id: str, slug: str, request: Request) -> Response:
        if not on_apps_host(request):
            return _not_here()
        return Response(status_code=308, headers={"Location": f"{request.url.path}/"})

    @router.get(prefix + "/{path:path}", include_in_schema=False)
    async def serve(tenant_id: str, slug: str, path: str, request: Request) -> Response:
        if not on_apps_host(request):
            return _not_here()
        if not _TENANT_ID.fullmatch(tenant_id) or not SLUG_PATTERN.fullmatch(slug):
            return _not_found("There is no such plug-in here.")
        first, slash, rest = path.partition("/")
        preview = _VERSION_SEGMENT.fullmatch(first)
        if preview is not None and not slash:
            return Response(
                status_code=308, headers={"Location": f"{request.url.path}/"}
            )
        if preview is not None:
            number = int(preview.group(1))

            def opens(ticket: str | None) -> bool:
                return ticket is not None and ticket_opens(
                    keyring,
                    ticket,
                    tenant=tenant_id,
                    slug=slug,
                    version=number,
                    now=int(time.time()),
                )

            offered = request.query_params.get(TICKET_PARAM)
            if opens(offered):
                assert offered is not None
                answer = Response(
                    status_code=303,
                    headers={"Location": request.url.path, "Cache-Control": "no-store"},
                )
                answer.set_cookie(
                    TICKET_COOKIE,
                    offered,
                    max_age=PREVIEW_TICKET_SECONDS,
                    path=f"{HOSTED_PREFIX}{tenant_id}/{slug}/{first}/",
                    httponly=True,
                    secure=request.url.scheme == "https"
                    or (apps_url or "").startswith("https://"),
                    samesite="lax",
                )
                return answer
        if preview is not None and not opens(request.cookies.get(TICKET_COOKIE)):
            viewer = await viewer_of(request, tenant_id)
            if viewer is Viewer.SIGNED_OUT:
                return _plain(
                    401,
                    "A version that is not live is shown only to an admin of "
                    "its workspace: sign in to Switch as one, then open this "
                    "address again.",
                )
            if viewer is not Viewer.ADMIN:
                return _not_found(
                    "A version that is not live is shown only to an admin of "
                    "its workspace: sign in to Switch as one."
                )
        owner = ui_owner(slug)
        async with tenant_session(session_factory, tenant_id) as session:
            if preview is not None:
                version = int(preview.group(1))
                if await versions.get(session, slug, version) is None:
                    return _not_found(f"Plug-in {slug} has no version {version}.")
                path = rest
            else:
                plugin = await plugins.get_by_slug(session, slug)
                if plugin is None or not plugin.hosted:
                    return _not_found("There is no such plug-in here.")
                if plugin.live_version is None:
                    return _not_found(f"Plug-in {slug} has no version live yet.")
                version = plugin.live_version
            file = await files.get(session, owner, version, path or INDEX)
            if file is None and "." not in path.rsplit("/", 1)[-1]:
                file = await files.get(session, owner, version, INDEX)
        if file is None:
            return _not_found("There is no such file in this plug-in.")
        etag = f'"{file.sha256}"'
        headers = {
            "X-Content-Type-Options": "nosniff",
            "ETag": etag,
            "Cache-Control": (
                PREVIEW
                if preview is not None
                else IMMUTABLE
                if file.path.startswith(HASHED_PREFIX)
                else REVALIDATE
            ),
        }
        if _etag_matches(request, etag):
            return Response(status_code=304, headers=headers)
        return Response(
            content=file.data, media_type=file.content_type, headers=headers
        )

    return router
