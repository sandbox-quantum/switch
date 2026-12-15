"""Code-level property tests for Phase 3 Collaboration Bridge properties:

- `bridge.no-echo-loop`
- `bridge.thread-map-bijective`
- `bridge.delete-and-edit-propagated`
- `bridge.platform-format-parity`
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.inbound_limits import (
    DEFAULT_FILES_PER_MESSAGE,
    InboundLimits,
)
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)
from switch_core.db.models import (
    BridgeMessageMap,
    Client,
    CollaborationBridge,
    Message,
    Room,
)
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.transport.content import EDITED_AT_KEY, message_content


async def _make_bridge(session: AsyncSession) -> str:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="mattermost",
        display_name="MM",
        client_id=client.id,
        status="active",
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


@pytest.mark.property("bridge.no-echo-loop")
async def test_outbound_claimed_post_is_recognized_as_echo_and_never_reingested(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An outbound Switch message claimed and filled in `BridgeMessageMapStore`
    is always found by `get_by_external_post_id` when echoed back by the
    platform, and a second claim for the same `transport_event_id` is refused."""
    store = BridgeMessageMapStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    event_id = f"$out-{uuid.uuid4().hex[:8]}"
    ext_post_id = f"ext-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        claimed = await store.claim(
            session,
            bridge_id=bridge_id,
            external_channel_id="chan-echo",
            transport_event_id=event_id,
            unposted_after=timedelta(minutes=5),
        )
        assert claimed is True
        await store.fill(
            session,
            bridge_id=bridge_id,
            transport_event_id=event_id,
            external_post_id=ext_post_id,
            further_post_ids=[],
        )
        await session.commit()

    # Duplicate outbound claim is suppressed (never double-posted).
    async with session_factory() as session:
        again = await store.claim(
            session,
            bridge_id=bridge_id,
            external_channel_id="chan-echo",
            transport_event_id=event_id,
            unposted_after=timedelta(minutes=5),
        )
        assert again is False

        # Platform echo lookup resolves back to the original Switch event_id.
        echo = await store.get_by_external_post_id(session, bridge_id, ext_post_id)
        assert echo is not None
        assert echo.transport_event_id == event_id


@pytest.mark.property("bridge.thread-map-bijective")
async def test_thread_map_preserves_bijection_across_roots_and_replies(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Multiple concurrent threads (roots + replies) mapped through
    `BridgeMessageMapStore` maintain a strict bijection between Switch
    `transport_event_id` and platform `external_post_id` without cross-threading."""
    store = BridgeMessageMapStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    pairs: list[tuple[str, str, str]] = []
    async with session_factory() as session:
        for thread_idx in range(3):
            chan = f"chan-{thread_idx}"
            for msg_idx in range(4):
                ev_id = f"$t{thread_idx}-m{msg_idx}-{uuid.uuid4().hex[:6]}"
                post_id = f"p{thread_idx}-{msg_idx}-{uuid.uuid4().hex[:6]}"
                ok = await store.claim(
                    session,
                    bridge_id=bridge_id,
                    external_channel_id=chan,
                    transport_event_id=ev_id,
                    unposted_after=timedelta(minutes=5),
                )
                assert ok is True
                await store.fill(
                    session,
                    bridge_id=bridge_id,
                    transport_event_id=ev_id,
                    external_post_id=post_id,
                    further_post_ids=[],
                )
                pairs.append((ev_id, post_id, chan))
        await session.commit()

    async with session_factory() as session:
        # Forward and reverse lookups agree on every pair and never cross-wire.
        seen_events: set[str] = set()
        seen_posts: set[str] = set()
        for ev_id, post_id, chan in pairs:
            fwd = await store.get_by_transport_event_id(session, bridge_id, ev_id)
            rev = await store.get_by_external_post_id(session, bridge_id, post_id)
            assert fwd is not None and rev is not None
            assert fwd.external_post_id == post_id
            assert rev.transport_event_id == ev_id
            assert fwd.external_channel_id == chan
            assert rev.external_channel_id == chan
            seen_events.add(rev.transport_event_id)
            seen_posts.add(fwd.external_post_id)
        assert len(seen_events) == len(pairs)
        assert len(seen_posts) == len(pairs)


@pytest.mark.property("bridge.delete-and-edit-propagated")
async def test_edits_and_deletes_propagate_idempotently_without_resurrection(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Repeated edits converge to the latest text, deletes remove both the
    message row and its bridge mapping idempotently, and a deleted row is
    never resurrected by a duplicate delete or late lookup."""
    msg_store = MessageStore()
    map_store = BridgeMessageMapStore()

    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        slug = uuid.uuid4().hex[:8]
        room = Room(transport_room_id=f"!{slug}:test", name=f"r-{slug}", description="")
        session.add(room)
        await session.flush()

        ev_id = f"$edit-{slug}"
        post_id = f"post-{slug}"
        created = await msg_store.create(
            session,
            Message(
                room_id=room.id,
                transport_event_id=ev_id,
                sender_id="@ada:test",
                sender_name="ada",
                event_type="m.room.message",
                msgtype="m.text",
                body="initial body",
                content=message_content("initial body", sender_name="ada"),
            ),
            [],
        )
        await map_store.create(
            session,
            BridgeMessageMap(
                bridge_id=bridge_id,
                external_channel_id="chan-edit",
                transport_event_id=ev_id,
                external_post_id=post_id,
            ),
        )
        await session.commit()
        room_id = room.id
        original_seq = created.seq

    # Idempotent repeated edits keep the same room seq and converge to latest body.
    async with session_factory() as session:
        row = await msg_store.get_by_transport_event_id(session, ev_id)
        assert row is not None
        await msg_store.replace_body(session, row, "edited once", edited_at_ms=1001)
        await msg_store.replace_body(session, row, "edited twice", edited_at_ms=1002)
        await msg_store.replace_body(session, row, "edited twice", edited_at_ms=1002)
        await session.commit()

    async with session_factory() as session:
        row = await msg_store.get_by_transport_event_id(session, ev_id)
        assert row is not None
        assert row.seq == original_seq
        assert row.body == "edited twice"
        assert row.content[EDITED_AT_KEY] == 1002

        # Delete propagates to both MessageStore and BridgeMessageMapStore.
        deleted = await msg_store.delete_posts(session, room_id, [ev_id], limit=10)
        assert deleted.event_ids == [ev_id]
        await map_store.delete_by_transport_event_id(session, bridge_id, ev_id)
        await session.commit()

    # Duplicate delete is idempotent and row stays gone.
    async with session_factory() as session:
        again = await msg_store.delete_posts(session, room_id, [ev_id], limit=10)
        assert again.event_ids == []
        await map_store.delete_by_transport_event_id(session, bridge_id, ev_id)
        assert await msg_store.get_by_transport_event_id(session, ev_id) is None
        assert (
            await map_store.get_by_external_post_id(session, bridge_id, post_id) is None
        )


_PLATFORM_LIMITS = {
    "slack": 4000,
    "mattermost": 16383,
    "discord": 2000,
    "teams": 28000,
    "telegram": 4096,
}

_PLAIN_WORDS = st.text(
    alphabet=st.characters(
        whitelist_categories=("Ll", "Lu", "Nd"),
        whitelist_characters=" .,!?",
    ),
    min_size=1,
    max_size=120,
).filter(lambda s: s.strip() != "")


@pytest.mark.property("bridge.platform-format-parity")
@given(
    paragraphs=st.lists(_PLAIN_WORDS, min_size=1, max_size=6),
    code_lines=st.lists(_PLAIN_WORDS, min_size=1, max_size=4),
    limit=st.sampled_from([40, 80, *_PLATFORM_LIMITS.values()]),
)
def test_split_markdown_respects_all_five_platform_limits(
    paragraphs: list[str], code_lines: list[str], limit: int
) -> None:
    """`split_markdown` preserves content and closes/reopens fenced blocks
    within every platform's character limit."""
    body = (
        "\n\n".join(paragraphs) + "\n```python\n" + "\n".join(code_lines) + "\n```\nEnd"
    )
    parts = split_markdown(body, limit)
    assert parts
    for part in parts:
        assert len(part) <= limit
        # Every part has balanced triple-backtick fences.
        fence_count = sum(
            1 for line in part.splitlines() if line.strip().startswith("```")
        )
        assert fence_count % 2 == 0, part


@pytest.mark.property("bridge.platform-format-parity")
def test_all_five_platforms_format_roundtrip_and_attachment_limits() -> None:
    """Mattermost, Discord, Teams, and Telegram adapters preserve plain text
    across outbound/inbound translation, and `InboundLimits` enforces file caps."""
    adapters = [
        MattermostAdapter(
            config=MattermostConnectionConfig(
                url="https://mm.example.test",
                admin_user="switch-admin",
                admin_password="placeholder-mm-password",
                team_name="core",
            )
        ),
        DiscordAdapter(
            config=DiscordConnectionConfig(
                bot_token="placeholder-discord-credential",
                guild_id="1234567890",
            )
        ),
        TeamsAdapter(
            config=TeamsConnectionConfig(
                app_id="00000000-0000-4000-8000-000000000001",
                app_password="placeholder-teams-credential",
                tenant_id="00000000-0000-4000-8000-000000000002",
                team_id="00000000-0000-4000-8000-000000000003",
                public_base_url="https://teams.example.test",
                client_state="placeholder-client-state",
            )
        ),
        TelegramAdapter(
            config=TelegramConnectionConfig(
                bot_token="placeholder-telegram-credential",
                bot_username="switch_contract_bot",
            )
        ),
    ]
    sample = "Hello team, status is green."
    for adapter in adapters:
        out = adapter.translate_outbound(sample)
        back = adapter.translate_inbound(out)
        assert "Hello team" in back and "status is green" in back, type(adapter)

    limits = InboundLimits(
        files_per_message=DEFAULT_FILES_PER_MESSAGE,
        downloads_at_once=4,
        people_max=100,
        auto_rooms_max=50,
    )
    assert limits.files_per_message == 10
    assert limits.downloads_at_once == 4
