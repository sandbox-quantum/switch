"""The screens of plug-ins Switch hosts, served from their uploaded packages.

A plug-in whose manifest says `"screens": {"hosted": true}` has no web server:
its built app is uploaded as a package (`packages.py`), each upload a version
kept as files (`db/stores/plugin_file_store.py`, under `ui:<slug>`), and
served here:

    GET /apps/{tenant_id}/{slug}/{path}        the version that is live
    GET /apps/{tenant_id}/{slug}/@{n}/{path}   version n, live or not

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
from switch_core.plugins.apps_address import HOSTED_PREFIX, is_apps_host
from switch_core.plugins.manifest import SLUG_PATTERN

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

INDEX = "index.html"
HASHED_PREFIX = "assets/"
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"
_TENANT_ID = re.compile(r"^[0-9a-fA-F-]{1,64}$")
_VERSION_SEGMENT = re.compile(r"^@([1-9][0-9]{0,8})$")


def _not_here() -> Response:
    """What any path with no route is answered."""
    return JSONResponse(status_code=404, content={"detail": "Not Found"})


def _not_found(message: str) -> Response:
    return Response(
        status_code=404,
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
    session_factory: async_sessionmaker[AsyncSession], *, apps_url: str | None
) -> APIRouter:
    """The hosted screens' routes, on the root app. `apps_url` is the apps
    address, the one host they are served on."""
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
                IMMUTABLE if file.path.startswith(HASHED_PREFIX) else REVALIDATE
            ),
        }
        if _etag_matches(request, etag):
            return Response(status_code=304, headers=headers)
        return Response(
            content=file.data, media_type=file.content_type, headers=headers
        )

    return router
