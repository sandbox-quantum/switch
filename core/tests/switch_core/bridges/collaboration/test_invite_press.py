"""A press on an Invite button under one of Switch's notices is the presser
typing `!invite-agent` for that agent: the same rule decides, the agent is
added and the room told who added it, the notice is drawn again from who is
in the room, and an agent invited from the notice saying it was not in the
room is handed the message that tagged it. A refusal is told to the presser
alone and changes nothing."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.inbound_limits import BridgeLimitReached
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.clients.admin_messages import ADMIN_MARKER
from switch_core.invite_offers import (
    InviteOffer,
    invite_card,
    invite_offers_content,
)
from switch_core.room_service import RoomAgentsFull
from switch_core.transport import InboundMessage as TransportMessage
from switch_core.ui_spec import UISpec, card_buttons

TRANSPORT_ROOM = "!r:switch.local"
NOTICE_REF = "C1:200.0"
HELPER = SimpleNamespace(id="agent-1", name="helper", display_name="Helper")
REVIEWER = SimpleNamespace(id="agent-2", name="reviewer", display_name="Reviewer")
AGENTS = {agent.id: agent for agent in (HELPER, REVIEWER)}
OFFERS = [
    InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask"),
    InviteOffer(agent_id=REVIEWER.id, agent_label="Reviewer", message_id="$ask"),
]


@contextlib.asynccontextmanager
async def _session() -> AsyncIterator[Any]:
    yield SimpleNamespace()


class _Rooms:
    def __init__(self, agent_ids: list[str], **state: Any) -> None:
        self.agent_ids = agent_ids
        self.room = SimpleNamespace(
            **{"id": "room-uuid", "frozen_at": None, "archived_at": None, **state}
        )

    async def get(self, session: Any, room_id: str) -> Any:
        assert room_id == "room-uuid"
        return self.room

    async def get_agent_ids(self, session: Any, room_id: str) -> list[str]:
        assert room_id == "room-uuid"
        return list(self.agent_ids)


class _Agents:
    async def get(self, session: Any, agent_id: str) -> Any:
        return AGENTS.get(agent_id)


class _RoomService:
    def __init__(self, rooms: _Rooms) -> None:
        self.rooms = rooms
        self.added: list[list[str]] = []
        # What the next add does instead of adding: put nobody in (0), or
        # raise.
        self.answer: int | Exception | None = None

    async def add_agents_to_room(
        self,
        room_id: str,
        *,
        agent_names: list[str],
        once_recorded: Callable[[], Awaitable[None]],
    ) -> int:
        self.added.append(agent_names)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer == 0:
            return 0
        await once_recorded()
        self.rooms.agent_ids.extend(
            a.id for a in AGENTS.values() if a.name in agent_names
        )
        return len(agent_names)


class _Provisioning:
    def __init__(self) -> None:
        self.handed: list[tuple[str, str, str, str]] = []

    async def hand_over(
        self, tenant_id: str, room_id: str, message_id: str, agent_id: str
    ) -> None:
        self.handed.append((tenant_id, room_id, message_id, agent_id))


def _card(offers: list[InviteOffer] = OFFERS, thread: str | None = "$ask") -> Any:
    return SimpleNamespace(
        content={
            ADMIN_MARKER: {"type": "absent_agent"},
            **invite_offers_content(offers),
        },
        thread_root_event_id=thread,
        body="Helper and Reviewer aren't in this room.",
    )


def _bridge(
    *,
    in_room: list[str] | None = None,
    channel_type: str = "channel_public",
    **room_state: Any,
) -> Any:
    rooms = _Rooms(in_room or [], **room_state)

    async def get_channel_type(channel_id: str) -> str:
        return channel_type

    async def room_tenant(room_id: str) -> str:
        return "tenant-1"

    redrawn: list[tuple[str, str]] = []
    room_told: list[tuple[str, str, str, str]] = []

    async def redraw(channel_id: str, notice_id: str) -> None:
        redrawn.append((channel_id, notice_id))

    async def tell_room_changed(
        room_id: str, transport_room_id: str, body: str, thread_root_id: str
    ) -> None:
        room_told.append((room_id, transport_room_id, body, thread_root_id))

    bridge = SimpleNamespace(
        _adapter=SimpleNamespace(get_channel_type=get_channel_type),
        _session_factory=_session,
        _room_store=rooms,
        _agent_store=_Agents(),
        _client_store=SimpleNamespace(),
        _external_user_store=SimpleNamespace(),
        _connections=SimpleNamespace(live_connection_ids=lambda: set()),
        _room_service=_RoomService(rooms),
        _provisioning=_Provisioning(),
        _room_tenant=room_tenant,
        _redraw_invite_notice=redraw,
        _tell_room_changed=tell_room_changed,
        told=[],
        redrawn=redrawn,
        room_told=room_told,
    )
    bridge._is_buddy_chat = lambda channel_id: CollaborationCore._is_buddy_chat(
        bridge, channel_id
    )
    bridge._invite_resolver = lambda: CollaborationCore._invite_resolver(bridge)
    return bridge


def _press(button: str = "invite-0", value: str = HELPER.id) -> InboundInteraction:
    return InboundInteraction(
        channel_id="C1",
        sender_id="U1",
        sender_name="alice",
        sender_display_name="Alice",
        action_id=f"switch.ui:{button}",
        value=value,
        message_ref=NOTICE_REF,
    )


async def _pressed(bridge: Any, press: InboundInteraction, card: Any = None) -> None:
    async def tell(text: str) -> None:
        bridge.told.append(text)

    await CollaborationCore._press_invite(
        bridge,
        press,
        card if card is not None else _card(),
        "$notice",
        ("room-uuid", TRANSPORT_ROOM),
        "@ext_alice:switch.local",
        tell,
    )


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    """What the invite rule answers, by agent id; allowed unless set."""
    answers: dict[str, str | None] = {}

    async def refusal(
        resolver: Any,
        session: Any,
        *,
        target: Any,
        room_id: str,
        sender: str,
        markdown: bool,
    ) -> str | None:
        assert sender == "@ext_alice:switch.local"
        assert markdown is False
        return answers.get(target.id)

    monkeypatch.setattr(collaboration_core, "chat_invite_refusal", refusal)
    return answers


async def test_a_press_adds_the_agent_tells_the_room_redraws_and_hands_over(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()

    await _pressed(bridge, _press())

    assert bridge._room_service.added == [["helper"]]
    assert bridge.room_told == [
        (
            "room-uuid",
            TRANSPORT_ROOM,
            "Alice added **Helper (`helper`)** to this room.",
            "$ask",
        )
    ]
    assert bridge.redrawn == [("C1", "$notice")]
    assert bridge._provisioning.handed == [("tenant-1", "room-uuid", "$ask", HELPER.id)]
    assert bridge.told == []


async def test_the_offer_comes_from_the_notice_not_the_press(
    refusals: dict[str, str | None],
) -> None:
    """A press naming the first button with another agent as its value is no
    button the notice drew."""
    bridge = _bridge()

    await _pressed(bridge, _press("invite-0", REVIEWER.id))

    assert bridge.told == ["That button isn't on this notice, so no agent was invited."]
    assert bridge._room_service.added == []


async def test_a_press_named_by_position_is_refused(
    refusals: dict[str, str | None],
) -> None:
    """A notice drawn again with fewer buttons no longer means what a
    position meant when it was pressed."""
    bridge = _bridge()

    await _pressed(bridge, _press("#1", ""))

    assert bridge.told == ["That button isn't on this notice, so no agent was invited."]
    assert bridge._room_service.added == []


async def test_a_press_on_the_welcome_hands_nothing_over(
    refusals: dict[str, str | None],
) -> None:
    welcome = [InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id=None)]
    bridge = _bridge()

    await _pressed(bridge, _press(), _card(welcome, thread=None))

    assert bridge._room_service.added == [["helper"]]
    # Said beside the welcome, which is its own thread root.
    assert bridge.room_told[0][3] == "$notice"
    assert bridge.redrawn == [("C1", "$notice")]
    assert bridge._provisioning.handed == []


async def test_a_refused_press_is_told_privately_and_changes_nothing(
    refusals: dict[str, str | None],
) -> None:
    refusals[HELPER.id] = (
        "You can't invite Helper (helper): it doesn't take requests from you."
    )
    bridge = _bridge()

    await _pressed(bridge, _press())

    assert bridge.told == [refusals[HELPER.id]]
    assert bridge._room_service.added == []
    assert bridge.room_told == []
    assert bridge.redrawn == []
    assert bridge._provisioning.handed == []


async def test_a_press_in_a_buddy_chat_is_refused_as_typing_it_is(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge(channel_type="lobby")

    await _pressed(bridge, _press())

    assert bridge.told == [collaboration_core.BUDDY_CHAT_REFUSAL]
    assert bridge._room_service.added == []
    assert bridge.room_told == []
    assert bridge.redrawn == []
    assert bridge._provisioning.handed == []


async def test_an_agent_already_in_the_room_is_handed_what_it_was_asked(
    refusals: dict[str, str | None],
) -> None:
    """Put in some other way since the notice: it is not added again, the
    notice catches up, and it still gets the message it was tagged in."""
    bridge = _bridge(in_room=[HELPER.id])

    await _pressed(bridge, _press())

    assert bridge._room_service.added == []
    assert bridge.told == ["Helper is already in this room."]
    assert bridge.room_told == []
    assert bridge.redrawn == [("C1", "$notice")]
    assert bridge._provisioning.handed == [("tenant-1", "room-uuid", "$ask", HELPER.id)]


async def test_a_press_that_loses_the_race_to_add_says_the_agent_is_in(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()
    bridge._room_service.answer = 0

    await _pressed(bridge, _press())

    assert bridge.told == ["Helper is already in this room."]
    assert bridge.room_told == []
    assert bridge.redrawn == [("C1", "$notice")]


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("frozen_at", "🧊 No agent was invited: a workspace admin has frozen"),
        ("archived_at", "No agent was invited: this room is archived"),
    ],
)
async def test_a_room_that_takes_no_posts_invites_nobody(
    refusals: dict[str, str | None], state: str, said: str
) -> None:
    bridge = _bridge(**{state: "2026-12-09"})

    await _pressed(bridge, _press())

    [told] = bridge.told
    assert told.startswith(said)
    assert bridge._room_service.added == []
    assert bridge.redrawn == []
    assert bridge._provisioning.handed == []


async def test_a_full_room_is_told_to_the_presser(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()
    bridge._room_service.answer = RoomAgentsFull("a room holds at most 50 agents.")

    await _pressed(bridge, _press())

    assert bridge.told == [
        "🚫 Helper can't join this room: a room holds at most 50 agents."
    ]
    assert bridge.redrawn == []


async def test_an_agent_that_no_longer_exists_is_not_invited(
    refusals: dict[str, str | None],
) -> None:
    gone = [InviteOffer(agent_id="gone", agent_label="Gone", message_id=None)]
    bridge = _bridge()

    await _pressed(bridge, _press("invite-0", "gone"), _card(gone))

    assert bridge.told == ["That agent no longer exists, so it wasn't invited."]
    assert bridge._room_service.added == []


async def test_a_hand_over_that_fails_is_told_once_the_agent_is_in(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()

    async def broken(*_args: Any) -> None:
        raise RuntimeError("database went away")

    bridge._provisioning.hand_over = broken

    await _pressed(bridge, _press())

    assert bridge._room_service.added == [["helper"]]
    assert bridge.redrawn == [("C1", "$notice")]
    assert bridge.told == [
        "Helper is in the room, but Switch couldn't pass it the message that "
        "tagged it. Mention it again to ask it."
    ]


# ── The card press path ─────────────────────────────────────────────────────


def _card_press_bridge(card: Any, *, human: Any = True) -> Any:
    pressed: list[tuple[Any, str, tuple[str, str], str]] = []
    told: list[str] = []

    class _Adapter:
        async def tell_actor(self, *args: Any) -> None:
            told.append(args[-1])

    async def event_for(ref: str) -> str | None:
        return "$notice" if ref == NOTICE_REF else None

    async def get_event(room_id: str, event_id: str) -> Any:
        assert (room_id, event_id) == (TRANSPORT_ROOM, "$notice")
        return card

    async def ensure_human(**_kw: Any) -> Any:
        if isinstance(human, Exception):
            raise human
        return SimpleNamespace(
            transport_user_id="@ext_alice:switch.local",
            transport=SimpleNamespace(get_event=get_event),
        )

    async def press_invite(
        interaction: Any,
        card: Any,
        card_event_id: str,
        room_ids: tuple[str, str],
        presser: str,
        tell: Any,
    ) -> None:
        pressed.append((card, card_event_id, room_ids, presser))

    return SimpleNamespace(
        _bridge_id="bridge-1",
        _adapter=_Adapter(),
        _channel_to_room={"C1": ("room-uuid", TRANSPORT_ROOM)},
        _event_for_external_post=event_for,
        _ensure_human_in_room=ensure_human,
        _press_invite=press_invite,
        pressed=pressed,
        told=told,
    )


async def test_a_press_on_an_invite_notice_goes_to_the_invite() -> None:
    card = _card()
    bridge = _card_press_bridge(card)

    await CollaborationCore._handle_card_press(bridge, _press())

    assert bridge.pressed == [
        (card, "$notice", ("room-uuid", TRANSPORT_ROOM), "@ext_alice:switch.local")
    ]


async def test_a_bridge_at_its_people_limit_takes_no_press() -> None:
    bridge = _card_press_bridge(
        _card(), human=BridgeLimitReached("This workspace is at its limit.")
    )

    await CollaborationCore._handle_card_press(bridge, _press())

    assert bridge.told == [
        "🚫 Your press was not taken. This workspace is at its limit."
    ]
    assert bridge.pressed == []


# ── Drawing the notice again ────────────────────────────────────────────────


class _Notices:
    def __init__(self, notice: Any) -> None:
        self.notice = notice

    async def get_by_transport_event_id(self, session: Any, event_id: str) -> Any:
        return self.notice if event_id == "$notice" else None


def _redraw_bridge(notice: Any, reads: list[list[str]]) -> Any:
    """`reads` are who is in the room at each read, the last one standing."""
    updates: list[tuple[str, str, str, UISpec | None]] = []

    class _Membership:
        async def get_agent_ids(self, session: Any, room_id: str) -> list[str]:
            return reads.pop(0) if len(reads) > 1 else reads[0]

    class _Adapter:
        async def update_admin_card(
            self,
            channel_id: str,
            message_ref: str,
            content: str,
            spec: UISpec | None,
            expires_at: Any,
        ) -> None:
            assert expires_at is None
            updates.append((channel_id, message_ref, content, spec))

    async def post_for(event_id: str) -> str | None:
        return NOTICE_REF if event_id == "$notice" else None

    return SimpleNamespace(
        _session_factory=_session,
        _message_store=_Notices(notice),
        _room_store=_Membership(),
        _adapter=_Adapter(),
        _external_post_for_event=post_for,
        updates=updates,
    )


def _notice_row() -> Any:
    return SimpleNamespace(
        room_id="room-uuid",
        body="Helper and Reviewer aren't in this room.",
        content=invite_offers_content(OFFERS),
    )


def _buttons(spec: UISpec | None) -> list[str]:
    return [b.label for b in card_buttons(spec)] if spec is not None else []


async def test_the_notice_shows_who_is_in_the_room_now() -> None:
    bridge = _redraw_bridge(_notice_row(), [[HELPER.id]])

    await CollaborationCore._redraw_invite_notice(bridge, "C1", "$notice")

    [(channel, ref, content, spec)] = bridge.updates
    assert (channel, ref) == ("C1", NOTICE_REF)
    assert content == (
        "Helper and Reviewer aren't in this room.\n\n✅ Helper is in the room"
    )
    assert _buttons(spec) == ["Invite Reviewer"]


async def test_a_notice_with_everyone_in_draws_no_buttons() -> None:
    bridge = _redraw_bridge(_notice_row(), [[HELPER.id, REVIEWER.id]])

    await CollaborationCore._redraw_invite_notice(bridge, "C1", "$notice")

    [(_channel, _ref, content, spec)] = bridge.updates
    assert content.endswith("✅ Helper is in the room\n✅ Reviewer is in the room")
    assert spec is None


async def test_a_press_beside_it_draws_the_notice_again() -> None:
    """Who is in changed while it was drawn: it is drawn again, until what
    it shows is what the room holds."""
    bridge = _redraw_bridge(_notice_row(), [[HELPER.id], [HELPER.id, REVIEWER.id]])

    await CollaborationCore._redraw_invite_notice(bridge, "C1", "$notice")

    assert [_buttons(spec) for *_rest, spec in bridge.updates] == [
        ["Invite Reviewer"],
        [],
    ]


async def test_a_notice_with_no_post_is_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _redraw_bridge(_notice_row(), [[HELPER.id]])

    async def no_post(event_id: str) -> None:
        return None

    bridge._external_post_for_event = no_post

    await CollaborationCore._redraw_invite_notice(bridge, "C1", "$notice")

    assert bridge.updates == []
    assert "has no post" in caplog.text


# ── Relaying a notice with offers ───────────────────────────────────────────


class _RelayAdapter:
    def __init__(self) -> None:
        self.plain: list[str] = []
        self.cards: list[tuple[str, UISpec, str]] = []

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
    ) -> str:
        self.plain.append(content)
        return "C1:1.0"

    async def admin_card(
        self,
        channel_id: str,
        content: str,
        spec: UISpec,
        thread_root_id: str | None,
        *,
        fallback: str,
        expires_at: Any,
    ) -> str:
        assert expires_at is None
        self.cards.append((content, spec, fallback))
        return "C1:2.0"

    draws = True
    channel_type = "channel_public"

    def draws_admin_cards(self) -> bool:
        return self.draws

    async def get_channel_type(self, channel_id: str) -> str:
        return self.channel_type


def _admin_row(extra: dict[str, Any]) -> TransportMessage:
    return TransportMessage(
        room_id=TRANSPORT_ROOM,
        event_id="$notice",
        sender="@switch-admin:switch.local",
        timestamp=0,
        content={ADMIN_MARKER: {"type": "absent_agent"}, **extra},
        body="Helper isn't in this room.",
        sender_name=None,
    )


async def _relayed(
    extra: dict[str, Any], *, draws: bool = True, channel_type: str = "channel_public"
) -> _RelayAdapter:
    adapter = _RelayAdapter()
    adapter.draws = draws
    adapter.channel_type = channel_type
    bridge = SimpleNamespace(_adapter=adapter)
    bridge._is_buddy_chat = lambda channel_id: CollaborationCore._is_buddy_chat(
        bridge,  # type: ignore[arg-type]
        channel_id,
    )
    await CollaborationCore._post_outbound_message(
        bridge,  # type: ignore[arg-type]
        "C1",
        _admin_row(extra),
        None,
        None,
        admin_marker={"type": "absent_agent"},
        is_system=True,
    )
    return adapter


async def test_a_relayed_notice_with_offers_is_drawn_as_an_admin_card() -> None:
    adapter = await _relayed(invite_offers_content(OFFERS))

    [(content, spec, fallback)] = adapter.cards
    assert content == fallback == "Helper isn't in this room."
    assert spec == invite_card(OFFERS, ())
    assert _buttons(spec) == ["Invite Helper", "Invite Reviewer"]
    assert adapter.plain == []


async def test_a_relayed_notice_without_offers_is_posted_as_before() -> None:
    adapter = await _relayed({})

    assert adapter.plain == ["Helper isn't in this room."]
    assert adapter.cards == []


async def test_a_platform_that_draws_no_admin_cards_posts_the_notice() -> None:
    """It says how to invite by typing, so it stands alone."""
    adapter = await _relayed(invite_offers_content(OFFERS), draws=False)

    assert adapter.plain == ["Helper isn't in this room."]
    assert adapter.cards == []


async def test_a_buddy_chat_gets_the_notice_without_buttons() -> None:
    """A buddy chat takes no other agent, so a button there could only be
    refused."""
    adapter = await _relayed(invite_offers_content(OFFERS), channel_type="lobby")

    assert adapter.plain == ["Helper isn't in this room."]
    assert adapter.cards == []
