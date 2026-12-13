"""Shared validation and frontmatter helpers for Switch skills."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
from typing import Any

import yaml

_logger = logging.getLogger(__name__)

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_SKILL_NAMES = frozenset({"switch"})
MAX_SKILLS = 16
MAX_SKILL_BYTES = 64 * 1024
MAX_SKILL_EXTRA_FILES = 20
MAX_SKILL_TOTAL_BYTES = 256 * 1024
MAX_SKILL_PATH_SEGMENT_BYTES = 255
MAX_SKILL_PATH_TOTAL_BYTES = 512
MAX_SKILL_DESCRIPTION_CHARS = 1024

ALLOWED_SKILL_FILE_EXTENSIONS = frozenset(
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
ALLOWED_SKILL_EXTENSIONLESS_NAMES = frozenset(
    {"LICENSE", "README", "CHANGELOG", "NOTICE", "AUTHORS"}
)
SCRIPT_SKILL_FILE_EXTENSIONS = frozenset({".sh", ".py", ".js", ".ps1"})

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_OS_INVALID_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')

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


def is_allowed_skill_file_name(basename: str) -> bool:
    """Return True if ``basename`` is on the strict skill file allowlist."""
    if "." not in basename:
        return basename.upper() in ALLOWED_SKILL_EXTENSIONLESS_NAMES
    _, ext = posixpath.splitext(basename)
    return ext.lower() in ALLOWED_SKILL_FILE_EXTENSIONS


def classify_skill_file_path_issue(
    rel_path: str, *, allow_main: bool = False
) -> tuple[str, str] | None:
    """Check a normalized relative path for hidden, OS-invalid, or disallowed type.

    Returns ``(code, message)`` or ``None`` if valid.
    """
    if rel_path.lower() == "skill.md":
        if allow_main:
            return None
        return ("main_file", "SKILL.md is the main file. Choose another name.")

    if len(rel_path.encode("utf-8")) > MAX_SKILL_PATH_TOTAL_BYTES:
        return (
            "path_too_long",
            f'"{rel_path}" is too long (max {MAX_SKILL_PATH_TOTAL_BYTES} bytes).',
        )

    segments = rel_path.split("/")
    for seg in segments:
        if not seg or seg in {".", ".."}:
            return ("invalid_path", f"invalid skill file path: {rel_path!r}")
        if len(seg.encode("utf-8")) > MAX_SKILL_PATH_SEGMENT_BYTES:
            return (
                "path_too_long",
                f'"{rel_path}" has a path component longer than {MAX_SKILL_PATH_SEGMENT_BYTES} bytes.',
            )
        if seg.startswith("."):
            return ("hidden_folder", "Names can't start with a dot (.github, .env).")
        if _OS_INVALID_CHARS_RE.search(seg) or seg.endswith((".", " ")):
            return (
                "os_invalid_name",
                "Names can't contain < > : \" | ? * or end with a dot or space.",
            )
        stem = seg.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            return (
                "os_invalid_name",
                f'"{seg}" is reserved on Windows. Choose another name.',
            )

    basename = segments[-1]
    if not is_allowed_skill_file_name(basename):
        _, ext = posixpath.splitext(basename)
        if ext.lower() in SCRIPT_SKILL_FILE_EXTENSIONS:
            return (
                "disallowed_type",
                "Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv. "
                "Scripts can't be added yet.",
            )
        return (
            "disallowed_type",
            "Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv.",
        )
    return None


def normalize_skill_file_path(
    rel_path: str, *, allow_main: bool = False, enforce_allowlist: bool = True
) -> str:
    """Validate and normalize a relative path inside a skill bundle."""
    if (
        not rel_path
        or rel_path.startswith("/")
        or "\\" in rel_path
        or "\x00" in rel_path
    ):
        raise ValueError(f"invalid skill file path: {rel_path!r}")
    if any(seg == ".." for seg in rel_path.split("/")):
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
        raise ValueError("SKILL.md is the main file. Choose another name.")
    if enforce_allowlist:
        issue = classify_skill_file_path_issue(normalized, allow_main=allow_main)
        if issue is not None:
            raise ValueError(issue[1])
    return normalized


def check_skill_file_collisions(paths: list[str]) -> None:
    """Refuse case-insensitive duplicates and file/folder prefix collisions."""
    seen_lower: dict[str, str] = {}
    folder_prefixes: dict[str, str] = {}
    for p in paths:
        lower = p.lower()
        if lower == "skill.md":
            raise ValueError("SKILL.md is the main file. Choose another name.")
        if lower in seen_lower:
            raise ValueError(
                f"There's already a file called {seen_lower[lower]}. "
                "Names can't differ only in capitals."
            )
        seen_lower[lower] = p
        parts = p.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            folder_prefixes.setdefault(prefix.lower(), prefix)

    for lower, original in seen_lower.items():
        if lower in folder_prefixes:
            raise ValueError(
                f'"{original}" is already a folder, so it can\'t also be a file.'
            )


def validate_skill_files(
    value: dict[str, str] | None,
    *,
    enforce_allowlist: bool = True,
    allowed_existing_paths: set[str] | None = None,
) -> dict[str, str] | None:
    if value is None:
        return None
    if len(value) > MAX_SKILL_EXTRA_FILES:
        raise ValueError(
            f"skill files must contain at most {MAX_SKILL_EXTRA_FILES} extra files"
        )
    existing = allowed_existing_paths or set()
    normalized_files: dict[str, str] = {}
    seen_lower: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if "\x00" in file_content:
            raise ValueError(f"binary skill file {rel_path!r} is not supported yet")
        safe_path = normalize_skill_file_path(
            rel_path, allow_main=False, enforce_allowlist=False
        )
        if enforce_allowlist and safe_path not in existing:
            normalized = normalize_skill_file_path(
                rel_path, allow_main=False, enforce_allowlist=True
            )
        else:
            normalized = safe_path
        lower = normalized.lower()
        if lower in seen_lower:
            raise ValueError(
                f"There's already a file called {seen_lower[lower]}. "
                "Names can't differ only in capitals."
            )
        seen_lower[lower] = normalized
        normalized_files[normalized] = file_content
    check_skill_file_collisions(list(normalized_files.keys()))
    return normalized_files


def compute_skill_bundle_sha256(content: str, files: dict[str, str] | None) -> str:
    """Canonical SHA-256 of SKILL.md plus sorted (path, content_sha256) pairs."""
    hasher = hashlib.sha256()
    main_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    hasher.update(f"SKILL.md\0{main_hash}\n".encode())
    for path, text in sorted((files or {}).items()):
        file_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        hasher.update(f"{path}\0{file_hash}\n".encode())
    return hasher.hexdigest()


def validate_skill_total_bytes(content: str, files: dict[str, str] | None) -> None:
    total = len(content.encode())
    if files:
        total += sum(len(v.encode()) for v in files.values())
    if total > MAX_SKILL_TOTAL_BYTES:
        raise ValueError(
            f"skill total size must be at most {MAX_SKILL_TOTAL_BYTES} bytes"
        )


def _parse_frontmatter_dict(content: str) -> dict[str, object]:
    content = content.removeprefix("\ufeff")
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
    content = content.removeprefix("\ufeff")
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
        header_lines = raw_header.splitlines() if raw_header else []
        header_lines = _set_frontmatter_key_in_place(header_lines, "name", slug)
        header_lines = _set_frontmatter_key_in_place(
            header_lines, "description", effective_desc
        )
        new_header = nl.join(header_lines)
        body = content[match.end() :].lstrip("\r\n")
        if body:
            return f"---{nl}{new_header}{nl}---{nl}{nl}{body}"
        return f"---{nl}{new_header}{nl}---{nl}"
    header = f"name: {_yaml_scalar(slug)}\ndescription: {_yaml_scalar(effective_desc)}"
    body_clean = content.lstrip("\r\n")
    return (
        f"---\n{header}\n---\n\n{body_clean}" if body_clean else f"---\n{header}\n---\n"
    )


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
