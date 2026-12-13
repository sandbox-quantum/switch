"""DoS-safe archive, folder, and single-host GitHub skill importer."""

from __future__ import annotations

import asyncio
import io
import posixpath
import re
import stat
import tarfile
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from switch_core.outbound import (
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
    guarded_async_client,
)
from switch_core.skill_validation import (
    MAX_SKILL_BYTES,
    MAX_SKILL_EXTRA_FILES,
    MAX_SKILL_TOTAL_BYTES,
    check_skill_file_collisions,
    classify_skill_file_path_issue,
    extract_frontmatter_description,
    extract_frontmatter_name,
    validate_skill_description,
    validate_skill_name,
)

MAX_IMPORT_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MB compressed
MAX_IMPORT_DECOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB total decompressed
MAX_IMPORT_ARCHIVE_MEMBERS = 5_000
MAX_FOLDER_UPLOAD_BYTES = 512 * 1024  # 512 KB folder multipart upload
MAX_GITHUB_REF_SEGMENTS = 5

_GITHUB_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEADING_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_IMPORT_SEMAPHORE = asyncio.Semaphore(4)

_SKIP_REASON_LABELS: dict[str, str] = {
    "disallowed_type": "not a text file type skills allow",
    "hidden_folder": "hidden folder",
    "hidden_file": "hidden file",
    "os_invalid_name": "name not allowed on every computer",
    "not_plain_text": "not plain text",
    "too_big": "too big for a skill",
    "too_many_files": "too many files",
}


class SkillImportError(Exception):
    """Structured import error suitable for returning directly from gateway routes."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_code: str = "import_error",
        candidate_paths: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.candidate_paths = candidate_paths


@dataclass(slots=True)
class SkippedFile:
    path: str
    reason: str


@dataclass(slots=True)
class ImportedSkillBundle:
    slug: str
    title: str
    description: str
    content: str
    files: dict[str, str]
    skipped_files: list[SkippedFile] = field(default_factory=list)
    source_url: str | None = None
    source_kind: str = "zip"


@dataclass(frozen=True, slots=True)
class ParsedGitHubUrl:
    owner: str
    repo: str
    kind: str  # "root" | "tree" | "blob"
    rest: tuple[str, ...] = ()


def _derive_slug(raw: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-_")
    if not cleaned:
        cleaned = "imported-skill"
    if not cleaned[0].isalnum():
        cleaned = f"s-{cleaned}"
    cleaned = cleaned[:64]
    try:
        return validate_skill_name(cleaned)
    except ValueError:
        return "imported-skill"


def _extract_title(content: str, fallback_slug: str) -> str:
    match = _HEADING_RE.search(content)
    if match:
        heading = match.group(1).strip()
        if heading:
            return heading[:120]
    return fallback_slug


def _normalize_archive_entry_path(raw_name: str) -> str:
    """Validate an archive member path, aborting on traversal or absolute paths."""
    if not raw_name or "\x00" in raw_name:
        raise SkillImportError("Archive contains an invalid file path.")
    cleaned = raw_name.replace("\\", "/")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise SkillImportError("Archive contains an absolute file path.")
    parts = [p for p in cleaned.split("/") if p != ""]
    if any(p == ".." for p in parts):
        raise SkillImportError("Archive contains a path traversal entry.")
    return "/".join(p for p in parts if p != ".")


def _is_macos_metadata(path: str) -> bool:
    parts = path.split("/")
    return parts[0] == "__MACOSX" or parts[-1].startswith("._")


def _strip_single_wrapper_dir(
    entries: list[tuple[str, bytes]],
    *,
    always_strip_root: bool = False,
) -> list[tuple[str, bytes]]:
    """Drop macOS archive metadata and strip a single common top-level directory."""
    if not entries:
        return entries
    cleaned = [(p, d) for p, d in entries if not _is_macos_metadata(p)]
    if not cleaned:
        return []
    if not always_strip_root:
        if any(path.lower() == "skill.md" for path, _ in cleaned):
            return cleaned
    # Ignore hidden top-level entries (e.g. .DS_Store) when checking for a single wrapper dir.
    non_hidden = [(p, d) for p, d in cleaned if not p.split("/", 1)[0].startswith(".")]
    first_segments = {path.split("/", 1)[0] for path, _ in non_hidden if "/" in path}
    has_root_file = any("/" not in path for path, _ in non_hidden)
    if not has_root_file and len(first_segments) == 1:
        prefix = next(iter(first_segments)) + "/"
        return [
            (path[len(prefix) :], data)
            for path, data in non_hidden
            if path.startswith(prefix) and len(path) > len(prefix)
        ]
    return cleaned


def _find_candidate_skill_paths(entries: list[tuple[str, bytes]]) -> list[str]:
    candidates: list[str] = []
    for path, _ in entries:
        parts = path.split("/")
        if len(parts) >= 2 and parts[-1].lower() == "skill.md":
            # Ignore hidden subtrees when suggesting candidates.
            if any(seg.startswith(".") for seg in parts[:-1]):
                continue
            candidates.append("/".join(parts[:-1]))
    return sorted(set(candidates))


def _assemble_skill_bundle(
    entries: list[tuple[str, bytes]],
    *,
    source_kind: str,
    source_url: str | None = None,
    fallback_name: str = "imported-skill",
    single_blob_mode: bool = False,
) -> ImportedSkillBundle:
    if single_blob_mode:
        if len(entries) != 1:
            raise SkillImportError(
                "There's no SKILL.md at that link.",
                status_code=400,
                error_code="missing_skill_md",
            )
        _, raw_main = entries[0]
        try:
            main_text = raw_main.decode("utf-8").removeprefix("\ufeff")
        except UnicodeDecodeError as exc:
            raise SkillImportError("SKILL.md is not valid UTF-8 text.") from exc
        if "\x00" in main_text:
            raise SkillImportError("SKILL.md is not plain text.")
        if len(raw_main) > MAX_SKILL_BYTES:
            raise SkillImportError(
                f"SKILL.md is too big (up to {MAX_SKILL_BYTES // 1024} KB)."
            )
        fm_name = extract_frontmatter_name(main_text)
        slug = _derive_slug(fm_name or fallback_name)
        fm_desc = extract_frontmatter_description(main_text)
        try:
            description = validate_skill_description(fm_desc) if fm_desc else ""
        except ValueError as exc:
            raise SkillImportError(
                str(exc), status_code=400, error_code="invalid_skill_md"
            ) from exc
        title = _extract_title(main_text, slug)
        return ImportedSkillBundle(
            slug=slug,
            title=title,
            description=description,
            content=main_text,
            files={},
            skipped_files=[],
            source_url=source_url,
            source_kind=source_kind,
        )

    main_candidates: list[tuple[str, bytes]] = []
    companion_raw: list[tuple[str, bytes]] = []
    for path, data in entries:
        if path.lower() == "skill.md":
            main_candidates.append((path, data))
        else:
            companion_raw.append((path, data))

    if not main_candidates:
        candidates = _find_candidate_skill_paths(entries)
        if len(candidates) == 1 and source_kind == "zip":
            lone_prefix = candidates[0] + "/"
            scoped = [
                (p[len(lone_prefix) :], d)
                for p, d in entries
                if p.startswith(lone_prefix) and len(p) > len(lone_prefix)
            ]
            return _assemble_skill_bundle(
                scoped,
                source_kind=source_kind,
                source_url=source_url,
                fallback_name=posixpath.basename(candidates[0]) or fallback_name,
            )
        if candidates:
            raise SkillImportError(
                "No SKILL.md at the root, but skills were found in subfolders.",
                status_code=400,
                error_code="multiple_skills_found",
                candidate_paths=candidates,
            )
        raise SkillImportError(
            "There's no SKILL.md in that folder.",
            status_code=400,
            error_code="missing_skill_md",
        )
    if len(main_candidates) > 1:
        raise SkillImportError(
            "Archive contains duplicate SKILL.md files differing only in case.",
            status_code=400,
            error_code="path_collision",
        )

    _, raw_main = main_candidates[0]
    try:
        main_text = raw_main.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as exc:
        raise SkillImportError("SKILL.md is not valid UTF-8 text.") from exc
    if "\x00" in main_text:
        raise SkillImportError("SKILL.md is not plain text.")
    if len(raw_main) > MAX_SKILL_BYTES:
        raise SkillImportError(
            f"SKILL.md is {len(raw_main) // 1024} KB. It can be up to 64 KB: "
            "move some detail into another file."
        )

    skipped: list[SkippedFile] = []
    accepted: dict[str, str] = {}
    accepted_paths: list[str] = []
    seen_hidden_dirs: set[str] = set()
    total_bytes = len(raw_main)

    # Sort deterministically before enforcing count/size caps.
    for path, data in sorted(companion_raw, key=lambda item: item[0]):
        parts = path.split("/")
        # Collapse hidden directories (e.g. .github/workflows/ci.yml -> .github/)
        hidden_idx = next(
            (idx for idx, seg in enumerate(parts) if seg.startswith(".")), None
        )
        if hidden_idx is not None:
            if hidden_idx < len(parts) - 1:
                hidden_prefix = "/".join(parts[: hidden_idx + 1]) + "/"
                if hidden_prefix not in seen_hidden_dirs:
                    seen_hidden_dirs.add(hidden_prefix)
                    skipped.append(
                        SkippedFile(
                            path=hidden_prefix,
                            reason=_SKIP_REASON_LABELS["hidden_folder"],
                        )
                    )
            else:
                skipped.append(
                    SkippedFile(
                        path=path,
                        reason=_SKIP_REASON_LABELS["hidden_file"],
                    )
                )
            continue

        issue = classify_skill_file_path_issue(path, allow_main=False)
        if issue is not None:
            code, msg = issue
            if code == "path_too_long":
                raise SkillImportError(msg, status_code=422, error_code="path_too_long")
            label = _SKIP_REASON_LABELS.get(
                code, _SKIP_REASON_LABELS["disallowed_type"]
            )
            skipped.append(SkippedFile(path=path, reason=label))
            continue

        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["not_plain_text"])
            )
            continue
        if "\x00" in text:
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["not_plain_text"])
            )
            continue

        if len(accepted) >= MAX_SKILL_EXTRA_FILES:
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["too_many_files"])
            )
            continue

        if total_bytes + len(data) > MAX_SKILL_TOTAL_BYTES:
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["too_big"])
            )
            continue

        accepted_paths.append(path)
        accepted[path] = text
        total_bytes += len(data)

    # Refuse real collisions (case-insensitive duplicates, file beside folder).
    try:
        check_skill_file_collisions(accepted_paths)
    except ValueError as exc:
        raise SkillImportError(
            str(exc), status_code=400, error_code="path_collision"
        ) from exc

    fm_name = extract_frontmatter_name(main_text)
    slug = _derive_slug(fm_name or fallback_name)
    fm_desc = extract_frontmatter_description(main_text)
    try:
        description = validate_skill_description(fm_desc) if fm_desc else ""
    except ValueError as exc:
        raise SkillImportError(
            str(exc), status_code=400, error_code="invalid_skill_md"
        ) from exc
    title = _extract_title(main_text, slug)

    return ImportedSkillBundle(
        slug=slug,
        title=title,
        description=description,
        content=main_text,
        files=accepted,
        skipped_files=skipped,
        source_url=source_url,
        source_kind=source_kind,
    )


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def _read_bounded(stream: Any, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit + 1`` bytes. Returns ``(data, exceeded)``."""
    chunk: bytes = stream.read(limit + 1)
    if len(chunk) > limit:
        return chunk[:limit], True
    return chunk, False


def _unpack_zip_sync(
    raw_bytes: bytes,
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    if len(raw_bytes) > MAX_IMPORT_DOWNLOAD_BYTES:
        raise SkillImportError(
            "That zip is too big to upload (more than 25 MB, or more than 5,000 files).",
            status_code=400,
            error_code="archive_too_large",
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise SkillImportError(
            "That file isn't a valid .zip archive.",
            status_code=400,
            error_code="invalid_archive",
        ) from exc

    entries: list[tuple[str, bytes]] = []
    total_decompressed = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_IMPORT_ARCHIVE_MEMBERS:
            raise SkillImportError(
                "That zip is too big to upload (more than 25 MB, or more than 5,000 files).",
                status_code=400,
                error_code="archive_too_large",
            )
        for info in infos:
            if info.is_dir():
                continue
            if _is_zip_symlink(info):
                raise SkillImportError(
                    "Archives with symbolic links can't be imported.",
                    status_code=400,
                    error_code="symlink_not_allowed",
                )
            norm = _normalize_archive_entry_path(info.filename)
            if not norm:
                continue
            remaining = MAX_IMPORT_DECOMPRESSED_BYTES - total_decompressed
            try:
                with zf.open(info, "r") as stream:
                    data, exceeded = _read_bounded(stream, remaining)
            except RuntimeError as exc:
                msg = str(exc).lower()
                if "encrypted" in msg or "password" in msg:
                    raise SkillImportError(
                        "Password-protected .zip archives can't be imported.",
                        status_code=400,
                        error_code="encrypted_archive",
                    ) from exc
                raise SkillImportError(
                    "That .zip archive couldn't be read.",
                    status_code=400,
                    error_code="invalid_archive",
                ) from exc
            except NotImplementedError as exc:
                raise SkillImportError(
                    "That .zip uses an unsupported compression method.",
                    status_code=400,
                    error_code="unsupported_compression",
                ) from exc
            except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
                raise SkillImportError(
                    "That .zip archive is corrupted or unreadable.",
                    status_code=400,
                    error_code="invalid_archive",
                ) from exc
            if exceeded:
                raise SkillImportError(
                    "That zip is too big to upload (more than 25 MB, or more than 5,000 files).",
                    status_code=400,
                    error_code="archive_too_large",
                )
            total_decompressed += len(data)
            entries.append((norm, data))

    stripped = _strip_single_wrapper_dir(entries, always_strip_root=False)
    return _assemble_skill_bundle(
        stripped, source_kind="zip", fallback_name=fallback_name
    )


def _unpack_tar_gz_sync(
    raw_bytes: bytes,
    *,
    subpath: str = "",
    single_file: bool = False,
    source_url: str | None = None,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    if len(raw_bytes) > MAX_IMPORT_DOWNLOAD_BYTES:
        raise SkillImportError(
            "That repository is too big to import (more than 25 MB, or more than 5,000 files).",
            status_code=400,
            error_code="archive_too_large",
        )
    try:
        tf = tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise SkillImportError(
            "Couldn't read the archive from GitHub.",
            status_code=400,
            error_code="invalid_archive",
        ) from exc

    entries: list[tuple[str, bytes]] = []
    member_count = 0
    total_decompressed = 0
    clean_subpath = subpath.strip("/")
    subpath_prefix = f"{clean_subpath}/" if clean_subpath else ""
    with tf:
        for member in tf:
            member_count += 1
            if member_count > MAX_IMPORT_ARCHIVE_MEMBERS:
                raise SkillImportError(
                    "That repository is too big to import (more than 25 MB, or more than 5,000 files).",
                    status_code=400,
                    error_code="archive_too_large",
                )
            if member.isdir():
                continue
            # Regular files only (skip symlinks, hardlinks, FIFOs, devices).
            if not member.isreg():
                continue
            norm = _normalize_archive_entry_path(member.name)
            if not norm or "/" not in norm:
                continue
            # GitHub codeload tarballs always wrap everything in `<repo>-<ref>/`.
            rel = norm.split("/", 1)[1]
            if not rel:
                continue
            # Only count and extract files inside the target folder/file toward the 50 MB cap.
            if single_file:
                if rel != clean_subpath:
                    continue
                target_rel = rel
            elif clean_subpath:
                if not rel.startswith(subpath_prefix) or len(rel) <= len(
                    subpath_prefix
                ):
                    continue
                target_rel = rel[len(subpath_prefix) :]
            else:
                target_rel = rel

            remaining = MAX_IMPORT_DECOMPRESSED_BYTES - total_decompressed
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            try:
                with extracted:
                    data, exceeded = _read_bounded(extracted, remaining)
            except (tarfile.TarError, zlib.error, EOFError, OSError) as exc:
                raise SkillImportError(
                    "Couldn't read the archive from GitHub.",
                    status_code=400,
                    error_code="invalid_archive",
                ) from exc
            if exceeded:
                raise SkillImportError(
                    "That repository is too big to import (more than 25 MB, or more than 5,000 files).",
                    status_code=400,
                    error_code="archive_too_large",
                )
            total_decompressed += len(data)
            entries.append((target_rel, data))

    if single_file:
        if not entries:
            raise SkillImportError(
                "We couldn't find that on GitHub. Check the link, and that the repo is public.",
                status_code=404,
                error_code="github_not_found",
            )
        return _assemble_skill_bundle(
            entries,
            source_kind="github",
            source_url=source_url,
            fallback_name=fallback_name,
            single_blob_mode=True,
        )

    if clean_subpath and not entries:
        raise SkillImportError(
            "We couldn't find that on GitHub. Check the link, and that the repo is public.",
            status_code=404,
            error_code="github_not_found",
        )

    return _assemble_skill_bundle(
        entries,
        source_kind="github",
        source_url=source_url,
        fallback_name=fallback_name,
    )


def extract_folder_upload(
    entries: list[tuple[str, bytes]],
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    total = sum(len(data) for _, data in entries)
    if total > MAX_FOLDER_UPLOAD_BYTES:
        raise SkillImportError(
            "That folder is too big to upload (more than 512 KB of skill files).",
            status_code=400,
            error_code="folder_too_large",
        )
    normalized: list[tuple[str, bytes]] = []
    for raw_path, data in entries:
        norm = _normalize_archive_entry_path(raw_path)
        if norm:
            normalized.append((norm, data))
    stripped = _strip_single_wrapper_dir(normalized, always_strip_root=False)
    return _assemble_skill_bundle(
        stripped, source_kind="folder", fallback_name=fallback_name
    )


def parse_github_url(raw_url: str) -> ParsedGitHubUrl:
    """Validate and parse a public GitHub URL (root, tree/, or blob/).

    Accepts links copied from the browser address bar (`www.github.com`,
    `?tab=…`, `#readme`) by normalizing host and stripping query/fragment.
    """
    url = raw_url.strip()
    parts = urlsplit(url)
    if "%2f" in parts.path.lower():
        raise SkillImportError(
            "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
            status_code=400,
            error_code="invalid_github_url",
        )
    netloc = parts.netloc.lower()
    if (
        parts.scheme.lower() != "https"
        or netloc not in {"github.com", "www.github.com"}
        or parts.username is not None
        or parts.password is not None
        or parts.port is not None
    ):
        raise SkillImportError(
            "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
            status_code=400,
            error_code="invalid_github_url",
        )

    raw_segments = [s for s in parts.path.split("/") if s]
    if len(raw_segments) < 2:
        raise SkillImportError(
            "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
            status_code=400,
            error_code="invalid_github_url",
        )
    if any(seg in {".", ".."} for seg in raw_segments):
        raise SkillImportError(
            "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
            status_code=400,
            error_code="invalid_github_url",
        )

    owner = raw_segments[0]
    repo = raw_segments[1]
    if repo.endswith(".git") and len(raw_segments) == 2:
        repo = repo[:-4]
    if (
        not _GITHUB_OWNER_REPO_RE.match(owner)
        or not _GITHUB_OWNER_REPO_RE.match(repo)
        or owner in {".", ".."}
        or repo in {".", ".."}
    ):
        raise SkillImportError(
            "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
            status_code=400,
            error_code="invalid_github_url",
        )

    if len(raw_segments) == 2:
        return ParsedGitHubUrl(owner=owner, repo=repo, kind="root")

    kind = raw_segments[2]
    rest = tuple(raw_segments[3:])
    if kind == "tree" and rest:
        return ParsedGitHubUrl(owner=owner, repo=repo, kind="tree", rest=rest)
    if kind == "blob" and len(rest) >= 2:
        if rest[-1].lower() != "skill.md":
            raise SkillImportError(
                "A single-file GitHub link must point to SKILL.md.",
                status_code=400,
                error_code="invalid_github_url",
            )
        return ParsedGitHubUrl(owner=owner, repo=repo, kind="blob", rest=rest)

    raise SkillImportError(
        "That isn't a GitHub link. Paste a link that starts with https://github.com/.",
        status_code=400,
        error_code="invalid_github_url",
    )


def _encode_ref(segments: tuple[str, ...]) -> str:
    return "/".join(quote(seg, safe="") for seg in segments)


def _canonical_github_url(parsed: ParsedGitHubUrl, ref: str, subpath: str) -> str:
    base = f"https://github.com/{parsed.owner}/{parsed.repo}"
    if parsed.kind == "root":
        return base
    if parsed.kind == "blob":
        return f"{base}/blob/{ref}/{subpath}"
    if subpath:
        return f"{base}/tree/{ref}/{subpath}"
    return f"{base}/tree/{ref}"


async def _resolve_ref_and_subpath(
    client: httpx.AsyncClient, parsed: ParsedGitHubUrl
) -> tuple[str, str]:
    """Resolve ref (supporting refs with `/`) and subpath via codeload HEAD probe."""
    if parsed.kind == "root":
        return "HEAD", ""

    max_ref_len = (
        min(MAX_GITHUB_REF_SEGMENTS, len(parsed.rest) - 1)
        if parsed.kind == "blob"
        else min(MAX_GITHUB_REF_SEGMENTS, len(parsed.rest))
    )
    for k in range(1, max_ref_len + 1):
        ref_segments = parsed.rest[:k]
        encoded_ref = _encode_ref(ref_segments)
        probe_url = (
            f"https://codeload.github.com/{parsed.owner}/{parsed.repo}"
            f"/tar.gz/{encoded_ref}"
        )
        try:
            resp = await client.head(probe_url)
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.TimeoutException,
            OutboundHostUnresolved,
            OutboundURLRefused,
        ) as exc:
            raise SkillImportError(
                "This server can't reach GitHub. Upload a zip or folder instead.",
                status_code=502,
                error_code="github_unreachable",
            ) from exc
        except httpx.HTTPError as exc:
            raise SkillImportError(
                "We couldn't fetch that from GitHub. Try again, or upload a zip or folder instead.",
                status_code=502,
                error_code="github_fetch_failed",
            ) from exc
        if resp.status_code == 200:
            ref = "/".join(ref_segments)
            subpath = "/".join(parsed.rest[k:])
            return ref, subpath
        if resp.status_code not in {404, 400}:
            raise SkillImportError(
                "We couldn't find that on GitHub. Check the link, and that the repo is public.",
                status_code=404,
                error_code="github_not_found",
            )

    raise SkillImportError(
        "We couldn't find that on GitHub. Check the link, and that the repo is public.",
        status_code=404,
        error_code="github_not_found",
    )


async def import_from_zip(
    raw_bytes: bytes, *, fallback_name: str = "imported-skill"
) -> ImportedSkillBundle:
    if _IMPORT_SEMAPHORE.locked():
        try:
            await asyncio.wait_for(_IMPORT_SEMAPHORE.acquire(), timeout=0.01)
        except TimeoutError as exc:
            raise SkillImportError(
                "Too many imports are running on this server. Try again in a minute.",
                status_code=429,
                error_code="import_busy",
            ) from exc
    else:
        await _IMPORT_SEMAPHORE.acquire()
    try:
        return await asyncio.to_thread(
            _unpack_zip_sync, raw_bytes, fallback_name=fallback_name
        )
    finally:
        _IMPORT_SEMAPHORE.release()


async def import_from_github(
    raw_url: str,
    *,
    outbound_policy: OutboundPolicy | None = None,
    client_override: httpx.AsyncClient | None = None,
) -> ImportedSkillBundle:
    parsed = parse_github_url(raw_url)
    if _IMPORT_SEMAPHORE.locked():
        try:
            await asyncio.wait_for(_IMPORT_SEMAPHORE.acquire(), timeout=0.01)
        except TimeoutError as exc:
            raise SkillImportError(
                "Too many imports are running on this server. Try again in a minute.",
                status_code=429,
                error_code="import_busy",
            ) from exc
    else:
        await _IMPORT_SEMAPHORE.acquire()

    try:
        policy = outbound_policy or OutboundPolicy.parse("")
        timeout = httpx.Timeout(15.0, connect=5.0)
        if client_override is not None:
            raw_tar, ref, subpath = await _fetch_github_tarball(client_override, parsed)
        else:
            async with guarded_async_client(
                policy, follow_redirects=False, timeout=timeout
            ) as client:
                raw_tar, ref, subpath = await _fetch_github_tarball(client, parsed)

        canonical_url = _canonical_github_url(parsed, ref, subpath)
        fallback_name = (
            posixpath.basename(subpath.rstrip("/"))
            if subpath and parsed.kind == "tree"
            else (
                posixpath.basename(posixpath.dirname(subpath)) or parsed.repo
                if subpath and parsed.kind == "blob"
                else parsed.repo
            )
        )
        return await asyncio.to_thread(
            _unpack_tar_gz_sync,
            raw_tar,
            subpath=subpath,
            single_file=(parsed.kind == "blob"),
            source_url=canonical_url,
            fallback_name=fallback_name,
        )
    finally:
        _IMPORT_SEMAPHORE.release()


async def _fetch_github_tarball(
    client: httpx.AsyncClient, parsed: ParsedGitHubUrl
) -> tuple[bytes, str, str]:
    ref, subpath = await _resolve_ref_and_subpath(client, parsed)
    encoded_ref = _encode_ref(tuple(ref.split("/")))
    tar_url = (
        f"https://codeload.github.com/{parsed.owner}/{parsed.repo}/tar.gz/{encoded_ref}"
    )
    buf = bytearray()
    try:
        async with client.stream("GET", tar_url) as resp:
            if resp.status_code == 404:
                raise SkillImportError(
                    "We couldn't find that on GitHub. Check the link, and that the repo is public.",
                    status_code=404,
                    error_code="github_not_found",
                )
            if resp.status_code != 200:
                raise SkillImportError(
                    "We couldn't fetch that from GitHub. Check the link, and that the repo is public.",
                    status_code=502,
                    error_code="github_fetch_failed",
                )
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_IMPORT_DOWNLOAD_BYTES:
                    raise SkillImportError(
                        "That repository is too big to import (more than 25 MB, or more than 5,000 files).",
                        status_code=400,
                        error_code="archive_too_large",
                    )
    except SkillImportError:
        raise
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.TimeoutException,
        OutboundHostUnresolved,
        OutboundURLRefused,
    ) as exc:
        raise SkillImportError(
            "This server can't reach GitHub. Upload a zip or folder instead.",
            status_code=502,
            error_code="github_unreachable",
        ) from exc
    except httpx.HTTPError as exc:
        raise SkillImportError(
            "We couldn't fetch that from GitHub. Try again, or upload a zip or folder instead.",
            status_code=502,
            error_code="github_fetch_failed",
        ) from exc
    return bytes(buf), ref, subpath
