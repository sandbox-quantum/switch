"""Code-level property tests for Phase 3 Collaboration Bridge properties:

- `bridge.no-echo-loop` (also checked end-to-end by `test_bridge_machine.py`)
- `bridge.thread-map-bijective`
- `bridge.delete-and-edit-propagated`
- `bridge.platform-format-parity`
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import InboundMessage, PendingFile
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.inbound_files import FileTooLarge, read_capped
from switch_core.bridges.collaboration.inbound_limits import InboundLimits
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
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


@pytest.mark.property("bridge.thread-map-bijective")
async def test_thread_map_preserves_bijection_across_channels_and_retries(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Mappings across multiple channels in `BridgeMessageMapStore` preserve a
    strict bijection between Switch `transport_event_id` and platform
    `external_post_id`, and duplicate claim retries return False without
    overwriting existing entries."""
    store = BridgeMessageMapStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    pairs: list[tuple[str, str, str]] = []
    async with session_factory() as session:
        for chan_idx in range(3):
            chan = f"chan-{chan_idx}"
            for msg_idx in range(4):
                ev_id = f"$c{chan_idx}-m{msg_idx}-{uuid.uuid4().hex[:6]}"
                post_id = f"p{chan_idx}-{msg_idx}-{uuid.uuid4().hex[:6]}"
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
                # Retry claim on the same event_id must be rejected.
                retry = await store.claim(
                    session,
                    bridge_id=bridge_id,
                    external_channel_id=chan,
                    transport_event_id=ev_id,
                    unposted_after=timedelta(minutes=5),
                )
                assert retry is False
                pairs.append((ev_id, post_id, chan))
        await session.commit()

    async with session_factory() as session:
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
    """Against `MessageStore` and `BridgeMessageMapStore`: repeated edits
    preserve the room `seq` and converge to the latest text, deleting removes
    both the message row and its mapping idempotently, and subsequent lookups
    or deletes never resurrect the row."""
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

    # Repeated edits keep the same room seq and converge to latest body.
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

        deleted = await msg_store.delete_posts(session, room_id, [ev_id], limit=10)
        assert deleted.event_ids == [ev_id]
        await map_store.delete_by_transport_event_id(session, bridge_id, ev_id)
        await session.commit()

    # Duplicate delete is idempotent and row/mapping stay gone.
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


def _non_fence_content(text: str) -> str:
    return "".join(
        ch
        for line in text.splitlines()
        if not line.strip().startswith("```")
        for ch in line
        if not ch.isspace()
    )


@pytest.mark.property("bridge.platform-format-parity")
@given(
    paragraphs=st.lists(_PLAIN_WORDS, min_size=1, max_size=6),
    code_lines=st.lists(_PLAIN_WORDS, min_size=1, max_size=4),
    limit=st.sampled_from([40, 80, *_PLATFORM_LIMITS.values()]),
)
def test_split_markdown_respects_all_five_platform_limits(
    paragraphs: list[str], code_lines: list[str], limit: int
) -> None:
    """`split_markdown` respects every platform's character limit, closes and
    reopens split fenced code blocks, and preserves all non-whitespace content
    in order."""
    body = (
        "\n\n".join(paragraphs) + "\n```python\n" + "\n".join(code_lines) + "\n```\nEnd"
    )
    parts = split_markdown(body, limit)
    assert parts
    for part in parts:
        assert len(part) <= limit
        fence_count = sum(
            1 for line in part.splitlines() if line.strip().startswith("```")
        )
        assert fence_count % 2 == 0, part
    assert _non_fence_content("\n".join(parts)) == _non_fence_content(body)


@pytest.mark.property("bridge.platform-format-parity")
async def test_all_five_platforms_format_roundtrip_and_attachment_limits() -> None:
    """All five adapters (Slack, Mattermost, Discord, Teams, Telegram)
    preserve plain text across outbound/inbound translation, `read_capped`
    enforces attachment size limits, and `CollaborationCore._with_downloads`
    refuses files beyond `files_per_message`."""
    adapters = [
        SlackAdapter(
            config=SlackConnectionConfig(
                bot_token="placeholder-slack-bot",
                app_token="placeholder-slack-app",
                workspace_id="T00000001",
            )
        ),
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

    # Attachment size cap: read_capped accepts payloads <= limit and raises FileTooLarge above it.
    async def _chunks(parts: list[bytes]) -> AsyncIterator[bytes]:
        for p in parts:
            yield p

    assert await read_capped(_chunks([b"abc", b"de"]), limit=5) == b"abcde"
    with pytest.raises(FileTooLarge):
        await read_capped(_chunks([b"abc", b"def"]), limit=5)

    # Attachment count cap: _with_downloads only fetches `files_per_message` files and records
    # the extras as attachment failures without calling download_inbound_file for them.
    core = CollaborationCore.__new__(CollaborationCore)
    core._inbound_limits = InboundLimits(
        files_per_message=2,
        downloads_at_once=2,
        people_max=None,
        auto_rooms_max=None,
    )
    core._downloads = None
    core._max_attachment_bytes = 1024
    fake_adapter = MagicMock()
    fake_adapter.download_inbound_file = AsyncMock(return_value=b"ok")
    core._adapter = fake_adapter

    msg = InboundMessage(
        channel_id="c1",
        channel_type="channel_public",
        sender_id="u1",
        sender_name="ada",
        content="files",
        message_ref="m1",
        pending_files=[
            PendingFile(
                source=f"f{i}",
                filename=f"f{i}.txt",
                mimetype="text/plain",
                size=2,
            )
            for i in range(4)
        ],
    )
    result = await core._with_downloads(msg)
    assert len(result.attachments) == 2
    assert len(result.attachment_failures) == 2
    assert fake_adapter.download_inbound_file.await_count == 2
    assert [f.filename for f in result.attachment_failures] == ["f2.txt", "f3.txt"]
