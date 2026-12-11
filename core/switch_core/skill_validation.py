"""Shared validation and frontmatter helpers for Switch skills."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import yaml

_logger = logging.getLogger(__name__)

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_SKILL_NAMES = frozenset({"switch"})
MAX_SKILLS = 16
MAX_SKILL_BYTES = 64 * 1024
MAX_SKILL_EXTRA_FILES = 20
MAX_SKILL_TOTAL_BYTES = 256 * 1024
MAX_SKILL_DESCRIPTION_CHARS = 1024
MAX_SKILL_FILE_PATH_CHARS = 200
MAX_SKILL_FILE_SEGMENT_BYTES = 255

# Strict allowlist for companion files (no scripts, binaries, or active web files).
ALLOWED_SKILL_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".tsv",
        ".xml",
        ".sql",
        ".graphql",
        ".gql",
        ".proto",
        ".cfg",
        ".ini",
        ".conf",
        ".rst",
        ".adoc",
        ".tex",
    }
)
ALLOWED_SKILL_EXTENSIONLESS_NAMES: frozenset[str] = frozenset(
    {"LICENSE", "README", "CHANGELOG", "NOTICE", "AUTHORS"}
)
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_OS_INVALID_SEGMENT_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')


@dataclass(frozen=True, slots=True)
class SkillDiff:
    """File-level diff counts between an existing skill bundle and a re-import."""

    changed: int
    added: int
    removed: int


def is_hidden_skill_path(rel_path: str) -> bool:
    """Return True if any segment in `rel_path` starts with a dot (e.g. `.git/`)."""
    return any(seg.startswith(".") for seg in rel_path.split("/"))


def has_os_invalid_skill_segment(rel_path: str) -> bool:
    """Return True if any segment is invalid on Windows/macOS/Linux filesystems."""
    for seg in rel_path.split("/"):
        if not seg:
            return True
        if seg.endswith((".", " ")):
            return True
        if _OS_INVALID_SEGMENT_CHARS_RE.search(seg):
            return True
        stem = seg.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            return True
    return False


def is_allowed_skill_file_path(rel_path: str) -> bool:
    """Return True iff `rel_path` matches the strict companion-file allowlist."""
    basename = posixpath.basename(rel_path)
    if not basename:
        return False
    if "." not in basename:
        return basename in ALLOWED_SKILL_EXTENSIONLESS_NAMES
    _, ext = posixpath.splitext(basename)
    return ext.lower() in ALLOWED_SKILL_FILE_EXTENSIONS


_FRONTMATTER_RE = re.compile(
    r"^---[ \t]*(\r?\n)(?:([\s\S]*?)(\r?\n))?---[ \t]*(?:\r?\n|$)"
)
_KEY_LINE_RE = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))\s*:(.*)$""")


def validate_skill_name(value: str) -> str:
    slug = value.strip()
    if not SKILL_NAME_RE.match(slug):
        raise ValueError(
            "skill name must start with a lowercase letter or digit and "
            "contain only lowercase letters, digits, '-' or '_' (max 64 chars)"
        )
    if slug in RESERVED_SKILL_NAMES:
        raise ValueError(f"skill name {slug!r} is reserved")
    return slug


def validate_skill_description(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) > MAX_SKILL_DESCRIPTION_CHARS:
        raise ValueError(
            f"skill description must be at most {MAX_SKILL_DESCRIPTION_CHARS} characters"
        )
    return cleaned


def validate_skill_content(value: str) -> str:
    if "\x00" in value:
        raise ValueError("binary skill files are not supported yet")
    if len(value.encode()) > MAX_SKILL_BYTES:
        raise ValueError(f"skill content must be at most {MAX_SKILL_BYTES} bytes")
    return value


def normalize_skill_file_path(
    rel_path: str,
    *,
    allow_main: bool = False,
    strict: bool = False,
) -> str:
    """Validate and normalize a relative path inside a skill bundle."""
    if (
        not rel_path
        or rel_path.startswith("/")
        or rel_path.endswith("/")
        or "\\" in rel_path
        or "\x00" in rel_path
    ):
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    if strict and ".." in rel_path.split("/"):
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    normalized = posixpath.normpath(rel_path)
    if (
        not normalized
        or normalized in {".", ".."}
        or normalized.startswith("../")
        or normalized.startswith("/")
    ):
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    if normalized.lower() == "skill.md":
        if allow_main:
            return "SKILL.md"
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    if strict and normalized.split("/")[0].lower() == "skill.md":
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    if strict:
        if len(normalized) > MAX_SKILL_FILE_PATH_CHARS:
            raise ValueError(
                f"skill file path must be at most {MAX_SKILL_FILE_PATH_CHARS} characters: {rel_path!r}"
            )
        if any(
            len(seg.encode("utf-8")) > MAX_SKILL_FILE_SEGMENT_BYTES
            for seg in normalized.split("/")
        ):
            raise ValueError(
                f"each path segment must be at most {MAX_SKILL_FILE_SEGMENT_BYTES} UTF-8 bytes: {rel_path!r}"
            )
        if is_hidden_skill_path(normalized):
            raise ValueError(f"hidden skill file path is not allowed: {rel_path!r}")
        if has_os_invalid_skill_segment(normalized):
            raise ValueError(
                f"skill file path contains OS-invalid characters or reserved name: {rel_path!r}"
            )
    return normalized


def _collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def check_skill_path_collisions(paths: list[str] | set[str]) -> None:
    """Refuse case/Unicode-normalization duplicates and file/folder prefix collisions (`a` beside `a/b.md`)."""
    seen: dict[str, str] = {}
    for p in paths:
        key = _collision_key(p)
        if key in seen:
            raise ValueError(
                f"case-colliding skill file paths: {seen[key]!r} and {p!r}"
            )
        seen[key] = p

    dir_prefixes: dict[str, str] = {}
    for p in paths:
        parts = p.split("/")
        for depth in range(1, len(parts)):
            prefix = _collision_key("/".join(parts[:depth]))
            dir_prefixes.setdefault(prefix, p)

    for key, orig in seen.items():
        if key in dir_prefixes:
            raise ValueError(
                f"skill file path {orig!r} collides with folder prefix of {dir_prefixes[key]!r}"
            )


def validate_skill_files(
    value: dict[str, str] | None, *, strict: bool = False
) -> dict[str, str] | None:
    if value is None:
        return None
    if len(value) > MAX_SKILL_EXTRA_FILES:
        raise ValueError(
            f"skill files must contain at most {MAX_SKILL_EXTRA_FILES} extra files"
        )
    normalized_files: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if "\x00" in file_content:
            raise ValueError(f"binary skill file {rel_path!r} is not supported yet")
        normalized = normalize_skill_file_path(
            rel_path, allow_main=False, strict=strict
        )
        if strict and not is_allowed_skill_file_path(normalized):
            raise ValueError(f"file type is not allowed in skills: {normalized!r}")
        if normalized in normalized_files:
            raise ValueError(f"duplicate skill file path: {normalized!r}")
        normalized_files[normalized] = file_content
    if strict:
        check_skill_path_collisions(list(normalized_files.keys()))
    return normalized_files


def validate_skill_files_for_update(
    new_files: dict[str, str],
    existing_files: dict[str, str],
) -> dict[str, str]:
    """Validate companion files on PATCH: unchanged existing files pass as-is so
    older skills with pre-allowlist files can still be edited, while added or
    changed files must satisfy all strict path and allowlist rules on the raw
    path sent by the client."""
    if len(new_files) > MAX_SKILL_EXTRA_FILES:
        raise ValueError(
            f"skill files must contain at most {MAX_SKILL_EXTRA_FILES} extra files"
        )
    normalized_files: dict[str, str] = {}
    changed_or_added: list[str] = []
    for raw_path, file_content in new_files.items():
        if "\x00" in file_content:
            raise ValueError(f"binary skill file {raw_path!r} is not supported yet")
        if raw_path in existing_files and existing_files[raw_path] == file_content:
            normalized = normalize_skill_file_path(
                raw_path, allow_main=False, strict=False
            )
        else:
            normalized = normalize_skill_file_path(
                raw_path, allow_main=False, strict=True
            )
            if not is_allowed_skill_file_path(normalized):
                raise ValueError(f"file type is not allowed in skills: {normalized!r}")
            changed_or_added.append(normalized)
        if normalized in normalized_files:
            raise ValueError(f"duplicate skill file path: {normalized!r}")
        normalized_files[normalized] = file_content
    if changed_or_added:
        check_skill_path_collisions(list(normalized_files.keys()))
    return normalized_files


def skill_bundle_sha256(content: str, files: dict[str, str] | None = None) -> str:
    """Canonical SHA-256 fingerprint of a skill bundle (`SKILL.md` + sorted extra files)."""
    h = hashlib.sha256()
    main_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    h.update(f"SKILL.md\0{main_hash}\n".encode())
    for path, text in sorted((files or {}).items()):
        file_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        h.update(f"{path}\0{file_hash}\n".encode())
    return h.hexdigest()


def skill_trust_content_sha256(
    *,
    slug: str,
    title: str,
    description: str,
    bundle_sha256: str,
) -> str:
    """SHA-256 fingerprint of all skill fields covered by Switch Trust checks."""
    return hashlib.sha256(
        f"{slug}\0{title}\0{description}\0{bundle_sha256}".encode()
    ).hexdigest()


def compute_skill_diff(
    old_content: str,
    old_files: dict[str, str],
    new_content: str,
    new_files: dict[str, str],
) -> SkillDiff:
    """Compute changed, added, and removed file counts between two skill bundles."""
    old_map: dict[str, str] = {
        "SKILL.md": hashlib.sha256(old_content.encode("utf-8")).hexdigest(),
        **{
            p: hashlib.sha256(t.encode("utf-8")).hexdigest()
            for p, t in old_files.items()
        },
    }
    new_map: dict[str, str] = {
        "SKILL.md": hashlib.sha256(new_content.encode("utf-8")).hexdigest(),
        **{
            p: hashlib.sha256(t.encode("utf-8")).hexdigest()
            for p, t in new_files.items()
        },
    }
    added = sum(1 for p in new_map if p not in old_map)
    removed = sum(1 for p in old_map if p not in new_map)
    changed = sum(
        1 for p, digest in new_map.items() if p in old_map and old_map[p] != digest
    )
    return SkillDiff(changed=changed, added=added, removed=removed)


def validate_skill_total_bytes(content: str, files: dict[str, str] | None) -> None:
    total = len(content.encode())
    if files:
        total += sum(len(v.encode()) for v in files.values())
    if total > MAX_SKILL_TOTAL_BYTES:
        raise ValueError(
            f"skill total size must be at most {MAX_SKILL_TOTAL_BYTES} bytes"
        )


def _parse_frontmatter_dict(content: str) -> dict[str, object]:
    if content.startswith("\ufeff"):
        content = content[1:]
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return {}
    raw_header = match.group(2) or ""
    if not raw_header.strip():
        return {}
    try:
        parsed = yaml.safe_load(raw_header)
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def extract_frontmatter_name(content: str) -> str:
    """Return the `name` from SKILL.md YAML frontmatter, or empty string."""
    val = _parse_frontmatter_dict(content).get("name")
    return val.strip() if isinstance(val, str) else ""


def extract_frontmatter_description(content: str) -> str:
    """Return the `description` from SKILL.md YAML frontmatter, or empty string."""
    val = _parse_frontmatter_dict(content).get("description")
    return val.strip() if isinstance(val, str) else ""


def _needs_yaml_quoting(value: str) -> bool:
    if (
        not value
        or "\n" in value
        or "\r" in value
        or value[0] in "-?:,[]{}#&*!|>'\"%@`"
        or ": " in value
        or " #" in value
        or value.endswith(":")
        or value != value.strip()
    ):
        return True
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return True
    return not isinstance(parsed, str) or parsed != value


def _yaml_scalar(value: str) -> str:
    """Format a single-line YAML scalar cleanly, quoting whenever YAML would
    misparse the scalar (special chars, booleans, numbers, dates, etc.)."""
    if _needs_yaml_quoting(value):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    return value


def _match_top_level_key(line: str) -> tuple[str, str] | None:
    if line.startswith((" ", "\t")):
        return None
    m = _KEY_LINE_RE.match(line)
    if not m:
        return None
    key = m.group(1) or m.group(2) or m.group(3)
    return (key, m.group(4)) if key is not None else None


def _is_unclosed_quoted_scalar(raw_val: str) -> str | None:
    """Return the opening quote char (`"` or `'`) if `raw_val` begins a
    quoted scalar that does not close on the same line, else None."""
    s = raw_val.lstrip(" \t")
    if not s or s[0] not in ('"', "'"):
        return None
    quote = s[0]
    i = 1
    while i < len(s):
        ch = s[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if quote == "'" and i + 1 < len(s) and s[i + 1] == "'":
                i += 2
                continue
            return None
        i += 1
    return quote


def _line_closes_quote(line: str, quote: str) -> bool:
    i = 0
    while i < len(line):
        ch = line[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                i += 2
                continue
            return True
        i += 1
    return False


def _set_frontmatter_key_in_place(lines: list[str], key: str, value: str) -> list[str]:
    """Replace a top-level YAML key in-place, preserving comments and key order."""
    formatted = f"{key}: {_yaml_scalar(value)}"
    out: list[str] = []
    found = False
    i = 0
    while i < len(lines):
        line = lines[i]
        matched = _match_top_level_key(line)
        if matched and matched[0] == key:
            if not found:
                out.append(formatted)
                found = True
            open_quote = _is_unclosed_quoted_scalar(matched[1])
            i += 1
            if open_quote is not None:
                # Consume continuation lines (even unindented) until the quoted scalar closes.
                while i < len(lines):
                    closed = _line_closes_quote(lines[i], open_quote)
                    i += 1
                    if closed:
                        break
            else:
                # Skip indented continuation lines belonging to this key (multiline scalar).
                while i < len(lines) and (
                    lines[i].startswith((" ", "\t")) or lines[i].strip() == ""
                ):
                    if lines[i].strip() == "":
                        # Keep blank line if next non-blank line is another top-level key/comment.
                        j = i + 1
                        while j < len(lines) and lines[j].strip() == "":
                            j += 1
                        if j >= len(lines) or not lines[j].startswith((" ", "\t")):
                            break
                    i += 1
            continue
        out.append(line)
        i += 1
    if not found:
        if key == "name":
            out.insert(0, formatted)
        else:
            # Insert right after `name:` if present, else at the start.
            insert_at = 0
            for idx, line in enumerate(out):
                matched = _match_top_level_key(line)
                if matched and matched[0] == "name":
                    insert_at = idx + 1
                    break
            out.insert(insert_at, formatted)
    return out


def render_skill_markdown(
    slug: str,
    description: str,
    content: str,
    *,
    fallback_to_frontmatter: bool = True,
) -> str:
    """Ensure SKILL.md starts with valid YAML frontmatter whose `name` matches
    `slug` and whose `description` is populated, preserving any other keys,
    key order, and YAML comments in-place."""
    if content.startswith("\ufeff"):
        content = content[1:]
    if fallback_to_frontmatter:
        effective_desc = description.strip() or (
            extract_frontmatter_description(content) or slug
        )
    else:
        effective_desc = description.strip()
    match = _FRONTMATTER_RE.match(content)
    if match:
        nl = match.group(1)
        raw_header = match.group(2) or ""
        if raw_header.strip():
            try:
                parsed = yaml.safe_load(raw_header)
            except yaml.YAMLError as exc:
                raise ValueError(
                    f"Invalid YAML frontmatter in SKILL.md: {exc}"
                ) from exc
            if parsed is not None and not isinstance(parsed, dict):
                raise ValueError("SKILL.md frontmatter must be a YAML mapping")
            if isinstance(parsed, dict):
                for key in ("name", "description"):
                    if (
                        key in parsed
                        and parsed[key] is not None
                        and not isinstance(parsed[key], str)
                    ):
                        raise ValueError(
                            f"SKILL.md frontmatter '{key}' must be a string"
                        )
        header_lines = raw_header.splitlines() if raw_header else []
        header_lines = _set_frontmatter_key_in_place(header_lines, "name", slug)
        header_lines = _set_frontmatter_key_in_place(
            header_lines, "description", effective_desc
        )
        new_header = nl.join(header_lines)
        body = content[match.end() :].lstrip("\r\n")
        rendered = (
            f"---{nl}{new_header}{nl}---{nl}{nl}{body}"
            if body
            else f"---{nl}{new_header}{nl}---{nl}"
        )
    else:
        header = (
            f"name: {_yaml_scalar(slug)}\ndescription: {_yaml_scalar(effective_desc)}"
        )
        body_clean = content.lstrip("\r\n")
        rendered = (
            f"---\n{header}\n---\n\n{body_clean}"
            if body_clean
            else f"---\n{header}\n---\n"
        )

    rendered_match = _FRONTMATTER_RE.match(rendered)
    if not rendered_match:
        raise ValueError("Rendered SKILL.md is missing valid YAML frontmatter")
    try:
        rendered_parsed = yaml.safe_load(rendered_match.group(2) or "")
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter in SKILL.md: {exc}") from exc
    if (
        not isinstance(rendered_parsed, dict)
        or not isinstance(rendered_parsed.get("name"), str)
        or not isinstance(rendered_parsed.get("description"), str)
    ):
        raise ValueError(
            "SKILL.md frontmatter must be a YAML mapping with string 'name' and 'description'"
        )
    if rendered_parsed.get("name") != slug:
        raise ValueError("SKILL.md frontmatter 'name' must match the skill slug")
    return rendered


def _clean_wire_skill(skill: dict[str, Any]) -> dict[str, Any]:
    """Normalize a wire skill entry, omitting `files` when None or empty."""
    files = skill.get("files")
    cleaned: dict[str, Any] = {
        "name": str(skill.get("name") or ""),
        "content": str(skill.get("content") or ""),
    }
    if isinstance(files, dict) and files:
        cleaned["files"] = dict(files)
    return cleaned


def merge_assignment_skills(
    base_skills: list[dict[str, Any]],
    attached_skills: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Combine template/system skills with attached Library skills, deduping by
    `name` (system/template first) and capping at `MAX_SKILLS`."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for skill in base_skills:
        name = str(skill.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        merged.append(_clean_wire_skill(skill))
    for skill in attached_skills or []:
        name = str(skill.get("name") or "")
        if not name or name in seen:
            continue
        if len(merged) >= MAX_SKILLS:
            _logger.warning(
                "Dropping attached skill %r: agent already at MAX_SKILLS (%d)",
                name,
                MAX_SKILLS,
            )
            continue
        seen.add(name)
        merged.append(_clean_wire_skill(skill))
    return merged
