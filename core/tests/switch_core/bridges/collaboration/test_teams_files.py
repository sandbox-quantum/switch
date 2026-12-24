"""Files on Teams: an agent's files reach Teams as one notice naming them,
since a bot cannot post a document into a channel or group chat; images a
person pastes reach the room; and every file that does not come through is
told, with why."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    BridgeOperationError,
    InboundMessage,
    OutboundAttachment,
    PendingFile,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorClient,
    BotConnectorRefused,
)
from switch_core.bridges.collaboration.teams.graph import GraphClient

from .agent_senders import every_sender_an_agent

_CHAT = "a:1chat"


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _adapter() -> TeamsAdapter:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-1",
            team_id="team-1",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    every_sender_an_agent(adapter)
    return adapter


class _Connector:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.sends.append({"conversation_id": conversation_id, "activity": activity})
        return f"MSG{len(self.sends)}"


def _wired() -> tuple[TeamsAdapter, _Connector]:
    adapter = _adapter()
    connector = _Connector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example/amer/"
    adapter._channel_type[_CHAT] = "direct"
    return adapter, connector


def _card_text(activity: dict[str, Any]) -> str:
    """Every word the card's body draws, below the agent's header."""
    card = activity["attachments"][0]["content"]
    return json.dumps(card["body"][1:], ensure_ascii=False)


def _plain_text(activity: dict[str, Any]) -> str:
    """What a surface that cannot draw the card shows: no markup engine reads
    it, so anything in it shows as typed."""
    return str(activity["attachments"][0]["content"]["fallbackText"])


# ── An agent's files ─────────────────────────────────────────────────────────


def test_several_files_are_one_notice_naming_each_with_its_size() -> None:
    adapter, connector = _wired()

    ref = _run(
        adapter.send_attachments(
            _CHAT,
            "worker",
            [
                OutboundAttachment(
                    filename="sample_data.csv", mimetype="text/csv", data=b"x" * 2048
                ),
                OutboundAttachment(
                    filename="chart.png", mimetype="image/png", data=b"x" * 300
                ),
                OutboundAttachment(
                    filename="notes.md", mimetype="text/markdown", data=b"x" * 5
                ),
            ],
            caption="Here are the results",
        )
    )

    assert ref == "MSG1"
    [send] = connector.sends
    activity = send["activity"]
    line = (
        "📎 3 files weren't sent to Microsoft Teams: sample_data.csv (2 KB), "
        "chart.png (300 bytes), notes.md (5 bytes). They're in the Switch room."
    )
    assert _plain_text(activity).endswith(f": Here are the results\n\n{line}")
    assert "Here are the results" in _card_text(activity)
    assert line in _card_text(activity)


def test_the_notice_carries_no_emphasis_to_show_as_typed() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_attachment(
            _CHAT, "worker", "my_report_final.pdf", "application/pdf", b"%PDF"
        )
    )

    activity = connector.sends[0]["activity"]
    assert _plain_text(activity).endswith(
        ": 📎 my_report_final.pdf (4 bytes) wasn't sent to Microsoft Teams. "
        "It's in the Switch room."
    )
    assert "_" not in _plain_text(activity).replace("my_report_final", "")
    assert "_" not in activity["summary"].replace("my_report_final", "")


def test_a_filename_cannot_mention_or_link() -> None:
    adapter, connector = _wired()
    adapter.prime_mention_targets({"alice": "aad-alice"})

    _run(
        adapter.send_attachment(
            _CHAT, "worker", "@alice [x](https:)evil.txt", "text/plain", b"hi"
        )
    )

    activity = connector.sends[0]["activity"]
    assert "<at>" not in _plain_text(activity)
    assert "@\u200balice" in _plain_text(activity)
    assert "]\u200b(" in _plain_text(activity)
    assert "msteams" not in activity["attachments"][0]["content"]


def test_a_file_the_bridge_could_not_fetch_is_named_without_a_size() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_unrelayed_attachment(
            _CHAT, "worker", "lost.bin", None, caption=None, thread_root_id=None
        )
    )

    assert _plain_text(connector.sends[0]["activity"]).endswith(
        ": 📎 lost.bin wasn't sent to Microsoft Teams. It's in the Switch room."
    )


def test_a_file_over_the_relay_cap_is_named_with_its_size() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_unrelayed_attachment(
            _CHAT,
            "worker",
            "big.zip",
            30 * 1024 * 1024,
            caption="the archive",
            thread_root_id=None,
        )
    )

    assert _plain_text(connector.sends[0]["activity"]).endswith(
        ": the archive\n\n📎 big.zip (30 MB) wasn't sent to Microsoft Teams. "
        "It's in the Switch room."
    )


# ── Files a person sends ─────────────────────────────────────────────────────

_TEAM = "11111111-2222-3333-4444-555555555555"
_CHANNEL = "19:c@thread.tacv2"
_SMBA_IMAGE = "https://smba.trafficmanager.net/amer/v3/attachments/0-a/views/original"


def _hosted(message_id: str, hosted_id: str, *, reply_to: str | None = None) -> str:
    path = (
        f"messages/{message_id}"
        if reply_to is None
        else f"messages/{reply_to}/replies/{message_id}"
    )
    return (
        f"https://graph.microsoft.com/v1.0/teams/{_TEAM}/channels/{_CHANNEL}/"
        f"{path}/hostedContents/{hosted_id}/$value"
    )


def _captured(adapter: TeamsAdapter) -> list[InboundMessage]:
    captured: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        captured.append(msg)

    adapter._on_message = on_message
    return captured


def _activity(
    *, conversation: dict[str, Any], attachments: list[dict[str, Any]], **extra: Any
) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "1700",
        "serviceUrl": "https://smba.trafficmanager.net/amer/",
        "text": "have a look",
        "from": {"aadObjectId": "aad-1", "name": "Alice"},
        "recipient": {"id": "28:app-123"},
        "conversation": conversation,
        "attachments": attachments,
        **extra,
    }


def _personal(attachments: list[dict[str, Any]]) -> dict[str, Any]:
    return _activity(
        conversation={"id": _CHAT, "conversationType": "personal"},
        attachments=attachments,
    )


def _channel_mention(attachments: list[dict[str, Any]]) -> dict[str, Any]:
    return _activity(
        conversation={
            "id": f"{_CHANNEL};messageid=1700",
            "conversationType": "channel",
        },
        channelData={
            "channel": {"id": _CHANNEL},
            "team": {"id": "19:team@thread.tacv2", "aadGroupId": _TEAM},
        },
        attachments=attachments,
    )


def _graph_message(
    body: str, *, attachments: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "id": "1700",
        "replyToId": None,
        "messageType": "message",
        "from": {"user": {"id": "aad-1", "displayName": "Alice"}},
        "channelIdentity": {"teamId": _TEAM, "channelId": _CHANNEL},
        "body": {"contentType": "html", "content": body},
        "attachments": attachments or [],
    }


class _Graph:
    """Graph's copy of a channel message, as `get_channel_message` reads it."""

    def __init__(self, message: dict[str, Any] | Exception) -> None:
        self.message = message
        self.reads: list[dict[str, Any]] = []

    async def get_channel_message(self, **address: Any) -> dict[str, Any]:
        self.reads.append(address)
        if isinstance(self.message, Exception):
            raise self.message
        return self.message


def test_an_image_pasted_in_a_chat_is_read_from_its_activity() -> None:
    adapter = _adapter()
    captured = _captured(adapter)

    _run(
        adapter._dispatch_activity(
            _personal(
                [
                    {"contentType": "text/html", "content": "<div><img></div>"},
                    {"contentType": "image/*", "contentUrl": _SMBA_IMAGE},
                ]
            )
        )
    )

    [msg] = captured
    assert msg.content == "have a look"
    assert msg.pending_files == [
        PendingFile(
            filename="image-1", mimetype="image/*", size=None, source=_SMBA_IMAGE
        )
    ]
    assert msg.attachment_failures == []


def test_a_file_sent_in_a_chat_is_told_not_dropped() -> None:
    adapter = _adapter()
    captured = _captured(adapter)

    _run(
        adapter._dispatch_activity(
            _personal(
                [
                    {
                        "contentType": "application/vnd.microsoft.teams.file.download.info",
                        "name": "report.pdf",
                        "content": {"downloadUrl": "https://example.invalid/f"},
                    }
                ]
            )
        )
    )

    [msg] = captured
    assert msg.pending_files == []
    [failure] = msg.attachment_failures
    assert failure.filename == "report.pdf"
    assert failure.reason.startswith("Switch can't take files in a Teams chat yet")


def test_quotes_cards_and_the_html_body_are_not_files() -> None:
    adapter = _adapter()
    captured = _captured(adapter)

    _run(
        adapter._dispatch_activity(
            _activity(
                conversation={
                    "id": "19:grp@thread.v2",
                    "conversationType": "groupChat",
                },
                attachments=[
                    {"contentType": "text/html", "content": "<p>have a look</p>"},
                    {"contentType": "messageReference", "name": "quoted"},
                    {"contentType": "forwardedMessageReference", "name": "fwd"},
                    {
                        "contentType": "application/vnd.microsoft.card.adaptive",
                        "name": "card",
                    },
                    {"contentType": "reference", "name": "plan.docx"},
                ],
            )
        )
    )

    [msg] = captured
    assert [failure.filename for failure in msg.attachment_failures] == ["plan.docx"]
    assert "group chats" in msg.attachment_failures[0].reason


def test_a_channel_image_is_taken_from_graphs_copy_of_the_message() -> None:
    adapter = _adapter()
    captured = _captured(adapter)
    adapter._channel_type[_CHANNEL] = "channel_public"
    graph = _Graph(
        _graph_message(
            f'<div><at id="0">Switch</at> have a look<img src="{_hosted("1700", "aWQ9MQ")}"></div>'
        )
    )
    adapter._graph = graph  # type: ignore[assignment]

    _run(
        adapter._dispatch_activity(
            _channel_mention([{"contentType": "image/*", "contentUrl": _SMBA_IMAGE}])
        )
    )

    assert graph.reads == [
        {
            "team_id": _TEAM,
            "channel_id": _CHANNEL,
            "message_id": "1700",
            "root_id": None,
        }
    ]
    [msg] = captured
    assert [(f.filename, f.source) for f in msg.pending_files] == [
        ("image-1", _hosted("1700", "aWQ9MQ"))
    ]


def test_graphs_copy_of_the_same_channel_message_is_not_bridged_again() -> None:
    adapter = _adapter()
    captured = _captured(adapter)
    adapter._channel_type[_CHANNEL] = "channel_public"
    graph_copy = _graph_message(f'<div><img src="{_hosted("1700", "aWQ9MQ")}"></div>')
    adapter._graph = _Graph(graph_copy)  # type: ignore[assignment]

    _run(
        adapter._dispatch_activity(
            _channel_mention([{"contentType": "image/*", "contentUrl": _SMBA_IMAGE}])
        )
    )
    _run(adapter._deliver_graph_message(graph_copy))

    assert len(captured) == 1
    assert len(captured[0].pending_files) == 1


def test_a_channel_image_graph_cannot_show_is_told_as_not_downloaded() -> None:
    adapter = _adapter()
    captured = _captured(adapter)
    adapter._channel_type[_CHANNEL] = "channel_public"
    adapter._graph = _Graph(RuntimeError("Graph is down"))  # type: ignore[assignment]

    _run(
        adapter._dispatch_activity(
            _channel_mention(
                [
                    {
                        "contentType": "image/png",
                        "name": "chart.png",
                        "contentUrl": _SMBA_IMAGE,
                    }
                ]
            )
        )
    )

    [msg] = captured
    assert msg.content.endswith("have a look")
    assert msg.pending_files == []
    assert msg.attachment_failures == [
        AttachmentFailure.not_downloaded("chart.png", "Microsoft Teams")
    ]


def test_a_captured_message_hands_over_its_pasted_images_only() -> None:
    """Emoji and a GIF from the web are part of the words; a custom emoji is a
    hosted content too, but no `<img>` shows it."""
    adapter = _adapter()
    captured = _captured(adapter)
    adapter._channel_type[_CHANNEL] = "channel_public"
    reply = _graph_message(
        "<p>two shots"
        f'<img src="{_hosted("1800", "aWQ9MQ", reply_to="1700")}">'
        '<img src="https://statics.teams.cdn.office.net/evergreen-assets/emoji.png">'
        '<img src="https://media.giphy.com/media/x/giphy.gif">'
        f'<img src="{_hosted("1800", "aWQ9Mg", reply_to="1700").replace("&", "&amp;")}">'
        '<customemoji id="e" source="https://graph.microsoft.com/v1.0/chats/x/'
        'messages/1/hostedContents/aWQ9Mw/$value"></customemoji></p>',
        attachments=[{"contentType": "messageReference", "name": None}],
    )
    reply["id"] = "1800"
    reply["replyToId"] = "1700"

    _run(adapter._deliver_graph_message(reply))

    [msg] = captured
    assert [(f.filename, f.source) for f in msg.pending_files] == [
        ("image-1", _hosted("1800", "aWQ9MQ", reply_to="1700")),
        ("image-2", _hosted("1800", "aWQ9Mg", reply_to="1700")),
    ]
    assert msg.attachment_failures == []
    assert msg.root_id == "1700"


def test_an_image_address_that_is_not_graphs_is_told_not_fetched() -> None:
    adapter = _adapter()
    captured = _captured(adapter)
    adapter._channel_type[_CHANNEL] = "channel_public"

    _run(
        adapter._deliver_graph_message(
            _graph_message(
                '<img src="https://evil.example/v1.0/teams/t/channels/c/messages/1/'
                'hostedContents/h/$value">'
            )
        )
    )

    [msg] = captured
    assert msg.pending_files == []
    assert msg.attachment_failures == [
        AttachmentFailure.not_downloaded("image-1", "Microsoft Teams")
    ]


# ── Downloading them ─────────────────────────────────────────────────────────


class _Tokens:
    def __init__(self) -> None:
        self.minted: list[str] = []

    async def graph_token(self) -> str:
        self.minted.append("graph")
        return "graph-token"

    async def bot_token(self) -> str:
        self.minted.append("bot")
        return "bot-token"

    def invalidate(self, scope: str, *, min_age_seconds: float = 0.0) -> bool:
        return False


def _serving(
    body: bytes, content_type: str | None
) -> tuple[TeamsAdapter, list[httpx.Request], _Tokens]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {} if content_type is None else {"content-type": content_type}
        return httpx.Response(200, content=body, headers=headers)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tokens = _Tokens()
    adapter = _adapter()
    adapter._graph = GraphClient(tokens=tokens, http=http)  # type: ignore[arg-type]
    adapter._connector = BotConnectorClient(
        tokens=tokens,  # type: ignore[arg-type]
        http=http,
        allowed_hosts=None,
        on_bot_disabled=lambda: None,
    )
    return adapter, requests, tokens


def test_a_channel_image_is_read_from_graph_with_the_organisations_token() -> None:
    adapter, requests, _ = _serving(b"\x89PNG-bytes", "image/png")
    source = _hosted("1700", "aWQ9MQ")

    attachment = _run(
        adapter.download_inbound_file(
            PendingFile(
                filename="image-1", mimetype="image/*", size=None, source=source
            )
        )
    )

    assert attachment == Attachment(
        filename="image-1.png", mimetype="image/png", data=b"\x89PNG-bytes"
    )
    [request] = requests
    assert str(request.url) == source
    assert request.headers["Authorization"] == "Bearer graph-token"


def test_a_chat_image_is_read_with_the_bots_token() -> None:
    adapter, requests, _ = _serving(b"jpeg-bytes", "image/jpeg")

    attachment = _run(
        adapter.download_inbound_file(
            PendingFile(
                filename="photo", mimetype="image/*", size=None, source=_SMBA_IMAGE
            )
        )
    )

    assert attachment.mimetype == "image/jpeg"
    assert attachment.filename == "photo.jpg"
    assert requests[0].headers["Authorization"] == "Bearer bot-token"


@pytest.mark.parametrize(
    "source",
    [
        "https://smba.trafficmanager.net.evil.example/v3/attachments/a",
        "https://evil.example/v3/attachments/a",
        "http://smba.trafficmanager.net/amer/v3/attachments/a",
        "https://user@smba.trafficmanager.net/amer/v3/attachments/a",
    ],
)
def test_an_address_off_the_bot_connector_is_refused_before_the_token_goes(
    source: str,
) -> None:
    adapter, requests, tokens = _serving(b"x", "image/png")

    with pytest.raises(BotConnectorRefused, match="not on a Bot Connector host"):
        _run(
            adapter.download_inbound_file(
                PendingFile(filename="x", mimetype="image/*", size=None, source=source)
            )
        )

    assert requests == []
    assert tokens.minted == []


@pytest.mark.parametrize(
    "source",
    [
        "https://graph.microsoft.com/v1.0/users/u1/hostedContents/h/$value",
        "https://graph.microsoft.com/beta/teams/t/channels/c/messages/1/hostedContents/h/$value",
        _hosted("1700", "h") + "?x=1",
        f"https://graph.microsoft.com/v1.0/teams/{_TEAM}/channels/../messages/1/hostedContents/h/$value",
        f"https://graph.microsoft.com/v1.0/teams/{_TEAM}/channels/%2e%2e/messages/1/hostedContents/h/$value",
        f"https://graph.microsoft.com/v1.0/teams/{_TEAM}/channels/%2e/messages/1/hostedContents/h/$value",
        "https://graph.microsoft.com/v1.0/chats/msg_chat/messages/msg_id/hostedContents/..%2f..%2f..%2fusers%2ftarget_user@tenant.com%2fphoto%2f/$value",
        "https://graph.microsoft.com/v1.0/chats/msg_chat/messages/msg_id/hostedContents/..%5c..%5cusers%5ctarget_user@tenant.com%5cphoto/$value",
        "https://graph.microsoft.com/v1.0/chats/msg_chat/messages/msg_id/hostedContents/%252e%252e%252fusers/$value",
    ],
)
def test_graph_is_only_asked_for_an_images_bytes(source: str) -> None:
    """None of these is the hosted-content address, so none goes to Graph; the
    Bot Connector refuses each in turn, since none is its host either."""
    adapter, requests, tokens = _serving(b"x", "image/png")

    with pytest.raises(BotConnectorRefused):
        _run(
            adapter.download_inbound_file(
                PendingFile(filename="x", mimetype="image/*", size=None, source=source)
            )
        )

    assert requests == []
    assert tokens.minted == []


def test_graph_refuses_a_foreign_address_itself() -> None:
    _adapter_, requests, tokens = _serving(b"x", "image/png")
    graph = _adapter_._graph
    assert graph is not None

    with pytest.raises(BridgeOperationError, match="did not send its token"):
        _run(
            graph.read_hosted_content(
                "https://evil.example/v1.0/teams/t/channels/c/messages/1/hostedContents/h/$value",
                limit=10,
            )
        )

    assert requests == []
    assert tokens.minted == []


@pytest.mark.parametrize("source", [_SMBA_IMAGE, _hosted("1700", "aWQ9MQ")])
def test_a_download_stops_at_the_size_limit(source: str) -> None:
    adapter, _, _ = _serving(b"x" * 64, "image/png")
    adapter.set_max_attachment_bytes(16)

    with pytest.raises(FileTooLarge):
        _run(
            adapter.download_inbound_file(
                PendingFile(
                    filename="big", mimetype="image/*", size=None, source=source
                )
            )
        )


def test_a_download_that_is_not_an_image_is_refused() -> None:
    adapter, _, _ = _serving(b"<html>sign in</html>", "text/html; charset=utf-8")

    with pytest.raises(ValueError, match="text/html where an image was expected"):
        _run(
            adapter.download_inbound_file(
                PendingFile(
                    filename="x", mimetype="image/png", size=None, source=_SMBA_IMAGE
                )
            )
        )


def test_an_image_of_no_stated_kind_is_refused() -> None:
    adapter, _, _ = _serving(b"bytes", None)

    with pytest.raises(ValueError, match="did not say what kind of image"):
        _run(
            adapter.download_inbound_file(
                PendingFile(
                    filename="x", mimetype="image/*", size=None, source=_SMBA_IMAGE
                )
            )
        )


def test_the_type_the_message_declared_stands_in_for_a_download_that_named_none() -> (
    None
):
    adapter, _, _ = _serving(b"bytes", "application/octet-stream")

    attachment = _run(
        adapter.download_inbound_file(
            PendingFile(
                filename="x", mimetype="image/gif", size=None, source=_SMBA_IMAGE
            )
        )
    )

    assert attachment.mimetype == "image/gif"
