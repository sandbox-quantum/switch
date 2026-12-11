"""DoS-safe archive and single-host GitHub skill importer.

Supports importing a skill bundle (``SKILL.md`` + allowed companion text files)
from:
- a GitHub public repository URL (repo root, ``tree/<ref>/<path>``, or
  ``blob/<ref>/<path>``), fetched exclusively from ``codeload.github.com`` via
  ``guarded_async_client`` with ``follow_redirects=False``;
- a ``.zip`` archive uploaded by the user; or
- a folder upload (list of relative paths and bytes).
"""

from __future__ import annotations

import asyncio
import gzip
import io
import logging
import posixpath
import re
import stat
import tarfile
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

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
    check_skill_path_collisions,
    extract_frontmatter_description,
    extract_frontmatter_name,
    has_os_invalid_skill_segment,
    is_allowed_skill_file_path,
    is_hidden_skill_path,
    normalize_skill_file_path,
    validate_skill_content,
    validate_skill_description,
    validate_skill_name,
    validate_skill_total_bytes,
)

MAX_IMPORT_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_IMPORT_DECOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_IMPORT_ARCHIVE_MEMBERS = 5_000
MAX_ZIP_UPLOAD_BYTES = (
    3_800_000  # Fits under the 4 MiB BodyLimit with multipart overhead
)
MAX_FOLDER_UPLOAD_BYTES = 512 * 1024
MAX_REF_PROBE_SEGMENTS = 5
IMPORT_CONCURRENCY_LIMIT = 4

logger = logging.getLogger(__name__)

_GITHUB_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PUBLIC_ONLY_POLICY = OutboundPolicy(allowed_hostnames=frozenset(), allowed_networks=())
_CODELOAD_HOST = "codeload.github.com"
_GITHUB_CONNECT_TIMEOUT_S = 5.0
_GITHUB_READ_TIMEOUT_S = 15.0

_import_lock = threading.Lock()
_active_imports = 0


@contextmanager
def _import_slot() -> Iterator[None]:
    """Acquire a per-pod import slot or fail fast with 429 when full."""
    global _active_imports
    with _import_lock:
        if _active_imports >= IMPORT_CONCURRENCY_LIMIT:
            raise SkillImportError(
                "Too many imports are running on this server. Try again in a minute.",
                status_code=429,
                code="import_busy",
            )
        _active_imports += 1
    try:
        yield
    finally:
        with _import_lock:
            _active_imports -= 1


class SkillImportError(ValueError):
    """Structured error raised during skill import or archive extraction."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "import_error",
        candidate_paths: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.candidate_paths = candidate_paths


@dataclass(frozen=True, slots=True)
class SkippedImportFile:
    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class ParsedGitHubUrl:
    owner: str
    repo: str
    kind: str  # "repo" | "tree" | "blob"
    rest_segments: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ImportedSkillDraft:
    slug: str
    title: str
    description: str
    content: str
    files: dict[str, str]
    skipped_files: tuple[SkippedImportFile, ...]
    source_url: str | None
    source_kind: str  # "github" | "zip" | "folder"
    original_frontmatter_name: str


class _BoundedDecompressReader(io.RawIOBase):
    """Wraps a decompressed stream and aborts once total bytes exceed `limit`."""

    def __init__(self, inner: gzip.GzipFile, limit: int) -> None:
        self._inner = inner
        self._limit = limit
        self.total_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        chunk = self._inner.read(size)
        if not chunk:
            return b""
        self.total_read += len(chunk)
        if self.total_read > self._limit:
            raise SkillImportError(
                f"Archive exceeds maximum decompressed size of {self._limit // (1024 * 1024)} MB",
                code="archive_too_large",
            )
        return chunk


def _validate_github_segment(seg: str, *, allow_percent_decoded: bool = False) -> str:
    if not seg or seg in {".", ".."}:
        raise SkillImportError("GitHub URL contains an invalid path segment")
    if "%2f" in seg.lower() or "\\" in seg or "\x00" in seg:
        raise SkillImportError("GitHub URL contains a disallowed path sequence")
    decoded = unquote(seg) if allow_percent_decoded else seg
    if (
        not decoded
        or decoded in {".", ".."}
        or "/" in decoded
        or "\\" in decoded
        or "?" in decoded
        or "#" in decoded
        or "\x00" in decoded
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded)
    ):
        raise SkillImportError("GitHub URL contains an invalid path segment")
    return decoded


def parse_github_skill_url(raw_url: str) -> ParsedGitHubUrl:
    """Validate and parse a pasted ``https://github.com/...`` skill URL."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise SkillImportError("GitHub URL is required")
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError as exc:
        raise SkillImportError("Invalid GitHub URL") from exc
    if parts.scheme != "https":
        raise SkillImportError("Only https://github.com URLs are supported")
    if parts.username is not None or parts.password is not None:
        raise SkillImportError("GitHub URL must not contain credentials")
    if port is not None:
        raise SkillImportError("GitHub URL must not specify a port")
    if (parts.hostname or "").lower() != "github.com":
        raise SkillImportError("Only github.com URLs are supported")
    if parts.query or parts.fragment:
        raise SkillImportError(
            "GitHub URL must not contain query parameters or fragments"
        )

    raw_path = parts.path.strip("/")
    if not raw_path:
        raise SkillImportError("GitHub URL must include owner and repository")
    raw_segments = raw_path.split("/")
    if any(not s for s in raw_segments):
        raise SkillImportError("GitHub URL contains empty path segments")
    if len(raw_segments) < 2:
        raise SkillImportError("GitHub URL must include owner and repository")

    owner = _validate_github_segment(raw_segments[0], allow_percent_decoded=True)
    repo = _validate_github_segment(raw_segments[1], allow_percent_decoded=True)
    if repo.endswith(".git"):
        repo = repo[:-4]
    if (
        not owner
        or not repo
        or owner in {".", ".."}
        or repo in {".", ".."}
        or not _GITHUB_OWNER_REPO_RE.match(owner)
        or not _GITHUB_OWNER_REPO_RE.match(repo)
    ):
        raise SkillImportError("Invalid GitHub owner or repository name")

    if len(raw_segments) == 2:
        return ParsedGitHubUrl(owner=owner, repo=repo, kind="repo")

    kind = raw_segments[2]
    if kind not in {"tree", "blob"}:
        raise SkillImportError(
            "GitHub URL must point to a repository, tree/<ref>/<path>, or blob/<ref>/<path>"
        )
    rest_raw = raw_segments[3:]
    if not rest_raw:
        raise SkillImportError(
            f"GitHub {kind} URL is missing a branch, tag, or commit ref"
        )
    if kind == "blob" and len(rest_raw) < 2:
        raise SkillImportError("GitHub blob URL must include both ref and file path")

    rest = tuple(
        _validate_github_segment(s, allow_percent_decoded=True) for s in rest_raw
    )
    return ParsedGitHubUrl(owner=owner, repo=repo, kind=kind, rest_segments=rest)


def _encode_ref_path(segments: tuple[str, ...]) -> str:
    return "/".join(quote(seg, safe="") for seg in segments)


def _build_canonical_github_url(
    owner: str,
    repo: str,
    kind: str,
    ref_segments: tuple[str, ...],
    subpath_segments: tuple[str, ...],
) -> str:
    base = f"https://github.com/{quote(owner, safe='')}/{quote(repo, safe='')}"
    if kind == "repo":
        return base
    ref_encoded = _encode_ref_path(ref_segments)
    if not subpath_segments:
        return f"{base}/{kind}/{ref_encoded}"
    path_encoded = _encode_ref_path(subpath_segments)
    return f"{base}/{kind}/{ref_encoded}/{path_encoded}"


def _codeload_tarball_url(owner: str, repo: str, ref_segments: tuple[str, ...]) -> str:
    ref_part = _encode_ref_path(ref_segments) if ref_segments else "HEAD"
    return (
        f"https://{_CODELOAD_HOST}/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/tar.gz/{ref_part}"
    )


def _slugify_fallback(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")
    if not cleaned:
        cleaned = "imported-skill"
    cleaned = cleaned[:64]
    if not cleaned[0].isalnum():
        cleaned = f"s-{cleaned}"[:64]
    return validate_skill_name(cleaned)


def _decode_utf8_text(raw: bytes) -> str | None:
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _strip_single_root(
    entries: list[tuple[str, bytes]],
) -> tuple[list[tuple[str, bytes]], str]:
    """Strip a single common top-level directory prefix if all entries share one."""
    if not entries:
        return entries, ""
    first_parts = {p.split("/", 1)[0] for p, _ in entries if "/" in p}
    has_root_files = any("/" not in p for p, _ in entries)
    if not has_root_files and len(first_parts) == 1:
        root = next(iter(first_parts))
        prefix = f"{root}/"
        stripped = [
            (p[len(prefix) :], data) for p, data in entries if p.startswith(prefix)
        ]
        return stripped, root
    return entries, ""


def _scope_skipped_files(
    items: list[SkippedImportFile], prefix: str
) -> list[SkippedImportFile]:
    """Scope pre-skipped entries (e.g. links) to a folder prefix, stripping it."""
    if not prefix:
        return items
    scoped: list[SkippedImportFile] = []
    for item in items:
        cleaned = item.path.replace("\\", "/")
        if cleaned.startswith(prefix):
            scoped.append(
                SkippedImportFile(path=cleaned[len(prefix) :], reason=item.reason)
            )
    return scoped


def _assemble_imported_skill(
    raw_entries: list[tuple[str, bytes]],
    *,
    source_kind: str,
    source_url: str | None,
    subpath: str = "",
    single_file_path: str | None = None,
    fallback_name: str = "imported-skill",
    pre_skipped: list[SkippedImportFile] | None = None,
) -> ImportedSkillDraft:
    """Select target skill folder, filter disallowed files into skipped_files, and validate."""
    normalized_entries: list[tuple[str, bytes]] = []
    early_skipped: list[SkippedImportFile] = []
    for raw_path, data in raw_entries:
        cleaned = raw_path.replace("\\", "/")
        if not cleaned or cleaned.endswith("/"):
            continue
        if cleaned.startswith("/") or "\x00" in cleaned or ".." in cleaned.split("/"):
            early_skipped.append(
                SkippedImportFile(path=raw_path, reason="invalid path")
            )
            continue
        norm = posixpath.normpath(cleaned)
        if not norm or norm in {".", ".."} or norm.startswith("../"):
            early_skipped.append(
                SkippedImportFile(path=raw_path, reason="invalid path")
            )
            continue
        normalized_entries.append((norm, data))

    scoped_pre_skipped = list(pre_skipped or [])

    if single_file_path is not None:
        target_norm = posixpath.normpath(single_file_path.lstrip("/"))
        matched = [data for p, data in normalized_entries if p == target_norm]
        if not matched:
            raise SkillImportError(
                f"File {target_norm!r} not found in repository",
                status_code=404,
                code="file_not_found",
            )
        if posixpath.basename(target_norm).lower() != "skill.md":
            raise SkillImportError(
                "GitHub file URL must point to a SKILL.md file",
                code="skill_md_missing",
            )
        content_text = _decode_utf8_text(matched[0])
        if content_text is None:
            raise SkillImportError(
                "SKILL.md must be valid UTF-8 text", code="invalid_skill_md"
            )
        try:
            validate_skill_content(content_text)
        except ValueError as exc:
            raise SkillImportError(str(exc), code="invalid_skill_md") from exc
        fm_name = extract_frontmatter_name(content_text)
        fm_desc = extract_frontmatter_description(content_text)
        parent_name = (
            posixpath.basename(posixpath.dirname(target_norm)) or fallback_name
        )
        slug = _slugify_fallback(fm_name or parent_name)
        desc = validate_skill_description(fm_desc) if fm_desc else ""
        return ImportedSkillDraft(
            slug=slug,
            title=slug,
            description=desc,
            content=content_text,
            files={},
            skipped_files=(),
            source_url=source_url,
            source_kind=source_kind,
            original_frontmatter_name=fm_name,
        )

    scoped_entries = normalized_entries
    folder_hint = fallback_name
    if subpath:
        sub_norm = posixpath.normpath(subpath.strip("/"))
        prefix = f"{sub_norm}/"
        scoped_entries = [
            (p[len(prefix) :], data)
            for p, data in normalized_entries
            if p.startswith(prefix)
        ]
        if not scoped_entries:
            raise SkillImportError(
                f"Folder {sub_norm!r} not found in repository",
                status_code=404,
                code="folder_not_found",
            )
        scoped_pre_skipped = _scope_skipped_files(scoped_pre_skipped, prefix)
        folder_hint = posixpath.basename(sub_norm) or fallback_name
    elif source_kind in {"zip", "folder"}:
        scoped_entries, unwrapped = _strip_single_root(scoped_entries)
        if unwrapped:
            scoped_pre_skipped = _scope_skipped_files(
                scoped_pre_skipped, f"{unwrapped}/"
            )
            folder_hint = unwrapped

    # Find SKILL.md at root of scoped_entries.
    root_skill_md = [
        (p, data)
        for p, data in scoped_entries
        if "/" not in p and p.lower() == "skill.md"
    ]
    if not root_skill_md:
        nested_dirs = sorted(
            {
                posixpath.dirname(p)
                for p, _ in scoped_entries
                if "/" in p and posixpath.basename(p).lower() == "skill.md"
            }
        )
        if len(nested_dirs) == 1 and (
            source_kind in {"zip", "folder"}
            or (bool(subpath) and "/" not in nested_dirs[0])
        ):
            only_dir = nested_dirs[0]
            prefix = f"{only_dir}/"
            scoped_entries = [
                (p[len(prefix) :], data)
                for p, data in scoped_entries
                if p.startswith(prefix)
            ]
            scoped_pre_skipped = _scope_skipped_files(scoped_pre_skipped, prefix)
            folder_hint = posixpath.basename(only_dir) or folder_hint
            root_skill_md = [
                (p, data)
                for p, data in scoped_entries
                if "/" not in p and p.lower() == "skill.md"
            ]
        elif len(nested_dirs) >= 1:
            raise SkillImportError(
                "No SKILL.md at the target root; pick one of the skill folders in this source.",
                code="multiple_skills_found",
                candidate_paths=nested_dirs,
            )
        else:
            raise SkillImportError(
                "No SKILL.md found in the imported source",
                code="skill_md_missing",
            )

    if len(root_skill_md) > 1:
        raise SkillImportError(
            "Multiple SKILL.md files differing only in case were found",
            code="path_collision",
        )

    main_path, main_bytes = root_skill_md[0]
    if len(main_bytes) > MAX_SKILL_BYTES:
        raise SkillImportError(
            f"SKILL.md must be at most {MAX_SKILL_BYTES} bytes",
            code="skill_too_large",
        )
    content_text = _decode_utf8_text(main_bytes)
    if content_text is None:
        raise SkillImportError(
            "SKILL.md must be valid UTF-8 text", code="invalid_skill_md"
        )

    included: dict[str, str] = {}
    skipped: list[SkippedImportFile] = [*early_skipped, *scoped_pre_skipped]
    for rel_path, raw in sorted(scoped_entries, key=lambda item: item[0]):
        if rel_path == main_path:
            continue
        if is_hidden_skill_path(rel_path):
            hidden_dir = any(seg.startswith(".") for seg in rel_path.split("/")[:-1])
            skipped.append(
                SkippedImportFile(
                    path=rel_path,
                    reason="hidden folder" if hidden_dir else "hidden file",
                )
            )
            continue
        if has_os_invalid_skill_segment(rel_path):
            skipped.append(
                SkippedImportFile(
                    path=rel_path, reason="name not allowed on every computer"
                )
            )
            continue
        try:
            norm_path = normalize_skill_file_path(
                rel_path, allow_main=False, strict=True
            )
        except ValueError:
            skipped.append(SkippedImportFile(path=rel_path, reason="invalid path"))
            continue
        if not is_allowed_skill_file_path(norm_path):
            skipped.append(
                SkippedImportFile(
                    path=norm_path, reason="not a text file type skills allow"
                )
            )
            continue
        text = _decode_utf8_text(raw)
        if text is None:
            skipped.append(SkippedImportFile(path=norm_path, reason="not plain text"))
            continue
        if norm_path in included:
            raise SkillImportError(
                f"Duplicate skill file path: {norm_path!r}", code="path_collision"
            )
        included[norm_path] = text

    try:
        check_skill_path_collisions(list(included.keys()))
    except ValueError as exc:
        raise SkillImportError(str(exc), code="path_collision") from exc

    if len(included) > MAX_SKILL_EXTRA_FILES:
        raise SkillImportError(
            f"Skill contains {len(included)} extra files; at most {MAX_SKILL_EXTRA_FILES} are allowed",
            code="too_many_files",
        )
    try:
        validate_skill_total_bytes(content_text, included)
    except ValueError as exc:
        raise SkillImportError(str(exc), code="skill_too_large") from exc

    fm_name = extract_frontmatter_name(content_text)
    fm_desc = extract_frontmatter_description(content_text)
    slug = _slugify_fallback(fm_name or folder_hint)
    try:
        desc = validate_skill_description(fm_desc) if fm_desc else ""
    except ValueError as exc:
        raise SkillImportError(str(exc), code="invalid_description") from exc

    return ImportedSkillDraft(
        slug=slug,
        title=slug,
        description=desc,
        content=content_text,
        files=included,
        skipped_files=tuple(skipped),
        source_url=source_url,
        source_kind=source_kind,
        original_frontmatter_name=fm_name,
    )


def _extract_tarball_entries(
    raw_tar_gz: bytes,
) -> tuple[list[tuple[str, bytes]], list[SkippedImportFile]]:
    """Safely unpack a gzipped tarball in memory with decompressed-byte and member caps."""
    entries: list[tuple[str, bytes]] = []
    pre_skipped: list[SkippedImportFile] = []
    member_count = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_tar_gz), mode="rb") as gz:
            bounded = _BoundedDecompressReader(gz, MAX_IMPORT_DECOMPRESSED_BYTES)
            with tarfile.open(fileobj=bounded, mode="r|") as tf:
                for member in tf:
                    member_count += 1
                    if member_count > MAX_IMPORT_ARCHIVE_MEMBERS:
                        raise SkillImportError(
                            "That's too big to import (more than 25 MB, or more than 5,000 files).",
                            code="too_many_archive_members",
                        )
                    if member.isdir():
                        continue
                    if member.issym() or member.islnk():
                        pre_skipped.append(
                            SkippedImportFile(path=member.name, reason="link")
                        )
                        continue
                    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                        pre_skipped.append(
                            SkippedImportFile(
                                path=member.name, reason="unsupported archive entry"
                            )
                        )
                        continue
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    data = extracted.read(MAX_SKILL_TOTAL_BYTES + 1)
                    entries.append((member.name, data))
    except SkillImportError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError) as exc:
        logger.warning("Could not read GitHub archive: %s", exc)
        raise SkillImportError(
            "Could not read the GitHub archive.", code="invalid_archive"
        ) from exc
    return entries, pre_skipped


def _extract_tarball_skill(
    raw_tar_gz: bytes,
    *,
    source_url: str,
    subpath: str,
    single_file_path: str | None,
    fallback_name: str,
) -> ImportedSkillDraft:
    raw_entries, pre_skipped = _extract_tarball_entries(raw_tar_gz)
    # Codeload tarballs always wrap everything in `<repo>-<ref>/`.
    stripped, root = _strip_single_root(raw_entries)
    if root:
        pre_skipped = _scope_skipped_files(pre_skipped, f"{root}/")
    return _assemble_imported_skill(
        stripped,
        source_kind="github",
        source_url=source_url,
        subpath=subpath,
        single_file_path=single_file_path,
        fallback_name=fallback_name,
        pre_skipped=pre_skipped,
    )


def _extract_zip_skill_sync(
    raw_zip: bytes, *, fallback_name: str
) -> ImportedSkillDraft:
    if len(raw_zip) > MAX_ZIP_UPLOAD_BYTES:
        raise SkillImportError(
            "That zip is too big to upload (more than 3.8 MB, or more than 5,000 files).",
            status_code=413,
            code="upload_too_large",
        )
    entries: list[tuple[str, bytes]] = []
    pre_skipped: list[SkippedImportFile] = []
    total_decompressed = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_IMPORT_ARCHIVE_MEMBERS:
                raise SkillImportError(
                    "That zip is too big to upload (more than 3.8 MB, or more than 5,000 files).",
                    code="too_many_archive_members",
                )
            for info in infos:
                if info.is_dir():
                    continue
                # Skip symlinks (Unix S_IFLNK in high 16 bits of external_attr).
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    pre_skipped.append(
                        SkippedImportFile(path=info.filename, reason="link")
                    )
                    continue
                chunks: list[bytes] = []
                file_bytes = 0
                with zf.open(info, "r") as stream:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        total_decompressed += len(chunk)
                        if total_decompressed > MAX_IMPORT_DECOMPRESSED_BYTES:
                            raise SkillImportError(
                                f"Archive exceeds maximum decompressed size of "
                                f"{MAX_IMPORT_DECOMPRESSED_BYTES // (1024 * 1024)} MB",
                                code="archive_too_large",
                            )
                        file_bytes += len(chunk)
                        if file_bytes <= MAX_SKILL_TOTAL_BYTES + 1:
                            chunks.append(chunk)
                entries.append((info.filename, b"".join(chunks)))
    except SkillImportError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as exc:
        logger.warning("Invalid zip archive: %s", exc)
        raise SkillImportError(
            "That file doesn't look like a valid .zip archive.", code="invalid_archive"
        ) from exc

    return _assemble_imported_skill(
        entries,
        source_kind="zip",
        source_url=None,
        fallback_name=fallback_name,
        pre_skipped=pre_skipped,
    )


async def extract_zip_skill(
    raw_zip: bytes, *, fallback_name: str = "imported-skill"
) -> ImportedSkillDraft:
    """Unpack and validate a zip upload off the event loop under the per-pod concurrency cap."""
    with _import_slot():
        return await asyncio.to_thread(
            _extract_zip_skill_sync, raw_zip, fallback_name=fallback_name
        )


def extract_folder_skill(
    files: list[tuple[str, bytes]], *, fallback_name: str = "imported-skill"
) -> ImportedSkillDraft:
    """Validate and assemble a folder upload (list of `(relative_path, bytes)`)."""
    total_raw = sum(len(data) for _, data in files)
    if total_raw > MAX_FOLDER_UPLOAD_BYTES:
        raise SkillImportError(
            f"Folder upload exceeds {MAX_FOLDER_UPLOAD_BYTES // 1024} KB limit",
            status_code=413,
            code="upload_too_large",
        )
    return _assemble_imported_skill(
        files,
        source_kind="folder",
        source_url=None,
        fallback_name=fallback_name,
    )


async def _probe_github_ref(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    kind: str,
    rest_segments: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve ref vs subpath for `tree/` or `blob/` URLs whose ref may contain `/`."""
    max_ref_len = min(
        MAX_REF_PROBE_SEGMENTS,
        len(rest_segments) - (1 if kind == "blob" else 0),
    )
    for ref_len in range(1, max_ref_len + 1):
        candidate_ref = rest_segments[:ref_len]
        tar_url = _codeload_tarball_url(owner, repo, candidate_ref)
        try:
            resp = await client.head(tar_url)
        except (httpx.TransportError, OutboundHostUnresolved) as exc:
            raise SkillImportError(
                "This server can't reach GitHub; upload a zip or folder instead.",
                status_code=502,
                code="github_unreachable",
            ) from exc
        except OutboundURLRefused as exc:
            logger.warning("GitHub skill fetch refused by outbound policy: %s", exc)
            raise SkillImportError(
                "This server's network policy refused the GitHub fetch.",
                status_code=400,
                code="outbound_refused",
            ) from exc
        if resp.status_code == 200:
            return candidate_ref, rest_segments[ref_len:]
        if resp.status_code not in {404, 400}:
            raise SkillImportError(
                f"GitHub returned HTTP {resp.status_code} while checking repository ref",
                status_code=502,
                code="github_fetch_failed",
            )
    raise SkillImportError(
        "Repository, branch, or tag not found on GitHub (only public repositories are supported)",
        status_code=404,
        code="github_not_found",
    )


async def fetch_github_skill(
    raw_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> ImportedSkillDraft:
    """Fetch and unpack a public GitHub skill via ``codeload.github.com``."""
    parsed = parse_github_skill_url(raw_url)
    with _import_slot():
        owns_client = client is None
        http_client = (
            guarded_async_client(
                _PUBLIC_ONLY_POLICY,
                timeout=httpx.Timeout(
                    _GITHUB_READ_TIMEOUT_S, connect=_GITHUB_CONNECT_TIMEOUT_S
                ),
                follow_redirects=False,
            )
            if client is None
            else client
        )
        try:
            if parsed.kind == "repo":
                ref_segments: tuple[str, ...] = ()
                subpath_segments: tuple[str, ...] = ()
            else:
                ref_segments, subpath_segments = await _probe_github_ref(
                    http_client,
                    parsed.owner,
                    parsed.repo,
                    parsed.kind,
                    parsed.rest_segments,
                )

            tar_url = _codeload_tarball_url(parsed.owner, parsed.repo, ref_segments)
            buf = bytearray()
            try:
                async with http_client.stream("GET", tar_url) as resp:
                    if resp.status_code == 404:
                        raise SkillImportError(
                            "Repository or ref not found on GitHub (only public repositories are supported)",
                            status_code=404,
                            code="github_not_found",
                        )
                    if resp.status_code != 200:
                        raise SkillImportError(
                            f"GitHub returned HTTP {resp.status_code} while downloading archive",
                            status_code=502,
                            code="github_fetch_failed",
                        )
                    async for chunk in resp.aiter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > MAX_IMPORT_DOWNLOAD_BYTES:
                            raise SkillImportError(
                                f"GitHub repository archive exceeds {MAX_IMPORT_DOWNLOAD_BYTES // (1024 * 1024)} MB download limit",
                                status_code=413,
                                code="download_too_large",
                            )
            except SkillImportError:
                raise
            except (httpx.TransportError, OutboundHostUnresolved) as exc:
                raise SkillImportError(
                    "This server can't reach GitHub; upload a zip or folder instead.",
                    status_code=502,
                    code="github_unreachable",
                ) from exc
            except OutboundURLRefused as exc:
                logger.warning("GitHub skill fetch refused by outbound policy: %s", exc)
                raise SkillImportError(
                    "This server's network policy refused the GitHub fetch.",
                    status_code=400,
                    code="outbound_refused",
                ) from exc
        finally:
            if owns_client:
                await http_client.aclose()

        canonical_url = _build_canonical_github_url(
            parsed.owner, parsed.repo, parsed.kind, ref_segments, subpath_segments
        )
        subpath = "/".join(subpath_segments) if parsed.kind == "tree" else ""
        single_file_path = "/".join(subpath_segments) if parsed.kind == "blob" else None
        return await asyncio.to_thread(
            _extract_tarball_skill,
            bytes(buf),
            source_url=canonical_url,
            subpath=subpath,
            single_file_path=single_file_path,
            fallback_name=parsed.repo,
        )
