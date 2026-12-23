"""Property tests for `session.contract-strict-no-provider-leak`: every session
v1 wire frame refuses unknown keys and payloads exceeding `MAX_EVENT_BYTES`."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from switch_core.sessions.contract import (
    MAX_EVENT_BYTES,
    parse_host_event,
)

_KNOWN_KEYS = frozenset(
    {
        "contractVersion",
        "eventId",
        "sessionId",
        "epoch",
        "hostSequence",
        "occurredAt",
        "body",
        "type",
        "turnId",
        "status",
        "commandId",
        "item",
        "itemId",
        "revision",
        "kind",
        "subagent",
        "title",
        "text",
        "attachments",
        "origin",
        "delivery",
        "usage",
        "errorKind",
    }
)

_EXTRA_KEY = st.text(
    alphabet=st.characters(categories=("Ll", "Lu", "Nd"), include_characters="_"),
    min_size=1,
    max_size=24,
).filter(lambda k: k not in _KNOWN_KEYS)


def _base_turn_event() -> dict[str, object]:
    return {
        "contractVersion": 1,
        "eventId": "event-1",
        "sessionId": "session-1",
        "epoch": "epoch-1",
        "hostSequence": 1,
        "occurredAt": "2026-01-01T00:00:00Z",
        "body": {
            "type": "turn.upsert",
            "turnId": "turn-1",
            "status": "running",
            "commandId": "cmd-1",
        },
    }


def _base_item_event() -> dict[str, object]:
    return {
        "contractVersion": 1,
        "eventId": "event-2",
        "sessionId": "session-1",
        "epoch": "epoch-1",
        "hostSequence": 2,
        "occurredAt": "2026-01-01T00:00:00Z",
        "body": {
            "type": "item.upsert",
            "item": {
                "itemId": "item-1",
                "turnId": "turn-1",
                "revision": 1,
                "kind": "user-message",
                "status": "completed",
                "title": "",
                "text": "hello",
                "attachments": [],
                "origin": None,
                "delivery": "steered",
            },
        },
    }


def test_base_frames_are_valid_before_mutation() -> None:
    """Guard against vacuous rejection tests: both base frames must validate."""
    assert parse_host_event(_base_turn_event()).event_id == "event-1"
    assert parse_host_event(_base_item_event()).event_id == "event-2"


@pytest.mark.property("session.contract-strict-no-provider-leak")
@given(
    extra_key=_EXTRA_KEY,
    extra_val=st.one_of(st.text(max_size=40), st.integers(), st.booleans(), st.none()),
    where=st.sampled_from(["envelope", "turn_body", "item"]),
)
def test_unknown_provider_keys_are_always_rejected(
    extra_key: str, extra_val: object, where: str
) -> None:
    if where == "envelope":
        payload = _base_turn_event()
        parse_host_event(payload)
        payload[extra_key] = extra_val
    elif where == "turn_body":
        payload = _base_turn_event()
        parse_host_event(payload)
        body = dict(payload["body"])  # type: ignore[arg-type]
        body[extra_key] = extra_val
        payload["body"] = body
    else:
        payload = _base_item_event()
        parse_host_event(payload)
        body = dict(payload["body"])  # type: ignore[arg-type]
        item = dict(body["item"])
        item[extra_key] = extra_val
        body["item"] = item
        payload["body"] = body

    with pytest.raises(ValidationError) as exc_info:
        parse_host_event(payload)
    assert any(err["type"] == "extra_forbidden" for err in exc_info.value.errors())


@pytest.mark.property("session.contract-strict-no-provider-leak")
@given(extra_bytes=st.integers(min_value=1, max_value=4096))
def test_payloads_exceeding_max_event_bytes_are_always_rejected(
    extra_bytes: int,
) -> None:
    payload = _base_item_event()
    parse_host_event(payload)
    body = dict(payload["body"])  # type: ignore[arg-type]
    item = dict(body["item"])
    item["text"] = "x" * (MAX_EVENT_BYTES + extra_bytes)
    body["item"] = item
    payload["body"] = body

    with pytest.raises(ValueError, match="PAYLOAD_TOO_LARGE"):
        parse_host_event(payload)
