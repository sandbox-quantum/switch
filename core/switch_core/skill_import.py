"""DoS-safe zip archive and folder skill importer."""

from __future__ import annotations

import asyncio
import io
import lzma
import posixpath
import re
import stat
import struct
import threading
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import IO, Any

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

_HEADING_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
# Threading semaphore acquired before reading an upload and released either on
# early abort/queued-cancellation or inside the worker thread's `finally` block
# so disconnecting/cancelled callers cannot free a slot while its unpack thread
# is still running, nor leak a slot if cancelled before the worker starts.
_IMPORT_SLOTS = threading.Semaphore(DEFAULT_SKILL_LIMITS.max_concurrent_imports)
_ACTIVE_CALLERS_LOCK = threading.Lock()
_ACTIVE_CALLERS: set[str] = set()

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
    entries: list[tuple[str, bytes]],
) -> list[tuple[str, bytes]]:
    """Drop macOS metadata and strip a single top-level wrapper directory when appropriate."""
    filtered = [(p, d) for p, d in entries if not _is_macos_metadata(p)]
    if not filtered:
        return []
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
        # Verify SKILL.md frontmatter renders cleanly and store canonical markdown.
        rendered_main = render_skill_markdown(slug, description, main_text)
    except ValueError as exc:
        raise SkillImportError(
            str(exc), status_code=422, error_code="invalid_skill_md"
        ) from exc
    title = _extract_title(rendered_main, slug)

    return ImportedSkillBundle(
        slug=slug,
        title=title,
        description=description,
        content=rendered_main,
        files=accepted,
        skipped_files=skipped,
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


def _check_zip_member_count(stream: IO[bytes], max_members: int) -> None:
    """Verify central-directory offset/size against the file and EOCD, then
    count central-directory records directly with ``struct`` (up to
    ``max_members + 1``) without trusting the archive's EOCD count or calling
    private ``zipfile`` internals."""
    try:
        stream.seek(0, io.SEEK_END)
        file_size = stream.tell()
        if file_size < 22:
            raise SkillImportError(
                "That file isn't a valid .zip archive.",
                status_code=422,
                error_code="invalid_archive",
            )
        tail_size = min(file_size, 65_557)
        stream.seek(file_size - tail_size)
        tail = stream.read(tail_size)
    except OSError as exc:
        raise SkillImportError(
            "That file isn't a valid .zip archive.",
            status_code=422,
            error_code="invalid_archive",
        ) from exc
    finally:
        stream.seek(0)

    # Find the EOCD the way CPython's zipfile._EndRecData does: try the last
    # 22 bytes first (no comment), then scan backwards verifying that the
    # declared comment length matches the remaining bytes. Refuse when no whole
    # EOCD record is found rather than falling through unchecked to zipfile.
    eocd_pos = -1
    if (
        len(tail) >= 22
        and tail[-22:-18] == b"PK\x05\x06"
        and struct.unpack_from("<H", tail, len(tail) - 2)[0] == 0
    ):
        eocd_pos = len(tail) - 22
    else:
        search_end = len(tail)
        while True:
            pos = tail.rfind(b"PK\x05\x06", 0, search_end)
            if pos == -1:
                break
            if pos + 22 <= len(tail):
                comment_len = struct.unpack_from("<H", tail, pos + 20)[0]
                if pos + 22 + comment_len == len(tail):
                    eocd_pos = pos
                    break
            search_end = pos
    if eocd_pos == -1:
        raise SkillImportError(
            "That file isn't a valid .zip archive.",
            status_code=422,
            error_code="invalid_archive",
        )
    eocd_abs = file_size - tail_size + eocd_pos
    total_entries, cd_size, cd_offset = struct.unpack_from("<HII", tail, eocd_pos + 10)

    # CPython's zipfile._EndRecData64 unconditionally inspects the 20 bytes
    # immediately preceding the classic EOCD and overwrites (total_entries,
    # cd_size, cd_offset) from the Zip64 EOCD whenever a PK\x06\x07 locator is
    # present, even if the classic EOCD does not use 0xFFFF / 0xFFFFFFFF
    # sentinels. Read directly from stream at eocd_abs - 20 so near-65535-byte
    # comments don't clip the locator out of `tail`.
    has_sentinels = (
        total_entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF
    )
    locator = b""
    if eocd_abs >= 20:
        try:
            stream.seek(eocd_abs - 20)
            locator = stream.read(20)
        except OSError as exc:
            if has_sentinels:
                raise SkillImportError(
                    "That .zip archive has an invalid central directory.",
                    status_code=422,
                    error_code="invalid_archive",
                ) from exc
        finally:
            stream.seek(0)

    if len(locator) == 20 and locator[:4] == b"PK\x06\x07":
        z64_eocd_offset = struct.unpack_from("<Q", locator, 8)[0]
        if z64_eocd_offset + 56 > eocd_abs:
            raise SkillImportError(
                "That .zip archive has an invalid central directory.",
                status_code=422,
                error_code="invalid_archive",
            )
        try:
            stream.seek(z64_eocd_offset)
            z64 = stream.read(56)
        except OSError as exc:
            raise SkillImportError(
                "That .zip archive has an invalid central directory.",
                status_code=422,
                error_code="invalid_archive",
            ) from exc
        finally:
            stream.seek(0)
        if len(z64) < 56 or z64[:4] != b"PK\x06\x06":
            raise SkillImportError(
                "That .zip archive has an invalid central directory.",
                status_code=422,
                error_code="invalid_archive",
            )
        total_entries, cd_size, cd_offset = struct.unpack_from("<QQQ", z64, 32)
        eocd_abs = z64_eocd_offset
    elif has_sentinels:
        raise SkillImportError(
            "That .zip archive has an invalid central directory.",
            status_code=422,
            error_code="invalid_archive",
        )

    if total_entries > max_members:
        raise SkillImportError(
            f"That zip has too many files to upload (more than {max_members:,} files).",
            status_code=400,
            error_code="archive_too_large",
        )
    # Verify central directory ends right at the EOCD (or Zip64 EOCD) so a
    # decoy central directory at an earlier offset cannot fool the pre-check
    # while zipfile.ZipFile reads at EOCD - cd_size.
    if cd_offset > eocd_abs or cd_offset + cd_size != eocd_abs:
        raise SkillImportError(
            "That .zip archive has an invalid central directory.",
            status_code=422,
            error_code="invalid_archive",
        )
    cd_end = cd_offset + cd_size
    try:
        stream.seek(cd_offset)
        pos = cd_offset
        count = 0
        while pos < cd_end:
            if pos + 46 > cd_end:
                raise SkillImportError(
                    "That .zip archive has an invalid central directory.",
                    status_code=422,
                    error_code="invalid_archive",
                )
            header = stream.read(46)
            if len(header) < 46 or header[:4] != b"PK\x01\x02":
                raise SkillImportError(
                    "That .zip archive has an invalid central directory.",
                    status_code=422,
                    error_code="invalid_archive",
                )
            count += 1
            if count > max_members:
                raise SkillImportError(
                    f"That zip has too many files to upload (more than {max_members:,} files).",
                    status_code=400,
                    error_code="archive_too_large",
                )
            fname_len, extra_len, comment_len = struct.unpack_from("<HHH", header, 28)
            skip = fname_len + extra_len + comment_len
            pos += 46 + skip
            if pos > cd_end:
                raise SkillImportError(
                    "That .zip archive has an invalid central directory.",
                    status_code=422,
                    error_code="invalid_archive",
                )
            stream.seek(pos)
    except OSError as exc:
        raise SkillImportError(
            "That .zip archive has an invalid central directory.",
            status_code=422,
            error_code="invalid_archive",
        ) from exc
    finally:
        stream.seek(0)


def _unpack_zip_stream_sync(
    stream: IO[bytes],
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    limits = get_skill_limits()
    upload_limit = limits.upload_max_bytes
    max_members = limits.max_import_archive_members
    max_decompressed = limits.max_import_decompressed_bytes
    stream.seek(0, io.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size > upload_limit:
        raise SkillImportError(
            f"That zip is too big to upload (more than {_format_upload_mb(upload_limit)}).",
            status_code=400,
            error_code="archive_too_large",
        )
    _check_zip_member_count(stream, max_members)
    try:
        zf = zipfile.ZipFile(stream)
    except (zipfile.BadZipFile, ValueError, struct.error) as exc:
        raise SkillImportError(
            "That file isn't a valid .zip archive.",
            status_code=422,
            error_code="invalid_archive",
        ) from exc

    entries: list[tuple[str, bytes]] = []
    total_decompressed = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > max_members:
            raise SkillImportError(
                f"That zip has too many files to upload (more than {max_members:,} files).",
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
            remaining = max_decompressed - total_decompressed
            try:
                with zf.open(info, "r") as member_stream:
                    data, exceeded = _read_bounded(member_stream, remaining)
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
            except (
                zipfile.BadZipFile,
                zlib.error,
                lzma.LZMAError,
                EOFError,
                OSError,
                ValueError,
            ) as exc:
                raise SkillImportError(
                    "That .zip archive is corrupted or unreadable.",
                    status_code=422,
                    error_code="invalid_archive",
                ) from exc
            if exceeded:
                raise SkillImportError(
                    f"That zip unpacks to more than {_format_upload_mb(max_decompressed)}.",
                    status_code=400,
                    error_code="archive_too_large",
                )
            total_decompressed += len(data)
            entries.append((norm, data))

    stripped = _strip_single_wrapper_dir(entries)
    return _assemble_skill_bundle(
        stripped, source_kind="zip", fallback_name=fallback_name
    )


def _unpack_zip_sync(
    raw_bytes: bytes,
    *,
    fallback_name: str = "imported-skill",
) -> ImportedSkillBundle:
    return _unpack_zip_stream_sync(io.BytesIO(raw_bytes), fallback_name=fallback_name)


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
    stripped = _strip_single_wrapper_dir(normalized)
    return _assemble_skill_bundle(
        stripped, source_kind="folder", fallback_name=fallback_name
    )


def acquire_import_slot(*, caller_id: str | None = None) -> None:
    """Acquire a bounded import concurrency slot (at most 1 per caller, 4 global)
    or raise HTTP 429."""
    with _ACTIVE_CALLERS_LOCK:
        if caller_id is not None and caller_id in _ACTIVE_CALLERS:
            raise SkillImportError(
                "You already have an import running. Wait for it to finish and try again.",
                status_code=429,
                error_code="import_busy",
            )
        if not _IMPORT_SLOTS.acquire(blocking=False):
            raise SkillImportError(
                "Too many imports are running on this server. Try again in a minute.",
                status_code=429,
                error_code="import_busy",
            )
        if caller_id is not None:
            _ACTIVE_CALLERS.add(caller_id)


def release_import_slot(*, caller_id: str | None = None) -> None:
    """Release an import slot acquired via ``acquire_import_slot``."""
    with _ACTIVE_CALLERS_LOCK:
        if caller_id is not None:
            _ACTIVE_CALLERS.discard(caller_id)
        _IMPORT_SLOTS.release()


async def run_in_held_import_slot[T](
    fn: Callable[[], T],
    *,
    caller_id: str | None = None,
    on_cancel_before_start: Callable[[], None] | None = None,
) -> T:
    """Run ``fn`` on a worker thread, transferring ownership of an ALREADY-HELD
    import slot. Releases the slot once — either via the done-callback if
    cancelled while queued before the worker starts, or in the worker thread's
    ``finally`` once it finishes."""
    loop = asyncio.get_running_loop()
    state_lock = threading.Lock()
    started = False
    released = False

    def _release_once(*, run_cancel_hook: bool = False) -> None:
        nonlocal released
        with state_lock:
            if released:
                return
            released = True
        try:
            if run_cancel_hook and on_cancel_before_start is not None:
                on_cancel_before_start()
        finally:
            release_import_slot(caller_id=caller_id)

    def _run_and_release() -> T:
        nonlocal started
        with state_lock:
            if released:
                raise asyncio.CancelledError
            started = True
        try:
            return fn()
        finally:
            _release_once()

    def _on_done(done_fut: asyncio.Future[T]) -> None:
        nonlocal released
        if done_fut.cancelled():
            should_release = False
            with state_lock:
                if not started and not released:
                    released = True
                    should_release = True
            if should_release:
                try:
                    if on_cancel_before_start is not None:
                        on_cancel_before_start()
                finally:
                    release_import_slot(caller_id=caller_id)

    try:
        fut = loop.run_in_executor(None, _run_and_release)
    except BaseException:
        _release_once(run_cancel_hook=True)
        raise
    fut.add_done_callback(_on_done)
    return await fut


async def import_from_zip_stream(
    stream: IO[bytes],
    *,
    fallback_name: str = "imported-skill",
    slot_held: bool = False,
    caller_id: str | None = None,
    close_stream: bool = False,
) -> ImportedSkillBundle:
    if not slot_held:
        acquire_import_slot(caller_id=caller_id)

    def _run() -> ImportedSkillBundle:
        try:
            return _unpack_zip_stream_sync(stream, fallback_name=fallback_name)
        finally:
            if close_stream:
                stream.close()

    return await run_in_held_import_slot(
        _run,
        caller_id=caller_id,
        on_cancel_before_start=stream.close if close_stream else None,
    )


async def import_from_zip(
    raw_bytes: bytes,
    *,
    fallback_name: str = "imported-skill",
    caller_id: str | None = None,
) -> ImportedSkillBundle:
    return await import_from_zip_stream(
        io.BytesIO(raw_bytes), fallback_name=fallback_name, caller_id=caller_id
    )


async def import_from_folder(
    entries: list[tuple[str, bytes]],
    *,
    fallback_name: str = "imported-skill",
    slot_held: bool = False,
    caller_id: str | None = None,
) -> ImportedSkillBundle:
    if not slot_held:
        acquire_import_slot(caller_id=caller_id)
    return await run_in_held_import_slot(
        lambda: extract_folder_upload(entries, fallback_name=fallback_name),
        caller_id=caller_id,
    )
