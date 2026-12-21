"""A command typed in the app's direct chat runs in the room that chat is,
the sender's room with their switch-buddy, when the sender's linked Switch
account owns it, unless it would change who or what is in the room: a buddy
chat stays just the person and their buddy.

Anywhere else the chat answers with the lobby notice and the command runs
nowhere: a chat with no room yet (a command never makes one), a room someone
else owns or nobody owns, and Start, which is only ever the hello. An
account command is still an account command.

Against real Postgres for who is linked to whom and who owns the room; the
platform and the human actor that writes the command row are faked.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.agent_change_requests import CONFIRM_COMMAND
from switch_core.bridges.agent.commands import COMMANDS_BY_NAME
from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.adapter import LOBBY_DEPRECATION_NOTICE
from switch_core.bridges.collaboration.collaboration_core import (
    BUDDY_CHAT_REFUSAL,
    BUDDY_CHAT_REFUSED_COMMANDS,
    LOBBY_COMMANDS_PER_MINUTE,
    CollaborationCore,
)
from switch_core.bridges.collaboration.models import InboundCommand
from switch_core.clients.admin_messages import AGENT_CHANGE_KEY
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    TenantMember,
    User,
)
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.delivery.send_limits import STOP_COMMANDS
from switch_core.ui_spec import UI_ACTION_PREFIX
from tests.buddy_chat_rooms import BuddyChatBridges, room_service
from tests.switch_core.bridges.collaboration.lobby_pacing import with_lobby_pacing

CHAT = "D-ada"


@dataclass
class _World:
    session_factory: async_sessionmaker[AsyncSession]
    bridge_id: str
    ada: str
    bob: str


async def _client(session: AsyncSession, client_type: str) -> str:
    client = Client(
        transport_user_id=f"@{client_type}-{uuid.uuid4().hex[:8]}:test",
        display_name=client_type,
        type=client_type,
    )
    session.add(client)
    await session.flush()
    return client.id


async def _user(session: AsyncSession, name: str) -> str:
    user = User(
        name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.invalid", role="user"
    )
    session.add(user)
    await session.flush()
    session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member"))
    await session.flush()
    return user.id


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    """A bridge whose chat account `U-ada` is linked to Ada, and Bob, who
    has no chat account here."""
    async with session_factory() as session:
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=await _client(session, "bridge"),
            status="active",
        )
        session.add(bridge)
        await session.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id="U-ada",
            external_username="ada",
            client_id=await _client(session, "external_user"),
        )
        session.add(account)
        await session.flush()
        ada = await _user(session, "ada")
        bob = await _user(session, "bob")
        session.add(
            ExternalUserClaim(
                external_user_id=account.id, user_id=ada, verified_at=datetime.now(UTC)
            )
        )
        await session.commit()
        return _World(session_factory, bridge.id, ada, bob)


async def _room(world: _World, owner_id: str | None) -> tuple[str, str]:
    async with world.session_factory() as session:
        room = Room(
            transport_room_id=f"!buddy-{uuid.uuid4().hex[:8]}:test",
            name="ada and her buddy",
            description="",
            bridge_id=world.bridge_id,
            external_channel_id=CHAT,
            owner_id=owner_id,
        )
        session.add(room)
        await session.commit()
        return room.id, room.transport_room_id


async def _leave(world: _World, user_id: str) -> None:
    async with world.session_factory() as session:
        await session.execute(
            delete(TenantMember).where(
                TenantMember.tenant_id == TENANT_ZERO_ID,
                TenantMember.user_id == user_id,
            )
        )
        await session.commit()


class _Adapter:
    supports_directory_search = True
    platform_name = "Slack"

    def __init__(self) -> None:
        self.notices: list[tuple[str, str, str | None]] = []
        self.answers: list[tuple[InboundCommand, str]] = []
        self.dashboard_base_url: str | None = None

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        **_kw: Any,
    ) -> str:
        self.notices.append((channel_id, content, thread_root_id))
        return "notice-ref"

    async def answer_command(self, command: InboundCommand, text: str) -> None:
        self.answers.append((command, text))

    def lobby_notice(self, command: str) -> str:
        return LOBBY_DEPRECATION_NOTICE

    def translate_inbound(self, text: str) -> str:
        return text


class _HumanActor:
    client_id = "ada-client"
    transport_user_id = "@ada:switch.local"

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, dict[str, Any]]] = []

    async def send_event(
        self, transport_room_id: str, event_type: str, content: dict[str, Any]
    ) -> str:
        self.rows.append((transport_room_id, event_type, content))
        return f"$command-{len(self.rows)}"


async def _core(
    world: _World, room: tuple[str, str] | None
) -> tuple[CollaborationCore, _Adapter, _HumanActor, list[object]]:
    adapter = _Adapter()
    human = _HumanActor()
    created: list[object] = []
    core = CollaborationCore.__new__(CollaborationCore)
    core._bridge_id = world.bridge_id
    core._bridge_type = "slack"
    core._bridge_tenant_id = TENANT_ZERO_ID
    core._session_factory = world.session_factory
    core._external_user_store = ExternalUserStore()
    core._user_store = UserStore()
    core._receipts = MessagingEventReceiptStore()
    core._room_store = RoomStore()
    core._room_service = room_service(world.session_factory, BuddyChatBridges())
    core._adapter = adapter  # type: ignore[assignment]
    core._channel_to_room = {} if room is None else {CHAT: room}
    core._room_tenants = {} if room is None else {room[0]: TENANT_ZERO_ID}
    core._channel_locks = {}
    core._mapping_stamps = 0
    core._mapping_stamped = {}
    core._reloaded_stamp = 0
    core._pending_message_maps = {}
    with_lobby_pacing(core)

    async def remember_nobody(sender_id: str, sender_name: str) -> None:
        return None

    async def no_room(**kwargs: object) -> None:
        created.append(kwargs)
        raise AssertionError("a command in the app's direct chat made a room")

    async def ensure_human_in_room(**_kw: object) -> _HumanActor:
        return human

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    core._remember_lobby_sender = remember_nobody  # type: ignore[method-assign]
    core._create_room_for_channel = no_room  # type: ignore[method-assign]
    core._ensure_human_in_room = ensure_human_in_room  # type: ignore[method-assign]
    core._event_for_external_post = nothing  # type: ignore[method-assign]
    core._record_message_map = nothing  # type: ignore[method-assign]
    return core, adapter, human, created


def _command(command: str, args: str = "", sender: str = "U-ada") -> InboundCommand:
    return InboundCommand(
        channel_id=CHAT,
        channel_type="lobby",
        sender_id=sender,
        sender_name="ada",
        command=command,
        args=args,
        message_ref=f"{CHAT}:{uuid.uuid4().hex[:6]}",
    )


def _commands_run(human: _HumanActor) -> list[str]:
    return [
        str(content["command"])
        for _room_id, event_type, content in human.rows
        if event_type == "com.switch.command"
    ]


def _told_to_slow_down(adapter: _Adapter) -> list[str]:
    """The commands whose answer said they were not run for coming past the
    limit, and to wait a minute."""
    return [
        cmd.command
        for cmd, text in adapter.answers
        if text.startswith(f"🚫 Your `{cmd.command}` command was not run.")
        and f"limited to {LOBBY_COMMANDS_PER_MINUTE} a minute" in text
        and "Wait a minute" in text
    ]


class TestTheSendersOwnBuddyRoom:
    @pytest.mark.parametrize("command", ["reset", "interrupt", "compact", "help"])
    async def test_a_command_runs_in_the_room(
        self, world: _World, command: str
    ) -> None:
        room = await _room(world, world.ada)
        core, adapter, human, created = await _core(world, room)

        await core._handle_inbound_command(_command(command, "@switch-buddy-ada"))

        assert [(r[0], r[1]) for r in human.rows] == [(room[1], "com.switch.command")]
        assert _commands_run(human) == [command]
        assert adapter.notices == []
        assert created == []

    async def test_start_is_still_only_the_hello(self, world: _World) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        await core._handle_inbound_command(_command("start"))

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE]

    async def test_an_account_command_is_still_an_account_command(
        self, world: _World
    ) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        await core._handle_inbound_command(_command("unlink-account"))

        assert human.rows == []
        assert adapter.notices == []
        ((_, answer),) = adapter.answers
        assert "ada" in answer


class TestABuddyChatStaysThePersonAndTheirBuddy:
    async def test_inviting_an_agent_is_refused_and_nothing_runs(
        self, world: _World
    ) -> None:
        core, adapter, human, created = await _core(
            world, await _room(world, world.ada)
        )

        await core._handle_inbound_command(_command("invite-agent", "@release-bot"))

        assert human.rows == []
        assert created == []
        assert [n[1] for n in adapter.notices] == [BUDDY_CHAT_REFUSAL]
        assert BUDDY_CHAT_REFUSAL == (
            "🚫 This chat is just you and your switch-buddy, so it can't take "
            "other agents or room changes. Ask your buddy, or use a room in "
            "Switch."
        )

    @pytest.mark.parametrize("command", sorted(BUDDY_CHAT_REFUSED_COMMANDS))
    async def test_every_room_change_is_refused(
        self, world: _World, command: str
    ) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        await core._handle_inbound_command(_command(command, "@someone"))

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [BUDDY_CHAT_REFUSAL]

    async def test_a_session_control_still_runs(self, world: _World) -> None:
        room = await _room(world, world.ada)
        core, adapter, human, _ = await _core(world, room)

        await core._handle_inbound_command(_command("invite-agent", "@release-bot"))
        await core._handle_inbound_command(_command("reset", "@switch-buddy-ada"))

        assert _commands_run(human) == ["reset"]
        assert [n[1] for n in adapter.notices] == [BUDDY_CHAT_REFUSAL]

    def test_every_refused_command_is_a_real_one(self) -> None:
        assert BUDDY_CHAT_REFUSED_COMMANDS <= set(COMMANDS_BY_NAME)

    async def test_someone_else_s_room_gets_the_lobby_notice_instead(
        self, world: _World
    ) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.bob))

        await core._handle_inbound_command(_command("invite-agent", "@release-bot"))

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE]


class TestARoomTheSenderDoesNotOwn:
    @pytest.mark.parametrize("owner", ["bob", None])
    async def test_gets_the_notice_and_runs_nothing(
        self, world: _World, owner: str | None
    ) -> None:
        owner_id = world.bob if owner == "bob" else None
        core, adapter, human, created = await _core(world, await _room(world, owner_id))

        await core._handle_inbound_command(_command("reset", "@switch-buddy-ada"))

        assert human.rows == []
        assert created == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE]

    async def test_a_former_member_owns_nothing_here(self, world: _World) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))
        await _leave(world, world.ada)

        await core._handle_inbound_command(_command("reset", "@switch-buddy-ada"))

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE]

    async def test_a_former_members_link_leaves_a_current_ones_standing(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            account = (
                await session.execute(
                    select(ExternalUser).where(
                        ExternalUser.bridge_id == world.bridge_id,
                        ExternalUser.external_user_id == "U-ada",
                    )
                )
            ).scalar_one()
            session.add(
                ExternalUserClaim(
                    external_user_id=account.id,
                    user_id=world.bob,
                    verified_at=datetime.now(UTC),
                )
            )
            await session.commit()
        await _leave(world, world.bob)
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        await core._handle_inbound_command(_command("reset", "@switch-buddy-ada"))

        assert _commands_run(human) == ["reset"]
        assert adapter.notices == []

    async def test_a_sender_linked_to_nobody_owns_nothing(self, world: _World) -> None:
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        await core._handle_inbound_command(
            _command("reset", "@switch-buddy-ada", sender="U-stranger")
        )

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE]

    @pytest.mark.parametrize("owner", ["nobody", "bob"])
    async def test_an_agent_change_is_not_shown_or_run_there(
        self, world: _World, owner: str
    ) -> None:
        """Even only asking what a waiting change is would show it to someone
        it wasn't posted for."""
        owner_id = world.bob if owner == "bob" else None
        core, adapter, human, _ = await _core(world, await _room(world, owner_id))

        for args in ("@helper", "@helper confirm nonce-1"):
            await core._handle_inbound_command(_command(CONFIRM_COMMAND, args))

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE] * 2


class TestLettingGoOfAChatsRoom:
    @pytest.mark.parametrize("gone", [False, True], ids=["room stays", "room gone"])
    async def test_the_chat_is_no_longer_linked_to_it(
        self, world: _World, gone: bool
    ) -> None:
        """A room that is gone has nothing to unlink, which would fail on it
        and leave every later message from the chat failing the same way."""
        room = await _room(world, world.bob)
        core, _, _, _ = await _core(world, room)
        core._room_to_channel = {room: CHAT}
        unlinked: list[str] = []

        async def unlink(room_id: str) -> None:
            unlinked.append(room_id)

        core._room_service = SimpleNamespace(unlink_bridge_from_room=unlink)  # type: ignore[assignment]
        if gone:
            async with world.session_factory() as session:
                await session.execute(delete(Room).where(Room.id == room[0]))
                await session.commit()

        await core._let_go_of_lobby_room(CHAT, room)

        assert unlinked == ([] if gone else [room[0]])
        assert core._channel_to_room == {}
        assert core._room_to_channel == {}


async def test_a_chat_with_no_room_gets_the_notice_and_no_room(
    world: _World,
) -> None:
    core, adapter, human, created = await _core(world, None)

    for command in ("reset", CONFIRM_COMMAND):
        await core._handle_inbound_command(_command(command, "@switch-buddy-ada"))

    assert created == []
    assert human.rows == []
    assert [n[1] for n in adapter.notices] == [LOBBY_DEPRECATION_NOTICE] * 2
    assert core._channel_to_room == {}


async def test_an_agent_change_press_in_the_buddy_chat_runs_there(
    world: _World,
) -> None:
    """Approve on an agent change notice the buddy posted in its owner's
    direct chat runs the confirmation in that room, as typing it there does."""
    room = await _room(world, world.ada)
    core, adapter, human, _ = await _core(world, room)
    commands: list[InboundCommand] = []

    async def handle(cmd: InboundCommand) -> None:
        commands.append(cmd)
        await CollaborationCore._handle_inbound_command(core, cmd)

    async def channel_type(channel_id: str) -> str:
        return "lobby"

    async def external_post(event_id: str) -> str:
        return f"post-of-{event_id}"

    core._handle_inbound_command = handle  # type: ignore[method-assign]
    adapter.get_channel_type = channel_type  # type: ignore[attr-defined]
    core._external_post_for_event = external_post  # type: ignore[method-assign]
    told: list[str] = []

    async def tell(text: str) -> None:
        told.append(text)

    nonce = "n0nce"
    card = SimpleNamespace(
        content={
            AGENT_CHANGE_KEY: {
                "agent": "helper",
                "nonce": nonce,
                "owner_id": world.ada,
                "owner": "Ada",
            }
        },
        thread_root_event_id=None,
    )
    interaction = SimpleNamespace(
        channel_id=CHAT,
        sender_id="U-ada",
        sender_name="ada",
        action_id=f"{UI_ACTION_PREFIX}confirm",
        value=nonce,
        interaction_id="i-1",
    )

    await core._press_agent_change(interaction, card, "$notice", tell)  # type: ignore[arg-type]

    assert told == []
    assert [c.channel_type for c in commands] == ["lobby"]
    assert _commands_run(human) == [CONFIRM_COMMAND]
    assert human.rows[0][2]["args"] == f"helper confirm {nonce}"
    assert adapter.notices == []


class TestCommandsArePacedPerSender:
    """Every answer is a call against the bot's budget at its platform, so one
    person typing on in the app's direct chat is not answered at every
    command: past `LOBBY_COMMANDS_PER_MINUTE` in a minute the rest are not
    run, the first of them is answered once with why, and the next minute
    starts afresh. Stopping an agent in one's own buddy room always works."""

    async def test_past_the_limit_a_command_is_not_run_and_only_the_first_is_told(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: now[0])
        core, adapter, human, _ = await _core(world, None)

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 2):
            await core._handle_inbound_command(_command("help"))

        assert len(adapter.notices) == LOBBY_COMMANDS_PER_MINUTE
        assert _told_to_slow_down(adapter) == ["help"]
        assert len(adapter.answers) == 1
        assert human.rows == []

        now[0] += 61.0
        await core._handle_inbound_command(_command("help"))
        assert len(adapter.notices) == LOBBY_COMMANDS_PER_MINUTE + 1

    async def test_someone_typing_on_steadily_is_told_once(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A command every nine seconds is just past the limit: the ones not
        run keep the minute full, so nothing more runs, and the sender is
        told once rather than at every command. Once they wait a minute it
        runs again, and the next run past the limit is told again."""
        now = [1000.0]
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: now[0])
        core, adapter, _, _ = await _core(world, None)

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 14):
            await core._handle_inbound_command(_command("help"))
            now[0] += 9.0

        assert len(adapter.notices) == LOBBY_COMMANDS_PER_MINUTE
        assert _told_to_slow_down(adapter) == ["help"]
        assert len(adapter.answers) == 1

        now[0] += 61.0
        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 1):
            await core._handle_inbound_command(_command("help"))

        assert len(adapter.notices) == 2 * LOBBY_COMMANDS_PER_MINUTE
        assert _told_to_slow_down(adapter) == ["help", "help"]
        assert len(adapter.answers) == 2

    async def test_one_the_app_spares_is_not_told_either(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Telling a stranger to slow down is a notice in the app's direct
        chat like any other: never to someone the adapter spares (a contact
        Signal would not greet), and counted against the day's cap."""
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: 1000.0)
        core, adapter, _, _ = await _core(world, None)

        async def spared(external_user_id: str) -> bool:
            return False

        adapter.may_greet = spared  # type: ignore[attr-defined]
        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 2):
            await core._handle_inbound_command(_command("help", sender="U-stranger"))

        assert _told_to_slow_down(adapter) == []

    async def test_an_account_command_counts_too(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: 1000.0)
        core, adapter, _, _ = await _core(world, None)

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 2):
            await core._handle_inbound_command(
                _command("link-account", "000000", sender="U-stranger")
            )

        assert len(adapter.answers) == LOBBY_COMMANDS_PER_MINUTE + 1
        assert _told_to_slow_down(adapter) == ["link-account"]

    @pytest.mark.parametrize("stop", sorted(STOP_COMMANDS))
    async def test_the_owner_can_still_stop_their_buddy(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, stop: str
    ) -> None:
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: 1000.0)
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 1):
            await core._handle_inbound_command(_command("help"))
        for _ in range(2):
            await core._handle_inbound_command(_command(stop))

        assert _commands_run(human) == ["help"] * LOBBY_COMMANDS_PER_MINUTE + [stop] * 2
        assert _told_to_slow_down(adapter) == ["help"]
        assert len(adapter.answers) == 1

    async def test_someone_else_typing_stop_on_is_still_paced(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stop command from someone who does not own the room is answered
        with the lobby notice, a call against the bot's budget like any
        other answer, so it is held to the limit like any other command."""
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: 1000.0)
        core, adapter, human, _ = await _core(world, await _room(world, world.ada))

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 3):
            await core._handle_inbound_command(
                _command("interrupt", sender="U-stranger")
            )

        assert human.rows == []
        assert [n[1] for n in adapter.notices] == (
            [LOBBY_DEPRECATION_NOTICE] * LOBBY_COMMANDS_PER_MINUTE
        )
        assert _told_to_slow_down(adapter) == ["interrupt"]
        assert len(adapter.answers) == 1

    async def test_one_sender_does_not_spend_another_senders_allowance(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(collaboration_core.time, "monotonic", lambda: 1000.0)
        core, adapter, _, _ = await _core(world, None)

        for _ in range(LOBBY_COMMANDS_PER_MINUTE + 1):
            await core._handle_inbound_command(_command("help", sender="U-bob"))
        await core._handle_inbound_command(_command("help"))

        assert len(adapter.notices) == LOBBY_COMMANDS_PER_MINUTE + 1
