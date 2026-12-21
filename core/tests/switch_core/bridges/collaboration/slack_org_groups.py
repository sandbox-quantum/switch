"""User groups across the workspaces of a Slack Enterprise org, for the tests
of what a Slack bridge does to groups other connections made.

`OrgGroups` keeps each workspace's groups apart, as Slack does, and records
each change with the workspace it named. `org_adapter` is a Slack adapter
installed across the org (or in one workspace) with the hooks the lifecycle
would give it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection
from typing import Any

from slack_sdk.errors import SlackApiError

from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.slack.agent_groups import (
    SlackAgentGroupDirectory,
)


class Response(dict):
    """A slack_sdk response, which is dict-like."""


class OrgGroups:
    """The user groups of each workspace, by workspace id (None for the one
    workspace of a token installed in one)."""

    def __init__(self, groups: dict[str | None, list[dict[str, Any]]]) -> None:
        self.groups = {
            team: [dict(group) for group in held] for team, held in groups.items()
        }
        self.disabled: list[tuple[str | None, str]] = []
        # Every disable asked for, whatever Slack answered.
        self.disable_calls: list[tuple[str | None, str]] = []
        self.listed: list[str | None] = []
        # Slack's error for every call in a workspace, by workspace.
        self.refuse: dict[str | None, str] = {}
        # Slack's error for disabling one group, by group id, used up once.
        self.disable_errors: dict[str, str] = {}
        # Slack's error for every disable in a workspace, by workspace.
        self.refuse_disable: dict[str | None, str] = {}
        # Something other than Slack's answer going wrong while disabling one
        # group, by group id, used up once.
        self.disable_raises: dict[str, Exception] = {}
        # Slack's error for every change to one group, by group id.
        self.update_errors: dict[str, str] = {}
        # Slack's error for creating a group, by handle.
        self.create_errors: dict[str, str] = {}
        self._next = 0

    def enabled(self, team: str | None) -> list[dict[str, Any]]:
        return [g for g in self.groups.get(team, []) if not g.get("date_delete")]

    def _held(self, team: str | None, group_id: str) -> dict[str, Any]:
        for group in self.groups.get(team, []):
            if group["id"] == group_id:
                return group
        raise SlackApiError("no such group", Response({"error": "no_such_subteam"}))

    def _check(self, team: str | None) -> None:
        if team in self.refuse:
            raise SlackApiError("refused", Response({"error": self.refuse[team]}))

    async def usergroups_list(
        self, *, team_id: str | None = None, include_disabled: bool = False
    ) -> Response:
        self.listed.append(team_id)
        self._check(team_id)
        held = self.groups.get(team_id, [])
        if not include_disabled:
            held = [g for g in held if not g.get("date_delete")]
        return Response({"usergroups": [dict(g) for g in held]})

    async def usergroups_disable(
        self, *, usergroup: str, team_id: str | None = None
    ) -> Response:
        self.disable_calls.append((team_id, usergroup))
        raised = self.disable_raises.pop(usergroup, None)
        if raised is not None:
            raise raised
        self._check(team_id)
        error = self.refuse_disable.get(team_id) or self.disable_errors.pop(
            usergroup, None
        )
        if error:
            raise SlackApiError("refused", Response({"error": error}))
        group = self._held(team_id, usergroup)
        if group.get("date_delete"):
            raise SlackApiError("already", Response({"error": "already_disabled"}))
        group["date_delete"] = 1700000000
        self.disabled.append((team_id, usergroup))
        return Response({"ok": True})

    async def usergroups_enable(
        self, *, usergroup: str, team_id: str | None = None
    ) -> Response:
        self._held(team_id, usergroup).pop("date_delete", None)
        return Response({"ok": True})

    async def usergroups_create(self, **fields: Any) -> Response:
        team = fields.pop("team_id", None)
        self._check(team)
        if fields["handle"] in self.create_errors:
            raise SlackApiError(
                "refused", Response({"error": self.create_errors[fields["handle"]]})
            )
        self._next += 1
        group = {
            "id": f"SNEW{self._next:03d}",
            "name": fields["name"],
            "handle": fields["handle"],
            "description": fields["description"],
        }
        self.groups.setdefault(team, []).append(group)
        return Response({"usergroup": dict(group)})

    async def usergroups_update(self, *, usergroup: str, **fields: Any) -> Response:
        team = fields.pop("team_id", None)
        self._check(team)
        if usergroup in self.update_errors:
            raise SlackApiError(
                "refused", Response({"error": self.update_errors[usergroup]})
            )
        self._held(team, usergroup).update(
            {key: value for key, value in fields.items() if value is not None}
        )
        return Response({"ok": True})


def tagged(
    group_id: str,
    handle: str,
    *,
    agent_id: str,
    bridge_id: str | None,
    disabled: bool = False,
) -> dict[str, Any]:
    """A group a Switch connection made for an agent, carrying its tag."""
    mark = bridge_id[:8] if bridge_id else ""
    group = {
        "id": group_id,
        "name": handle,
        "handle": handle,
        "description": f"Switch agent — does things [{mark}:{agent_id}]",
    }
    if disabled:
        group["date_delete"] = 1700000000
    return group


def untagged(group_id: str, handle: str) -> dict[str, Any]:
    """One of ours from before groups carried an agent id."""
    return {
        "id": group_id,
        "name": handle,
        "handle": handle,
        "description": "Switch agent — does things",
    }


def org_adapter(
    slack: OrgGroups,
    *,
    bridge_id: str,
    tenant_bridges: Collection[str],
    teams: tuple[str, ...] | None,
    home: str | None = None,
    holds: Any = None,
) -> SlackAdapter:
    """A Slack adapter as the lifecycle starts it, with `slack` as its Web
    API: installed across an org added to `teams` with `home` as Home
    workspace, or in one workspace when `teams` is None. `tenant_bridges`
    is what the tenant has stored, read again on each pass."""
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test",
            app_token="xapp-test",
            workspace_id="E1" if teams is not None else "T1",
            home_workspace_id=home,
        )
    )
    if teams is not None:
        adapter._team_id = "E1"
        adapter._enterprise_id = "E1"
        adapter._org_install = True
        adapter._org_team_ids = teams
        adapter._org_teams_read_at = time.monotonic()
    else:
        adapter._team_id = "T1"
    adapter._web_client = slack  # type: ignore[assignment]
    adapter.agent_group_directory = SlackAgentGroupDirectory()  # type: ignore[misc]
    adapter.set_tenant_id("tenant-a")
    adapter.set_bridge_id(bridge_id)
    stored = tenant_bridges

    async def read() -> frozenset[str]:
        return frozenset(stored)

    adapter.set_tenant_bridges_reader(read)
    adapter.set_hold_check(holds or (lambda: True))
    return adapter


async def swept(adapter: SlackAdapter) -> None:
    """Wait until the adapter's background loop has run every pass asked of
    it and is waiting for the next, if it was ever started."""
    if adapter._group_sweep is None:
        return
    await asyncio.wait_for(adapter._group_sweep_idle.wait(), timeout=10)


async def until(condition: Callable[[], object]) -> None:
    """Wait for `condition`, failing rather than hanging after a while."""

    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=10)
