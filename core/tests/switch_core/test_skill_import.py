"""Tests for skill file allowlist, cross-OS path hardening, and archive/GitHub import."""

from __future__ import annotations

import io
import stat
import tarfile
import zipfile

import httpx
import pytest

from switch_core.skill_import import (
    MAX_IMPORT_ARCHIVE_MEMBERS,
    MAX_IMPORT_DECOMPRESSED_BYTES,
    SkillImportError,
    extract_folder_upload,
    import_from_github,
    import_from_zip,
    parse_github_url,
)
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    validate_skill_files,
)


def _make_zip(entries: list[tuple[str, bytes | str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _make_tar_gz(entries: list[tuple[str, bytes | str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries:
            raw = data.encode("utf-8") if isinstance(data, str) else data
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


SKILL_MD = "---\nname: release-checklist\ndescription: Steps for a release.\n---\n\n# Release checklist\n\nCheck CI.\n"


def test_allowlist_and_cross_os_path_hardening() -> None:
    ok = validate_skill_files(
        {
            "references/steps.md": "# Steps",
            "LICENSE": "MIT",
            "README": "Readme",
            "data/sample.json": "{}",
            "schema/api.graphql": "type Query { ok: Boolean }",
        }
    )
    assert ok is not None
    assert "LICENSE" in ok

    for bad_path in [
        "page.html",
        "icon.svg",
        "style.css",
        ".env.example",
        ".github/ci.yml",
        "scripts/run.py",
        "CON.txt",
        "aux.md",
        "bad?.md",
        "trailing.md ",
        "dir /a.md",
        "dir/end.",
        "skill.md",
    ]:
        with pytest.raises(ValueError):
            validate_skill_files({bad_path: "x"})

    # Case-insensitive duplicate refusal
    with pytest.raises(ValueError, match="capitals"):
        validate_skill_files({"Guide.md": "a", "guide.md": "b"})

    # File/folder prefix collision refusal
    with pytest.raises(ValueError, match="already a folder"):
        validate_skill_files({"README": "a", "README/sub.md": "b"})


@pytest.mark.asyncio
async def test_zip_import_skips_disallowed_hidden_and_os_invalid() -> None:
    raw = _make_zip(
        [
            ("my-skill/SKILL.md", SKILL_MD),
            ("my-skill/references/guide.md", "# Guide"),
            ("my-skill/LICENSE", "MIT"),
            ("my-skill/scripts/run.py", "print(1)"),
            ("my-skill/page.html", "<html></html>"),
            ("my-skill/.github/workflows/ci.yml", "name: ci"),
            ("my-skill/CON.txt", "reserved"),
            ("my-skill/binary.txt", b"\xff\xfe\x00"),
        ]
    )
    bundle = await import_from_zip(raw, fallback_name="my-skill")
    assert bundle.slug == "release-checklist"
    assert bundle.title == "Release checklist"
    assert set(bundle.files.keys()) == {"references/guide.md", "LICENSE"}
    skipped_map = {s.path: s.reason for s in bundle.skipped_files}
    assert skipped_map["scripts/run.py"] == "not a text file type skills allow"
    assert skipped_map["page.html"] == "not a text file type skills allow"
    assert skipped_map[".github/"] == "hidden folder"
    assert skipped_map["CON.txt"] == "name not allowed on every computer"
    assert skipped_map["binary.txt"] == "not plain text"


@pytest.mark.asyncio
async def test_zip_import_refuses_collisions_and_unsafe_archives() -> None:
    # Case-insensitive collision
    raw_collision = _make_zip(
        [("SKILL.md", SKILL_MD), ("Guide.md", "a"), ("guide.md", "b")]
    )
    with pytest.raises(SkillImportError) as exc:
        await import_from_zip(raw_collision)
    assert exc.value.error_code == "path_collision"

    # Path traversal
    raw_traversal = _make_zip([("SKILL.md", SKILL_MD), ("../escape.md", "x")])
    with pytest.raises(SkillImportError):
        await import_from_zip(raw_traversal)

    # Symlink in zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", SKILL_MD)
        zi = zipfile.ZipInfo("link.md")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(SkillImportError) as exc_sym:
        await import_from_zip(buf.getvalue())
    assert exc_sym.value.error_code == "symlink_not_allowed"

    # Too many members
    many = [("SKILL.md", SKILL_MD)] + [
        (f"f{i}.txt", "x") for i in range(MAX_IMPORT_ARCHIVE_MEMBERS + 1)
    ]
    with pytest.raises(SkillImportError) as exc_many:
        await import_from_zip(_make_zip(many))
    assert exc_many.value.error_code == "archive_too_large"


@pytest.mark.asyncio
async def test_zip_import_aborts_on_decompressed_bomb() -> None:
    # Highly compressible >50 MB payload (small compressed zip, exceeds decompressed cap).
    bomb = b"A" * (MAX_IMPORT_DECOMPRESSED_BYTES + 1024)
    raw = _make_zip([("SKILL.md", SKILL_MD), ("big.txt", bomb)])
    with pytest.raises(SkillImportError) as exc:
        await import_from_zip(raw)
    assert exc.value.error_code == "archive_too_large"


def test_parse_github_url_validation() -> None:
    assert parse_github_url("https://github.com/acme/playbooks").kind == "root"
    assert (
        parse_github_url(
            "https://www.github.com/acme/playbooks?tab=readme-ov-file#readme"
        ).kind
        == "root"
    )
    assert (
        parse_github_url(
            "https://github.com/acme/playbooks/tree/main/skills/a#top"
        ).kind
        == "tree"
    )
    assert (
        parse_github_url(
            "https://github.com/acme/playbooks/blob/main/skills/a/SKILL.md?plain=1"
        ).kind
        == "blob"
    )

    for bad in [
        "http://github.com/acme/repo",
        "https://user:pass@github.com/acme/repo",
        "https://github.com:443/acme/repo",
        "https://gitlab.com/acme/repo",
        "https://github.com/acme/repo/tree/main/../etc",
        "https://github.com/acme/repo/tree/main%2Ffoo",
        "https://github.com/acme/repo/blob/main/README.md",
    ]:
        with pytest.raises(SkillImportError):
            parse_github_url(bad)


@pytest.mark.asyncio
async def test_github_import_resolves_slash_ref_and_canonical_url() -> None:
    tar_bytes = _make_tar_gz(
        [
            ("playbooks-abc/skills/release/SKILL.md", SKILL_MD),
            ("playbooks-abc/skills/release/notes.md", "# Notes"),
            ("playbooks-abc/skills/release/scripts/x.sh", "echo hi"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            # Ref is `release/v2`, so `release` alone returns 404, `release/v2` returns 200.
            if request.url.path.endswith("/tar.gz/release"):
                return httpx.Response(404)
            if request.url.path.endswith("/tar.gz/release/v2"):
                return httpx.Response(200)
            return httpx.Response(404)
        if request.method == "GET" and request.url.path.endswith("/tar.gz/release/v2"):
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await import_from_github(
            "https://github.com/acme/playbooks/tree/release/v2/skills/release",
            client_override=client,
        )
    assert bundle.slug == "release-checklist"
    assert bundle.source_url == (
        "https://github.com/acme/playbooks/tree/release/v2/skills/release"
    )
    assert bundle.source_kind == "github"
    assert list(bundle.files.keys()) == ["notes.md"]
    assert len(bundle.skipped_files) == 1
    assert bundle.skipped_files[0].path == "scripts/x.sh"


@pytest.mark.asyncio
async def test_github_import_multi_skill_candidates_and_connect_error() -> None:
    tar_bytes = _make_tar_gz(
        [
            ("repo-1/skills/alpha/SKILL.md", SKILL_MD),
            ("repo-1/skills/beta/SKILL.md", SKILL_MD),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/tar.gz/HEAD"):
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SkillImportError) as exc:
            await import_from_github(
                "https://github.com/acme/repo", client_override=client
            )
    assert exc.value.error_code == "multiple_skills_found"
    assert exc.value.candidate_paths == ["skills/alpha", "skills/beta"]

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network unreachable")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(failing_handler)
    ) as client:
        with pytest.raises(SkillImportError) as exc_net:
            await import_from_github(
                "https://github.com/acme/repo", client_override=client
            )
    assert exc_net.value.status_code == 502
    assert "upload a zip or folder instead" in exc_net.value.message.lower()


def test_folder_upload_and_bundle_hash() -> None:
    bundle = extract_folder_upload(
        [
            ("my-folder/SKILL.md", SKILL_MD.encode()),
            ("my-folder/refs/a.md", b"# A"),
        ],
        fallback_name="my-folder",
    )
    assert bundle.source_kind == "folder"
    h1 = compute_skill_bundle_sha256(bundle.content, bundle.files)
    h2 = compute_skill_bundle_sha256(bundle.content, {"refs/a.md": "# A\n"})
    assert h1 != h2


@pytest.mark.asyncio
async def test_macos_finder_zip_bom_and_bad_input_errors() -> None:
    # Mac Finder zip with __MACOSX/, top-level .DS_Store, inner .DS_Store, and UTF-8 BOM.
    bom_skill = "\ufeff" + SKILL_MD
    mac_zip = _make_zip(
        [
            ("__MACOSX/my-skill/._SKILL.md", b"\x00\x05\x16"),
            (".DS_Store", b"bud1"),
            ("my-skill/SKILL.md", bom_skill),
            ("my-skill/.DS_Store", b"bud1"),
            ("my-skill/notes.md", "# Notes"),
        ]
    )
    bundle = await import_from_zip(mac_zip, fallback_name="mac")
    assert bundle.slug == "release-checklist"
    assert list(bundle.files.keys()) == ["notes.md"]
    assert not bundle.content.startswith("\ufeff")
    assert {s.path: s.reason for s in bundle.skipped_files} == {
        ".DS_Store": "hidden file"
    }

    # Lone candidate inside nested wrapper folder is picked automatically for zips.
    nested_zip = _make_zip(
        [
            ("outer/README.md", "# Repo"),
            ("outer/skills/only-one/SKILL.md", SKILL_MD),
            ("outer/skills/only-one/ref.md", "# Ref"),
        ]
    )
    nested_bundle = await import_from_zip(nested_zip)
    assert nested_bundle.slug == "release-checklist"
    assert list(nested_bundle.files.keys()) == ["ref.md"]

    # Over-1024-char description becomes SkillImportError, never 500.
    long_desc = f"---\nname: ok-slug\ndescription: {'x' * 1100}\n---\n# Hi\n"
    with pytest.raises(SkillImportError) as exc_desc:
        await import_from_zip(_make_zip([("SKILL.md", long_desc)]))
    assert exc_desc.value.status_code == 400


@pytest.mark.asyncio
async def test_github_subpath_ignores_large_sibling_files() -> None:
    # Sibling folder has >50 MB uncompressed, but target subpath is tiny -> succeeds!
    huge_sibling = b"Z" * (MAX_IMPORT_DECOMPRESSED_BYTES + 4096)
    tar_bytes = _make_tar_gz(
        [
            ("repo-sha/other-huge/data.txt", huge_sibling),
            ("repo-sha/skills/tiny/SKILL.md", SKILL_MD),
            ("repo-sha/skills/tiny/ref.md", "# Tiny"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD" and request.url.path.endswith("/tar.gz/main"):
            return httpx.Response(200)
        if request.method == "GET" and request.url.path.endswith("/tar.gz/main"):
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await import_from_github(
            "https://www.github.com/acme/repo/tree/main/skills/tiny?tab=readme#top",
            client_override=client,
        )
    assert bundle.slug == "release-checklist"
    assert list(bundle.files.keys()) == ["ref.md"]
    assert bundle.source_url == "https://github.com/acme/repo/tree/main/skills/tiny"
