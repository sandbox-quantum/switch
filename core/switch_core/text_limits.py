"""How much one stored text or JSON field may hold.

Library documents, references, packages, rooms and agents are stored as they
arrive and read back whole, by people and by every agent that connects, so
each field has a ceiling. One set of numbers serves the gateway's request
models and the agent operations, so a value one door accepts the other does
too. A value over a ceiling is refused with its size and the limit, never cut.

The ceilings sit well above what the official templates store: their longest
description is under 200 characters, their longest room or agent instructions
under 2,000, and an agent's instructions file about 33,000.

A row stored before these ceilings existed still reads, and an update that
leaves an oversize field out leaves it alone, so it can be edited down.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import AfterValidator, Field
from pydantic_core import PydanticCustomError

DESCRIPTION_MAX_CHARS = 4_000
INSTRUCTIONS_MAX_CHARS = 64_000
DOCUMENT_CONTENT_MAX_BYTES = 1_048_576
REFERENCE_VALUE_MAX_BYTES = 64 * 1024
AGENT_NAME_MAX_CHARS = 128


def json_bytes(value: Any) -> int:
    """The size of `value` as compact JSON, as it is stored."""
    return len(json.dumps(value, separators=(",", ":")).encode())


def length_refusal(field: str, value: str | None, limit: int) -> str | None:
    """Why `value` is too long for `field`, or None when it fits."""
    if value is None or len(value) <= limit:
        return None
    return f"{field} is {len(value)} characters, over the {limit}-character limit."


def bytes_refusal(field: str, size: int, limit: int) -> str | None:
    """Why `size` bytes are too many for `field`, or None when they fit."""
    if size <= limit:
        return None
    return f"{field} is {size} bytes, over the {limit}-byte limit."


def check_length(field: str, value: str | None, limit: int) -> None:
    """Raise ValueError naming `field` when `value` is over `limit` characters."""
    refusal = length_refusal(field, value, limit)
    if refusal is not None:
        raise ValueError(refusal)


def check_document_content(content: str | None) -> None:
    if content is not None:
        refusal = bytes_refusal(
            "content", len(content.encode()), DOCUMENT_CONTENT_MAX_BYTES
        )
        if refusal is not None:
            raise ValueError(refusal)


def check_reference_value(value: dict[str, Any] | None) -> None:
    if value is not None:
        refusal = bytes_refusal("value", json_bytes(value), REFERENCE_VALUE_MAX_BYTES)
        if refusal is not None:
            raise ValueError(refusal)


def _content_fits(content: str) -> str:
    refusal = bytes_refusal(
        "content", len(content.encode()), DOCUMENT_CONTENT_MAX_BYTES
    )
    if refusal is not None:
        raise PydanticCustomError("too_large", refusal)
    return content


def _value_fits(value: dict[str, Any]) -> dict[str, Any]:
    refusal = bytes_refusal("value", json_bytes(value), REFERENCE_VALUE_MAX_BYTES)
    if refusal is not None:
        raise PydanticCustomError("too_large", refusal)
    return value


Description = Annotated[str, Field(max_length=DESCRIPTION_MAX_CHARS)]
Instructions = Annotated[str, Field(max_length=INSTRUCTIONS_MAX_CHARS)]
AgentName = Annotated[str, Field(max_length=AGENT_NAME_MAX_CHARS)]
DocumentContent = Annotated[str, AfterValidator(_content_fits)]
ReferenceValue = Annotated[dict[str, Any], AfterValidator(_value_fits)]
