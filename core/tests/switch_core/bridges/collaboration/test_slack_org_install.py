"""A Slack app installed across an Enterprise org.

One org-wide token reaches every workspace an Org Admin added the app to, and
Slack asks it to name a workspace on the calls that act in one: making a
channel, listing people, keeping user groups. An app installed in one
workspace names none and behaves as before.
"""

from __future__ import annotations

from typing import Any

import pytest
from slack_sdk.errors import SlackApiError

from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
)
from switch_core.bridges.collaboration.slack import adapter as slack_adapter
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
    _Requester,
)
from switch_core.bridges.collaboration.slack.agent_groups import (
    SlackAgentGroupDirectory,
)
from switch_core.outbound import OutboundPolicy

from .agent_senders import every_sender_an_agent


class _Response(dict):
    """A slack_sdk response: dict-like, with the HTTP headers beside it."""

    headers: dict[str, str] = {}


class _Slack:
    """The Web API calls an org-wide install makes, recording the workspace
    each one named (None where it named none)."""

    def __init__(
        self,
        *,
        auth: dict[str, Any],
        teams: list[list[str]] | None = None,
        members: dict[str | None, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.auth = auth
        # Pages of `auth.teams.list`, one list of ids each.
        self.team_pages = teams if teams is not None else [[]]
        self.teams_error: str | None = None
        self.teams_calls = 0
        self.members = members or {}
        self.listed: list[str | None] = []
        self.created: list[dict[str, Any]] = []
        self.group_teams: list[str | None] = []
        self.users: dict[str, dict[str, Any]] = {}

    async def auth_test(self) -> _Response:
        return _Response({"ok": True, **self.auth})

    async def auth_teams_list(self, *, limit: int, cursor: str | None) -> _Response:
        self.teams_calls += 1
        if self.teams_error:
            raise SlackApiError("refused", _Response({"error": self.teams_error}))
        page = int(cursor or 0)
        following = page + 1 if page + 1 < len(self.team_pages) else None
        return _Response(
            {
                "teams": [{"id": team} for team in self.team_pages[page]],
                "response_metadata": {"next_cursor": str(following or "")},
            }
        )

    async def conversations_create(
        self, *, name: str, is_private: bool, team_id: str | None
    ) -> _Response:
        self.created.append({"name": name, "team_id": team_id})
        return _Response({"channel": {"id": "C1", "name": name}})

    async def users_list(
        self, *, limit: int, cursor: str | None, team_id: str | None
    ) -> _Response:
        self.listed.append(team_id)
        return _Response(
            {"members": self.members.get(team_id, []), "response_metadata": {}}
        )

    async def users_info(self, *, user: str) -> _Response:
        return _Response({"user": self.users[user]})

    async def usergroups_list(
        self, *, include_disabled: bool, team_id: str | None
    ) -> _Response:
        self.group_teams.append(team_id)
        return _Response({"usergroups": []})


ORG_AUTH = {
    "user_id": "UBOT",
    "bot_id": "BBOT",
    "team_id": "E1",
    "enterprise_id": "E1",
    "is_enterprise_install": True,
}
WORKSPACE_AUTH = {
    "user_id": "UBOT",
    "bot_id": "BBOT",
    "team_id": "T1",
    "enterprise_id": "E1",
    "is_enterprise_install": False,
}


def _config(**fields: Any) -> SlackConnectionConfig:
    return SlackConnectionConfig(
        bot_token="xoxb-test",
        app_token="xapp-test",
        **{"workspace_id": "E1", **fields},
    )


async def _started(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch, **config: Any
) -> SlackAdapter:
    """An adapter through `start`, with no Socket Mode connection."""
    monkeypatch.setattr(slack_adapter, "AsyncWebClient", lambda token: slack)
    adapter = SlackAdapter(config=_config(**config))
    every_sender_an_agent(adapter)
    adapter.set_tenant_id("tenant-1")
    adapter.agent_group_directory = SlackAgentGroupDirectory()  # type: ignore[misc]
    adapter.set_listening(False)

    async def ignore(_event: object) -> None:
        return None

    await adapter.start(ignore, ignore, ignore, ignore, ignore)
    return adapter


def _member(user_id: str, name: str) -> dict[str, Any]:
    return {"id": user_id, "name": name, "profile": {"real_name": name}}


class TestCheckingHomeWorkspace:
    async def _verify(
        self, slack: _Slack, monkeypatch: pytest.MonkeyPatch, **config: Any
    ) -> None:
        monkeypatch.setattr(slack_adapter, "AsyncWebClient", lambda token: slack)
        await SlackAdapter.verify_credentials(
            _config(**config).model_dump(), outbound_policy=OutboundPolicy.parse("")
        )

    async def test_an_org_install_takes_a_workspace_it_was_added_to(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"], ["T2"]])

        await self._verify(slack, monkeypatch, home_workspace_id="T2")

    async def test_an_org_install_refuses_one_it_was_not_added_to(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])

        with pytest.raises(BridgeCredentialError, match=r"T9 is not one.*T1, T2"):
            await self._verify(slack, monkeypatch, home_workspace_id="T9")

    async def test_slack_not_answering_is_a_refusal_to_try_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH)
        slack.teams_error = "ratelimited"

        with pytest.raises(BridgeCredentialError, match="ratelimited. Try again"):
            await self._verify(slack, monkeypatch, home_workspace_id="T1")

    async def test_an_app_in_one_workspace_takes_only_that_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=WORKSPACE_AUTH)

        await self._verify(
            slack, monkeypatch, workspace_id="T1", home_workspace_id="T1"
        )
        with pytest.raises(BridgeCredentialError, match="leave Home workspace empty"):
            await self._verify(
                slack, monkeypatch, workspace_id="T1", home_workspace_id="T2"
            )
        assert slack.teams_calls == 0

    async def test_left_empty_nothing_more_is_asked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH)

        await self._verify(slack, monkeypatch)

        assert slack.teams_calls == 0


class TestWhereChannelIdsComeFrom:
    async def test_an_org_install_names_the_org_and_every_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(
            _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]]), monkeypatch
        )

        assert adapter.channel_scope() == {"E1", "T1", "T2"}

    async def test_an_app_in_one_workspace_of_an_org_names_both(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(_Slack(auth=WORKSPACE_AUTH), monkeypatch)

        assert adapter.channel_scope() == {"T1", "E1"}

    def test_a_connection_not_running_here_names_its_saved_workspace(self) -> None:
        assert SlackAdapter.configured_channel_scope({"workspace_id": "T1"}) == {"T1"}
        assert SlackAdapter.configured_channel_scope({}) == frozenset()


class TestMakingAChannel:
    async def test_an_org_install_makes_it_in_home_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])
        adapter = await _started(slack, monkeypatch, home_workspace_id="T2")

        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )

        assert slack.created == [{"name": "ops", "team_id": "T2"}]

    async def test_an_org_install_in_one_workspace_needs_no_home(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        adapter = await _started(slack, monkeypatch)

        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )

        assert slack.created == [{"name": "ops", "team_id": "T1"}]

    async def test_with_several_workspaces_and_no_home_it_says_to_set_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])
        adapter = await _started(slack, monkeypatch)

        with pytest.raises(BridgeOperationError, match="Set Home workspace.*T1, T2"):
            await adapter._create_conversation(
                "ops", is_private=False, named_by_caller=True
            )
        assert slack.created == []

    async def test_added_to_no_workspace_yet_it_says_so(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(_Slack(auth=ORG_AUTH, teams=[[]]), monkeypatch)

        with pytest.raises(BridgeOperationError, match="not added to any"):
            await adapter._create_conversation(
                "ops", is_private=False, named_by_caller=True
            )

    async def test_a_home_the_app_left_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(
            _Slack(auth=ORG_AUTH, teams=[["T1"]]),
            monkeypatch,
            home_workspace_id="T2",
        )

        with pytest.raises(BridgeOperationError, match="T2 is not one"):
            await adapter._create_conversation(
                "ops", is_private=False, named_by_caller=True
            )

    async def test_an_app_in_one_workspace_names_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=WORKSPACE_AUTH)
        adapter = await _started(slack, monkeypatch, workspace_id="T1")

        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )

        assert slack.created == [{"name": "ops", "team_id": None}]
        assert slack.teams_calls == 0


class TestTheWorkspaceListWhenSlackDoesNotAnswer:
    async def test_at_start_the_bridge_still_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        slack.teams_error = "fatal_error"

        adapter = await _started(slack, monkeypatch, home_workspace_id="T1")

        # Home workspace is used as it was saved until Slack answers.
        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )
        assert slack.created == [{"name": "ops", "team_id": "T1"}]

    async def test_with_no_home_it_waits_for_slack(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        slack.teams_error = "fatal_error"
        adapter = await _started(slack, monkeypatch)

        with pytest.raises(BridgeOperationError, match="did not say which"):
            await adapter._create_conversation(
                "ops", is_private=False, named_by_caller=True
            )

        slack.teams_error = None
        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )
        assert slack.created == [{"name": "ops", "team_id": "T1"}]

    async def test_a_failed_refresh_keeps_the_last_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        adapter = await _started(slack, monkeypatch)
        adapter._org_teams_read_at = -1e9
        slack.teams_error = "fatal_error"

        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )

        assert slack.created == [{"name": "ops", "team_id": "T1"}]

    async def test_it_is_asked_again_once_old(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        adapter = await _started(slack, monkeypatch)
        await adapter._create_conversation(
            "ops", is_private=False, named_by_caller=True
        )
        assert slack.teams_calls == 1

        slack.team_pages = [["T1", "T2"]]
        adapter._org_teams_read_at = -1e9

        assert adapter.channel_scope() == {"E1", "T1"}
        with pytest.raises(BridgeOperationError, match="Set Home workspace"):
            await adapter._create_conversation(
                "ops", is_private=False, named_by_caller=True
            )
        assert adapter.channel_scope() == {"E1", "T1", "T2"}


class TestListingPeople:
    async def test_an_org_install_lists_every_workspace_once_each(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(
            auth=ORG_AUTH,
            teams=[["T1", "T2"]],
            members={
                "T1": [_member("U1", "ada"), _member("U2", "grace")],
                "T2": [_member("U2", "grace"), _member("U3", "linus")],
            },
        )
        adapter = await _started(slack, monkeypatch)

        found = await adapter.search_directory_users("a")

        assert slack.listed == ["T1", "T2"]
        assert [user.external_user_id for user in found] == ["U1", "U2"]

    async def test_with_no_workspace_list_the_search_fails_loudly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH)
        slack.teams_error = "fatal_error"
        adapter = await _started(slack, monkeypatch)

        with pytest.raises(RuntimeError, match="cannot be listed yet"):
            await adapter.search_directory_users("ada")

    async def test_an_app_in_one_workspace_lists_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=WORKSPACE_AUTH, members={None: [_member("U1", "ada")]})
        adapter = await _started(slack, monkeypatch, workspace_id="T1")

        found = await adapter.search_directory_users("ada")

        assert slack.listed == [None]
        assert [user.external_user_id for user in found] == ["U1"]


class TestAgentUserGroups:
    async def test_an_org_install_keeps_them_in_home_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])
        adapter = await _started(slack, monkeypatch, home_workspace_id="T2")

        await adapter._load_agent_usergroups()

        assert slack.group_teams == ["T2"]
        assert adapter._group_workspace() == "T2"

    async def test_with_no_home_they_are_turned_off_saying_why(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])
        adapter = await _started(slack, monkeypatch)

        await adapter._load_agent_usergroups()

        assert slack.group_teams == []
        assert adapter._agent_usergroups_off_reason == "no_home_workspace"

    async def test_slack_not_answering_leaves_them_on_to_try_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=ORG_AUTH, teams=[["T1"]])
        slack.teams_error = "fatal_error"
        adapter = await _started(slack, monkeypatch)

        with pytest.raises(BridgeOperationError, match="did not say which"):
            await adapter._load_agent_usergroups()
        assert adapter._agent_usergroups_off_reason is None
        assert adapter._agent_groups_loaded is False

        slack.teams_error = None
        await adapter._ensure_agent_groups_loaded()

        assert slack.group_teams == ["T1"]
        assert adapter._agent_usergroups_off_reason is None

    async def test_an_app_in_one_workspace_names_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slack = _Slack(auth=WORKSPACE_AUTH)
        adapter = await _started(slack, monkeypatch, workspace_id="T1")

        await adapter._load_agent_usergroups()

        assert slack.group_teams == [None]
        assert adapter._group_workspace() == "T1"


class TestStreamsAndLinks:
    async def test_an_org_install_streams_to_the_workspace_they_wrote_from(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(
            _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]]), monkeypatch
        )
        adapter._note_requester("C1", "1.0", None, "U1", None, "T2")

        requester = adapter._thread_requester[("C1", "1.0")]

        assert requester == _Requester(user_id="U1", team_id="T2")
        assert adapter._stream_team(requester) == "T2"

    async def test_a_message_read_back_without_its_workspace_uses_the_senders(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A message read back after a reconnect carries no `user_team`."""
        slack = _Slack(auth=ORG_AUTH, teams=[["T1", "T2"]])
        adapter = await _started(slack, monkeypatch)
        slack.users = {"U1": {"id": "U1", "name": "ada", "team_id": "T2"}}

        assert adapter._event_team({"user_team": "T1"}, "U1") == "T1"
        assert adapter._event_team({"team": "T1"}, "U1") == "T1"
        assert adapter._event_team({}, "U1") == ""
        await adapter._resolve_user_name("U1")
        assert adapter._event_team({}, "U1") == "T2"
        assert adapter._event_team({}, None) == ""

    async def test_an_app_in_one_workspace_streams_to_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = await _started(
            _Slack(auth=WORKSPACE_AUTH), monkeypatch, workspace_id="T1"
        )

        assert adapter._stream_team(_Requester(user_id="U1", team_id="T9")) == "T1"

    async def test_an_org_install_leaves_the_workspace_out_of_a_dm_link(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        org = await _started(_Slack(auth=ORG_AUTH, teams=[["T1"]]), monkeypatch)
        one = await _started(
            _Slack(auth=WORKSPACE_AUTH), monkeypatch, workspace_id="T1"
        )

        assert org.direct_prompt_link("D1:1.0") == (
            "https://slack.com/app_redirect?channel=D1"
        )
        assert one.direct_prompt_link("D1:1.0") == (
            "https://slack.com/app_redirect?channel=D1&team=T1"
        )
