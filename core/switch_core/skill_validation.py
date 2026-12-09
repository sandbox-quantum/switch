"""Shared validation and frontmatter helpers for Switch skills."""

from __future__ import annotations

import posixpath
import re

import yaml

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_SKILL_NAMES = frozenset({"switch"})
MAX_SKILLS = 16
MAX_SKILL_BYTES = 64 * 1024
MAX_SKILL_EXTRA_FILES = 20
MAX_SKILL_TOTAL_BYTES = 256 * 1024

_FRONTMATTER_RE = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)")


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


def validate_skill_content(value: str) -> str:
    if len(value.encode()) > MAX_SKILL_BYTES:
        raise ValueError(f"skill content must be at most {MAX_SKILL_BYTES} bytes")
    return value


def validate_skill_files(value: dict[str, str] | None) -> dict[str, str] | None:
    if value is None:
        return None
    if len(value) > MAX_SKILL_EXTRA_FILES:
        raise ValueError(
            f"skill files must contain at most {MAX_SKILL_EXTRA_FILES} extra files"
        )
    normalized_files: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if (
            not rel_path
            or rel_path.startswith("/")
            or "\\" in rel_path
            or "\x00" in rel_path
        ):
            raise ValueError(f"invalid skill file path: {rel_path!r}")
        normalized = posixpath.normpath(rel_path)
        if (
            not normalized
            or normalized in {".", ".."}
            or normalized.startswith("../")
            or normalized.startswith("/")
            or normalized.lower() == "skill.md"
        ):
            raise ValueError(f"invalid skill file path: {rel_path!r}")
        if normalized in normalized_files:
            raise ValueError(f"duplicate skill file path: {normalized!r}")
        normalized_files[normalized] = file_content
    return normalized_files


def validate_skill_total_bytes(content: str, files: dict[str, str] | None) -> None:
    total = len(content.encode())
    if files:
        total += sum(len(v.encode()) for v in files.values())
    if total > MAX_SKILL_TOTAL_BYTES:
        raise ValueError(
            f"skill total size must be at most {MAX_SKILL_TOTAL_BYTES} bytes"
        )


def extract_frontmatter_description(content: str) -> str:
    """Return the `description` from SKILL.md YAML frontmatter, or empty string."""
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return ""
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return ""
    if isinstance(parsed, dict) and isinstance(parsed.get("description"), str):
        return parsed["description"].strip()
    return ""


def render_skill_markdown(slug: str, description: str, content: str) -> str:
    """Ensure SKILL.md starts with valid YAML frontmatter whose `name` matches
    `slug` and whose `description` is populated so every provider (Claude,
    Codex, OpenCode) discovers it reliably."""
    match = _FRONTMATTER_RE.match(content)
    meta: dict[str, object] = {}
    body = content
    if match:
        try:
            parsed = yaml.safe_load(match.group(1))
            if isinstance(parsed, dict):
                meta = dict(parsed)
        except yaml.YAMLError:
            meta = {}
        body = content[match.end() :]
    meta["name"] = slug
    effective_desc = description.strip() or (
        str(meta.get("description") or "").strip() or slug
    )
    meta["description"] = effective_desc
    header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    body_clean = body.lstrip("\r\n")
    return f"---\n{header}\n---\n\n{body_clean}" if body_clean else f"---\n{header}\n---\n"
