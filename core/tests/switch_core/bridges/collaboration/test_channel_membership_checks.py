"""Slack and Teams say whether a person is in a channel, so someone who is not
a workspace admin can bind a room to a private channel they are in. A lookup
that fails raises, so the bind is refused rather than allowed on a guess."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from slack_sdk.errors import SlackApiError

from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.bridges.collaboration.teams.graph import GraphClient
from tests.switch_core.bridges.collaboration.test_slack_adapter import (
    _adapter as _slack_adapter,
)
from tests.switch_core.bridges.collaboration.test_teams_adapter import (
    _adapter as _teams_adapter,
)

# ── Slack ────────────────────────────────────────────────────────────────────


class _SlackClient:
    """`conversations.members`, served in the pages given."""

    def __init__(self, pages: list[list[str]], *, error: str = "") -> None:
        self._pages = pages
        self._error = error
        self.cursors: list[str | None] = []

    async def conversations_members(
        self, *, channel: str, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        self.cursors.append(cursor)
        if self._error:
            raise SlackApiError("refused", {"ok": False, "error": self._error})
        index = int(cursor or 0)
        following = str(index + 1) if index + 1 < len(self._pages) else ""
        return {
            "members": self._pages[index],
            "response_metadata": {"next_cursor": following},
        }


def _slack(client: _SlackClient) -> Any:
    adapter = _slack_adapter()
    adapter._web_client = client  # type: ignore[assignment]
    return adapter


async def test_slack_finds_a_member_on_a_later_page_and_stops_there() -> None:
    client = _SlackClient([["U1", "U2"], ["U3"], ["U4"]])

    assert await _slack(client).is_channel_member("G1", "U3") is True
    assert client.cursors == [None, "1"]


async def test_slack_someone_on_no_page_is_not_a_member() -> None:
    client = _SlackClient([["U1"], ["U2"]])

    assert await _slack(client).is_channel_member("G1", "U9") is False
    assert client.cursors == [None, "1"]


@pytest.mark.parametrize(
    "reason", ["missing_scope", "ratelimited", "channel_not_found"]
)
async def test_slack_a_refused_lookup_raises_with_its_reason(reason: str) -> None:
    adapter = _slack(_SlackClient([], error=reason))

    with pytest.raises(BridgeOperationError, match=reason):
        await adapter.is_channel_member("G1", "U1")


def test_slack_says_it_can_check_membership() -> None:
    assert _slack_adapter().checks_channel_membership is True


# ── Teams ────────────────────────────────────────────────────────────────────

CHANNEL = "19:private1@thread.tacv2"
ADA = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


class _Tokens:
    async def graph_token(self) -> str:
        return "token"

    def invalidate(self, scope: str, *, min_age_seconds: float) -> bool:
        return False


def _teams(http: httpx.AsyncClient) -> TeamsAdapter:
    adapter = _teams_adapter()
    adapter._graph = GraphClient(tokens=_Tokens(), http=http)  # type: ignore[arg-type]
    return adapter


def _members_pages(seen: list[httpx.Request]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"value": [{"id": "m2", "userId": ADA}]})
        return httpx.Response(
            200,
            json={
                "value": [{"id": "m1", "userId": "someone-else"}],
                "@odata.nextLink": (
                    f"https://graph.microsoft.com/v1.0/teams/team-1/channels/"
                    f"{CHANNEL}/members?page=2"
                ),
            },
        )

    return handler


async def test_teams_finds_a_member_across_graphs_pages() -> None:
    seen: list[httpx.Request] = []
    handler = _members_pages(seen)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = _teams(http)
        assert await adapter.is_channel_member(CHANNEL, ADA) is True

    assert len(seen) == 2
    assert seen[0].url.path.startswith("/v1.0/teams/team-1/channels/")
    assert seen[0].url.path.endswith("/members")


async def test_teams_someone_not_listed_is_not_a_member() -> None:
    seen: list[httpx.Request] = []
    handler = _members_pages(seen)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = _teams(http)
        assert await adapter.is_channel_member(CHANNEL, "29:channel-account") is False


async def test_teams_a_refused_lookup_raises_with_graphs_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "error": {
                    "code": "Forbidden",
                    "message": "Missing role permissions on the request.",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = _teams(http)
        with pytest.raises(BridgeOperationError, match="Missing role permissions"):
            await adapter.is_channel_member(CHANNEL, ADA)


async def test_teams_a_chats_members_are_not_read() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Graph was asked")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = _teams(http)
        with pytest.raises(BridgeOperationError, match="Teams chat"):
            await adapter.is_channel_member("19:group@thread.v2", ADA)


def test_teams_says_it_can_check_membership() -> None:
    assert TeamsAdapter.checks_channel_membership is True
