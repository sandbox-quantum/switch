"""Shared validation and frontmatter helpers for Switch skills."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import unicodedata
from typing import Any

import yaml

from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, get_skill_limits

_logger = logging.getLogger(__name__)

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_SKILL_NAMES = frozenset({"switch"})
MAX_SKILLS = DEFAULT_SKILL_LIMITS.max_skills_per_agent
MAX_SKILL_BYTES = DEFAULT_SKILL_LIMITS.max_skill_bytes
MAX_SKILL_FILE_BYTES = DEFAULT_SKILL_LIMITS.max_file_bytes
MAX_SKILL_EXTRA_FILES = DEFAULT_SKILL_LIMITS.max_extra_files
MAX_SKILL_TOTAL_BYTES = DEFAULT_SKILL_LIMITS.max_total_bytes
MAX_SKILL_PATH_SEGMENT_BYTES = 255
MAX_SKILL_PATH_TOTAL_BYTES = 512
MAX_SKILL_DESCRIPTION_CHARS = 1024

SCRIPT_SKILL_FILE_EXTENSIONS = frozenset({".sh", ".py", ".js", ".ps1"})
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
        *SCRIPT_SKILL_FILE_EXTENSIONS,
    }
)
ALLOWED_SKILL_EXTENSIONLESS_NAMES = frozenset(
    {"LICENSE", "README", "CHANGELOG", "NOTICE", "AUTHORS"}
)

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
    limit = get_skill_limits().max_skill_bytes
    if len(value.encode()) > limit:
        raise ValueError(f"skill content must be at most {limit} bytes")
    return value


def is_allowed_skill_file_name(basename: str) -> bool:
    """Return True if ``basename`` is on the strict skill file allowlist."""
    if "." not in basename:
        return basename.upper() in ALLOWED_SKILL_EXTENSIONLESS_NAMES
    _, ext = posixpath.splitext(basename)
    return ext.lower() in ALLOWED_SKILL_FILE_EXTENSIONS


def _path_collision_key(path: str) -> str:
    """Normalize a relative path for case- and Unicode-insensitive collision checks."""
    return unicodedata.normalize("NFC", path).casefold()


def classify_skill_file_path_issue(
    rel_path: str, *, allow_main: bool = False
) -> tuple[str, str] | None:
    """Check a normalized relative path for hidden, OS-invalid, or disallowed type.

    Returns ``(code, message)`` or ``None`` if valid.
    """
    if rel_path.casefold() == "skill.md":
        if allow_main:
            return None
        return ("main_file", "SKILL.md is the main file. Choose another name.")

    if rel_path.split("/", 1)[0].casefold() == "skill.md":
        return (
            "main_file",
            "SKILL.md is the main file, so it can't also be a folder.",
        )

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
        return (
            "disallowed_type",
            "Skills can only hold text and script files, such as .md, .txt, .json, .yaml, .sh or .py.",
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
    if normalized.casefold() == "skill.md":
        if allow_main:
            return "SKILL.md"
        raise ValueError("SKILL.md is the main file. Choose another name.")
    if normalized.split("/", 1)[0].casefold() == "skill.md":
        raise ValueError("SKILL.md is the main file, so it can't also be a folder.")
    if enforce_allowlist:
        issue = classify_skill_file_path_issue(normalized, allow_main=allow_main)
        if issue is not None:
            raise ValueError(issue[1])
    return normalized


def check_skill_file_collisions(paths: list[str]) -> None:
    """Refuse Unicode/case-insensitive duplicates and file/folder prefix collisions."""
    seen: dict[str, str] = {}
    folder_prefixes: dict[str, str] = {}
    for p in paths:
        key = _path_collision_key(p)
        if key == "skill.md":
            raise ValueError("SKILL.md is the main file. Choose another name.")
        if key.startswith("skill.md/"):
            raise ValueError("SKILL.md is the main file, so it can't also be a folder.")
        if key in seen:
            raise ValueError(
                f"There's already a file called {seen[key]}. "
                "Names can't differ only in capitals or accents."
            )
        seen[key] = p
        parts = p.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            folder_prefixes.setdefault(_path_collision_key(prefix), prefix)

    for key, original in seen.items():
        if key in folder_prefixes:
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
    limits = get_skill_limits()
    if len(value) > limits.max_extra_files:
        raise ValueError(
            f"skill files must contain at most {limits.max_extra_files} extra files"
        )
    existing = allowed_existing_paths or set()
    normalized_files: dict[str, str] = {}
    seen: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if "\x00" in file_content:
            raise ValueError(f"binary skill file {rel_path!r} is not supported yet")
        if len(file_content.encode("utf-8")) > limits.max_file_bytes:
            raise ValueError(
                f"skill file {rel_path!r} must be at most {limits.max_file_bytes} bytes"
            )
        safe_path = normalize_skill_file_path(
            rel_path, allow_main=False, enforce_allowlist=False
        )
        if enforce_allowlist and safe_path not in existing:
            normalized = normalize_skill_file_path(
                rel_path, allow_main=False, enforce_allowlist=True
            )
        else:
            normalized = safe_path
        key = _path_collision_key(normalized)
        if key in seen:
            raise ValueError(
                f"There's already a file called {seen[key]}. "
                "Names can't differ only in capitals or accents."
            )
        seen[key] = normalized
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
    limit = get_skill_limits().max_total_bytes
    if total > limit:
        raise ValueError(f"skill total size must be at most {limit} bytes")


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


def _verify_frontmatter_header(
    raw_header: str, *, expected_slug: str | None = None
) -> None:
    """Verify `raw_header` is a clean YAML block mapping without complex or duplicate keys."""
    if not raw_header.strip():
        if expected_slug is not None:
            raise ValueError("Rendered SKILL.md frontmatter is empty")
        return
    for line in raw_header.splitlines():
        if line.lstrip(" \t").startswith("?") and (
            len(line.lstrip(" \t")) == 1 or line.lstrip(" \t")[1] in (" ", "\t")
        ):
            raise ValueError(
                "SKILL.md frontmatter uses an unsupported complex YAML key"
            )
    try:
        node = yaml.compose(raw_header)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter in SKILL.md: {exc}") from exc
    if node is not None:
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("SKILL.md frontmatter must be a YAML mapping")
        seen_keys: set[str] = set()
        for key_node, _val_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise ValueError("SKILL.md frontmatter keys must be plain strings")
            key_str = str(key_node.value)
            if key_str in seen_keys:
                raise ValueError(f"SKILL.md frontmatter has duplicate key {key_str!r}")
            seen_keys.add(key_str)
    try:
        parsed = yaml.safe_load(raw_header)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter in SKILL.md: {exc}") from exc
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError("SKILL.md frontmatter must be a YAML mapping")
    if expected_slug is not None:
        if not isinstance(parsed, dict) or parsed.get("name") != expected_slug:
            raise ValueError(
                f"SKILL.md frontmatter name must match skill slug {expected_slug!r}"
            )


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
        _verify_frontmatter_header(raw_header)
        header_lines = raw_header.splitlines() if raw_header else []
        header_lines = _set_frontmatter_key_in_place(header_lines, "name", slug)
        header_lines = _set_frontmatter_key_in_place(
            header_lines, "description", effective_desc
        )
        new_header = nl.join(header_lines)
        _verify_frontmatter_header(new_header, expected_slug=slug)
        body = content[match.end() :].lstrip("\r\n")
        if body:
            return f"---{nl}{new_header}{nl}---{nl}{nl}{body}"
        return f"---{nl}{new_header}{nl}---{nl}"
    header = f"name: {_yaml_scalar(slug)}\ndescription: {_yaml_scalar(effective_desc)}"
    _verify_frontmatter_header(header, expected_slug=slug)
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
    max_skills = get_skill_limits().max_skills_per_agent
    for skill in attached_skills or []:
        name = str(skill.get("name") or "")
        if not name or name in seen:
            continue
        if len(merged) >= max_skills:
            _logger.warning(
                "Dropping attached skill %r: agent already at max_skills_per_agent (%d)",
                name,
                max_skills,
            )
            continue
        seen.add(name)
        merged.append(_clean_wire_skill(skill))
    return merged
