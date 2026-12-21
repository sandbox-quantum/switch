"""`create_room` hands a room kind on to be refused (a room of a kind is made
only by its app's action; `test_chats_room_kind.py` holds the refusal), and
an agent sees the kind on a room."""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations.definitions import create_room
from switch_core.bridges.agent.protocol.agent_core import _describe_room
from switch_core.chats import ROOM_KIND_KEY
from switch_core.db.models import Room
from switch_core.room_service import RoomCreateConfig, RoomCreateResult


@pytest.fixture
def asked(env):
    """What `create_room` asked the protocol for, by keyword."""
    protocol = env["protocol"]
    seen: list[dict[str, Any]] = []

    async def create_moderation_room(**kwargs: Any) -> RoomCreateResult:
        seen.append(kwargs)
        return await protocol.room_service.create_room(
            RoomCreateConfig(
                name=kwargs["name"],
                description=kwargs["description"],
                agent_names=kwargs["agent_names"],
            )
        )

    protocol.create_moderation_room = create_moderation_room
    token = set_call_context(
        CallContext(agent_id=env["agent_id"], session_key=None, session=None)
    )
    yield seen
    reset_call_context(token)


@pytest.mark.asyncio
async def test_a_room_kind_is_handed_on_to_be_refused(asked) -> None:
    await create_room(
        name="for the app",
        description="",
        agent_names=["claude-code.alice"],
        room_kind="lab-app",
    )
    assert asked[0]["room_kind"] == "lab-app"


@pytest.mark.asyncio
async def test_an_ordinary_room_is_asked_for_with_no_kind(asked) -> None:
    await create_room(
        name="ordinary", description="", agent_names=["claude-code.alice"]
    )
    assert asked[0]["room_kind"] is None


@pytest.mark.asyncio
async def test_a_kind_that_is_not_a_slug_is_refused(asked) -> None:
    with pytest.raises(ValueError, match="lowercase slug"):
        await create_room(
            name="bad",
            description="",
            agent_names=["claude-code.alice"],
            room_kind="Not A Slug",
        )
    assert asked == []


def _room(metadata: dict[str, Any] | None) -> Room:
    return Room(
        id="r1",
        name="room",
        description="",
        transport_room_id="t1",
        metadata_=metadata,
    )


def test_an_agent_sees_the_kind_of_a_room_for_a_client_app() -> None:
    kinds = [
        _describe_room(_room({ROOM_KIND_KEY: "lab-app"})).room_kind,
        _describe_room(_room({"created_by_kind": "agent"})).room_kind,
        _describe_room(_room(None)).room_kind,
    ]
    assert kinds == ["lab-app", None, None]
