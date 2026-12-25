"""Reading a bridge's attention note from its live adapter.

`_attention` is asked for every bridge listed on the connections page; one
adapter whose `attention()` raises must not take the whole list down with it —
it is worth a warning in the log and a connection whose attention is simply
unknown, same as a stopped bridge's.

The adapter's own note says why nothing is relayed at all, so it is shown
before the note that another connection shares the bridge's bot.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.gateway.collaborations import _attention, list_bridges
from tests.switch_core.gateway.test_collaborations_authz import (
    _BRIDGE_STORE,
    _ROOM_STORE,
    _admin,
    _make_bridge,
    _NoRunningBridges,
)

_PAUSED = "This Zulip server is older than Switch supports, so the bridge is paused."
_SHARED = "Another Switch connection uses this same Zulip bot."


class _RaisingAdapter:
    async def attention(self) -> str | None:
        raise RuntimeError("Microsoft is unreachable")


class _Lifecycle:
    def __init__(self, adapter: object | None) -> None:
        self._adapter = adapter

    def get_adapter(self, bridge_id: str) -> object | None:
        return self._adapter


async def test_a_raising_adapter_is_logged_and_reported_as_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        note = await _attention("bridge-1", _Lifecycle(_RaisingAdapter()))  # type: ignore[arg-type]

    assert note is None
    assert any(
        "Failed to read the attention note for bridge bridge-1" in r.message
        for r in caplog.records
    )


async def test_a_stopped_bridge_has_no_attention_note() -> None:
    assert await _attention("bridge-1", _Lifecycle(None)) is None  # type: ignore[arg-type]


class _RunningAdapter:
    places_app_in_teams = False

    def __init__(self, attention: str | None) -> None:
        self._attention = attention

    async def attention(self) -> str | None:
        return self._attention

    async def home_deeplink(self) -> None:
        return None

    async def install_links(self) -> list[object]:
        return []

    async def install_note(self) -> None:
        return None

    def channel_ids_refused(self) -> None:
        return None


class _SharingABot(_NoRunningBridges):
    def __init__(self, adapter: _RunningAdapter) -> None:
        self._adapter = adapter

    def get_adapter(self, bridge_id: str) -> _RunningAdapter:  # type: ignore[override]
        return self._adapter

    def shared_claim_attention(self, bridge_id: str) -> str | None:
        return _SHARED


@pytest.mark.parametrize(
    ("own", "shown"), [(_PAUSED, _PAUSED), (None, _SHARED)], ids=["own", "none"]
)
async def test_a_bridges_own_note_comes_before_a_shared_bot(
    session_factory: async_sessionmaker[AsyncSession], own: str | None, shown: str
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    async with session_factory() as session:
        listed = await list_bridges(
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            _SharingABot(_RunningAdapter(own)),  # type: ignore[arg-type]
            _admin(),
            True,
        )

    [detail] = [d for d in listed if d.bridge_id == bridge_id]
    assert detail.attention == shown


class _Connected(_NoRunningBridges):
    def __init__(self, connected: set[str]) -> None:
        self._connected = connected

    def is_connected(self, bridge_id: str) -> bool:
        return bridge_id in self._connected


async def test_each_bridge_says_whether_its_connection_is_up_here(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """What a template form leaves out of its messaging apps (and `$first`
    skips): a bridge enabled in the database whose connection is down."""
    async with session_factory() as session:
        up = await _make_bridge(session)
        down = await _make_bridge(session, is_default=True)
        await session.commit()

    async with session_factory() as session:
        listed = await list_bridges(
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            _Connected({up}),  # type: ignore[arg-type]
            _admin(),
            True,
        )

    connected = {d.bridge_id: d.connected for d in listed}
    assert connected[up] is True
    assert connected[down] is False
