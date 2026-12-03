from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from switch_core.bridges.collaboration.inbound_files import (
    FileTooLarge,
    read_capped_sync,
)
from switch_core.bridges.collaboration.mattermost import http_client
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
    _pending_files,
)
from switch_core.bridges.collaboration.mattermost.http_client import NoRedirectClient
from switch_core.bridges.collaboration.models import PendingFile

from .agent_senders import every_sender_an_agent


class _FakeFiles:
    """Stand-in for driver.files: canned metadata per file id."""

    def __init__(self, meta: dict[str, dict[str, object]]):
        self._meta = meta

    def get_file_metadata(self, file_id: str) -> dict[str, object]:
        return self._meta[file_id]


class _FakeClient:
    """Stand-in for the driver's client: canned bytes per file id, read as
    `NoRedirectClient.get_file_capped` reads them."""

    def __init__(self, data: dict[str, bytes]):
        self._data = data
        self.downloads: list[str] = []

    def get_file_capped(self, file_id: str, limit: int) -> bytes:
        self.downloads.append(file_id)
        return read_capped_sync(iter([self._data[file_id]]), limit)


def _adapter(files: _FakeFiles, client: _FakeClient) -> MattermostAdapter:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )
    every_sender_an_agent(adapter)
    adapter._admin_driver = type("_Driver", (), {"files": files, "client": client})()  # type: ignore[assignment]
    return adapter


def _download(adapter: MattermostAdapter, file_id: str) -> Any:
    return asyncio.run(
        adapter.download_inbound_file(
            PendingFile(
                filename=file_id,
                mimetype="application/octet-stream",
                size=None,
                source=file_id,
            )
        )
    )


def test_a_file_is_named_and_typed_from_its_metadata() -> None:
    client = _FakeClient({"f1": b"# notes"})
    adapter = _adapter(
        _FakeFiles(
            {"f1": {"mime_type": "text/markdown", "name": "notes.md", "size": 7}}
        ),
        client,
    )

    attachment = _download(adapter, "f1")

    assert attachment.filename == "notes.md"
    assert attachment.mimetype == "text/markdown"
    assert attachment.data == b"# notes"
    assert client.downloads == ["f1"]


def test_a_file_reported_oversize_is_not_downloaded() -> None:
    client = _FakeClient({"f1": b"x" * 100})
    adapter = _adapter(
        _FakeFiles(
            {"f1": {"mime_type": "application/zip", "name": "huge.zip", "size": 100}}
        ),
        client,
    )
    adapter.set_max_attachment_bytes(10)

    with pytest.raises(FileTooLarge, match="100 bytes exceeds the 10 byte limit"):
        _download(adapter, "f1")
    assert client.downloads == []


def test_a_file_that_runs_past_the_limit_is_refused() -> None:
    client = _FakeClient({"f1": b"x" * 100})
    adapter = _adapter(
        _FakeFiles({"f1": {"mime_type": "application/zip", "name": "huge.zip"}}),
        client,
    )
    adapter.set_max_attachment_bytes(10)

    with pytest.raises(FileTooLarge):
        _download(adapter, "f1")


class _Streamed:
    """A `requests` response that hands out `chunks` and counts them."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.read = 0
        self.is_redirect = False
        self.headers: dict[str, str] = {}

    def __enter__(self) -> _Streamed:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for chunk in self._chunks:
            self.read += 1
            yield chunk


def test_the_client_reads_a_file_in_chunks_and_stops_at_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _Streamed([b"x" * 10] * 100)
    asked: list[dict[str, Any]] = []

    def get(url: str, **kwargs: Any) -> _Streamed:
        asked.append({"url": url, **kwargs})
        return response

    monkeypatch.setattr(http_client.requests, "get", get)
    client = NoRedirectClient(
        {
            "url": "mm.example",
            "scheme": "https",
            "port": 443,
            "basepath": "/api/v4",
            "verify": True,
            "timeout": 10,
            "request_timeout": 10,
            "token": "",
            "auth": None,
            "debug": False,
        }
    )

    with pytest.raises(FileTooLarge):
        client.get_file_capped("f1", 25)

    assert response.read == 3
    [request] = asked
    assert request["url"].endswith("/files/f1")
    assert request["stream"] is True
    assert request["allow_redirects"] is False


# ── Outbound attachments ─────────────────────────────────────────────────────


class _FakeUploadFiles:
    def __init__(self, *, fail: bool = False) -> None:
        self.uploads: list[tuple[str, dict[str, object]]] = []
        self._fail = fail

    def upload_file(self, channel_id: str, files: dict[str, object]):  # noqa: ANN201
        if self._fail:
            raise RuntimeError("upload boom")
        self.uploads.append((channel_id, files))
        return {"file_infos": [{"id": "fid-1"}]}


class _FakePosts:
    def __init__(self) -> None:
        self.posts: list[dict[str, object]] = []

    def create_post(self, post: dict[str, object]) -> dict[str, str]:
        self.posts.append(post)
        return {"id": "post-1"}


def _egress_adapter(
    *, upload_fail: bool = False
) -> tuple[MattermostAdapter, _FakeUploadFiles, _FakePosts]:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )
    every_sender_an_agent(adapter)
    files = _FakeUploadFiles(fail=upload_fail)
    posts = _FakePosts()
    driver = type("_Driver", (), {"files": files, "posts": posts})()
    adapter._bot_drivers["agent-a"] = driver  # type: ignore[assignment]
    return adapter, files, posts


def _send(adapter: MattermostAdapter, **kwargs: object):
    loop = asyncio.new_event_loop()
    try:

        async def go():
            adapter._main_loop = asyncio.get_event_loop()
            return await adapter.send_attachment(**kwargs)  # type: ignore[arg-type]

        return loop.run_until_complete(go())
    finally:
        loop.close()


def test_send_attachment_uploads_and_posts_as_agent_bot() -> None:
    adapter, files, posts = _egress_adapter()

    ref = _send(
        adapter,
        channel_id="chan-1",
        sender_name="agent-a",
        filename="plot.png",
        mimetype="image/png",
        data=b"bytes",
        caption="the plot",
        thread_root_id="root-post",
    )

    assert ref == "post-1"
    assert len(files.uploads) == 1
    channel_id, upload_files = files.uploads[0]
    assert channel_id == "chan-1"
    filename, blob, mimetype = upload_files["files"]  # type: ignore[misc]
    assert filename == "plot.png"
    assert blob.read() == b"bytes"
    assert mimetype == "image/png"
    assert posts.posts == [
        {
            "channel_id": "chan-1",
            "message": "**agent-a (AI agent):** the plot",
            "file_ids": ["fid-1"],
            "root_id": "root-post",
        }
    ]


def test_send_attachment_without_caption_or_thread() -> None:
    adapter, _files, posts = _egress_adapter()

    ref = _send(
        adapter,
        channel_id="chan-1",
        sender_name="agent-a",
        filename="cat.png",
        mimetype="image/png",
        data=b"x",
    )

    assert ref == "post-1"
    assert posts.posts[0]["message"] == "**agent-a (AI agent)**"
    assert "root_id" not in posts.posts[0]


def test_send_attachment_upload_failure_falls_back_to_disclosed_text() -> None:
    adapter, files, posts = _egress_adapter(upload_fail=True)

    ref = _send(
        adapter,
        channel_id="chan-1",
        sender_name="agent-a",
        filename="cat.png",
        mimetype="image/png",
        data=b"x",
        caption="look",
    )

    # The failure surfaces as a visible text post, never a silent drop.
    assert ref == "post-1"
    assert files.uploads == []
    assert len(posts.posts) == 1
    message = str(posts.posts[0]["message"])
    assert "couldn't be relayed" in message
    assert "cat.png" in message
    assert "file_ids" not in posts.posts[0]


def test_a_posts_files_are_named_as_its_metadata_names_them() -> None:
    post = {
        "file_ids": ["fid-1", "fid-2"],
        "metadata": {
            "files": [
                {
                    "id": "fid-1",
                    "name": "report.pdf",
                    "mime_type": "application/pdf",
                    "size": 2048,
                }
            ]
        },
    }

    described, undescribed = _pending_files(post)

    assert described == PendingFile(
        filename="report.pdf", mimetype="application/pdf", size=2048, source="fid-1"
    )
    # A file the metadata leaves out is named by its id, and typed and sized
    # by its own metadata when it is downloaded.
    assert undescribed == PendingFile(
        filename="fid-2", mimetype="application/octet-stream", size=None, source="fid-2"
    )
