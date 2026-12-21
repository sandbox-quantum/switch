"""A Switch app added to a channel whose room runs through another app of the
same channel (two Slack apps in one Enterprise org) takes that room over
instead of making a second one, and brings its people across with their
account links. Anything else that reaches the new app there leaves the room
where it is. `RoomService.take_over_room` does the database half; these pin
the bridge's half."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.inbound_limits import (
    DEFAULT_INBOUND_LIMITS,
    BridgeLimitReached,
)
from switch_core.bridges.collaboration.models import (
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
)
from switch_core.db.audit import AuditAction
from switch_core.db.models import require_tenant_id
from switch_core.room_service import TakenOver

CHANNEL = "C1"
NEW_BRIDGE = "bridge-new"
OLD_BRIDGE = "bridge-old"
TENANT = "tenant-1"
ROOM = SimpleNamespace(
    id="room-1",
    tenant_id=TENANT,
    bridge_id=OLD_BRIDGE,
    transport_room_id="!room-1:switch.local",
)


def _person(slack_id: str, name: str) -> SimpleNamespace:
    """An account of the old bridge in the room."""
    return SimpleNamespace(
        id=f"old-{slack_id}",
        external_user_id=slack_id,
        external_username=name,
        bridge_id=OLD_BRIDGE,
        client_id=f"client-old-{slack_id}",
    )


def _taken(*people: SimpleNamespace, complete: bool = True) -> TakenOver:
    return TakenOver(
        room_id=ROOM.id,
        transport_room_id=ROOM.transport_room_id,
        tenant_id=TENANT,
        from_bridge_id=OLD_BRIDGE,
        from_display_name="Old Switch",
        people=list(people),  # type: ignore[arg-type]
        complete=complete,
    )


class _Adapter:
    rooms_only_for_linked_members = False

    def __init__(self, *, refuse_notices: bool = False) -> None:
        self.notices: list[tuple[str, str]] = []
        self.threads: list[str | None] = []
        self.answers: list[tuple[InboundCommand, str]] = []
        self._refuse_notices = refuse_notices

    def invite_may_follow_the_add(self) -> bool:
        return False

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
    ) -> str:
        if self._refuse_notices:
            raise RuntimeError("not_in_channel")
        self.notices.append((channel_id, content))
        self.threads.append(thread_root_id)
        return f"{channel_id}:1.1"

    async def answer_command(self, cmd: InboundCommand, text: str) -> None:
        self.answers.append((cmd, text))


class _Session:
    def __init__(self, commits: list[_Session]) -> None:
        self._commits = commits

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self._commits.append(self)


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The audit events the bridge records, by their arguments."""
    recorded: list[dict[str, Any]] = []

    async def record_audit_event(session: object, **kwargs: Any) -> None:
        recorded.append({"session": session, **kwargs})

    monkeypatch.setattr(collaboration_core, "record_audit_event", record_audit_event)
    return recorded


def _core(
    *,
    elsewhere: object | None = ROOM,
    taken: TakenOver | None = None,
    refuse_notices: bool = False,
) -> Any:
    """A CollaborationCore with only what the paths under test touch."""
    core: Any = CollaborationCore.__new__(CollaborationCore)
    core._provisioning_channels = set()
    core._channel_to_room = {}
    core._room_to_channel = {}
    core._mapping_stamps = 0
    core._mapping_stamped = {}
    core._reloaded_stamp = 0
    core._room_tenants = {}
    core._channel_locks = {}
    core._bridge_id = NEW_BRIDGE
    core._bridge_tenant_id = TENANT
    core._bridge_display_name = "Org Switch"
    core._inbound_limits = DEFAULT_INBOUND_LIMITS
    core._adapter = _Adapter(refuse_notices=refuse_notices)

    looked_up_under: list[str] = []

    async def room_for_channel_elsewhere(
        bridge_id: str, external_channel_id: str
    ) -> object | None:
        looked_up_under.append(require_tenant_id())
        return elsewhere

    new_room = SimpleNamespace(
        id="room-new", tenant_id=TENANT, transport_room_id="!room-new:switch.local"
    )
    core._room_service = SimpleNamespace(
        room_for_channel_elsewhere=AsyncMock(side_effect=room_for_channel_elsewhere),
        take_over_room=AsyncMock(return_value=taken or _taken()),
        let_go_of_people=AsyncMock(return_value=0),
        create_room=AsyncMock(return_value=SimpleNamespace(room=new_room)),
    )
    core.looked_up_under = looked_up_under
    core._adopt_existing_room = AsyncMock(return_value=None)
    core._resolve_agents_for_channel = AsyncMock(return_value=["agent-1"])
    core._owner_from_platform_account = AsyncMock(return_value=None)
    core.synced = []
    core._sync_members_soon = lambda channel_ids: core.synced.append(channel_ids)

    core.commits = []
    core._session_factory = lambda: _Session(core.commits)
    core._agent_store = SimpleNamespace(
        get_by_name=AsyncMock(return_value=SimpleNamespace(id="agent-1"))
    )

    async def ensure_external_user(
        *, external_user_id: str, external_username: str
    ) -> SimpleNamespace:
        return SimpleNamespace(
            id=f"new-{external_user_id}",
            external_user_id=external_user_id,
            external_username=external_username,
        )

    core.ensure_external_user = AsyncMock(side_effect=ensure_external_user)
    core._external_user_store = SimpleNamespace(carry_claims=AsyncMock(return_value=[]))
    core._ensure_human_in_room = AsyncMock(return_value=object())
    return core


def _command(
    command: str,
    args: str = "",
    *,
    slash: bool = True,
    running_post: str | None = "C1:9.9",
) -> InboundCommand:
    """A slash command, which reaches this app alone, under the "Running" post
    it made; or, `slash=False`, one typed in the channel, which every app
    there gets."""
    return InboundCommand(
        channel_id=CHANNEL,
        channel_type="channel_public",
        sender_id="U1",
        sender_name="ada",
        command=command,
        args=args,
        message_ref=running_post if slash else "C1:8.8",
        only_this_app=slash,
    )


# ── Adding the app takes the room over ───────────────────────────────────────


async def test_adding_the_app_takes_over_the_room_another_app_holds() -> None:
    core = _core()

    await CollaborationCore._handle_app_joined_channel(
        core,
        InboundAppJoin(
            channel_id=CHANNEL, channel_type="channel_public", channel_name="general"
        ),
    )

    core._room_service.room_for_channel_elsewhere.assert_awaited_once_with(
        NEW_BRIDGE, CHANNEL
    )
    assert core.looked_up_under == [TENANT]
    core._room_service.take_over_room.assert_awaited_once_with(
        ROOM.id, bridge_id=NEW_BRIDGE
    )
    core._room_service.create_room.assert_not_awaited()
    assert core._adapter.notices == [
        (
            CHANNEL,
            "This channel's Switch room now runs through this app instead of "
            "Old Switch. Its agents, history and threads came with it.",
        )
    ]
    # Whoever is in the channel and the old app never saw comes in too.
    assert core.synced == [[CHANNEL]]


async def test_taking_over_answers_with_the_moved_rooms_ids() -> None:
    core = _core()

    result = await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        app_joined=True,
    )

    assert result == (ROOM.id, ROOM.transport_room_id)


async def test_a_room_of_this_app_is_adopted_before_looking_elsewhere() -> None:
    core = _core()
    core._adopt_existing_room = AsyncMock(return_value=("room-own", "!own:switch"))

    result = await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        app_joined=True,
    )

    assert result == ("room-own", "!own:switch")
    core._room_service.room_for_channel_elsewhere.assert_not_awaited()
    core._room_service.take_over_room.assert_not_awaited()


async def test_a_take_over_that_fails_says_so_and_makes_no_room(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = _core()
    core._room_service.take_over_room.side_effect = RuntimeError("channel in use")

    with caplog.at_level(logging.ERROR):
        result = await CollaborationCore._create_room_for_channel(
            core,
            acting_sender_id=None,
            channel_id=CHANNEL,
            channel_type="channel_public",
            app_joined=True,
        )

    assert result is None
    core._room_service.create_room.assert_not_awaited()
    core._room_service.let_go_of_people.assert_not_awaited()
    assert core.synced == []
    assert [text for _channel, text in core._adapter.notices] == [
        "Switch couldn't move this channel's room over to this app, so it still "
        "runs through the other Switch app here. A Switch admin can find why in "
        "the server's log."
    ]
    assert "Could not move room room-1" in caplog.text


async def test_a_move_that_fails_part_way_says_so_and_still_carries_people() -> None:
    ada = _person("U1", "ada")
    core = _core(taken=_taken(ada, complete=False))

    result = await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        app_joined=True,
    )

    assert result == (ROOM.id, ROOM.transport_room_id)
    core._room_service.let_go_of_people.assert_awaited_once_with(
        ROOM.id, bridge_id=OLD_BRIDGE
    )
    assert [text for _channel, text in core._adapter.notices] == [
        "This channel's Switch room now runs through this app instead of Old "
        "Switch, but part of the move failed, so some of it may not work here "
        "yet. A Switch admin can find why in the server's log."
    ]
    assert core.synced == [[CHANNEL]]


async def test_a_notice_the_platform_refuses_does_not_undo_the_take_over(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = _core(refuse_notices=True)

    with caplog.at_level(logging.WARNING):
        result = await CollaborationCore._create_room_for_channel(
            core,
            acting_sender_id=None,
            channel_id=CHANNEL,
            channel_type="channel_public",
            app_joined=True,
        )

    assert result == (ROOM.id, ROOM.transport_room_id)
    assert f"Could not tell Org Switch channel {CHANNEL}" in caplog.text


# ── Anything else leaves the room where it is ────────────────────────────────


async def test_a_message_or_command_path_leaves_the_room_with_the_other_app() -> None:
    core = _core()

    result = await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        channel_name="general",
    )

    assert result is None
    core._room_service.take_over_room.assert_not_awaited()
    core._room_service.create_room.assert_not_awaited()
    assert core._adapter.notices == []


async def test_an_agent_joining_leaves_the_room_with_the_other_app() -> None:
    core = _core()

    await CollaborationCore._handle_agent_joined_channel(
        core,
        InboundAgentJoin(
            channel_id=CHANNEL,
            channel_type="channel_public",
            agent_name="helper",
            adder_unknown=False,
        ),
    )

    core._room_service.room_for_channel_elsewhere.assert_awaited_once_with(
        NEW_BRIDGE, CHANNEL
    )
    core._room_service.take_over_room.assert_not_awaited()
    core._room_service.create_room.assert_not_awaited()


async def test_with_no_room_elsewhere_a_room_is_made_as_before() -> None:
    core = _core(elsewhere=None)

    result = await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        channel_name="general",
        app_joined=True,
    )

    assert result == ("room-new", "!room-new:switch.local")
    core._room_service.take_over_room.assert_not_awaited()
    core._room_service.create_room.assert_awaited_once()
    config = core._room_service.create_room.await_args.args[0]
    assert (config.bridge_id, config.external_channel_id, config.name) == (
        NEW_BRIDGE,
        CHANNEL,
        "Org Switch: general",
    )
    assert core._channel_to_room[CHANNEL] == ("room-new", "!room-new:switch.local")


# ── A slash command there says to type the ! form ────────────────────────────


@pytest.mark.parametrize(
    ("command", "args", "typed"),
    [
        ("invite-agent", "@helper", "`!invite-agent @helper`"),
        ("list-agents", "", "`!list-agents`"),
    ],
)
async def test_a_command_where_another_app_runs_the_room_says_to_type_it(
    command: str, args: str, typed: str
) -> None:
    core = _core()

    await CollaborationCore._handle_inbound_command(core, _command(command, args))

    core._room_service.take_over_room.assert_not_awaited()
    core._room_service.create_room.assert_not_awaited()
    # Under the "Running" post, where the command said its result would be.
    assert core._adapter.answers == []
    assert core._adapter.threads == ["C1:9.9"]
    [(channel, text)] = core._adapter.notices
    assert channel == CHANNEL
    assert "runs through another Switch app here" in text
    assert typed in text


async def test_a_slash_command_with_no_post_of_its_own_is_answered_privately() -> None:
    core = _core()

    await CollaborationCore._handle_inbound_command(
        core, _command("invite-agent", "@helper", running_post=None)
    )

    assert core._adapter.notices == []
    [(answered, text)] = core._adapter.answers
    assert answered.command == "invite-agent"
    assert "`!invite-agent @helper`" in text


async def test_a_typed_command_is_left_to_the_app_with_the_room() -> None:
    """Typed, it reached the other app too, which runs it: telling the person
    to type what they just typed would only confuse them."""
    core = _core()

    await CollaborationCore._handle_inbound_command(
        core, _command("invite-agent", "@helper", slash=False)
    )

    assert core._adapter.answers == []
    assert core._adapter.notices == []
    core._room_service.create_room.assert_not_awaited()


async def test_a_command_with_no_room_for_another_reason_gets_no_such_answer() -> None:
    # The channel is being made a room by Switch right now: no room yet, and
    # none elsewhere either.
    core = _core(elsewhere=None)
    core._provisioning_channels = {CHANNEL}

    await CollaborationCore._handle_inbound_command(
        core, _command("invite-agent", "@helper")
    )

    assert core._adapter.answers == []
    core._room_service.create_room.assert_not_awaited()


# ── Its people come with it ──────────────────────────────────────────────────


async def test_each_person_comes_across_with_their_links(
    audit: list[dict[str, Any]],
) -> None:
    ada, bo = _person("U1", "ada"), _person("U2", "bo")
    taken = _taken(ada, bo)
    core = _core(taken=taken)
    links = {"old-U1": ["user-a"], "old-U2": ["user-b", "user-c"]}
    core._external_user_store.carry_claims.side_effect = (
        lambda session, *, from_external_user_id, to_external_user_id: links[
            from_external_user_id
        ]
    )

    carried = await CollaborationCore._carry_people(core, taken)

    assert carried == (2, 3)
    assert [c.kwargs for c in core.ensure_external_user.await_args_list] == [
        {"external_user_id": "U1", "external_username": "ada"},
        {"external_user_id": "U2", "external_username": "bo"},
    ]
    assert [
        (c.kwargs["from_external_user_id"], c.kwargs["to_external_user_id"])
        for c in core._external_user_store.carry_claims.await_args_list
    ] == [("old-U1", "new-U1"), ("old-U2", "new-U2")]
    assert [c.kwargs for c in core._ensure_human_in_room.await_args_list] == [
        {
            "external_user_id": slack_id,
            "external_username": name,
            "room_id": ROOM.id,
            "transport_room_id": ROOM.transport_room_id,
            "quiet": True,
        }
        for slack_id, name in (("U1", "ada"), ("U2", "bo"))
    ]
    core._room_service.let_go_of_people.assert_awaited_once_with(
        ROOM.id, bridge_id=OLD_BRIDGE
    )

    assert [
        (event["action"], event["target_type"], event["target_id"]) for event in audit
    ] == [
        (AuditAction.BRIDGE_IDENTITY_CLAIMED, "external_user", "new-U1"),
        (AuditAction.BRIDGE_IDENTITY_CLAIMED, "external_user", "new-U2"),
        (AuditAction.BRIDGE_IDENTITY_CLAIMED, "external_user", "new-U2"),
    ]
    assert [event["details"]["user_id"] for event in audit] == [
        "user-a",
        "user-b",
        "user-c",
    ]
    assert all(event["tenant_id"] == TENANT for event in audit)
    assert all(event["actor_user_id"] is None for event in audit)
    # Each person's links land with the events that record them.
    assert {id(event["session"]) for event in audit} <= {id(s) for s in core.commits}
    assert audit[0]["details"] == {
        "bridge_id": NEW_BRIDGE,
        "user_id": "user-a",
        "by": "room_moved",
        "from_bridge_id": OLD_BRIDGE,
        "from_external_user_id": "old-U1",
        "room_id": ROOM.id,
    }


async def test_a_person_with_no_links_writes_no_audit_event(
    audit: list[dict[str, Any]],
) -> None:
    taken = _taken(_person("U1", "ada"))
    core = _core(taken=taken)

    assert await CollaborationCore._carry_people(core, taken) == (1, 0)
    assert audit == []


@pytest.mark.parametrize(
    "refusal",
    [
        BridgeLimitReached("people limit"),
        ValueError("name is an agent's"),
        RuntimeError("database went away"),
    ],
)
async def test_someone_who_cannot_come_in_does_not_stop_the_rest(
    refusal: Exception,
    caplog: pytest.LogCaptureFixture,
    audit: list[dict[str, Any]],
) -> None:
    ada, bo = _person("U1", "ada"), _person("U2", "bo")
    taken = _taken(ada, bo)
    core = _core(taken=taken)
    core._external_user_store.carry_claims.return_value = ["user-b"]
    real = core.ensure_external_user.side_effect

    async def refuse_ada(**kwargs: str) -> SimpleNamespace:
        if kwargs["external_user_id"] == "U1":
            raise refusal
        return await real(**kwargs)

    core.ensure_external_user.side_effect = refuse_ada

    with caplog.at_level(logging.WARNING):
        carried = await CollaborationCore._carry_people(core, taken)

    assert carried == (1, 1)
    assert [
        c.kwargs["external_user_id"] for c in core._ensure_human_in_room.await_args_list
    ] == ["U2"]
    # Every one of the old app's accounts leaves the room, the one left out
    # too: the member sync brings that person in when it can.
    core._room_service.let_go_of_people.assert_awaited_once_with(
        ROOM.id, bridge_id=OLD_BRIDGE
    )
    assert (
        "Could not bring ada (U1) into room room-1" in caplog.text
        or "Failed bringing ada (U1) into room room-1" in caplog.text
    )


async def test_someone_whose_actor_does_not_come_up_is_not_counted(
    audit: list[dict[str, Any]],
) -> None:
    taken = _taken(_person("U1", "ada"))
    core = _core(taken=taken)
    core._external_user_store.carry_claims.return_value = ["user-a"]
    core._ensure_human_in_room.return_value = None

    assert await CollaborationCore._carry_people(core, taken) == (0, 1)


async def test_a_take_over_carries_its_people_before_saying_it_is_done() -> None:
    ada = _person("U1", "ada")
    core = _core(taken=_taken(ada))
    order: list[str] = []
    core._room_service.let_go_of_people.side_effect = lambda *a, **k: order.append(
        "let go"
    )
    real_admin_message = core._adapter.admin_message

    async def admin_message(channel_id: str, content: str, *a: Any, **k: Any) -> str:
        order.append("notice")
        return await real_admin_message(channel_id, content)

    core._adapter.admin_message = admin_message

    await CollaborationCore._create_room_for_channel(
        core,
        acting_sender_id=None,
        channel_id=CHANNEL,
        channel_type="channel_public",
        app_joined=True,
    )

    core.ensure_external_user.assert_awaited_once()
    assert order == ["let go", "notice"]
