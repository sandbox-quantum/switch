"""`session_control`: a reset, compact, interrupt or retry that reached an
agent's session, counted once per agent it reached, from a room or a Switch
Console chat, as the person who sent it when Switch knows them."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import switch_core.bridges.agent.commands as commands
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.db.models import (
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    User,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import AddressingResolver
from switch_core.events import CommandEvent
from switch_core.telemetry import TelemetryService
from switch_core.telemetry.attribution import chat_account_key
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.tenant_context import current_tenant_id
from tests.telemetry_records import RecordingSink, recording_telemetry


class _Reply:
    def __init__(self) -> None:
        self.bodies: list[str] = []

    async def __call__(self, *_a: Any, **_k: Any) -> None:
        self.bodies.append(_a[3])


async def _user(db: AsyncSession) -> str:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        id=f"user-{suffix}", name="Ada", email=f"{suffix}@example.test", role="user"
    )
    db.add(user)
    await db.flush()
    return user.id


async def _member(session_factory: async_sessionmaker[AsyncSession]) -> tuple[str, str]:
    """A person's Switch Console member client: (its mxid, their account)."""
    async with session_factory() as db, db.begin():
        user_id = await _user(db)
        client = Client(
            transport_user_id=f"@member-{uuid.uuid4().hex[:8]}:test",
            display_name="Ada",
            type=MEMBER_CLIENT_TYPE,
            user_id=user_id,
        )
        db.add(client)
    return client.transport_user_id, user_id


async def _platform_person(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    linked: bool,
    verified: bool = True,
) -> tuple[str, str | None, str]:
    """A person on a messaging app: (their mxid, the account that claimed
    them, if one did, their chat account's telemetry key). A claim made but
    never confirmed (`verified=False`) is not the identity Switch reports
    their actions under."""
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as db, db.begin():
        bridge_client = Client(
            transport_user_id=f"@bridge-{suffix}:test",
            display_name="bridge",
            type="bridge",
        )
        person = Client(
            transport_user_id=f"@person-{suffix}:test", display_name="p", type="user"
        )
        db.add_all([bridge_client, person])
        await db.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="active",
        )
        db.add(bridge)
        await db.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id=f"U{suffix}",
            external_username=f"p-{suffix}",
            client_id=person.id,
        )
        db.add(account)
        await db.flush()
        user_id = None
        if linked:
            user_id = await _user(db)
            db.add(
                ExternalUserClaim(
                    external_user_id=account.id,
                    user_id=user_id,
                    verified_at=func.now() if verified else None,
                )
            )
            db.add(
                Room(
                    id="room-1",
                    transport_room_id="!room:test",
                    name="r",
                    description="",
                    owner_id=user_id,
                )
            )
    return (
        person.transport_user_id,
        user_id,
        chat_account_key(bridge.id, account.external_user_id),
    )


def _recipient(
    session_factory: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService | None,
    relayed: list[Any],
) -> SimpleNamespace:
    """An agent with a live session in the room, so a control is relayed."""
    agent = SimpleNamespace(
        id="agent-1", name="cc", metadata_={}, integration_profile={}
    )

    async def _fresh_agent(_session: Any) -> SimpleNamespace:
        return agent

    async def _meta(_room: str) -> SimpleNamespace:
        return SimpleNamespace(
            room_id="room-1", bridge_id="b1", channel_type="channel_private"
        )

    def _relay(_agent: str, frame: Any) -> bool:
        relayed.append(frame)
        return True

    return SimpleNamespace(
        agent=agent,
        _fresh_agent=_fresh_agent,
        _resolve_room_meta=_meta,
        _meta=SimpleNamespace(room_id="room-1"),
        session_factory=session_factory,
        tenant_id=current_tenant_id(),
        telemetry=telemetry,
        _external_user_store=ExternalUserStore(),
        _addressing=AddressingResolver(
            room_store=RoomStore(),
            room_role_store=RoomRoleStore(),
            client_store=ClientStore(),
            agent_store=AgentStore(),
            external_user_store=ExternalUserStore(),
            live_connection_ids=set,
        ),
        _connections=SimpleNamespace(
            controllers=SimpleNamespace(is_bound=lambda _agent: False),
            live_session_in_room=lambda _agent, _room: "session-1",
            relay_session_command=_relay,
        ),
    )


def _event(command: str, sender: str) -> CommandEvent:
    return CommandEvent(
        command=command,
        args="@cc",
        user_id=sender,
        user_name="Ada",
        message_id="$command",
        thread_id="$command",
    )


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _surface(*_a: Any) -> str:
        return "slack"

    monkeypatch.setattr(commands, "_room_surface", _surface)
    monkeypatch.setattr(commands, "_reply", _Reply())


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    command: str,
    sender: str,
) -> RecordingSink:
    telemetry, sink = recording_telemetry()
    relayed: list[Any] = []
    action = command.removesuffix("-all-agents")
    texts = {"reset": commands._RESET, "interrupt": commands._INTERRUPT}[action]
    await commands._dispatch_control_command(
        _recipient(session_factory, telemetry, relayed),  # type: ignore[arg-type]
        SimpleNamespace(room_id="!room:test"),  # type: ignore[arg-type]
        _event(command, sender),
        action,
        texts,
    )
    assert len(relayed) == 1
    return sink


def _person(sink: RecordingSink) -> str | None:
    (record,) = [r for r in sink.sent if r.name == "switch_core.session_control"]
    return record.identity.get("user_id")


async def test_a_console_chat_control_is_the_chats_and_its_senders(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mxid, user_id = await _member(session_factory)

    sink = await _run(session_factory, "interrupt", mxid)

    assert sink.events("session_control") == [
        {"action": "interrupt", "via": "console_chat", "all_agents": False}
    ]
    assert _person(sink) == Pseudonyms(bytes(32)).of(user_id).user_id


async def test_a_room_control_is_the_linked_persons_and_says_it_was_for_everyone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mxid, user_id, chat = await _platform_person(session_factory, linked=True)
    assert user_id is not None

    sink = await _run(session_factory, "reset-all-agents", mxid)

    assert sink.events("session_control") == [
        {"action": "reset", "via": "room", "all_agents": True}
    ]
    (record,) = [r for r in sink.sent if r.name == "switch_core.session_control"]
    pseudonyms = Pseudonyms(bytes(32))
    assert record.identity == {
        "user_id": pseudonyms.of(user_id).user_id,
        "switch_trust.client_id": pseudonyms.chat_device_id(chat),
    }


async def test_an_unverified_claim_is_not_the_persons_control(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A claim nobody has confirmed is not trusted to name who acted: counted
    by their chat account alone, the same as no claim at all."""
    mxid, user_id, chat = await _platform_person(
        session_factory, linked=True, verified=False
    )
    assert user_id is not None

    sink = await _run(session_factory, "reset-all-agents", mxid)

    assert sink.events("session_control") == [
        {"action": "reset", "via": "room", "all_agents": True}
    ]
    (record,) = [r for r in sink.sent if r.name == "switch_core.session_control"]
    assert record.identity == {
        "switch_trust.client_id": Pseudonyms(bytes(32)).chat_device_id(chat)
    }


async def test_an_unlinked_person_s_control_is_counted_by_their_chat_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mxid, _, chat = await _platform_person(session_factory, linked=False)

    sink = await _run(session_factory, "reset", mxid)

    assert sink.events("session_control") == [
        {"action": "reset", "via": "room", "all_agents": False}
    ]
    (record,) = [r for r in sink.sent if r.name == "switch_core.session_control"]
    assert record.identity == {
        "switch_trust.client_id": Pseudonyms(bytes(32)).chat_device_id(chat)
    }


async def test_a_control_that_reached_no_session_is_not_counted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    telemetry, sink = recording_telemetry()
    recipient = _recipient(session_factory, telemetry, [])
    recipient._connections.relay_session_command = lambda _agent, _frame: False

    await commands._dispatch_control_command(
        recipient,  # type: ignore[arg-type]
        SimpleNamespace(room_id="!room:test"),  # type: ignore[arg-type]
        _event("interrupt", "@nobody:test"),
        "interrupt",
        commands._INTERRUPT,
    )

    assert sink.events("session_control") == []
