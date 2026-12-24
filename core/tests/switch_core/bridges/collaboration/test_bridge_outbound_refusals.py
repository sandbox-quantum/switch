"""A room message the platform refused for good is not lost without a word.

An adapter raises `PlatformRefused` when the platform declined a post and
would decline it again. Where the channel still takes posts, a short stand-in
goes where the message would have, and the message's claim is settled with
it, so what is threaded under the message has somewhere to go. Where nothing
can be posted there, the claim is let go. Either way the room is told, under
the message, and the notice addresses the agent that wrote it: once per
channel until a message gets through, and never about Switch's own messages.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.bridges.collaboration.adapter import CardRejectedError, PlatformRefused
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    RELAY_FAILED_ABOUT_KEY,
    SAID_FOR_AGENT_FLAG,
    AdminMessageType,
    admin_extra_content,
    relay_failure_about,
)
from switch_core.transport import InboundMedia, InboundMessage, RoomRef
from switch_core.transport.types import DownloadResult
from switch_core.ui_spec import UI_CONTENT_KEY
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)

_ROOM = "!r:switch.local"
_AGENT = "@switch-agent-scout:switch.local"

_PRIVATE = PlatformRefused(
    "403 BotNotInConversationRoster",
    reason="the Switch app hasn't been added to this private channel.",
    channel_reachable=False,
)
_TOO_LARGE = PlatformRefused(
    "413",
    reason="it's too large for a Teams message, even split into parts.",
    channel_reachable=True,
)


class _Adapter:
    platform_name = "Microsoft Teams"

    def __init__(self) -> None:
        # What each send raises, in turn; None posts.
        self.outcomes: list[Exception | None] = []
        self.sent: list[str] = []
        self.admin: list[tuple[str, str | None]] = []
        self.admin_refusal: Exception | None = None

    @classmethod
    def classify_error(cls, exc: BaseException) -> None:
        return None

    def translate_outbound(self, content: str) -> str:
        return content

    def escape_label_for_body(self, label: str) -> str:
        return label

    def render_room_wide_mention(self, body: str) -> str:
        return body

    def take_further_refs(self, ref: str) -> list[str]:
        return []

    async def _next(self, ref: str) -> str:
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        return ref

    async def send_message(
        self, channel_id: str, sender_name: str, content: str, **_kw: Any
    ) -> str | None:
        self.sent.append(content)
        return await self._next(f"post-{len(self.sent)}")

    async def send_attachment(
        self, channel_id: str, sender_name: str, filename: str, *_a: Any, **_kw: Any
    ) -> str | None:
        self.sent.append(filename)
        return await self._next(f"post-{len(self.sent)}")

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        **_kw: Any,
    ) -> str | None:
        if self.admin_refusal is not None:
            raise self.admin_refusal
        self.admin.append((content, thread_root_id))
        return f"stand-in-{len(self.admin)}"


def _admin(told: list[dict[str, Any]]) -> SystemActor:
    admin = object.__new__(SystemActor)

    async def send_admin(room_id: str, body: str, **kwargs: Any) -> str:
        told.append({"room_id": room_id, "body": body, **kwargs})
        return f"$notice-{len(told)}"

    admin.send_admin = send_admin  # type: ignore[method-assign]
    return admin


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return "tenant-1"


def _bridge(
    adapter: _Adapter,
) -> tuple[
    CollaborationCore,
    list[dict[str, str]],
    list[tuple[str, str | None]],
    list[dict[str, Any]],
]:
    core = object.__new__(CollaborationCore)
    core._bridge_type = "teams"  # type: ignore[attr-defined]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
    core._adapter = adapter  # type: ignore[assignment]
    core._human_user_ids = set()  # type: ignore[assignment]
    core._workspace_consumer_transport_user_id = "@bridge:switch.local"  # type: ignore[assignment]
    core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
    core._channel_to_room = {"C1": ("room-uuid", _ROOM)}  # type: ignore[assignment]
    core._room_tenant = _tenant  # type: ignore[assignment]
    core._max_attachment_bytes = 1024  # type: ignore[attr-defined]
    recorded = posting_without_a_database(core)
    # Each claim as it was settled: with the post it became, or None, which
    # lets the claim go (`_settle_outbound`).
    settled: list[tuple[str, str | None]] = []
    settle = core._settle_outbound

    async def recording_settle(transport_event_id: str, ref: str | None) -> None:
        settled.append((transport_event_id, ref))
        await settle(transport_event_id, ref)

    core._settle_outbound = recording_settle  # type: ignore[method-assign]

    async def thread_root(content: dict[str, Any], channel_id: str) -> str | None:
        relates = content.get("m.relates_to") or {}
        return f"ref-of-{relates['event_id']}" if relates else None

    core._outbound_thread_root_ref = thread_root  # type: ignore[assignment]
    told: list[dict[str, Any]] = []
    admin = _admin(told)
    core._client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_type=lambda client_type, tenant_id: (
            [admin] if (client_type, tenant_id) == ("admin", "tenant-1") else []
        )
    )

    async def agent_id_of(tenant_id: str, transport_user_id: str) -> str | None:
        return "agent-scout" if transport_user_id == _AGENT else None

    core._agent_id_of = agent_id_of  # type: ignore[method-assign]
    return core, recorded, settled, told


def _event(
    event_id: str = "$long",
    *,
    content: dict[str, Any] | None = None,
    sender: str = _AGENT,
    sender_name: str | None = "scout",
    thread_root_id: str | None = None,
) -> InboundMessage:
    content = dict(content or {})
    if thread_root_id is not None:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread_root_id}
    return InboundMessage(
        room_id=_ROOM,
        event_id=event_id,
        sender=sender,
        timestamp=1700000000000,
        content=content,
        body="a reply Teams will not take",
        sender_name=sender_name,
        thread_root_id=thread_root_id,
    )


async def _relay(core: CollaborationCore, event: InboundMessage) -> None:
    await core.handle_outbound_message(RoomRef(_ROOM), event)


async def test_a_refused_message_gets_a_stand_in_that_replies_thread_under() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_TOO_LARGE]
    core, recorded, settled, told = _bridge(adapter)

    await _relay(core, _event(thread_root_id="$question"))

    # In its place, where it would have gone, saying where it is.
    assert adapter.admin == [
        (
            "⚠️ A message from scout couldn't be shown here: it's too large "
            "for a Teams message, even split into parts. It's in the Switch "
            "room.",
            "ref-of-$question",
        )
    ]
    # Mapped to the message, so a Trust note or a follow-up threaded under it
    # in the room lands under the stand-in rather than on its own.
    assert recorded == [
        {
            "external_channel_id": "C1",
            "transport_event_id": "$long",
            "external_post_id": "stand-in-1",
        }
    ]
    assert settled == [("$long", "stand-in-1")]
    assert len(told) == 1


async def test_the_room_is_told_and_the_notice_addresses_the_agent() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE]
    core, _recorded, _settled, told = _bridge(adapter)

    await _relay(core, _event())

    (notice,) = told
    assert notice["room_id"] == _ROOM
    assert notice["message_type"] is AdminMessageType.RELAY_FAILED
    # Under the message it is about.
    assert notice["thread_root_id"] == "$long"
    assert notice["body"] == (
        "⚠️ scout's message didn't reach Microsoft Teams, so people there "
        "can't see it: the Switch app hasn't been added to this private "
        "channel. Until a message gets through there, Switch won't repeat "
        "this notice."
    )
    extra = notice["extra_content"]
    assert extra[RELAY_FAILED_ABOUT_KEY] == "agent-scout"
    # So the agent answers nothing on its behalf: no refusal, no "no session".
    assert extra[AUTO_REPLY_FLAG] is True
    content = {**extra, **admin_extra_content(notice["message_type"])}
    assert relay_failure_about(content) == "agent-scout"


async def test_a_notice_about_a_threaded_message_joins_its_thread() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE]
    core, _recorded, _settled, told = _bridge(adapter)

    await _relay(core, _event(thread_root_id="$question"))

    assert told[0]["thread_root_id"] == "$question"


async def test_a_channel_that_takes_nothing_gets_no_stand_in_and_lets_go() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE]
    core, recorded, settled, told = _bridge(adapter)

    await _relay(core, _event())

    assert adapter.admin == []
    assert recorded == []
    assert settled == [("$long", None)]
    assert len(told) == 1


async def test_one_notice_per_channel_until_a_message_gets_through() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE, _PRIVATE, None, _PRIVATE]
    core, _recorded, _settled, told = _bridge(adapter)

    await _relay(core, _event("$1"))
    # An agent apologising into a channel that takes nothing adds no notice.
    await _relay(core, _event("$2"))
    assert [t["thread_root_id"] for t in told] == ["$1"]

    # Something got through: the next failure is a new one.
    await _relay(core, _event("$3"))
    await _relay(core, _event("$4"))
    assert [t["thread_root_id"] for t in told] == ["$1", "$4"]


async def test_switch_s_own_refused_message_is_told_addressed_to_nobody() -> None:
    # A command's answer, a kickoff: the room hears it went nowhere, but no
    # agent wrote it, so none is addressed. The stand-in still goes out.
    adapter = _Adapter()
    adapter.outcomes = []
    core, recorded, _settled, told = _bridge(adapter)
    admin_event = _event(
        content=admin_extra_content(AdminMessageType.COMMAND_RESULT),
        sender="@switch-admin:switch.local",
        sender_name=None,
    )

    async def refused_admin(*_a: Any, **_kw: Any) -> str:
        adapter.admin_message = original  # type: ignore[method-assign]
        raise _TOO_LARGE

    original = adapter.admin_message
    adapter.admin_message = refused_admin  # type: ignore[method-assign]

    await _relay(core, admin_event)

    [notice] = told
    assert notice["message_type"] == AdminMessageType.RELAY_FAILED
    assert notice["body"].startswith("⚠️ Switch's message didn't reach")
    assert RELAY_FAILED_ABOUT_KEY not in notice["extra_content"]
    assert adapter.admin[0][0].startswith("⚠️ A message from Switch couldn't")
    assert recorded[0]["external_post_id"] == "stand-in-1"


async def test_a_relay_failure_notice_stays_in_the_room() -> None:
    # The platform has the stand-in, or takes nothing; relaying the notice
    # would say it twice there, or fail again.
    adapter = _Adapter()
    core, recorded, _settled, _told = _bridge(adapter)
    notice = _event(
        "$notice",
        content={
            **admin_extra_content(AdminMessageType.RELAY_FAILED),
            RELAY_FAILED_ABOUT_KEY: "agent-scout",
        },
        sender="@switch-admin:switch.local",
        sender_name=None,
    )

    await _relay(core, notice)

    assert adapter.admin == []
    assert adapter.sent == []
    assert recorded == []


async def test_a_notice_about_one_agent_leaves_another_to_be_told() -> None:
    # Switch's greeting for the agent went nowhere first; the agent's own
    # message after it still reaches the agent as a notice.
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE, _PRIVATE, _PRIVATE]
    core, _recorded, _settled, told = _bridge(adapter)

    await _relay(core, _event("$greeting", content={SAID_FOR_AGENT_FLAG: True}))
    await _relay(core, _event("$own"))
    await _relay(core, _event("$again"))

    assert [
        (t["thread_root_id"], t["extra_content"].get(RELAY_FAILED_ABOUT_KEY))
        for t in told
    ] == [("$greeting", None), ("$own", "agent-scout")]


async def test_what_switch_said_for_an_agent_is_told_but_addresses_nobody() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE]
    core, _recorded, _settled, told = _bridge(adapter)

    await _relay(core, _event(content={SAID_FOR_AGENT_FLAG: True}))

    (notice,) = told
    assert RELAY_FAILED_ABOUT_KEY not in notice["extra_content"]


async def test_a_stand_in_the_platform_will_not_take_either_lets_go() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_TOO_LARGE]
    adapter.admin_refusal = RuntimeError("Teams said no again")
    core, recorded, settled, told = _bridge(adapter)

    await _relay(core, _event())

    assert recorded == []
    assert settled == [("$long", None)]
    assert len(told) == 1


async def test_with_no_admin_client_the_message_is_still_settled() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_PRIVATE]
    core, _recorded, settled, told = _bridge(adapter)
    core._client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_by_type=lambda *_a: []
    )

    await _relay(core, _event())

    assert settled == [("$long", None)]
    assert told == []


async def test_a_refused_file_is_handled_like_a_refused_message() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_TOO_LARGE]
    core, recorded, _settled, told = _bridge(adapter)
    client = SimpleNamespace(
        running=True,
        transport=SimpleNamespace(
            download_media=lambda uri: _downloaded(), held_back_released=[].append
        ),
    )
    media = InboundMedia(
        room_id=_ROOM,
        event_id="$file",
        sender=_AGENT,
        timestamp=1700000000000,
        content={"filename": "notes.md", "info": {"mimetype": "text/markdown"}},
        body="the notes",
        sender_name="scout",
        uri="mxc://switch.local/notes",
    )

    await core.handle_outbound_media(RoomRef(_ROOM), media, client)  # type: ignore[arg-type]

    assert adapter.sent == ["notes.md"]
    assert recorded[0] == {
        "external_channel_id": "C1",
        "transport_event_id": "$file",
        "external_post_id": "stand-in-1",
    }
    assert told[0]["thread_root_id"] == "$file"
    assert told[0]["extra_content"][RELAY_FAILED_ABOUT_KEY] == "agent-scout"


async def _downloaded() -> DownloadResult:
    return DownloadResult(body=b"# notes")


def test_only_an_admin_marked_notice_can_address_by_id() -> None:
    # Only Switch writes the marker, so only Switch can address an agent this
    # way; the key on anything else is ignored.
    assert relay_failure_about({RELAY_FAILED_ABOUT_KEY: "agent-scout"}) is None
    assert (
        relay_failure_about(
            {ADMIN_MARKER: {"type": "command_result"}, RELAY_FAILED_ABOUT_KEY: "x"}
        )
        is None
    )


async def test_two_failures_at_once_tell_the_room_once() -> None:
    """The delivery loop and a multi-file post given up on from its timer can
    fail in the same channel at the same moment; posting the notice takes
    time, and the second must not slip in while the first is posting."""
    adapter = _Adapter()
    adapter.outcomes = [_TOO_LARGE, _TOO_LARGE]
    core, _recorded, _settled, told = _bridge(adapter)
    admin = core._client_lifecycle.get_by_type("admin", "tenant-1")[0]
    posting = admin.send_admin

    async def slow_send_admin(room_id: str, body: str, **kwargs: Any) -> str:
        await asyncio.sleep(0.01)
        return await posting(room_id, body, **kwargs)

    admin.send_admin = slow_send_admin  # type: ignore[method-assign]

    await asyncio.gather(_relay(core, _event("$1")), _relay(core, _event("$2")))

    assert len(told) == 1


async def test_a_notice_the_room_did_not_get_is_tried_again_next_time() -> None:
    adapter = _Adapter()
    adapter.outcomes = [_TOO_LARGE, _TOO_LARGE]
    core, _recorded, _settled, told = _bridge(adapter)
    admin = core._client_lifecycle.get_by_type("admin", "tenant-1")[0]
    posting = admin.send_admin
    failures = [RuntimeError("the room is unreachable")]

    async def flaky_send_admin(room_id: str, body: str, **kwargs: Any) -> str:
        if failures:
            raise failures.pop()
        return await posting(room_id, body, **kwargs)

    admin.send_admin = flaky_send_admin  # type: ignore[method-assign]

    await _relay(core, _event("$1"))
    await _relay(core, _event("$2"))

    assert len(told) == 1


class _GroupAdapter(_Adapter):
    async def send_attachments(
        self, channel_id: str, sender_name: str, files: list[Any], **_kw: Any
    ) -> str | None:
        self.sent.append(",".join(f.filename for f in files))
        return await self._next(f"post-{len(self.sent)}")


def _group_file(index: int) -> InboundMedia:
    return InboundMedia(
        room_id=_ROOM,
        event_id=f"$f{index}",
        sender=_AGENT,
        timestamp=1700000000000 + index,
        content={
            "filename": f"f{index}.md",
            "info": {"mimetype": "text/markdown"},
            ATTACHMENT_GROUP_KEY: {"id": "g1", "index": index, "total": 2},
        },
        body=f"f{index}.md",
        sender_name="scout",
        uri=f"mxc://x/{index}",
    )


async def _relay_group(
    refusal: PlatformRefused,
) -> tuple[_GroupAdapter, list[tuple[str, str | None]], list[dict[str, Any]]]:
    adapter = _GroupAdapter()
    adapter.outcomes = [refusal]
    core, _recorded, settled, told = _bridge(adapter)
    core._outbound_groups = {}  # type: ignore[assignment]
    core._outbound_group_timers = {}  # type: ignore[assignment]

    async def downloaded(uri: str) -> DownloadResult:
        return DownloadResult(body=b"x")

    client = SimpleNamespace(
        running=True,
        transport=SimpleNamespace(
            download_media=downloaded, held_back_released=lambda room_id: None
        ),
    )
    for index in (0, 1):
        await core.handle_outbound_media(RoomRef(_ROOM), _group_file(index), client)  # type: ignore[arg-type]
    return adapter, settled, told


async def test_a_refused_multi_file_post_is_told_under_its_first_file() -> None:
    adapter, settled, told = await _relay_group(_PRIVATE)

    assert adapter.sent == ["f0.md,f1.md"]
    assert settled == [("$f0", None)]
    [notice] = told
    assert notice["thread_root_id"] == "$f0"
    assert notice["extra_content"][RELAY_FAILED_ABOUT_KEY] == "agent-scout"


async def test_a_refused_multi_file_post_in_a_channel_that_takes_posts_gets_a_stand_in() -> (
    None
):
    _adapter, settled, told = await _relay_group(_TOO_LARGE)

    assert settled == [("$f0", "stand-in-1")]
    assert len(told) == 1


class _CardAdapter(_Adapter):
    def __init__(self) -> None:
        super().__init__()
        self.card_outcomes: list[Exception | None] = []

    async def send_ui_message(self, *_args: Any, **_kw: Any) -> str | None:
        outcome = self.card_outcomes.pop(0) if self.card_outcomes else None
        if outcome is not None:
            raise outcome
        return "card-ref"


_CARD = {
    "root": "c",
    "elements": {"c": {"type": "Card", "props": {"title": "Status"}, "children": []}},
}


async def test_a_card_refused_again_after_one_got_through_is_told_again() -> None:
    adapter = _CardAdapter()
    adapter.card_outcomes = [
        CardRejectedError("bad card"),
        None,
        CardRejectedError("bad card"),
    ]
    core, _recorded, _settled, told = _bridge(adapter)

    for event_id in ("$c1", "$c2", "$c3"):
        await _relay(core, _event(event_id, content={UI_CONTENT_KEY: _CARD}))

    assert [t["thread_root_id"] for t in told] == ["$c1", "$c3"]
