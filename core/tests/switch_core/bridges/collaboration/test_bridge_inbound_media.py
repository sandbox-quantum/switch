from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    InboundMessage,
)
from switch_core.clients.admin_messages import (
    SENDER_IS_APP_MARKER,
    AdminMessageType,
)
from switch_core.delivery.send_limits import MessageRefused, SendRateLimited
from switch_core.trust.client import NullTrustClient


async def _not_handed_in(_msg: object) -> bool:
    """No post is in its room yet: these tests are not about second copies."""
    return False


class _FakeHumanActor:
    client_id = "human-actor-client"
    transport_user_id = "@human actor:s"

    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []
        self.media: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []

    refusal: MessageRefused | None = None

    def admit_message(self, authored: str | None) -> None:
        if self.refusal is not None:
            raise self.refusal

    async def upload_media(self, data: bytes, mimetype: str, filename: str) -> str:
        self.uploads.append({"data": data, "mimetype": mimetype, "filename": filename})
        return f"mxc://s/{filename}"

    async def send_media(
        self,
        transport_room_id,
        mxc,
        filename,
        mimetype,
        size,
        *,
        metered,
        msgtype,
        caption=None,
        thread_root_id=None,
        group=None,
        extra_content=None,
        authored=None,
    ):  # noqa: ANN001, ANN201
        self.media.append(
            {
                "matrix_room_id": transport_room_id,
                "mxc": mxc,
                "filename": filename,
                "mimetype": mimetype,
                "size": size,
                "msgtype": msgtype,
                "caption": caption,
                "thread_root_id": thread_root_id,
                "group": group,
                "extra_content": extra_content,
                "authored": authored,
            }
        )
        return f"$evt-{len(self.media) - 1}"

    async def send_message(
        self,
        transport_room_id,
        content,
        *,
        metered,
        format=None,
        thread_root_id=None,
        extra_content=None,
        authored=None,
    ):  # noqa: ANN001, ANN201, A002
        self.messages.append(
            {
                "content": content,
                "thread_root_id": thread_root_id,
                "extra_content": extra_content,
                "authored": authored,
            }
        )
        return "$evt-text"


class _FakeAdapter:
    def translate_inbound(self, content: str) -> str:
        return content

    def escape_label_for_body(self, label: str) -> str:
        return label.replace("@", "@\u200b")


async def _no_text_answer(_msg: object) -> None:
    """These tests exercise the relay, not the session half of a message."""
    return None


def _fake_bridge(session_factory: async_sessionmaker[AsyncSession]) -> SimpleNamespace:
    human_actor = _FakeHumanActor()
    recorded: list[dict[str, str]] = []

    async def _is_registered_agent(_name: str) -> bool:
        return False

    async def _ensure_human_in_room(**_kwargs: Any) -> _FakeHumanActor:
        return human_actor

    async def _record_message_map(**kwargs: str) -> None:
        recorded.append(kwargs)

    async def _repair_placeholder_username(*_args: Any, **_kwargs: Any) -> None:
        # Correcting a name recorded as a platform id; nothing these tests turn on.
        return None

    notices: list[tuple[str, AdminMessageType]] = []

    async def _post_sender_notice(
        _msg: InboundMessage, body: str, message_type: AdminMessageType
    ) -> None:
        notices.append((body, message_type))

    ns = SimpleNamespace(
        _bridge_id="bridge-1",
        _handle_text_answer=_no_text_answer,
        _repair_placeholder_username=_repair_placeholder_username,
        _adapter=_FakeAdapter(),
        _channel_to_room={"chan-1": ("room-1", "!room:s")},
        _is_registered_agent=_is_registered_agent,
        _already_handed_in=_not_handed_in,
        _ensure_human_in_room=_ensure_human_in_room,
        _record_message_map=_record_message_map,
        _trust_client=NullTrustClient(),
        _session_factory=session_factory,
        _room_tenant=AsyncMock(return_value="tenant-1"),
        human_actor=human_actor,
        recorded=recorded,
        _post_sender_notice=_post_sender_notice,
        notices=notices,
    )
    ns._tell_attachments_not_relayed = lambda msg: (
        CollaborationCore._tell_attachments_not_relayed(ns, msg)
    )
    return ns


def _msg(
    *,
    content: str = "here you go",
    attachments: list[Attachment] | None = None,
    attachment_failures: list[AttachmentFailure] | None = None,
    sender_is_app: bool = False,
) -> InboundMessage:
    return InboundMessage(
        channel_id="chan-1",
        channel_type="channel_public",
        sender_id="U1",
        sender_name="alice",
        content=content,
        message_ref="post-1",
        sender_is_app=sender_is_app,
        attachments=attachments or [],
        attachment_failures=attachment_failures or [],
    )


def _attachment(filename: str, mimetype: str) -> Attachment:
    return Attachment(filename=filename, mimetype=mimetype, data=b"bytes")


async def test_three_attachments_are_stamped_as_one_group(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            content="three files",
            attachments=[
                _attachment("cat.png", "image/png"),
                _attachment("notes.md", "text/markdown"),
                _attachment("data.csv", "text/csv"),
            ],
        ),
    )

    media = bridge.human_actor.media
    assert len(media) == 3

    group_ids = {m["group"]["id"] for m in media}
    assert len(group_ids) == 1
    assert [m["group"]["index"] for m in media] == [0, 1, 2]
    assert {m["group"]["total"] for m in media} == {3}

    # Caption convention: text rides on the first attachment only.
    assert [m["caption"] for m in media] == ["three files", None, None]
    assert [m["msgtype"] for m in media] == ["m.image", "m.file", "m.file"]
    assert [m["filename"] for m in media] == ["cat.png", "notes.md", "data.csv"]

    # The first media event stands in for the post, so replies thread back.
    assert bridge.recorded == [
        {
            "external_channel_id": "chan-1",
            "transport_event_id": "$evt-0",
            "external_post_id": "post-1",
        }
    ]
    assert bridge.human_actor.messages == []


async def test_a_post_over_its_senders_allowance_stores_none_of_its_files(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)
    refused = SendRateLimited(retry_after=1.0, burst=30, per_second=2.0, first=True)
    bridge.human_actor.refusal = refused
    bridge._tell_message_refused = AsyncMock()
    msg = _msg(attachments=[_attachment("cat.png", "image/png")])

    assert await CollaborationCore._handle_inbound_message(bridge, msg) is None

    assert bridge.human_actor.uploads == []
    assert bridge.human_actor.media == []
    bridge._tell_message_refused.assert_awaited_once_with(msg, refused, "!room:s")


async def test_a_post_delivered_again_writes_into_the_same_group(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # A delivery that stopped after the first file is sent again by the
    # platform; the files it still writes must complete the first group, not
    # start one of their own.
    bridge = _fake_bridge(session_factory)
    post = _msg(
        content="two files",
        attachments=[
            _attachment("cat.png", "image/png"),
            _attachment("notes.md", "text/markdown"),
        ],
    )

    await CollaborationCore._handle_inbound_message(bridge, post)
    await CollaborationCore._handle_inbound_message(bridge, post)

    media = bridge.human_actor.media
    assert len(media) == 4
    assert len({m["group"]["id"] for m in media}) == 1


async def test_single_attachment_carries_no_group_marker(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # A group of one needs no marker — the receiver treats an unmarked event as
    # a complete message and never buffers it.
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge, _msg(attachments=[_attachment("cat.png", "image/png")])
    )

    assert len(bridge.human_actor.media) == 1
    assert bridge.human_actor.media[0]["group"] is None
    assert bridge.human_actor.media[0]["caption"] == "here you go"


async def test_attachment_failures_are_disclosed_alongside_text(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            content="see attached",
            attachment_failures=[
                AttachmentFailure(filename="huge.zip", reason="too large")
            ],
        ),
    )

    body = bridge.human_actor.messages[0]["content"]
    assert body == "see attached\n_huge.zip did not come through: too large_"
    # The note is Switch's, so the sender's length limit is held to their words.
    assert bridge.human_actor.messages[0]["authored"] == "see attached"
    # The platform never shows its own people the room's copy, so the sender
    # is told separately.
    assert bridge.notices == [
        (
            "Your file **huge.zip** didn't come through, so no agent can see "
            "it: too large.",
            AdminMessageType.ATTACHMENT_NOT_RELAYED,
        )
    ]


async def test_attachment_failures_are_disclosed_when_text_is_empty(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # An attachment-only post whose single file failed must still say something
    # in the room — never a silent drop.
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            content="   ",
            attachment_failures=[
                AttachmentFailure(filename="huge.zip", reason="too large"),
                AttachmentFailure(filename="broken.pdf", reason="download failed"),
            ],
        ),
    )

    body = bridge.human_actor.messages[0]["content"]
    assert body.splitlines() == [
        "_huge.zip did not come through: too large_",
        "_broken.pdf did not come through: download failed_",
    ]
    assert bridge.notices == [
        (
            "Some of your files didn't come through, so no agent can see "
            "them:\n• **huge.zip**: too large\n• **broken.pdf**: download failed",
            AdminMessageType.ATTACHMENT_NOT_RELAYED,
        )
    ]


async def test_attachment_failures_ride_on_the_caption_of_relayed_media(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            content="two files, one failed",
            attachments=[_attachment("cat.png", "image/png")],
            attachment_failures=[
                AttachmentFailure(filename="huge.zip", reason="too large")
            ],
        ),
    )

    assert bridge.human_actor.messages == []
    caption = bridge.human_actor.media[0]["caption"]
    assert "two files, one failed" in caption
    assert "huge.zip" in caption
    assert bridge.human_actor.media[0]["authored"] == "two files, one failed"
    assert [body for body, _ in bridge.notices] == [
        "Your file **huge.zip** didn't come through, so no agent can see it: too large."
    ]


async def test_a_file_name_cannot_mention_anyone_in_the_senders_notice(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            attachment_failures=[
                AttachmentFailure(filename="@everyone.zip", reason="too large")
            ],
        ),
    )

    [(body, _)] = bridge.notices
    assert "@everyone" not in body
    assert "@\u200beveryone.zip" in body


async def test_a_message_whose_files_all_arrived_tells_its_sender_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge, _msg(attachments=[_attachment("cat.png", "image/png")])
    )

    assert bridge.notices == []


async def test_a_post_from_an_app_is_marked_as_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Following the conversation never delivers an app's post; this marker is
    # how it can tell.
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge, _msg(content="CI failed on main", sender_is_app=True)
    )

    assert bridge.human_actor.messages[0]["extra_content"] == {
        SENDER_IS_APP_MARKER: True
    }


async def test_a_post_from_a_person_carries_no_app_marker(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(bridge, _msg(content="hello"))

    assert bridge.human_actor.messages[0]["extra_content"] is None


async def test_files_an_app_posts_are_marked_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # An alerting app that attaches a screenshot is still an app: every file of
    # its post carries the marker, not only a text message would.
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge,
        _msg(
            content="dashboard snapshot",
            attachments=[
                _attachment("graph.png", "image/png"),
                _attachment("alert.json", "application/json"),
            ],
            sender_is_app=True,
        ),
    )

    assert [m["extra_content"] for m in bridge.human_actor.media] == [
        {SENDER_IS_APP_MARKER: True},
        {SENDER_IS_APP_MARKER: True},
    ]


async def test_files_a_person_posts_carry_no_app_marker(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge = _fake_bridge(session_factory)

    await CollaborationCore._handle_inbound_message(
        bridge, _msg(attachments=[_attachment("cat.png", "image/png")])
    )

    assert [m["extra_content"] for m in bridge.human_actor.media] == [None]
