"""The Switch app as the way to someone's switch-buddy: a direct message to
the app becomes a direct room with the sender's buddy, and tagging the app in
a channel brings the sender's buddy into that room."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.collaboration_core import (
    CollaborationCore,
    _buddy_unavailable_notice,
)
from switch_core.bridges.collaboration.models import InboundMessage
from switch_core.telemetry.buddies import PersonsBuddy

BUDDY = PersonsBuddy(agent_id="agent-buddy", name="switch-buddy-alice")


def _msg(channel_type: str = "lobby", content: str = "hello") -> InboundMessage:
    return InboundMessage(
        channel_id="D123",
        channel_type=channel_type,  # type: ignore[arg-type]
        sender_id="U1",
        sender_name="alice",
        content=content,
        message_ref="D123:500.5",
        self_mention_token="UAPP" if channel_type != "lobby" else None,
    )


def _adapter() -> SimpleNamespace:
    notices: list[tuple[str, str, str | None]] = []

    async def admin_message(
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
    ) -> str:
        notices.append((channel_id, content, thread_root_id))
        return "D123:999.9"

    async def answer_thread(channel_id: str, ref: str) -> str:
        return ref

    return SimpleNamespace(
        admin_message=admin_message,
        answer_thread=answer_thread,
        notices=notices,
        platform_name="Slack",
        gateway_public_url="https://switch.example.com",
        slash_invite_hint=lambda _channel_id: (
            "`/invite-agent @agent-name` — the Slack slash command"
        ),
        translate_inbound=lambda text: text,
    )


def _bridge(
    adapter: SimpleNamespace,
    found: tuple[str | None, PersonsBuddy | None],
    *,
    room_agents: list[tuple[str, str, str]] | None = None,
    alias: str | None = None,
    room_owner: str | None = None,
    claimants: list[str] | None = None,
    room_gone: bool = False,
) -> SimpleNamespace:
    created: list[dict[str, Any]] = []
    unlinked: list[str] = []
    added: list[tuple[str, list[str]]] = []
    agents = {
        aid: SimpleNamespace(name=n, description=d) for aid, n, d in room_agents or []
    }

    async def senders_buddy(sender_id: str) -> tuple[str | None, PersonsBuddy | None]:
        return found

    async def member_claimants(sender_id: str) -> list[str]:
        if claimants is not None:
            return claimants
        return [] if found[0] is None else [found[0]]

    async def owner_of(room_id: str) -> str | None:
        return room_owner

    async def is_gone(room_id: str) -> bool:
        return room_gone

    async def unlink_bridge_from_room(room_id: str) -> None:
        unlinked.append(room_id)

    async def create_room_for_channel(**kwargs: Any) -> tuple[str, str]:
        created.append(kwargs)
        return ("room-1", "transport-1")

    async def add_agents_to_room(
        room_id: str, *, agent_ids: list[str], added_by_kind: str
    ) -> int:
        added.append((room_id, agent_ids))
        return 1

    async def get_agent_id_by_alias(
        session: object, room_id: str, token: str
    ) -> str | None:
        return alias

    async def get_agent_ids(session: object, room_id: str) -> list[str]:
        return list(agents)

    async def get_agent(session: object, agent_id: str) -> SimpleNamespace | None:
        return agents.get(agent_id)

    @asynccontextmanager
    async def session_factory():  # type: ignore[no-untyped-def]
        yield object()

    bridge = SimpleNamespace(
        _adapter=adapter,
        _channel_to_room={},
        _room_to_channel={},
        _room_tenants={},
        _channel_locks={},
        _mapping_stamps=0,
        _mapping_stamped={},
        _reloaded_stamp=0,
        _lobby_notice_sent={},
        _senders_buddy=senders_buddy,
        _member_claimants=member_claimants,
        _room_owner=owner_of,
        _room_is_gone=is_gone,
        _create_room_for_channel=create_room_for_channel,
        _room_service=SimpleNamespace(
            add_agents_to_room=add_agents_to_room,
            unlink_bridge_from_room=unlink_bridge_from_room,
        ),
        _room_store=SimpleNamespace(
            get_agent_id_by_alias=get_agent_id_by_alias, get_agent_ids=get_agent_ids
        ),
        _agent_store=SimpleNamespace(get=get_agent),
        _session_factory=session_factory,
        created=created,
        added=added,
        unlinked=unlinked,
    )
    for method in (
        "remove_room_mapping",
        "add_room_mapping",
        "_map",
        "_unmap",
        "_let_go_of_lobby_room",
        "_next_mapping_stamp",
        "_mapping_newer",
    ):
        setattr(
            bridge,
            method,
            getattr(CollaborationCore, method).__get__(bridge),
        )
    bridge._lobby_notice_due = lambda sender_id: CollaborationCore._lobby_notice_due(
        bridge,  # type: ignore[arg-type]
        sender_id,
    )
    bridge._buddy_notice = lambda *a, **k: CollaborationCore._buddy_notice(
        bridge,  # type: ignore[arg-type]
        *a,
        **k,
    )
    return bridge


async def test_a_direct_message_from_someone_with_a_buddy_becomes_their_room() -> None:
    bridge = _bridge(_adapter(), ("user-alice", BUDDY))

    room = await CollaborationCore._buddy_dm_room(bridge, _msg())  # type: ignore[arg-type]

    assert room == ("room-1", "transport-1")
    (made,) = bridge.created
    assert made["channel_type"] == "direct"
    assert made["agent_ids"] == ["agent-buddy"]
    # Whoever wrote owns the room, through their linked account.
    assert made["added_by_external_user_id"] == "U1"
    assert bridge._adapter.notices == []


async def test_a_direct_message_already_bound_to_the_senders_room_goes_there() -> None:
    bridge = _bridge(_adapter(), ("user-alice", BUDDY), room_owner="user-alice")
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    room = await CollaborationCore._buddy_dm_room(bridge, _msg())  # type: ignore[arg-type]

    assert room == ("room-9", "transport-9")
    assert bridge.created == []
    assert bridge.unlinked == []


async def test_a_chat_whose_room_owner_unlinked_it_is_let_go_of() -> None:
    """Their room's agents no longer reach the chat either: unlinking (or
    leaving the workspace) ends Switch's use of it."""
    bridge = _bridge(_adapter(), (None, None), room_owner="user-alice")
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    assert await CollaborationCore._buddy_dm_room(bridge, _msg()) is None  # type: ignore[arg-type]

    (notice,) = bridge._adapter.notices
    assert "isn't linked to a Switch account" in notice[1]
    assert bridge.unlinked == ["room-9"]
    assert "D123" not in bridge._channel_to_room
    assert "room-9" not in bridge._room_to_channel


async def test_a_chat_several_members_linked_keeps_its_owners_room_unreached() -> None:
    """Its owner may still be the one writing, so the room stays theirs; but
    whoever it is can't be told apart, so it isn't reached."""
    bridge = _bridge(
        _adapter(),
        (None, None),
        room_owner="user-alice",
        claimants=["user-alice", "user-bob"],
    )
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    assert await CollaborationCore._buddy_dm_room(bridge, _msg()) is None  # type: ignore[arg-type]

    assert bridge._channel_to_room["D123"] == ("room-9", "transport-9")
    assert bridge.unlinked == []
    assert bridge.created == []


async def test_a_chat_whose_room_is_gone_gets_a_new_one() -> None:
    bridge = _bridge(_adapter(), ("user-alice", BUDDY), room_gone=True)
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    room = await CollaborationCore._buddy_dm_room(bridge, _msg())  # type: ignore[arg-type]

    assert bridge.unlinked == []
    assert "room-9" not in bridge._room_to_channel
    assert room == ("room-1", "transport-1")


@pytest.mark.parametrize("owner", [None, "user-bob"])
async def test_a_chat_bound_to_a_room_not_the_senders_is_let_go_of(
    owner: str | None,
) -> None:
    bridge = _bridge(_adapter(), ("user-alice", BUDDY), room_owner=owner)
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    room = await CollaborationCore._buddy_dm_room(bridge, _msg())  # type: ignore[arg-type]

    assert bridge.unlinked == ["room-9"]
    assert room == ("room-1", "transport-1")
    (made,) = bridge.created
    assert made["agent_ids"] == ["agent-buddy"]
    assert ("room-9", "transport-9") not in bridge._room_to_channel


async def test_a_chat_let_go_of_by_someone_without_a_buddy_tells_them_so() -> None:
    bridge = _bridge(_adapter(), ("user-alice", None), room_owner="user-bob")
    bridge.add_room_mapping("room-9", "transport-9", "D123", "tenant-1")

    assert await CollaborationCore._buddy_dm_room(bridge, _msg()) is None  # type: ignore[arg-type]

    assert bridge.unlinked == ["room-9"]
    assert "D123" not in bridge._channel_to_room
    (notice,) = bridge._adapter.notices
    assert "isn't linked to a Switch account" not in notice[1]
    assert bridge.created == []


async def test_someone_not_linked_is_told_how_to_link_once() -> None:
    bridge = _bridge(_adapter(), (None, None))

    assert await CollaborationCore._buddy_dm_room(bridge, _msg()) is None  # type: ignore[arg-type]
    assert await CollaborationCore._buddy_dm_room(bridge, _msg()) is None  # type: ignore[arg-type]

    (notice,) = bridge._adapter.notices
    assert "isn't linked to a Switch account" in notice[1]
    assert "https://switch.example.com/settings/messaging-apps" in notice[1]
    assert "Agents in this channel" not in notice[1]
    assert bridge.created == []


async def test_tagging_the_app_brings_the_senders_buddy_into_the_room() -> None:
    bridge = _bridge(
        _adapter(),
        ("user-alice", BUDDY),
        room_agents=[("agent-rel", "release-bot", "Cuts releases")],
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> what changed?"), "room-1"
    )

    assert target == "switch-buddy-alice"
    assert bridge.added == [("room-1", ["agent-buddy"])]
    assert bridge._adapter.notices == []


async def test_a_buddy_already_in_the_room_is_not_added_again() -> None:
    bridge = _bridge(
        _adapter(),
        ("user-alice", BUDDY),
        room_agents=[("agent-buddy", "switch-buddy-alice", "")],
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> hi"), "room-1"
    )

    assert target == "switch-buddy-alice"
    assert bridge.added == []


async def test_the_apps_alias_still_wins() -> None:
    bridge = _bridge(
        _adapter(),
        ("user-alice", BUDDY),
        room_agents=[("agent-rel", "release-bot", "")],
        alias="agent-rel",
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> hi"), "room-1"
    )

    assert target == "release-bot"
    assert bridge.added == []


async def test_naming_an_agent_too_reaches_that_agent() -> None:
    bridge = _bridge(
        _adapter(),
        ("user-alice", BUDDY),
        room_agents=[("agent-rel", "release-bot", "")],
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> @release-bot ship it"), "room-1"
    )

    assert target is None
    assert bridge.added == []
    assert bridge._adapter.notices == []


@pytest.mark.parametrize("sender", [("user-alice", None), (None, None)])
async def test_someone_without_a_buddy_reaches_the_rooms_only_agent(
    sender: tuple[str | None, None],
) -> None:
    bridge = _bridge(
        _adapter(),
        sender,
        room_agents=[("agent-rel", "release-bot", "Cuts releases")],
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> hi"), "room-1"
    )

    assert target == "release-bot"
    assert bridge.added == []
    assert bridge._adapter.notices == []


async def test_someone_without_a_buddy_is_told_which_agents_are_here() -> None:
    bridge = _bridge(
        _adapter(),
        ("user-alice", None),
        room_agents=[
            ("agent-rel", "release-bot", "Cuts releases"),
            ("agent-doc", "doc-bot", "Writes docs"),
        ],
    )

    target = await CollaborationCore._self_mention_to_buddy(  # type: ignore[arg-type]
        bridge, _msg("channel_public", "<@UAPP> hi"), "room-1"
    )

    assert target is None
    (notice,) = bridge._adapter.notices
    assert "you don't have one yet" in notice[1]
    assert "• @release-bot: Cuts releases" in notice[1]
    assert "`/invite-agent @agent-name`" in notice[1]


def test_without_a_public_address_the_links_are_named_in_words() -> None:
    text = _buddy_unavailable_notice(
        sender_name="bob",
        platform="Discord",
        linked=False,
        gateway_public_url=None,
        channel_agents=[],
        invite_command="`!invite-agent @agent-name`",
    )
    assert "this Discord account isn't linked" in text
    assert "Link this account in Switch" in text
    assert "](" not in text
    assert "No agents are in this channel yet" in text
