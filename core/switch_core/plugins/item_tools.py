"""Direct file operations for room items Switch keeps, used by the agent
tools (`list_item_files`, `read_item_file`, `write_item_files`,
`delete_item_file`).

The HTTP endpoints (`kept_store.py`, `item_files.py`) stay the path for large
uploads, built web apps, and binary files (images, video, PDFs), as well as
every outside-store plug-in. These operations sit beside them for small UTF-8
text files (JSON state, configs, notes, small web pages) so an agent can read
and update them straight over Switch without a pass, a shell, or direct HTTP
access.

Both kept-store item kinds are supported behind one surface:
- `page` items: versioned file sets in `PluginFileStore` (`index.html` at the
  top). Writing overlays onto the latest version (or replaces it whole when
  `replace=True`) and publishes the next version atomically.
- `files` items: per-path files in `PluginItemFileStore`, backed by
  `plugin_blobs` or the server's `ObjectStore`. Writing puts or replaces the
  named paths (and deletes any removed paths) in one revision bump.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from switch_core.db.models import Plugin, RoomItem
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.plugin_file_store import (
    NewFile,
    PluginFileStore,
    item_owner,
)
from switch_core.db.stores.plugin_item_file_store import PluginItemFileStore
from switch_core.db.stores.plugin_store import RoomItemStore
from switch_core.plugins.files import MAX_FILES, content_type_of
from switch_core.plugins.item_files import (
    ItemFiles,
    check_content_type,
    check_file_path,
    check_labels,
)
from switch_core.plugins.items import KnownPlugin, RoomItems, item_type_of
from switch_core.plugins.kept_store import INDEX, Refused
from switch_core.plugins.manifest import (
    FILES_KIND,
    PAGE_KIND,
    ItemType,
    PluginError,
)
from switch_core.plugins.object_storage import ObjectStoreError, new_object_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Size caps for text files read or written directly through an agent tool.
# Larger payloads and binary files go through `get_item_pass` and the HTTP
# store endpoints (`publish.py` / `files.py`).
ITEM_TOOL_MAX_FILE_BYTES = 256 * 1024
ITEM_TOOL_MAX_TOTAL_BYTES = 1024 * 1024


def _kept_target(
    room_items: RoomItems, item: RoomItem, plugin: Plugin, *, access: str
) -> tuple[KnownPlugin, ItemType]:
    item_type = item_type_of(plugin, item.type)
    if item_type is None:
        raise PluginError(
            409,
            "NO_SUCH_ITEM_TYPE",
            f"Plug-in {plugin.slug!r} no longer keeps items of type {item.type!r}.",
        )
    if access not in item_type.accesses:
        raise PluginError(
            422,
            "NO_SUCH_ACCESS",
            f"A {item.type} item does not allow {access!r} access.",
        )
    if not plugin.kept:
        raise PluginError(
            409,
            "OUTSIDE_STORE",
            f"Plug-in {plugin.slug!r} keeps its items in an outside store, not "
            "in Switch: use get_item_pass and follow the item type's instructions.",
        )
    known = room_items.known(plugin)
    if known is None:
        raise PluginError(
            409,
            "NO_SUCH_ITEM_TYPE",
            f"Plug-in {plugin.slug!r} has no store configured.",
        )
    return known, item_type


def _checked_path(value: Any) -> str:
    try:
        return check_file_path(value)
    except Refused as refused:
        raise PluginError(refused.status, "INVALID_PATH", refused.message) from refused


def _checked_labels(value: Any) -> dict[str, str]:
    try:
        return check_labels(value)
    except Refused as refused:
        raise PluginError(
            refused.status, "INVALID_LABELS", refused.message
        ) from refused


def _checked_content_type(value: Any, path: str) -> str:
    try:
        return check_content_type(value, path)
    except Refused as refused:
        raise PluginError(
            refused.status, "INVALID_CONTENT_TYPE", refused.message
        ) from refused


def _checked_version(version: int | None, latest: int) -> int:
    if version is None:
        return latest
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or not 1 <= version <= latest
    ):
        raise PluginError(
            404,
            "NO_SUCH_VERSION",
            f"This item has no version {version!r}; its latest is {latest}.",
        )
    return version


def _decode_text(path: str, data: bytes) -> str:
    if len(data) > ITEM_TOOL_MAX_FILE_BYTES:
        raise PluginError(
            413,
            "FILE_TOO_LARGE",
            f"{path!r} is {len(data):,} bytes; read_item_file reads text files "
            f"up to {ITEM_TOOL_MAX_FILE_BYTES:,} bytes. Use get_item_pass and "
            "the HTTP store endpoint for larger files.",
        )
    if b"\x00" in data:
        raise PluginError(
            422,
            "BINARY_FILE",
            f"{path!r} is a binary file, not UTF-8 text. Use get_item_pass and "
            "the HTTP store endpoint to download binary files.",
        )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PluginError(
            422,
            "BINARY_FILE",
            f"{path!r} is not valid UTF-8 text. Use get_item_pass and the HTTP "
            "store endpoint to download binary files.",
        ) from error


async def _current_item(
    session: AsyncSession, items: RoomItemStore, plugin_id: str, item_id: str
) -> RoomItem:
    found = await items.get(session, item_id)
    if found is None or found[1].id != plugin_id:
        raise PluginError(404, "NO_SUCH_ITEM", "This plug-in keeps no such item.")
    return found[0]


async def list_kept_item_files(
    *,
    room_items: RoomItems,
    item_files: ItemFiles,
    item: RoomItem,
    plugin: Plugin,
    version: int | None,
) -> dict[str, Any]:
    """List files in a Switch-kept room item (either `page` or `files` kind)."""
    known, item_type = _kept_target(room_items, item, plugin, access="read")
    items_store = RoomItemStore()
    if item_type.holds_files:
        if version is not None:
            raise PluginError(
                422,
                "NO_VERSIONS",
                "An item of kind 'files' keeps no version history; omit `version`.",
            )
        file_store = PluginItemFileStore()
        async with tenant_session(
            room_items.session_factory, known.tenant_id
        ) as session:
            current = await _current_item(session, items_store, known.id, item.id)
            listed = await file_store.files_of(session, current.id)
        return {
            "item_id": current.id,
            "kind": FILES_KIND,
            "revision": current.revision,
            "files": [
                {
                    "path": file.path,
                    "size": file.size,
                    "content_type": file.content_type,
                    "labels": file.labels,
                    "updated_at": file.updated_at.isoformat(),
                }
                for file in listed
            ],
        }

    del item_files
    blobs = PluginFileStore()
    owner = item_owner(item.id)
    async with tenant_session(room_items.session_factory, known.tenant_id) as session:
        current = await _current_item(session, items_store, known.id, item.id)
        latest = await blobs.latest_version(session, owner)
        if latest is None:
            if version is not None:
                raise PluginError(404, "NO_SUCH_VERSION", "Nothing is published yet.")
            return {
                "item_id": current.id,
                "kind": PAGE_KIND,
                "revision": current.revision,
                "version": 0,
                "files": [],
            }
        chosen = _checked_version(version, latest)
        page_files = await blobs.list_version(session, owner, chosen)
    return {
        "item_id": current.id,
        "kind": PAGE_KIND,
        "revision": current.revision,
        "version": chosen,
        "files": [
            {
                "path": file.path,
                "size": file.size,
                "content_type": file.content_type,
            }
            for file in page_files
        ],
    }


async def read_kept_item_file(
    *,
    room_items: RoomItems,
    item_files: ItemFiles,
    item: RoomItem,
    plugin: Plugin,
    path: str,
    version: int | None,
) -> dict[str, Any]:
    """Read one UTF-8 text file from a Switch-kept room item."""
    known, item_type = _kept_target(room_items, item, plugin, access="read")
    clean_path = _checked_path(path)
    items_store = RoomItemStore()
    blobs = PluginFileStore()

    if item_type.holds_files:
        if version is not None:
            raise PluginError(
                422,
                "NO_VERSIONS",
                "An item of kind 'files' keeps no version history; omit `version`.",
            )
        file_store = PluginItemFileStore()
        async with tenant_session(
            room_items.session_factory, known.tenant_id
        ) as session:
            current = await _current_item(session, items_store, known.id, item.id)
            file = await file_store.get(session, current.id, clean_path)
            if file is None:
                raise PluginError(
                    404, "NO_SUCH_FILE", f"This item has no file {clean_path!r}."
                )
            if file.size > ITEM_TOOL_MAX_FILE_BYTES:
                raise PluginError(
                    413,
                    "FILE_TOO_LARGE",
                    f"{clean_path!r} is {file.size:,} bytes; read_item_file reads "
                    f"text files up to {ITEM_TOOL_MAX_FILE_BYTES:,} bytes. Use "
                    "get_item_pass and the HTTP store endpoint for larger files.",
                )
            data = (
                await blobs.blob(session, file.sha256)
                if file.sha256 is not None
                else None
            )
            revision = current.revision
            content_type = file.content_type
            labels = dict(file.labels)
            updated_at = file.updated_at.isoformat()
            object_key = file.object_key
        if object_key is not None:
            if item_files.object_store is None:
                raise PluginError(
                    503,
                    "NO_OBJECT_STORE",
                    "This file is in an object store this server no longer has; "
                    "whoever runs it sets PLUGIN_S3_BUCKET.",
                )
            try:
                data = await item_files.object_store.get_bytes(object_key)
            except ObjectStoreError as error:
                raise PluginError(503, "OBJECT_STORE_ERROR", str(error)) from error
            if data is None:
                raise PluginError(
                    404, "NO_SUCH_FILE", f"This item has no file {clean_path!r}."
                )
        assert data is not None, "plugin_item_files.sha256 is a foreign key"
        text = _decode_text(clean_path, data)
        return {
            "item_id": item.id,
            "kind": FILES_KIND,
            "path": clean_path,
            "content": text,
            "size": len(data),
            "content_type": content_type,
            "labels": labels,
            "revision": revision,
            "updated_at": updated_at,
        }

    owner = item_owner(item.id)
    async with tenant_session(room_items.session_factory, known.tenant_id) as session:
        current = await _current_item(session, items_store, known.id, item.id)
        latest = await blobs.latest_version(session, owner)
        if latest is None:
            raise PluginError(404, "NO_SUCH_FILE", "Nothing is published yet.")
        chosen = _checked_version(version, latest)
        meta = await blobs.get_meta(session, owner, chosen, clean_path)
        if meta is None:
            raise PluginError(
                404, "NO_SUCH_FILE", f"Version {chosen} has no file {clean_path!r}."
            )
        if meta.size > ITEM_TOOL_MAX_FILE_BYTES:
            raise PluginError(
                413,
                "FILE_TOO_LARGE",
                f"{clean_path!r} is {meta.size:,} bytes; read_item_file reads "
                f"text files up to {ITEM_TOOL_MAX_FILE_BYTES:,} bytes. Use "
                "get_item_pass and the HTTP store endpoint for larger files.",
            )
        data = await blobs.blob(session, meta.sha256)
        revision = current.revision
    assert data is not None, "plugin_files.sha256 is a foreign key"
    text = _decode_text(clean_path, data)
    return {
        "item_id": item.id,
        "kind": PAGE_KIND,
        "path": clean_path,
        "content": text,
        "size": len(data),
        "content_type": meta.content_type,
        "revision": revision,
        "version": chosen,
    }


async def write_kept_item_files(
    *,
    room_items: RoomItems,
    item_files: ItemFiles,
    item: RoomItem,
    plugin: Plugin,
    files: dict[str, str],
    replace: bool,
    delete: list[str] | None,
    labels: dict[str, dict[str, str]] | None,
    content_types: dict[str, str] | None,
) -> dict[str, Any]:
    """Write or update UTF-8 text files in a Switch-kept room item atomically."""
    known, item_type = _kept_target(room_items, item, plugin, access="write")
    if not isinstance(files, dict):
        raise PluginError(
            422, "INVALID_INPUT", "`files` must be an object mapping path to text."
        )
    if not isinstance(replace, bool):
        raise PluginError(422, "INVALID_INPUT", "`replace` must be a boolean.")
    delete_paths: list[str] = []
    if delete is not None:
        if not isinstance(delete, list):
            raise PluginError(
                422, "INVALID_INPUT", "`delete` must be a list of file paths."
            )
        seen_delete: set[str] = set()
        for raw_path in delete:
            clean = _checked_path(raw_path)
            if clean in seen_delete:
                raise PluginError(
                    422, "INVALID_INPUT", f"`delete` lists {clean!r} more than once."
                )
            seen_delete.add(clean)
            delete_paths.append(clean)
    if replace and delete_paths:
        raise PluginError(
            422,
            "INVALID_INPUT",
            "Cannot combine `replace=True` with `delete`; `replace=True` "
            "already removes every file not in `files`.",
        )
    if not files and not delete_paths and not replace:
        raise PluginError(
            422,
            "NOTHING_TO_WRITE",
            "Provide at least one file in `files` or path in `delete`.",
        )

    encoded: dict[str, bytes] = {}
    total_written = 0
    file_cap = (
        min(ITEM_TOOL_MAX_FILE_BYTES, item_files.file_max_bytes)
        if item_type.holds_files
        else min(ITEM_TOOL_MAX_FILE_BYTES, item_files.limits.through_switch_max_bytes)
    )
    for raw_path, content in files.items():
        clean = _checked_path(raw_path)
        if not isinstance(content, str):
            raise PluginError(
                422,
                "INVALID_INPUT",
                f"Content for {clean!r} must be a UTF-8 text string.",
            )
        data = content.encode("utf-8")
        if len(data) > file_cap:
            raise PluginError(
                413,
                "FILE_TOO_LARGE",
                f"{clean!r} is {len(data):,} bytes; write_item_files takes files "
                f"up to {file_cap:,} bytes. Use get_item_pass and the HTTP store "
                "endpoint for larger files.",
            )
        total_written += len(data)
        if total_written > ITEM_TOOL_MAX_TOTAL_BYTES:
            raise PluginError(
                413,
                "PAYLOAD_TOO_LARGE",
                f"Writing {total_written:,} bytes exceeds the "
                f"{ITEM_TOOL_MAX_TOTAL_BYTES:,}-byte limit for write_item_files. "
                "Use get_item_pass and the HTTP store endpoint for larger uploads.",
            )
        encoded[clean] = data

    overlap = set(encoded) & set(delete_paths)
    if overlap:
        raise PluginError(
            422,
            "INVALID_INPUT",
            f"Paths cannot be in both `files` and `delete`: "
            f"{', '.join(sorted(overlap))}.",
        )

    checked_labels: dict[str, dict[str, str]] = {}
    if labels is not None:
        if not item_type.holds_files:
            raise PluginError(
                422,
                "LABELS_NOT_SUPPORTED",
                "Labels are only supported on items of kind 'files', not page items.",
            )
        if not isinstance(labels, dict):
            raise PluginError(
                422, "INVALID_LABELS", "`labels` must map file paths to label objects."
            )
        for raw_path, file_labels in labels.items():
            clean = _checked_path(raw_path)
            if clean not in encoded:
                raise PluginError(
                    422,
                    "INVALID_LABELS",
                    f"`labels` names {clean!r}, which is not in `files`.",
                )
            checked_labels[clean] = _checked_labels(file_labels)

    checked_types: dict[str, str] = {}
    if content_types is not None:
        if not item_type.holds_files:
            raise PluginError(
                422,
                "CONTENT_TYPES_NOT_SUPPORTED",
                "Custom content types are only supported on items of kind 'files'; "
                "a page item infers types from file names.",
            )
        if not isinstance(content_types, dict):
            raise PluginError(
                422,
                "INVALID_CONTENT_TYPE",
                "`content_types` must map file paths to media type strings.",
            )
        for raw_path, media_type in content_types.items():
            clean = _checked_path(raw_path)
            if clean not in encoded:
                raise PluginError(
                    422,
                    "INVALID_CONTENT_TYPE",
                    f"`content_types` names {clean!r}, which is not in `files`.",
                )
            checked_types[clean] = _checked_content_type(media_type, clean)

    if item_type.holds_files:
        return await _write_files_item(
            room_items=room_items,
            item_files=item_files,
            known=known,
            item=item,
            encoded=encoded,
            replace=replace,
            delete_paths=delete_paths,
            checked_labels=checked_labels,
            checked_types=checked_types,
        )

    return await _write_page_item(
        room_items=room_items,
        known=known,
        item=item,
        encoded=encoded,
        replace=replace,
        delete_paths=delete_paths,
        max_bytes=item_files.limits.through_switch_max_bytes,
    )


async def _write_files_item(
    *,
    room_items: RoomItems,
    item_files: ItemFiles,
    known: KnownPlugin,
    item: RoomItem,
    encoded: dict[str, bytes],
    replace: bool,
    delete_paths: list[str],
    checked_labels: dict[str, dict[str, str]],
    checked_types: dict[str, str],
) -> dict[str, Any]:
    items_store = RoomItemStore()
    file_store = PluginItemFileStore()
    blobs = PluginFileStore()
    resolved_types = {
        path: checked_types.get(path) or content_type_of(path) for path in encoded
    }

    uploaded_keys: dict[str, str] = {}
    if item_files.object_store is not None and encoded:
        try:
            for path, data in encoded.items():
                key = new_object_key(
                    item_files.object_store.prefix, known.tenant_id, item.id
                )
                await item_files.object_store.put_bytes(
                    key, data, content_type=resolved_types[path]
                )
                uploaded_keys[path] = key
        except ObjectStoreError as error:
            if uploaded_keys:
                await _cleanup_uploaded_objects(
                    item_files, list(uploaded_keys.values())
                )
            raise PluginError(503, "OBJECT_STORE_ERROR", str(error)) from error

    removed_paths: list[str] = []
    try:
        async with tenant_session(
            room_items.session_factory, known.tenant_id
        ) as session:
            await blobs.lock(session)
            current = await _current_item(session, items_store, known.id, item.id)
            existing = await file_store.files_of(session, current.id)
            existing_paths = {file.path for file in existing}

            if replace:
                for file in existing:
                    if file.path not in encoded:
                        await file_store.delete(session, current.id, file.path)
                        removed_paths.append(file.path)
                resulting_count = len(encoded)
            else:
                for path in delete_paths:
                    if path not in existing_paths:
                        raise PluginError(
                            404, "NO_SUCH_FILE", f"This item has no file {path!r}."
                        )
                resulting_paths = (existing_paths - set(delete_paths)) | set(encoded)
                resulting_count = len(resulting_paths)
                for path in delete_paths:
                    await file_store.delete(session, current.id, path)
                    removed_paths.append(path)

            if resulting_count > item_files.limits.item_max_files:
                raise PluginError(
                    422,
                    "TOO_MANY_FILES",
                    f"This item would hold {resulting_count:,} files; the most "
                    f"one item holds is {item_files.limits.item_max_files:,}.",
                )

            for path, data in encoded.items():
                object_key = uploaded_keys.get(path)
                sha256 = (
                    await blobs.put_blob(session, data) if object_key is None else None
                )
                await file_store.put(
                    session,
                    item_id=current.id,
                    path=path,
                    size=len(data),
                    content_type=resolved_types[path],
                    labels=checked_labels.get(path, {}),
                    sha256=sha256,
                    object_key=object_key,
                )

            count, total_bytes = await file_store.totals(session, current.id)
            next_revision = current.revision + 1
            routed = await room_items.change_in(
                session,
                known,
                item_id=current.id,
                revision=next_revision,
                summary={"files": count, "bytes": total_bytes},
                title=None,
            )
            assert routed is not None, "the item's revision was read locked"
            await blobs.sweep(session)
            await session.commit()
    except Exception:
        if uploaded_keys:
            await _cleanup_uploaded_objects(item_files, list(uploaded_keys.values()))
        raise

    routed.committed()
    await item_files.delete_queued_objects(known.tenant_id)
    return {
        "item_id": item.id,
        "kind": FILES_KIND,
        "revision": next_revision,
        "files": count,
        "bytes": total_bytes,
        "written": sorted(encoded),
        "deleted": sorted(removed_paths),
    }


async def _cleanup_uploaded_objects(item_files: ItemFiles, keys: list[str]) -> None:
    if item_files.object_store is None or not keys:
        return
    try:
        failed = await item_files.object_store.delete_many(keys)
    except ObjectStoreError as error:
        logger.warning("Could not clean up aborted item tool uploads: %s", error)
        return
    if failed:
        logger.warning("Could not clean up %d aborted item tool uploads", len(failed))


async def _write_page_item(
    *,
    room_items: RoomItems,
    known: KnownPlugin,
    item: RoomItem,
    encoded: dict[str, bytes],
    replace: bool,
    delete_paths: list[str],
    max_bytes: int,
) -> dict[str, Any]:
    items_store = RoomItemStore()
    blobs = PluginFileStore()
    owner = item_owner(item.id)

    async with tenant_session(room_items.session_factory, known.tenant_id) as session:
        await blobs.lock(session)
        current = await _current_item(session, items_store, known.id, item.id)
        next_files: dict[str, bytes] = {}
        removed_paths: list[str] = []
        if not replace:
            latest = await blobs.latest_version(session, owner)
            if latest is not None:
                for stored in await blobs.all_of_version(session, owner, latest):
                    next_files[stored.path] = stored.data
            for path in delete_paths:
                if path not in next_files:
                    raise PluginError(
                        404, "NO_SUCH_FILE", f"This item has no file {path!r}."
                    )
                del next_files[path]
                removed_paths.append(path)
        else:
            latest = await blobs.latest_version(session, owner)
            if latest is not None:
                existing_meta = await blobs.list_version(session, owner, latest)
                removed_paths = [
                    file.path for file in existing_meta if file.path not in encoded
                ]

        for path, data in encoded.items():
            next_files[path] = data

        if INDEX not in next_files:
            raise PluginError(
                422,
                "INVALID_PACKAGE",
                f"A page item must have {INDEX} at its top.",
            )
        if len(next_files) > MAX_FILES:
            raise PluginError(
                422,
                "INVALID_PACKAGE",
                f"A page version holds at most {MAX_FILES:,} files; this one "
                f"would hold {len(next_files):,}.",
            )
        total_bytes = sum(len(data) for data in next_files.values())
        if total_bytes > max_bytes:
            raise PluginError(
                413,
                "PACKAGE_TOO_LARGE",
                f"The page version would be {total_bytes:,} bytes, over the "
                f"limit of {max_bytes:,} bytes.",
            )

        version = current.revision + 1
        await blobs.put_version(
            session,
            owner,
            version,
            [
                NewFile(
                    path=path,
                    content_type=content_type_of(path),
                    data=data,
                )
                for path, data in sorted(next_files.items())
            ],
        )
        summary = {"version": version, "files": len(next_files), "bytes": total_bytes}
        routed = await room_items.change_in(
            session,
            known,
            item_id=current.id,
            revision=version,
            summary=summary,
            title=None,
        )
        assert routed is not None, "the item's revision was read locked"
        await session.commit()

    routed.committed()
    return {
        "item_id": item.id,
        "kind": PAGE_KIND,
        "revision": version,
        "version": version,
        "files": len(next_files),
        "bytes": total_bytes,
        "written": sorted(encoded),
        "deleted": sorted(removed_paths),
    }


async def delete_kept_item_file(
    *,
    room_items: RoomItems,
    item_files: ItemFiles,
    item: RoomItem,
    plugin: Plugin,
    path: str,
) -> dict[str, Any]:
    """Delete one file from a Switch-kept room item."""
    _, item_type = _kept_target(room_items, item, plugin, access="write")
    clean_path = _checked_path(path)
    if not item_type.holds_files and clean_path == INDEX:
        raise PluginError(
            422,
            "INVALID_PACKAGE",
            f"Cannot delete {INDEX}: a page item must keep {INDEX} at its top.",
        )
    result = await write_kept_item_files(
        room_items=room_items,
        item_files=item_files,
        item=item,
        plugin=plugin,
        files={},
        replace=False,
        delete=[clean_path],
        labels=None,
        content_types=None,
    )
    out: dict[str, Any] = {
        "item_id": result["item_id"],
        "kind": result["kind"],
        "deleted": clean_path,
        "revision": result["revision"],
        "files": result["files"],
        "bytes": result["bytes"],
    }
    if result["kind"] == PAGE_KIND:
        out["version"] = result["version"]
    return out
