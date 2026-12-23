"""The files of an item of kind `files`, in the store Switch keeps for a
plug-in with none of its own.

A type whose manifest entry says `"kind": "files"` holds no page: its items
hold files, put, replaced and removed one at a time, each at a path within
the item and with free labels the plug-in gives meaning to (which file is the
preview of which, say). Switch reads none of them. The routes are beside the
kept store's (`kept_store.py`), under `/plugins/v1/kept/<plugin id>`, and
take the same passes:

- `GET  /files.py`: the script an agent works with an item's files with
  (`files_cli.py`, beside this module), open.
- `GET  /items/{ref}/files`: `Authorization: Bearer <pass>`. Answers
  `{"revision", "files": [{"path", "size", "contentType", "labels",
  "updatedAt"}]}`.
- `POST /items/{ref}/uploads`: a write pass and `{"path", "size",
  "contentType"?, "labels"?}`. Answers 201 `{"upload", "method", "url",
  "headers", "expiresAt"}`: send the file's bytes to `url` with `method` and
  `headers`, then complete the upload. `url` may be relative to this store.
- `PUT  /uploads/{upload}`: where `url` points when this server has no
  object store: the bytes, exactly `size` of them.
- `POST /items/{ref}/uploads/{upload}/complete`: a write pass. The file is
  in the item from here on, in place of the one at its path if any, and the
  item's room is told in the same transaction. Answers the file.
- `DELETE /items/{ref}/files/{path}`: a write pass.
- `GET  /file/{pass}/{path}`: the file, or a redirect to it. `?download=1`
  asks for it as a download whatever its type.

Where the bytes are goes by the server (`object_storage.py`). With an object
store, `url` is a link signed for that one object, straight to the bucket,
and so is the redirect `GET /file` answers: the bytes never pass through
Switch, a file may be as large as `PLUGIN_FILE_MAX_BYTES`, and a video seeks.
Without one, the bytes pass through Switch into the database and a file is
at most what one upload through Switch may be.

A file a person or an agent uploaded is never served as a page. Only types a
browser shows without running anything (images bar SVG, video, audio, PDF,
plain text) are served to be shown; every other is a download.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from switch_core.db.models import PluginItemFile, PluginUpload, RoomItem
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.plugin_file_store import PluginFileStore
from switch_core.db.stores.plugin_item_file_store import PluginItemFileStore
from switch_core.db.stores.plugin_store import RoomItemStore
from switch_core.plugins.apps_address import KEPT_PREFIX
from switch_core.plugins.files import PATH_MAX_CHARS, content_type_of
from switch_core.plugins.kept_store import (
    Refused,
    bearer_claims_of,
    kept_plugin_of,
    pass_claims_of,
    store_headers,
    store_refusal,
)
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.object_storage import (
    ObjectStore,
    ObjectStoreError,
    new_object_key,
)
from switch_core.plugins.passes import PassClaims

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.plugins.items import KnownPlugin, RoomItems

logger = logging.getLogger(__name__)

FILES_SCRIPT = Path(__file__).resolve().parent / "files_cli.py"
UPLOAD_SECONDS = 3600
DOWNLOAD_SECONDS = 3600
LABELS_MAX = 20
LABEL_VALUE_MAX_CHARS = 200
OPEN_UPLOADS_MAX = 100
DELETION_BATCH = 1000
_LABEL_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,39}$")
_CONTENT_TYPE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}"
    r"(; ?charset=[A-Za-z0-9_-]{1,20})?$"
)
_SHOWN_TYPES = frozenset({"application/pdf", "text/plain"})
_SHOWN_FAMILIES = ("image/", "video/", "audio/")


@dataclass(frozen=True)
class FileLimits:
    # The largest file whose bytes pass through Switch.
    through_switch_max_bytes: int
    # The largest file sent straight to the object store.
    object_max_bytes: int
    # How many files one item holds.
    item_max_files: int


def _invalid(message: str) -> Refused:
    return Refused(422, message)


def check_file_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid("A file has a `path` within its item.")
    if (
        "\\" in value
        or value.startswith("/")
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(part in ("..", ".", "") for part in value.split("/"))
    ):
        raise _invalid(
            f"{value!r} is not a path within an item: relative, with / between "
            "its parts, no .., . or empty part, no backslash and no control "
            "character."
        )
    if len(value) > PATH_MAX_CHARS:
        raise _invalid(
            f"A path is at most {PATH_MAX_CHARS} characters; this one is {len(value)}."
        )
    return value


def check_labels(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > LABELS_MAX:
        raise _invalid(f"`labels` is an object of at most {LABELS_MAX} labels.")
    for key, label in value.items():
        if not isinstance(key, str) or not _LABEL_KEY.fullmatch(key):
            raise _invalid(
                f"Label {key!r} is not a name: a letter, then up to 39 letters, "
                "digits, '_', '.' or '-'."
            )
        if not isinstance(label, str) or len(label) > LABEL_VALUE_MAX_CHARS:
            raise _invalid(
                f"Label {key!r} is a string of at most {LABEL_VALUE_MAX_CHARS} "
                "characters."
            )
    return dict(value)


def check_content_type(value: Any, path: str) -> str:
    if value is None:
        return content_type_of(path)
    if not isinstance(value, str) or not _CONTENT_TYPE.fullmatch(value):
        raise _invalid(
            "`contentType` is a media type such as video/mp4; leave it out to "
            "have it told from the file's name."
        )
    return value


def shown_in_browser(content_type: str) -> bool:
    """Whether a file of `content_type` is served to be shown rather than
    downloaded: only types that run nothing."""
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "image/svg+xml":
        return False
    return media in _SHOWN_TYPES or media.startswith(_SHOWN_FAMILIES)


def served_type(content_type: str) -> str:
    """The type a file is served as: its own where a browser shows it, and
    plain bytes otherwise."""
    return (
        content_type if shown_in_browser(content_type) else "application/octet-stream"
    )


def disposition_of(path: str, content_type: str, *, download: bool) -> str:
    name = path.rsplit("/", 1)[-1]
    plain = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "file"
    how = "inline" if not download and shown_in_browser(content_type) else "attachment"
    return f"{how}; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


def file_json(file: PluginItemFile) -> dict[str, Any]:
    return {
        "path": file.path,
        "size": file.size,
        "contentType": file.content_type,
        "labels": file.labels,
        "updatedAt": file.updated_at.isoformat(),
    }


class ItemFiles:
    """The files of items of kind `files`, and the objects that go with
    them."""

    def __init__(
        self,
        *,
        room_items: RoomItems,
        session_factory: async_sessionmaker[AsyncSession],
        object_store: ObjectStore | None,
        limits: FileLimits,
    ) -> None:
        self._room_items = room_items
        self._session_factory = session_factory
        self.object_store = object_store
        self.limits = limits
        self._files = PluginItemFileStore()
        self._blobs = PluginFileStore()
        self._items = RoomItemStore()

    @property
    def file_max_bytes(self) -> int:
        if self.object_store is None:
            return self.limits.through_switch_max_bytes
        return self.limits.object_max_bytes

    async def _item(
        self, session: AsyncSession, plugin: KnownPlugin, claims: PassClaims
    ) -> RoomItem:
        found = await self._items.get(session, claims.item)
        if found is None or found[1].id != plugin.id or found[0].ref != claims.ref:
            raise Refused(404, "This plug-in keeps no such item.")
        return found[0]

    async def listing(self, plugin: KnownPlugin, claims: PassClaims) -> dict[str, Any]:
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            item = await self._item(session, plugin, claims)
            files = await self._files.files_of(session, item.id)
        return {"revision": item.revision, "files": [file_json(f) for f in files]}

    async def start_upload(
        self, plugin: KnownPlugin, claims: PassClaims, body: Any
    ) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise _invalid("Send a JSON object: `path`, `size`, and what else you say.")
        path = check_file_path(body.get("path"))
        size = body.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise _invalid("`size` is the file's size in bytes, a whole number.")
        content_type = check_content_type(body.get("contentType"), path)
        labels = check_labels(body.get("labels"))
        if size > self.file_max_bytes:
            where = (
                "this server keeps files in its database, where"
                if self.object_store is None
                else "here"
            )
            raise Refused(
                413,
                f"{path!r} is {size:,} bytes; {where} a file is at most "
                f"{self.file_max_bytes:,}.",
            )
        now = datetime.now(UTC)
        upload_id = secrets.token_urlsafe(32)
        expires_at = now + timedelta(seconds=UPLOAD_SECONDS)
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            await self._blobs.lock(session)
            item = await self._item(session, plugin, claims)
            await self._check_room_for(session, item.id, path)
            if await self._files.open_uploads(session, item.id, now) >= (
                OPEN_UPLOADS_MAX
            ):
                raise Refused(
                    429,
                    f"This item has {OPEN_UPLOADS_MAX} uploads under way; "
                    "complete them, or wait for them to lapse.",
                )
            if self.object_store is None:
                key = None
                url = f"{KEPT_PREFIX}{plugin.id}/uploads/{upload_id}"
                headers = {"Content-Type": content_type}
            else:
                key = new_object_key(
                    self.object_store.prefix, plugin.tenant_id, item.id
                )
                signed = await self.object_store.sign_upload(
                    key, size=size, content_type=content_type, seconds=UPLOAD_SECONDS
                )
                url, headers = signed.url, signed.headers
            await self._files.create_upload(
                session,
                PluginUpload(
                    tenant_id=plugin.tenant_id,
                    id=upload_id,
                    item_id=item.id,
                    path=path,
                    size=size,
                    content_type=content_type,
                    labels=labels,
                    object_key=key,
                    sha256=None,
                    expires_at=expires_at,
                ),
            )
            await session.commit()
        return {
            "upload": upload_id,
            "method": "PUT",
            "url": url,
            "headers": headers,
            "expiresAt": expires_at.isoformat(),
        }

    async def _check_room_for(
        self, session: AsyncSession, item_id: str, path: str
    ) -> None:
        count, _ = await self._files.totals(session, item_id)
        if (
            count >= self.limits.item_max_files
            and await self._files.get(session, item_id, path) is None
        ):
            raise Refused(
                422,
                f"This item holds {count:,} files, the most one item holds; "
                "remove some first.",
            )

    async def _open_upload(self, session: AsyncSession, upload_id: str) -> PluginUpload:
        upload = await self._files.get_upload(session, upload_id)
        if upload is None:
            raise Refused(404, "There is no such upload; it may be completed already.")
        if upload.expires_at <= datetime.now(UTC):
            raise Refused(410, "This upload has lapsed; start another.")
        return upload

    async def take_bytes(
        self, plugin: KnownPlugin, upload_id: str, data: bytes
    ) -> None:
        """Store the bytes of an upload sent to Switch itself."""
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            await self._blobs.lock(session)
            upload = await self._open_upload(session, upload_id)
            if upload.object_key is not None:
                raise Refused(409, "This upload's bytes go to the link it was given.")
            if len(data) != upload.size:
                raise _invalid(
                    f"The upload was started for {upload.size:,} bytes and "
                    f"{len(data):,} were sent."
                )
            upload.sha256 = await self._blobs.put_blob(session, data)
            await session.commit()

    async def complete_upload(
        self, plugin: KnownPlugin, claims: PassClaims, upload_id: str
    ) -> dict[str, Any]:
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            await self._item(session, plugin, claims)
            upload = await self._open_upload(session, upload_id)
            key, expected = upload.object_key, upload.size
        if key is not None:
            await self._check_object(plugin, upload_id, key, expected)
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            await self._blobs.lock(session)
            item = await self._item(session, plugin, claims)
            upload = await self._open_upload(session, upload_id)
            if upload.item_id != item.id:
                raise Refused(404, "There is no such upload for this item.")
            if upload.object_key is None and upload.sha256 is None:
                raise Refused(
                    409, "The file's bytes have not been sent to the upload's url yet."
                )
            await self._check_room_for(session, item.id, upload.path)
            file = await self._files.put(
                session,
                item_id=item.id,
                path=upload.path,
                size=upload.size,
                content_type=upload.content_type,
                labels=upload.labels,
                sha256=upload.sha256,
                object_key=upload.object_key,
            )
            answer = file_json(file)
            await self._files.delete_upload(session, upload.id)
            routed = await self._changed(session, plugin, item)
            await session.commit()
        routed.committed()
        await self.delete_queued_objects(plugin.tenant_id)
        return answer

    async def _check_object(
        self, plugin: KnownPlugin, upload_id: str, key: str, expected: int
    ) -> None:
        if self.object_store is None:
            raise Refused(
                503,
                "This upload was started when this server had an object store, "
                "and it has none now; whoever runs it sets PLUGIN_S3_BUCKET.",
            )
        size = await self.object_store.size_of(key)
        if size is None:
            raise Refused(
                409, "The file's bytes have not been sent to the upload's url yet."
            )
        if size != expected:
            async with tenant_session(
                self._session_factory, plugin.tenant_id
            ) as session:
                await self._files.delete_upload(session, upload_id)
                await self._files.queue_deletion(session, key)
                await session.commit()
            await self.delete_queued_objects(plugin.tenant_id)
            raise _invalid(
                f"The upload was started for {expected:,} bytes and {size:,} "
                "were sent; start another."
            )

    async def remove(self, plugin: KnownPlugin, claims: PassClaims, path: str) -> None:
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            await self._blobs.lock(session)
            item = await self._item(session, plugin, claims)
            if not await self._files.delete(session, item.id, path):
                raise Refused(404, f"This item has no file {path!r}.")
            routed = await self._changed(session, plugin, item)
            await self._blobs.sweep(session)
            await session.commit()
        routed.committed()
        await self.delete_queued_objects(plugin.tenant_id)

    async def _changed(
        self, session: AsyncSession, plugin: KnownPlugin, item: RoomItem
    ) -> Any:
        """Give the item its next revision, with what it now holds as its
        summary, and tell its room. The caller holds the file lock, so the
        revision read is the latest."""
        count, size = await self._files.totals(session, item.id)
        try:
            routed = await self._room_items.change_in(
                session,
                plugin,
                item_id=item.id,
                revision=item.revision + 1,
                summary={"files": count, "bytes": size},
                title=None,
            )
        except PluginError as error:
            raise Refused(error.status, error.message) from error
        assert routed is not None, "the item's revision was read locked"
        return routed

    async def download(
        self, plugin: KnownPlugin, claims: PassClaims, path: str, *, download: bool
    ) -> tuple[PluginItemFile, str | None, bytes | None]:
        """The file at `path` with where to get it: a signed link, or its
        bytes."""
        async with tenant_session(self._session_factory, plugin.tenant_id) as session:
            item = await self._item(session, plugin, claims)
            file = await self._files.get(session, item.id, path)
            if file is None:
                raise Refused(404, f"This item has no file {path!r}.")
            data = (
                await self._blobs.blob(session, file.sha256)
                if file.sha256 is not None
                else None
            )
        if file.object_key is None:
            assert data is not None, "plugin_item_files.sha256 is a foreign key"
            return file, None, data
        if self.object_store is None:
            raise Refused(
                503,
                "This file is in an object store this server no longer has; "
                "whoever runs it sets PLUGIN_S3_BUCKET.",
            )
        url = await self.object_store.sign_download(
            file.object_key,
            content_type=served_type(file.content_type),
            disposition=disposition_of(path, file.content_type, download=download),
            seconds=DOWNLOAD_SECONDS,
        )
        return file, url, None

    async def delete_queued_objects(self, tenant_id: str) -> None:
        """Delete, in the object store, the workspace's objects nothing
        points at any more. What cannot be deleted now stays queued for the
        next call."""
        try:
            async with tenant_session(self._session_factory, tenant_id) as session:
                keys = await self._files.queued_deletions(session, DELETION_BATCH)
                if not keys:
                    return
                if self.object_store is None:
                    logger.warning(
                        "Workspace %s has %d objects to delete and this server "
                        "has no object store (PLUGIN_S3_BUCKET); they stay queued",
                        tenant_id,
                        len(keys),
                    )
                    return
                failed = set(await self.object_store.delete_many(keys))
                await self._files.forget_deletions(
                    session, [key for key in keys if key not in failed]
                )
                await session.commit()
            if failed:
                logger.warning(
                    "%d objects of workspace %s could not be deleted; they stay queued",
                    len(failed),
                    tenant_id,
                )
        except ObjectStoreError as error:
            logger.warning(
                "Deleting queued objects of workspace %s failed; they stay queued: %s",
                tenant_id,
                error,
            )


def create_item_files_router(
    item_files: ItemFiles, room_items: RoomItems, *, apps_url: str | None
) -> APIRouter:
    """The routes of items of kind `files`, beside the kept stores'."""
    router = APIRouter()
    prefix = KEPT_PREFIX + "{plugin_id}"

    def answer(request: Request, status: int, content: Any) -> JSONResponse:
        return JSONResponse(
            status_code=status,
            content=content,
            headers={**store_headers(request, apps_url), "Cache-Control": "no-store"},
        )

    def refusal(request: Request, refused: Refused) -> JSONResponse:
        return store_refusal(request, apps_url, refused.status, refused.message)

    def files_claims(plugin: KnownPlugin, claims: PassClaims) -> PassClaims:
        item_type = plugin.item_type(claims.type)
        if item_type is None or not item_type.holds_files:
            raise Refused(
                409,
                f"A {claims.type} item holds a page, not files: publish it "
                "with publish.py.",
            )
        return claims

    def writing(claims: PassClaims) -> PassClaims:
        if claims.access != "write":
            raise Refused(
                403, 'That pass is for reading: ask get_item_pass with access "write".'
            )
        return claims

    async def bearer(
        request: Request, plugin_id: str, ref: str
    ) -> tuple[KnownPlugin, PassClaims]:
        plugin = await kept_plugin_of(room_items, apps_url, request, plugin_id)
        return plugin, files_claims(plugin, bearer_claims_of(plugin, request, ref))

    @router.get(prefix + "/files.py", include_in_schema=False)
    async def files_script(plugin_id: str, request: Request) -> Response:
        try:
            await kept_plugin_of(room_items, apps_url, request, plugin_id)
        except Refused as refused:
            return refusal(request, refused)
        return Response(
            content=FILES_SCRIPT.read_bytes(),
            media_type="text/x-python; charset=utf-8",
            headers={**store_headers(request, apps_url), "Cache-Control": "no-store"},
        )

    @router.get(prefix + "/items/{ref}/files", include_in_schema=False)
    async def list_files(plugin_id: str, ref: str, request: Request) -> Response:
        try:
            plugin, claims = await bearer(request, plugin_id, ref)
            return answer(request, 200, await item_files.listing(plugin, claims))
        except Refused as refused:
            return refusal(request, refused)

    @router.post(prefix + "/items/{ref}/uploads", include_in_schema=False)
    async def start_upload(plugin_id: str, ref: str, request: Request) -> Response:
        try:
            plugin, claims = await bearer(request, plugin_id, ref)
            writing(claims)
            try:
                body = json.loads(await request.body())
            except ValueError as error:
                raise _invalid("The request's body is not JSON.") from error
            return answer(
                request, 201, await item_files.start_upload(plugin, claims, body)
            )
        except Refused as refused:
            return refusal(request, refused)
        except ObjectStoreError as error:
            return refusal(request, Refused(503, str(error)))

    @router.put(prefix + "/uploads/{upload_id}", include_in_schema=False)
    async def send_bytes(plugin_id: str, upload_id: str, request: Request) -> Response:
        try:
            plugin = await kept_plugin_of(room_items, apps_url, request, plugin_id)
            await item_files.take_bytes(plugin, upload_id, await request.body())
        except Refused as refused:
            return refusal(request, refused)
        return Response(
            status_code=204,
            headers={**store_headers(request, apps_url), "Cache-Control": "no-store"},
        )

    @router.post(
        prefix + "/items/{ref}/uploads/{upload_id}/complete", include_in_schema=False
    )
    async def complete_upload(
        plugin_id: str, ref: str, upload_id: str, request: Request
    ) -> Response:
        try:
            plugin, claims = await bearer(request, plugin_id, ref)
            writing(claims)
            return answer(
                request,
                200,
                await item_files.complete_upload(plugin, claims, upload_id),
            )
        except Refused as refused:
            return refusal(request, refused)
        except ObjectStoreError as error:
            return refusal(request, Refused(503, str(error)))

    @router.delete(prefix + "/items/{ref}/files/{path:path}", include_in_schema=False)
    async def delete_file(
        plugin_id: str, ref: str, path: str, request: Request
    ) -> Response:
        try:
            plugin, claims = await bearer(request, plugin_id, ref)
            writing(claims)
            await item_files.remove(plugin, claims, path)
        except Refused as refused:
            return refusal(request, refused)
        return Response(
            status_code=204,
            headers={**store_headers(request, apps_url), "Cache-Control": "no-store"},
        )

    @router.get(prefix + "/file/{token}/{path:path}", include_in_schema=False)
    async def get_file(
        plugin_id: str, token: str, path: str, request: Request
    ) -> Response:
        download = request.query_params.get("download") == "1"
        try:
            plugin = await kept_plugin_of(room_items, apps_url, request, plugin_id)
            claims = files_claims(plugin, pass_claims_of(plugin, token))
            file, url, data = await item_files.download(
                plugin, claims, path, download=download
            )
        except Refused as refused:
            return refusal(request, refused)
        except ObjectStoreError as error:
            return refusal(request, Refused(503, str(error)))
        headers = {**store_headers(request, apps_url), "Cache-Control": "no-store"}
        if url is not None:
            return Response(status_code=303, headers={**headers, "Location": url})
        return Response(
            content=data,
            media_type=served_type(file.content_type),
            headers={
                **headers,
                "Content-Disposition": disposition_of(
                    path, file.content_type, download=download
                ),
            },
        )

    return router
