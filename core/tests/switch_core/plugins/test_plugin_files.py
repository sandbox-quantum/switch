"""The files Switch keeps for plug-ins: what a zip may hold, and how the
stores keep, share and delete them, against real Postgres."""

from __future__ import annotations

import io
import stat
import zipfile

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import PluginBlob, PluginFile
from switch_core.db.stores.plugin_file_store import (
    NewFile,
    PluginFileStore,
    item_owner,
    ui_owner,
)
from switch_core.plugins.files import (
    MAX_FILES,
    PATH_MAX_CHARS,
    PackedFile,
    content_type_of,
    unzip,
    without_top_folder,
)
from switch_core.plugins.manifest import PluginError
from tests.switch_core.plugins.packaging import zip_of

LIMIT = 64 * 1024


def _refusal(data: bytes, limit: int = LIMIT) -> PluginError:
    with pytest.raises(PluginError) as refused:
        unzip(data, limit)
    return refused.value


def test_a_zip_is_read_as_its_files_by_path() -> None:
    files = unzip(zip_of({"index.html": b"<p>hi", "assets/a.js": b"1"}), LIMIT)
    assert files == [
        PackedFile("index.html", b"<p>hi"),
        PackedFile("assets/a.js", b"1"),
    ]


@pytest.mark.parametrize(
    "path", ["../up.html", "a/../../up.html", "/etc/passwd", "a\\b.html", "a//b", "./a"]
)
def test_a_path_that_leaves_the_zip_is_refused(path: str) -> None:
    refusal = _refusal(zip_of({path: b"x"}))
    assert (refusal.status, refusal.code) == (422, "INVALID_PACKAGE")
    assert repr(path) in refusal.message


def test_a_symbolic_link_is_refused() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        link = zipfile.ZipInfo("link.html")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "/etc/passwd")
    assert "symbolic link" in _refusal(out.getvalue()).message


def test_each_limit_is_refused_by_name_and_nothing_is_cut_short() -> None:
    long_path = "a" * (PATH_MAX_CHARS + 1)
    assert f"at most {PATH_MAX_CHARS}" in _refusal(zip_of({long_path: b"x"})).message
    many = {f"f{i}.txt": b"" for i in range(MAX_FILES + 1)}
    assert f"more than {MAX_FILES:,} files" in _refusal(zip_of(many), 10**7).message
    # Small zipped, large unpacked.
    bomb = zip_of({"big.txt": b"0" * (LIMIT + 1)})
    assert len(bomb) < LIMIT
    refusal = _refusal(bomb)
    assert (refusal.status, refusal.code) == (413, "PACKAGE_TOO_LARGE")
    assert f"{LIMIT:,} bytes" in refusal.message
    assert _refusal(b"0" * (LIMIT + 1)).status == 413


def test_what_is_no_zip_or_an_empty_one_is_refused() -> None:
    assert "not a zip" in _refusal(b"<html>").message
    assert "no files" in _refusal(zip_of({})).message
    assert (
        "no files" in _refusal(zip_of({"__MACOSX/x": b"1", ".DS_Store": b"1"})).message
    )


def test_a_folder_zipped_whole_loses_its_one_top_folder() -> None:
    whole = [PackedFile("site/index.html", b"1"), PackedFile("site/a/b.js", b"2")]
    assert without_top_folder(whole) == [
        PackedFile("index.html", b"1"),
        PackedFile("a/b.js", b"2"),
    ]
    flat = [PackedFile("index.html", b"1"), PackedFile("a/b.js", b"2")]
    assert without_top_folder(flat) == flat
    two = [PackedFile("a/index.html", b"1"), PackedFile("b/index.html", b"2")]
    assert without_top_folder(two) == two


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("index.html", "text/html; charset=utf-8"),
        ("assets/app-1a2b.js", "text/javascript; charset=utf-8"),
        ("assets/app.css", "text/css; charset=utf-8"),
        ("data.json", "application/json; charset=utf-8"),
        ("logo.svg", "image/svg+xml; charset=utf-8"),
        ("logo.png", "image/png"),
        ("font.woff2", "font/woff2"),
        ("app.wasm", "application/wasm"),
        ("LICENSE", "application/octet-stream"),
    ],
)
def test_a_file_is_served_as_the_type_its_name_says(
    path: str, content_type: str
) -> None:
    assert content_type_of(path) == content_type


def _new(path: str, data: bytes) -> NewFile:
    return NewFile(path=path, content_type=content_type_of(path), data=data)


async def _counts(session: AsyncSession) -> tuple[int, int]:
    files = await session.scalar(select(func.count()).select_from(PluginFile))
    blobs = await session.scalar(select(func.count()).select_from(PluginBlob))
    return files or 0, blobs or 0


async def test_files_are_kept_by_owner_and_version_and_their_bytes_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = PluginFileStore()
    async with session_factory() as session:
        await store.put_version(
            session,
            ui_owner("studio"),
            1,
            [_new("index.html", b"<p>one"), _new("assets/a.js", b"same")],
        )
        await store.put_version(
            session,
            ui_owner("studio"),
            2,
            [_new("index.html", b"<p>two"), _new("assets/a.js", b"same")],
        )
        await session.commit()
    async with session_factory() as session:
        assert await _counts(session) == (4, 3)
        assert await store.latest_version(session, ui_owner("studio")) == 2
        assert await store.latest_version(session, ui_owner("other")) is None
        one = await store.get(session, ui_owner("studio"), 1, "index.html")
        two = await store.get(session, ui_owner("studio"), 2, "index.html")
        assert one is not None and two is not None
        assert (one.data, one.size, one.content_type) == (
            b"<p>one",
            6,
            "text/html; charset=utf-8",
        )
        assert two.data == b"<p>two"
        assert await store.get(session, ui_owner("studio"), 3, "index.html") is None
        assert await store.get(session, ui_owner("studio"), 1, "nope.html") is None
        assert [
            file.path
            for file in await store.all_of_version(session, ui_owner("studio"), 2)
        ] == ["assets/a.js", "index.html"]


async def test_deleting_a_version_deletes_only_the_bytes_nothing_else_holds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = PluginFileStore()
    async with session_factory() as session:
        await store.put_version(
            session,
            ui_owner("studio"),
            1,
            [_new("index.html", b"one"), _new("a.js", b"same")],
        )
        await store.put_version(
            session,
            ui_owner("studio"),
            2,
            [_new("index.html", b"two"), _new("a.js", b"same")],
        )
        await store.delete_version(session, ui_owner("studio"), 1)
        await session.commit()
    async with session_factory() as session:
        assert await _counts(session) == (2, 2)
        kept = await store.get(session, ui_owner("studio"), 2, "a.js")
        assert kept is not None and kept.data == b"same"
        await store.delete_owner(session, ui_owner("studio"))
        await session.commit()
    async with session_factory() as session:
        assert await _counts(session) == (0, 0)


async def test_a_sweep_deletes_the_files_of_items_that_are_gone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = PluginFileStore()
    async with session_factory() as session:
        await store.put_version(
            session, item_owner("no-such-item"), 1, [_new("index.html", b"orphan")]
        )
        await store.put_version(
            session, ui_owner("studio"), 1, [_new("index.html", b"kept")]
        )
        await store.sweep(session)
        await session.commit()
    async with session_factory() as session:
        assert await _counts(session) == (1, 1)
        assert await store.latest_version(session, ui_owner("studio")) == 1
