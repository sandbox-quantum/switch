"""How a recorded room row reads to an agent: one entry of `read_context`.

Shared by `read_context` and the room context handed over with a message
an agent is asked (`room_context.py`), so a message reads the same however
the agent comes to see it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from switch_core.attachments import parse_attachment_group
from switch_core.bridges.agent.protocol.message_events import removed_by
from switch_core.clients.admin_messages import PLATFORM_MARKER as _PLATFORM_MARKER
from switch_core.clients.admin_messages import (
    platform_on_behalf_of,
    platform_replies_in_channel,
)
from switch_core.db.models import Message, MessageAttachment
from switch_core.events import COMMAND_EVENT_TYPE, CommandEvent, typed_command
from switch_core.messages.recorded_types import MEMBERSHIP_EVENT_TYPE


def epoch_ms(when: Any) -> int | None:
    """A stored timestamp as epoch milliseconds, which is what agents read."""
    if not isinstance(when, datetime):
        return None
    return int(when.timestamp() * 1000)


def coalesce_attachment_groups(
    rows: list[Message], attachments: dict[str, list[MessageAttachment]]
) -> tuple[list[Message], dict[str, list[MessageAttachment]]]:
    """Put a multi-file message back together.

    A message carrying several files is sent as one event per file sharing a
    group marker, because the bus has no event that holds more than one. Each
    of those events is recorded on its own row, so history has to reassemble
    them the same way a live receiver does — otherwise a two-file post reads
    back as two posts, the second captioned with a filename.

    The lowest index present leads: it carries the caption and the id the
    sender was handed, and it stays the lead when a later part is missing. A
    group split by the window edge is coalesced from the parts inside it, so a
    page can return fewer entries than rows it read.
    """
    members: dict[str, list[tuple[int, Message]]] = {}
    for row in rows:
        group = parse_attachment_group(row.content or {})
        if group is not None:
            members.setdefault(group[0], []).append((group[1], row))
    if not members:
        return rows, attachments

    merged = dict(attachments)
    absorbed: set[str] = set()
    for parts in members.values():
        parts.sort(key=lambda part: part[0])
        lead = parts[0][1]
        merged[lead.id] = [
            attachment for _, row in parts for attachment in attachments.get(row.id, [])
        ]
        absorbed.update(row.id for _, row in parts[1:])
    return [row for row in rows if row.id not in absorbed], merged


def timeline_entry(
    message: Message,
    attachments: list[MessageAttachment],
    sender_kinds: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build the agent-facing entry for a recorded row.

    An arrival is stored with no body — how it reads is this function's to
    decide, not the writer's — so the sentence is composed here and can be
    changed without rewriting history. A command is stored with no body
    too, and reads as what was typed.

    ``sender_kinds`` is an optional pre-resolved map of sender mxid to
    kind ("user", "agent", "platform"). When absent, ``sender_kind`` is
    read from the message content: "platform" for a PLATFORM_MARKER, else
    None.
    """
    name = message.sender_name or message.sender_id
    sender_kind = (sender_kinds or {}).get(message.sender_id)
    if sender_kind is None and _PLATFORM_MARKER in (message.content or {}):
        sender_kind = "platform"
    if message.event_type == MEMBERSHIP_EVENT_TYPE:
        content = message.content or {}
        if content.get("membership") == "leave":
            remover = removed_by(content)
            return {
                "id": message.transport_event_id,
                "kind": "room_leave",
                "sender": message.sender_id,
                "sender_name": name,
                "body": (
                    f"{name} was removed from the room by {remover}"
                    if remover
                    else f"{name} left the room"
                ),
                "timestamp": epoch_ms(message.sent_at),
                "attachments": [],
            }
        return {
            "id": message.transport_event_id,
            "kind": "room_join",
            "sender": message.sender_id,
            "sender_name": name,
            "body": f"{name} joined the room",
            "timestamp": epoch_ms(message.sent_at),
            "attachments": [],
        }
    entry: dict[str, Any] = {
        "id": message.transport_event_id,
        "kind": "message",
        "sender": message.sender_id,
        "sender_name": name,
        "body": message.body,
        "timestamp": epoch_ms(message.sent_at),
        "attachments": [
            {
                "filename": attachment.filename,
                "mimetype": attachment.mimetype or "",
                "size": attachment.size or 0,
                "mxc": attachment.uri,
                "msgtype": message.msgtype,
            }
            for attachment in attachments
        ],
    }
    if message.event_type == COMMAND_EVENT_TYPE:
        command = CommandEvent.model_validate(message.content)
        entry["body"] = typed_command(command.command, command.args)
    if sender_kind is not None:
        entry["sender_kind"] = sender_kind
    person = platform_on_behalf_of(message.content or {})
    if person is not None:
        entry["on_behalf_of"] = person.name
    return entry


def thread_of(message: Message) -> str:
    """A threaded reply belongs to its root; anything else is its own root.

    A platform message flagged reply_in_channel (a template's kickoff
    text, threaded under its headline only to keep the channel tidy) is
    read as its own root, so an agent catching up sees the work it starts
    at the top level and answers there.
    """
    if platform_replies_in_channel(message.content or {}):
        return message.transport_event_id
    return message.thread_root_event_id or message.transport_event_id
