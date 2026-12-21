"""An adapter's own state (`collaboration_bridges.adapter_state`) is no
admin's to read or write: the gateway neither returns it nor writes it, even
when asked to by name."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CollaborationBridge
from switch_core.gateway.collaborations import list_bridges, update_bridge
from switch_core.gateway.schemas import BridgeDetail, BridgeUpdateRequest
from tests.switch_core.gateway.test_collaborations_authz import (
    _BRIDGE_STORE,
    _ROOM_STORE,
    _admin,
    _make_bridge,
    _NoRunningBridges,
)

_STATE = {"position": "41", "confirmation": {"code": "123456"}}


class _Lifecycle(_NoRunningBridges):
    """Lets every edit through, so the test is about what is written."""

    def __init__(self) -> None:
        self.restarted: list[str] = []

    def editable_config_keys(self, bridge_type: str, current: Any) -> None:
        return None

    async def check_edited_connection_config(self, **kwargs: Any) -> None:
        return None

    async def check_start_guards(self, **kwargs: Any) -> None:
        return None

    async def check_config_edit(self, **kwargs: Any) -> None:
        return None

    async def restart(self, bridge_id: str) -> None:
        self.restarted.append(bridge_id)


async def _bridge_with_state(
    session_factory: async_sessionmaker[AsyncSession],
) -> str:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(adapter_state=_STATE)
        )
        await session.commit()
    return bridge_id


async def _stored(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> CollaborationBridge:
    async with session_factory() as session:
        bridge = await _BRIDGE_STORE.get(session, bridge_id)
    assert bridge is not None
    return bridge


async def test_an_edit_never_writes_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge_with_state(session_factory)
    lifecycle = _Lifecycle()

    async with session_factory() as session:
        detail = await update_bridge(
            bridge_id,
            BridgeUpdateRequest.model_validate(
                {
                    "agent_greetings_enabled": False,
                    "adapter_state": {"position": "0"},
                    "connection_config": {"adapter_state": {"position": "0"}},
                }
            ),
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            lifecycle,  # type: ignore[arg-type]
            _admin(),
        )

    stored = await _stored(session_factory, bridge_id)
    assert stored.adapter_state == _STATE
    # Named inside the connection config it is only a connection setting, which
    # the adapter's config would refuse; it is not the column.
    assert (stored.connection_config or {}).get("adapter_state") == {"position": "0"}
    assert "adapter_state" not in detail.model_dump()
    assert lifecycle.restarted == [bridge_id]


async def test_the_listing_never_returns_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge_with_state(session_factory)

    async with session_factory() as session:
        listed = await list_bridges(
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            _NoRunningBridges(),  # type: ignore[arg-type]
            _admin(),
            True,
        )

    [detail] = [d for d in listed if d.bridge_id == bridge_id]
    assert "adapter_state" not in BridgeDetail.model_fields
    assert "123456" not in detail.model_dump_json()
    assert "adapter_state" not in BridgeUpdateRequest.model_fields


class _SecretBoundLifecycle(_Lifecycle):
    """A platform whose stored secret may not follow the settings elsewhere,
    and a credential check that must never be reached."""

    def edit_needs_credentials(
        self, bridge_type: str, current: object, changes: Any
    ) -> str | None:
        return "Enter the key again." if "url" in changes else None

    async def check_edited_connection_config(self, **kwargs: Any) -> None:
        raise AssertionError("the stored secret was checked against the new address")


async def test_an_edit_that_needs_the_secret_again_is_refused_before_any_check(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(HTTPException) as refused:
            await update_bridge(
                bridge_id,
                BridgeUpdateRequest.model_validate(
                    {"connection_config": {"url": "https://elsewhere.example.com"}}
                ),
                session,
                _BRIDGE_STORE,
                _ROOM_STORE,
                _SecretBoundLifecycle(),  # type: ignore[arg-type]
                _admin(),
            )

    assert refused.value.status_code == 422
    assert refused.value.detail == "Enter the key again."
    stored = await _stored(session_factory, bridge_id)
    assert "url" not in (stored.connection_config or {})
