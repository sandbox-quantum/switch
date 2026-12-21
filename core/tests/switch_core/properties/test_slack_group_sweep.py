"""`bridge.slack-one-suggestion-per-agent`: once a Slack connection has synced
and cleared up, each of the tenant's agents has one Switch user group in the
org, apart from those connections that still exist keep and those naming no
connection, and nothing it cannot prove is a leftover was switched off.

Generated: the workspaces of an org (or the one workspace of an app installed
in one), the groups in each (ours for the tenant's agents and for agents
that are not the tenant's, from this connection, from connections that still
exist and from ones that are gone, without an agent id, a workspace's own,
some already off), and connections removed after the first pass, as
deleting the old apps' connections does. The first pass may also meet Slack
refusing a workspace or a group, this process losing the bridge partway, or
a connection removed or added while it runs: whatever it does then must be
safe, and the next pass, with Slack answering again, finishes the job.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any
from unittest.mock import patch

import pytest
from hypothesis import given, note, settings
from hypothesis import strategies as st

from switch_core.bridges.collaboration.adapter import AgentIdentity
from switch_core.bridges.collaboration.slack import adapter as slack_adapter
from tests.switch_core.bridges.collaboration.slack_org_groups import (
    OrgGroups,
    org_adapter,
    swept,
    tagged,
    untagged,
)
from tests.switch_core.properties.shards import Shard

MINE = "9f6a5d32-0000-4000-8000-000000000000"
LIVE = [
    "2dcc0e7c-0000-4000-8000-000000000000",
    "612592e8-0000-4000-8000-000000000000",
]
GONE = [
    "82beec18-0000-4000-8000-000000000000",
    "fd319265-0000-4000-8000-000000000000",
]
# A connection stored while the first pass runs.
ADDED = "aa11bb22-0000-4000-8000-000000000000"
AGENTS = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(1, 5)]
FOREIGN = [f"{n:08x}-3333-4333-8333-333333333333" for n in range(1, 3)]
# Slack refusing a workspace: two answers the sweep skips the workspace for,
# and one that fails the pass.
REFUSALS = ["permission_denied", "team_access_not_granted", "fatal_error"]

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = [
    "a leftover switched off",
    "a live connection's group kept beside the agent's own",
    "a workspace refused the first pass",
    "a first pass that failed",
    "the hold lost during the first pass",
    "a connection removed during the first pass",
    "a connection added during the first pass",
    "a connection added as a workspace is listed",
    "a connection removed after the first pass",
]


def _many() -> settings:
    current = settings()
    return settings(current, max_examples=current.max_examples * 8)


@st.composite
def _org(draw: st.DrawFn) -> dict[str, Any]:
    org_wide = draw(st.booleans())
    teams: list[str | None] = ["T1", "T2", "T3"] if org_wide else [None]
    tenant_agents = draw(st.lists(st.sampled_from(AGENTS), unique=True))
    serial = iter(range(10_000))
    groups: dict[str | None, list[dict[str, Any]]] = {}
    for team in teams:
        held: list[dict[str, Any]] = []
        for _ in range(draw(st.integers(0, 6))):
            group_id = f"S{team or 'T'}{next(serial):04d}"
            kind = draw(st.sampled_from(["tagged", "tagged", "untagged", "plain"]))
            if kind == "tagged":
                agent = draw(st.sampled_from(AGENTS + FOREIGN))
                bridge = draw(st.sampled_from([MINE, *LIVE, *GONE, None]))
                group = tagged(
                    group_id,
                    f"h{group_id.lower()}",
                    agent_id=agent,
                    bridge_id=bridge,
                    disabled=draw(st.booleans()),
                )
            elif kind == "untagged":
                # Named for an agent, it is that agent's to claim where the
                # agent has no group of its own yet.
                name = draw(
                    st.sampled_from([f"agent-{n}" for n in range(4)])
                    | st.just(f"h{group_id.lower()}")
                )
                group = untagged(group_id, name)
            else:
                group = {
                    "id": group_id,
                    "name": f"team {group_id}",
                    "handle": f"t{group_id.lower()}",
                    "description": "A team",
                }
            held.append(group)
        groups[team] = held
    removed_later = draw(st.lists(st.sampled_from(LIVE), unique=True))
    # Faults only outside Home workspace, which the sync itself provisions.
    elsewhere = [team for team in teams if team not in (None, "T1")]
    refuse_list = draw(
        st.dictionaries(st.sampled_from(elsewhere), st.sampled_from(REFUSALS))
        if elsewhere
        else st.just({})
    )
    refuse_disable = draw(
        st.dictionaries(st.sampled_from(elsewhere), st.sampled_from(REFUSALS))
        if elsewhere
        else st.just({})
    )
    elsewhere_groups = [g["id"] for team in elsewhere for g in groups[team]]
    fail_once = draw(
        st.lists(st.sampled_from(elsewhere_groups), unique=True)
        if elsewhere_groups
        else st.just([])
    )
    # The hold is lost after this many groups were switched off.
    lose_hold_after = draw(st.none() | st.integers(0, 3))
    during = draw(
        st.none()
        | st.tuples(
            st.sampled_from(["remove", "add", "add while listing"]),
            st.integers(0, 2),
        )
    )
    added_team = draw(st.sampled_from(teams))
    added_agent = draw(st.sampled_from(AGENTS))
    return {
        "org_wide": org_wide,
        "teams": teams,
        "tenant_agents": tenant_agents,
        "groups": groups,
        "removed_later": removed_later,
        "refuse_list": refuse_list,
        "refuse_disable": refuse_disable,
        "fail_once": fail_once,
        "lose_hold_after": lose_hold_after,
        "during": during,
        "added_team": added_team,
        "added_agent": added_agent,
    }


def _marked(group: dict[str, Any]) -> tuple[str | None, str | None] | None:
    """The agent id and bridge mark of one of ours, or None for any other
    group; ("", None) for one of ours without an agent id."""
    description = group["description"]
    if not description.startswith("Switch agent — "):
        return None
    tag = slack_adapter._AGENT_GROUP_TAG.search(description)
    if tag is None:
        return ("", None)
    return (tag.group(2), tag.group(1))


def _check_safe(
    slack: OrgGroups, before: dict[str, dict[str, Any]], tenant_agents: list[str]
) -> None:
    """Nothing but a leftover was switched off. (A group whose connection
    exists is checked as each disable is sent.)"""
    mine = MINE[:8]
    after = {g["id"]: g for held in slack.groups.values() for g in held}
    for group_id, group in before.items():
        if group.get("date_delete") or not after[group_id].get("date_delete"):
            continue
        marked = _marked(group)
        assert marked is not None, f"switched off a workspace's own group {group_id}"
        agent, mark = marked
        assert agent, f"switched off {group_id}, which names no agent"
        assert mark, f"switched off {group_id}, which names no connection"
        if agent not in tenant_agents:
            # This connection's own group for an agent that was deleted goes,
            # wherever it is; nothing else of an agent not the tenant's.
            assert mark == mine, (
                f"switched off {group_id}, which names an agent not the tenant's"
            )
    added = after.get("SADDED")
    assert added is None or not added.get("date_delete"), (
        "switched off the group of a connection added during the pass"
    )


def _check(
    slack: OrgGroups,
    before: dict[str, dict[str, Any]],
    tenant_agents: list[str],
    live: set[str],
    home: str | None,
) -> None:
    _check_safe(slack, before, tenant_agents)
    live_marks = {bridge[:8] for bridge in live}
    mine = MINE[:8]
    after = {g["id"]: (team, g) for team, held in slack.groups.items() for g in held}

    for group_id, group in before.items():
        if group.get("date_delete") or not after[group_id][1].get("date_delete"):
            continue
        marked = _marked(group)
        assert marked is not None and marked[1] not in live_marks - {mine}, (
            f"switched off {group_id}, made by a connection that still exists"
        )

    for group_id, (team, group) in after.items():
        marked = _marked(group)
        if group.get("date_delete") or marked is None or marked[1] != mine:
            continue
        assert marked[0] in tenant_agents, (
            f"{group_id} in {team} is this connection's group for an agent the "
            "tenant no longer has, and is still on"
        )

    for agent in tenant_agents:
        suggesting = [
            (team, g["id"])
            for team, g in after.values()
            if not g.get("date_delete")
            and (marked := _marked(g)) is not None
            and marked[0] == agent
            and marked[1] is not None
            and marked[1] not in live_marks - {mine}
        ]
        assert len(suggesting) == 1, (
            f"agent {agent} is suggested by {suggesting}, not exactly one group"
        )
        assert suggesting[0][0] == home


@pytest.mark.property("bridge.slack-one-suggestion-per-agent")
def test_each_agent_has_one_suggestion_and_only_leftovers_go(shard: Shard) -> None:
    COVERAGE.clear()
    settings(shard.of(_many()))(given(org=_org())(_run))()
    print(f"reached {dict(COVERAGE)}")
    shard.reached(COVERAGE, SHOULD_REACH)


def _run(org: dict[str, Any]) -> None:
    note(repr(org))
    stored = {MINE, *LIVE}
    slack = OrgGroups(org["groups"])
    home = "T1" if org["org_wide"] else None
    hold = {"lost": False}

    def holds() -> bool:
        return not hold["lost"]

    adapter = org_adapter(
        slack,
        bridge_id=MINE,
        tenant_bridges=stored,
        teams=tuple(t for t in org["teams"] if t) if org["org_wide"] else None,
        home=home,
        holds=holds,
    )
    agents = [
        AgentIdentity(
            agent_id=agent_id,
            name=f"agent-{n}",
            description="does things",
            display_name=None,
        )
        for n, agent_id in enumerate(org["tenant_agents"])
    ]
    before = {g["id"]: dict(g) for held in slack.groups.values() for g in held}
    disables = 0
    lists: int | None = None
    happened: set[str] = set()
    # Said here, not raised: the sweep would take a raise for Slack refusing.
    wrong: list[str] = []
    disable = slack.usergroups_disable
    listing = slack.usergroups_list

    def add_connection(team: str | None) -> None:
        stored.add(ADDED)
        slack.groups.setdefault(team, []).append(
            tagged("SADDED", "hsadded", agent_id=org["added_agent"], bridge_id=ADDED)
        )

    async def list_while_adding(
        *, team_id: str | None = None, include_disabled: bool = False
    ) -> Any:
        """Slack's listing; in the first pass, a connection may be stored and
        make its group in the workspace while it is listed."""
        nonlocal lists
        if (
            lists is not None
            and org["during"] == ("add while listing", lists)
            and ADDED not in stored
        ):
            add_connection(team_id)
            happened.add("a connection added as a workspace is listed")
        if lists is not None:
            lists += 1
        return await listing(team_id=team_id, include_disabled=include_disabled)

    slack.usergroups_list = list_while_adding  # type: ignore[method-assign]

    async def disable_judged(*, usergroup: str, team_id: str | None = None) -> Any:
        """Slack's disable, after what the first pass may meet first, and
        checking that the group's connection does not exist as it is sent."""
        nonlocal disables
        if lists is None:
            result = await disable(usergroup=usergroup, team_id=team_id)
            happened.add("a leftover switched off")
            return result
        if org["during"] is not None and org["during"][1] == disables:
            kind = org["during"][0]
            if kind == "remove" and stored & set(LIVE):
                stored.discard(sorted(stored & set(LIVE))[0])
                adapter.tenant_bridge_removed()
                happened.add("a connection removed during the first pass")
            elif kind == "add" and ADDED not in stored:
                add_connection(org["added_team"])
                happened.add("a connection added during the first pass")
        disables += 1
        if hold["lost"]:
            wrong.append(f"switched off {usergroup} after the hold was lost")
        group = next(g for g in slack.groups.get(team_id, []) if g["id"] == usergroup)
        marked = _marked(group)
        live_marks = {bridge[:8] for bridge in stored} - {MINE[:8]}
        if marked is not None and marked[1] in live_marks:
            wrong.append(f"switched off {usergroup}, made by a connection that exists")
        result = await disable(usergroup=usergroup, team_id=team_id)
        happened.add("a leftover switched off")
        if org["lose_hold_after"] == disables:
            hold["lost"] = True
            happened.add("the hold lost during the first pass")
        return result

    slack.usergroups_disable = disable_judged  # type: ignore[method-assign]
    failed_passes = 0
    sweep = adapter._sweep_agent_groups

    async def counted_sweep() -> None:
        nonlocal failed_passes
        try:
            await sweep()
        except Exception:
            failed_passes += 1
            raise

    adapter._sweep_agent_groups = counted_sweep  # type: ignore[method-assign]

    async def scenario() -> None:
        nonlocal lists, disables
        assert await adapter.sync_agent_identities(agents) == []
        # From here on: the first pass starts at the next wait.
        slack.refuse.update(org["refuse_list"])
        slack.refuse_disable.update(org["refuse_disable"])
        slack.disable_errors.update(dict.fromkeys(org["fail_once"], "fatal_error"))
        hold["lost"] = org["lose_hold_after"] == 0
        if hold["lost"]:
            happened.add("the hold lost during the first pass")
        lists = disables = 0
        await swept(adapter)
        lists = None
        if failed_passes:
            happened.add("a first pass that failed")
        if any(team in slack.listed for team in org["refuse_list"]) or (
            org["refuse_disable"] and disables
        ):
            happened.add("a workspace refused the first pass")
        assert wrong == []
        _check_safe(slack, before, org["tenant_agents"])

        # Slack answering again, and this process holding the bridge.
        slack.refuse.clear()
        slack.refuse_disable.clear()
        slack.disable_errors.clear()
        hold["lost"] = False
        adapter._request_group_sweep()
        await swept(adapter)
        _check(slack, before, org["tenant_agents"], stored, home)

        for bridge in org["removed_later"]:
            if bridge in stored:
                stored.discard(bridge)
                adapter.tenant_bridge_removed()
                happened.add("a connection removed after the first pass")
        await swept(adapter)
        _check(slack, before, org["tenant_agents"], stored, home)
        assert wrong == []
        if _live_beside_own(slack, org["tenant_agents"], stored):
            happened.add("a live connection's group kept beside the agent's own")
        await adapter.stop()

    with patch.object(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 0.0):
        asyncio.run(scenario())
    COVERAGE.update(happened)


def _live_beside_own(
    slack: OrgGroups, tenant_agents: list[str], stored: set[str]
) -> bool:
    """Whether an agent of the tenant ends with this connection's group and
    another, on, from a connection that exists."""
    live_marks = {bridge[:8] for bridge in stored} - {MINE[:8]}
    on = [
        marked
        for held in slack.groups.values()
        for g in held
        if not g.get("date_delete") and (marked := _marked(g)) is not None
    ]
    for agent in tenant_agents:
        marks = {mark for named, mark in on if named == agent}
        if MINE[:8] in marks and marks & live_marks:
            return True
    return False
