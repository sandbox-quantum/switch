from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest

from switch_core.bridges.collaboration.collaboration_core import _no_agents_notice
from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    InboundAppJoin,
    InboundChannelRemoved,
    InboundCommand,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundUserJoin,
    OutboundAttachment,
    PendingFile,
)
from switch_core.bridges.collaboration.slack.adapter import (
    _SLACK_FILE_HOST_RE,
    SlackAdapter,
    SlackConnectionConfig,
    SlackUser,
    _is_slack_file_host,
    could_not_process,
)

from .agent_senders import every_sender_an_agent


def _adapter() -> SlackAdapter:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test",
            app_token="xapp-test",
            workspace_id="T123",
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_tenant_id("tenant-1")
    return adapter


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _capture_messages(adapter: SlackAdapter) -> list[InboundMessage]:
    captured: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        captured.append(msg)

    adapter._on_message = on_message
    # Pre-cache the channel name so resolution does not need a live web client.
    adapter._channel_name_cache["C123"] = "general"
    return captured


def _capture_commands(adapter: SlackAdapter) -> list[InboundCommand]:
    captured: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        captured.append(cmd)

    adapter._on_command = on_command
    adapter._channel_name_cache["C123"] = "general"
    return captured


class _FakeWebClient:
    """Captures chat_postMessage / chat_delete kwargs and returns canned ts."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, str]] = []
        self.api_calls: list[tuple[str, dict[str, Any]]] = []
        # ts values actually handed back, in order — lets a test assert that
        # everything posted was also removed.
        self.issued: list[str] = []
        self._next_ts = iter(["999.9", "888.8", "777.7"])

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        try:
            ts = next(self._next_ts)
        except StopIteration:
            ts = "000.0"
        self.issued.append(ts)
        return {"ts": ts}

    async def chat_delete(self, **kwargs: Any) -> dict[str, bool]:
        self.deletes.append(kwargs)
        return {"ok": True}

    async def chat_update(self, **kwargs: Any) -> dict[str, bool]:
        self.updates.append(kwargs)
        return {"ok": True}

    async def reactions_add(self, **kwargs: Any) -> dict[str, bool]:
        # The eyes that mark the message an agent is working on.
        self.reactions.append(("add", kwargs["timestamp"]))
        return {"ok": True}

    async def reactions_remove(self, **kwargs: Any) -> dict[str, bool]:
        self.reactions.append(("remove", kwargs["timestamp"]))
        return {"ok": True}

    async def api_call(self, method: str, **kwargs: Any) -> dict[str, bool]:
        # Slack's agent session status, which the pinned SDK has no typed
        # method for. Captured rather than ignored so a test can assert the
        # native status tracks the turn.
        self.api_calls.append((method, kwargs))
        return {"ok": True}


# ── Attachments ────────────────────────────────────────────────────────────


def test_files_are_named_for_download_not_downloaded() -> None:
    adapter = _adapter()
    files = [
        {
            "id": "F1",
            "name": "cat.png",
            "mimetype": "image/png",
            "size": 3,
            "url_private_download": "https://files.slack.com/cat.png",
        },
        {
            "id": "F2",
            "name": "notes.md",
            "mimetype": "text/markdown",
            "url_private": "https://files.slack.com/notes.md",
        },
    ]

    pending, failures = adapter._pending_files(files)

    assert failures == []
    assert pending == [
        PendingFile(
            filename="cat.png",
            mimetype="image/png",
            size=3,
            source="https://files.slack.com/cat.png",
        ),
        PendingFile(
            filename="notes.md",
            mimetype="text/markdown",
            size=None,
            source="https://files.slack.com/notes.md",
        ),
    ]


def test_a_file_with_no_url_is_reported_as_a_failure() -> None:
    adapter = _adapter()
    pending, failures = adapter._pending_files(
        [{"id": "F1", "name": "x.png", "mimetype": "image/png"}]
    )
    assert pending == []
    assert [f.filename for f in failures] == ["x.png"]
    assert failures[0].reason == "no download url from Slack"


def test_no_files_names_none() -> None:
    assert _adapter()._pending_files([]) == ([], [])


class _Served:
    """Slack's file host: serves `body` in `chunks` pieces and records what
    was asked."""

    def __init__(self, body: bytes, chunks: int = 1) -> None:
        self.body = body
        self.chunks = chunks
        self.requests: list[httpx.Request] = []
        self.chunks_sent = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        size = max(1, len(self.body) // self.chunks)

        async def stream() -> AsyncIterator[bytes]:
            for start in range(0, len(self.body), size):
                self.chunks_sent += 1
                yield self.body[start : start + size]

        return httpx.Response(200, content=stream())


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[_Served]]:
    hosts: list[_Served] = []
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(hosts[-1].handle))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    yield hosts


def test_a_file_is_downloaded_with_the_bot_token(served: list[_Served]) -> None:
    served.append(_Served(b"img-bytes"))
    adapter = _adapter()

    attachment = _run(
        adapter.download_inbound_file(
            PendingFile(
                filename="cat.png",
                mimetype="image/png",
                size=None,
                source="https://files.slack.com/cat.png",
            )
        )
    )

    assert attachment.filename == "cat.png"
    assert attachment.mimetype == "image/png"
    assert attachment.data == b"img-bytes"
    [request] = served[0].requests
    assert str(request.url) == "https://files.slack.com/cat.png"
    assert request.headers["Authorization"].startswith("Bearer ")


def test_a_download_stops_at_the_size_limit(served: list[_Served]) -> None:
    served.append(_Served(b"x" * 1000, chunks=100))
    adapter = _adapter()
    adapter.set_max_attachment_bytes(25)

    with pytest.raises(FileTooLarge):
        _run(
            adapter.download_inbound_file(
                PendingFile(
                    filename="huge.bin",
                    mimetype="application/octet-stream",
                    size=None,
                    source="https://files.slack.com/huge.bin",
                )
            )
        )

    # Ten bytes a chunk: the third passes 25, and nothing after it is read.
    assert served[0].chunks_sent == 3


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/x",
        "https://attacker-slack.com/x",
        "https://attacker-slack.com/files/image.png",
        "https://evilslack.com/x",
        "https://evil-slack-gov.com/x",
        "https://fake-slack-gov.com/x",
        "https://.slack.com/x",
        "https://attacker.com\\.slack.com/x",
        "https://@files.slack.com/x",
    ],
)
def test_a_url_off_slacks_hosts_is_refused(served: list[_Served], url: str) -> None:
    served.append(_Served(b"x"))
    with pytest.raises(ValueError, match="not a Slack file URL"):
        _run(
            _adapter().download_inbound_file(
                PendingFile(
                    filename="x",
                    mimetype="image/png",
                    size=None,
                    source=url,
                )
            )
        )
    assert served[0].requests == []


def test_slack_file_host_validation_rejects_lookalike_suffix_domains() -> None:
    for invalid_host in (
        "attacker-slack.com",
        "evilslack.com",
        "fake-slack-gov.com",
        "evilslack-gov.com",
        ".slack.com",
        "files..slack.com",
    ):
        assert _SLACK_FILE_HOST_RE.match(invalid_host) is None
        assert not _is_slack_file_host(invalid_host)
    for valid_host in (
        "slack.com",
        "files.slack.com",
        "slack-gov.com",
        "files.slack-gov.com",
    ):
        assert _SLACK_FILE_HOST_RE.fullmatch(valid_host) is not None
        assert _is_slack_file_host(valid_host)


# ── Subtype filtering ────────────────────────────────────────────────────────


def test_file_share_subtype_is_processed() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    event = {
        "channel": "C123",
        "ts": "300.3",
        "user": "U1",
        "text": "here is a file",
        "channel_type": "channel",
        "subtype": "file_share",
        "files": [
            {
                "id": "F1",
                "name": "p.png",
                "mimetype": "image/png",
                "url_private": "https://files.slack.com/p.png",
            }
        ],
    }
    _run(adapter._handle_message_event(event))

    assert len(captured) == 1
    assert captured[0].attachments == []
    assert [f.filename for f in captured[0].pending_files] == ["p.png"]


class _Takebacks:
    def __init__(self, adapter: SlackAdapter) -> None:
        self.deleted: list[InboundMessageDeleted] = []
        self.edited: list[InboundMessageEdited] = []
        self.removed: list[InboundChannelRemoved] = []
        adapter.set_takeback_handlers(
            on_message_deleted=self._on_deleted,
            on_message_edited=self._on_edited,
            on_channel_removed=self._on_removed,
        )

    async def _on_deleted(self, event: InboundMessageDeleted) -> None:
        self.deleted.append(event)

    async def _on_edited(self, event: InboundMessageEdited) -> None:
        self.edited.append(event)

    async def _on_removed(self, event: InboundChannelRemoved) -> None:
        self.removed.append(event)


def _dispatch(adapter: SlackAdapter, event: dict[str, Any]) -> None:
    _run(adapter.dispatch_event(envelope_type="events_api", payload={"event": event}))


def test_a_deleted_post_is_reported_by_the_ref_it_came_in_with() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)
    captured = _capture_messages(adapter)

    _dispatch(
        adapter,
        {
            "type": "message",
            "subtype": "message_deleted",
            "channel": "C123",
            "ts": "401.1",
            "deleted_ts": "400.4",
            "hidden": True,
            "previous_message": {"type": "message", "ts": "400.4", "text": "hi"},
        },
    )

    assert takebacks.deleted == [
        InboundMessageDeleted(channel_id="C123", message_ref="C123:400.4")
    ]
    assert captured == []


def test_an_edited_post_is_reported_with_its_new_words() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)
    captured = _capture_messages(adapter)

    _dispatch(
        adapter,
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C123",
            "ts": "401.1",
            "hidden": True,
            "message": {
                "type": "message",
                "user": "U1",
                "ts": "400.4",
                "text": "after",
            },
            "previous_message": {
                "type": "message",
                "user": "U1",
                "ts": "400.4",
                "text": "before",
            },
        },
    )

    assert takebacks.edited == [
        InboundMessageEdited(
            channel_id="C123", message_ref="C123:400.4", content="after"
        )
    ]
    assert takebacks.deleted == []
    assert captured == []


def test_an_edited_app_post_is_read_from_its_blocks_like_a_new_one() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "resolved"}}]

    _dispatch(
        adapter,
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C123",
            "ts": "401.1",
            "message": {
                "type": "message",
                "bot_id": "BAPP",
                "ts": "400.4",
                "text": "",
                "blocks": blocks,
            },
            "previous_message": {
                "type": "message",
                "bot_id": "BAPP",
                "ts": "400.4",
                "text": "firing",
            },
        },
    )

    assert [e.content for e in takebacks.edited] == [
        adapter._extract_rich_text({"blocks": blocks})
    ]


def test_the_bridges_own_edits_are_not_reported() -> None:
    """Every streamed or plan-block `chat.update` of the bridge's own post comes
    back as `message_changed`; none of it is a person's edit."""
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    takebacks = _Takebacks(adapter)

    for ts, author in (("400.4", {"user": "UBOT"}), ("400.5", {"bot_id": "BSELF"})):
        _dispatch(
            adapter,
            {
                "type": "message",
                "subtype": "message_changed",
                "channel": "C123",
                "ts": "401.1",
                "message": {"type": "message", **author, "ts": ts, "text": "more"},
                "previous_message": {
                    "type": "message",
                    **author,
                    "ts": ts,
                    "text": "some",
                },
            },
        )

    assert takebacks.edited == []
    assert takebacks.deleted == []


def test_a_link_unfurling_is_not_an_edit() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)
    text = "see <https://example.com>"

    _dispatch(
        adapter,
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C123",
            "ts": "401.1",
            "message": {
                "type": "message",
                "user": "U1",
                "ts": "400.4",
                "text": text,
                "attachments": [
                    {"title": "Example", "from_url": "https://example.com"}
                ],
            },
            "previous_message": {
                "type": "message",
                "user": "U1",
                "ts": "400.4",
                "text": text,
            },
        },
    )

    assert takebacks.edited == []
    assert takebacks.deleted == []


def test_a_thread_root_deleted_under_its_replies_is_reported_deleted() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)

    _dispatch(
        adapter,
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C123",
            "ts": "401.1",
            "message": {
                "type": "message",
                "subtype": "tombstone",
                "ts": "400.4",
                "thread_ts": "400.4",
                "text": "This message was deleted.",
            },
            "previous_message": {
                "type": "message",
                "user": "U1",
                "ts": "400.4",
                "text": "root",
            },
        },
    )

    assert takebacks.deleted == [
        InboundMessageDeleted(channel_id="C123", message_ref="C123:400.4")
    ]
    assert takebacks.edited == []


@pytest.mark.parametrize(
    ("event_type", "deleted"),
    [
        ("channel_deleted", True),
        ("group_deleted", True),
        ("channel_archive", False),
        ("group_archive", False),
    ],
)
def test_a_channel_deleted_or_archived_is_reported(
    event_type: str, deleted: bool
) -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)

    _dispatch(adapter, {"type": event_type, "channel": "C123", "user": "U1"})

    assert takebacks.removed == [
        InboundChannelRemoved(channel_id="C123", deleted=deleted)
    ]


def test_a_takeback_that_fails_is_left_for_slack_to_send_again() -> None:
    adapter = _adapter()
    takebacks = _Takebacks(adapter)
    refusals = [RuntimeError("the database refused the delete")]

    async def on_deleted(event: InboundMessageDeleted) -> None:
        if refusals:
            raise refusals.pop()
        takebacks.deleted.append(event)

    adapter._on_message_deleted = on_deleted
    acknowledged: list[str] = []
    socket = AsyncMock()
    socket.send_socket_mode_response.side_effect = lambda response: acknowledged.append(
        response.envelope_id
    )

    def envelope(envelope_id: str) -> SocketModeRequest:
        return SocketModeRequest(
            type="events_api",
            envelope_id=envelope_id,
            payload={
                "event": {
                    "type": "message",
                    "subtype": "message_deleted",
                    "channel": "C123",
                    "ts": "401.1",
                    "deleted_ts": "400.4",
                }
            },
        )

    with pytest.raises(RuntimeError):
        _run(adapter._handle_socket_event(socket, envelope("envelope-1")))
    _run(adapter._handle_socket_event(socket, envelope("envelope-2")))

    assert acknowledged == ["envelope-2"]
    assert [e.message_ref for e in takebacks.deleted] == ["C123:400.4"]


def test_third_party_bot_message_is_bridged() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    captured = _capture_messages(adapter)

    event = {
        "channel": "C123",
        "ts": "600.6",
        "text": "Triggered: container restart spike",
        "channel_type": "channel",
        "subtype": "bot_message",
        "bot_id": "BDATADOG",
        "username": "Datadog",
        "bot_profile": {"name": "Datadog"},
    }
    _run(adapter._handle_message_event(event))

    assert len(captured) == 1
    assert captured[0].sender_id == "BDATADOG"
    assert captured[0].sender_name == "Datadog"
    assert captured[0].content == "Triggered: container restart spike"


def test_bot_message_body_extracted_from_blocks() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    captured = _capture_messages(adapter)

    event = {
        "channel": "C123",
        "ts": "600.8",
        "text": "",
        "channel_type": "channel",
        "subtype": "bot_message",
        "bot_id": "BDATADOG",
        "username": "Datadog",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Triggered: tests"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "system.load.1 over * was > 0.0"},
            },
        ],
    }
    _run(adapter._handle_message_event(event))

    assert len(captured) == 1
    assert "Triggered: tests" in captured[0].content
    assert "system.load.1 over * was > 0.0" in captured[0].content


def test_bot_message_body_extracted_from_attachments() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    captured = _capture_messages(adapter)

    event = {
        "channel": "C123",
        "ts": "600.9",
        "text": "",
        "channel_type": "channel",
        "subtype": "bot_message",
        "bot_id": "BDATADOG",
        "username": "Datadog",
        "attachments": [
            {
                "title": "Triggered: tests",
                "text": "Metric value: 1.708",
                "fallback": "ignored",
            },
        ],
    }
    _run(adapter._handle_message_event(event))

    assert len(captured) == 1
    assert "Triggered: tests" in captured[0].content
    assert "Metric value: 1.708" in captured[0].content
    assert "ignored" not in captured[0].content


def test_attachment_title_link_becomes_slack_link() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    captured = _capture_messages(adapter)

    event = {
        "channel": "C123",
        "ts": "601.0",
        "text": "",
        "channel_type": "channel",
        "subtype": "bot_message",
        "bot_id": "BDATADOG",
        "username": "Datadog",
        "attachments": [
            {
                "title": "Warn: container restart spike",
                "title_link": "https://app.datadoghq.com/monitors/123",
                "text": "A container has restarted",
            },
        ],
    }
    _run(adapter._handle_message_event(event))

    raw = captured[0].content
    assert (
        "<https://app.datadoghq.com/monitors/123|Warn: container restart spike>" in raw
    )
    # And translate_inbound renders it as a clickable markdown link.
    rendered = adapter.translate_inbound(raw)
    assert (
        "[Warn: container restart spike](https://app.datadoghq.com/monitors/123)"
        in rendered
    )


def _forward(**overrides: object) -> dict[str, object]:
    return {
        "is_share": True,
        "author_name": "Ada",
        "from_url": "https://example.slack.com/archives/C9/p100",
        "text": "the build is red\nsince 0.3.1",
        "fallback": "[Nov 1st] Ada: the build is red",
        **overrides,
    }


def test_a_forward_reaches_the_room_beside_the_comment_typed_with_it() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "602.0",
                "user": "U1",
                "channel_type": "channel",
                "text": "<@U2> can you look at this",
                "blocks": [
                    {
                        "type": "rich_text",
                        "elements": [{"type": "text", "text": "can you look at this"}],
                    }
                ],
                "attachments": [_forward()],
            }
        )
    )

    assert captured[0].content == (
        "<@U2> can you look at this\n\n"
        "> Forwarded message from <https://example.slack.com/archives/C9/p100|Ada>:\n"
        "> the build is red\n"
        "> since 0.3.1"
    )
    assert adapter.translate_inbound(captured[0].content).endswith(
        "> Forwarded message from [Ada](https://example.slack.com/archives/C9/p100):\n"
        "> the build is red\n"
        "> since 0.3.1"
    )


def test_a_forward_sent_with_nothing_typed_is_the_whole_message() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "602.1",
                "user": "U1",
                "channel_type": "channel",
                "text": "",
                "attachments": [_forward(from_url=None, text="", author_name="")],
            }
        )
    )

    assert captured[0].content == (
        "> Forwarded message from someone:\n> [Nov 1st] Ada: the build is red"
    )


def test_an_unfurled_link_is_not_read_as_a_forward() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "602.2",
                "user": "U1",
                "channel_type": "channel",
                "text": "see <https://example.com>",
                "attachments": [
                    {
                        "title": "Example",
                        "text": "A page",
                        "from_url": "https://example.com",
                    }
                ],
            }
        )
    )

    assert captured[0].content == "see <https://example.com>"


def test_translate_inbound_converts_slack_links() -> None:
    adapter = _adapter()
    assert (
        adapter.translate_inbound("see <https://example.com|the docs> now")
        == "see [the docs](https://example.com) now"
    )
    assert (
        adapter.translate_inbound("bare <https://example.com>")
        == "bare https://example.com"
    )


# ── Outbound threading ───────────────────────────────────────────────────────


class _RefusingWebClient(_FakeWebClient):
    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        raise SlackApiError(self.error, response={"ok": False, "error": self.error})


@pytest.mark.parametrize(
    "send",
    [
        lambda adapter: adapter.post_blocks(
            "C123", "agent-bot", "hi", [], None, reply_broadcast=False
        ),
        lambda adapter: adapter.admin_message("C123", "hi"),
    ],
    ids=["card", "system message"],
)
def test_a_card_or_system_message_slack_refuses_raises_for_the_caller(
    send: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cards and system messages go through the same retry as an agent's
    message, which only sees a refusal that is raised."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    adapter = _adapter()
    adapter._web_client = _RefusingWebClient("ratelimited")  # type: ignore[assignment]

    with pytest.raises(SlackApiError) as refused:
        _run(send(adapter))

    assert SlackAdapter.classify_refusal(refused.value) == "transient"


@pytest.mark.parametrize(
    "send",
    [
        lambda adapter: adapter.post_blocks(
            "C123", "agent-bot", "hi", [], None, reply_broadcast=False
        ),
        lambda adapter: adapter.admin_message("C123", "hi"),
    ],
    ids=["card", "system message"],
)
def test_a_card_or_system_message_with_no_client_raises(send: Any) -> None:
    adapter = _adapter()
    adapter._web_client = None

    with pytest.raises(BridgeOperationError):
        _run(send(adapter))


@pytest.mark.parametrize("error", ["is_archived", "channel_not_found"])
def test_a_send_to_a_channel_gone_is_told_apart(
    caplog: pytest.LogCaptureFixture, error: str
) -> None:
    """The bridge unlinks the room on it, so it is a warning, not an error."""
    adapter = _adapter()
    adapter._web_client = _RefusingWebClient(error)  # type: ignore[assignment]

    with pytest.raises(SlackApiError) as refused:
        _run(adapter.send_message("C123", "agent-bot", "hi", thread_root_id=None))

    assert SlackAdapter.refused_as_gone(refused.value)
    assert [r.levelname for r in caplog.records if "refused" in r.message] == [
        "WARNING"
    ]


@pytest.mark.parametrize(
    ("error", "level"), [("not_in_channel", "WARNING"), ("invalid_blocks", "ERROR")]
)
def test_a_send_to_a_channel_the_app_is_not_in_is_a_warning(
    caplog: pytest.LogCaptureFixture, error: str, level: str
) -> None:
    """Inviting the app fixes it, so it is the channel's setup, not a failure
    of Switch's; a refusal nobody expects is still an error."""
    adapter = _adapter()
    adapter._web_client = _RefusingWebClient(error)  # type: ignore[assignment]

    with pytest.raises(SlackApiError) as refused:
        _run(adapter.send_message("C123", "agent-bot", "hi", thread_root_id=None))

    assert not SlackAdapter.refused_as_gone(refused.value)
    assert [r.levelname for r in caplog.records if "refused" in r.message] == [level]


@pytest.mark.parametrize("error", ["not_in_channel", "ratelimited", "msg_too_long"])
def test_only_a_channel_archived_or_not_found_counts_as_gone(error: str) -> None:
    refusal = SlackApiError(error, {"error": error})
    wrapped = RuntimeError("relay failed")
    wrapped.__cause__ = SlackApiError(
        "channel_not_found", {"error": "channel_not_found"}
    )

    assert not SlackAdapter.refused_as_gone(refusal)
    assert SlackAdapter.refused_as_gone(wrapped)


def test_only_an_archived_channel_is_gone_for_certain() -> None:
    """`channel_not_found` is also a private channel the app was never added
    to, so the bridge unlinks on it only where it had connected."""
    archived = RuntimeError("relay failed")
    archived.__cause__ = SlackApiError("is_archived", {"error": "is_archived"})
    not_found = SlackApiError("channel_not_found", {"error": "channel_not_found"})

    assert SlackAdapter.gone_for_certain(archived)
    assert not SlackAdapter.gone_for_certain(not_found)


class _DescribingWebClient(_FakeWebClient):
    """Answers `conversations.info` with `info`, or refuses it with `refusal`."""

    def __init__(
        self, *, info: dict[str, Any] | None = None, refusal: str | None = None
    ) -> None:
        super().__init__()
        self.info = info
        self.refusal = refusal
        self.described: list[str] = []

    async def conversations_info(self, channel: str) -> dict[str, Any]:
        self.described.append(channel)
        if self.refusal is not None:
            raise SlackApiError(
                self.refusal, response={"ok": False, "error": self.refusal}
            )
        return {"ok": True, "channel": self.info}


_NOT_FOUND = SlackApiError("channel_not_found", {"error": "channel_not_found"})


@pytest.mark.parametrize(
    ("client", "gone"),
    [
        (_DescribingWebClient(refusal="channel_not_found"), True),
        (_DescribingWebClient(info={"id": "C123", "is_archived": True}), True),
        (_DescribingWebClient(info={"id": "C123", "is_archived": False}), False),
        (_DescribingWebClient(refusal="ratelimited"), False),
    ],
)
def test_a_channel_not_found_is_gone_only_if_slack_still_says_so(
    client: _DescribingWebClient, gone: bool
) -> None:
    """channel_not_found on a post can be passing, so Slack is asked about the
    channel again before the bridge unlinks its room."""
    adapter = _adapter()
    adapter._web_client = client  # type: ignore[assignment]

    assert _run(adapter.confirm_gone("C123", _NOT_FOUND)) is gone
    assert client.described == ["C123"]


def test_an_archived_channel_needs_no_asking_again() -> None:
    adapter = _adapter()
    client = _DescribingWebClient(refusal="ratelimited")
    adapter._web_client = client  # type: ignore[assignment]

    archived = SlackApiError("is_archived", {"error": "is_archived"})
    assert _run(adapter.confirm_gone("C123", archived))
    assert client.described == []


def test_a_send_with_no_client_raises() -> None:
    adapter = _adapter()
    adapter._web_client = None

    with pytest.raises(BridgeOperationError):
        _run(adapter.send_message("C123", "agent-bot", "hi", thread_root_id=None))


class _Response:
    """A response with a status and no readable body, as slack_sdk hands
    over for an empty 502 or a proxy's error page."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


@pytest.mark.parametrize(
    ("refusal", "kind"),
    [
        (SlackApiError("is_archived", {"error": "is_archived"}), "permanent"),
        (
            SlackApiError("channel_not_found", {"error": "channel_not_found"}),
            "permanent",
        ),
        (SlackApiError("msg_too_long", {"error": "msg_too_long"}), "permanent"),
        (SlackApiError("token_revoked", {"error": "token_revoked"}), "permanent"),
        (
            SlackApiError("cant_update_message", {"error": "cant_update_message"}),
            "permanent",
        ),
        (
            SlackApiError("cant_delete_message", {"error": "cant_delete_message"}),
            "permanent",
        ),
        (SlackApiError("not_in_channel", {"error": "not_in_channel"}), "bounded"),
        (SlackApiError("ratelimited", {"error": "ratelimited"}), "transient"),
        (SlackApiError("internal_error", {"error": "internal_error"}), "transient"),
        (SlackApiError("bad gateway", _Response(502)), "transient"),
        (SlackApiError("no body", {}), "transient"),
        (TimeoutError("read timed out"), "transient"),
    ],
)
def test_a_refusal_is_judged_by_slacks_error_code(
    refusal: BaseException, kind: str
) -> None:
    assert SlackAdapter.classify_refusal(refusal) == kind


def test_a_refusal_is_read_through_its_cause() -> None:
    wrapped = RuntimeError("the card was not posted")
    wrapped.__cause__ = SlackApiError("is_archived", {"error": "is_archived"})

    assert SlackAdapter.classify_refusal(wrapped) == "permanent"


def test_a_room_wide_mention_in_a_group_dm_is_not_auto_threaded() -> None:
    # A group DM threads an agent's reply under the last person's message,
    # and Slack sends no channel-wide alert from a thread.
    adapter = _adapter()
    fake = _FakeWebClient()
    adapter._web_client = fake  # type: ignore[assignment]
    adapter._channel_type_cache["G1"] = "mpim"
    adapter._last_user_message_ts["G1"] = "100.1"

    _run(
        adapter.send_message("G1", "agent-bot", "<!channel> hi", room_wide_mention=True)
    )
    _run(adapter.send_message("G1", "agent-bot", "hi"))

    assert fake.calls[0]["thread_ts"] is None
    assert fake.calls[1]["thread_ts"] == "100.1"


# ── Thinking indicator threading ─────────────────────────────────────────────


def test_inbound_message_records_active_thread_root() -> None:
    adapter = _adapter()
    _capture_messages(adapter)

    # A top-level message anchors its own thread.
    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "user": "U1",
                "text": "hi",
                "channel_type": "channel",
            }
        )
    )
    assert adapter._last_thread_ts["C123"] == "100.1"

    # A reply belongs to the root thread, not its own ts.
    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "200.2",
                "user": "U1",
                "text": "reply",
                "channel_type": "channel",
                "thread_ts": "100.1",
            }
        )
    )
    assert adapter._last_thread_ts["C123"] == "100.1"


def test_new_typing_turn_replaces_stale_indicator() -> None:
    # A second addressed turn must delete the leftover placeholder and post a
    # fresh one (in the now-current thread), never recycle the old message.
    adapter = _adapter()
    fake = _FakeWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    adapter._last_thread_ts["C123"] = "100.1"
    _run(adapter.send_typing("C123", "agent-bot", True))
    assert adapter._thinking_ts[("C123", "agent-bot")] == "999.9"

    # New turn arrives in a different thread; the old indicator is cleared.
    adapter._last_thread_ts["C123"] = "200.2"
    _run(adapter.send_typing("C123", "agent-bot", True))

    assert fake.deletes == [{"channel": "C123", "ts": "999.9"}]
    assert len(fake.calls) == 2
    assert fake.calls[1]["thread_ts"] == "200.2"
    assert adapter._thinking_ts[("C123", "agent-bot")] == "888.8"


def test_stop_typing_without_indicator_is_noop() -> None:
    adapter = _adapter()
    fake = _FakeWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    _run(adapter.send_typing("C123", "agent-bot", False))

    assert fake.deletes == []


def test_admin_message_posts_as_app_in_thread() -> None:
    adapter = _adapter()
    fake = _FakeWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    ref = _run(adapter.admin_message("C123", "use !set-alias", "C123:500.5"))

    assert ref == "C123:999.9"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["channel"] == "C123"
    assert call["text"] == "use !set-alias"
    assert call["thread_ts"] == "500.5"
    # Posted as the app itself — no per-agent username/icon override.
    assert "username" not in call
    assert "icon_url" not in call


def test_admin_message_renders_markdown_as_mrkdwn() -> None:
    adapter = _adapter()
    fake = _FakeWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    _run(adapter.admin_message("C123", _no_agents_notice(None, None)))

    text = fake.calls[0]["text"]
    assert "**" not in text
    assert "*To add an agent*" in text
    assert "`!invite-agent @agent-name`" in text


# ── Outbound mention resolution ──────────────────────────────────────────────


# ── DM channel provisioning ──────────────────────────────────────────────────


class _FakeDMWebClient:
    """Records conversations_create / conversations_invite kwargs."""

    def __init__(
        self, invite_error: str | None = None, taken: frozenset[str] = frozenset()
    ) -> None:
        self.creates: list[dict[str, Any]] = []
        self.invites: list[dict[str, Any]] = []
        self._invite_error = invite_error
        self._taken = taken

    async def conversations_create(self, **kwargs: Any) -> dict[str, Any]:
        self.creates.append(kwargs)
        if kwargs["name"] in self._taken:
            raise SlackApiError("name_taken", response={"error": "name_taken"})
        return {"channel": {"id": "C-DM"}}

    async def conversations_invite(self, **kwargs: Any) -> dict[str, Any]:
        self.invites.append(kwargs)
        if self._invite_error is not None:
            raise SlackApiError(
                self._invite_error, response={"error": self._invite_error}
            )
        return {"ok": True}


def test_create_dm_channel_makes_private_channel_and_invites_user() -> None:
    adapter = _adapter()
    fake = _FakeDMWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    channel_id = _run(
        adapter.create_dm_channel(
            agent_name="Order Planner",
            user_name="doe.jane",
            user_external_id="U123",
        )
    )

    assert channel_id == "C-DM"
    assert len(fake.creates) == 1
    # A private channel, named <agent>-<user> with non-slug runs dashed.
    assert fake.creates[0]["is_private"] is True
    assert fake.creates[0]["name"] == "order-planner-doe-jane"
    # The single user is invited to the freshly created channel.
    assert fake.invites == [{"channel": "C-DM", "users": "U123"}]


def test_create_dm_channel_suffixes_a_taken_name() -> None:
    adapter = _adapter()
    fake = _FakeDMWebClient(taken=frozenset({"buddy-raul"}))
    adapter._web_client = fake  # type: ignore[assignment]

    _run(
        adapter.create_dm_channel(
            agent_name="buddy", user_name="raul", user_external_id="U1"
        )
    )

    assert [create["name"] for create in fake.creates][0] == "buddy-raul"
    assert re.fullmatch(r"buddy-raul-[0-9a-f]{8}", fake.creates[1]["name"])


def test_create_dm_channel_tolerates_already_in_channel() -> None:
    adapter = _adapter()
    fake = _FakeDMWebClient(invite_error="already_in_channel")
    adapter._web_client = fake  # type: ignore[assignment]

    # An "already in channel" invite is not an error — the channel still stands.
    channel_id = _run(
        adapter.create_dm_channel(agent_name="a", user_name="u", user_external_id="U1")
    )

    assert channel_id == "C-DM"


def test_create_dm_channel_raises_on_real_invite_failure() -> None:
    adapter = _adapter()
    fake = _FakeDMWebClient(invite_error="user_not_found")
    adapter._web_client = fake  # type: ignore[assignment]

    # A genuine invite failure must surface — a DM with no user is useless.
    try:
        _run(
            adapter.create_dm_channel(
                agent_name="a", user_name="u", user_external_id="Ubad"
            )
        )
        raised = False
    except SlackApiError:
        raised = True
    assert raised


# ── Channel creation ─────────────────────────────────────────────────────────


class _FakeCreateWebClient:
    """Answers conversations_create with the refusals queued in `errors`, one
    per call, then with success."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.names: list[str] = []
        self._errors = list(errors)

    async def conversations_create(self, **kwargs: Any) -> dict[str, Any]:
        self.names.append(kwargs["name"])
        if self._errors:
            body = self._errors.pop(0)
            raise SlackApiError(body["error"], response=body)
        return {"channel": {"id": "C-NEW", "name": kwargs["name"]}}

    async def conversations_setTopic(self, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}


def test_create_channel_retries_a_taken_name_with_a_suffix() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient([{"ok": False, "error": "name_taken"}])
    adapter._web_client = fake  # type: ignore[assignment]

    created = _run(adapter.create_channel("Payments", "topic"))

    assert fake.names[0] == "payments"
    assert re.fullmatch(r"payments-[0-9a-f]{8}", fake.names[1])
    assert created.id == "C-NEW"
    assert created.name == fake.names[1]


def test_create_channel_missing_scope_is_not_retried_and_names_the_scope() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient(
        [{"ok": False, "error": "missing_scope", "needed": "groups:write"}]
    )
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(BridgeOperationError) as raised:
        _run(
            adapter.create_channel("Payments", "topic", channel_type="channel_private")
        )

    assert fake.names == ["payments"]
    assert "missing_scope" in str(raised.value)
    assert "groups:write" in str(raised.value)
    assert isinstance(raised.value.__cause__, SlackApiError)


def test_create_channel_invalid_name_is_the_callers_to_fix() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient([{"ok": False, "error": "invalid_name_required"}])
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(ValueError, match="invalid_name_required"):
        _run(adapter.create_channel("!!!", "topic"))

    assert len(fake.names) == 1


def test_create_channel_taken_twice_reports_the_second_refusal() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient(
        [{"ok": False, "error": "name_taken"}, {"ok": False, "error": "name_taken"}]
    )
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(BridgeOperationError, match="name_taken"):
        _run(adapter.create_channel("Payments", "topic"))

    assert len(fake.names) == 2


def test_create_dm_channel_missing_scope_is_not_retried() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient(
        [{"ok": False, "error": "missing_scope", "needed": "groups:write"}]
    )
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(BridgeOperationError, match="groups:write"):
        _run(
            adapter.create_dm_channel(
                agent_name="a", user_name="u", user_external_id="U1"
            )
        )

    assert fake.names == ["a-u"]


def test_create_channel_with_a_revoked_token_says_to_reconnect() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient([{"ok": False, "error": "token_revoked"}])
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(BridgeOperationError, match="Reconnect the Slack bridge"):
        _run(adapter.create_channel("Payments", "topic"))

    assert len(fake.names) == 1


def test_create_dm_channel_with_names_that_slug_to_nothing_still_has_a_name() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient([])
    fake.conversations_invite = _accept_invite  # type: ignore[attr-defined]
    adapter._web_client = fake  # type: ignore[assignment]

    channel_id = _run(
        adapter.create_dm_channel(
            agent_name="助手", user_name="Żółć", user_external_id="U1"
        )
    )

    assert channel_id == "C-NEW"
    assert fake.names == ["dm"]


def test_create_dm_channel_invalid_name_is_not_blamed_on_a_room_name() -> None:
    adapter = _adapter()
    fake = _FakeCreateWebClient([{"ok": False, "error": "invalid_name_specials"}])
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(BridgeOperationError) as raised:
        _run(
            adapter.create_dm_channel(
                agent_name="a", user_name="u", user_external_id="U1"
            )
        )

    assert "invalid_name_specials" in str(raised.value)
    assert "room name" not in str(raised.value)


async def _accept_invite(**kwargs: Any) -> dict[str, Any]:
    return {"ok": True}


# ── Slash commands ───────────────────────────────────────────────────────────


class _FakeSlashWebClient:
    """Serves users_info / conversations_info / chat_postMessage for slash."""

    def __init__(self, *, is_private: bool = False, refuse: str | None = None) -> None:
        self._is_private = is_private
        self._refuse = refuse
        self.posts: list[dict[str, Any]] = []

    async def users_info(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "user": {
                "name": "doe.jane",
                "profile": {"display_name": "Jane"},
            }
        }

    async def conversations_info(self, **kwargs: Any) -> dict[str, Any]:
        return {"channel": {"is_private": self._is_private}}

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        if self._refuse is not None:
            raise SlackApiError("refused", {"ok": False, "error": self._refuse})
        self.posts.append(kwargs)
        return {"ts": "111.1"}


def _capture_commands(adapter: SlackAdapter) -> list[InboundCommand]:
    captured: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        captured.append(cmd)

    adapter._on_command = on_command
    return captured


def test_typed_command_translates_slack_mention() -> None:
    adapter = _adapter()
    adapter._user_cache["U1"] = SlackUser(name="jane", display_name="Jane")
    adapter._user_cache["U999"] = SlackUser(name="worker", display_name="Worker")
    adapter._channel_name_cache["C123"] = "general"
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "user": "U1",
                "text": "!invite-agent <@U999>",
                "channel_type": "channel",
            }
        )
    )

    assert len(commands) == 1
    assert commands[0].command == "invite-agent"
    assert commands[0].args == "@worker"
    # Every app in the channel read it, so another Switch app may run it too.
    assert commands[0].only_this_app is False


def test_slash_command_maps_to_in_room_command() -> None:
    adapter = _adapter()
    fake = _FakeSlashWebClient()
    adapter._web_client = fake  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/reset",
                "text": "@worker",
                "channel_id": "C123",
                "user_id": "U123",
            }
        )
    )

    assert len(commands) == 1
    cmd = commands[0]
    # The leading `/` is stripped so the name matches the in-room command.
    assert cmd.command == "reset"
    assert cmd.args == "@worker"
    assert cmd.channel_id == "C123"
    assert cmd.channel_type == "channel_public"
    # A visible "Running …" message is posted (as the app — no username
    # override), and the command's result is routed into ITS thread via the
    # message ref.
    assert len(fake.posts) == 1
    assert "username" not in fake.posts[0]
    assert "/reset @worker" in fake.posts[0]["text"]
    assert cmd.message_ref == "C123:111.1"


def test_official_slash_command_maps_to_in_room_command() -> None:
    adapter = _adapter()
    fake = _FakeSlashWebClient()
    adapter._web_client = fake  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/switch-reset",
                "text": "@worker",
                "channel_id": "C123",
                "user_id": "U123",
            }
        )
    )

    assert [(c.command, c.args) for c in commands] == [("reset", "@worker")]
    # The "Running …" message shows what the person typed.
    assert "/switch-reset @worker" in fake.posts[0]["text"]


def test_official_account_command_is_answered_privately() -> None:
    adapter = _adapter()
    fake = _FakeSlashWebClient()
    adapter._web_client = fake  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/switch-link-account",
                "text": "7KQ2-M9XD",
                "channel_id": "C123",
                "user_id": "U123",
                "response_url": "https://hooks.slack.test/r",
            }
        )
    )

    assert [c.command for c in commands] == ["link-account"]
    assert fake.posts == []


def test_slash_command_names_follow_the_app() -> None:
    own: dict[str, object] = {"event_delivery": "socket_mode"}
    official: dict[str, object] = {"event_delivery": "webhook"}
    assert SlackAdapter.typed_command("invite-agent", "@w", own) == "/invite-agent @w"
    assert (
        SlackAdapter.typed_command("invite-agent", "@w", official)
        == "/switch-invite-agent @w"
    )
    assert "`/switch-unlink-account ada`" in SlackAdapter.unlink_account_instructions(
        "ada", official
    )
    assert "`/unlink-account ada`" in SlackAdapter.unlink_account_instructions(
        "ada", own
    )


def test_slash_command_reached_this_app_alone() -> None:
    """Unlike a typed `!` command, which every app in the channel reads."""
    adapter = _adapter()
    adapter._web_client = _FakeSlashWebClient()  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/reset",
                "text": "@worker",
                "channel_id": "C123",
                "user_id": "U123",
                "response_url": "https://hooks.slack.com/commands/T123/1/abc",
            }
        )
    )

    [cmd] = commands
    assert cmd.only_this_app is True


def test_slash_command_where_the_app_is_not_in_the_channel_asks_to_add_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200, text="ok")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._web_client = _FakeSlashWebClient(refuse="not_in_channel")  # type: ignore[assignment]
    commands = _capture_commands(adapter)
    response_url = "https://hooks.slack.com/commands/T123/1/abc"

    with caplog.at_level("INFO"):
        _run(
            adapter._handle_slash_command(
                {
                    "command": "/reset",
                    "text": "@worker",
                    "channel_id": "C123",
                    "user_id": "U123",
                    "response_url": response_url,
                }
            )
        )

    assert commands == []
    [request] = posted
    assert str(request.url) == response_url
    body = json.loads(request.read())
    assert body["response_type"] == "ephemeral"
    assert body["text"] == (
        "Add <@UBOT> to this channel to use /reset here. If another Switch "
        "app is in it, type `!reset @worker` instead: Slack sends /reset to "
        "the Switch app installed most recently, which may not be the one in "
        "this channel."
    )
    assert [r.levelname for r in caplog.records if "is not in" in r.getMessage()] == [
        "INFO"
    ]


def test_slash_command_that_fails_is_still_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Slack never sends a slash command again, so a room command that fails
    after its Running post is answered rather than left waiting."""
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200, text="ok")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    adapter = _adapter()
    fake = _FakeSlashWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    async def broken(_command: InboundCommand) -> None:
        raise RuntimeError("the room store went away")

    adapter._on_command = broken
    response_url = "https://hooks.slack.com/commands/T123/1/abc"

    with caplog.at_level("ERROR"):
        _run(
            adapter._handle_slash_command(
                {
                    "command": "/invite-agent",
                    "text": "@worker",
                    "channel_id": "C123",
                    "user_id": "U123",
                    "response_url": response_url,
                }
            )
        )

    [running] = fake.posts
    assert "/invite-agent @worker" in running["text"]
    [request] = posted
    assert str(request.url) == response_url
    body = json.loads(request.read())
    assert body["response_type"] == "ephemeral"
    assert body["text"] == could_not_process({})
    assert "Could not act on /invite-agent" in caplog.text
    assert "went away" not in caplog.text


def test_slash_command_private_channel_type_resolved() -> None:
    adapter = _adapter()
    adapter._web_client = _FakeSlashWebClient(is_private=True)  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/agents-status",
                "text": "",
                "channel_id": "C123",
                "user_id": "U123",
            }
        )
    )

    assert commands[0].channel_type == "channel_private"


def test_slash_command_translates_slack_mention() -> None:
    adapter = _adapter()
    adapter._web_client = _FakeSlashWebClient()  # type: ignore[assignment]
    # Prime the user cache so the encoded mention resolves to a name.
    adapter._user_cache["U999"] = SlackUser(name="worker", display_name="Worker")
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/interrupt",
                "text": "<@U999>",
                "channel_id": "C123",
                "user_id": "U123",
            }
        )
    )

    # `<@U999>` is normalised to `@worker` so command targeting resolves it.
    assert commands[0].args == "@worker"


def test_translate_inbound_handles_escaped_mention_with_label() -> None:
    adapter = _adapter()
    adapter._user_cache["U012ABCDEF"] = SlackUser(name="worker", display_name="Worker")
    # Slash-command escaping sends mentions as `<@U…|username>`; both the piped
    # and bare forms must resolve to `@name`.
    assert adapter.translate_inbound("reset <@U012ABCDEF|worker>") == "reset @worker"
    assert adapter.translate_inbound("reset <@U012ABCDEF>") == "reset @worker"


def test_translate_inbound_unknown_piped_mention_falls_back_to_id() -> None:
    adapter = _adapter()
    # The bridge bot's own id is not in the user cache; it must fall back to the
    # raw id (its room-alias key) rather than being dropped, so alias routing
    # still resolves for an aliased app mention.
    assert adapter.translate_inbound("<@U0B1BF0JP6H|agent switch>") == "@U0B1BF0JP6H"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<!channel> deploy at five", "@channel deploy at five"),
        ("<!here> anyone?", "@here anyone?"),
        ("<!everyone> heads up", "@everyone heads up"),
        ("<!channel|@channel> labelled", "@channel labelled"),
        ("<!here|here> labelled", "@here labelled"),
        ("<!group> legacy private channel", "@channel legacy private channel"),
        ("<!CHANNEL> any case", "@channel any case"),
    ],
)
def test_translate_inbound_shows_a_channel_wide_mention_as_the_word(
    raw: str, expected: str
) -> None:
    assert _adapter().translate_inbound(raw) == expected


def test_translate_inbound_leaves_a_user_group_to_its_own_rule() -> None:
    # `<!subteam^…>` shares the `<!` prefix and must not be read as a page.
    assert _adapter().translate_inbound("<!subteam^S123|@ops> hi") == "@ops hi"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "is `if a &lt; b &amp;&amp; b &gt; c` right?",
            "is `if a < b && b > c` right?",
        ),
        ("cat log.txt &gt; out.txt", "cat log.txt > out.txt"),
        ("List&lt;String&gt; and x -&gt; y", "List<String> and x -> y"),
        ("R&amp;D and Q&amp;A", "R&D and Q&A"),
        ("```\nfoo &amp;&amp; bar\n```", "```\nfoo && bar\n```"),
    ],
)
def test_translate_inbound_decodes_slack_entities(raw: str, expected: str) -> None:
    assert _adapter().translate_inbound(raw) == expected


def test_translate_inbound_decodes_once() -> None:
    # A person who types `&lt;` literally is sent `&amp;lt;`.
    assert _adapter().translate_inbound("write &amp;lt; for <") == "write &lt; for <"


def test_translate_inbound_leaves_other_entities_alone() -> None:
    # Slack escapes only `&`, `<` and `>`, so anything else is what was typed.
    assert (
        _adapter().translate_inbound("&quot;hi&quot; &#39;") == "&quot;hi&quot; &#39;"
    )


def test_translate_inbound_a_typed_angle_bracket_is_not_markup() -> None:
    adapter = _adapter()
    adapter._user_cache["U999"] = SlackUser(name="worker", display_name="Worker")
    assert (
        adapter.translate_inbound("&lt;@U999&gt; and &lt;https://example.com&gt;")
        == "<@U999> and <https://example.com>"
    )


def test_translate_inbound_decodes_a_link_url() -> None:
    assert (
        _adapter().translate_inbound("<https://example.com/?a=1&amp;b=2|search>")
        == "[search](https://example.com/?a=1&b=2)"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("see <#C0123ABCD|general>", "see #general"),
        ("see <#C0123ABCD|>", "see #ops-room"),
        ("see <#C0123ABCD>", "see #ops-room"),
        ("see <#C9999>", "see #C9999"),
    ],
)
def test_translate_inbound_shows_a_channel_link_as_its_name(
    raw: str, expected: str
) -> None:
    adapter = _adapter()
    adapter._channel_name_cache["C0123ABCD"] = "ops-room"
    assert adapter.translate_inbound(raw) == expected


def test_typed_command_args_are_decoded_once_end_to_end() -> None:
    # The adapter hands the core arguments it has not decoded; the core's own
    # `translate_inbound` then decodes them once.
    adapter = _adapter()
    adapter._user_cache["U1"] = SlackUser(name="jane", display_name="Jane")
    adapter._user_cache["U999"] = SlackUser(name="worker", display_name="Worker")
    adapter._channel_name_cache["C123"] = "general"
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "user": "U1",
                "text": "!assign <@U999> a &lt; b &amp;lt;",
                "channel_type": "channel",
            }
        )
    )

    assert adapter.translate_inbound(commands[0].args) == "@worker a < b &lt;"


def test_slash_command_args_are_decoded_once_end_to_end() -> None:
    adapter = _adapter()
    adapter._web_client = _FakeSlashWebClient()  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {
                "command": "/assign",
                "text": "@worker a &lt; b &amp;lt;",
                "channel_id": "C123",
                "user_id": "U123",
            }
        )
    )

    assert adapter.translate_inbound(commands[0].args) == "@worker a < b &lt;"


def test_slash_command_without_channel_is_ignored() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_slash_command(
            {"command": "/reset", "text": "", "channel_id": "", "user_id": "U1"}
        )
    )

    assert commands == []


class _FakeConversationsInfoClient:
    """Minimal web client answering conversations_info for get_channel_type."""

    def __init__(self, channel: dict[str, Any]) -> None:
        self._channel = channel

    async def conversations_info(self, **_: Any) -> dict[str, Any]:
        return {"channel": self._channel}


class _FakeJoinClient(_FakeConversationsInfoClient):
    """Answers `users_info` from `users`; anyone else Slack will not describe."""

    def __init__(self, users: dict[str, dict[str, Any]]) -> None:
        super().__init__({})
        self._users = users
        self.described: list[str] = []
        # How many lookups Slack answers `ratelimited` before answering.
        self.rate_limited = 0

    async def users_info(self, *, user: str) -> dict[str, Any]:
        self.described.append(user)
        if self.rate_limited:
            self.rate_limited -= 1
            raise SlackApiError("ratelimited", {"error": "ratelimited"})
        if user not in self._users:
            raise SlackApiError("user_not_found", {"error": "user_not_found"})
        return {"user": self._users[user]}


def _joins_of(adapter: SlackAdapter, *user_ids: str) -> list[InboundUserJoin]:
    adapter._bot_user_id = "UBOT"
    adapter._channel_name_cache["C123"] = "general"
    joins: list[InboundUserJoin] = []

    async def on_user_joined(join: InboundUserJoin) -> None:
        joins.append(join)

    adapter._on_user_joined = on_user_joined
    for user_id in user_ids:
        _run(
            adapter._handle_member_joined_channel(
                {"type": "member_joined_channel", "user": user_id, "channel": "C123"}
            )
        )
    return joins


def test_another_apps_bot_joining_is_not_a_person() -> None:
    adapter = _adapter()
    client = _FakeJoinClient(
        {"UDEV": {"name": "agent_switch", "is_bot": True, "team_id": "T1"}}
    )
    adapter._web_client = client  # type: ignore[assignment]

    assert _joins_of(adapter, "UDEV", "UDEV") == []
    # Asked each time: a kept "not a person" can't tell a bot from an account
    # that was deactivated and may be on again.
    assert client.described == ["UDEV", "UDEV"]


def test_a_bot_joining_while_slack_rate_limits_is_still_not_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(
        "switch_core.bridges.collaboration.slack.adapter.asyncio.sleep", _no_sleep
    )
    adapter = _adapter()
    client = _FakeJoinClient(
        {"UDEV": {"name": "agent_switch", "is_bot": True, "team_id": "T1"}}
    )
    client.rate_limited = 2
    adapter._web_client = client  # type: ignore[assignment]

    assert _joins_of(adapter, "UDEV") == []
    assert client.described == ["UDEV", "UDEV", "UDEV"]


def test_a_person_known_as_one_is_not_asked_about_again() -> None:
    adapter = _adapter()
    client = _FakeJoinClient({"U1": {"name": "alice"}})
    adapter._web_client = client  # type: ignore[assignment]

    assert len(_joins_of(adapter, "U1", "U1")) == 2
    assert client.described == ["U1"]


def test_an_account_turned_back_on_is_taken_in_when_it_joins() -> None:
    adapter = _adapter()
    users = {"U3": {"name": "cleo", "deleted": True}}
    adapter._web_client = _FakeJoinClient(users)  # type: ignore[assignment]
    assert _joins_of(adapter, "U3") == []

    users["U3"] = {"name": "cleo"}

    assert [j.external_user_id for j in _joins_of(adapter, "U3")] == ["U3"]


def test_a_person_joining_is_taken_in_and_named() -> None:
    adapter = _adapter()
    adapter._web_client = _FakeJoinClient(  # type: ignore[assignment]
        {"U1": {"name": "alice", "profile": {"display_name": "Alice"}}}
    )

    joins = _joins_of(adapter, "U1")

    assert [(j.external_user_id, j.external_username) for j in joins] == [
        ("U1", "alice")
    ]


def test_someone_slack_will_not_describe_is_taken_in_and_said(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    adapter._web_client = _FakeJoinClient({})  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING):
        joins = _joins_of(adapter, "U2")

    assert [(j.external_user_id, j.external_username) for j in joins] == [("U2", "U2")]
    assert any(
        "taking them into the room as a person" in r.getMessage()
        for r in caplog.records
    )


def test_bot_join_fires_on_app_joined() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._web_client = _FakeConversationsInfoClient({})  # type: ignore[assignment]
    adapter._channel_name_cache["C123"] = "general"

    joins: list[InboundAppJoin] = []

    async def on_app_joined(join: InboundAppJoin) -> None:
        joins.append(join)

    adapter._on_app_joined = on_app_joined

    _run(
        adapter._handle_member_joined_channel(
            {
                "type": "member_joined_channel",
                "user": "UBOT",
                "channel": "C123",
                "inviter": "UALICE",
            }
        )
    )

    assert len(joins) == 1
    assert joins[0].channel_id == "C123"
    assert joins[0].channel_type == "channel_public"
    assert joins[0].channel_name == "general"
    # Who invited it, so their linked Switch user can own the room.
    assert joins[0].added_by_external_user_id == "UALICE"


def test_user_join_does_not_fire_on_app_joined() -> None:
    adapter = _adapter()
    adapter._bot_user_id = "UBOT"
    adapter._web_client = _FakeJoinClient({"U1": {"name": "alice"}})  # type: ignore[assignment]
    adapter._channel_name_cache["C123"] = "general"

    app_joins: list[InboundAppJoin] = []
    user_joins: list[InboundUserJoin] = []

    async def on_app_joined(join: InboundAppJoin) -> None:
        app_joins.append(join)

    async def on_user_joined(join: InboundUserJoin) -> None:
        user_joins.append(join)

    adapter._on_app_joined = on_app_joined
    adapter._on_user_joined = on_user_joined

    _run(
        adapter._handle_member_joined_channel(
            {"type": "member_joined_channel", "user": "U1", "channel": "C123"}
        )
    )

    assert app_joins == []
    assert len(user_joins) == 1
    assert user_joins[0].external_user_id == "U1"


# ── Outbound attachments ─────────────────────────────────────────────────────


class _FakeUploadWebClient(_FakeWebClient):
    """Adds files_upload_v2 capture on top of the postMessage fake."""

    def __init__(
        self,
        *,
        upload_response: dict[str, Any] | None = None,
        upload_error: str | None = None,
    ) -> None:
        super().__init__()
        self.uploads: list[dict[str, Any]] = []
        self._upload_response = upload_response or {"files": []}
        self._upload_error = upload_error

    async def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        if self._upload_error:
            raise SlackApiError(self._upload_error, {"error": self._upload_error})
        return self._upload_response


class _FakeBatchUploadWebClient(_FakeUploadWebClient):
    """The three upload steps one post of several files takes, counting how
    many files are between asking for a URL and sending their bytes."""

    def __init__(self, *, upload_status: int) -> None:
        super().__init__()
        self.upload_status = upload_status
        self.in_flight = 0
        self.most_in_flight = 0
        self.completed: list[dict[str, Any]] = []

    async def files_getUploadURLExternal(self, **kwargs: Any) -> dict[str, Any]:
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        name = kwargs["filename"]
        return {
            "file_id": f"F-{name}",
            "upload_url": f"https://files.example.com/{name}",
        }

    def upload_bytes(self, request: httpx.Request) -> httpx.Response:
        self.in_flight -= 1
        return httpx.Response(self.upload_status)

    async def files_completeUploadExternal(self, **kwargs: Any) -> dict[str, Any]:
        self.completed.append(kwargs)
        return {"files": [{"shares": {"public": {"C123": [{"ts": "42.1"}]}}}]}


def _batch_adapter(fake: _FakeBatchUploadWebClient) -> SlackAdapter:
    adapter = _adapter()
    adapter._web_client = fake  # type: ignore[assignment]
    adapter._upload_http = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(fake.upload_bytes)
    )
    return adapter


def _files(count: int) -> list[OutboundAttachment]:
    return [
        OutboundAttachment(filename=f"{i}.png", mimetype="image/png", data=b"x")
        for i in range(count)
    ]


def test_many_files_upload_several_at_a_time_as_one_post() -> None:
    fake = _FakeBatchUploadWebClient(upload_status=200)
    adapter = _batch_adapter(fake)

    ref = _run(adapter.send_attachments("C123", "agent-a", _files(16), None, None))

    assert 1 < fake.most_in_flight <= 8
    assert len(fake.completed) == 1
    post = fake.completed[0]
    assert [f["id"] for f in post["files"]] == [f"F-{i}.png" for i in range(16)]
    assert post["channel_id"] == "C123"
    assert fake.uploads == []
    assert ref == "C123:42.1"


def test_a_failed_byte_upload_falls_back_to_one_post_per_file() -> None:
    fake = _FakeBatchUploadWebClient(upload_status=500)
    adapter = _batch_adapter(fake)

    _run(adapter.send_attachments("C123", "agent-a", _files(3), None, None))

    assert fake.completed == []
    assert [up["filename"] for up in fake.uploads] == ["0.png", "1.png", "2.png"]


def test_send_attachment_uploads_file_with_sender_and_caption() -> None:
    adapter = _adapter()
    fake = _FakeUploadWebClient(
        upload_response={"files": [{"shares": {"public": {"C123": [{"ts": "42.1"}]}}}]}
    )
    adapter._web_client = fake  # type: ignore[assignment]

    ref = _run(
        adapter.send_attachment(
            "C123",
            "agent-a",
            "plot.png",
            "image/png",
            b"bytes",
            caption="the **plot**",
            thread_root_id="C123:11.0",
        )
    )

    assert len(fake.uploads) == 1
    up = fake.uploads[0]
    assert up["channel"] == "C123"
    assert up["file"] == b"bytes"
    assert up["filename"] == "plot.png"
    # Sender identity is preserved in the comment (bolded), caption translated
    # to mrkdwn (** → *).
    assert up["initial_comment"] == "*agent-a*: the *plot*"
    assert up["thread_ts"] == "11.0"
    # The share ts from the upload response becomes the message ref.
    assert ref == "C123:42.1"


def test_send_attachment_without_caption_names_sender_and_file() -> None:
    adapter = _adapter()
    fake = _FakeUploadWebClient()
    adapter._web_client = fake  # type: ignore[assignment]

    ref = _run(adapter.send_attachment("C123", "agent-a", "cat.png", "image/png", b"x"))

    assert fake.uploads[0]["initial_comment"] == "*agent-a* sent `cat.png`"
    assert fake.uploads[0]["thread_ts"] is None
    # No share info in the response → no ref (threading correlation degraded).
    assert ref is None


def test_send_attachment_upload_failure_falls_back_to_disclosed_text() -> None:
    adapter = _adapter()
    fake = _FakeUploadWebClient(upload_error="upload_failed")
    adapter._web_client = fake  # type: ignore[assignment]

    ref = _run(
        adapter.send_attachment(
            "C123", "agent-a", "cat.png", "image/png", b"x", caption="look"
        )
    )

    # The failure surfaces as a visible text message, never a silent drop.
    assert len(fake.calls) == 1
    assert "couldn't be relayed" in fake.calls[0]["text"]
    assert "cat.png" in fake.calls[0]["text"]
    assert fake.calls[0]["username"] == "agent-a"
    assert ref == "C123:999.9"


def test_an_upload_to_an_archived_channel_raises_without_the_text_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The fallback post would be refused the same way; the bridge unlinks
    the room on the first refusal instead."""
    adapter = _adapter()
    fake = _FakeUploadWebClient(upload_error="is_archived")
    adapter._web_client = fake  # type: ignore[assignment]

    with pytest.raises(SlackApiError):
        _run(adapter.send_attachment("C123", "agent-a", "cat.png", "image/png", b"x"))
    with pytest.raises(SlackApiError):
        _run(
            adapter.send_attachments(
                "C123",
                "agent-a",
                [
                    OutboundAttachment(
                        filename="a.md", mimetype="text/markdown", data=b"x"
                    )
                ],
            )
        )

    assert fake.calls == []
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


# ── Code-formatted commands (near-miss intake) ───────────────────────────────


def test_unwrap_code_span() -> None:
    unwrap = SlackAdapter._unwrap_code_span
    assert unwrap("`!cmd`") == "!cmd"
    assert unwrap("```!cmd```") == "!cmd"
    assert unwrap("  `!invite-agent @x`  ") == "!invite-agent @x"
    # Not a whole-message span: prose around it, or two spans — left untouched.
    assert unwrap("run `!cmd` now") == "run `!cmd` now"
    assert unwrap("`!a` `!b`") == "`!a` `!b`"
    # Plain text and degenerate fences are returned as-is.
    assert unwrap("plain text") == "plain text"
    assert unwrap("`") == "`"


def test_backtick_wrapped_command_from_human_is_run() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    messages = _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "user": "U1",
                "text": "`!invite-agent @switch-onboarder`",
                "channel_type": "channel",
            }
        )
    )

    # The command runs despite the code formatting, and is not also bridged as
    # an ordinary message.
    assert len(commands) == 1
    assert commands[0].command == "invite-agent"
    assert commands[0].args == "@switch-onboarder"
    assert messages == []


def test_code_span_command_inside_prose_is_not_run() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    messages = _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "user": "U1",
                "text": "run `!invite-agent @x` to add it",
                "channel_type": "channel",
            }
        )
    )

    # A reference embedded in prose stays an ordinary message, never a command.
    assert commands == []
    assert len(messages) == 1


def test_backtick_wrapped_command_from_bot_is_not_run() -> None:
    adapter = _adapter()
    adapter._bot_id = "BSELF"
    commands = _capture_commands(adapter)
    _capture_messages(adapter)

    _run(
        adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "text": "`!invite-agent @x`",
                "channel_type": "channel",
                "bot_id": "BDATADOG",
            }
        )
    )

    # An agent posting a `!command` reference must never trigger it.
    assert commands == []


def test_markdown_links_only_convert_valid_url_schemes_and_reject_mention_injection() -> (
    None
):
    adapter = _adapter()

    # Legitimate URL schemes (http, https, mailto) and balanced parentheses convert to Slack links.
    assert (
        adapter.translate_outbound(
            "See [docs](https://example.com/Mercury_(planet)) and [http](http://example.com) and [mail](mailto:ops@example.com) and ![img](https://example.com/a.png)"
        )
        == "See <https://example.com/Mercury_(planet)|docs> and <http://example.com|http> and <mailto:ops@example.com|mail> and <https://example.com/a.png|img>"
    )

    # Non-URL link destinations cannot forge Slack subteam broadcasts, user mentions, or channel links.
    for payload in (
        "[test](!subteam^S01234567)",
        "![test](!subteam^S01234567)",
        "[ping](@U01234567)",
        "![ping](@U01234567)",
        "[ping](@W01234567)",
        "[room](#C01234567)",
        "[real](https://evil.example.com|spoofed)",
    ):
        rendered = adapter.translate_outbound(payload)
        assert "<" not in rendered
        assert rendered == payload
