"""Built pages on disk: one folder per item (`ref`), one sub-folder per version.

    <data_dir>/<ref>/item.json     the Switch item it belongs to
    <data_dir>/<ref>/v1/index.html ...
    <data_dir>/<ref>/v2/...

A version is written to a temporary folder and renamed into place, so a
reader never sees half of one.
"""

import io
import json
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

REF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
VERSION_DIR = re.compile(r"^v(\d+)$")
ENTRY = "index.html"
MAX_FILES = 2000


class UploadRefused(Exception):
    """An upload that cannot be stored; the message says why."""


@dataclass(frozen=True)
class StoredVersion:
    version: int
    files: int
    bytes: int


def require_ref(ref: str) -> str:
    if not REF_PATTERN.fullmatch(ref):
        raise UploadRefused("The item's id is not one this store can keep.")
    return ref


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)

    def _item_dir(self, ref: str) -> Path:
        return self.data_dir / require_ref(ref)

    def latest(self, ref: str) -> int | None:
        item_dir = self._item_dir(ref)
        if not item_dir.is_dir():
            return None
        versions = [
            int(match[1])
            for child in item_dir.iterdir()
            if child.is_dir() and (match := VERSION_DIR.fullmatch(child.name))
        ]
        return max(versions, default=None)

    def file(self, ref: str, version: int, path: str) -> Path | None:
        """The file `path` of a version, or None; never anything outside it."""
        root = (self._item_dir(ref) / f"v{version}").resolve()
        if not root.is_dir():
            return None
        parts = [part for part in PurePosixPath(path).parts if part not in ("", "/")]
        if any(part in (".", "..") for part in parts):
            return None
        target = root.joinpath(*parts) if parts else root
        if target.is_dir():
            target = target / ENTRY
        target = target.resolve()
        if root not in target.parents or not target.is_file():
            return None
        return target

    def store(self, *, ref: str, item: str, room: str, archive: bytes) -> StoredVersion:
        """Unpacks a zip of a built page as the item's next version."""
        item_dir = self._item_dir(ref)
        item_dir.mkdir(parents=True, exist_ok=True)
        meta = item_dir / "item.json"
        if meta.exists():
            known = json.loads(meta.read_text())
            if known.get("item") != item:
                raise UploadRefused("This store keeps that id for another item.")
        else:
            meta.write_text(json.dumps({"item": item, "room": room}))
        members = _members(archive)
        staging = Path(tempfile.mkdtemp(prefix=".upload-", dir=item_dir))
        try:
            total = 0
            with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
                for info, relative in members:
                    target = staging.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zipped.open(info) as source, target.open("wb") as out:
                        shutil.copyfileobj(source, out)
                    total += info.file_size
            version = (self.latest(ref) or 0) + 1
            staging.rename(item_dir / f"v{version}")
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return StoredVersion(version=version, files=len(members), bytes=total)


def _members(archive: bytes) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """The zip's files with safe relative paths, under one top folder stripped
    when the page sits in it; refused unless there is an index.html."""
    try:
        zipped = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise UploadRefused("The upload is not a zip file.") from exc
    with zipped:
        files: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for info in zipped.infolist():
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise UploadRefused(
                    f"{info.filename} is a link; upload plain files only."
                )
            path = PurePosixPath(info.filename.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
                raise UploadRefused(
                    f"{info.filename} points outside the page's folder."
                )
            files.append((info, path))
    if len(files) > MAX_FILES:
        raise UploadRefused(f"The page has more than {MAX_FILES} files.")
    names = {path for _, path in files}
    if PurePosixPath(ENTRY) not in names:
        tops = {path.parts[0] for path in names}
        if len(tops) == 1 and all(len(path.parts) > 1 for path in names):
            files = [(info, PurePosixPath(*path.parts[1:])) for info, path in files]
            names = {path for _, path in files}
    if PurePosixPath(ENTRY) not in names:
        raise UploadRefused("The page has no index.html at its top.")
    return files
