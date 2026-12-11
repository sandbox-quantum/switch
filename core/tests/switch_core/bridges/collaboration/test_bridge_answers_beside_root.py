"""Where Switch's own answer to a channel message goes.

On Slack a thread reply is the quiet place for it. On Discord every new thread
is a sidebar entry and a subscription, so what Switch says in answer to a
message at the channel root (a command's result, an agent's answer to a room
command, an automatic reply) goes in the thread under it only when one is
there already, and otherwise beside it in the channel. What an agent wrote
itself keeps the thread it was given on both
(`PlatformAdapter.answer_thread`, `CollaborationCore._outbound_thread_root_ref`).
"""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    SAID_FOR_AGENT_FLAG,
)
from switch_core.transport import InboundMessage, RoomRef
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)

ROOT_EVENT = "$root"
ROOT_POST = "C1:500"


class _Platform:
    """Records where each post went; answers like the adapter base, with the
    platform's flag and whether a thread hangs under the root post set by the
    test."""

    answer_thread = PlatformAdapter.answer_thread

    def __init__(self, *, threads_answers: bool, thread_exists: bool) -> None:
        self.threads_answers_to_root_messages = threads_answers
        self._thread_exists = thread_exists
        self.asked: list[tuple[str, str]] = []
        self.posted: list[tuple[str, str | None]] = []

    async def thread_exists_under(self, channel_id: str, root_ref: str) -> bool:
        self.asked.append((channel_id, root_ref))
        return self._thread_exists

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
        self.posted.append(("admin", thread_root_id))
        return "C1:900"

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        self.posted.append(("agent", thread_root_id))
        return "C1:901"


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return "tenant-1"


def _bridge(platform: _Platform) -> CollaborationCore:
    core = object.__new__(CollaborationCore)
    core._bridge_type = "test"  # type: ignore[attr-defined]
    core._adapter = platform  # type: ignore[assignment]
    core._human_user_ids = set()  # type: ignore[assignment]
    core._workspace_consumer_transport_user_id = "@bridge:switch.local"  # type: ignore[assignment]
    core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
    core._channel_to_room = {"C1": ("room-uuid", "!r:switch.local")}  # type: ignore[assignment]
    core._room_tenant = _tenant  # type: ignore[assignment]
    core._pending_message_maps = {ROOT_EVENT: ROOT_POST}  # type: ignore[assignment]
    posting_without_a_database(core)
    return core


def _reply(marker: dict[str, object]) -> InboundMessage:
    return InboundMessage(
        room_id="!r:switch.local",
        event_id="$reply",
        sender="@scout:switch.local",
        timestamp=1700000000000,
        content={
            "m.relates_to": {"rel_type": "m.thread", "event_id": ROOT_EVENT},
            **marker,
        },
        body="Done.",
        sender_name=None if ADMIN_MARKER in marker else "scout",
    )


SWITCH_SAYS = [
    pytest.param({ADMIN_MARKER: {"type": "command_result"}}, "admin", id="admin"),
    pytest.param({SAID_FOR_AGENT_FLAG: True}, "agent", id="said-for-agent"),
    pytest.param({AUTO_REPLY_FLAG: True}, "agent", id="auto-reply"),
]


async def _relay(platform: _Platform, marker: dict[str, object]) -> None:
    await _bridge(platform).handle_outbound_message(
        RoomRef("!r:switch.local"), _reply(marker)
    )


@pytest.mark.parametrize(("marker", "path"), SWITCH_SAYS)
async def test_with_no_thread_under_the_message_switch_answers_in_the_channel(
    marker: dict[str, object], path: str
) -> None:
    platform = _Platform(threads_answers=False, thread_exists=False)

    await _relay(platform, marker)

    assert platform.asked == [("C1", ROOT_POST)]
    assert platform.posted == [(path, None)]


@pytest.mark.parametrize(("marker", "path"), SWITCH_SAYS)
async def test_with_a_thread_under_the_message_switch_answers_in_it(
    marker: dict[str, object], path: str
) -> None:
    platform = _Platform(threads_answers=False, thread_exists=True)

    await _relay(platform, marker)

    assert platform.posted == [(path, ROOT_POST)]


@pytest.mark.parametrize(("marker", "path"), SWITCH_SAYS)
async def test_a_platform_that_threads_answers_is_unchanged(
    marker: dict[str, object], path: str
) -> None:
    platform = _Platform(threads_answers=True, thread_exists=False)

    await _relay(platform, marker)

    # Slack: threaded as before, and nothing asked of the platform to do it.
    assert platform.asked == []
    assert platform.posted == [(path, ROOT_POST)]


@pytest.mark.parametrize("threads_answers", [True, False])
async def test_what_an_agent_wrote_keeps_its_thread(threads_answers: bool) -> None:
    platform = _Platform(threads_answers=threads_answers, thread_exists=False)

    await _relay(platform, {})

    assert platform.asked == []
    assert platform.posted == [("agent", ROOT_POST)]


async def test_an_unmapped_root_posts_in_the_channel_without_asking() -> None:
    platform = _Platform(threads_answers=False, thread_exists=True)
    core = _bridge(platform)
    core._pending_message_maps = {}  # type: ignore[assignment]

    async def nothing_mapped(_event_id: str) -> None:
        return None

    async def sent_to_the_platform(_channel_id: str, _event_id: str) -> bool:
        return False

    core._external_post_for_event = nothing_mapped  # type: ignore[method-assign]
    core._root_stayed_in_room = sent_to_the_platform  # type: ignore[method-assign]

    await core.handle_outbound_message(
        RoomRef("!r:switch.local"), _reply({AUTO_REPLY_FLAG: True})
    )

    assert platform.asked == []
    assert platform.posted == [("agent", None)]


class _Unspecified:
    """A platform that turned the flag off and never said how to look."""

    answer_thread = PlatformAdapter.answer_thread
    thread_exists_under = PlatformAdapter.thread_exists_under
    threads_answers_to_root_messages = False


async def test_a_platform_that_cannot_look_keeps_threading() -> None:
    assert await _Unspecified().answer_thread("C1", ROOT_POST) == ROOT_POST  # type: ignore[arg-type]
