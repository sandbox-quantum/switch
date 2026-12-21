"""What a plugin says about itself when it is registered, and the limits on
what a room's item may carry."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from switch_core.text_limits import INSTRUCTIONS_MAX_CHARS

SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
# A plugin's own id for an item: no spaces, nothing a URL path would need
# escaped beyond what the plugin chose.
REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
REQUIRED_ACCESSES = ("read", "write")
NAME_MAX_CHARS = 80
TITLE_MAX_CHARS = 200
BASE_URL_MAX_CHARS = 2048
ITEM_TYPES_MAX = 20
ACCESSES_MAX = 10
SUMMARY_MAX_BYTES = 4096


class PluginError(ValueError):
    """A refusal, reported to a person as `{"detail": {"code", "message"}}`
    and to an agent as its message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ItemType:
    name: str
    instructions: str
    accesses: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "instructions": self.instructions,
            "accesses": list(self.accesses),
        }


def _invalid(message: str) -> PluginError:
    return PluginError(422, "INVALID_PLUGIN", message)


def require_slug(value: str, what: str) -> str:
    if not SLUG_PATTERN.fullmatch(value):
        raise _invalid(
            f"{what} {value!r} is not a slug: a lowercase letter, then up to 39 "
            "lowercase letters, digits or hyphens."
        )
    return value


def require_name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > NAME_MAX_CHARS:
        raise _invalid(f"A plugin's name is 1 to {NAME_MAX_CHARS} characters.")
    return name


def require_base_url(value: str) -> str:
    """An http(s) address with a host and no credentials, query or fragment."""
    if len(value) > BASE_URL_MAX_CHARS:
        raise _invalid(f"A base URL is at most {BASE_URL_MAX_CHARS} characters.")
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise _invalid(
            f"{value!r} is not a base URL: http:// or https://, a host, and no "
            "credentials, query or fragment."
        )
    return value


def item_types_of(raw: list[dict[str, Any]]) -> list[ItemType]:
    """The item types a plugin keeps, checked: each named by a slug, once,
    with instructions for agents and the accesses a pass can grant, read and
    write among them."""
    if not raw:
        raise _invalid("A plugin keeps at least one type of item.")
    if len(raw) > ITEM_TYPES_MAX:
        raise _invalid(f"A plugin keeps at most {ITEM_TYPES_MAX} types of item.")
    types: list[ItemType] = []
    for entry in raw:
        name = entry.get("name")
        instructions = entry.get("instructions")
        accesses = entry.get("accesses")
        if not isinstance(name, str):
            raise _invalid("Each item type has a `name`.")
        require_slug(name, "Item type")
        if any(existing.name == name for existing in types):
            raise _invalid(f"Item type {name!r} is listed twice.")
        if not isinstance(instructions, str):
            raise _invalid(f"Item type {name!r} has no `instructions`.")
        if len(instructions) > INSTRUCTIONS_MAX_CHARS:
            raise _invalid(
                f"Item type {name!r} has instructions longer than "
                f"{INSTRUCTIONS_MAX_CHARS:,} characters."
            )
        if not isinstance(accesses, list) or not all(
            isinstance(access, str) for access in accesses
        ):
            raise _invalid(f"Item type {name!r} lists its `accesses` as strings.")
        if len(accesses) > ACCESSES_MAX:
            raise _invalid(
                f"Item type {name!r} lists more than {ACCESSES_MAX} accesses."
            )
        for access in accesses:
            require_slug(access, f"Access of item type {name!r}")
        if len(set(accesses)) != len(accesses):
            raise _invalid(f"Item type {name!r} lists an access twice.")
        missing = [access for access in REQUIRED_ACCESSES if access not in accesses]
        if missing:
            raise _invalid(
                f"Item type {name!r} does not list {', '.join(missing)} among its "
                "accesses; every type lists read and write."
            )
        types.append(
            ItemType(name=name, instructions=instructions, accesses=tuple(accesses))
        )
    return types


def stored_item_types(stored: list[dict[str, Any]]) -> list[ItemType]:
    """The item types as `plugins.item_types` holds them, checked at
    registration."""
    return [
        ItemType(
            name=entry["name"],
            instructions=entry["instructions"],
            accesses=tuple(entry["accesses"]),
        )
        for entry in stored
    ]


def require_title(value: str) -> str:
    title = value.strip()
    if not title or len(title) > TITLE_MAX_CHARS:
        raise PluginError(
            422,
            "INVALID_ITEM",
            f"An item's title is 1 to {TITLE_MAX_CHARS} characters.",
        )
    return title


def require_ref(value: str) -> str:
    if not REF_PATTERN.fullmatch(value):
        raise PluginError(
            422,
            "INVALID_ITEM",
            "An item's ref is 1 to 200 letters, digits, '.', '_', ':' or '-', "
            "starting with a letter or digit.",
        )
    return value


def require_summary(value: dict[str, Any]) -> dict[str, Any]:
    """`value`, when it is an object of at most `SUMMARY_MAX_BYTES` as
    compact JSON."""
    size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())
    if size > SUMMARY_MAX_BYTES:
        raise PluginError(
            413,
            "SUMMARY_TOO_LARGE",
            f"An item's summary is at most {SUMMARY_MAX_BYTES:,} bytes of JSON; "
            f"this one is {size:,}. Keep the content in the plugin.",
        )
    return value
