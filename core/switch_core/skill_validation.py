"""Shared validation and frontmatter helpers for Switch skills."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import threading
import unicodedata
from collections import OrderedDict
from typing import Any

import yaml

from switch_core.skill_limits import get_skill_limits

_logger = logging.getLogger(__name__)
_YAML_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_SKILL_NAMES = frozenset({"switch"})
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


def validate_skill_title(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("skill title must not contain NUL bytes")
    if _has_forbidden_title_char(value):
        raise ValueError(
            "skill title must not contain control or directional characters"
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if not any(
        ch not in _ALLOWED_TITLE_FORMAT_CHARS and not ch.isspace() for ch in cleaned
    ):
        raise ValueError("skill title must contain at least one visible character")
    max_chars = get_skill_limits().max_title_chars
    if len(cleaned) > max_chars:
        raise ValueError(f"skill title must be at most {max_chars} characters")
    return cleaned


def _refuse_lone_surrogates(value: str, what: str) -> None:
    """Half of a surrogate pair is not a character, and can't be stored as
    text: refuse it in words a person can act on, before anything tries to
    encode it."""
    if any("\ud800" <= ch <= "\udfff" for ch in value):
        raise ValueError(
            f"skill {what} contains a character that isn't valid text "
            "(half of a surrogate pair); remove it and try again"
        )


def validate_skill_description(value: str) -> str:
    if "\x00" in value:
        raise ValueError("skill description must not contain NUL bytes")
    _refuse_lone_surrogates(value, "description")
    cleaned = value.strip()
    if len(cleaned) > MAX_SKILL_DESCRIPTION_CHARS:
        raise ValueError(
            f"skill description must be at most {MAX_SKILL_DESCRIPTION_CHARS} characters"
        )
    return cleaned


def validate_skill_content(value: str, *, max_bytes: int | None = None) -> str:
    if "\x00" in value:
        raise ValueError("binary skill files are not supported yet")
    _refuse_lone_surrogates(value, "content")
    limit = max_bytes if max_bytes is not None else get_skill_limits().max_skill_bytes
    if len(value.encode()) > limit:
        raise ValueError(f"skill content must be at most {limit} bytes")
    return value


def is_executable_skill_file(rel_path: str) -> bool:
    """Return True if ``rel_path`` is a runnable script extension."""
    _, ext = posixpath.splitext(rel_path)
    return ext.lower() in SCRIPT_SKILL_FILE_EXTENSIONS


_FORBIDDEN_PATH_CODEPOINTS = frozenset({"\u00a0", "\u2028", "\u2029", "\u3164"})


_ALLOWED_TITLE_FORMAT_CHARS = frozenset({"\u200c", "\u200d"})


def _has_forbidden_title_char(text: str) -> bool:
    """Return True if ``text`` contains DEL, lone surrogates, or control/format chars (Cc/Cf/Cs),
    exempting ZWNJ (U+200C) and ZWJ (U+200D) used in emoji sequences and Persian/Indic scripts."""
    for ch in text:
        if ch in _ALLOWED_TITLE_FORMAT_CHARS:
            continue
        if ord(ch) == 0x7F or unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            return True
    return False


def _has_forbidden_unicode_char(text: str) -> bool:
    """Return True if ``text`` contains DEL, lone surrogates, Cc/Cf, or deceptive blank/line separators."""
    for ch in text:
        if (
            ord(ch) == 0x7F
            or ch in _FORBIDDEN_PATH_CODEPOINTS
            or unicodedata.category(ch) in ("Cc", "Cf", "Cs")
        ):
            return True
    return False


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
        if _has_forbidden_unicode_char(seg):
            return (
                "os_invalid_name",
                "Names can't contain hidden, directional, or control characters.",
            )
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
        or _has_forbidden_unicode_char(rel_path)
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
    unchanged_existing_files: dict[str, str] | None = None,
    max_extra_files: int | None = None,
    max_file_bytes: int | None = None,
) -> dict[str, str] | None:
    if value is None:
        return None
    limits = get_skill_limits()
    extra_cap = (
        max_extra_files if max_extra_files is not None else limits.max_extra_files
    )
    file_cap = max_file_bytes if max_file_bytes is not None else limits.max_file_bytes
    if len(value) > extra_cap:
        noun = "extra file" if extra_cap == 1 else "extra files"
        raise ValueError(f"skill files must contain at most {extra_cap} {noun}")
    existing = allowed_existing_paths or set()
    unchanged = unchanged_existing_files or {}
    normalized_files: dict[str, str] = {}
    seen: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if "\x00" in file_content:
            raise ValueError(f"binary skill file {rel_path!r} is not supported yet")
        _refuse_lone_surrogates(file_content, f"file {rel_path!r}")
        safe_path = normalize_skill_file_path(
            rel_path, allow_main=False, enforce_allowlist=False
        )
        is_unchanged_existing = (
            safe_path in unchanged and unchanged[safe_path] == file_content
        )
        if not is_unchanged_existing and len(file_content.encode("utf-8")) > file_cap:
            raise ValueError(
                f"skill file {rel_path!r} must be at most {file_cap} bytes"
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


def validate_skill_total_bytes(
    content: str,
    files: dict[str, str] | None,
    *,
    max_total_bytes: int | None = None,
) -> None:
    total = len(content.encode())
    if files:
        total += sum(len(v.encode()) for v in files.values())
    limit = (
        max_total_bytes
        if max_total_bytes is not None
        else get_skill_limits().max_total_bytes
    )
    if total > limit:
        raise ValueError(f"skill total size must be at most {limit} bytes")


def _check_frontmatter_bounds(raw_header: str) -> None:
    limits = get_skill_limits()
    if len(raw_header.encode("utf-8")) > limits.max_frontmatter_bytes:
        raise ValueError(
            f"SKILL.md frontmatter header must be at most {limits.max_frontmatter_bytes} bytes"
        )
    # Fast linear pre-check for deeply nested flow collections (`[[[[...` or `{{{{...`)
    # before PyYAML touches the input, preventing RecursionError or parser stalls.
    depth = 0
    in_single = False
    in_double = False
    escape = False
    for line in raw_header.splitlines():
        stripped = line.lstrip(" \t")
        if stripped.startswith("?") and (
            len(stripped) == 1 or stripped[1] in (" ", "\t")
        ):
            raise ValueError(
                "SKILL.md frontmatter uses an unsupported complex YAML key"
            )
        for ch in line:
            if escape:
                escape = False
                continue
            if in_double:
                if ch == "\\":
                    escape = True
                elif ch == '"':
                    in_double = False
                continue
            if in_single:
                if ch == "'":
                    in_single = False
                continue
            if ch == "#":
                break
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch in "[{":
                depth += 1
                if depth > limits.max_frontmatter_depth:
                    raise ValueError(
                        f"SKILL.md frontmatter nesting is too deep "
                        f"(maximum {limits.max_frontmatter_depth} levels)"
                    )
            elif ch in "]}" and depth > 0:
                depth -= 1


def _compose_and_verify_frontmatter(
    raw_header: str, *, expected_slug: str | None = None
) -> dict[str, str]:
    """Parse ``raw_header`` once with CSafeLoader, enforcing size, depth, mapping shape,
    no duplicate/complex keys, and optional ``expected_slug``. Returns top-level scalar strings."""
    return _verify_header(raw_header, expected_slug=expected_slug)[0]


def _verify_header(
    raw_header: str, *, expected_slug: str | None = None
) -> tuple[dict[str, str], frozenset[str]]:
    """`_compose_and_verify_frontmatter`, also giving every top-level key,
    whatever its value."""
    if not raw_header.strip():
        if expected_slug is not None:
            raise ValueError("Rendered SKILL.md frontmatter is empty")
        return {}, frozenset()
    _check_frontmatter_bounds(raw_header)
    limits = get_skill_limits()
    # Read as it stands in the file, where a line break follows its last
    # line: a `|` value there (`name: |` and the name below) ends with one,
    # as an agent reading the file sees it, so it is not taken for the bare
    # name.
    as_in_the_file = raw_header + "\n"
    try:
        for event in yaml.parse(as_in_the_file, Loader=_YAML_LOADER):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise ValueError(
                    "SKILL.md frontmatter cannot use YAML anchors or aliases"
                )
        node = yaml.compose(as_in_the_file, Loader=_YAML_LOADER)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"Invalid YAML frontmatter in SKILL.md: {exc}") from exc
    if node is None:
        if expected_slug is not None:
            raise ValueError("Rendered SKILL.md frontmatter is empty")
        return {}, frozenset()
    if (
        not isinstance(node, yaml.MappingNode)
        or node.flow_style
        or node.start_mark.column > 0
    ):
        raise ValueError("SKILL.md frontmatter must be a block-style YAML mapping")

    scalars: dict[str, str] = {}
    seen_keys: set[str] = set()
    visited: set[int] = set()
    stack: list[tuple[yaml.Node, int]] = [(node, 1)]
    while stack:
        current, cur_depth = stack.pop()
        if cur_depth > limits.max_frontmatter_depth:
            raise ValueError(
                f"SKILL.md frontmatter nesting is too deep "
                f"(maximum {limits.max_frontmatter_depth} levels)"
            )
        node_id = id(current)
        if node_id in visited:
            continue
        visited.add(node_id)
        if isinstance(current, yaml.MappingNode):
            for key_node, val_node in current.value:
                if current is node:
                    if not isinstance(key_node, yaml.ScalarNode):
                        raise ValueError(
                            "SKILL.md frontmatter keys must be plain strings"
                        )
                    key_str = str(key_node.value)
                    if key_str in seen_keys:
                        raise ValueError(
                            f"SKILL.md frontmatter has duplicate key {key_str!r}"
                        )
                    seen_keys.add(key_str)
                    if (
                        isinstance(val_node, yaml.ScalarNode)
                        and val_node.tag == "tag:yaml.org,2002:str"
                    ):
                        scalars[key_str] = str(val_node.value)
                stack.append((key_node, cur_depth + 1))
                stack.append((val_node, cur_depth + 1))
        elif isinstance(current, yaml.SequenceNode):
            for item_node in current.value:
                stack.append((item_node, cur_depth + 1))

    if expected_slug is not None and scalars.get("name") != expected_slug:
        raise ValueError(
            f"SKILL.md frontmatter name must match skill slug {expected_slug!r}"
        )
    return scalars, frozenset(seen_keys)


def _parse_frontmatter_dict(content: str) -> dict[str, str]:
    content = content.removeprefix("\ufeff")
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return {}
    raw_header = match.group(2) or ""
    if not raw_header.strip():
        return {}
    try:
        return _compose_and_verify_frontmatter(raw_header)
    except ValueError:
        return {}


def extract_frontmatter_name(content: str) -> str:
    """Return the `name` from SKILL.md YAML frontmatter, or empty string."""
    val = _parse_frontmatter_dict(content).get("name")
    return val.strip() if isinstance(val, str) else ""


def extract_frontmatter_description(content: str) -> str:
    """Return the `description` from SKILL.md YAML frontmatter, or empty string."""
    val = _parse_frontmatter_dict(content).get("description")
    return val.strip() if isinstance(val, str) else ""


# A skill reaches an agent whose owner didn't write it with only `name` and
# `description` in its header. Other keys can change what the agent may do
# while the skill is in use (Claude Code's `allowed-tools` pre-approves tools,
# `hooks` runs commands), so someone sharing a skill must not be able to set
# them on other people's agents.
_DOUBLE_QUOTED_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\0": "\\0",
    "\a": "\\a",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\v": "\\v",
    "\f": "\\f",
    "\r": "\\r",
    "\x1b": "\\e",
    "\x85": "\\N",
    "\xa0": "\\_",
    "\u2028": "\\L",
    "\u2029": "\\P",
}


def _yaml_double_quoted(value: str) -> str:
    """``value`` as a YAML double-quoted scalar, written without asking a YAML
    library anything. Every character YAML wouldn't print as it is (control
    characters, line and paragraph separators, a byte-order mark, a lone
    surrogate) is escaped, so the result is always one valid line that loads
    back as exactly ``value`` (a lone surrogate as U+FFFD), and no run of
    three dashes appears in it."""
    out = ['"']
    dashes = 0
    for ch in value:
        code = ord(ch)
        # Claude Code ends a header at the first `---` anywhere, even inside
        # a quoted value: the third `-` of a run is written escaped.
        dashes = dashes + 1 if ch == "-" else 0
        if dashes == 3:
            out.append("\\x2D")
            dashes = 0
        elif ch in _DOUBLE_QUOTED_ESCAPES:
            out.append(_DOUBLE_QUOTED_ESCAPES[ch])
        elif 0x20 <= code <= 0x7E:
            out.append(ch)
        elif 0xD800 <= code <= 0xDFFF:
            out.append("\\uFFFD")
        elif code < 0xA0 or code == 0xFEFF or 0xFFFE <= code <= 0xFFFF:
            out.append(f"\\u{code:04X}" if code > 0xFF else f"\\x{code:02X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def frontmatter_for_others(content: str, *, name: str, description: str) -> str:
    """``content`` as a skill written by someone else reaches an agent: its
    own YAML header replaced by one the server writes, holding only ``name``
    and ``description`` (from the skill's row), then the body.

    An allowlist, not a denylist, so a key no client knows about yet can't get
    through either. The header that was there is never loaded: a tag or key
    that won't construct can neither break delivery nor make this fall back to
    the body alone, where a second ``---`` block could pass for the header.
    Whatever follows the server's header is body text.
    """
    text = content.lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(text)
    body = (text[match.end() :] if match else text).lstrip("\r\n")
    # A row with no description of its own falls back to the header's, read
    # as save reads it (composed and checked, nothing constructed): only the
    # one string is taken, never the header itself.
    if not description.strip():
        try:
            description = extract_frontmatter_description(text)
        except Exception:  # noqa: BLE001 - a header that can't be read just has none
            description = ""
    header = (
        f"---\nname: {_yaml_double_quoted(name)}\n"
        f"description: {_yaml_double_quoted(description)}\n---\n"
    )
    return f"{header}\n{body}" if body else header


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
    except (yaml.YAMLError, ValueError):
        # ValueError: YAML took it for a date with no such day, or a number
        # with no digits (`2001-02-30`, `0x_`). Quoted, it is text.
        return True
    return not isinstance(parsed, str) or parsed != value


def _yaml_scalar(value: str) -> str:
    """Format a single-line YAML scalar cleanly, quoting whenever YAML would
    misparse the scalar (special chars, booleans, numbers, dates, etc.)."""
    if "---" in value:
        # Claude Code ends a header at the first `---`, even mid-line: write
        # it as the server's own header does, with the third dash escaped.
        return _yaml_double_quoted(value)
    if _needs_yaml_quoting(value):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    return value


#: A block scalar's header, `|` or `>` with an optional chomping sign and an
#: optional indentation digit, in either order. YAML puts the node's start at
#: its tag when it has one (`!!str |2`), so a tag before it is skipped.
_BLOCK_INDENT_INDICATOR = re.compile(r"(?:![^\s]*[ \t]+)?[|>][+-]?([1-9])?")


def _value_end(lines: list[str], node: yaml.Node) -> int:
    """The line after the last one `node` holds, without the blank lines
    and comments that follow it.

    A block list or mapping ends where its last item does, so that is
    followed down to the last value in it. A plain, quoted or flow value
    (a flow list or mapping too, closing bracket and all) ends exactly
    where YAML says, even when its last line starts with `#`. A `|` or `>`
    value runs on to the next key; of the lines before that, a `#` line
    indented as deep as its text is its text, and one less deep is a
    comment. How deep its text is comes from an indentation indicator
    (`|2`, `>-3`) where it has one, counted from the list or mapping it is
    in, as YAML counts it, and otherwise from its first line of text."""
    # The column of the list or mapping the value is in: the header's own
    # keys are at the margin.
    parent_column = 0
    while (
        isinstance(node, yaml.SequenceNode | yaml.MappingNode)
        and node.value
        and not node.flow_style
    ):
        parent_column = node.start_mark.column
        last = node.value[-1]
        node = last[1] if isinstance(node, yaml.MappingNode) else last
    end_mark = node.end_mark
    end: int = end_mark.line + (1 if end_mark.column > 0 else 0)
    if not (isinstance(node, yaml.ScalarNode) and node.style in ("|", ">")):
        return end
    first: int = node.start_mark.line + 1
    text = [line for line in lines[first:end] if line.strip()]
    if not text:
        return first
    indicator = _BLOCK_INDENT_INDICATOR.match(
        lines[node.start_mark.line], node.start_mark.column
    )
    if indicator and indicator.group(1):
        indent = parent_column + int(indicator.group(1))
    else:
        indent = len(text[0]) - len(text[0].lstrip())
    while end > first and (
        not lines[end - 1].strip()
        or (
            lines[end - 1].lstrip().startswith("#")
            and len(lines[end - 1]) - len(lines[end - 1].lstrip()) < indent
        )
    ):
        end -= 1
    return end


def _top_level_entries(lines: list[str]) -> list[tuple[str | None, int, int]]:
    """Each top-level entry of a header as ``(key, first line, end line)``,
    the end exclusive, read from where YAML itself puts the key and its value.

    Taken from YAML rather than from how a line looks, so that a line inside
    another key's value (a quoted string or a flow collection carried over to
    the margin, a list written at the margin) is never mistaken for a key.
    Comments and blank lines after a value, before the next key, are left
    out of it. For a header `_compose_and_verify_frontmatter` accepted
    (within the size and depth limits, with no anchors or aliases), or that
    header after one edit: the edit can put a line where YAML takes no key
    (above a `---` or a byte order mark inside the header), and that is
    refused as invalid YAML, as the verification would."""
    try:
        root = yaml.compose("\n".join(lines), Loader=_YAML_LOADER)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter in SKILL.md: {exc}") from exc
    if not isinstance(root, yaml.MappingNode):
        return []
    entries: list[tuple[str | None, int, int]] = []
    for key_node, value_node in root.value:
        start = key_node.start_mark.line
        end = max(_value_end(lines, value_node), start + 1)
        key = key_node.value if isinstance(key_node, yaml.ScalarNode) else None
        entries.append((key, start, end))
    return entries


def _set_frontmatter_key_in_place(lines: list[str], key: str, value: str) -> list[str]:
    """Replace a top-level YAML key in-place, preserving comments and key order."""
    formatted = f"{key}: {_yaml_scalar(value)}"
    entries = _top_level_entries(lines)
    for found, start, end in entries:
        if found == key:
            return [*lines[:start], formatted, *lines[end:]]
    if key == "name":
        return [formatted, *lines]
    # Insert right after `name:` if present, else at the start.
    after_name = next((end for found, _, end in entries if found == "name"), 0)
    return [*lines[:after_name], formatted, *lines[after_name:]]


def _require_room_for_delivery(header_lines: list[str], nl: str, slug: str) -> None:
    """A header saved with an empty description has the skill's name written
    in as its description when it is delivered. Refuse one that would then be
    past the header limit, rather than save a skill that is never delivered."""
    # As delivery writes it: the name line again, which may come out longer
    # (`a---b` is written quoted, its third dash escaped), then the
    # description.
    delivered_lines = _set_frontmatter_key_in_place(header_lines, "name", slug)
    delivered_lines = _set_frontmatter_key_in_place(
        delivered_lines, "description", slug
    )
    delivered = nl.join(delivered_lines)
    limit = get_skill_limits().max_frontmatter_bytes
    if len(delivered.encode("utf-8")) > limit:
        raise ValueError(
            f"SKILL.md frontmatter header must be at most {limit} bytes, with room "
            "for the description line agents are sent: with no description, "
            "it is filled in with the skill's name"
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
    _refuse_lone_surrogates(content, "content")
    _refuse_lone_surrogates(description, "description")
    content = content.removeprefix("\ufeff")
    match = _FRONTMATTER_RE.match(content)
    if match:
        nl = match.group(1)
        raw_header = match.group(2) or ""
        scalars, keys = _verify_header(raw_header)
        existing_desc = scalars.get("description", "").strip()
        if fallback_to_frontmatter:
            effective_desc = description.strip() or (existing_desc or slug)
        else:
            effective_desc = description.strip()
        header_lines = raw_header.splitlines() if raw_header else []
        # `splitlines` drops a line break that ends the header, and with it a
        # blank last line, which a `|+` value there holds as its own.
        if raw_header.endswith(("\n", "\r")):
            header_lines.append("")
        body = content[match.end() :].lstrip("\r\n")
        # Fast path: header already has canonical `name` and `description`.
        # A description that is not text (a list, a number, nothing at all)
        # reads as empty here, and a save that clears the description still
        # has to write over it. A header with no `description` key at all
        # already says nothing, so a save that clears it leaves it as it is.
        if scalars.get("name") == slug and existing_desc == effective_desc:
            kept = "description" in scalars or (
                not effective_desc and "description" not in keys
            )
            if kept:
                if not effective_desc:
                    _require_room_for_delivery(header_lines, nl, slug)
                if body:
                    return f"---{nl}{raw_header}{nl}---{nl}{nl}{body}"
                return f"---{nl}{raw_header}{nl}---{nl}"
        header_lines = _set_frontmatter_key_in_place(header_lines, "name", slug)
        header_lines = _set_frontmatter_key_in_place(
            header_lines, "description", effective_desc
        )
        new_header = nl.join(header_lines)
        _compose_and_verify_frontmatter(new_header, expected_slug=slug)
        if not effective_desc:
            _require_room_for_delivery(header_lines, nl, slug)
        if body:
            return f"---{nl}{new_header}{nl}---{nl}{nl}{body}"
        return f"---{nl}{new_header}{nl}---{nl}"
    effective_desc = description.strip() or (slug if fallback_to_frontmatter else "")
    header = f"name: {_yaml_scalar(slug)}\ndescription: {_yaml_scalar(effective_desc)}"
    _compose_and_verify_frontmatter(header, expected_slug=slug)
    body_clean = content.lstrip("\r\n")
    return (
        f"---\n{header}\n---\n\n{body_clean}" if body_clean else f"---\n{header}\n---\n"
    )


_RENDER_CACHE_MAXSIZE = 512
_RENDER_CACHE_LOCK = threading.Lock()
_RENDER_CACHE: OrderedDict[tuple[str, str, str], tuple[str | None, str | None]] = (
    OrderedDict()
)


def _render_skill_markdown_result_cached(
    slug: str, description: str, content_sha256: str, content: str
) -> tuple[str | None, str | None]:
    """Cache both successful renders and failure reasons keyed strictly by
    ``(slug, description, content_sha256)`` so raw ``content`` is never
    retained in the cache key."""
    key = (slug, description, content_sha256)
    with _RENDER_CACHE_LOCK:
        hit = _RENDER_CACHE.get(key)
        if hit is not None:
            _RENDER_CACHE.move_to_end(key)
            return hit
    try:
        result: tuple[str | None, str | None] = (
            render_skill_markdown(slug, description, content),
            None,
        )
    except Exception as exc:
        reason = str(exc).strip() or type(exc).__name__
        result = (None, reason)
    with _RENDER_CACHE_LOCK:
        _RENDER_CACHE[key] = result
        _RENDER_CACHE.move_to_end(key)
        while len(_RENDER_CACHE) > _RENDER_CACHE_MAXSIZE:
            _RENDER_CACHE.popitem(last=False)
    return result


def render_skill_markdown_cached(
    slug: str, description: str, content: str, *, content_sha256: str | None = None
) -> str:
    """Cached variant of ``render_skill_markdown`` for delivery and read paths."""
    digest = content_sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest()
    rendered, err = _render_skill_markdown_result_cached(
        slug, description, digest, content
    )
    if rendered is None:
        raise ValueError(err or "SKILL.md frontmatter could not be rendered")
    return rendered


def get_skill_delivery_warning_cached(
    slug: str, description: str, content: str, *, content_sha256: str | None = None
) -> str | None:
    """Return a human-readable warning naming the specific cause if ``content``
    cannot be rendered for delivery, or None when healthy. Cached for both good
    and bad skills."""
    digest = content_sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest()
    rendered, err = _render_skill_markdown_result_cached(
        slug, description, digest, content
    )
    if rendered is not None:
        return None
    detail = (err or "invalid YAML frontmatter").rstrip(".")
    return (
        f"This skill is skipped at delivery: {detail}. "
        "Fix the SKILL.md header and save to restore delivery."
    )


_LOGGED_BAD_SKILLS: set[tuple[str, str]] = set()
_MAX_LOGGED_BAD_SKILLS = 4096


def log_unrenderable_skill_once(
    where: str, skill_id: str, slug: str, revision_key: object, exc: BaseException
) -> None:
    """Log one line (no skill text, no traceback) at most once per skill revision."""
    key = (where, f"{skill_id}:{revision_key}")
    if key in _LOGGED_BAD_SKILLS:
        return
    if len(_LOGGED_BAD_SKILLS) >= _MAX_LOGGED_BAD_SKILLS:
        _LOGGED_BAD_SKILLS.clear()
    _LOGGED_BAD_SKILLS.add(key)
    _logger.warning(
        "Skipping unrenderable skill in %s (skill_id=%s slug=%s error=%s)",
        where,
        skill_id,
        slug,
        type(exc).__name__,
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
