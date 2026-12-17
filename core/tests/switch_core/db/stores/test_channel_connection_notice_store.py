"""The record of which bridged channels were told they are connected to Switch,
and the bridge posting that notice once, against a real Postgres."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import (
    CONNECTION_NOTICE,
    CollaborationCore,
    ConnectionNoticeNotPosted,
)
from switch_core.db.models import (
    ChannelConnectionNotice,
    Client,
    CollaborationBridge,
    Room,
)
from switch_core.db.stores.channel_connection_notice_store import (
    ChannelConnectionNoticeStore,
)
from switch_core.tenant_context import current_tenant_id


async def _make_bridge(session: AsyncSession) -> str:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="slack", display_name="Slack", client_id=client.id, status="active"
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


async def _bind(
    session: AsyncSession,
    bridge_id: str,
    channel_id: str,
    *,
    channel_type: str | None = "channel_public",
    archived: bool = False,
) -> Room:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
        name=channel_id,
        description="",
        bridge_id=bridge_id,
        external_channel_id=channel_id,
        channel_type=channel_type,
    )
    if archived:
        room.archived_at = datetime.now(UTC)  # type: ignore[assignment]
    session.add(room)
    await session.flush()
    return room


class TestClaim:
    async def test_a_bound_channel_is_claimed_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()

            assert await store.claim(session, bridge_id, "C1") is True
            await session.commit()
            assert await store.claim(session, bridge_id, "C1") is False

            row = await store.get(session, bridge_id, "C1")
        assert row is not None
        assert row.tenant_id == current_tenant_id()

    async def test_a_rolled_back_claim_leaves_the_channel_owed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()

            assert await store.claim(session, bridge_id, "C1") is True
            await session.rollback()

            assert await store.unannounced_channels(session, bridge_id) == ["C1"]
            assert await store.claim(session, bridge_id, "C1") is True

    async def test_a_channel_no_room_is_bound_to_is_not_claimed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            other = await _make_bridge(session)
            await _bind(session, other, "C1")
            await session.commit()

            assert await store.claim(session, bridge_id, "C1") is False
            assert await store.claim(session, bridge_id, "C2") is False

    async def test_a_direct_conversation_and_an_archived_room_are_not_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "D1", channel_type="direct")
            await _bind(session, bridge_id, "C1", archived=True)
            await _bind(session, bridge_id, "G1", channel_type="group")
            await _bind(session, bridge_id, "U1", channel_type=None)
            await session.commit()

            assert await store.unannounced_channels(session, bridge_id) == [
                "G1",
                "U1",
            ]
            assert await store.claim(session, bridge_id, "D1") is False
            assert await store.claim(session, bridge_id, "C1") is False

    async def test_a_concurrent_claim_waits_and_finds_the_channel_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()

        async with session_factory() as first, session_factory() as second:
            assert await store.claim(first, bridge_id, "C1") is True
            waiting = asyncio.create_task(store.claim(second, bridge_id, "C1"))
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await first.commit()
            assert await waiting is False


class TestUnannounced:
    async def test_lists_only_channels_not_yet_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C2")
            await _bind(session, bridge_id, "C1")
            await _bind(session, bridge_id, "C3")
            session.add(
                ChannelConnectionNotice(
                    bridge_id=bridge_id,
                    external_channel_id="C3",
                )
            )
            await session.commit()

            assert await store.unannounced_channels(session, bridge_id) == [
                "C1",
                "C2",
            ]


class _Adapter:
    adds_people_by_invitation = False

    def __init__(self, answers: list[Any], *, takes: float = 0.0) -> None:
        self._answers = answers
        self._takes = takes
        self.posts: list[tuple[str, str]] = []

    async def admin_message(self, channel_id: str, content: str) -> str | None:
        self.posts.append((channel_id, content))
        await asyncio.sleep(self._takes)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _bridge(
    session_factory: async_sessionmaker[AsyncSession],
    bridge_id: str,
    adapter: _Adapter,
) -> Any:
    tenant_id = current_tenant_id()
    bridge = SimpleNamespace(
        _bridge_id=bridge_id,
        _bridge_tenant_id=tenant_id,
        _bridge_type="slack",
        _bridge_display_name="Test workspace",
        _channel_to_room={},
        _session_factory=session_factory,
        _adapter=adapter,
        _channel_connection_notice_store=ChannelConnectionNoticeStore(),
    )
    bridge.log_scope = lambda channel_id=None: CollaborationCore.log_scope(
        bridge,  # type: ignore[arg-type]
        channel_id,
    )
    bridge._post_connection_notice = lambda session, channel_id: (
        CollaborationCore._post_connection_notice(
            bridge,  # type: ignore[arg-type]
            session,
            channel_id,
        )
    )
    bridge.announce_connection = lambda channel_id: (
        CollaborationCore.announce_connection(
            bridge,  # type: ignore[arg-type]
            channel_id,
        )
    )
    bridge._anyone_to_announce_to = lambda channel_id: (
        CollaborationCore._anyone_to_announce_to(
            bridge,  # type: ignore[arg-type]
            channel_id,
        )
    )
    bridge.run = lambda: CollaborationCore._run_connection_notices(bridge)  # type: ignore[arg-type]
    return bridge


class TestAnnounceConnection:
    async def test_a_newly_bound_channel_is_told_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()
        adapter = _Adapter(["ts-1"])
        bridge = _bridge(session_factory, bridge_id, adapter)

        await bridge.announce_connection("C1")
        await bridge.announce_connection("C1")

        assert adapter.posts == [("C1", CONNECTION_NOTICE)]
        async with session_factory() as session:
            assert (
                await ChannelConnectionNoticeStore().get(session, bridge_id, "C1")
                is not None
            )

    async def test_a_notice_that_fails_raises_is_not_recorded_and_is_tried_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()
        adapter = _Adapter([RuntimeError("channel_not_found"), None, "ts-3"])
        bridge = _bridge(session_factory, bridge_id, adapter)

        with pytest.raises(RuntimeError, match="channel_not_found"):
            await bridge.announce_connection("C1")
        with pytest.raises(ConnectionNoticeNotPosted):
            await bridge.announce_connection("C1")
        async with session_factory() as session:
            store = ChannelConnectionNoticeStore()
            assert await store.get(session, bridge_id, "C1") is None
            assert await store.unannounced_channels(session, bridge_id) == ["C1"]

        await bridge.run()

        assert [channel for channel, _ in adapter.posts] == ["C1", "C1", "C1"]
        async with session_factory() as session:
            assert await store.get(session, bridge_id, "C1") is not None

    async def test_the_start_sweep_tells_every_channel_still_owed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await _bind(session, bridge_id, "C2")
            await _bind(session, bridge_id, "D1", channel_type="direct")
            session.add(
                ChannelConnectionNotice(
                    bridge_id=bridge_id,
                    external_channel_id="C2",
                )
            )
            await session.commit()
        adapter = _Adapter(["ts-1"])
        bridge = _bridge(session_factory, bridge_id, adapter)

        await bridge.run()

        assert adapter.posts == [("C1", CONNECTION_NOTICE)]

    async def test_the_start_sweep_goes_on_past_a_failure_and_counts_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            for channel in ("C1", "C2"):
                await _bind(session, bridge_id, channel)
            await session.commit()
        monkeypatch.setattr(collaboration_core, "CONNECTION_NOTICE_SPACING_SECONDS", 0)
        adapter = _Adapter([RuntimeError("channel_not_found"), "ts-2"])
        bridge = _bridge(session_factory, bridge_id, adapter)

        with caplog.at_level(logging.INFO):
            await bridge.run()

        assert [channel for channel, _ in adapter.posts] == ["C1", "C2"]
        assert "Could not tell slack channel C1" in caplog.text
        assert "told 1 of 2 channel(s)" in caplog.text
        async with session_factory() as session:
            assert await ChannelConnectionNoticeStore().unannounced_channels(
                session, bridge_id
            ) == ["C1"]

    async def test_two_processes_binding_at_once_post_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            await _bind(session, bridge_id, "C1")
            await session.commit()
        # Each copy of the bridge is its own process's: its own adapter, its
        # own sessions, only the database in common. The first post is slow
        # enough that the second copy claims while it is under way.
        holder = _Adapter(["ts-1"], takes=0.3)
        quiet = _Adapter(["ts-2"])

        told = await asyncio.gather(
            _bridge(session_factory, bridge_id, holder).announce_connection("C1"),
            _bridge(session_factory, bridge_id, quiet).announce_connection("C1"),
        )

        assert sorted(told) == [False, True]
        assert len(holder.posts) + len(quiet.posts) == 1

    async def test_the_start_sweep_paces_its_posts(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            bridge_id = await _make_bridge(session)
            for channel in ("C1", "C2", "C3"):
                await _bind(session, bridge_id, channel)
            await session.commit()
        monkeypatch.setattr(
            collaboration_core, "CONNECTION_NOTICE_SPACING_SECONDS", 0.2
        )
        adapter = _Adapter(["ts-1", None, "ts-3"])
        bridge = _bridge(session_factory, bridge_id, adapter)
        loop = asyncio.get_running_loop()

        started = loop.time()
        await bridge.run()
        took = loop.time() - started

        assert [channel for channel, _ in adapter.posts] == ["C1", "C2", "C3"]
        # Two gaps between three channels, the failed one included.
        assert took >= 0.4
        async with session_factory() as session:
            assert await ChannelConnectionNoticeStore().unannounced_channels(
                session, bridge_id
            ) == ["C2"]
