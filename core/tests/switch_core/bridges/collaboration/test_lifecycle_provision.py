"""Registering a connection that asks Switch to make something on the platform
first (`PlatformAdapter.provision`): what is made is stored with the
connection, and taken back when the connection is not kept. Zulip's bot, made
with the person's own account, is the case; the database is real."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import ProvisionedConfig
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.zulip.adapter import (
    ZulipAdapter,
    ZulipConnectionConfig,
)
from switch_core.bridges.collaboration.zulip.config import NEW_BOT_NAME
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from tests.switch_core.bridges.collaboration.test_lifecycle_remove import (
    _RegisteringClientLifecycle,
    _service,
)
from tests.switch_core.bridges.collaboration.zulip_fakes import SERVER, FakeZulip

PERSON = 31
PERSON_EMAIL = "grace@zulip.example.com"
PERSON_KEY = "placeholder-person-key"
NEW_BOT: dict[str, object] = {
    "server_url": SERVER,
    "owner_email": PERSON_EMAIL,
    "owner_api_key": PERSON_KEY,
    NEW_BOT_NAME: "Switch Agents",
}


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Grace Hopper", email=PERSON_EMAIL)
    fake.keys[PERSON] = PERSON_KEY
    return fake


@pytest.fixture
def service(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> CollaborationBridgeLifecycleService:
    service = _service(session_factory, _RegisteringClientLifecycle(session_factory))
    service.register_adapter("zulip", ZulipAdapter, ZulipConnectionConfig)

    async def reachable(bridge_type: str, connection_config: object) -> None:
        return None

    monkeypatch.setattr(service, "check_outbound_urls", reachable)
    return service


def made_by_person(zulip: FakeZulip) -> list[dict[str, Any]]:
    return [
        user
        for user in zulip.users.values()
        if user.get("is_bot") and user.get("bot_owner_id") == PERSON
    ]


async def register(service: CollaborationBridgeLifecycleService) -> Any:
    return await service.register(
        bridge_type="zulip",
        display_name="Zulip",
        connection_config=dict(NEW_BOT),
        channel_creation_enabled=False,
        preconfigured=False,
    )


async def stored(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[Any]:
    async with session_factory() as session:
        return list(await CollaborationBridgeStore().get_all(session))


async def test_the_bot_switch_makes_is_what_the_connection_is_stored_with(
    service: CollaborationBridgeLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
    zulip: FakeZulip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def started(bridge_id: str) -> None:
        return None

    monkeypatch.setattr(service, "start", started)

    bridge = await register(service)

    [bot] = made_by_person(zulip)
    assert bot["is_active"]
    [row] = await stored(session_factory)
    assert row.id == bridge.id
    assert row.connection_config == {
        "server_url": SERVER,
        "bot_email": bot["email"],
        "api_key": zulip.keys[bot["user_id"]],
        "owner_email": PERSON_EMAIL,
        "owner_api_key": PERSON_KEY,
        "made_bot_id": bot["user_id"],
    }


async def test_a_connection_that_cannot_start_takes_its_bot_back(
    service: CollaborationBridgeLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
    zulip: FakeZulip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(bridge_id: str) -> None:
        raise RuntimeError("the bridge could not start")

    monkeypatch.setattr(service, "start", refuse)

    with pytest.raises(RuntimeError, match="could not start"):
        await register(service)

    assert await stored(session_factory) == []
    [bot] = made_by_person(zulip)
    assert not bot["is_active"]
    assert bot["full_name"] == f"Switch Agents (unused {bot['user_id']})"


async def test_a_bot_that_fails_its_check_is_taken_back_and_nothing_stored(
    service: CollaborationBridgeLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
    zulip: FakeZulip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(connection_config: dict[str, object], **_: object) -> None:
        raise BridgeCredentialError("Zulip refused the bot: no")

    monkeypatch.setattr(ZulipAdapter, "verify_credentials", refused)

    with pytest.raises(BridgeCredentialError, match="refused the bot"):
        await register(service)

    assert await stored(session_factory) == []
    [bot] = made_by_person(zulip)
    assert not bot["is_active"]


async def test_a_bot_zulip_wont_make_leaves_nothing_behind(
    service: CollaborationBridgeLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
    zulip: FakeZulip,
) -> None:
    zulip.members_make_bots = False

    with pytest.raises(BridgeCredentialError, match="make bots"):
        await register(service)

    assert await stored(session_factory) == []
    assert made_by_person(zulip) == []


async def test_an_undo_that_fails_does_not_hide_why_the_connection_failed(
    service: CollaborationBridgeLifecycleService,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def undo() -> None:
        raise RuntimeError("the platform went away")

    async def provision(
        connection_config: dict[str, object], **_: object
    ) -> ProvisionedConfig:
        return ProvisionedConfig(config=connection_config, undo=undo)

    async def refused(connection_config: dict[str, object], **_: object) -> None:
        raise BridgeCredentialError("Zulip refused the bot: no")

    monkeypatch.setattr(ZulipAdapter, "provision", provision)
    monkeypatch.setattr(ZulipAdapter, "verify_credentials", refused)

    with pytest.raises(BridgeCredentialError, match="refused the bot"):
        await service.register(
            bridge_type="zulip",
            display_name="Zulip",
            connection_config={
                "server_url": SERVER,
                "bot_email": "switch-bot@zulip.example.com",
                "api_key": "placeholder-api-key",
            },
            channel_creation_enabled=False,
            preconfigured=False,
        )

    assert await stored(session_factory) == []
    assert "could not take that back" in caplog.text
