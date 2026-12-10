"""The person's one-to-one chat with the Switch app, opened by the bot: how a
direct room on Teams gets its conversation (`create_dm_channel`), and the link
that opens it."""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    ChannelCreationUnsupported,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorGone,
    BotConnectorRefused,
    BotConnectorThrottled,
    BotConnectorUnavailable,
)
from switch_core.bridges.collaboration.teams.graph import GraphError
from tests.switch_core.bridges.collaboration.test_teams_shared_mode import (
    _shared_adapter,
)

PERSON = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
SERVICE_URL = "https://smba.trafficmanager.net/amer/"


class _Graph:
    def __init__(self, joined: list[str], *, unreadable: dict[str, int]) -> None:
        self.joined = joined
        self.unreadable = unreadable
        self.calls: list[tuple[str, str]] = []

    async def list_joined_teams(self, *, user_id: str) -> list[dict[str, Any]]:
        self.calls.append(("joined", user_id))
        return [{"id": team_id, "displayName": team_id} for team_id in self.joined]

    async def get_team_thread_id(self, *, team_id: str) -> str:
        self.calls.append(("team", team_id))
        if team_id in self.unreadable:
            raise GraphError("no", status=self.unreadable[team_id])
        return f"19:{team_id}@thread.tacv2"


class _Connector:
    """The Bot Connector: the teams the bot is in, by thread id, and whom it
    finds in each; and what opening a chat answers."""

    def __init__(
        self,
        rosters: dict[str, dict[str, str]],
        *,
        lookup_error: Exception | None,
        open_error: Exception | None,
    ) -> None:
        self.rosters = rosters
        self.lookup_error = lookup_error
        self.open_error = open_error
        self.lookups: list[dict[str, str]] = []
        self.opened: list[dict[str, str]] = []

    async def get_conversation_member(
        self, *, service_url: str, conversation_id: str, member_id: str
    ) -> dict[str, Any]:
        self.lookups.append(
            {
                "service_url": service_url,
                "conversation_id": conversation_id,
                "member_id": member_id,
            }
        )
        if self.lookup_error is not None:
            raise self.lookup_error
        roster = self.rosters.get(conversation_id)
        if roster is None:
            raise BotConnectorRefused(
                "403 BotNotInConversationRoster", status=403, retry_after=None
            )
        if member_id not in roster:
            raise BotConnectorGone(
                "404 MemberNotFoundInConversation", status=404, retry_after=None
            )
        return {"id": roster[member_id], "aadObjectId": member_id}

    async def create_personal_conversation(
        self, *, service_url: str, bot_id: str, member_id: str, tenant_id: str
    ) -> str:
        self.opened.append(
            {
                "service_url": service_url,
                "bot_id": bot_id,
                "member_id": member_id,
                "tenant_id": tenant_id,
            }
        )
        if self.open_error is not None:
            raise self.open_error
        return f"a:chat-with-{member_id}"


def _adapter(
    *,
    joined: list[str],
    rosters: dict[str, dict[str, str]],
    unreadable: dict[str, int] | None = None,
    lookup_error: Exception | None = None,
    open_error: Exception | None = None,
    service_url: str | None = SERVICE_URL,
) -> tuple[TeamsAdapter, _Graph, _Connector]:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-9",
            team_id="team-default",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
            service_url=service_url,
        )
    )
    graph = _Graph(joined, unreadable=unreadable or {})
    connector = _Connector(rosters, lookup_error=lookup_error, open_error=open_error)
    adapter._graph = graph  # type: ignore[assignment]
    adapter._connector = connector  # type: ignore[assignment]
    return adapter, graph, connector


async def _open(adapter: TeamsAdapter, account: str = PERSON) -> str:
    return await adapter.create_dm_channel(
        agent_name="switch-buddy", user_name="alice", user_external_id=account
    )


async def test_the_chat_is_opened_with_the_id_the_default_teams_roster_gives() -> None:
    adapter, graph, connector = _adapter(
        joined=["team-other", "team-default"],
        rosters={
            "19:team-other@thread.tacv2": {PERSON: "29:from-other"},
            "19:team-default@thread.tacv2": {PERSON: "29:from-default"},
        },
    )

    chat = await _open(adapter)

    assert chat == "a:chat-with-29:from-default"
    # The default team is asked first, and the first answer is enough.
    assert graph.calls == [("joined", PERSON), ("team", "team-default")]
    assert connector.lookups == [
        {
            "service_url": SERVICE_URL,
            "conversation_id": "19:team-default@thread.tacv2",
            "member_id": PERSON,
        }
    ]
    assert connector.opened == [
        {
            "service_url": SERVICE_URL,
            "bot_id": "28:app-123",
            "member_id": "29:from-default",
            "tenant_id": "tenant-9",
        }
    ]


async def test_the_new_chat_is_recorded_as_a_chat_so_posts_go_in_flat() -> None:
    adapter, _, _ = _adapter(
        joined=["team-default"],
        rosters={"19:team-default@thread.tacv2": {PERSON: "29:me"}},
    )

    chat = await _open(adapter)

    assert adapter._channel_type[chat] == "direct"
    assert adapter._service_url[chat] == SERVICE_URL
    assert adapter._reply_address(chat, None) == (SERVICE_URL, chat)


async def test_another_team_is_tried_when_the_app_or_the_person_is_not_in_one() -> None:
    adapter, _, connector = _adapter(
        joined=["team-default", "team-gone", "team-mine"],
        rosters={
            # Switch is in the default team, but the person is not found there.
            "19:team-default@thread.tacv2": {},
            "19:team-mine@thread.tacv2": {PERSON: "29:mine"},
        },
        unreadable={"team-gone": 404},
    )

    chat = await _open(adapter)

    assert chat == "a:chat-with-29:mine"
    assert [lookup["conversation_id"] for lookup in connector.lookups] == [
        "19:team-default@thread.tacv2",
        "19:team-mine@thread.tacv2",
    ]


async def test_an_account_recorded_from_a_message_is_reached_by_its_own_id() -> None:
    adapter, graph, connector = _adapter(joined=[], rosters={})

    chat = await _open(adapter, "29:recorded")

    assert chat == "a:chat-with-29:recorded"
    assert graph.calls == []
    assert connector.lookups == []


async def test_an_account_that_is_neither_is_refused_before_teams_is_asked() -> None:
    adapter, graph, connector = _adapter(joined=[], rosters={})

    with pytest.raises(ChannelCreationUnsupported, match="work account"):
        await _open(adapter, "alice@example.com")

    assert graph.calls == []
    assert connector.opened == []


async def test_someone_who_installed_the_app_is_reached_by_their_directory_id() -> None:
    adapter, _, connector = _adapter(joined=["team-default"], rosters={})

    chat = await _open(adapter)

    assert chat == f"a:chat-with-{PERSON}"
    assert connector.opened[0]["member_id"] == PERSON


async def test_no_team_of_theirs_with_the_app_says_how_to_fix_it() -> None:
    adapter, _, _ = _adapter(
        joined=["team-default"],
        rosters={},
        open_error=BotConnectorRefused(
            "403 ForbiddenOperationException", status=403, retry_after=None
        ),
    )

    with pytest.raises(BridgeOperationError) as raised:
        await _open(adapter)

    assert "team you are a member of" in str(raised.value)
    assert "Add the Switch app to a team you're in" in str(raised.value)


async def test_on_the_distributed_app_the_fix_is_manage_microsoft_teams() -> None:
    adapter = _shared_adapter(team_id="team-default", service_url=SERVICE_URL)
    graph = _Graph(["team-default"], unreadable={})
    connector = _Connector(
        {},
        lookup_error=None,
        open_error=BotConnectorRefused(
            "403 ForbiddenOperationException", status=403, retry_after=None
        ),
    )
    adapter._graph = graph  # type: ignore[assignment]
    adapter._connector = connector  # type: ignore[assignment]
    adapter._team_has_switch["team-default"] = (False, 0.0)

    with pytest.raises(BridgeOperationError, match="Manage Microsoft Teams…"):
        await _open(adapter)

    # Known to be without Switch, so its roster is not asked.
    assert ("team", "team-default") not in graph.calls
    assert connector.lookups == []
    assert connector.opened[0]["bot_id"] == "28:switch-app"


async def test_a_refusal_with_a_roster_id_passes_on_what_teams_said() -> None:
    adapter, _, _ = _adapter(
        joined=["team-default"],
        rosters={"19:team-default@thread.tacv2": {PERSON: "29:me"}},
        open_error=BotConnectorRefused(
            "403 MessageWritesBlocked", status=403, retry_after=None
        ),
    )

    with pytest.raises(
        BridgeOperationError, match="would not open a chat.*MessageWritesBlocked"
    ):
        await _open(adapter)


async def test_teams_not_answering_a_lookup_fails_rather_than_skipping_the_team() -> (
    None
):
    adapter, _, connector = _adapter(
        joined=["team-default"],
        rosters={},
        lookup_error=BotConnectorUnavailable(
            "timed out", status=None, retry_after=None
        ),
    )

    with pytest.raises(BridgeOperationError, match="did not say who you are"):
        await _open(adapter)

    assert connector.opened == []


async def test_throttling_is_said_rather_than_read_as_not_in_the_team() -> None:
    adapter, _, connector = _adapter(
        joined=["team-default"],
        rosters={},
        lookup_error=BotConnectorThrottled("slow down", status=429, retry_after=5.0),
    )

    with pytest.raises(BridgeOperationError, match="limiting"):
        await _open(adapter)

    assert connector.opened == []


async def test_a_team_graph_will_not_read_for_another_reason_fails() -> None:
    adapter, _, _ = _adapter(
        joined=["team-default"], rosters={}, unreadable={"team-default": 500}
    )

    with pytest.raises(GraphError):
        await _open(adapter)


async def test_with_no_endpoint_learned_a_bring_your_own_app_says_so() -> None:
    adapter, graph, _ = _adapter(joined=[], rosters={}, service_url=None)

    with pytest.raises(
        BridgeOperationError, match="has not heard from Microsoft Teams"
    ):
        await _open(adapter)

    assert graph.calls == []


async def test_the_link_to_the_chat_opens_the_chat_with_the_app() -> None:
    adapter, _, _ = _adapter(joined=[], rosters={})

    link = await adapter.channel_deeplink("a:chat-with-29:me")

    assert link == (
        "https://teams.microsoft.com/l/chat/0/0?users=28:app-123&tenantId=tenant-9"
    )
    assert await adapter.channel_web_url("a:chat-with-29:me") == link
