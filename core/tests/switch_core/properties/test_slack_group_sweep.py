"""`bridge.slack-one-suggestion-per-agent`: once a Slack connection has synced
and cleared up, each of the tenant's agents has one Switch user group in the
org, apart from those connections that still exist keep and those naming no
connection, and nothing it cannot prove is a leftover was switched off.

Generated: the workspaces of an org (or the one workspace of an app installed
in one), the groups in each (ours for the tenant's agents and for agents
that are not the tenant's, from this connection, from connections that still
exist and from ones that are gone, without an agent id, a workspace's own,
some already off), and connections removed after the first pass, as
deleting the old apps' connections does.
"""

from __future__ import annotations

import asyncio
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

MINE = "9f6a5d32-0000-4000-8000-000000000000"
LIVE = [
    "2dcc0e7c-0000-4000-8000-000000000000",
    "612592e8-0000-4000-8000-000000000000",
]
GONE = [
    "82beec18-0000-4000-8000-000000000000",
    "fd319265-0000-4000-8000-000000000000",
]
AGENTS = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(1, 5)]
FOREIGN = [f"{n:08x}-3333-4333-8333-333333333333" for n in range(1, 3)]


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
    return {
        "org_wide": org_wide,
        "teams": teams,
        "tenant_agents": tenant_agents,
        "groups": groups,
        "removed_later": removed_later,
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


def _check(
    slack: OrgGroups,
    before: dict[str, dict[str, Any]],
    tenant_agents: list[str],
    live: set[str],
    home: str | None,
) -> None:
    live_marks = {bridge[:8] for bridge in live}
    mine = MINE[:8]
    after = {g["id"]: (team, g) for team, held in slack.groups.items() for g in held}

    for group_id, group in before.items():
        if group.get("date_delete") or not after[group_id][1].get("date_delete"):
            continue
        marked = _marked(group)
        assert marked is not None, f"switched off a workspace's own group {group_id}"
        agent, mark = marked
        assert agent, f"switched off {group_id}, which names no agent"
        assert mark not in live_marks - {mine}, (
            f"switched off {group_id}, made by a connection that still exists"
        )
        assert mark, f"switched off {group_id}, which names no connection"
        if agent not in tenant_agents:
            # This connection's own group for an agent that was deleted goes,
            # wherever it is; nothing else of an agent not the tenant's.
            assert mark == mine, (
                f"switched off {group_id}, which names an agent not the tenant's"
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
@_many()
@given(org=_org())
def test_each_agent_has_one_suggestion_and_only_leftovers_go(
    org: dict[str, Any],
) -> None:
    note(repr(org))
    stored = {MINE, *LIVE}
    slack = OrgGroups(org["groups"])
    home = "T1" if org["org_wide"] else None
    adapter = org_adapter(
        slack,
        bridge_id=MINE,
        tenant_bridges=stored,
        teams=tuple(t for t in org["teams"] if t) if org["org_wide"] else None,
        home=home,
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

    async def scenario() -> None:
        assert await adapter.sync_agent_identities(agents) == []
        await swept(adapter)
        _check(slack, before, org["tenant_agents"], stored, home)
        for bridge in org["removed_later"]:
            stored.discard(bridge)
            adapter.tenant_bridge_removed()
        await swept(adapter)
        _check(slack, before, org["tenant_agents"], stored, home)
        await adapter.stop()

    with patch.object(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 0.0):
        asyncio.run(scenario())
