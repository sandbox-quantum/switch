"""Code-level property tests for Phase 3 Auth, Cryptography, Key Rotation, and
RBAC properties:

- `crypto.key-rotation-zero-downtime`
- `auth.rbac-matrix-enforced`
- `auth.workos-sync-idempotent`
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.authz import (
    administers_tenant,
    can_change_workspace_member,
    can_delete_workspace,
    effective_tenant_role,
)
from switch_core.keys import Keyring, Purpose, UndecryptableError
from tests.conftest import RLSHarness
from tests.switch_core.test_workos_mirror import (
    _linked,
    _mirror,
    _person,
    _roles,
    _WorkOS,
)

_KEY_ID = st.from_regex(r"k[0-9]{1,3}", fullmatch=True)
_SECRET = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")),
    min_size=32,
    max_size=48,
)
_PLAINTEXT = st.text(min_size=0, max_size=200)


@pytest.mark.property("crypto.key-rotation-zero-downtime")
@given(
    key_pairs=st.lists(
        st.tuples(_KEY_ID, _SECRET),
        min_size=2,
        max_size=4,
        unique_by=lambda pair: pair[0],
    ),
    plaintext=_PLAINTEXT,
)
def test_key_rotation_decrypts_all_active_keys_and_rejects_retired_loudly(
    key_pairs: list[tuple[str, str]], plaintext: str
) -> None:
    """Every active key in `SECRET_KEYS` decrypts cleanly across rotation,
    new encryptions always use the primary key, and retiring an old key
    raises `UndecryptableError` loudly rather than returning garbage."""
    old_primary_id, old_primary_secret = key_pairs[0]
    new_primary_id, new_primary_secret = key_pairs[1]

    # Phase A: encrypt under old primary.
    ring_before = Keyring.parse(
        f"{old_primary_id}:{old_primary_secret}", legacy_secret=None
    )
    ct_old = ring_before.encrypt(plaintext)
    assert ct_old.startswith(f"k1${old_primary_id}$")
    assert ring_before.decrypt(ct_old) == plaintext

    # Phase B: rotate new primary to the front while keeping all older keys.
    rotated_spec = ",".join(
        [
            f"{new_primary_id}:{new_primary_secret}",
            f"{old_primary_id}:{old_primary_secret}",
        ]
        + [f"{kid}:{sec}" for kid, sec in key_pairs[2:]]
    )
    ring_rotated = Keyring.parse(rotated_spec, legacy_secret=None)
    ct_new = ring_rotated.encrypt(plaintext)
    assert ct_new.startswith(f"k1${new_primary_id}$")
    assert ring_rotated.decrypt(ct_old) == plaintext
    assert ring_rotated.decrypt(ct_new) == plaintext

    # Distinct purposes always derive distinct 32-byte keys for the same key id.
    derived = {ring_rotated.derive(p, new_primary_id) for p in Purpose}
    assert len(derived) == len(Purpose)
    assert all(len(d) == 32 for d in derived)

    # Phase C: retire old_primary -> decrypting ct_old fails loudly with UndecryptableError.
    ring_retired = Keyring.parse(
        f"{new_primary_id}:{new_primary_secret}", legacy_secret=None
    )
    assert ring_retired.decrypt(ct_new) == plaintext
    with pytest.raises(UndecryptableError):
        ring_retired.decrypt(ct_old)


@pytest.mark.property("auth.rbac-matrix-enforced")
@given(
    tenant_role=st.sampled_from(["admin", "member", None]),
    org_role=st.sampled_from(["org_admin", "member", None]),
    is_operator=st.booleans(),
    is_default_workspace=st.booleans(),
    is_last_open=st.booleans(),
)
def test_rbac_matrix_enforces_workspace_and_org_permissions(
    tenant_role: str | None,
    org_role: str | None,
    is_operator: bool,
    is_default_workspace: bool,
    is_last_open: bool,
) -> None:
    """Workspace and organization role permissions hold across all role
    combinations: plain members never administer a tenant, cannot mutate other
    members, and cannot delete a workspace."""
    is_org_admin = org_role == "org_admin"
    is_tenant_admin = administers_tenant(
        is_operator=is_operator,
        tenant_role=tenant_role,
        organization_role=org_role,
    )
    effective = effective_tenant_role(
        tenant_role=tenant_role,
        organization_role=org_role,
    )

    if tenant_role == "admin" or is_org_admin or is_operator:
        assert is_tenant_admin is True
    else:
        assert is_tenant_admin is False

    if tenant_role == "admin" or is_org_admin:
        assert effective == "admin"
    else:
        assert effective != "admin"

    # Non-admins can never change a workspace member; nobody can change an org_admin's row.
    if not is_tenant_admin:
        assert (
            can_change_workspace_member(
                administers=is_tenant_admin,
                member_is_organization_admin=False,
            )
            is False
        )
    assert (
        can_change_workspace_member(
            administers=is_tenant_admin,
            member_is_organization_admin=True,
        )
        is False
    )

    # Default or last-open workspaces can never be deleted; plain members can never delete any workspace.
    if (
        is_default_workspace
        or is_last_open
        or (tenant_role != "admin" and not is_org_admin)
    ):
        assert (
            can_delete_workspace(
                tenant_role=tenant_role,
                linked_org_admin=is_org_admin,
                is_default=is_default_workspace,
                is_last_open=is_last_open,
            )
            is False
        )


@pytest.mark.no_ambient_tenant
@pytest.mark.property("auth.workos-sync-idempotent")
async def test_workos_mirror_sync_converges_idempotently_and_revokes_removed(
    rls_harness: RLSHarness,
) -> None:
    """Running `WorkOSMirror.poll_once` and `check_once` repeatedly against
    real Postgres converges idempotently to the directory's membership state
    and revokes removed members."""
    workos = _WorkOS()
    org_id, workos_org_id = await _linked(rls_harness.owner)
    alice = await _person(rls_harness.owner, "sub-alice")
    bob = await _person(rls_harness.owner, "sub-bob")
    mirror = await _mirror(rls_harness, workos)

    # Additions and role update.
    workos.change("sub-alice", workos_org_id, "org_admin")
    workos.change("sub-bob", workos_org_id, "member")
    await mirror.poll_once()
    await mirror.check_once()
    first = await _roles(rls_harness.owner, org_id)
    assert first == {alice: "org_admin", bob: "member"}

    # Repeated reconciliation passes are completely idempotent.
    await mirror.poll_once()
    await mirror.check_once()
    await mirror.check_once()
    assert await _roles(rls_harness.owner, org_id) == first

    # Removal revokes Bob's organization membership and converges idempotently.
    workos.change("sub-bob", workos_org_id, None)
    await mirror.poll_once()
    after_remove = await _roles(rls_harness.owner, org_id)
    assert after_remove == {alice: "org_admin"}
    await mirror.check_once()
    assert await _roles(rls_harness.owner, org_id) == after_remove
