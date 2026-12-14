from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import (
    MessagePartlySent,
    PlatformThrottled,
)
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.workspace_consumer import RelayFailed
from switch_core.transport import (
    DownloadResult,
    InboundMedia,
    RoomRef,
    TransportError,
)
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)


def _media_event(
    *,
    msgtype: str = "m.image",
    body: str = "cat.png",
    filename: str | None = None,
    sender: str = "@agent:s",
    sender_name: str | None = "agent-a",
    thread_root: str | None = None,
    group: dict[str, Any] | None = None,
    mimetype: str = "image/png",
    event_id: str = "$media-event",
    seq: int = 0,
) -> InboundMedia:
    content: dict[str, Any] = {
        "msgtype": msgtype,
        "body": body,
        "url": "mxc://s/abc",
        "info": {"mimetype": mimetype, "size": 5},
    }
    if group is not None:
        content["com.switch.attachment_group"] = group
    if filename is not None:
        content["filename"] = filename
    if sender_name is not None:
        content["sender_name"] = sender_name
    if thread_root is not None:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread_root}
    return InboundMedia(
        room_id="!room:s",
        event_id=event_id,
        sender=sender,
        timestamp=1700000000000,
        seq=seq,
        content=content,
        body=body,
        sender_name=sender_name,
        msgtype=msgtype,
        uri="mxc://s/abc",
        filename=filename or body,
        mimetype=mimetype,
        size=5,
        thread_root_id=thread_root,
        group=group,
    )


class _FakeAdapter:
    def __init__(self) -> None:
        self.attachments: list[dict[str, Any]] = []
        self.batches: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.unrelayed: list[dict[str, Any]] = []

    async def send_unrelayed_attachment(
        self, channel_id, sender_name, filename, size, *, caption, thread_root_id
    ):  # noqa: ANN001, ANN201
        self.unrelayed.append(
            {
                "channel_id": channel_id,
                "sender_name": sender_name,
                "filename": filename,
                "size": size,
                "caption": caption,
                "thread_root_id": thread_root_id,
            }
        )
        return "ext-ref-4"

    async def send_attachment(
        self,
        channel_id,
        sender_name,
        filename,
        mimetype,
        data,
        caption=None,
        thread_root_id=None,
    ):  # noqa: ANN001, ANN201
        self.attachments.append(
            {
                "channel_id": channel_id,
                "sender_name": sender_name,
                "filename": filename,
                "mimetype": mimetype,
                "data": data,
                "caption": caption,
                "thread_root_id": thread_root_id,
            }
        )
        return "ext-ref-1"

    async def send_attachments(
        self, channel_id, sender_name, files, caption=None, thread_root_id=None
    ):  # noqa: ANN001, ANN201
        self.batches.append(
            {
                "channel_id": channel_id,
                "sender_name": sender_name,
                "files": files,
                "caption": caption,
                "thread_root_id": thread_root_id,
            }
        )
        return "ext-ref-3"

    async def send_message(self, channel_id, sender_name, content, thread_root_id=None):  # noqa: ANN001, ANN201
        self.messages.append(
            {
                "channel_id": channel_id,
                "sender_name": sender_name,
                "content": content,
                "thread_root_id": thread_root_id,
            }
        )
        return "ext-ref-2"

    def translate_outbound(self, content: str) -> str:
        return content

    def escape_label_for_body(self, label: str) -> str:
        return label

    platform_name = "Chat"


def _fake_bridge(
    *,
    download: DownloadResult | TransportError = DownloadResult(body=b"bytes"),
    room_to_external: dict[str, str] | None = None,
    max_bytes: int = 1024,
) -> SimpleNamespace:
    adapter = _FakeAdapter()
    lookup = room_to_external or {}

    async def _external_post_for_event(transport_event_id: str) -> str | None:
        return lookup.get(transport_event_id)

    async def _room_tenant(room_id: str) -> str:
        return "tenant-1"

    ns = SimpleNamespace(
        _bridge_type="slack",
        _bridge_id="bridge-1",
        _bridge_display_name="Test workspace",
        _bridge_tenant_id="tenant-1",
        _adapter=adapter,
        _human_user_ids={"@human actor:s"},
        _workspace_consumer_transport_user_id="@bridge:s",
        _max_attachment_bytes=max_bytes,
        _external_post_for_event=_external_post_for_event,
        _outbound_groups={},
        _outbound_group_timers={},
        _flushing_outbound_groups=[],
        _channel_to_room={"chan-1": ("room-uuid", "!room:s")},
        _room_tenant=_room_tenant,
    )
    ns.recorded = posting_without_a_database(ns)
    ns._find_channel = lambda room_id=None, transport_room_id=None: (
        "chan-1" if transport_room_id == "!room:s" else None
    )
    ns._outbound_thread_root_ref = CollaborationCore._outbound_thread_root_ref.__get__(
        ns
    )
    ns._download_media = CollaborationCore._download_media.__get__(ns)
    ns._schedule_outbound_group_flush = (
        CollaborationCore._schedule_outbound_group_flush.__get__(ns)
    )
    ns._cancel_outbound_group_flush = (
        CollaborationCore._cancel_outbound_group_flush.__get__(ns)
    )
    ns._relay_outbound_group = CollaborationCore._relay_outbound_group.__get__(ns)
    ns._relay_outbound_group_again = (
        CollaborationCore._relay_outbound_group_again.__get__(ns)
    )
    ns._relay_outbound_media = CollaborationCore._relay_outbound_media.__get__(ns)
    ns._counted_outbound = CollaborationCore._counted_outbound.__get__(ns)
    ns._count_outbound_error = CollaborationCore._count_outbound_error.__get__(ns)
    ns._unlinked_if_gone = CollaborationCore._unlinked_if_gone.__get__(ns)
    ns.log_scope = CollaborationCore.log_scope.__get__(ns)
    ns._channel_scope = CollaborationCore._channel_scope.__get__(ns)
    ns._flush_incomplete_outbound_group = (
        CollaborationCore._flush_incomplete_outbound_group.__get__(ns)
    )
    ns._disclose_incomplete_group = (
        CollaborationCore._disclose_incomplete_group.__get__(ns)
    )
    ns._partly_posted = CollaborationCore._partly_posted
    ns._relay_got_through = CollaborationCore._relay_got_through.__get__(ns)
    ns._relay_reached = CollaborationCore._relay_reached.__get__(ns)
    ns._relay_failures_told = frozenset()
    ns.told = []

    async def _tell_room_relay_failed(
        channel_id: str, event: InboundMedia, **kwargs: Any
    ) -> None:
        ns.told.append({"channel_id": channel_id, "event_id": event.event_id, **kwargs})

    ns._tell_room_relay_failed = _tell_room_relay_failed

    async def _download_media(uri: str) -> DownloadResult:
        if isinstance(download, TransportError):
            raise download
        return download

    released: list[str] = []
    ns.released = released
    held_back: list[tuple[str, int, Any]] = []
    ns.held_back = held_back

    async def relay_held_back(room_id: str, seq: int, relay: Any) -> None:
        """As the workspace consumer does, short of holding: try it once, and
        keep it for the test to try again if it fails."""
        try:
            await relay()
        except Exception:
            held_back.append((room_id, seq, relay))

    ns.client = SimpleNamespace(
        running=True,
        relay_held_back=relay_held_back,
        transport=SimpleNamespace(
            download_media=_download_media, held_back_released=released.append
        ),
    )
    return ns


def _room() -> RoomRef:
    return RoomRef("!room:s")


async def test_image_relays_via_send_attachment_and_records_map() -> None:
    bridge = _fake_bridge()

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(), bridge.client
    )

    assert bridge._adapter.attachments == [
        {
            "channel_id": "chan-1",
            "sender_name": "agent-a",
            "filename": "cat.png",
            "mimetype": "image/png",
            "data": b"bytes",
            "caption": None,
            "thread_root_id": None,
        }
    ]
    assert bridge.recorded == [
        {
            "external_channel_id": "chan-1",
            "transport_event_id": "$media-event",
            "external_post_id": "ext-ref-1",
        }
    ]


async def test_caption_convention_unpacks_body_and_filename() -> None:
    bridge = _fake_bridge()

    await CollaborationCore.handle_outbound_media(
        bridge,
        _room(),
        _media_event(body="look at this", filename="plot.png"),
        bridge.client,
    )

    sent = bridge._adapter.attachments[0]
    assert sent["filename"] == "plot.png"
    assert sent["caption"] == "look at this"


async def test_threaded_media_resolves_external_root() -> None:
    bridge = _fake_bridge(room_to_external={"$root": "ext-root"})

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(thread_root="$root"), bridge.client
    )

    assert bridge._adapter.attachments[0]["thread_root_id"] == "ext-root"


async def test_human_actor_media_is_skipped() -> None:
    # Media a human actor posted originated on the platform — relaying it back
    # would echo it.
    bridge = _fake_bridge()

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(sender="@human actor:s"), bridge.client
    )

    assert bridge._adapter.attachments == []
    assert bridge._adapter.messages == []


async def test_media_without_sender_name_is_skipped() -> None:
    bridge = _fake_bridge()

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(sender_name=None), bridge.client
    )

    assert bridge._adapter.attachments == []
    assert bridge._adapter.messages == []


async def test_non_image_file_relays_natively() -> None:
    """A .pdf / .md / .csv must upload as a real file, not degrade to a text
    notice — that was the reported bug."""
    bridge = _fake_bridge()

    await CollaborationCore.handle_outbound_media(
        bridge,
        _room(),
        _media_event(msgtype="m.file", body="report.pdf", mimetype="application/pdf"),
        bridge.client,
    )

    assert bridge._adapter.messages == []
    assert len(bridge._adapter.attachments) == 1
    sent = bridge._adapter.attachments[0]
    assert sent["filename"] == "report.pdf"
    assert sent["mimetype"] == "application/pdf"
    assert sent["data"] == b"bytes"
    assert bridge.recorded[0]["external_post_id"] == "ext-ref-1"


async def test_download_failure_posts_disclosed_fallback() -> None:
    """The bytes are gone, so the size is the one the event declared."""
    bridge = _fake_bridge(download=TransportError("boom"))

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(), bridge.client
    )

    assert bridge._adapter.attachments == []
    assert bridge._adapter.unrelayed == [
        {
            "channel_id": "chan-1",
            "sender_name": "agent-a",
            "filename": "cat.png",
            "size": 5,
            "caption": None,
            "thread_root_id": None,
        }
    ]
    assert bridge.recorded[0]["external_post_id"] == "ext-ref-4"


async def test_oversize_media_posts_disclosed_fallback() -> None:
    bridge = _fake_bridge(download=DownloadResult(body=b"too big"), max_bytes=3)

    await CollaborationCore.handle_outbound_media(
        bridge,
        _room(),
        _media_event(body="look", filename="cat.png"),
        bridge.client,
    )

    assert bridge._adapter.attachments == []
    [unrelayed] = bridge._adapter.unrelayed
    assert (unrelayed["filename"], unrelayed["size"], unrelayed["caption"]) == (
        "cat.png",
        len(b"too big"),
        "look",
    )


async def test_grouped_attachments_relay_as_one_platform_post() -> None:
    """Three files sent as one message must arrive as ONE post carrying all
    three, not three separate posts."""
    bridge = _fake_bridge()
    group_id = "grp-1"

    for index, (name, mimetype) in enumerate(
        [
            ("cat.png", "image/png"),
            ("notes.md", "text/markdown"),
            ("data.csv", "text/csv"),
        ]
    ):
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.image" if index == 0 else "m.file",
                body="three files" if index == 0 else name,
                filename=name if index == 0 else None,
                mimetype=mimetype,
                event_id=f"$part-{index}",
                group={"id": group_id, "index": index, "total": 3},
            ),
            bridge.client,
        )

    # Nothing relayed until the group completed.
    assert bridge._adapter.attachments == []
    assert bridge._adapter.messages == []
    assert len(bridge._adapter.batches) == 1

    batch = bridge._adapter.batches[0]
    assert [f.filename for f in batch["files"]] == ["cat.png", "notes.md", "data.csv"]
    assert batch["caption"] == "three files"
    # The group correlates via its first event, so replies thread back.
    assert bridge.recorded[0]["transport_event_id"] == "$part-0"
    assert bridge.recorded[0]["external_post_id"] == "ext-ref-3"
    assert bridge._outbound_groups == {}


async def test_a_group_whose_post_failed_is_posted_whole_when_tried_again() -> None:
    """The last file posts the group, so its failure names the group's first
    row for the workspace consumer to hold from, and a retry that posts every
    file, not the last one alone."""
    bridge = _fake_bridge()
    posting = bridge._adapter.send_attachments
    refusals = [RuntimeError("the platform refused the post")]

    async def refuse_once(*args: Any, **kwargs: Any) -> Any:
        if refusals:
            raise refusals.pop()
        return await posting(*args, **kwargs)

    bridge._adapter.send_attachments = refuse_once
    names = ["cat.png", "notes.md", "data.csv"]
    failed: RelayFailed | None = None
    for index, name in enumerate(names):
        try:
            await CollaborationCore.handle_outbound_media(
                bridge,
                _room(),
                _media_event(
                    body="three files" if index == 0 else name,
                    filename=name if index == 0 else None,
                    event_id=f"$part-{index}",
                    group={"id": "grp-1", "index": index, "total": 3},
                    seq=10 + index,
                ),
                bridge.client,
            )
        except RelayFailed as error:
            failed = error

    assert failed is not None and failed.hold_from == 10
    assert bridge._adapter.batches == []

    await failed.retry()

    (batch,) = bridge._adapter.batches
    assert [f.filename for f in batch["files"]] == names


async def test_incomplete_group_is_flushed_with_a_disclosed_notice() -> None:
    """A group that never completes must still reach the platform, flagged —
    never silently held forever."""
    import switch_core.bridges.collaboration.collaboration_core as bc

    original = bc.OUTBOUND_GROUP_TIMEOUT_SECONDS
    bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = 0.01
    try:
        bridge = _fake_bridge()
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body="only.md",
                mimetype="text/markdown",
                group={"id": "grp-2", "index": 0, "total": 3},
            ),
            bridge.client,
        )
        assert bridge._adapter.batches == []

        await asyncio.sleep(0.1)
    finally:
        bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = original

    assert len(bridge._adapter.batches) == 1
    batch = bridge._adapter.batches[0]
    assert [f.filename for f in batch["files"]] == ["only.md"]
    assert "1 of 3" in (batch["caption"] or "")
    assert bridge._outbound_groups == {}
    # Posted, so the bridge's progress in the room may move past it.
    assert bridge.released == ["!room:s"]


async def test_an_incomplete_group_the_platform_refuses_is_held_and_tried_again() -> (
    None
):
    """The timeout posts from a task of its own, so a refusal there reaches
    nobody unless the workspace consumer is handed the post to hold, from the
    group's first row, and try again, once, with one notice."""
    import switch_core.bridges.collaboration.collaboration_core as bc

    bridge = _fake_bridge()
    posting = bridge._adapter.send_attachments
    refusals = [RuntimeError("the platform is unavailable")]

    async def refuse_once(*args: Any, **kwargs: Any) -> Any:
        if refusals:
            raise refusals.pop()
        return await posting(*args, **kwargs)

    bridge._adapter.send_attachments = refuse_once
    original = bc.OUTBOUND_GROUP_TIMEOUT_SECONDS
    bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = 0.01
    try:
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body="only.md",
                mimetype="text/markdown",
                group={"id": "grp-4", "index": 0, "total": 3},
                seq=20,
            ),
            bridge.client,
        )
        await asyncio.sleep(0.1)
    finally:
        bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = original

    assert bridge._adapter.batches == []
    ((room_id, seq, relay),) = bridge.held_back
    assert (room_id, seq) == ("!room:s", 20)

    await relay()

    (batch,) = bridge._adapter.batches
    assert [f.filename for f in batch["files"]] == ["only.md"]
    assert (batch["caption"] or "").count("1 of 3") == 1


class _ChannelGone(Exception):
    pass


class _GoneChannelAdapter(_FakeAdapter):
    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return isinstance(exc, _ChannelGone)

    async def send_attachments(self, *args: Any, **kwargs: Any) -> str | None:
        raise _ChannelGone("is_archived")


async def test_an_incomplete_group_refused_as_gone_unlinks_the_room() -> None:
    """The timer posts the group from its own task, outside the relay that
    armed it, so it unlinks the room itself."""
    import switch_core.bridges.collaboration.collaboration_core as bc

    original = bc.OUTBOUND_GROUP_TIMEOUT_SECONDS
    bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = 0.01
    try:
        bridge = _fake_bridge()
        bridge._adapter = _GoneChannelAdapter()
        unlinked: list[str] = []

        async def _unlink_gone_channel(channel_id: str, exc: BaseException) -> bool:
            unlinked.append(channel_id)
            return True

        bridge._unlink_gone_channel = _unlink_gone_channel
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body="only.md",
                mimetype="text/markdown",
                group={"id": "grp-gone", "index": 0, "total": 3},
            ),
            bridge.client,
        )

        await asyncio.sleep(0.1)
    finally:
        bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = original

    assert unlinked == ["chan-1"]
    assert bridge.released == ["!room:s"]


async def test_an_incomplete_group_is_left_to_the_next_holder_once_stopped() -> None:
    """A bridge that stopped while a group waited for its other files posts
    nothing: its progress in the room stops before the group's first file,
    so whichever process holds the bridge next reads the group again."""
    import switch_core.bridges.collaboration.collaboration_core as bc

    original = bc.OUTBOUND_GROUP_TIMEOUT_SECONDS
    bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = 0.01
    try:
        bridge = _fake_bridge()
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body="only.md",
                mimetype="text/markdown",
                group={"id": "grp-3", "index": 0, "total": 2},
            ),
            bridge.client,
        )
        bridge.client.running = False

        await asyncio.sleep(0.1)
    finally:
        bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = original

    assert bridge._adapter.batches == []
    assert bridge.released == []


async def test_a_file_arriving_while_its_group_times_out_is_still_posted() -> None:
    """The timeout posts the files that arrived; one arriving while that post
    is on its way is posted on its own, not added to a post already sent
    without it."""
    import switch_core.bridges.collaboration.collaboration_core as bc

    bridge = _fake_bridge()
    adapter = bridge._adapter
    posting = asyncio.Event()
    posted = asyncio.Event()
    send_attachments = adapter.send_attachments

    async def slow_send_attachments(*args: Any, **kwargs: Any) -> str:
        if not posting.is_set():
            posting.set()
            await posted.wait()
        result: str = await send_attachments(*args, **kwargs)
        return result

    adapter.send_attachments = slow_send_attachments
    original = bc.OUTBOUND_GROUP_TIMEOUT_SECONDS
    bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = 0.01
    try:
        for index, name in [(0, "first.md"), (1, "late.md")]:
            await CollaborationCore.handle_outbound_media(
                bridge,
                _room(),
                _media_event(
                    msgtype="m.file",
                    body=name,
                    mimetype="text/markdown",
                    event_id=f"$part-{index}",
                    group={"id": "grp-4", "index": index, "total": 2},
                ),
                bridge.client,
            )
            if index == 0:
                await asyncio.wait_for(posting.wait(), 1.0)
        posted.set()
        await asyncio.sleep(0.1)
    finally:
        bc.OUTBOUND_GROUP_TIMEOUT_SECONDS = original

    assert [[f.filename for f in batch["files"]] for batch in adapter.batches] == [
        ["first.md"],
        ["late.md"],
    ]
    assert bridge._outbound_groups == {}
    assert bridge._flushing_outbound_groups == []


async def test_a_post_cancelled_by_a_stop_lets_its_claim_go() -> None:
    """A bridge stopping past its grace cancels the post in hand. The claim
    goes with it, so the next holder, reading the message again, posts it."""
    bridge = _fake_bridge()
    sending = asyncio.Event()

    async def hanging_send_attachment(*args: Any, **kwargs: Any) -> str:
        sending.set()
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    bridge._adapter.send_attachment = hanging_send_attachment
    released: list[str] = []
    release = bridge._release_outbound

    async def recording_release(transport_event_id: str) -> None:
        released.append(transport_event_id)
        await release(transport_event_id)

    bridge._release_outbound = recording_release
    posting = asyncio.create_task(
        CollaborationCore.handle_outbound_media(
            bridge, _room(), _media_event(event_id="$cut-short"), bridge.client
        )
    )
    await asyncio.wait_for(sending.wait(), 1.0)

    posting.cancel()
    await asyncio.gather(posting, return_exceptions=True)

    assert posting.cancelled()
    assert released == ["$cut-short"]


async def test_an_attachment_sent_only_in_part_keeps_its_claim() -> None:
    """A caption split over several messages that stops part way leaves its
    first part in the channel. The claim is settled with it rather than let
    go, so the next delivery does not post those parts a second time."""
    bridge = _fake_bridge()

    async def partly(*args: Any, **kwargs: Any) -> str:
        raise MessagePartlySent(
            platform="Telegram", first_ref="ext-first", delivered=1, total=2
        )

    bridge._adapter.send_attachment = partly
    released: list[str] = []
    release = bridge._release_outbound

    async def recording_release(transport_event_id: str) -> None:
        released.append(transport_event_id)
        await release(transport_event_id)

    bridge._release_outbound = recording_release

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), _media_event(event_id="$partly"), bridge.client
    )

    assert released == []
    assert bridge.recorded == [
        {
            "external_channel_id": "chan-1",
            "transport_event_id": "$partly",
            "external_post_id": "ext-first",
        }
    ]
    [told] = bridge.told
    assert (told["event_id"], told["about_event_id"], told["what"]) == (
        "$partly",
        "$partly",
        "partial",
    )
    assert told["body"].startswith(
        "⚠️ Only 1 of 2 parts of agent-a's message reached Chat"
    )


async def test_a_throttled_group_keeps_its_files_for_when_the_last_comes_again() -> (
    None
):
    """The platform went on throttling the one post of a three-file message.
    Only the last file is handed over again, so the first two are kept, and
    the room's progress stays before the group until it is posted."""
    bridge = _fake_bridge()
    bridge.held_from = CollaborationCore.held_from.__get__(bridge)
    posted = bridge._adapter.send_attachments
    throttled = [True]

    async def throttled_once(*args: Any, **kwargs: Any) -> str:
        if throttled.pop() if throttled else False:
            raise PlatformThrottled("ratelimited", retry_after=3.0)
        return await posted(*args, **kwargs)

    bridge._adapter.send_attachments = throttled_once

    def part(index: int) -> InboundMedia:
        event = _media_event(
            msgtype="m.file",
            body=f"file-{index}.txt",
            mimetype="text/plain",
            event_id=f"$part-{index}",
            group={"id": "grp-1", "index": index, "total": 3},
        )
        return replace(event, seq=10 + index)

    for index in (0, 1):
        await CollaborationCore.handle_outbound_media(
            bridge, _room(), part(index), bridge.client
        )
    with pytest.raises(PlatformThrottled):
        await CollaborationCore.handle_outbound_media(
            bridge, _room(), part(2), bridge.client
        )

    assert bridge._adapter.batches == []
    assert bridge.held_from("!room:s") == 10

    await CollaborationCore.handle_outbound_media(
        bridge, _room(), part(2), bridge.client
    )

    assert len(bridge._adapter.batches) == 1
    assert [f.filename for f in bridge._adapter.batches[0]["files"]] == [
        "file-0.txt",
        "file-1.txt",
        "file-2.txt",
    ]
    assert bridge._outbound_groups == {}
    assert bridge.held_from("!room:s") is None


async def test_a_file_of_a_group_that_cannot_be_relayed_is_named_in_its_post() -> None:
    """One post for the whole group, the file that could not go named in it,
    rather than a post of its own beside a group that then never completes."""
    bridge = _fake_bridge()
    relay = bridge._download_media

    async def download(client: Any, uri: str | None, filename: str) -> bytes | None:
        return None if filename == "huge.bin" else await relay(client, uri, filename)

    bridge._download_media = download
    for index, name in enumerate(["notes.md", "huge.bin"]):
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body="two files" if index == 0 else name,
                filename=name if index == 0 else None,
                mimetype="text/markdown",
                event_id=f"$part-{index}",
                group={"id": "grp-u", "index": index, "total": 2},
            ),
            bridge.client,
        )

    assert bridge._adapter.unrelayed == []
    [batch] = bridge._adapter.batches
    assert [f.filename for f in batch["files"]] == ["notes.md"]
    assert batch["caption"].startswith("two files")
    assert "Not relayed to Chat: huge.bin (5 bytes)" in batch["caption"]
    assert bridge._outbound_groups == {}


async def test_a_group_none_of_which_can_be_relayed_is_one_post_naming_them() -> None:
    bridge = _fake_bridge(download=TransportError("gone"))
    for index, name in enumerate(["a.bin", "b.bin"]):
        await CollaborationCore.handle_outbound_media(
            bridge,
            _room(),
            _media_event(
                msgtype="m.file",
                body=name,
                mimetype="application/octet-stream",
                event_id=f"$part-{index}",
                group={"id": "grp-n", "index": index, "total": 2},
            ),
            bridge.client,
        )

    assert bridge._adapter.batches == [] and bridge._adapter.unrelayed == []
    [message] = bridge._adapter.messages
    assert "a.bin (5 bytes), b.bin (5 bytes)" in message["content"]
