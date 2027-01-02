"""The files Switch keeps for apps, as they arrive: a zip, read under
limits that are each refused by name and never cut short.

Two things arrive this way: a version of a hosted app's package
(`packages.py`) and a version of an item of a kept store (`kept_store.py`).
The rules are one set: no symlinks, no absolute path, no `..`, no backslash,
no path twice, at most `MAX_FILES` files, a path of at most `PATH_MAX_CHARS`
characters, and at most the caller's byte limit once unpacked.
"""

from __future__ import annotations

import io
import mimetypes
import stat
import zipfile
from dataclasses import dataclass

from switch_core.apps.manifest import AppError

MAX_FILES = 2000
PATH_MAX_CHARS = 300
MAX_PATH_DEPTH = 12
MAX_SINGLE_UI_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_CONTENT_TYPE = "application/octet-stream"
# What a desktop's "compress" adds beside the folder it was asked to zip.
_DESKTOP_FOLDERS = frozenset({"__MACOSX"})
_DESKTOP_FILES = frozenset({".DS_Store", "Thumbs.db"})
_TEXT_TYPES = frozenset(
    {"application/javascript", "application/json", "image/svg+xml", "application/xml"}
)
_CONTENT_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".htm": "text/html",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".webmanifest": "application/manifest+json",
}


@dataclass(frozen=True)
class PackedFile:
    path: str
    data: bytes


def refused(message: str) -> AppError:
    return AppError(422, "INVALID_PACKAGE", message)


def too_large(limit: int) -> AppError:
    return AppError(
        413,
        "PACKAGE_TOO_LARGE",
        f"The upload is over the limit of {limit:,} bytes, zipped or unpacked.",
    )


def content_type_of(path: str) -> str:
    """The type a file at `path` is served as, by its name alone; text types
    say utf-8."""
    name = path.rsplit("/", 1)[-1].lower()
    dot = name.rfind(".")
    known = _CONTENT_TYPES.get(name[dot:]) if dot >= 0 else None
    guessed = known or mimetypes.guess_type(name)[0] or DEFAULT_CONTENT_TYPE
    if guessed.startswith("text/") or guessed in _TEXT_TYPES:
        return f"{guessed}; charset=utf-8"
    return guessed


def _check_path(name: str) -> str:
    if (
        "\\" in name
        or name.startswith("/")
        or "\x00" in name
        or any(segment in ("..", ".", "") for segment in name.split("/"))
    ):
        raise refused(
            f"The zip holds {name!r}: a path inside it is relative, with / "
            "between its parts and no .., . or empty part and no backslash."
        )
    if len(name) > PATH_MAX_CHARS:
        raise refused(
            f"The zip holds a path of {len(name)} characters; a path is at most "
            f"{PATH_MAX_CHARS}: {name[:80]!r}…"
        )
    if len(name.split("/")) > MAX_PATH_DEPTH:
        raise refused(
            f"The zip holds a path deeper than {MAX_PATH_DEPTH} folders: "
            f"{name[:80]!r}…"
        )
    return name


def unzip(
    data: bytes, max_bytes: int, *, max_file_bytes: int | None = None
) -> list[PackedFile]:
    """The files of the zip `data`, by path, when it keeps every rule above
    and unpacks to at most `max_bytes`."""
    if len(data) > max_bytes:
        raise too_large(max_bytes)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise refused("The upload is not a zip file.") from error
    files: list[PackedFile] = []
    seen: set[str] = set()
    total = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = info.filename.split("/")
            if parts[0] in _DESKTOP_FOLDERS or parts[-1] in _DESKTOP_FILES:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise refused(
                    f"The zip holds a symbolic link, {info.filename!r}; it may "
                    "hold files only."
                )
            path = _check_path(info.filename)
            if path in seen:
                raise refused(f"The zip holds {path!r} twice.")
            seen.add(path)
            if len(seen) > MAX_FILES:
                raise refused(f"The zip holds more than {MAX_FILES:,} files.")
            if max_file_bytes is not None and info.file_size > max_file_bytes:
                raise too_large(max_file_bytes)
            total += info.file_size
            if total > max_bytes:
                raise too_large(max_bytes)
            try:
                with archive.open(info) as handle:
                    content = handle.read(info.file_size + 1)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
                raise refused(f"The zip's {path!r} cannot be read: {error}") from error
            if len(content) != info.file_size:
                raise refused(f"The zip's {path!r} is not the size it says.")
            files.append(PackedFile(path=path, data=content))
    if not files:
        raise refused("The zip holds no files.")
    return files


def without_top_folder(files: list[PackedFile]) -> list[PackedFile]:
    """`files` with their one shared top folder taken off, when every file is
    under the same one: a folder zipped whole rather than its contents."""
    tops = {file.path.split("/", 1)[0] for file in files}
    if len(tops) != 1 or any("/" not in file.path for file in files):
        return files
    return [
        PackedFile(path=file.path.split("/", 1)[1], data=file.data) for file in files
    ]


def zipped(files: list[PackedFile]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            archive.writestr(file.path, file.data)
    return out.getvalue()
