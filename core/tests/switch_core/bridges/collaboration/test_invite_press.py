"""A press on an Invite button under one of Switch's notices is the presser
typing `!invite-agent` for that agent: the same rule decides, the agent is
added, the button is greyed out, and an agent invited from the notice saying
it was not in the room is handed the message that tagged it. A refusal is told
to the presser alone and leaves the button alone."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.inbound_limits import BridgeLimitReached
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.clients.admin_messages import ADMIN_MARKER
from switch_core.invite_offers import (
    INVITE_ACTION,
    InviteOffer,
    invite_offers_content,
)
from switch_core.room_service import RoomAgentsFull
from switch_core.transport import InboundMessage as TransportMessage

TRANSPORT_ROOM = "!r:switch.local"
NOTICE_REF = "C1:200.0"
HELPER = SimpleNamespace(id="agent-1", name="helper", display_name="Helper")


@contextlib.asynccontextmanager
async def _session() -> AsyncIterator[Any]:
    yield SimpleNamespace()


class _Adapter:
    def __init__(self) -> None:
        self.told: list[str] = []
        self.settled: list[tuple[str, str]] = []

    async def tell_actor(self, *args: Any) -> None:
        self.told.append(args[-1])

    async def settle_invite_press(
        self, interaction: InboundInteraction, line: str
    ) -> None:
        self.settled.append((interaction.value, line))


class _Agents:
    async def get(self, session: Any, agent_id: str) -> Any:
        return HELPER if agent_id == HELPER.id else None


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
        return self.agent_ids


class _RoomService:
    def __init__(self) -> None:
        self.added: list[tuple[str, list[str]]] = []
        # What the next add answers: how many agents it put in, or the
        # exception it raises.
        self.answer: int | Exception | None = None

    async def add_agents_to_room(self, room_id: str, *, agent_names: list[str]) -> int:
        self.added.append((room_id, agent_names))
        if isinstance(self.answer, Exception):
            raise self.answer
        return len(agent_names) if self.answer is None else self.answer


class _Provisioning:
    def __init__(self) -> None:
        self.handed: list[tuple[str, str, str, str]] = []

    async def hand_over(
        self, tenant_id: str, room_id: str, message_id: str, agent_id: str
    ) -> None:
        self.handed.append((tenant_id, room_id, message_id, agent_id))


class _Messages:
    def __init__(self, notices: dict[str, Any]) -> None:
        self.notices = notices

    async def get_by_transport_event_id(self, session: Any, event_id: str) -> Any:
        return self.notices.get(event_id)


def _notice(offers: list[InviteOffer], room_id: str = "room-uuid") -> Any:
    return SimpleNamespace(room_id=room_id, content=invite_offers_content(offers))


def _bridge(
    *,
    in_room: list[str] | None = None,
    notices: dict[str, Any] | None = None,
    human: bool | Exception = True,
    linked: bool = True,
    **room_state: Any,
) -> SimpleNamespace:
    async def ensure_human(**_kw: Any) -> Any:
        if isinstance(human, Exception):
            raise human
        return (
            SimpleNamespace(transport_user_id="@ext_alice:switch.local")
            if human
            else None
        )

    async def event_for(ref: str) -> str | None:
        return "$notice" if ref == NOTICE_REF else None

    async def room_tenant(room_id: str) -> str:
        return "tenant-1"

    bridge = SimpleNamespace(
        _bridge_id="bridge-1",
        _adapter=_Adapter(),
        _channel_to_room={"C1": ("room-uuid", TRANSPORT_ROOM)} if linked else {},
        _ensure_human_in_room=ensure_human,
        _session_factory=_session,
        _agent_store=_Agents(),
        _room_store=_Rooms(in_room or [], **room_state),
        _client_store=SimpleNamespace(),
        _external_user_store=SimpleNamespace(),
        _connections=SimpleNamespace(live_connection_ids=lambda: set()),
        _room_service=_RoomService(),
        _provisioning=_Provisioning(),
        _event_for_external_post=event_for,
        _message_store=_Messages(notices or {}),
        _room_tenant=room_tenant,
    )
    bridge._pressed_offer = lambda *args: CollaborationCore._pressed_offer(
        bridge, *args
    )
    return bridge


def _press(
    agent_id: str = HELPER.id, message_ref: str = NOTICE_REF
) -> InboundInteraction:
    return InboundInteraction(
        channel_id="C1",
        sender_id="U1",
        sender_name="alice",
        sender_display_name="Alice",
        action_id=INVITE_ACTION,
        value=agent_id,
        message_ref=message_ref,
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


async def test_a_press_adds_the_agent_greys_the_button_and_hands_it_the_message(
    refusals: dict[str, str | None],
) -> None:
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(notices={"$notice": _notice([offer])})

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._room_service.added == [("room-uuid", ["helper"])]
    assert bridge._adapter.settled == [(HELPER.id, "✅ Alice added Helper")]
    assert bridge._provisioning.handed == [("tenant-1", "room-uuid", "$ask", HELPER.id)]
    assert bridge._adapter.told == []


async def test_a_press_on_the_welcome_hands_nothing_over(
    refusals: dict[str, str | None],
) -> None:
    """The welcome is posted straight to the platform: no room row, so no
    message to hand the agent."""
    bridge = _bridge()

    await CollaborationCore._handle_invite_press(bridge, _press(message_ref="C1:9.0"))

    assert bridge._room_service.added == [("room-uuid", ["helper"])]
    assert bridge._adapter.settled == [(HELPER.id, "✅ Alice added Helper")]
    assert bridge._provisioning.handed == []


async def test_an_offer_from_another_room_hands_nothing_over(
    refusals: dict[str, str | None],
) -> None:
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(notices={"$notice": _notice([offer], room_id="elsewhere")})

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._room_service.added == [("room-uuid", ["helper"])]
    assert bridge._provisioning.handed == []


async def test_a_refused_press_is_told_privately_and_changes_nothing(
    refusals: dict[str, str | None],
) -> None:
    refusals[HELPER.id] = (
        "You can't invite Helper (helper): it doesn't take requests from you."
    )
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(notices={"$notice": _notice([offer])})

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.told == [refusals[HELPER.id]]
    assert bridge._room_service.added == []
    assert bridge._adapter.settled == []
    assert bridge._provisioning.handed == []


async def test_an_agent_already_in_the_room_is_not_added_again(
    refusals: dict[str, str | None],
) -> None:
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(in_room=[HELPER.id], notices={"$notice": _notice([offer])})

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._room_service.added == []
    assert bridge._adapter.settled == [(HELPER.id, "✅ Helper is in the room")]
    assert bridge._adapter.told == ["Helper is already in this room."]
    # Put in some other way since the notice: it still gets what it was asked.
    assert bridge._provisioning.handed == [("tenant-1", "room-uuid", "$ask", HELPER.id)]


async def test_a_press_that_loses_the_race_to_add_says_the_agent_is_in(
    refusals: dict[str, str | None],
) -> None:
    """Two presses at once: the one whose add put nobody in does not claim it."""
    bridge = _bridge()
    bridge._room_service.answer = 0

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.settled == [(HELPER.id, "✅ Helper is in the room")]
    assert bridge._adapter.told == ["Helper is already in this room."]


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
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(notices={"$notice": _notice([offer])}, **{state: "2026-12-09"})

    await CollaborationCore._handle_invite_press(bridge, _press())

    [told] = bridge._adapter.told
    assert told.startswith(said)
    assert bridge._room_service.added == []
    assert bridge._adapter.settled == []
    assert bridge._provisioning.handed == []


async def test_a_full_room_is_told_to_the_presser(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()
    bridge._room_service.answer = RoomAgentsFull("a room holds at most 50 agents.")

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.told == [
        "🚫 Helper can't join this room: a room holds at most 50 agents."
    ]
    assert bridge._adapter.settled == []


async def test_a_bridge_at_its_people_limit_is_told_to_the_presser(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge(human=BridgeLimitReached("This workspace is at its limit."))

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.told == [
        "🚫 No agent was invited. This workspace is at its limit."
    ]
    assert bridge._room_service.added == []


async def test_a_hand_over_that_fails_is_told_once_the_agent_is_in(
    refusals: dict[str, str | None],
) -> None:
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    bridge = _bridge(notices={"$notice": _notice([offer])})

    async def broken(*_args: Any) -> None:
        raise RuntimeError("database went away")

    bridge._provisioning.hand_over = broken

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._room_service.added == [("room-uuid", ["helper"])]
    assert bridge._adapter.settled == [(HELPER.id, "✅ Alice added Helper")]
    assert bridge._adapter.told == [
        "Helper is in the room, but Switch couldn't pass it the message that "
        "tagged it. Mention it again to ask it."
    ]


async def test_an_agent_that_no_longer_exists_is_not_invited(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge()

    await CollaborationCore._handle_invite_press(bridge, _press(agent_id="gone"))

    assert bridge._adapter.told == [
        "That agent no longer exists, so it wasn't invited."
    ]
    assert bridge._room_service.added == []


async def test_a_presser_switch_cannot_name_invites_nobody(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge(human=False)

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.told == [
        "Switch couldn't identify your account, so no agent was invited."
    ]
    assert bridge._room_service.added == []


async def test_a_press_in_a_channel_with_no_room_invites_nobody(
    refusals: dict[str, str | None],
) -> None:
    bridge = _bridge(linked=False)

    await CollaborationCore._handle_invite_press(bridge, _press())

    assert bridge._adapter.told == [
        "This channel is no longer linked to a Switch room, so no agent was invited."
    ]
    assert bridge._room_service.added == []


async def test_an_invite_press_is_routed_to_the_invite_handler() -> None:
    pressed: list[InboundInteraction] = []

    async def handle(interaction: InboundInteraction) -> None:
        pressed.append(interaction)

    bridge = SimpleNamespace(_handle_invite_press=handle)

    await CollaborationCore._handle_inbound_interaction(bridge, _press())

    assert [p.value for p in pressed] == [HELPER.id]


class _RelayAdapter:
    def __init__(self) -> None:
        self.plain: list[str] = []
        self.with_invites: list[tuple[str, list[InviteOffer]]] = []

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

    async def admin_invite_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None,
        *,
        message_type: str | None,
        offers: list[InviteOffer],
    ) -> str:
        self.with_invites.append((content, list(offers)))
        return "C1:2.0"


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


async def test_a_relayed_notice_with_offers_is_drawn_with_its_buttons() -> None:
    offer = InviteOffer(agent_id=HELPER.id, agent_label="Helper", message_id="$ask")
    adapter = _RelayAdapter()
    bridge = SimpleNamespace(_adapter=adapter)

    ref = await CollaborationCore._post_outbound_message(
        bridge,  # type: ignore[arg-type]
        "C1",
        _admin_row(invite_offers_content([offer])),
        None,
        None,
        admin_marker={"type": "absent_agent"},
        is_system=True,
    )

    assert ref == "C1:2.0"
    assert adapter.with_invites == [("Helper isn't in this room.", [offer])]
    assert adapter.plain == []


async def test_a_relayed_notice_without_offers_is_posted_as_before() -> None:
    adapter = _RelayAdapter()
    bridge = SimpleNamespace(_adapter=adapter)

    ref = await CollaborationCore._post_outbound_message(
        bridge,  # type: ignore[arg-type]
        "C1",
        _admin_row({}),
        None,
        None,
        admin_marker={"type": "absent_agent"},
        is_system=True,
    )

    assert ref == "C1:1.0"
    assert adapter.with_invites == []
