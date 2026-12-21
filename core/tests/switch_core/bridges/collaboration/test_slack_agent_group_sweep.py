"""Switching off the agent user groups deleted connections left behind.

Slack's `@` menu offers the groups of every workspace in an Enterprise org
side by side, so a group a deleted connection left for an agent shows it a
second time. The connection that stays switches those off, across every
workspace it reaches, and touches nothing it cannot prove is a leftover.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import AgentIdentity
from switch_core.bridges.collaboration.slack import adapter as slack_adapter

from .slack_org_groups import OrgGroups, org_adapter, swept, tagged, untagged, until

DEV = "9f6a5d32-0000-4000-8000-000000000000"
PROD = "2dcc0e7c-0000-4000-8000-000000000000"
GONE = "82beec18-0000-4000-8000-000000000000"
ADA = "11111111-1111-4111-8111-111111111111"
BEA = "22222222-2222-4222-8222-222222222222"
ELSEWHERE = "33333333-3333-4333-8333-333333333333"


@pytest.fixture(autouse=True)
async def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """No waiting between groups or before a retry; and the loop each test
    started is stopped with it, as stopping the bridge would."""
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 0.0)
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_RETRY_SECONDS", 0.0)
    yield
    for task in asyncio.all_tasks():
        if task.get_name().startswith("slack-group-sweep-"):
            task.cancel()
            await asyncio.wait([task])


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
    second_read_answered = asyncio.Event()

    async def read() -> frozenset[str]:
        # Each read yields, as a database read does, so a second pass is not
        # over before anything else runs and `swept` has to wait for it.
        await asyncio.sleep(0)
        reads.append(frozenset(stored))
        if len(reads) == 2:
            await second_read_answered.wait()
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
    await until(lambda: len(reads) == 2)

    # The first pass has read T2's groups and Prod as still there; Prod is
    # removed before that pass ends.
    stored.discard(PROD)
    adapter.tenant_bridge_removed()
    second_read_answered.set()
    await swept(adapter)

    assert reads == [frozenset({DEV, PROD})] * 2 + [frozenset({DEV})] * 2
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
    # Bea's is her only suggestion, so it is not reported as one to disable.
    assert adapter._untraced_groups == {}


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
        r for r in caplog.records if "cannot be traced to an agent" in r.message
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
    await until(lambda: slack.disabled)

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
    # Only the sync's own listing of Home workspace: no other workspace is
    # looked at once the hold is gone.
    assert slack.listed == ["T1"]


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
    await until(lambda: slack.disabled)
    sweep = adapter._group_sweep

    await adapter.stop()

    assert sweep is not None and sweep.cancelled()
    assert len(slack.disabled) == 1


async def test_nothing_starts_a_pass_once_the_bridge_stopped() -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )
    await adapter.sync_agent_identities(AGENTS)
    await until(lambda: slack.disabled)
    await adapter.stop()

    # A removal heard late, and the request a first sync still running at
    # stop would make.
    adapter.tenant_bridge_removed()
    adapter._request_group_sweep()

    assert adapter._group_sweep is None


async def test_without_a_way_to_read_the_connections_it_refuses() -> None:
    slack = OrgGroups({"T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)]})
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )
    adapter._read_tenant_bridges = None

    with pytest.raises(RuntimeError, match="set_tenant_bridges_reader"):
        await adapter.sync_agent_identities([AGENTS[0]])

    assert adapter._group_sweep is None


async def test_a_group_naming_no_connection_is_left_alone() -> None:
    # From before groups named the connection that made them: it may be a
    # connection's that still exists.
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("U1", "ada", agent_id=ADA, bridge_id=None)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == []


async def test_its_own_group_for_a_deleted_agent_outside_home_goes() -> None:
    # Made for Bea when Home workspace was T2; Bea has since been deleted.
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("S0", "bea", agent_id=BEA, bridge_id=DEV)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert slack.disabled == [("T2", "S0")]


async def test_a_leftover_turned_back_on_goes_again_within_the_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_EVERY_SECONDS", 0.01)
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=PROD)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )
    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)
    assert slack.disabled == [("T2", "P1")]

    # Someone turns it back on in Slack; the hourly pass comes round.
    await slack.usergroups_enable(usergroup="P1", team_id="T2")
    await until(lambda: len(slack.disabled) == 2)

    assert slack.disabled == [("T2", "P1")] * 2


async def test_stopping_the_bridge_while_it_is_cancelled_stays_cancelled() -> None:
    """Stopping waits for the pass to unwind; a cancel of whatever is stopping
    the bridge, meanwhile, is not lost."""
    unwinding = asyncio.Event()
    let_go = asyncio.Event()

    async def read() -> frozenset[str]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            unwinding.set()
            await let_go.wait()
            raise
        return frozenset()

    slack = OrgGroups({"T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)]})
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )
    adapter.set_tenant_bridges_reader(read)
    await adapter.sync_agent_identities([AGENTS[0]])
    await until(lambda: slack.listed == ["T1", "T1"])

    stopping = asyncio.create_task(adapter.stop())
    await unwinding.wait()
    stopping.cancel()
    let_go.set()
    await asyncio.wait([stopping])

    assert stopping.cancelled()


async def test_an_unchanged_count_of_untraced_groups_is_said_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pass runs hourly; the same count every hour is not news."""
    slack = OrgGroups(
        {"T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV), untagged("L1", "x")]}
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )
    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    with caplog.at_level("DEBUG"):
        adapter._request_group_sweep()
        await swept(adapter)
        slack.groups["T1"].append(untagged("L2", "y"))
        adapter._request_group_sweep()
        await swept(adapter)

    levels = [
        r.levelname
        for r in caplog.records
        if "cannot be traced to an agent" in r.message
    ]
    assert levels == ["DEBUG", "INFO"]


async def test_a_connection_added_during_a_pass_keeps_its_groups() -> None:
    """Its groups can turn up in a workspace the pass lists later than it
    read which connections there are; it reads that after listing."""
    added = "7d42df37-0000-4000-8000-000000000000"
    stored = {DEV}
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [],
        }
    )
    listing = slack.usergroups_list

    async def list_then_add(**kwargs: Any) -> Any:
        listed = await listing(**kwargs)
        if kwargs.get("team_id") == "T1" and added not in stored:
            stored.add(added)
            slack.groups["T2"].append(
                tagged("N1", "ada", agent_id=ADA, bridge_id=added)
            )
        return listed

    slack.usergroups_list = list_then_add  # type: ignore[method-assign]
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges=stored, teams=("T1", "T2"), home="T1"
    )
    adapter._known_agents = {ADA: AGENTS[0]}
    await adapter._load_agent_usergroups()

    adapter._request_group_sweep()
    await swept(adapter)

    assert slack.disabled == []


async def test_the_agents_group_stays_when_it_could_not_be_marked_as_this_ones() -> (
    None
):
    """Ada's only group was a deleted connection's; Slack refused writing this
    connection's mark on it, so it still reads as the deleted one's. It is
    still the group she has."""
    slack = OrgGroups({"T1": [tagged("G1", "ada", agent_id=ADA, bridge_id=GONE)]})
    slack.update_errors["G1"] = "fatal_error"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )

    assert await adapter.sync_agent_identities([AGENTS[0]]) == []
    await swept(adapter)

    assert adapter._agent_group_by_agent[ADA] == "G1"
    assert slack.disabled == []
    assert adapter._untraced_groups == {}


async def test_losing_the_bridge_partway_through_a_workspace_stops_there() -> None:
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
        slack,
        bridge_id=DEV,
        tenant_bridges={DEV},
        teams=("T1", "T2"),
        home="T1",
        holds=lambda: not slack.disabled,
    )

    await adapter.sync_agent_identities(AGENTS)
    await swept(adapter)

    assert len(slack.disabled) == 1


async def test_its_own_group_elsewhere_stays_while_home_has_none_for_the_agent() -> (
    None
):
    """Slack refused making Ada's group in Home, so the group this connection
    made for her in another workspace is the only suggestion she has."""
    slack = OrgGroups(
        {"T1": [], "T2": [tagged("D2", "ada", agent_id=ADA, bridge_id=DEV)]}
    )
    slack.create_errors["ada"] = "fatal_error"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)

    assert ADA not in adapter._agent_group_by_agent
    assert slack.disabled == []


async def test_a_group_an_agent_gets_during_a_pass_is_not_taken_for_a_second() -> None:
    """Ada's group becomes G2 while the pass is still in another workspace;
    when it reaches Home, G2 is hers and the group she had is the second."""
    slack = OrgGroups(
        {
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T2", "T1"), home="T1"
    )
    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)
    assert slack.disabled == [("T2", "P1")]

    slack.groups["T2"].append(tagged("P2", "ada", agent_id=ADA, bridge_id=GONE))
    disable = slack.usergroups_disable

    async def disable_then_move(**fields: Any) -> Any:
        answer = await disable(**fields)
        if fields["usergroup"] == "P2":
            slack.groups["T1"].append(tagged("G2", "ada", agent_id=ADA, bridge_id=DEV))
            adapter._remember_agent_group("G2", AGENTS[0])
        return answer

    slack.usergroups_disable = disable_then_move  # type: ignore[method-assign]
    adapter._request_group_sweep()
    await swept(adapter)

    assert slack.disabled[1:] == [("T2", "P2"), ("T1", "S1")]
    assert adapter._agent_group_by_agent[ADA] == "G2"


async def test_a_workspace_that_fails_does_not_stop_the_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Slack answers listing T2 with an error that is not about permissions
    (an app no longer in it, say); T3 is still cleared, and the pass is
    tried again for T2."""
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
            "T3": [tagged("E1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.refuse["T2"] = "team_not_found"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2", "T3"), home="T1"
    )

    await adapter.sync_agent_identities([AGENTS[0]])
    await until(lambda: slack.disabled)
    await until(lambda: any("trying again" in r.message for r in caplog.records))

    assert slack.disabled == [("T3", "E1")]
    failed = next(r for r in caplog.records if "trying again" in r.message)
    assert failed.levelname == "WARNING"
    assert failed.exc_info is not None
    assert "workspace T2" in str(failed.exc_info[1].exceptions[0].__notes__)


async def test_a_group_slack_refuses_does_not_stop_the_rest() -> None:
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    slack.disable_errors["P1"] = "fatal_error"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities(AGENTS)
    await until(lambda: len(slack.disabled) == 2)

    assert slack.disabled == [("T2", "P2"), ("T2", "P1")]


async def test_a_group_slack_already_has_off_counts_as_switched_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.disable_errors["P1"] = "already_disabled"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    with caplog.at_level("INFO"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)

    said = [r.getMessage() for r in caplog.records]
    assert (
        "Switched off 1 of 1 Slack agent user group(s) left behind in workspace T2"
        in said
    )
    assert not any("Could not finish" in message for message in said)


async def test_a_refusal_to_switch_off_stops_that_workspace_there() -> None:
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    slack.refuse_disable["T2"] = "permission_denied"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities(AGENTS)
    await swept(adapter)

    # Asked once: the next group would be refused for the same reason.
    assert [call for call in slack.disable_calls if call[0] == "T2"] == [("T2", "P1")]


async def test_something_failing_outside_slack_does_not_stop_the_rest() -> None:
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    slack.disable_raises["P1"] = ConnectionResetError("connection reset by peer")
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities(AGENTS)
    await until(lambda: len(slack.disabled) == 2)

    # P2 in the same pass, then P1 again in the next.
    assert slack.disabled == [("T2", "P2"), ("T2", "P1")]


async def test_a_handle_its_switched_off_leftover_held_is_free_for_another_agent() -> (
    None
):
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("P1", "ada-prod", agent_id=ADA, bridge_id=GONE),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1",), home="T1"
    )
    await adapter.sync_agent_identities([AGENTS[0]])
    await swept(adapter)
    assert slack.disabled == [("T1", "P1")]

    await adapter.check_agent_identity_name(BEA, "ada-prod")


async def test_a_workspace_that_keeps_refusing_is_warned_about_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.refuse["T2"] = "permission_denied"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    with caplog.at_level("DEBUG"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)
        adapter._request_group_sweep()
        await swept(adapter)

    said = [r.levelname for r in caplog.records if "workspace T2" in r.message]
    assert said == ["WARNING", "DEBUG"]


async def test_a_workspace_that_keeps_refusing_to_switch_off_is_warned_about_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Listing works there; only the change is refused. A pass that lists
    # does not make the next refusal news.
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.refuse_disable["T2"] = "permission_denied"
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    with caplog.at_level("DEBUG"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)
        adapter._request_group_sweep()
        await swept(adapter)

    said = [
        r.levelname
        for r in caplog.records
        if r.getMessage().startswith("Could not switch off")
        and "workspace T2" in r.getMessage()
    ]
    assert said == ["WARNING", "DEBUG"]
    assert slack.disabled == []


async def test_a_workspace_out_of_the_tokens_reach_is_skipped_and_said_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
            "T3": [tagged("P2", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    slack.refuse["T2"] = "team_access_not_granted"
    adapter = org_adapter(
        slack,
        bridge_id=DEV,
        tenant_bridges={DEV},
        teams=("T1", "T2", "T3"),
        home="T1",
    )

    with caplog.at_level("DEBUG"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)
        adapter._request_group_sweep()
        await swept(adapter)

    assert slack.disabled == [("T3", "P2")]
    said = [
        r.levelname
        for r in caplog.records
        if r.getMessage().startswith("Could not look for")
        and "workspace T2" in r.getMessage()
    ]
    assert said == ["WARNING", "DEBUG"]
    # Not a failed pass: nothing is tried again sooner than the hour.
    assert not any("trying again" in r.getMessage() for r in caplog.records)


async def test_a_copy_that_does_not_hold_the_bridge_says_so_only_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slack = OrgGroups(
        {
            "T1": [tagged("S1", "ada", agent_id=ADA, bridge_id=DEV)],
            "T2": [tagged("P1", "ada", agent_id=ADA, bridge_id=GONE)],
        }
    )
    adapter = org_adapter(
        slack,
        bridge_id=DEV,
        tenant_bridges={DEV},
        teams=("T1", "T2"),
        home="T1",
        holds=lambda: False,
    )

    with caplog.at_level("DEBUG"):
        await adapter.sync_agent_identities([AGENTS[0]])
        await swept(adapter)
        adapter._request_group_sweep()
        await swept(adapter)

    assert slack.disabled == []
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO and "hold" in r.getMessage()
    ] == []


async def test_a_group_that_stops_being_left_behind_mid_workspace_stays() -> None:
    """Both of these were leftovers when T2 was listed; by the time P2's
    turn comes, Bea's own group is gone and P2 is the one she keeps."""
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )
    disable = slack.usergroups_disable

    async def disable_then_move(**fields: Any) -> Any:
        answer = await disable(**fields)
        if fields["usergroup"] == "P1":
            adapter._remember_agent_group("P2", AGENTS[1])
        return answer

    slack.usergroups_disable = disable_then_move  # type: ignore[method-assign]
    await adapter.sync_agent_identities(AGENTS)
    await swept(adapter)

    assert slack.disabled == [("T2", "P1")]


async def test_it_waits_between_groups_and_not_after_the_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slack_adapter, "_GROUP_SWEEP_PACE_SECONDS", 0.125)
    sleep = asyncio.sleep
    paced: list[float] = []

    async def counted(delay: float, *args: Any) -> Any:
        if delay == 0.125:
            paced.append(delay)
            delay = 0
        return await sleep(delay, *args)

    monkeypatch.setattr(slack_adapter.asyncio, "sleep", counted)
    slack = OrgGroups(
        {
            "T1": [
                tagged("S1", "ada", agent_id=ADA, bridge_id=DEV),
                tagged("S2", "bea", agent_id=BEA, bridge_id=DEV),
            ],
            "T2": [
                tagged("P1", "ada", agent_id=ADA, bridge_id=GONE),
                tagged("P2", "bea", agent_id=BEA, bridge_id=GONE),
            ],
        }
    )
    adapter = org_adapter(
        slack, bridge_id=DEV, tenant_bridges={DEV}, teams=("T1", "T2"), home="T1"
    )

    await adapter.sync_agent_identities(AGENTS)
    await swept(adapter)

    assert len(slack.disabled) == 2
    assert paced == [0.125]
