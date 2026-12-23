"""The line a room is told when a skill is put on it or taken off.

Every agent in a room may start loading a skill attached to it, so the people
there are told, whoever made the change and however: a person in Switch
Console or the dashboard, or an agent through its tools. Switch posts the line
itself, after the change has committed, so it needs no live client of the
person or agent who acted.

A shared skill is named. A private one never is (nor any skill while the
workspace's sharing is off): it reaches only its owner's agents, and nobody
else in the room may learn its name from the room. Names
(the actor's and the skill's) are free text, so they are defused before they
go in, and can't mention anyone or carry a link. Edits to a skill post nothing.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from switch_core.agent_display_name import defuse_label_markup
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Room, Skill
from switch_core.tenant_context import tenant_scope

logger = logging.getLogger(__name__)


def room_skill_notice(
    *, actor: str, skill: Skill, added: bool, private: bool, for_whom: str | None
) -> str:
    """What the room is told. A shared skill is named; a `private` one (its
    owner's alone, or any skill while the workspace's sharing is off) never
    is. `for_whom` says whose agents a private skill is for, as the actor's
    side words it ("their own agents", "ada's agents"); None when the actor
    isn't its owner's, and the line says only that a private skill went."""
    who = defuse_label_markup(actor)
    if private:
        verb = "added" if added else "removed"
        whose = f" for {defuse_label_markup(for_whom)}" if for_whom else ""
        return f"🧩 {who} {verb} a private skill{whose}."
    title = defuse_label_markup(skill.title or skill.slug)
    if added:
        return f"🧩 {who} added skill “{title}” to this room; agents here get it."
    return f"🧩 {who} removed skill “{title}” from this room."


async def tell_room_skill_change(
    client_lifecycle: Any,
    room: Room,
    *,
    actor: str,
    skill: Skill,
    added: bool,
    private: bool,
    for_whom: str | None,
) -> None:
    """Post the notice in `room` as Switch (`room_skill_notice`). The change
    has committed and stands either way, so a notice that can't be posted is
    logged, not raised."""
    await post_room_notice(
        client_lifecycle,
        room,
        room_skill_notice(
            actor=actor, skill=skill, added=added, private=private, for_whom=for_whom
        ),
    )


def skill_made_private_notice(*, actor: str, skill: Skill) -> str:
    """What a room is told when a shared skill on it is made private: it was
    named there before, so it is named once more."""
    who = defuse_label_markup(actor)
    title = defuse_label_markup(skill.title or skill.slug)
    return f"🧩 {who} made “{title}” private; only {who}'s agents get it now."


def skill_deleted_notice(*, skill: Skill, private: bool) -> str:
    """What a room is told when a skill on it is deleted; a private one is
    never named."""
    if private:
        return "🧩 a private skill was removed."
    title = defuse_label_markup(skill.title or skill.slug)
    return f"🧩 “{title}” was deleted; agents here no longer get it."


async def post_room_notice(client_lifecycle: Any, room: Room, body: str) -> None:
    """Post `body` in `room` as Switch. Whatever it says of has committed and
    stands either way, so a notice that can't be posted is logged, not
    raised."""
    try:
        admin = next(
            (
                client
                for client in client_lifecycle.get_by_type("admin", room.tenant_id)
                if hasattr(client, "send_admin")
            ),
            None,
        )
    except Exception:
        logger.warning(
            "Could not find who posts in room %s to tell it of a skill change",
            room.id,
            exc_info=True,
        )
        return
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


PRIVATE_SKILL_REMOVED = "🧩 a private skill was removed."


def shared_skill_removed_notice(title: str) -> str:
    """What a room is told when a shared skill on it comes off because its
    owner left the workspace."""
    return (
        f"🧩 “{defuse_label_markup(title)}” was removed; agents here no longer get it."
    )


_PENDING = "room_skill_notices_pending"
_posting: set[asyncio.Task[None]] = set()


def tell_rooms_on_commit(session: AsyncSession, rooms: list[Room], body: str) -> None:
    """Post `body` in each of `rooms` once `session` commits, for a change
    made where no client lifecycle is at hand (a store). Nothing is posted if
    the transaction rolls back."""
    if not rooms:
        return
    sync = session.sync_session
    if _PENDING not in sync.info:
        sa_event.listen(sync, "after_commit", _on_commit)
        sa_event.listen(sync, "after_soft_rollback", _on_rollback)
    # Kept with the transaction it was queued in (the innermost savepoint,
    # if any), so a savepoint that rolls back drops what it queued.
    queued_in = sync.get_nested_transaction() or sync.get_transaction()
    sync.info.setdefault(_PENDING, []).extend(
        (
            queued_in,
            SimpleNamespace(
                id=room.id,
                tenant_id=room.tenant_id,
                transport_room_id=room.transport_room_id,
            ),
            body,
        )
        for room in rooms
    )


def _on_commit(session: Session) -> None:
    # A savepoint's release fires this too; only the outermost commit counts.
    if session.in_nested_transaction():
        return
    pending = session.info.get(_PENDING)
    if not pending:
        return
    session.info[_PENDING] = []
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_post_all([(room, body) for _, room, body in pending]))
    _posting.add(task)
    task.add_done_callback(_posting.discard)


def _on_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    pending = session.info.get(_PENDING)
    if not pending:
        return
    if previous_transaction.parent is None:
        session.info[_PENDING] = []
        return
    # A savepoint rolled back: only what was queued in it, or in a savepoint
    # inside it, goes.
    session.info[_PENDING] = [
        entry for entry in pending if not _within(entry[0], previous_transaction)
    ]


def _within(transaction: SessionTransaction | None, outer: SessionTransaction) -> bool:
    while transaction is not None:
        if transaction is outer:
            return True
        transaction = transaction.parent
    return False


async def _post_all(pending: list[tuple[Any, str]]) -> None:
    try:
        from switch_core.gateway.dependencies import get_client_lifecycle

        lifecycle = get_client_lifecycle()
    except Exception:
        logger.warning("No client lifecycle to tell rooms of a skill change")
        return
    for room, body in pending:
        await post_room_notice(lifecycle, room, body)


async def settle_room_notices() -> None:
    """Wait for the notices already being posted (tests)."""
    while _posting:
        await asyncio.gather(*list(_posting))
