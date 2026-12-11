"""Unit tests for skill validation allowlist, cross-OS path safety, archive DoS caps, and GitHub codeload import."""

from __future__ import annotations

import gzip
import io
import stat
import tarfile
import zipfile

import httpx
import pytest

from switch_core import skill_import
from switch_core.skill_import import (
    SkillImportError,
    extract_folder_skill,
    extract_zip_skill,
    fetch_github_skill,
    parse_github_skill_url,
)
from switch_core.skill_validation import (
    compute_skill_diff,
    is_allowed_skill_file_path,
    skill_bundle_sha256,
    validate_skill_files,
)

SAMPLE_SKILL_MD = (
    "---\n"
    "name: release-checklist\n"
    "description: Checklist for cutting a release.\n"
    "---\n\n"
    "# Release Checklist\n\n"
    "Follow the steps.\n"
)


def _make_tar_gz(
    files: dict[str, bytes], *, symlinks: dict[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for name, data in files.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            for link_name, target in (symlinks or {}).items():
                info = tarfile.TarInfo(name=link_name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
    return buf.getvalue()


def _make_zip(
    files: dict[str, bytes], *, symlinks: dict[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        for link_name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(link_name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target.encode("utf-8"))
    return buf.getvalue()


class TestAllowlistAndCrossOsPaths:
    def test_allowlist_extensions_and_extensionless_names(self) -> None:
        assert is_allowed_skill_file_path("references/guide.md")
        assert is_allowed_skill_file_path("data/schema.json")
        assert is_allowed_skill_file_path("LICENSE")
        assert is_allowed_skill_file_path("docs/README")
        assert is_allowed_skill_file_path("NOTICE")
        assert is_allowed_skill_file_path("CHANGELOG")
        assert is_allowed_skill_file_path("AUTHORS")

        for disallowed in (
            "scripts/run.py",
            "scripts/deploy.sh",
            "index.html",
            "logo.svg",
            "styles.css",
            ".env.example",
            "Makefile",
            "app.js",
        ):
            assert not is_allowed_skill_file_path(disallowed), disallowed

    def test_validate_skill_files_rejects_collisions_hidden_and_os_invalid(
        self,
    ) -> None:
        # Non-strict (legacy stored definitions / read_skill) permits existing paths.
        assert validate_skill_files({"scripts/helper.py": "print(1)"}) == {
            "scripts/helper.py": "print(1)"
        }

        # Case-insensitive duplicate
        with pytest.raises(ValueError, match="case-colliding"):
            validate_skill_files({"Guide.md": "a", "guide.md": "b"}, strict=True)

        # Unicode NFC vs NFD duplicate
        with pytest.raises(ValueError, match="case-colliding"):
            validate_skill_files(
                {"caf\u00e9.md": "a", "cafe\u0301.md": "b"}, strict=True
            )

        # File/folder prefix collision (including NFC/NFD)
        with pytest.raises(ValueError, match="collides with folder prefix"):
            validate_skill_files({"README": "a", "README/extra.md": "b"}, strict=True)
        with pytest.raises(ValueError, match="collides with folder prefix"):
            validate_skill_files(
                {"caf\u00e9.md": "a", "cafe\u0301.md/extra.md": "b"}, strict=True
            )

        # Hidden dot-folder
        with pytest.raises(ValueError, match="hidden"):
            validate_skill_files({".github/notes.md": "a"}, strict=True)

        # Windows reserved device name
        with pytest.raises(ValueError, match="OS-invalid"):
            validate_skill_files({"CON.txt": "a"}, strict=True)

        # Disallowed file type
        with pytest.raises(ValueError, match="not allowed"):
            validate_skill_files({"scripts/helper.py": "print(1)"}, strict=True)

    def test_bundle_sha256_and_diff_counts(self) -> None:
        h1 = skill_bundle_sha256("a", {"b.md": "1", "c.md": "2"})
        h2 = skill_bundle_sha256("a", {"c.md": "2", "b.md": "1"})
        assert h1 == h2
        assert h1 != skill_bundle_sha256("a-edited", {"b.md": "1", "c.md": "2"})

        diff = compute_skill_diff(
            "old-main",
            {"keep.md": "same", "edit.md": "v1", "drop.md": "gone"},
            "new-main",
            {"keep.md": "same", "edit.md": "v2", "add.md": "new"},
        )
        assert diff.changed == 2  # SKILL.md + edit.md
        assert diff.added == 1  # add.md
        assert diff.removed == 1  # drop.md


class TestArchiveImportAndCaps:
    @pytest.mark.asyncio
    async def test_zip_import_skips_disallowed_hidden_and_os_invalid_files(
        self,
    ) -> None:
        raw = _make_zip(
            {
                "my-skill/SKILL.md": SAMPLE_SKILL_MD.encode(),
                "my-skill/references/guide.md": b"# Guide\n",
                "my-skill/LICENSE": b"Apache-2.0\n",
                "my-skill/scripts/helper.py": b"print('hi')\n",
                "my-skill/.github/workflows/ci.yml": b"name: ci\n",
                "my-skill/CON.txt": b"reserved\n",
            },
            symlinks={"my-skill/evil.md": "/etc/passwd"},
        )
        draft = await extract_zip_skill(raw)
        assert draft.slug == "release-checklist"
        assert set(draft.files.keys()) == {"references/guide.md", "LICENSE"}
        skipped_paths = {s.path: s.reason for s in draft.skipped_files}
        assert set(skipped_paths.keys()) == {
            "scripts/helper.py",
            ".github/workflows/ci.yml",
            "CON.txt",
            "evil.md",
        }
        assert skipped_paths["evil.md"] == "link"
        assert "evil.md" not in draft.files

    @pytest.mark.asyncio
    async def test_zip_import_refuses_real_case_and_prefix_collisions(self) -> None:
        case_zip = _make_zip(
            {
                "SKILL.md": SAMPLE_SKILL_MD.encode(),
                "Guide.md": b"a",
                "guide.md": b"b",
            }
        )
        with pytest.raises(SkillImportError) as exc_info:
            await extract_zip_skill(case_zip)
        assert exc_info.value.code == "path_collision"

        prefix_zip = _make_zip(
            {
                "SKILL.md": SAMPLE_SKILL_MD.encode(),
                "README": b"a",
                "README/sub.md": b"b",
            }
        )
        with pytest.raises(SkillImportError) as exc_info2:
            await extract_zip_skill(prefix_zip)
        assert exc_info2.value.code == "path_collision"

    @pytest.mark.asyncio
    async def test_zip_decompressed_cap_and_member_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(skill_import, "MAX_IMPORT_DECOMPRESSED_BYTES", 4096)
        big_zip = _make_zip(
            {
                "SKILL.md": SAMPLE_SKILL_MD.encode(),
                "big.txt": b"A" * 10_000,
            }
        )
        with pytest.raises(SkillImportError) as exc_info:
            await extract_zip_skill(big_zip)
        assert exc_info.value.code == "archive_too_large"

        monkeypatch.setattr(
            skill_import, "MAX_IMPORT_DECOMPRESSED_BYTES", 50 * 1024 * 1024
        )
        monkeypatch.setattr(skill_import, "MAX_IMPORT_ARCHIVE_MEMBERS", 3)
        many_zip = _make_zip(
            {
                "SKILL.md": SAMPLE_SKILL_MD.encode(),
                "a.txt": b"1",
                "b.txt": b"2",
                "c.txt": b"3",
            }
        )
        with pytest.raises(SkillImportError) as exc_info2:
            await extract_zip_skill(many_zip)
        assert exc_info2.value.code == "too_many_archive_members"

    def test_folder_upload_enforces_size_cap(self) -> None:
        with pytest.raises(SkillImportError) as exc_info:
            extract_folder_skill(
                [("SKILL.md", b"x" * (skill_import.MAX_FOLDER_UPLOAD_BYTES + 1))]
            )
        assert exc_info.value.status_code == 413


class TestGitHubUrlAndCodeloadFetch:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://github.com/org/repo",
            "https://evil.com/org/repo",
            "https://user:pass@github.com/org/repo",
            "https://github.com:443/org/repo",
            "https://github.com/org/repo?tab=readme",
            "https://github.com/org/repo#section",
            "https://github.com/org/repo/tree/main/../etc",
            "https://github.com/org/repo/tree/main/a%2Fb",
            "https://github.com/org/repo/issues/1",
        ],
    )
    def test_parse_github_url_rejects_unsafe_inputs(self, bad_url: str) -> None:
        with pytest.raises(SkillImportError):
            parse_github_skill_url(bad_url)

    @pytest.mark.asyncio
    async def test_fetch_repo_root_uses_head_and_canonical_url(self) -> None:
        tarball = _make_tar_gz(
            {
                "repo-HEAD/SKILL.md": SAMPLE_SKILL_MD.encode(),
                "repo-HEAD/references/notes.md": b"notes\n",
                "repo-HEAD/scripts/build.py": b"print(1)\n",
            }
        )
        seen_urls: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append((request.method, str(request.url)))
            assert request.url.host == "codeload.github.com"
            if request.url.path == "/acme/skills-repo/tar.gz/HEAD":
                return httpx.Response(200, content=tarball)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            draft = await fetch_github_skill(
                "https://github.com/acme/skills-repo.git", client=client
            )

        assert seen_urls == [
            ("GET", "https://codeload.github.com/acme/skills-repo/tar.gz/HEAD")
        ]
        assert draft.source_url == "https://github.com/acme/skills-repo"
        assert draft.slug == "release-checklist"
        assert list(draft.files.keys()) == ["references/notes.md"]
        assert [s.path for s in draft.skipped_files] == ["scripts/build.py"]

    @pytest.mark.asyncio
    async def test_fetch_tree_and_blob_with_slash_in_ref(self) -> None:
        tarball = _make_tar_gz(
            {
                "repo-feature-x/skills/foo/SKILL.md": SAMPLE_SKILL_MD.encode(),
                "repo-feature-x/skills/foo/extra.md": b"extra\n",
            }
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/acme/repo/tar.gz/feature/x":
                return httpx.Response(
                    200, content=b"" if request.method == "HEAD" else tarball
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tree_draft = await fetch_github_skill(
                "https://github.com/acme/repo/tree/feature/x/skills/foo", client=client
            )
            blob_draft = await fetch_github_skill(
                "https://github.com/acme/repo/blob/feature/x/skills/foo/SKILL.md",
                client=client,
            )

        assert (
            tree_draft.source_url
            == "https://github.com/acme/repo/tree/feature/x/skills/foo"
        )
        assert list(tree_draft.files.keys()) == ["extra.md"]
        assert (
            blob_draft.source_url
            == "https://github.com/acme/repo/blob/feature/x/skills/foo/SKILL.md"
        )
        assert blob_draft.files == {}

    @pytest.mark.asyncio
    async def test_fetch_multi_skill_repo_returns_candidates(self) -> None:
        tarball = _make_tar_gz(
            {
                "repo-HEAD/skills/alpha/SKILL.md": SAMPLE_SKILL_MD.encode(),
                "repo-HEAD/skills/beta/SKILL.md": SAMPLE_SKILL_MD.encode(),
            }
        )

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=tarball)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(SkillImportError) as exc_info:
                await fetch_github_skill("https://github.com/acme/repo", client=client)

        assert exc_info.value.code == "multiple_skills_found"
        assert exc_info.value.candidate_paths == ["skills/alpha", "skills/beta"]

    @pytest.mark.asyncio
    async def test_fetch_github_unreachable_fails_fast_with_clear_message(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network unreachable", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(SkillImportError) as exc_info:
                await fetch_github_skill("https://github.com/acme/repo", client=client)

        assert exc_info.value.status_code == 502
        assert "can't reach GitHub" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_tarball_decompressed_bomb_aborts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(skill_import, "MAX_IMPORT_DECOMPRESSED_BYTES", 4096)
        tarball = _make_tar_gz({"repo-HEAD/SKILL.md": b"Z" * 16_000})

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=tarball)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(SkillImportError) as exc_info:
                await fetch_github_skill("https://github.com/acme/repo", client=client)

        assert exc_info.value.code == "archive_too_large"

    @pytest.mark.asyncio
    async def test_transport_errors_on_head_and_download_map_to_github_unreachable(
        self,
    ) -> None:
        def head_error(request: httpx.Request) -> httpx.Response:
            raise httpx.RemoteProtocolError("server disconnected", request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(head_error)
        ) as client:
            with pytest.raises(SkillImportError) as exc_info:
                await fetch_github_skill(
                    "https://github.com/acme/repo/tree/main/skill", client=client
                )
        assert exc_info.value.code == "github_unreachable"
        assert exc_info.value.status_code == 502

        def read_error(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("connection reset", request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(read_error)
        ) as client:
            with pytest.raises(SkillImportError) as exc_info:
                await fetch_github_skill("https://github.com/acme/repo", client=client)
        assert exc_info.value.code == "github_unreachable"
        assert exc_info.value.status_code == 502

    @pytest.mark.asyncio
    async def test_import_concurrency_cap_fails_fast_with_429(self) -> None:
        from switch_core.skill_import import IMPORT_CONCURRENCY_LIMIT, _import_slot

        raw_zip = _make_zip({"SKILL.md": b"---\nname: busy\n---\nBody"})
        slots = [_import_slot() for _ in range(IMPORT_CONCURRENCY_LIMIT)]
        for s in slots:
            s.__enter__()
        try:
            with pytest.raises(SkillImportError) as exc_info:
                await extract_zip_skill(raw_zip)
            assert exc_info.value.status_code == 429
            assert exc_info.value.code == "import_busy"
            assert "Too many imports" in str(exc_info.value)
        finally:
            for s in reversed(slots):
                s.__exit__(None, None, None)

    @pytest.mark.asyncio
    async def test_skipped_files_records_links_and_traversal_paths(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("my-skill/SKILL.md", b"---\nname: safe\n---\nBody")
            zf.writestr("../escape.md", b"nope")
            zf.writestr("/abs/path.md", b"nope")
            sym = zipfile.ZipInfo("my-skill/link.md")
            sym.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(sym, b"/etc/passwd")

        draft = await extract_zip_skill(buf.getvalue())
        reasons = {s.path: s.reason for s in draft.skipped_files}
        assert reasons["../escape.md"] == "invalid path"
        assert reasons["/abs/path.md"] == "invalid path"
        assert reasons["link.md"] == "link"

    @pytest.mark.asyncio
    async def test_github_folder_link_accepts_single_skill_one_level_down(self) -> None:
        tar_bytes = _make_tar_gz(
            {
                "repo-main/skills/deploy/SKILL.md": b"---\nname: deploy\n---\nDeploy",
                "repo-main/skills/deploy/notes.md": b"notes",
            }
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "HEAD":
                return httpx.Response(200)
            return httpx.Response(200, content=tar_bytes)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            draft = await fetch_github_skill(
                "https://github.com/acme/repo/tree/main/skills", client=client
            )

        assert draft.slug == "deploy"
        assert draft.files == {"notes.md": "notes"}

    def test_strict_path_length_and_segment_utf8_limits(self) -> None:
        from switch_core.skill_validation import normalize_skill_file_path

        ok_path = f"{'a' * 197}.md"
        assert normalize_skill_file_path(ok_path, strict=True) == ok_path

        with pytest.raises(ValueError, match="at most 200 characters"):
            normalize_skill_file_path(f"{'a' * 198}.md", strict=True)

        # 64 4-byte emoji = 256 UTF-8 bytes (< 200 characters)
        with pytest.raises(ValueError, match="at most 255 UTF-8 bytes"):
            normalize_skill_file_path(f"{'😀' * 64}.md", strict=True)

    @pytest.mark.asyncio
    async def test_invalid_zip_returns_fixed_message_without_exception_details(
        self,
    ) -> None:
        with pytest.raises(SkillImportError) as exc_info:
            await extract_zip_skill(b"not-a-zip-at-all")
        assert (
            str(exc_info.value) == "That file doesn't look like a valid .zip archive."
        )

    def test_github_url_refuses_percent_encoded_control_characters(self) -> None:
        with pytest.raises(SkillImportError) as exc_info:
            parse_github_skill_url("https://github.com/acme/repo/tree/main%0Ax/y")
        assert exc_info.value.status_code == 400
