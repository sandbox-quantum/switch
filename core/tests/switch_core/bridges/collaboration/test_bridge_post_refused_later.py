"""A post the platform took and later said it never delivered is told to its
room.

WhatsApp accepts a send and reports a failure afterwards, in a status update.
The adapter reports it (`report_post_refused`), and the bridge finds the room
message the post carried, by its first post or any further part of a split
one, waiting a while for the record when the report beats the send's
settling. The room is told once for each message, however often it is
reported and on whichever process, under the message and addressed to the
agent that wrote it. Nothing is posted to the platform in its place.

Against real Postgres for the message map, the message rows and the
receipts; the platform and the admin client that posts the notice are faked.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundPostRefused
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    RELAY_FAILED_ABOUT_KEY,
    AdminMessageType,
)
from switch_core.db.models import (
    BridgeMessageMap,
    Client,
    CollaborationBridge,
    Message,
    MessagingEventReceipt,
    Room,
)
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.message_store import MessageStore
from tests.switch_core.bridges.collaboration.dummy_platform.adapter import (
    DummyChatAdapter,
    DummyChatConnectionConfig,
)

CHAT = "15550001111"
AGENT = "@switch-agent-scout:test"
REASON = "the person hasn't written in the last 24 hours."


@dataclass
class _World:
    session_factory: async_sessionmaker[AsyncSession]
    bridge_id: str
    tenant_id: str
    room_id: str
    transport_room_id: str


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    """A bridge holding a room for CHAT, with scout's message `$long` posted
    in three parts (`wamid.1`, then `wamid.2` and `wamid.3`) and its message
    `$short` posted whole as `wamid.9`."""
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        session.add(bridge_client)
        await session.flush()
        bridge = CollaborationBridge(
            type="whatsapp",
            display_name="WhatsApp",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        room = Room(
            transport_room_id=f"!refused-{uuid.uuid4().hex[:8]}:test",
            name="refused",
            description="refused",
            bridge_id=bridge.id,
            external_channel_id=CHAT,
        )
        session.add(room)
        await session.flush()
        for event_id in ("$long", "$short"):
            await MessageStore().create(
                session,
                Message(
                    room_id=room.id,
                    transport_event_id=event_id,
                    sender_id=AGENT,
                    sender_name="scout",
                    event_type="m.room.message",
                    msgtype="m.text",
                    body=event_id,
                    content={"msgtype": "m.text", "body": event_id},
                ),
                [],
            )
        session.add_all(
            [
                BridgeMessageMap(
                    bridge_id=bridge.id,
                    external_channel_id=CHAT,
                    transport_event_id="$long",
                    external_post_id="wamid.1",
                    further_post_ids=["wamid.2", "wamid.3"],
                ),
                BridgeMessageMap(
                    bridge_id=bridge.id,
                    external_channel_id=CHAT,
                    transport_event_id="$short",
                    external_post_id="wamid.9",
                ),
            ]
        )
        await session.commit()
        return _World(
            session_factory, bridge.id, room.tenant_id, room.id, room.transport_room_id
        )


class _Adapter:
    platform_name = "WhatsApp"

    def __init__(self) -> None:
        self.posted: list[str] = []

    def escape_label_for_body(self, label: str) -> str:
        return label

    async def admin_message(self, channel_id: str, content: str, *_a: Any) -> str:
        self.posted.append(content)
        return "posted"


def _core(world: _World, told: list[dict[str, Any]]) -> CollaborationCore:
    """A process holding the bridge; several share the database, and `told`."""
    core = CollaborationCore.__new__(CollaborationCore)
    core._bridge_id = world.bridge_id
    core._bridge_type = "whatsapp"
    core._bridge_tenant_id = world.tenant_id
    core._session_factory = world.session_factory
    core._bridge_message_map_store = BridgeMessageMapStore()
    core._message_store = MessageStore()
    core._channel_to_room = {CHAT: (world.room_id, world.transport_room_id)}
    core._room_tenants = {world.room_id: world.tenant_id}
    core._adapter = _Adapter()  # type: ignore[assignment]
    admin = object.__new__(SystemActor)

    async def send_admin(room_id: str, body: str, **kwargs: Any) -> str:
        told.append({"room_id": room_id, "body": body, **kwargs})
        return f"$notice-{len(told)}"

    admin.send_admin = send_admin  # type: ignore[method-assign]
    core._client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_type=lambda client_type, tenant_id: (
            [admin] if (client_type, tenant_id) == ("admin", world.tenant_id) else []
        )
    )

    async def agent_id_of(tenant_id: str, transport_user_id: str) -> str | None:
        return "agent-scout" if transport_user_id == AGENT else None

    core._agent_id_of = agent_id_of  # type: ignore[method-assign]
    return core


def _refused(ref: str, channel_id: str | None = CHAT) -> InboundPostRefused:
    return InboundPostRefused(channel_id=channel_id, message_ref=ref, reason=REASON)


@pytest.fixture
def short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collaboration_core, "_POST_REFUSED_MAP_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(collaboration_core, "_POST_REFUSED_MAP_POLL_SECONDS", 0.02)


async def _receipts(world: _World) -> list[MessagingEventReceipt]:
    async with world.session_factory() as session:
        return list(
            (await session.execute(select(MessagingEventReceipt))).scalars().all()
        )


async def test_the_room_is_told_once_addressed_to_the_agent(world: _World) -> None:
    told: list[dict[str, Any]] = []
    core = _core(world, told)

    await core._handle_post_refused(_refused("wamid.9"))

    (notice,) = told
    assert notice["room_id"] == world.transport_room_id
    assert notice["message_type"] is AdminMessageType.RELAY_FAILED
    assert notice["thread_root_id"] == "$short"
    assert notice["body"] == (
        "⚠️ scout's message didn't reach WhatsApp after all, so people there "
        f"can't see it: {REASON} Until someone writes there again, Switch "
        "won't repeat this notice."
    )
    assert notice["extra_content"][RELAY_FAILED_ABOUT_KEY] == "agent-scout"
    assert notice["extra_content"][AUTO_REPLY_FLAG] is True
    # Nothing stands in for it on the platform.
    assert core._adapter.posted == []  # type: ignore[attr-defined]
    (receipt,) = await _receipts(world)
    assert receipt.external_event_id == f"{world.bridge_id}\x1fpost_refused\x1f$short"
    assert receipt.handled_at is not None


async def test_a_report_made_again_is_not_told_again(world: _World) -> None:
    """Another process, which has told nothing itself, hears the platform's
    retry."""
    told: list[dict[str, Any]] = []

    await _core(world, told)._handle_post_refused(_refused("wamid.9"))
    await _core(world, told)._handle_post_refused(_refused("wamid.9"))

    assert len(told) == 1


async def test_a_report_naming_no_channel_goes_by_the_posts_record(
    world: _World,
) -> None:
    """WhatsApp can name the person by phone number alone, which only the
    process that heard them can turn into their chat."""
    told: list[dict[str, Any]] = []

    await _core(world, told)._handle_post_refused(_refused("wamid.9", None))

    (notice,) = told
    assert notice["thread_root_id"] == "$short"


async def test_a_notice_that_could_not_be_posted_is_posted_on_the_next_report(
    world: _World,
) -> None:
    told: list[dict[str, Any]] = []
    starting = _core(world, told)
    starting._client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_type=lambda client_type, tenant_id: []
    )

    await starting._handle_post_refused(_refused("wamid.9"))
    assert told == []
    assert await _receipts(world) == []

    await _core(world, told)._handle_post_refused(_refused("wamid.9"))
    (notice,) = told
    assert notice["thread_root_id"] == "$short"
    (receipt,) = await _receipts(world)
    assert receipt.handled_at is not None


async def test_a_failure_while_telling_gives_the_report_back(world: _World) -> None:
    told: list[dict[str, Any]] = []
    failing = _core(world, told)

    async def agent_id_of(tenant_id: str, transport_user_id: str) -> str | None:
        raise RuntimeError("the database went away")

    failing._agent_id_of = agent_id_of  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await failing._handle_post_refused(_refused("wamid.9"))
    assert await _receipts(world) == []

    await _core(world, told)._handle_post_refused(_refused("wamid.9"))
    assert len(told) == 1


async def test_a_post_taken_since_does_not_unblock_the_next_late_refusal(
    world: _World,
) -> None:
    """Outside WhatsApp's 24-hour window every send is taken and then
    refused, so a post being taken says nothing about the next one. Told for
    each, an agent answering the notice would be told again about its answer."""
    told: list[dict[str, Any]] = []
    core = _core(world, told)

    await core._handle_post_refused(_refused("wamid.9"))
    core._relay_got_through(CHAT, "post", "wamid.taken")
    await core._handle_post_refused(_refused("wamid.1"))

    assert [t["thread_root_id"] for t in told] == ["$short"]


async def test_after_the_person_writes_a_late_refusal_is_told_again(
    world: _World,
) -> None:
    told: list[dict[str, Any]] = []
    core = _core(world, told)

    await core._handle_post_refused(_refused("wamid.9"))
    core._heard_from(CHAT)
    await core._handle_post_refused(_refused("wamid.1"))

    assert [t["thread_root_id"] for t in told] == ["$short", "$long"]


async def test_a_later_part_finds_its_message_and_says_part_of(
    world: _World,
) -> None:
    told: list[dict[str, Any]] = []

    await _core(world, told)._handle_post_refused(_refused("wamid.3"))

    (notice,) = told
    assert notice["thread_root_id"] == "$long"
    assert notice["body"].startswith(
        "⚠️ Part of scout's message didn't reach WhatsApp after all"
    )


async def test_several_parts_failing_tell_the_room_once(world: _World) -> None:
    told: list[dict[str, Any]] = []

    for ref in ("wamid.1", "wamid.2", "wamid.3"):
        await _core(world, told)._handle_post_refused(_refused(ref))

    assert [t["thread_root_id"] for t in told] == ["$long"]


async def test_a_report_before_the_send_is_recorded_waits_for_it(
    world: _World, short_wait: None
) -> None:
    told: list[dict[str, Any]] = []
    core = _core(world, told)
    async with world.session_factory() as session:
        await MessageStore().create(
            session,
            Message(
                room_id=world.room_id,
                transport_event_id="$racing",
                sender_id=AGENT,
                sender_name="scout",
                event_type="m.room.message",
                msgtype="m.text",
                body="racing",
                content={"msgtype": "m.text", "body": "racing"},
            ),
            [],
        )
        await session.commit()

    handling = asyncio.create_task(core._handle_post_refused(_refused("wamid.new")))
    await asyncio.sleep(0.05)
    assert told == []
    async with world.session_factory() as session:
        session.add(
            BridgeMessageMap(
                bridge_id=world.bridge_id,
                external_channel_id=CHAT,
                transport_event_id="$racing",
                external_post_id="wamid.new",
            )
        )
        await session.commit()
    await handling

    assert [t["thread_root_id"] for t in told] == ["$racing"]


async def test_a_post_never_recorded_is_logged_as_an_error(
    world: _World, short_wait: None, caplog: pytest.LogCaptureFixture
) -> None:
    told: list[dict[str, Any]] = []

    with caplog.at_level(logging.ERROR):
        await _core(world, told)._handle_post_refused(_refused("wamid.unknown"))

    assert told == []
    assert await _receipts(world) == []
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "wamid.unknown" in error.getMessage()
    assert "no room message was recorded" in error.getMessage()


async def test_a_post_recorded_in_another_channel_is_not_told(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    told: list[dict[str, Any]] = []

    with caplog.at_level(logging.ERROR):
        await _core(world, told)._handle_post_refused(
            _refused("wamid.9", channel_id="15559990000")
        )

    assert told == []
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def _dummy() -> DummyChatAdapter:
    return DummyChatAdapter(config=DummyChatConnectionConfig(api_token="t"))


async def test_an_adapter_hands_the_report_to_its_handler() -> None:
    adapter = _dummy()
    reported: list[InboundPostRefused] = []

    async def handler(event: InboundPostRefused) -> None:
        reported.append(event)

    adapter.set_post_refused_handler(handler)
    await adapter.report_post_refused("chat-1", "wamid.1", reason=REASON)

    assert reported == [
        InboundPostRefused(channel_id="chat-1", message_ref="wamid.1", reason=REASON)
    ]


async def test_with_no_handler_a_report_is_logged_as_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        await _dummy().report_post_refused("chat-1", "wamid.1", reason=REASON)

    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "wamid.1" in error.getMessage()
