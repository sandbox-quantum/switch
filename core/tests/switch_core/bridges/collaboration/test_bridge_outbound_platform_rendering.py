"""A platform message on its way out of Matrix renders as the Switch app, and
says whose authority it carries when it was sent on a person's behalf.

The kickoff a template posts is the case this exists for: the room has to see
that Switch posted it for the creator, not a bare notice from the app and not
a message pretending to be the person.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.admin_messages import PLATFORM_MARKER, ROOM_ONLY_FLAG
from switch_core.transport import InboundMessage, RoomRef
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)

BODY = "@scout kicking off **task-1**."


class _RecordingAdapter:
    def __init__(self) -> None:
        self.admin_calls: list[str] = []
        self.message_calls: list[str] = []

    def translate_outbound(self, content: str) -> str:
        return content

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
    ) -> str | None:
        self.admin_calls.append(content)
        return "ref-admin"

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
    ) -> str | None:
        self.message_calls.append(content)
        return "ref-msg"


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return "tenant-1"


def _claimed(bridge_id: str, username: str) -> SimpleNamespace:
    """An `ExternalUser` row, with only the fields the bridge reads."""
    return SimpleNamespace(bridge_id=bridge_id, external_username=username)


def _bridge(
    adapter: _RecordingAdapter, claimed: list[SimpleNamespace] | None = None
) -> CollaborationCore:
    """`claimed` is every account the person behind a message has claimed."""

    @asynccontextmanager
    async def _session_factory():  # type: ignore[no-untyped-def]
        yield SimpleNamespace()

    async def _get_by_user(_session, user_id):  # type: ignore[no-untyped-def]
        assert user_id == "user-9"
        return list(claimed or [])

    core = object.__new__(CollaborationCore)
    core._bridge_type = "slack"  # type: ignore[attr-defined]
    core._bridge_id = "slack-1"  # type: ignore[attr-defined]
    core._session_factory = _session_factory  # type: ignore[assignment]
    core._external_user_store = SimpleNamespace(get_by_user=_get_by_user)  # type: ignore[assignment]
    core._adapter = adapter  # type: ignore[assignment]
    core._human_user_ids = set()  # type: ignore[assignment]
    core._workspace_consumer_transport_user_id = "@bridge:switch.local"  # type: ignore[assignment]
    core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
    core._channel_to_room = {"C1": ("room-uuid", "!r:switch.local")}  # type: ignore[assignment]
    core._room_tenant = _tenant  # type: ignore[assignment]
    posting_without_a_database(core)
    core._move_indicator_for_sender = _noop  # type: ignore[assignment]
    core._outbound_thread_root_ref = _noop  # type: ignore[assignment]
    return core


def _event(
    marker: dict[str, Any], body: str = BODY, threaded: bool = False
) -> InboundMessage:
    content: dict[str, Any] = {PLATFORM_MARKER: marker}
    if threaded:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": "$root"}
    return InboundMessage(
        room_id="!r:switch.local",
        event_id="$e1",
        sender="@switch-admin:switch.local",
        timestamp=1700000000000,
        content=content,
        body=body,
        sender_name=None,
    )


async def test_a_bare_platform_message_renders_as_the_app() -> None:
    adapter = _RecordingAdapter()
    await _bridge(adapter).handle_outbound_message(
        RoomRef("!r:switch.local"), _event({})
    )
    assert adapter.admin_calls == [BODY]
    assert adapter.message_calls == []


async def test_a_quiet_schedules_post_stays_in_the_room() -> None:
    adapter = _RecordingAdapter()
    marker = {
        "on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"},
        "schedule_id": "schedule-1",
    }
    event = _event(marker)
    event.content[ROOM_ONLY_FLAG] = True
    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)
    assert adapter.admin_calls == []
    assert adapter.message_calls == []


async def test_a_message_on_someones_behalf_mentions_their_account_here() -> None:
    """The account they claimed on this bridge is the one a mention reaches,
    and the one an agent's notices mention them by; the other platform's
    account is nobody here."""
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"}}
    await _bridge(
        adapter,
        claimed=[_claimed("slack-1", "abel.smith"), _claimed("teams-1", "asmith")],
    ).handle_outbound_message(RoomRef("!r:switch.local"), _event(marker))
    assert adapter.admin_calls == [f"On behalf of @abel.smith:\n\n{BODY}"]
    assert adapter.message_calls == []


async def test_the_same_account_every_time_when_they_hold_several_here() -> None:
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"}}
    await _bridge(
        adapter,
        claimed=[_claimed("slack-1", "zed"), _claimed("slack-1", "abel")],
    ).handle_outbound_message(RoomRef("!r:switch.local"), _event(marker))
    assert adapter.admin_calls == [f"On behalf of @abel:\n\n{BODY}"]


async def test_someone_with_no_account_here_is_named_without_a_mention() -> None:
    """A Switch name is nobody's handle on the platform: written as `@Abel
    Smith` it looks like a mention and reaches nobody."""
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"}}
    await _bridge(
        adapter, claimed=[_claimed("teams-1", "asmith")]
    ).handle_outbound_message(RoomRef("!r:switch.local"), _event(marker))
    assert adapter.admin_calls == [f"On behalf of Abel Smith:\n\n{BODY}"]


async def test_an_agent_is_named_without_a_mention() -> None:
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "scout", "agent_id": "a-1"}}
    await _bridge(
        adapter, claimed=[_claimed("slack-1", "abel.smith")]
    ).handle_outbound_message(
        RoomRef("!r:switch.local"), _event(marker, body="Please look at it.")
    )
    assert adapter.admin_calls == ["On behalf of scout:\n\nPlease look at it."]


async def test_a_body_that_already_names_the_person_names_them_as_here() -> None:
    # The kickoff headline is that body: one line, no second attribution, and
    # the person in it is their account on this bridge, as everywhere else.
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"}}
    await _bridge(
        adapter, claimed=[_claimed("slack-1", "abel.smith")]
    ).handle_outbound_message(
        RoomRef("!r:switch.local"),
        _event(marker, body="Template kickoff on behalf of Abel Smith"),
    )
    assert adapter.admin_calls == ["Template kickoff on behalf of @abel.smith"]


async def test_a_body_that_names_someone_with_no_account_here_is_left_alone() -> None:
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel"}}
    await _bridge(adapter, claimed=[]).handle_outbound_message(
        RoomRef("!r:switch.local"),
        _event(marker, body="Template kickoff on behalf of Abel"),
    )
    assert adapter.admin_calls == ["Template kickoff on behalf of Abel"]


async def test_a_body_that_mentions_their_account_here_is_left_alone() -> None:
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel Smith"}}
    await _bridge(
        adapter, claimed=[_claimed("slack-1", "abel.smith")]
    ).handle_outbound_message(
        RoomRef("!r:switch.local"), _event(marker, body="Started by @abel.smith.")
    )
    assert adapter.admin_calls == ["Started by @abel.smith."]


async def test_a_thread_reply_is_not_prefixed() -> None:
    # It sits under a root that said whose it is.
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Abel"}}
    await _bridge(adapter).handle_outbound_message(
        RoomRef("!r:switch.local"), _event(marker, threaded=True)
    )
    assert adapter.admin_calls == [BODY]


async def test_a_name_inside_a_longer_word_is_not_taken_for_the_person() -> None:
    adapter = _RecordingAdapter()
    marker = {"on_behalf_of": {"user_id": "user-9", "name": "Max"}}
    await _bridge(
        adapter, claimed=[_claimed("slack-1", "max.chat")]
    ).handle_outbound_message(
        RoomRef("!r:switch.local"),
        _event(marker, body="@MaxBot Max let this run continue."),
    )
    assert adapter.admin_calls == ["@MaxBot @max.chat let this run continue."]
