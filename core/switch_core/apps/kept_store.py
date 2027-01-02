"""The store Switch keeps for a app that has none of its own.

A app whose manifest says `"items": {"store": "switch", ...}` hosts
nothing: Switch keeps each item's versions itself, as files
(`db/stores/app_file_store.py`, under `item:<room item id>`), and serves
them here, under `/apps/v1/kept/<app id>`, on the public side of Switch
beside the relay. The contract is the one an outside store of pages offers,
so an item's instructions read the same either way:

- `GET  /publish.py`: the script an agent publishes with (`publish.py`,
  beside this module), open.
- `POST /items/{ref}/versions`: `Authorization: Bearer <write pass>` and a zip
  with `index.html` at its top (one shared top folder is taken off). Stored as
  the item's next version, and the item's room is told in the same
  transaction. Answers 201 `{"version", "files", "bytes"}`.
- `GET  /view/{pass}[/{path}][?version=]`: redirects to the item's latest
  version, or the one asked for, under `/v/{token}/`, a view token that lasts
  an hour and names that one version.
- `GET  /v/{token}/{path}`: a file of that version.
- `GET  /export/{pass}?name=&version=`: the latest version, or the one asked
  for, as a zip.

A pass is one Switch signed for the app with the secret it still has,
exactly as for an outside store (`passes.py`); nothing but Switch holds that
secret here.

What is served is pages agents wrote. On the apps address
(`apps_address.py`) a page runs, in a sandbox that gives it no origin: it can
read no cookie and no storage of that host, and its requests carry no
session. On any other address (agents reach Switch at its API address, which
may be the dashboard's) a page is inert, as the relay makes its answers, and
a request carrying the dashboard's session cookie is refused.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from switch_core.apps.apps_address import KEPT_PREFIX, is_apps_host
from switch_core.apps.files import (
    PackedFile,
    content_type_of,
    unzip,
    without_top_folder,
    zipped,
)
from switch_core.apps.manifest import AppError
from switch_core.apps.passes import (
    PassClaims,
    PassInvalid,
    b64url,
    unb64url,
    verify_pass,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_file_store import (
    AppFileStore,
    NewFile,
    item_owner,
)
from switch_core.db.stores.app_store import RoomItemStore
from switch_core.gateway.origin_check import COOKIE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.apps.items import KnownApp, RoomItems

logger = logging.getLogger(__name__)

PUBLISH_SCRIPT = Path(__file__).resolve().parent / "publish.py"
VIEW_TOKEN_VERSION = "vt1"
VIEW_TOKEN_SECONDS = 3600
VIEW_TOKEN_KEY_LABEL = b"kept-store view tokens"
INDEX = "index.html"
# A page on the apps address runs, with no origin of its own.
RUNNING_SANDBOX = "sandbox allow-scripts allow-forms allow-modals allow-popups"
INERT_SANDBOX = "sandbox"
_EXPORT_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ViewTokenInvalid(ValueError):
    """A view token that is malformed, not this app's, or expired."""


@dataclass(frozen=True)
class ViewClaims:
    item: str
    version: int
    exp: int


def _view_key(secret: str) -> bytes:
    return hmac.new(secret.encode(), VIEW_TOKEN_KEY_LABEL, hashlib.sha256).digest()


def sign_view_token(secret: str, claims: ViewClaims) -> str:
    payload = json.dumps(
        {"item": claims.item, "version": claims.version, "exp": claims.exp},
        separators=(",", ":"),
    ).encode()
    signed = f"{VIEW_TOKEN_VERSION}.{b64url(payload)}"
    signature = hmac.new(_view_key(secret), signed.encode("ascii"), hashlib.sha256)
    return f"{signed}.{b64url(signature.digest())}"


def verify_view_token(secret: str, token: str, now: int) -> ViewClaims:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != VIEW_TOKEN_VERSION:
        raise ViewTokenInvalid("Not a view token.")
    signed = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(_view_key(secret), signed.encode("ascii"), hashlib.sha256)
    try:
        signature = unb64url(parts[2])
        payload = json.loads(unb64url(parts[1]))
    except ValueError as error:
        raise ViewTokenInvalid("The view token is not base64url JSON.") from error
    if not hmac.compare_digest(signature, expected.digest()):
        raise ViewTokenInvalid("The view token is not this app's.")
    try:
        claims = ViewClaims(
            item=str(payload["item"]),
            version=int(payload["version"]),
            exp=int(payload["exp"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ViewTokenInvalid("The view token does not carry its claims.") from error
    if claims.exp <= now:
        raise ViewTokenInvalid(
            "This link to the page has expired; open the item from Switch again."
        )
    return claims


def _bearer(request: Request) -> str | None:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def store_headers(request: Request, apps_url: str | None) -> dict[str, str]:
    """What every answer of a kept store carries: a page runs on the apps
    address alone, and is inert anywhere else."""
    on_apps_host = is_apps_host(request.headers.get("host"), apps_url)
    return {
        "Content-Security-Policy": (RUNNING_SANDBOX if on_apps_host else INERT_SANDBOX),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, max-age=300",
    }


def store_refusal(
    request: Request, apps_url: str | None, status: int, message: str
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"detail": message},
        headers={**store_headers(request, apps_url), "Cache-Control": "no-store"},
    )


async def kept_app_of(
    room_items: RoomItems, apps_url: str | None, request: Request, app_id: str
) -> KnownApp:
    """The app `app_id`, when Switch keeps its items and the request
    is one a kept store takes."""
    if COOKIE in request.cookies and not is_apps_host(
        request.headers.get("host"), apps_url
    ):
        raise Refused(
            400,
            "This address is for agents; it takes no signed-in browser. "
            "Open the item from Switch instead.",
        )
    app = await room_items.app_by_id(app_id)
    if app is None or not app.kept:
        raise Refused(
            404, f"There is no app {app_id!r} whose items Switch keeps."
        )
    return app


def pass_claims_of(app: KnownApp, token: str) -> PassClaims:
    try:
        claims = verify_pass(app.secret, token, int(time.time()))
    except PassInvalid as error:
        raise Refused(401, str(error)) from error
    if claims.app != app.id or claims.tenant != app.tenant_id:
        raise Refused(401, "The pass is not one Switch signed for this app.")
    return claims


def bearer_claims_of(app: KnownApp, request: Request, ref: str) -> PassClaims:
    """The claims of the pass the request carries as its bearer token, which
    must be for the item `ref`."""
    token = _bearer(request)
    if token is None:
        raise Refused(
            401,
            "Send the pass from get_item_pass as `Authorization: Bearer <pass>`.",
        )
    claims = pass_claims_of(app, token)
    if claims.ref != ref:
        raise Refused(403, f"The pass is for item {claims.ref!r}, not {ref!r}.")
    return claims


def version_asked(request: Request, latest: int) -> int:
    """The version a request names with `?version=`, the latest when it names
    none. An item's versions are numbered from 1 with none left out."""
    asked = request.query_params.get("version")
    if asked is None:
        return latest
    if not asked.isascii() or not asked.isdigit() or not 1 <= int(asked) <= latest:
        raise Refused(
            404, f"This item has no version {asked!r}; its latest is {latest}."
        )
    return int(asked)


def create_kept_store_router(
    room_items: RoomItems,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    apps_url: str | None,
    max_bytes: int,
) -> APIRouter:
    """The kept stores' routes, on the public side of Switch beside the
    relay. `apps_url` is the apps address, the one host a page runs on;
    `max_bytes` the largest version taken, zipped or unpacked."""
    router = APIRouter()
    files = AppFileStore()
    items = RoomItemStore()
    prefix = KEPT_PREFIX + "{app_id}"

    def headers(request: Request) -> dict[str, str]:
        return store_headers(request, apps_url)

    def refusal(request: Request, status: int, message: str) -> JSONResponse:
        return store_refusal(request, apps_url, status, message)

    async def kept_app(request: Request, app_id: str) -> KnownApp:
        return await kept_app_of(room_items, apps_url, request, app_id)

    def claims_of(app: KnownApp, token: str) -> PassClaims:
        claims = pass_claims_of(app, token)
        item_type = app.item_type(claims.type)
        if item_type is not None and item_type.holds_files:
            raise Refused(
                409,
                f"A {claims.type} item holds files, not a page: list them at "
                "`items/<ref>/files` (see item_files.py).",
            )
        return claims

    def view_claims_of(app: KnownApp, token: str) -> ViewClaims:
        try:
            return verify_view_token(app.secret, token, int(time.time()))
        except ViewTokenInvalid as error:
            raise Refused(401, str(error)) from error

    @router.get(prefix + "/publish.py", include_in_schema=False)
    async def publish_script(app_id: str, request: Request) -> Response:
        try:
            await kept_app(request, app_id)
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        return Response(
            content=PUBLISH_SCRIPT.read_bytes(),
            media_type="text/x-python; charset=utf-8",
            headers={**headers(request), "Cache-Control": "no-store"},
        )

    @router.post(prefix + "/items/{ref}/versions", include_in_schema=False)
    async def publish_version(app_id: str, ref: str, request: Request) -> Response:
        try:
            app = await kept_app(request, app_id)
            token = _bearer(request)
            if token is None:
                raise Refused(
                    401,
                    "Send the write pass from get_item_pass as "
                    "`Authorization: Bearer <pass>`.",
                )
            claims = claims_of(app, token)
            if claims.access != "write":
                raise Refused(
                    403,
                    'That pass is for reading: ask get_item_pass with access "write".',
                )
            if claims.ref != ref:
                raise Refused(403, f"The pass is for item {claims.ref!r}, not {ref!r}.")
            body = await request.body()
            try:
                packed = without_top_folder(
                    await asyncio.to_thread(unzip, body, max_bytes)
                )
                if all(file.path != INDEX for file in packed):
                    raise AppError(
                        422, "INVALID_PACKAGE", "The zip has no index.html at its top."
                    )
                size = sum(len(file.data) for file in packed)
                async with tenant_session(session_factory, app.tenant_id) as session:
                    # Before the item is read: two uploads for one item take
                    # one version number each.
                    await files.lock(session)
                    found = await items.get(session, claims.item)
                    if found is None or found[1].id != app.id or found[0].ref != ref:
                        raise Refused(404, "This app keeps no such item.")
                    version = found[0].revision + 1
                    await files.put_version(
                        session,
                        item_owner(claims.item),
                        version,
                        [
                            NewFile(
                                path=file.path,
                                content_type=content_type_of(file.path),
                                data=file.data,
                            )
                            for file in packed
                        ],
                    )
                    summary = {"version": version, "files": len(packed), "bytes": size}
                    routed = await room_items.change_in(
                        session,
                        app,
                        item_id=claims.item,
                        revision=version,
                        summary=summary,
                        title=None,
                    )
                    assert routed is not None, "the item's revision was read locked"
                    await session.commit()
                routed.committed()
            except AppError as error:
                raise Refused(error.status, error.message) from error
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        return JSONResponse(
            status_code=201,
            content=summary,
            headers={**headers(request), "Cache-Control": "no-store"},
        )

    async def view(app_id: str, token: str, path: str, request: Request) -> Response:
        try:
            app = await kept_app(request, app_id)
            claims = claims_of(app, token)
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        async with tenant_session(session_factory, app.tenant_id) as session:
            latest = await files.latest_version(session, item_owner(claims.item))
        if latest is None:
            return Response(
                content=(
                    "<!doctype html><meta charset=utf-8><title>Nothing yet</title>"
                    "<p>Nothing is published yet.</p>"
                ),
                media_type="text/html; charset=utf-8",
                headers={**headers(request), "Cache-Control": "no-store"},
            )
        try:
            version = version_asked(request, latest)
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        view_token = sign_view_token(
            app.secret,
            ViewClaims(
                item=claims.item,
                version=version,
                exp=int(time.time()) + VIEW_TOKEN_SECONDS,
            ),
        )
        base = request.url.path[: request.url.path.index("/view/")]
        return Response(
            status_code=303,
            headers={
                **headers(request),
                "Cache-Control": "no-store",
                "Location": f"{base}/v/{view_token}/{path}",
            },
        )

    @router.get(prefix + "/view/{token}", include_in_schema=False)
    async def view_item(app_id: str, token: str, request: Request) -> Response:
        return await view(app_id, token, "", request)

    @router.get(prefix + "/view/{token}/{path:path}", include_in_schema=False)
    async def view_item_path(
        app_id: str, token: str, path: str, request: Request
    ) -> Response:
        return await view(app_id, token, path, request)

    @router.get(prefix + "/v/{token}", include_in_schema=False)
    async def version_root(app_id: str, token: str, request: Request) -> Response:
        return Response(
            status_code=308,
            headers={**headers(request), "Location": f"{request.url.path}/"},
        )

    @router.get(prefix + "/v/{token}/{path:path}", include_in_schema=False)
    async def version_file(
        app_id: str, token: str, path: str, request: Request
    ) -> Response:
        try:
            app = await kept_app(request, app_id)
            claims = view_claims_of(app, token)
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        if path == "" or path.endswith("/"):
            path += INDEX
        async with tenant_session(session_factory, app.tenant_id) as session:
            meta = await files.get_meta(
                session, item_owner(claims.item), claims.version, path
            )
            if meta is None:
                return refusal(request, 404, f"This version has no file {path!r}.")
            etag = f'"{meta.sha256}"'
            asked = request.headers.get("if-none-match", "")
            if any(
                c.strip().removeprefix("W/") == etag for c in asked.split(",")
            ):
                return Response(
                    status_code=304,
                    headers={
                        **headers(request),
                        "ETag": etag,
                        "Access-Control-Allow-Origin": "*",
                    },
                )
            data = await files.blob(session, meta.sha256)
        if data is None:
            return refusal(request, 404, f"This version has no file {path!r}.")
        return Response(
            content=data,
            media_type=meta.content_type,
            headers={
                **headers(request),
                "ETag": etag,
                "Access-Control-Allow-Origin": "*",
            },
        )

    @router.get(prefix + "/export/{token}", include_in_schema=False)
    async def export(app_id: str, token: str, request: Request) -> Response:
        try:
            app = await kept_app(request, app_id)
            claims = claims_of(app, token)
        except Refused as refused:
            return refusal(request, refused.status, refused.message)
        owner = item_owner(claims.item)
        async with tenant_session(session_factory, app.tenant_id) as session:
            latest = await files.latest_version(session, owner)
            if latest is None:
                return refusal(request, 404, "Nothing is published yet.")
            try:
                version = version_asked(request, latest)
            except Refused as refused:
                return refusal(request, refused.status, refused.message)
            stored = await files.all_of_version(session, owner, version)
        name = (
            _EXPORT_NAME.sub("-", request.query_params.get("name", "")).strip("-.")
            or "item"
        )
        archive = await asyncio.to_thread(
            zipped, [PackedFile(path=file.path, data=file.data) for file in stored]
        )
        return Response(
            content=archive,
            media_type="application/zip",
            headers={
                **headers(request),
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
                "Content-Disposition": f'attachment; filename="{name}-v{version}.zip"',
            },
        )

    return router
