"""A room message the platform took only part of is not posted again, and its
room hears it was cut short.

An adapter splits a long message over several platform messages, and when a
later part is refused it raises `MessagePartlySent` naming the first. The
relay settles the message's claim with that ref: letting the claim go would
have the next delivery post the parts already in the channel a second time.
The room is told, under the message and addressed to the agent that wrote
it, once until a message gets through there whole.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from switch_core.bridges.collaboration.adapter import (
    MessagePartlySent,
    PlatformRefused,
)
from switch_core.bridges.collaboration.collaboration_core import (
    ADMIN_MARKER,
    CollaborationCore,
)
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    RELAY_FAILED_ABOUT_KEY,
    AdminMessageType,
)
from switch_core.transport import InboundMessage, RoomRef
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)

_ROOM = "!r:switch.local"
_AGENT = "@switch-agent-scout:switch.local"

_CUT_SHORT = MessagePartlySent(
    platform="Mattermost", first_ref="post-1", delivered=1, total=3
)
_REFUSED = PlatformRefused(
    "403", reason="the app isn't in this channel.", channel_reachable=False
)


class _PartlyAdapter:
    platform_name = "Mattermost"

    def __init__(self) -> None:
        self.calls = 0
        # What each send raises, in turn; with none left, each is cut short.
        self.outcomes: list[Exception | None] = []

    def translate_outbound(self, content: str) -> str:
        return content

    def escape_label_for_body(self, label: str) -> str:
        return label

    async def _partly(self) -> str:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else _CUT_SHORT
        if outcome is not None:
            raise outcome
        return f"post-whole-{self.calls}"

    async def admin_message(self, *args: Any, **kwargs: Any) -> str | None:
        return await self._partly()

    async def send_message(self, *args: Any, **kwargs: Any) -> str | None:
        return await self._partly()


def _bridge(
    adapter: _PartlyAdapter,
) -> tuple[CollaborationCore, list[dict[str, str]], list[str], list[dict[str, Any]]]:
    core = object.__new__(CollaborationCore)
    core._bridge_type = "mattermost"  # type: ignore[attr-defined]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
    core._adapter = adapter  # type: ignore[assignment]
    core._human_user_ids = set()  # type: ignore[assignment]
    core._workspace_consumer_transport_user_id = "@bridge:switch.local"  # type: ignore[assignment]
    core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
    core._channel_to_room = {"C1": ("room-uuid", _ROOM)}  # type: ignore[assignment]
    core._room_tenant = _tenant  # type: ignore[assignment]
    recorded = posting_without_a_database(core)
    released: list[str] = []
    release = core._release_outbound

    async def recording_release(transport_event_id: str) -> None:
        released.append(transport_event_id)
        await release(transport_event_id)

    core._release_outbound = recording_release  # type: ignore[method-assign]
    core._outbound_thread_root_ref = _none  # type: ignore[assignment]
    told: list[dict[str, Any]] = []
    admin = object.__new__(SystemActor)

    async def send_admin(room_id: str, body: str, **kwargs: Any) -> str:
        told.append({"room_id": room_id, "body": body, **kwargs})
        return f"$notice-{len(told)}"

    admin.send_admin = send_admin  # type: ignore[method-assign]
    core._client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_type=lambda client_type, tenant_id: (
            [admin] if (client_type, tenant_id) == ("admin", "tenant-1") else []
        )
    )

    async def agent_id_of(tenant_id: str, transport_user_id: str) -> str | None:
        return "agent-scout" if transport_user_id == _AGENT else None

    core._agent_id_of = agent_id_of  # type: ignore[method-assign]
    return core, recorded, released, told


async def _none(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return "tenant-1"


def _event(*, admin: bool = False, event_id: str = "$long") -> InboundMessage:
    content: dict[str, Any] = {}
    if admin:
        content[ADMIN_MARKER] = {"type": "command_result"}
    return InboundMessage(
        room_id=_ROOM,
        event_id=event_id,
        sender="@switch-admin:switch.local" if admin else _AGENT,
        timestamp=1700000000000,
        content=content,
        body="a long reply",
        sender_name=None if admin else "scout",
    )


async def _relay(core: CollaborationCore, event: InboundMessage) -> None:
    await core.handle_outbound_message(RoomRef(_ROOM), event)


async def test_an_agent_message_sent_in_part_is_recorded_by_its_first_part() -> None:
    adapter = _PartlyAdapter()
    core, recorded, released, _told = _bridge(adapter)

    await _relay(core, _event())

    assert adapter.calls == 1
    assert released == []
    assert recorded == [
        {
            "external_channel_id": "C1",
            "transport_event_id": "$long",
            "external_post_id": "post-1",
        }
    ]


async def test_an_admin_message_sent_in_part_is_recorded_by_its_first_part() -> None:
    adapter = _PartlyAdapter()
    core, recorded, released, _told = _bridge(adapter)

    await _relay(core, _event(admin=True))

    assert released == []
    assert [r["external_post_id"] for r in recorded] == ["post-1"]


async def test_the_room_is_told_once_and_the_notice_addresses_the_agent() -> None:
    adapter = _PartlyAdapter()
    core, _recorded, _released, told = _bridge(adapter)

    await _relay(core, _event())

    (notice,) = told
    assert notice["room_id"] == _ROOM
    assert notice["message_type"] is AdminMessageType.RELAY_FAILED
    assert notice["thread_root_id"] == "$long"
    assert notice["body"] == (
        "⚠️ Only 1 of 3 parts of scout's message reached Mattermost, so people "
        "there see it cut short. Until a message gets through there whole, "
        "Switch won't repeat this notice."
    )
    assert notice["extra_content"][RELAY_FAILED_ABOUT_KEY] == "agent-scout"
    assert notice["extra_content"][AUTO_REPLY_FLAG] is True


async def test_switch_s_own_message_cut_short_is_told_addressed_to_nobody() -> None:
    adapter = _PartlyAdapter()
    core, _recorded, _released, told = _bridge(adapter)

    await _relay(core, _event(admin=True))

    (notice,) = told
    assert notice["body"].startswith("⚠️ Only 1 of 3 parts of Switch's message")
    assert RELAY_FAILED_ABOUT_KEY not in notice["extra_content"]


async def test_cut_short_again_is_not_told_again_until_one_gets_through_whole() -> None:
    adapter = _PartlyAdapter()
    adapter.outcomes = [_CUT_SHORT, _CUT_SHORT, None, _CUT_SHORT]
    core, _recorded, _released, told = _bridge(adapter)

    await _relay(core, _event(event_id="$1"))
    # Its first part got through, which a cut-short message does not count as
    # getting through: the next one cut short is not told.
    await _relay(core, _event(event_id="$2"))
    assert [t["thread_root_id"] for t in told] == ["$1"]

    await _relay(core, _event(event_id="$3"))
    await _relay(core, _event(event_id="$4"))
    assert [t["thread_root_id"] for t in told] == ["$1", "$4"]


async def test_a_refusal_and_a_message_cut_short_are_each_told() -> None:
    """Two kinds, so the room hears of each: a refusal told does not keep a
    message cut short from being told, nor the other way round."""
    adapter = _PartlyAdapter()
    adapter.outcomes = [_REFUSED, _CUT_SHORT, _REFUSED]
    core, _recorded, _released, told = _bridge(adapter)

    await _relay(core, _event(event_id="$refused"))
    await _relay(core, _event(event_id="$cut"))
    # The cut-short message got through in part, so this refusal is a new one.
    await _relay(core, _event(event_id="$refused-again"))

    assert [(t["thread_root_id"], t["body"][:9]) for t in told] == [
        ("$refused", "⚠️ scout'"),
        ("$cut", "⚠️ Only 1"),
        ("$refused-again", "⚠️ scout'"),
    ]
