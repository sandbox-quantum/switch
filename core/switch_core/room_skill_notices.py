"""The line a room is told when a skill is put on it or taken off.

Every agent in a room may start loading a skill attached to it, so the people
there are told, whoever made the change and however: a person in Switch
Console or the dashboard, or an agent through its tools. Switch posts the line
itself, after the change has committed, so it needs no live client of the
person or agent who acted.

A shared skill is named. A private one never is: it reaches only its owner's
agents, and nobody else in the room may learn its name from the room. Names
(the actor's and the skill's) are free text, so they are defused before they
go in, and can't mention anyone or carry a link. Edits to a skill post nothing.
"""

from __future__ import annotations

import logging
from typing import Any

from switch_core.agent_display_name import defuse_label_markup
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Room, Skill
from switch_core.tenant_context import tenant_scope

logger = logging.getLogger(__name__)


def room_skill_notice(*, actor: str, skill: Skill, added: bool) -> str:
    """What the room is told: the skill named when it is shared, never when
    it is private."""
    who = defuse_label_markup(actor)
    if skill.read_visibility != "public":
        verb = "added" if added else "removed"
        return f"🧩 {who} {verb} a private skill for their own agents."
    title = defuse_label_markup(skill.title or skill.slug)
    if added:
        return f"🧩 {who} added skill “{title}” to this room; agents here get it."
    return f"🧩 {who} removed skill “{title}” from this room."


async def tell_room_skill_change(
    client_lifecycle: Any, room: Room, *, actor: str, skill: Skill, added: bool
) -> None:
    """Post the notice in `room` as Switch. The change has committed and
    stands either way, so a notice that can't be posted is logged, not
    raised."""
    body = room_skill_notice(actor=actor, skill=skill, added=added)
    admin = next(
        (
            client
            for client in client_lifecycle.get_by_type("admin", room.tenant_id)
            if hasattr(client, "send_admin")
        ),
        None,
    )
    if admin is None:
        logger.warning(
            "No admin client is running for tenant %s, so room %s was not told "
            "of a skill change",
            room.tenant_id,
            room.id,
        )
        return
    try:
        with tenant_scope(room.tenant_id):
            await admin.send_admin(
                room.transport_room_id,
                body,
                message_type=AdminMessageType.ROOM_CHANGE,
                thread_root_id=None,
            )
    except Exception:
        logger.warning(
            "Could not tell room %s of a skill change", room.id, exc_info=True
        )
