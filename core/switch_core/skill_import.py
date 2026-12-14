"""DoS-safe zip archive and folder skill importer."""

from __future__ import annotations

import asyncio
import io
import posixpath
import re
import stat
import threading
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any

from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, get_skill_limits
from switch_core.skill_validation import (
    check_skill_file_collisions,
    classify_skill_file_path_issue,
    extract_frontmatter_description,
    extract_frontmatter_name,
    render_skill_markdown,
    validate_skill_description,
    validate_skill_name,
)

MAX_IMPORT_DOWNLOAD_BYTES = DEFAULT_SKILL_LIMITS.upload_max_bytes
MAX_IMPORT_DECOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB total decompressed
MAX_IMPORT_ARCHIVE_MEMBERS = 5_000
MAX_FOLDER_UPLOAD_BYTES = 512 * 1024
MAX_CONCURRENT_IMPORTS = 4

_HEADING_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
# Threading semaphore acquired on the event loop and released inside the worker
# thread's `finally` block so disconnecting/cancelled callers cannot free a slot
# while its unpack thread is still running.
_IMPORT_SLOTS = threading.Semaphore(MAX_CONCURRENT_IMPORTS)

_SKIP_REASON_LABELS: dict[str, str] = {
    "disallowed_type": "not a text or script file type skills allow",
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


def _derive_slug(raw: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", raw.strip().lower()).strip("-_")
    if not cleaned:
        cleaned = "imported-skill"
    if not cleaned[0].isalnum():
        cleaned = f"skill-{cleaned}"
    cleaned = cleaned[:64].rstrip("-_") or "imported-skill"
    if cleaned == "switch":
        cleaned = "switch-skill"
    return validate_skill_name(cleaned)


def _extract_title(content: str, fallback_slug: str) -> str:
    m = _HEADING_RE.search(content)
    if m:
        heading = m.group(1).strip()
        if heading:
            return heading[:200]
    return fallback_slug.replace("-", " ").replace("_", " ").title()


def _normalize_archive_entry_path(raw_name: str) -> str:
    cleaned = raw_name.replace("\\", "/").lstrip("/")
    if not cleaned or cleaned.endswith("/"):
        return ""
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise SkillImportError(
            "Archive contains unsafe file paths (such as '..').",
            status_code=400,
            error_code="unsafe_archive_path",
        )
    return "/".join(parts)


def _is_macos_metadata(path: str) -> bool:
    parts = path.split("/")
    return "__MACOSX" in parts or parts[-1] == ".DS_Store"


def _strip_single_wrapper_dir(
    entries: list[tuple[str, bytes]], *, always_strip_root: bool = False
) -> list[tuple[str, bytes]]:
    """Drop macOS metadata and strip a single top-level wrapper directory when appropriate."""
    filtered = [(p, d) for p, d in entries if not _is_macos_metadata(p)]
    if not filtered:
        return []
    if always_strip_root:
        stripped: list[tuple[str, bytes]] = []
        for path, data in filtered:
            if "/" in path:
                _, rest = path.split("/", 1)
                if rest:
                    stripped.append((rest, data))
        return stripped
    # Strip a single wrapper directory when there's no root SKILL.md and all
    # files sit under the same top-level folder.
    has_root_skill = any(p.casefold() == "skill.md" for p, _ in filtered)
    if has_root_skill:
        return filtered
    top_dirs = {p.split("/", 1)[0] for p, _ in filtered if "/" in p}
    all_nested = all("/" in p for p, _ in filtered)
    if all_nested and len(top_dirs) == 1:
        prefix = next(iter(top_dirs)) + "/"
        return [(p[len(prefix) :], d) for p, d in filtered if len(p) > len(prefix)]
    return filtered


def _find_candidate_skill_paths(entries: list[tuple[str, bytes]]) -> list[str]:
    candidates: list[str] = []
    for path, _ in entries:
        parts = path.split("/")
        if parts[-1].casefold() == "skill.md" and len(parts) > 1:
            folder = "/".join(parts[:-1])
            if folder not in candidates:
                candidates.append(folder)
    return sorted(candidates)[:10]


def _assemble_skill_bundle(
    entries: list[tuple[str, bytes]],
    *,
    source_kind: str,
    source_url: str | None = None,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    limits = get_skill_limits()

    main_candidates: list[tuple[str, bytes]] = []
    companion_raw: list[tuple[str, bytes]] = []
    for path, data in entries:
        if path.casefold() == "skill.md":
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
    if len(raw_main) > limits.max_skill_bytes:
        raise SkillImportError(
            f"SKILL.md is {len(raw_main) // 1024} KB. It can be up to "
            f"{limits.max_skill_bytes // 1024} KB: move some detail into another file."
        )

    skipped: list[SkippedFile] = []
    accepted: dict[str, str] = {}
    accepted_paths: list[str] = []
    seen_hidden_dirs: set[str] = set()
    total_bytes = len(raw_main)

    # Sort deterministically before enforcing count/size caps.
    for path, data in sorted(companion_raw, key=lambda item: item[0]):
        parts = path.split("/")
        # Refuse paths under a folder named SKILL.md (e.g. SKILL.md/x.md).
        if parts[0].casefold() == "skill.md":
            raise SkillImportError(
                "SKILL.md is the main file, so it can't also be a folder.",
                status_code=400,
                error_code="path_collision",
            )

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
            if code == "main_file":
                raise SkillImportError(
                    msg, status_code=400, error_code="path_collision"
                )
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

        if len(accepted) >= limits.max_extra_files:
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["too_many_files"])
            )
            continue

        if len(data) > limits.max_file_bytes or (
            total_bytes + len(data) > limits.max_total_bytes
        ):
            skipped.append(
                SkippedFile(path=path, reason=_SKIP_REASON_LABELS["too_big"])
            )
            continue

        accepted_paths.append(path)
        accepted[path] = text
        total_bytes += len(data)

    # Refuse real collisions (Unicode/case-insensitive duplicates, file beside folder).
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
        # Verify SKILL.md frontmatter renders cleanly and re-parses with name == slug.
        render_skill_markdown(slug, description, main_text)
    except ValueError as exc:
        raise SkillImportError(
            str(exc), status_code=422, error_code="invalid_skill_md"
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


def _format_upload_mb(limit_bytes: int) -> str:
    mb = limit_bytes / (1024 * 1024)
    return f"{int(mb)} MB" if mb.is_integer() else f"{mb:.1f} MB"


def _check_zip_eocd_member_count(bio: io.BytesIO, max_bytes: int) -> None:
    """Check total member count in the ZIP End of Central Directory record
    before ``zipfile.ZipFile`` parses the entire central directory."""
    try:
        endrec = zipfile._EndRecData(bio)  # type: ignore[attr-defined]
    except (OSError, zipfile.BadZipFile):
        endrec = None
    finally:
        bio.seek(0)
    if endrec is None:
        return
    total_entries = int(endrec[zipfile._ECD_ENTRIES_TOTAL])  # type: ignore[attr-defined]
    if total_entries > MAX_IMPORT_ARCHIVE_MEMBERS:
        raise SkillImportError(
            f"That zip is too big to upload (more than {_format_upload_mb(max_bytes)}, "
            f"or more than {MAX_IMPORT_ARCHIVE_MEMBERS:,} files).",
            status_code=400,
            error_code="archive_too_large",
        )


def _unpack_zip_sync(
    raw_bytes: bytes,
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    upload_limit = get_skill_limits().upload_max_bytes
    if len(raw_bytes) > upload_limit:
        raise SkillImportError(
            f"That zip is too big to upload (more than {_format_upload_mb(upload_limit)}, "
            f"or more than {MAX_IMPORT_ARCHIVE_MEMBERS:,} files).",
            status_code=400,
            error_code="archive_too_large",
        )
    bio = io.BytesIO(raw_bytes)
    _check_zip_eocd_member_count(bio, upload_limit)
    try:
        zf = zipfile.ZipFile(bio)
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
                f"That zip is too big to upload (more than {_format_upload_mb(upload_limit)}, "
                f"or more than {MAX_IMPORT_ARCHIVE_MEMBERS:,} files).",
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
                    f"That zip is too big to upload (more than {_format_upload_mb(upload_limit)}, "
                    f"or more than {MAX_IMPORT_ARCHIVE_MEMBERS:,} files).",
                    status_code=400,
                    error_code="archive_too_large",
                )
            total_decompressed += len(data)
            entries.append((norm, data))

    stripped = _strip_single_wrapper_dir(entries, always_strip_root=False)
    return _assemble_skill_bundle(
        stripped, source_kind="zip", fallback_name=fallback_name
    )


def extract_folder_upload(
    entries: list[tuple[str, bytes]],
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    upload_limit = get_skill_limits().upload_max_bytes
    total = sum(len(data) for _, data in entries)
    if total > upload_limit:
        raise SkillImportError(
            f"That folder is too big to upload (more than {_format_upload_mb(upload_limit)}).",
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


def _unpack_zip_and_release(
    raw_bytes: bytes, *, fallback_name: str
) -> ImportedSkillBundle:
    try:
        return _unpack_zip_sync(raw_bytes, fallback_name=fallback_name)
    finally:
        _IMPORT_SLOTS.release()


async def import_from_zip(
    raw_bytes: bytes, *, fallback_name: str = "imported-skill"
) -> ImportedSkillBundle:
    if not _IMPORT_SLOTS.acquire(blocking=False):
        raise SkillImportError(
            "Too many imports are running on this server. Try again in a minute.",
            status_code=429,
            error_code="import_busy",
        )
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(
            None,
            lambda: _unpack_zip_and_release(raw_bytes, fallback_name=fallback_name),
        )
    except BaseException:
        _IMPORT_SLOTS.release()
        raise
    return await fut
