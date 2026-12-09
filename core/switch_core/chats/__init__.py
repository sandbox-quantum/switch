"""Chats: a gateway user taking part in Switch rooms as themselves.

A person reaches a room from Switch Console through a `member` client, one per
user per tenant, linked to their gateway user by `clients.user_id`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from switch_core.db.models import Room

MEMBER_CLIENT_TYPE = "member"
# In a room's `metadata` when Switch Console created it as a chat.
CHAT_OPERATION_ID_KEY = "chat_operation_id"


def is_console_chat(room: Room) -> bool:
    """Whether Switch Console created the room as a chat."""
    return CHAT_OPERATION_ID_KEY in (room.metadata_ or {})


def people_are_members(room: Room) -> bool:
    """Whether the room's people are members of its workspace, in it through
    their member clients: a room on no messaging app, whoever made it. A room
    on one counts the accounts in its channel, a Console chat that made a
    channel there (a Slack direct chat) included."""
    return room.bridge_id is None
