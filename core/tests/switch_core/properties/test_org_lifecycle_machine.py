"""Organization and workspace membership lifecycle against `org_lifecycle_machine.py`."""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.org_lifecycle_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("accounts.org-admin-and-membership-lifecycle")
@pytest.mark.property("accounts.invitation-single-use-and-bound")
def test_organization_and_workspace_lifecycle_preserves_invariants(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    current = settings()
    run_state_machine_as_test(
        machine_on(postgres_schema),
        settings=shard.of(
            settings(current, stateful_step_count=max(40, current.stateful_step_count))
        ),
    )
    print(f"reached {dict(COVERAGE)}")
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("accounts.org-admin-and-membership-lifecycle")
def test_last_admin_guards_and_member_offboarding_sequence(
    postgres_schema: str,
) -> None:
    """Fixed scenario: org_admin and workspace admin last-admin guards,
    workspace-before-org removal, self-leave, and archive/restore."""
    machine = machine_on(postgres_schema)()
    try:
        machine.db_and_listings_match_model()
        # Last org_admin cannot be demoted, removed, or leave; someone still in a
        # workspace of the organization cannot be removed from the org first.
        machine.change_org_role(
            actor="alice", org="org_a", subject="alice", new_role="member"
        )
        machine.remove_org_member(actor="alice", org="org_a", subject="alice")
        machine.remove_org_member(actor="alice", org="org_a", subject="bob")
        machine.leave_org(actor="alice", org="org_a")
        machine.db_and_listings_match_model()

        # Promote bob to org_admin, then demote alice, then demote bob is refused.
        machine.change_org_role(
            actor="alice", org="org_a", subject="bob", new_role="org_admin"
        )
        machine.change_org_role(
            actor="bob", org="org_a", subject="alice", new_role="member"
        )
        machine.change_org_role(
            actor="bob", org="org_a", subject="bob", new_role="member"
        )
        machine.db_and_listings_match_model()

        # Workspace admin demotion succeeds while an org_admin (bob) remains to administer ws_a1,
        # and bob cannot be removed from ws_a1 while alice is only a member if bob is sole admin.
        machine.change_ws_member_role(
            actor="bob", org="org_a", ws_idx=0, subject="alice", new_role="member"
        )
        machine.change_ws_member_role(
            actor="bob", org="org_a", ws_idx=0, subject="alice", new_role="admin"
        )
        machine.db_and_listings_match_model()

        # Re-promote alice to org_admin, demote bob to member, remove bob from ws_a1,
        # then bob can leave org_a.
        machine.change_org_role(
            actor="bob", org="org_a", subject="alice", new_role="org_admin"
        )
        machine.change_org_role(
            actor="alice", org="org_a", subject="bob", new_role="member"
        )
        machine.remove_ws_member(actor="alice", org="org_a", ws_idx=0, subject="bob")
        machine.leave_org(actor="bob", org="org_a")
        machine.db_and_listings_match_model()

        # Now alice is the sole admin of ws_a1: removing alice from ws_a1 is refused.
        machine.remove_ws_member(actor="alice", org="org_a", ws_idx=0, subject="alice")
        machine.db_and_listings_match_model()

        # Create second workspace, archive it, restore it, and probe cross-org isolation.
        machine.create_workspace(actor="alice", org="org_a")
        machine.archive_or_restore_workspace(actor="alice", org="org_a", ws_idx=1)
        machine.add_org_member_to_workspace(
            actor="alice", org="org_a", ws_idx=1, subject="dave", role="member"
        )
        machine.archive_or_restore_workspace(actor="alice", org="org_a", ws_idx=1)
        machine.cross_org_probe(actor="alice", org="org_a", subject="dave")
        machine.db_and_listings_match_model()
    finally:
        machine.teardown()


@pytest.mark.property("accounts.invitation-single-use-and-bound")
def test_invitation_binding_single_use_revocation_and_maker_demotion(
    postgres_schema: str,
) -> None:
    """Fixed scenario: email binding, single-use consumption, explicit revoke,
    and automatic revocation when the invitation's maker loses admin."""
    machine = machine_on(postgres_schema)()
    try:
        # 1. Email-bound invitation: wrong caller refused, right caller accepted, reuse refused.
        machine.create_invitation(
            actor="alice", org="org_a", ws_idx=0, role="member", addressed="dave"
        )
        machine.accept_invitation(actor="carol", inv_idx=0)
        machine.accept_invitation(actor="dave", inv_idx=0)
        machine.accept_invitation(actor="carol", inv_idx=0)
        machine.db_and_listings_match_model()

        # 2. Explicit revocation refuses subsequent acceptance.
        machine.create_invitation(
            actor="alice", org="org_a", ws_idx=0, role="member", addressed=None
        )
        machine.revoke_invitation(actor="alice", inv_idx=1)
        machine.accept_invitation(actor="carol", inv_idx=1)
        machine.db_and_listings_match_model()

        # 3. Maker demotion revokes pending invitations made by that admin.
        machine.change_ws_member_role(
            actor="alice", org="org_a", ws_idx=0, subject="bob", new_role="admin"
        )
        machine.create_invitation(
            actor="bob", org="org_a", ws_idx=0, role="member", addressed=None
        )
        machine.change_ws_member_role(
            actor="alice", org="org_a", ws_idx=0, subject="bob", new_role="member"
        )
        machine.accept_invitation(actor="carol", inv_idx=2)
        machine.db_and_listings_match_model()
    finally:
        machine.teardown()
