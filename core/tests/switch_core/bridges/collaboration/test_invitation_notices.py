"""What the room is told about its group joined by invitation only.

Who is let in is held by the invitation machine
(`properties/invitation_machine.py`); these pin the words, and that each is
said once rather than on every request or post.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.invitations import ChannelInvitations, Invited
from switch_core.bridges.collaboration.models import (
    InboundJoinRequest,
    InboundUserLeave,
)

GROUP = "G1"
ROOM = ("room-1", "!room-1:test")


class _Adapter:
    platform_name = "WhatsApp"

    def __init__(self) -> None:
        self.answers: list[tuple[list[str], list[str]]] = []
        self.failed: dict[str, str] = {}
        self.private: list[str] = []

    async def answer_join_requests(
        self, channel_id: str, *, approve: list[str], reject: list[str]
    ) -> dict[str, str]:
        self.answers.append((approve, reject))
        return self.failed

    async def notify_privately(self, **kw: Any) -> None:
        self.private.append(kw["user_id"])


class _Invitations:
    def __init__(self, invited: set[str], refused: dict[str, str]) -> None:
        self.invited = invited
        self.refused = refused

    async def is_invited(self, room_id: str, platform_id: str) -> bool:
        return platform_id in self.invited

    async def invite(self, room_id: str, names: list[str], ids: list[str]) -> Invited:
        return Invited(channel_id=GROUP, refused=self.refused, unreached={})


def _core(
    *,
    linked: set[str] = frozenset(),  # type: ignore[assignment]
    invited: set[str] = frozenset(),  # type: ignore[assignment]
    refused: dict[str, str] | None = None,
) -> SimpleNamespace:
    notices: list[str] = []

    async def room_of_channel(channel_id: str) -> tuple[str, str] | None:
        return ROOM if channel_id == GROUP else None

    async def member_claimants(external_user_id: str) -> list[str]:
        return ["user-1"] if external_user_id in linked else []

    async def post_notice(room_id: str, transport_room_id: str, text: str) -> None:
        notices.append(text)

    core = SimpleNamespace(
        _adapter=_Adapter(),
        _bridge_type="whatsapp",
        _bridge_display_name="WhatsApp",
        _invitations=_Invitations(set(invited), refused or {}),
        _uninvited_told=set(),
        _unlinked_told=set(),
        _room_of_channel=room_of_channel,
        _member_claimants=member_claimants,
        _post_channel_notice=post_notice,
        notices=notices,
    )
    core._answer_join = lambda request, *, approve: CollaborationCore._answer_join(
        core,  # type: ignore[arg-type]
        request,
        approve=approve,
    )
    return core


def _request(person: str, ref: str = "jr-1") -> InboundJoinRequest:
    return InboundJoinRequest(
        channel_id=GROUP,
        external_user_id=person,
        external_username=person,
        request_ref=ref,
    )


async def _ask(core: SimpleNamespace, person: str, ref: str = "jr-1") -> None:
    await CollaborationCore._handle_join_request(core, _request(person, ref))  # type: ignore[arg-type]


async def test_a_stranger_is_turned_away_and_the_room_is_not_told() -> None:
    core = _core()
    await _ask(core, "sam")
    assert core._adapter.answers == [([], ["jr-1"])]
    assert core.notices == []


async def test_a_member_asking_uninvited_is_turned_away_and_the_room_told_once() -> (
    None
):
    core = _core(linked={"ana"})
    await _ask(core, "ana", "jr-1")
    await _ask(core, "ana", "jr-2")
    assert core._adapter.answers == [([], ["jr-1"]), ([], ["jr-2"])]
    (notice,) = core.notices
    assert notice == (
        "ana asked to join the WhatsApp group but wasn't invited, so the request "
        "was turned down. Add them to the room to let them in."
    )


async def test_an_approval_whatsapp_refuses_is_told_to_the_room() -> None:
    core = _core(linked={"ana"}, invited={"ana"})
    core._adapter.failed = {"jr-1": "they haven't accepted WhatsApp's latest terms"}
    await _ask(core, "ana")
    assert core._adapter.answers == [(["jr-1"], [])]
    assert core.notices == [
        "ana asked to join the WhatsApp group, but WhatsApp wouldn't let them in: "
        "they haven't accepted WhatsApp's latest terms"
    ]


async def test_a_request_to_a_group_with_no_room_is_turned_away() -> None:
    core = _core(linked={"ana"}, invited={"ana"})
    await CollaborationCore._handle_join_request(  # type: ignore[arg-type]
        core,
        InboundJoinRequest(
            channel_id="OTHER",
            external_user_id="ana",
            external_username="ana",
            request_ref="jr-1",
        ),
    )
    assert core._adapter.answers == [([], ["jr-1"])]


async def test_people_who_cannot_be_invited_are_listed_to_the_room() -> None:
    core = _core(
        refused={
            "US.2": "the WhatsApp group is full: it holds 8 people at most",
        }
    )
    await CollaborationCore.invite_people(  # type: ignore[arg-type]
        core, ROOM[0], ["ana", "ben"], ["US.1", "US.2"]
    )
    assert core.notices == [
        "Couldn't add to the WhatsApp group:\n"
        "- ben: the WhatsApp group is full: it holds 8 people at most"
    ]


async def test_an_unlinked_poster_is_dropped_and_told_once_privately_and_in_the_room() -> (
    None
):
    core = _core()
    for _ in range(3):
        dropped = await CollaborationCore._turned_away_from_invited_channel(  # type: ignore[arg-type]
            core, GROUP, "US.9", "zed"
        )
        assert dropped
    assert core._adapter.private == ["US.9"]
    (notice,) = core.notices
    assert notice.startswith("zed is in the WhatsApp group but their account isn't")


async def test_a_linked_poster_is_relayed() -> None:
    core = _core(linked={"US.1"})
    assert not await CollaborationCore._turned_away_from_invited_channel(  # type: ignore[arg-type]
        core, GROUP, "US.1", "ana"
    )
    assert core.notices == []


async def test_an_unlinked_poster_in_a_group_with_no_room_is_left_to_be_dropped() -> (
    None
):
    core = _core()
    dropped = await CollaborationCore._turned_away_from_invited_channel(  # type: ignore[arg-type]
        core, "OTHER", "US.9", "zed"
    )
    assert not dropped
    assert core._adapter.private == []
    assert core.notices == []


async def test_a_waiting_request_is_approved_only_for_someone_still_linked() -> None:
    """Invited, then asked before the invitation was written: approved when
    the invitation is, but only while their account is still linked."""

    class Adapter(_Adapter):
        async def pending_join_requests(self, channel_id: str) -> list[Any]:
            return [_request("US.1", "jr-1"), _request("US.2", "jr-2")]

    async def is_linked_member(external_user_id: str) -> bool:
        return external_user_id == "US.1"

    adapter = Adapter()
    invitations = ChannelInvitations(
        adapter=adapter,  # type: ignore[arg-type]
        bridge_id="b-1",
        bridge_tenant_id="t-1",
        session_factory=None,  # type: ignore[arg-type]
        external_user_store=None,  # type: ignore[arg-type]
        is_linked_member=is_linked_member,
    )
    await invitations._approve_waiting_requests(GROUP, {"US.1", "US.2"})
    assert adapter.answers == [(["jr-1"], [])]


async def test_a_leave_reaching_a_process_that_never_mapped_the_group_is_heard() -> (
    None
):
    left: list[str] = []
    removed: list[list[str]] = []

    async def room_of_channel(channel_id: str) -> tuple[str, str] | None:
        return ROOM if channel_id == GROUP else None

    async def record_left(room_id: str, platform_id: str) -> None:
        left.append(platform_id)

    async def remove_people_from_room(room_id: str, ids: list[str], **_: Any) -> None:
        removed.append(ids)

    core = SimpleNamespace(
        _adapter=SimpleNamespace(adds_people_by_invitation=True),
        _channel_to_room={},
        _room_of_channel=room_of_channel,
        _expected_remover=lambda channel_id, person: (False, None),
        _invitations=SimpleNamespace(left=record_left),
        _room_service=SimpleNamespace(remove_people_from_room=remove_people_from_room),
        _human_actors={},
    )
    await CollaborationCore._handle_user_left_channel(  # type: ignore[arg-type]
        core,
        InboundUserLeave(
            channel_id=GROUP, external_user_id="US.1", removed_by_name=None
        ),
    )
    assert left == ["US.1"]
    assert removed == [["US.1"]]


async def test_only_a_group_someone_joined_is_owed_the_connection_notice() -> None:
    joined_rooms = {"room-2"}

    async def room_of_channel(channel_id: str) -> tuple[str, str] | None:
        return {"G1": ROOM, "G2": ("room-2", "!room-2:test")}.get(channel_id)

    async def anyone_joined(room_id: str) -> bool:
        return room_id in joined_rooms

    core = SimpleNamespace(
        _adapter=SimpleNamespace(adds_people_by_invitation=True),
        _room_of_channel=room_of_channel,
        _invitations=SimpleNamespace(anyone_joined=anyone_joined),
    )
    owed = [
        channel
        for channel in ("G1", "G2", "wa-pending:r1")
        if await CollaborationCore._anyone_to_announce_to(core, channel)  # type: ignore[arg-type]
    ]
    assert owed == ["G2"]
