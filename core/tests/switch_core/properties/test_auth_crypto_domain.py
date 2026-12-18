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
    # Encrypt a ciphertext under EVERY key in key_pairs individually.
    ciphertexts_by_key: dict[str, str] = {}
    for kid, secret in key_pairs:
        single_ring = Keyring.parse(f"{kid}:{secret}", legacy_secret=None)
        ct = single_ring.encrypt(plaintext)
        assert ct.startswith(f"k1${kid}$")
        assert single_ring.decrypt(ct) == plaintext
        ciphertexts_by_key[kid] = ct

    # Rotate key_pairs[1] to the front as the new primary while keeping ALL keys.
    new_primary_id, new_primary_secret = key_pairs[1]
    old_primary_id = key_pairs[0][0]
    rotated_order = [key_pairs[1], key_pairs[0], *key_pairs[2:]]
    rotated_spec = ",".join(f"{kid}:{sec}" for kid, sec in rotated_order)
    ring_rotated = Keyring.parse(rotated_spec, legacy_secret=None)

    # New encryptions use the new primary key.
    ct_new = ring_rotated.encrypt(plaintext)
    assert ct_new.startswith(f"k1${new_primary_id}$")
    assert ring_rotated.is_current(ct_new)
    assert ring_rotated.decrypt(ct_new) == plaintext

    # Every ciphertext from every active key in the ring decrypts cleanly,
    # and only ciphertexts under the current primary key report `is_current`.
    for kid, ct in ciphertexts_by_key.items():
        assert ring_rotated.decrypt(ct) == plaintext, kid
        assert ring_rotated.is_current(ct) is (kid == new_primary_id), kid

    # Distinct purposes always derive distinct 32-byte keys for the same key id.
    derived = {ring_rotated.derive(p, new_primary_id) for p in Purpose}
    assert len(derived) == len(Purpose)
    assert all(len(d) == 32 for d in derived)

    # Retiring old_primary -> decrypting its ciphertext fails loudly with UndecryptableError.
    ring_retired = Keyring.parse(
        f"{new_primary_id}:{new_primary_secret}", legacy_secret=None
    )
    assert ring_retired.decrypt(ct_new) == plaintext
    with pytest.raises(UndecryptableError):
        ring_retired.decrypt(ciphertexts_by_key[old_primary_id])


# Independent expected-outcome tables for the workspace x organization x operator
# RBAC matrix: (tenant_role, org_role, is_operator) -> (administers, effective_role)
_RBAC_ROLE_TABLE: dict[tuple[str | None, str | None, bool], tuple[bool, str | None]] = {
    ("admin", "org_admin", True): (True, "admin"),
    ("admin", "org_admin", False): (True, "admin"),
    ("admin", "member", True): (True, "admin"),
    ("admin", "member", False): (True, "admin"),
    ("admin", None, True): (True, "admin"),
    ("admin", None, False): (True, "admin"),
    ("member", "org_admin", True): (True, "admin"),
    ("member", "org_admin", False): (True, "admin"),
    ("member", "member", True): (True, "member"),
    ("member", "member", False): (False, "member"),
    ("member", None, True): (True, "member"),
    ("member", None, False): (False, "member"),
    (None, "org_admin", True): (True, "admin"),
    (None, "org_admin", False): (True, "admin"),
    (None, "member", True): (True, None),
    (None, "member", False): (False, None),
    (None, None, True): (True, None),
    (None, None, False): (False, None),
}


@pytest.mark.property("auth.rbac-matrix-enforced")
@given(
    tenant_role=st.sampled_from(["admin", "member", None]),
    org_role=st.sampled_from(["org_admin", "member", None]),
    is_operator=st.booleans(),
    linked_org_admin=st.booleans(),
    is_default_workspace=st.booleans(),
    is_last_open=st.booleans(),
    target_is_org_admin=st.booleans(),
)
def test_rbac_matrix_enforces_workspace_and_org_permissions(
    tenant_role: str | None,
    org_role: str | None,
    is_operator: bool,
    linked_org_admin: bool,
    is_default_workspace: bool,
    is_last_open: bool,
    target_is_org_admin: bool,
) -> None:
    """Exact positive and negative permission assertions across the full
    workspace (`admin`, `member`, `None`) x organization (`org_admin`,
    `member`, `None`) x operator x `linked_org_admin` matrix against an
    independent specification table."""
    expected_admin, expected_effective = _RBAC_ROLE_TABLE[
        (tenant_role, org_role, is_operator)
    ]
    is_tenant_admin = administers_tenant(
        is_operator=is_operator,
        tenant_role=tenant_role,
        organization_role=org_role,
    )
    assert is_tenant_admin is expected_admin
    assert (
        effective_tenant_role(tenant_role=tenant_role, organization_role=org_role)
        == expected_effective
    )

    # An org admin cannot be modified by workspace admins or operators;
    # non-org-admin members can be modified iff the actor administers the tenant.
    expected_change = expected_admin and not target_is_org_admin
    assert (
        can_change_workspace_member(
            administers=is_tenant_admin,
            member_is_organization_admin=target_is_org_admin,
        )
        is expected_change
    )

    # Workspace deletion requires being a workspace admin OR a linked org admin
    # (independent of org_role on an unlinked workspace), and is forbidden on
    # the default workspace or the last open workspace.
    expected_delete = (
        (tenant_role == "admin" or linked_org_admin)
        and not is_default_workspace
        and not is_last_open
    )
    assert (
        can_delete_workspace(
            tenant_role=tenant_role,
            linked_org_admin=linked_org_admin,
            is_default=is_default_workspace,
            is_last_open=is_last_open,
        )
        is expected_delete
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

    workos.change("sub-alice", workos_org_id, "org_admin")
    workos.change("sub-bob", workos_org_id, "member")
    await mirror.poll_once()
    await mirror.check_once()
    first = await _roles(rls_harness.owner, org_id)
    assert first == {alice: "org_admin", bob: "member"}

    await mirror.poll_once()
    await mirror.check_once()
    await mirror.check_once()
    assert await _roles(rls_harness.owner, org_id) == first

    workos.change("sub-bob", workos_org_id, None)
    await mirror.poll_once()
    after_remove = await _roles(rls_harness.owner, org_id)
    assert after_remove == {alice: "org_admin"}
    await mirror.check_once()
    assert await _roles(rls_harness.owner, org_id) == after_remove
