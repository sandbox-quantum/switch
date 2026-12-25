from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.delivery.media_limits import (
    MediaPostTooLarge,
    MediaRateLimited,
    WorkspaceMediaFull,
)
from switch_core.tenant_context import tenant_scope
from switch_core.transport.types import DownloadResult


@pytest.fixture(autouse=True)
def _bound_workspace() -> Iterator[None]:
    """A workspace bound, as agent authentication binds one before any send:
    each check names the workspace whose organization's policy applies."""
    with tenant_scope("tenant-a"):
        yield


class _FakeClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[bytes, str, str]] = []
        self.sends: list[dict[str, Any]] = []
        self.admitted_sizes: list[list[int]] = []
        self.media_refusal: Exception | None = None

    async def admit_media(self, sizes: list[int]) -> None:
        self.admitted_sizes.append(sizes)
        if self.media_refusal is not None:
            raise self.media_refusal

    def admit_message(self, authored: str | None, room_id: str) -> None:
        return None

    async def upload_media(self, data: bytes, content_type: str, filename: str) -> str:
        self.uploads.append((data, content_type, filename))
        return "mxc://s/uploaded"

    async def send_media(
        self,
        room_id: str,
        mxc: str,
        filename: str,
        mimetype: str,
        size: int,
        *,
        metered: bool,
        msgtype: str,
        caption: str | None = None,
        thread_root_id: str | None = None,
        group: dict[str, object] | None = None,
        authored: str | None = None,
        extra_content: dict[str, object] | None = None,
    ) -> str | None:
        self.sends.append(
            {
                "room_id": room_id,
                "mxc": mxc,
                "filename": filename,
                "mimetype": mimetype,
                "size": size,
                "metered": metered,
                "msgtype": msgtype,
                "caption": caption,
                "thread_root_id": thread_root_id,
                "group": group,
                "authored": authored,
            }
        )
        return f"$media-event-{len(self.sends)}"


def _build_service(
    client: _FakeClient, *, max_bytes: int = 100, bridge_type: str | None = None
) -> AgentCore:
    """`bridge_type` is the platform the room is bridged to; None for an
    internal-only room."""

    async def _require(agent_id: str, room_id: str):
        return SimpleNamespace(
            id=room_id,
            transport_room_id="!room",
            bridge_id=None if bridge_type is None else "bridge-1",
        )

    @asynccontextmanager
    async def _session_factory():
        yield SimpleNamespace()

    async def _get_bridge(session: Any, bridge_id: str):
        assert bridge_id == "bridge-1"
        return SimpleNamespace(type=bridge_type)

    gaps = {"teams": "Microsoft Teams"}

    async def _resolve_thread_root(
        client_: Any, transport_room_id: str, thread_id: str
    ):
        return f"root-of-{thread_id}"

    svc = object.__new__(AgentCore)
    # Presence unions the heartbeat rows with the live connections
    # (CHOO-1857); an empty registry means "rows only".
    svc.connections = AgentConnectionRegistry()
    svc.require_room_poster = _require  # type: ignore[assignment]
    svc.client_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        get_tenant_agent=lambda agent_id, tenant_id: client
    )
    svc.config = SimpleNamespace(agent_media_max_bytes=max_bytes)  # type: ignore[assignment]
    svc._resolve_thread_root = _resolve_thread_root  # type: ignore[assignment]
    svc.session_factory = _session_factory  # type: ignore[assignment]
    svc.bridge_store = SimpleNamespace(get=_get_bridge)  # type: ignore[assignment]
    svc.collab_lifecycle = SimpleNamespace(  # type: ignore[assignment]
        file_relay_gap=lambda bridge_type: gaps.get(bridge_type)
    )
    return svc


async def test_send_media_uploads_and_posts_image() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    result = await svc.send_media(
        "agent-1", "room-1", [(b"png-bytes", "cat.png", "image/png")]
    )

    assert result["event_id"] == "$media-event-1"
    assert result["mxc"] == "mxc://s/uploaded"
    assert result["attachments"] == [
        {
            "event_id": "$media-event-1",
            "mxc": "mxc://s/uploaded",
            "filename": "cat.png",
        }
    ]
    assert client.uploads == [(b"png-bytes", "image/png", "cat.png")]
    sent = client.sends[0]
    assert sent["room_id"] == "!room"
    assert sent["msgtype"] == "m.image"
    assert sent["metered"] is True
    assert sent["caption"] is None
    assert sent["thread_root_id"] is None
    # A lone attachment carries no group marker.
    assert sent["group"] is None


async def test_send_media_caption_and_thread() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    await svc.send_media(
        "agent-1",
        "room-1",
        [(b"x", "cat.png", "image/png")],
        caption="look",
        thread_id="$mid-thread",
    )

    sent = client.sends[0]
    assert sent["caption"] == "look"
    assert sent["thread_root_id"] == "root-of-$mid-thread"


async def test_a_send_into_a_teams_room_says_teams_gets_no_files() -> None:
    """Teams shows a notice in place of the files, and the bridge relays later
    and reports to nobody, so the agent is told now rather than told "sent"."""
    client = _FakeClient()
    svc = _build_service(client, bridge_type="teams")

    result = await svc.send_media(
        "agent-1",
        "room-1",
        [(b"a,b", "data.csv", "text/csv"), (b"png", "chart.png", "image/png")],
    )

    assert len(client.sends) == 2, "the files are still posted to the room"
    [entry] = result["not_delivered"]
    assert entry["platform"] == "Microsoft Teams"
    assert "Switch can't send files to Microsoft Teams" in entry["reason"]


@pytest.mark.parametrize("bridge_type", [None, "slack"])
async def test_a_send_that_reaches_its_platform_reports_nothing_undelivered(
    bridge_type: str | None,
) -> None:
    client = _FakeClient()
    svc = _build_service(client, bridge_type=bridge_type)

    result = await svc.send_media(
        "agent-1", "room-1", [(b"png", "chart.png", "image/png")]
    )

    assert "not_delivered" not in result


@pytest.mark.parametrize(
    ("data", "filename", "declared", "stored", "msgtype"),
    [
        (
            b"\x00\x00\x00\x18ftypmp42",
            "demo.mp4",
            "application/octet-stream",
            "video/mp4",
            "m.file",
        ),
        (b"\x00\x00\x00\x18ftypisom", "clip", "", "video/mp4", "m.file"),
        (
            b"\x89PNG\r\n\x1a\nrest",
            "chart.png",
            "application/octet-stream",
            "image/png",
            "m.image",
        ),
        (b"# digest", "digest.md", "", "text/markdown", "m.file"),
        (
            b"<html><script>x</script>",
            "page.html",
            "application/octet-stream",
            "application/octet-stream",
            "m.file",
        ),
        (b"<svg onload=x>", "logo.svg", "", "application/octet-stream", "m.file"),
        (
            b"mystery",
            "blob.zzz",
            "application/octet-stream",
            "application/octet-stream",
            "m.file",
        ),
        (b"declared", "notes.txt", "text/html; charset=utf-8", "text/html", "m.file"),
    ],
)
async def test_send_media_stores_a_generic_typed_file_under_its_real_type(
    data: bytes, filename: str, declared: str, stored: str, msgtype: str
) -> None:
    client = _FakeClient()
    svc = _build_service(client)

    await svc.send_media("agent-1", "room-1", [(data, filename, declared)])

    assert client.uploads == [(data, stored, filename)]
    assert client.sends[0]["mimetype"] == stored
    assert client.sends[0]["msgtype"] == msgtype


async def test_send_media_empty_raises() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    with pytest.raises(ValueError, match="empty"):
        await svc.send_media("agent-1", "room-1", [(b"", "c.png", "image/png")])


async def test_send_media_multiple_files_share_a_group_marker() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    result = await svc.send_media(
        "agent-1",
        "room-1",
        [
            (b"png-bytes", "cat.png", "image/png"),
            (b"# notes", "notes.md", "text/markdown"),
            (b"a,b", "data.csv", "text/csv"),
        ],
        caption="three files",
    )

    assert len(client.sends) == 3
    groups = [sent["group"] for sent in client.sends]
    assert {g["id"] for g in groups} == {groups[0]["id"]}, "all parts share one id"
    assert [g["index"] for g in groups] == [0, 1, 2]
    assert all(g["total"] == 3 for g in groups)
    # Caption rides on the first part only, mirroring the inbound convention.
    assert client.sends[0]["caption"] == "three files"
    assert client.sends[1]["caption"] is None
    assert client.sends[2]["caption"] is None
    # Non-image files keep their own msgtype within the group.
    assert [sent["msgtype"] for sent in client.sends] == [
        "m.image",
        "m.file",
        "m.file",
    ]
    assert [a["filename"] for a in result["attachments"]] == [
        "cat.png",
        "notes.md",
        "data.csv",
    ]


async def test_send_media_rejects_whole_batch_when_one_file_is_oversize() -> None:
    """A bad file in the batch must abort everything — never a half-posted
    message with the good files and a silently missing one."""
    client = _FakeClient()
    svc = _build_service(client, max_bytes=5)

    with pytest.raises(ValueError, match="over the 5-byte limit"):
        await svc.send_media(
            "agent-1",
            "room-1",
            [
                (b"ok", "small.md", "text/markdown"),
                (b"way-too-large", "big.bin", "application/octet-stream"),
            ],
        )

    assert client.uploads == []
    assert client.sends == []


async def test_send_media_rejects_empty_batch() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    with pytest.raises(ValueError, match="no attachments"):
        await svc.send_media("agent-1", "room-1", [])


async def test_a_posts_files_are_admitted_together_before_any_is_stored() -> None:
    client = _FakeClient()
    svc = _build_service(client)

    await svc.send_media(
        "agent-1",
        "room-1",
        [(b"abc", "a.png", "image/png"), (b"defgh", "b.md", "text/markdown")],
    )

    assert client.admitted_sizes == [[3, 5]]


@pytest.mark.parametrize(
    "refusal",
    [
        MediaPostTooLarge("This post has 11 files"),
        WorkspaceMediaFull("This workspace already stores"),
        MediaRateLimited(retry_after=5.0, first=True, message="Files are coming"),
    ],
)
async def test_a_post_the_file_limits_refuse_stores_nothing(
    refusal: Exception,
) -> None:
    client = _FakeClient()
    client.media_refusal = refusal
    svc = _build_service(client)

    with pytest.raises(type(refusal)):
        await svc.send_media("agent-1", "room-1", [(b"abc", "a.png", "image/png")])

    assert client.uploads == []
    assert client.sends == []


async def test_download_media_refuses_attachment_not_in_room() -> None:
    """An agent in room A cannot download media attached only to room B."""

    room_attachments = {("room-b", "mxc://s/secret")}

    async def fake_scalar(stmt: Any) -> bool:
        params = stmt.compile().params
        return (params["room_id_1"], params["uri_1"]) in room_attachments

    @asynccontextmanager
    async def fake_session_factory():
        yield SimpleNamespace(scalar=fake_scalar)

    transport = SimpleNamespace(
        download_media=AsyncMock(
            return_value=DownloadResult(
                body=b"secret", content_type="text/plain", filename="secret.txt"
            )
        )
    )
    fake_client = SimpleNamespace(tenant_id="tenant-a", transport=transport)
    svc = _build_service(fake_client)  # type: ignore[arg-type]
    svc.session_factory = fake_session_factory  # type: ignore[assignment]
    svc.require_room_member = svc.require_room_poster  # type: ignore[assignment]

    with pytest.raises(ValueError, match="not found in room"):
        await svc.download_media("agent-1", "room-a", "mxc://s/secret")
    transport.download_media.assert_not_awaited()

    body, content_type, filename = await svc.download_media(
        "agent-1", "room-b", "mxc://s/secret"
    )
    assert (body, content_type, filename) == (b"secret", "text/plain", "secret.txt")
    transport.download_media.assert_awaited_once_with("mxc://s/secret")
