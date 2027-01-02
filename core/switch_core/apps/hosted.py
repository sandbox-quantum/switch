"""The screens of apps Switch hosts, served from their uploaded packages.

A app whose manifest says `"screens": {"hosted": true}` has no web server:
its built app is uploaded as a package (`packages.py`), each upload a version
kept as files (`db/stores/app_file_store.py`, under `ui:<slug>`), and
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
its address is the app's one URL, so the Origin check and the sign-in
landing take it as they take any app's screens.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from switch_core.apps.apps_address import HOSTED_PREFIX, is_apps_host
from switch_core.apps.manifest import SLUG_PATTERN
from switch_core.apps.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_COOKIE,
    TICKET_PARAM,
    ticket_opens,
)
from switch_core.db.models import OfficialAppBlob, OfficialAppFile
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_file_store import (
    AppFileStore,
    AppVersionStore,
    FileMeta,
    ui_owner,
)
from switch_core.db.stores.app_store import AppStore
from switch_core.gateway.auth import signed_in_user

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
_HOSTED_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "frame-ancestors 'self'",
}


class Viewer(Enum):
    """Who asks for a hosted app or preview, relative to the target workspace."""

    SIGNED_OUT = "signed out"
    OUTSIDER = "not a member"
    MEMBER = "not an admin"
    ADMIN = "admin"


# Who a request is, to the workspace whose id is given.
ViewerOf = Callable[[Request, str], Awaitable[Viewer]]
# Optional workspace-level Apps access check (`AppsAccessGate.is_enabled`).
AccessCheck = Callable[[str], Awaitable[bool]]


def workspace_admins(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> ViewerOf:
    """Who a request is by the dashboard's session cookie, which a person
    signed in on the apps address carries there: read as the gateway reads it
    (`gateway.auth.signed_in_user`), then asked whether they belong to or
    administer the workspace."""

    async def viewer(request: Request, tenant_id: str) -> Viewer:
        async with tenant_session(session_factory, tenant_id) as session:
            user = await signed_in_user(request, session, user_store, config)
            if user is None:
                return Viewer.SIGNED_OUT
            if await user_store.administers(session, user):
                return Viewer.ADMIN
            if await user_store.is_member(session, user.id):
                return Viewer.MEMBER
        return Viewer.OUTSIDER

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
        headers={**_HOSTED_SECURITY_HEADERS, "Cache-Control": "no-store"},
    )


def _etag_matches(request: Request, etag: str) -> bool:
    asked = request.headers.get("if-none-match", "")
    return any(
        candidate.strip().removeprefix("W/") == etag for candidate in asked.split(",")
    )


async def _official_meta(
    session: AsyncSession, slug: str, version: int, path: str
) -> FileMeta | None:
    row = await session.scalar(
        select(OfficialAppFile).where(
            OfficialAppFile.slug == slug,
            OfficialAppFile.version == version,
            OfficialAppFile.path == path,
        )
    )
    if row is None:
        return None
    return FileMeta(
        path=row.path,
        sha256=row.sha256,
        size=row.size,
        content_type=row.content_type,
    )


async def _official_blob(session: AsyncSession, sha256: str) -> bytes | None:
    data: bytes | None = await session.scalar(
        select(OfficialAppBlob.data).where(OfficialAppBlob.sha256 == sha256)
    )
    return data


def create_hosted_router(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    apps_url: str | None,
    keyring: Keyring,
    viewer_of: ViewerOf,
    access_check: AccessCheck | None = None,
) -> APIRouter:
    """The hosted screens' routes, on the root app. `apps_url` is the apps
    address, the one host they are served on; `viewer_of` says who asks for
    a preview (`workspace_admins`)."""
    router = APIRouter()
    apps = AppStore()
    versions = AppVersionStore()
    files = AppFileStore()
    prefix = HOSTED_PREFIX + "{tenant_id}/{slug}"

    def on_apps_host(request: Request) -> bool:
        return is_apps_host(request.headers.get("host"), apps_url)

    @router.get(prefix, include_in_schema=False)
    async def add_slash(tenant_id: str, slug: str, request: Request) -> Response:
        if not on_apps_host(request):
            return _not_here()
        if tenant_id == "v1":
            return _not_here()
        return Response(status_code=308, headers={"Location": f"{request.url.path}/"})

    @router.get(prefix + "/{path:path}", include_in_schema=False)
    async def serve(tenant_id: str, slug: str, path: str, request: Request) -> Response:
        if not on_apps_host(request):
            return _not_here()
        if tenant_id == "v1":
            return _not_here()
        if not _TENANT_ID.fullmatch(tenant_id) or not SLUG_PATTERN.fullmatch(slug):
            return _not_found("There is no such app here.")
        if access_check is not None and not await access_check(tenant_id):
            return _plain(
                403,
                "Apps are not enabled for this workspace. Contact your Switch "
                "administrator to request access.",
            )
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
                    headers={
                        **_HOSTED_SECURITY_HEADERS,
                        "Location": request.url.path,
                        "Cache-Control": "no-store",
                    },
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
            official_source: tuple[str, int] | None = None
            if preview is not None:
                version = int(preview.group(1))
                if await versions.get(session, slug, version) is None:
                    return _not_found(f"App {slug} has no version {version}.")
                path = rest
            else:
                app = await apps.get_by_slug(session, slug)
                if app is None or not app.hosted:
                    return _not_found("There is no such app here.")
                if app.disabled_by_operator:
                    return _plain(
                        403,
                        "This app has been temporarily disabled by a Switch "
                        "administrator.",
                    )
                # Enforce cross-tenant isolation & admin-only visibility for
                # signed-in callers (unauthenticated first-visit boots the app
                # shell so PKCE SSO handoff can sign in on the apps host).
                if request.cookies.get("switch_auth") or app.visibility == "admins":
                    live_viewer = await viewer_of(request, tenant_id)
                    if live_viewer is Viewer.OUTSIDER:
                        return _plain(
                            403,
                            "You do not have access to this workspace's apps.",
                        )
                    if app.visibility == "admins" and live_viewer is not Viewer.ADMIN:
                        if live_viewer is Viewer.SIGNED_OUT:
                            # Allow signed-out shell only for non-admin-restricted apps;
                            # admin-only apps refuse until signed in as an admin.
                            return _plain(
                                403,
                                "This app is restricted to workspace admins. "
                                "Sign in to Switch as a workspace admin to open it.",
                            )
                        return _plain(
                            403,
                            "This app is restricted to workspace admins.",
                        )
                if app.live_version is None:
                    return _not_found(f"App {slug} has no version live yet.")
                version = app.live_version
                # Official catalog apps serve their immutable global UI files
                # directly unless the workspace uploaded its own version row.
                if app.official_slug is not None and (
                    await versions.get(session, slug, version) is None
                ):
                    official_source = (app.official_slug, version)

            lookup_path = path or INDEX
            if official_source is not None:
                off_slug, off_ver = official_source
                meta = await _official_meta(session, off_slug, off_ver, lookup_path)
                if meta is None and "." not in path.rsplit("/", 1)[-1]:
                    meta = await _official_meta(session, off_slug, off_ver, INDEX)
            else:
                meta = await files.get_meta(session, owner, version, lookup_path)
                if meta is None and "." not in path.rsplit("/", 1)[-1]:
                    meta = await files.get_meta(session, owner, version, INDEX)
            if meta is None:
                return _not_found("There is no such file in this app.")
            etag = f'"{meta.sha256}"'
            headers = {
                **_HOSTED_SECURITY_HEADERS,
                "ETag": etag,
                "Cache-Control": (
                    PREVIEW
                    if preview is not None
                    else IMMUTABLE
                    if meta.path.startswith(HASHED_PREFIX)
                    else REVALIDATE
                ),
            }
            # Zero-BYTEA 304: never fetch app_blobs.data on conditional cache hit.
            if _etag_matches(request, etag):
                return Response(status_code=304, headers=headers)
            if official_source is not None:
                data = await _official_blob(session, meta.sha256)
            else:
                data = await files.blob(session, meta.sha256)
        if data is None:
            return _not_found("There is no such file in this app.")
        return Response(content=data, media_type=meta.content_type, headers=headers)

    return router
