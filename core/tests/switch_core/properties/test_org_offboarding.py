"""Property tests for `accounts.org-offboarding-complete`
(`switch_core.accounts.transfer`, `switch_core.accounts.member_belongings`).

Verifies across all combinations of `AgentTransferFacts` and `to_owner` that:
1. Any blocking condition (`granted_services`, `managed`, `may_manage_agents`,
   `in_family`, `has_oauth_client`) produces a non-empty refusal message.
2. When none of those conditions hold, `agent_transfer_refusal` returns `None`.
3. When `to_owner=False`, no granted service slug is ever leaked in the refusal
   message (an admin or prospective heir cannot enumerate the owner's
   connectors).
4. `owns_agents_refusal` preserves every owned resource count faithfully in its
   409 refusal payload.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.accounts.member_belongings import (
    OWNS_AGENTS,
    Belongings,
    owns_agents_refusal,
)
from switch_core.accounts.transfer import AgentTransferFacts, agent_transfer_refusal

SERVICE_SLUGS = st.sampled_from(
    ["github-enterprise", "stripe-prod", "snowflake-dw", "datadog-eu", "linear-ops"]
)


@pytest.mark.property("accounts.org-offboarding-complete")
@given(
    granted_services=st.lists(SERVICE_SLUGS, unique=True, max_size=4),
    managed=st.booleans(),
    may_manage_agents=st.booleans(),
    in_family=st.booleans(),
    has_oauth_client=st.booleans(),
    to_owner=st.booleans(),
)
def test_agent_transfer_refusal_blocks_every_unsafe_transfer_without_leaking_grants(
    granted_services: list[str],
    managed: bool,
    may_manage_agents: bool,
    in_family: bool,
    has_oauth_client: bool,
    to_owner: bool,
) -> None:
    """`agent_transfer_refusal` refuses iff at least one blocker holds, and
    never mentions the owner's granted service slugs to a non-owner."""
    facts = AgentTransferFacts(
        granted_services=tuple(sorted(granted_services)),
        managed=managed,
        may_manage_agents=may_manage_agents,
        in_family=in_family,
        has_oauth_client=has_oauth_client,
    )
    blocked = bool(
        granted_services
        or managed
        or may_manage_agents
        or in_family
        or has_oauth_client
    )
    refusal = agent_transfer_refusal(facts, to_owner=to_owner)
    if not blocked:
        assert refusal is None
        return
    assert refusal is not None and refusal.strip() != ""
    if granted_services and to_owner:
        for slug in granted_services:
            assert slug in refusal
    if not to_owner:
        for slug in granted_services:
            assert slug not in refusal


@pytest.mark.property("accounts.org-offboarding-complete")
@given(
    agents=st.lists(st.text(min_size=1, max_size=12), max_size=5),
    machines=st.integers(min_value=0, max_value=10),
    cloud_boxes=st.integers(min_value=0, max_value=5),
    service_connections=st.integers(min_value=0, max_value=10),
    rooms_kept=st.integers(min_value=0, max_value=10),
)
def test_owns_agents_refusal_preserves_belongings_snapshot(
    agents: list[str],
    machines: int,
    cloud_boxes: int,
    service_connections: int,
    rooms_kept: int,
) -> None:
    """The 409 refusal payload faithfully reports every owned item that
    `delete_owned` would remove and every private room kept."""
    belongings = Belongings(
        agents=agents,
        machines=machines,
        cloud_boxes=cloud_boxes,
        service_connections=service_connections,
        handed_over={"room": 1},
        rooms_kept=rooms_kept,
    )
    payload = owns_agents_refusal(belongings, "owns agents")
    assert payload["error"] == OWNS_AGENTS
    assert payload["owned"] == belongings.detail()
