"""Switching off the agent user groups deleted connections left behind.

Slack's `@` menu offers the groups of every workspace in an Enterprise org
side by side, so a group a deleted connection left for an agent shows it a
second time. The connection that stays switches those off, across every
workspace it reaches, and touches nothing it cannot prove is a leftover.
"""

from __future__ import annotations

import asyncio

import pytest

from switch_core.bridges.collaboration.adapter import AgentIdentity
from switch_core.bridges.collaboration.slack import adapter as slack_adapter

from .slack_org_groups import OrgGroups, org_adapter, swept, tagged, untagged

DEV = "9f6a5d32-0000-4000-8000-000000000000"
PROD = "2dcc0e7c-0000-4000-8000-000000000000"
GONE = "82beec18-0000-4000-8000-000000000000"
ADA = "11111111-1111-4111-8111-111111111111"
BEA = "22222222-2222-4222-8222-222222222222"
ELSEWHERE = "33333333-3333-4333-8333-333333333333"


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 0.0)
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_RETRY_SECONDS", 0.0)


def _agent(agent_id: str, name: str) -> AgentIdentity:
    return AgentIdentity(
        agent_id=agent_id, name=name, description="does things", display_name=None
    )


AGENTS = [_agent(ADA, "ada"), _agent(BEA, "bea")]


async def test_a_deleted_connections_groups_in_another_workspace_go() -> None:
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=PROD),
                tagged("P2", "bea", agent_id=BEA, bridge_id=PROD),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    assert await adapter.sync_agent_identities(AGENTS) == []
    await swept(adapter)

    assert sorted(slack.disabled) == [("T2", "P1"), ("T2", "P2")]
    assert [g["id"] for g in slack.enabled("T1")] == ["S1", "S2"]


async def test_a_connection_that_still_exists_keeps_its_groups() -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV, PROD}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == []


async def test_removing_the_other_connection_clears_its_groups_then() -> None:
    stored = {DEV, PROD}
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges=stored, teams=("T1", "T2"), home="T1"
    )
    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)
    assert slack.disabled == []

    stored.discard(PROD)
    adapter.tenant_bridge_removed()
    await swept(adapter)

    assert slack.disabled == [("T2", "P1")]


async def test_a_removal_before_the_first_sync_waits_for_it() -> None:
    slack = OrgGroups({"T1": [], "T2": []})
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    adapter.tenant_bridge_removed()

    assert adapter._group_sweep is None
    assert slack.listed == []


async def test_a_removal_during_a_pass_is_seen_by_another() -> None:
    stored = {DEV, PROD}
    reads: list[frozenset[str]] = []
    first_read_answered = asyncio.Event()

    async def read() -> frozenset[str]:
        reads.append(frozenset(stored))
        if len(reads) == 1:
            await first_read_answered.wait()
        return reads[-1]

    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges=stored, teams=("T1", "T2"), home="T1"
    )
    adapter.set_tenant_bridges_reader(read)
    await adapter.sync_agent_identities([AGENTS[0]])
    while not reads:
        await asyncio.sleep(0)

    # The first pass read Prod as still there; it is removed before it ends.
    stored.discard(PROD)
    adapter.tenant_bridge_removed()
    first_read_answered.set()
    await swept(adapter)

    assert reads == [frozenset({DEV, PROD}), frozenset({DEV})]
    assert slack.disabled == [("T2", "P1")]


async def test_no_agent_is_left_without_a_suggestion() -> None:
    # Bea has no group of this connection's yet (making it failed, say), so
    # the one a deleted connection left is all that suggests her.
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )
    adapter._known_agents = {ADA: AGENTS[0], BEA: AGENTS[1]}
    await adapter._load_agent_usergroups()

    adapter._request_group_sweep()
    await swept(adapter)

    assert slack.disabled == [("T2", "P1")]


async def test_untraceable_and_foreign_groups_are_left_alone_and_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                untagged("L1", "old-agent"),
            ],
            "T2": [
                tagged("X1", "theirs", agent_id=ELSEWHERE, bridge_id=GONE),
                untagged("L2", "older-agent"),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    with caplog.at_level("DEBUG"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)

    assert slack.disabled == []
    summaries = [
        r for r in caplog.records if "belong to no agent this connection" in r.message
    ]
    assert [r.levelname for r in summaries] == ["INFO", "INFO"]
    assert "@old-agent" not in summaries[0].message
    assert any(
        r.levelname == "DEBUG"
        and "@older-agent" in r.message
        and "@theirs" in r.message
        for r in caplog.records
    )


async def test_its_own_group_in_a_workspace_it_no_longer_keeps_them_in_goes() -> None:
    # Made when Home workspace was T2; the agent's group is in T1 now.
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("S0", "ada", agent_id=ADA, bridge_id=DEV)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == [("T2", "S0")]


async def test_in_home_workspace_the_agent_keeps_this_connections_group() -> None:
    # Listed with the deleted connection's group after this one's, which
    # would make it the agent's if the last one listed won.
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("G1", "ada-old", agent_id=ADA, bridge_id=GONE),
            ]
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )

    assert await adapter.sync_agent_identities([AGENTS[0]]) == []
    await swept(adapter)

    assert slack.disabled == [("T1", "G1")]
    assert adapter._agent_group_by_agent[ADA] == "S1"
    assert adapter._translate_usergroup_mentions("<!subteam^G1>") == "@ada"


async def test_an_app_in_one_workspace_clears_its_own_workspace() -> None:
    slack = OrgGroups(
        {
            None: [
                tagged("S1", "ada", agent_id=ADA, bridge_id=PROD),
                tagged("F1", "ada-old", agent_id=ADA, bridge_id=GONE),
            ]
        }
    )
    adapter = org_adapter(slack, bridge_id=PROD, tenant_bridges={PROD}, teams=None)

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == [(None, "F1")]


async def test_a_workspace_that_refuses_does_not_stop_the_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
            "T3": [tagged("E1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.refuse["T2"] = "permission_denied"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2", "T3"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == [("T3", "E1")]
    assert adapter._agent_usergroups_available()
    assert any(
        r.levelname == "WARNING" and "workspace T2" in r.message for r in caplog.records
    )


async def test_a_pass_that_fails_is_tried_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    slack.disable_errors["P1"] = "fatal_error"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == [("T2", "P1")]
    assert any(
        r.levelname == "WARNING" and "trying again" in r.message for r in caplog.records
    )


async def test_a_process_that_no_longer_holds_the_bridge_stops() -> None:
    holding = [True]
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    adapter = org_adapter(
        slack,
        bridge_id=DEV,
        tenant_bridges={DEV},
        teams=("T1", "T2"),
        home="T1",
        holds=lambda: holding[0],
    )
    holding[0] = False

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == []


async def test_stopping_the_bridge_stops_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 3600.0)
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=PROD),
                tagged("P2", "bea", agent_id=BEA, bridge_id=PROD),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )
    await adapter.sync_agent_identities(AGENTS)

    async def first_switched_off() -> None:
        while not slack.disabled:
            await asyncio.sleep(0)

    await asyncio.wait_for(first_switched_off(), timeout=5)
    sweep = adapter._group_sweep

    await adapter.stop()

    assert sweep is not None and sweep.cancelled()
    assert len(slack.disabled) == 1


async def test_without_a_way_to_read_the_connections_it_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups({"T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)]})
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )
    adapter._read_tenant_bridges = None

    await adapter.sync_agent_identities([AGENTS[0]])

    assert adapter._group_sweep is None
    assert any(
        r.levelname == "WARNING" and "were not looked for" in r.message
        for r in caplog.records
    )
