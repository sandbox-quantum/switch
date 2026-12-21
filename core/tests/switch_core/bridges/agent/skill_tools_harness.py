"""What a test needs to call an agent's skill tools as an agent would.

The tools take who is calling from the call context and reach the database
through the operations protocol, so a test stands in for both: a protocol that
holds only what the tools read, and rows for the turn a call is made from.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations.callctx import CallerSession
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.clients.admin_messages import PLATFORM_MARKER
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    Client,
    Message,
    Room,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore


class RecordingNotifier:
    """Stands in for the notifier that tells agents their skills changed, and
    keeps what it was told."""

    def __init__(self) -> None:
        self.changed: list[list[str]] = []
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        del session, tenant_id
        self.changed.append(list(agent_ids))
        return {aid: 2 for aid in agent_ids}

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        del tenant_id
        self.nudged.append(dict(revisions))


class FakeProtocol:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        skills_on: bool = True,
        dashboard_base_url: str | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.config = SimpleNamespace(
            feature_flags={"skills": skills_on},
            dashboard_base_url=dashboard_base_url,
        )
        self.agent_store = AgentStore()
        self.room_store = RoomStore()
        self.telemetry = None
        # Switch's own poster, for the notices the room tools post: none runs
        # here, so nothing is posted.
        self.client_lifecycle = SimpleNamespace(get_by_type=lambda *_: [])
        # The room rule the agent core applies on an agent's behalf.
        core = object.__new__(AgentCore)
        core.session_factory = session_factory  # type: ignore[attr-defined]
        core.agent_store = self.agent_store  # type: ignore[attr-defined]
        core.room_store = self.room_store  # type: ignore[attr-defined]
        core.user_store = UserStore()  # type: ignore[attr-defined]
        self._core = core

    async def require_room_skills_action(self, *args: Any, **kwargs: Any) -> Room:
        return await self._core.require_room_skills_action(*args, **kwargs)


async def add_member_client(session: AsyncSession, user: User) -> str:
    """A chat account for `user`, and the id its messages are sent under."""
    mxid = f"@member-{user.name}-{secrets.token_hex(3)}:test"
    session.add(
        Client(
            type="member",
            transport_user_id=mxid,
            display_name=user.name,
            user_id=user.id,
        )
    )
    await session.flush()
    return mxid


async def add_platform_client(session: AsyncSession) -> str:
    """The account Switch itself posts under, and the id its messages are sent
    under."""
    mxid = f"@switch-{secrets.token_hex(3)}:test"
    session.add(Client(type="admin", transport_user_id=mxid, display_name="Switch"))
    await session.flush()
    return mxid


async def add_room_message(
    session: AsyncSession,
    room_id: str,
    sender: str,
    *,
    on_behalf_of: User | None = None,
    spoken_by: Agent | None = None,
) -> str:
    """A message in the room, and its id. `on_behalf_of` marks one Switch
    posted for that person, and `spoken_by` one it posted for that agent of
    theirs."""
    event_id = f"$evt-{secrets.token_hex(6)}"
    content: dict[str, object] = {"msgtype": "m.text", "body": "manage skills"}
    if on_behalf_of is not None:
        speaks_for = {"user_id": on_behalf_of.id, "name": on_behalf_of.name}
        if spoken_by is not None:
            speaks_for["agent_id"] = spoken_by.id
        content[PLATFORM_MARKER] = {"on_behalf_of": speaks_for}
    await MessageStore().create(
        session,
        Message(
            room_id=room_id,
            transport_event_id=event_id,
            sender_id=sender,
            event_type="m.room.message",
            msgtype="m.text",
            body="manage skills",
            content=content,
        ),
        [],
    )
    return event_id


async def add_turn_under_way(
    session: AsyncSession,
    *,
    agent_id: str,
    session_id: str,
    room_id: str,
    message_id: str | None,
    turn_id: str = "turn-1",
    status: str = "running",
    updated_at: datetime | None = None,
) -> None:
    """A turn the agent's host has reported and not finished, answering
    `message_id` (None for a turn no message started). `updated_at` backdates
    it, for a turn left unchanged."""
    session.add(
        AgentSessionActivityItem(
            tenant_id=require_tenant_id(),
            agent_id=agent_id,
            session_id=session_id,
            turn_id=turn_id,
            item_id="turn",
            kind="turn",
            revision=1,
            status=status,
            title="",
            text="",
            room_id=room_id,
            message_id=message_id,
            delivery=None,
            occurred_at=datetime.now(UTC),
        )
    )
    await session.flush()
    if updated_at is not None:
        await session.execute(
            update(AgentSessionActivityItem)
            .where(
                AgentSessionActivityItem.agent_id == agent_id,
                AgentSessionActivityItem.session_id == session_id,
                AgentSessionActivityItem.turn_id == turn_id,
            )
            .values(updated_at=updated_at)
        )
        await session.flush()


async def add_message_sent_into_turn(
    session: AsyncSession,
    *,
    agent_id: str,
    session_id: str,
    room_id: str,
    message_id: str,
    turn_id: str = "turn-1",
) -> None:
    """A message that reached the agent while the turn was under way, and
    became part of it."""
    session.add(
        AgentSessionActivityItem(
            tenant_id=require_tenant_id(),
            agent_id=agent_id,
            session_id=session_id,
            turn_id=turn_id,
            item_id=f"sent-in-{secrets.token_hex(3)}",
            kind="user-message",
            revision=1,
            status="completed",
            title="",
            text="manage skills",
            room_id=room_id,
            message_id=message_id,
            delivery="steered",
            occurred_at=datetime.now(UTC),
        )
    )
    await session.flush()


def caller_session(session_id: str, room_id: str) -> CallerSession:
    """The session a call is made from, on a host that runs the agent itself."""
    return CallerSession(
        id=session_id,
        host_id="host-1",
        epoch="e1",
        room_id=room_id,
        placed_by_controller=False,
    )
