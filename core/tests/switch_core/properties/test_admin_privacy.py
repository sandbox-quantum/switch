"""Property tests for `authz.admin-privacy-boundary` (`switch_core.authz`).

Verifies across arbitrary principals, owners, visibilities, actions, package
owners, and roles that workspace/organization `is_admin` never grants access
to another person's private resources, package items, visibility controls, or
owned entities — only ownership or deployment `is_operator` does.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.authz import (
    ADMIN_REMOVABLE_KEY_TYPES,
    VISIBILITIES,
    Action,
    Principal,
    admin_by_own_membership,
    administers_tenant,
    can,
    can_change_workspace_member,
    can_delete_api_key,
    can_delete_room_document,
    can_delete_workspace,
    can_manage,
    can_oversee,
    can_read_in_package,
    can_unlink_from_room,
    owns,
    require,
    require_manage,
    require_visibility_change,
    validate_visibility_pair,
)

USER_IDS = st.one_of(st.none(), st.sampled_from(["alice", "bob", "carol"]))
ACTIONS: st.SearchStrategy[Action] = st.sampled_from(["read", "write", "delete"])
VISIBILITY = st.sampled_from(VISIBILITIES)


@dataclass(frozen=True)
class _Entity:
    owner_id: str | None
    read_visibility: str
    write_visibility: str


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    user_id=USER_IDS,
    owner_id=USER_IDS,
    read_vis=VISIBILITY,
    write_vis=VISIBILITY,
    action=ACTIONS,
    package_owner=st.sampled_from(["alice", "bob", "carol"]),
    takes_part=st.booleans(),
    new_read=st.one_of(st.none(), VISIBILITY),
    new_write=st.one_of(st.none(), VISIBILITY),
)
def test_is_admin_never_changes_private_resource_decisions(
    user_id: str | None,
    owner_id: str | None,
    read_vis: str,
    write_vis: str,
    action: Action,
    package_owner: str,
    takes_part: bool,
    new_read: str | None,
    new_write: str | None,
) -> None:
    """For any non-operator (`is_operator=False`), holding `is_admin=True`
    yields the exact same authorization outcome as `is_admin=False` across
    every owned-resource check."""
    member = Principal(user_id, is_admin=False, is_operator=False)
    admin = Principal(user_id, is_admin=True, is_operator=False)
    entity = _Entity(owner_id, read_vis, write_vis)

    assert can(admin, action, entity) == can(member, action, entity)
    assert owns(admin, owner_id) == owns(member, owner_id)
    assert can_manage(admin, owner_id) == can_manage(member, owner_id)
    assert can_read_in_package(admin, entity, package_owner) == can_read_in_package(
        member, entity, package_owner
    )
    assert can_unlink_from_room(admin, takes_part=takes_part) == can_unlink_from_room(
        member, takes_part=takes_part
    )

    member_denied = False
    try:
        require_visibility_change(member, entity, new_read, new_write, "room")
    except PermissionError:
        member_denied = True
    admin_denied = False
    try:
        require_visibility_change(admin, entity, new_read, new_write, "room")
    except PermissionError:
        admin_denied = True
    assert admin_denied == member_denied


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    user_id=USER_IDS,
    owner_id=USER_IDS,
    is_admin=st.booleans(),
    action=ACTIONS,
)
def test_non_owner_non_operator_cannot_access_private_entity(
    user_id: str | None,
    owner_id: str | None,
    is_admin: bool,
    action: Action,
) -> None:
    """A non-operator who does not own a private entity cannot read, write,
    delete, or manage it — and a `None` principal never owns a `None`-owner
    entity."""
    principal = Principal(user_id, is_admin=is_admin, is_operator=False)
    entity = _Entity(owner_id, "private", "private")
    is_owner = owner_id is not None and owner_id == user_id

    assert owns(principal, owner_id) is is_owner
    assert can_manage(principal, owner_id) is is_owner
    assert can(principal, action, entity) is is_owner


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    viewer_id=USER_IDS,
    item_owner=st.sampled_from(["alice", "bob", "carol"]),
    package_owner=st.sampled_from(["alice", "bob", "carol"]),
    is_admin=st.booleans(),
)
def test_package_never_reshares_another_owners_private_item(
    viewer_id: str | None,
    item_owner: str,
    package_owner: str,
    is_admin: bool,
) -> None:
    """A package owned by `package_owner` never exposes a different owner's
    private item to a non-operator viewer who is not the item's owner."""
    if item_owner == package_owner or viewer_id == item_owner:
        return
    viewer = Principal(viewer_id, is_admin=is_admin, is_operator=False)
    private_item = _Entity(item_owner, "private", "private")
    assert not can_read_in_package(viewer, private_item, package_owner)


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    user_id=USER_IDS,
    owner_id=USER_IDS,
    other_owner_id=USER_IDS,
    is_admin=st.booleans(),
    is_operator=st.booleans(),
    read_vis=VISIBILITY,
    write_vis=VISIBILITY,
    action=ACTIONS,
    takes_part=st.booleans(),
    new_read=st.one_of(st.none(), VISIBILITY),
    new_write=st.one_of(st.none(), VISIBILITY),
)
def test_owned_resource_authorization_matches_specification(
    user_id: str | None,
    owner_id: str | None,
    other_owner_id: str | None,
    is_admin: bool,
    is_operator: bool,
    read_vis: str,
    write_vis: str,
    action: Action,
    takes_part: bool,
    new_read: str | None,
    new_write: str | None,
) -> None:
    """Complete model check for `can`, `require`, `owns`, `can_manage`,
    `require_manage`, `can_oversee`, `can_unlink_from_room`,
    `can_delete_room_document`, and `require_visibility_change`."""
    principal = Principal(
        user_id, is_admin=is_admin or is_operator, is_operator=is_operator
    )
    entity = _Entity(owner_id, read_vis, write_vis)
    is_owner = owner_id is not None and owner_id == user_id

    expected_can = (
        is_operator
        or is_owner
        or (action == "read" and read_vis == "public")
        or (action == "write" and write_vis == "public")
    )
    assert can(principal, action, entity) is expected_can
    if expected_can:
        require(principal, action, entity)
    else:
        with pytest.raises(PermissionError):
            require(principal, action, entity)

    assert owns(principal, owner_id) is is_owner

    expected_manage = is_operator or is_owner
    assert can_manage(principal, owner_id) is expected_manage
    if expected_manage:
        require_manage(principal, owner_id)
    else:
        with pytest.raises(PermissionError):
            require_manage(principal, owner_id)

    assert can_oversee(principal, owner_id) is (principal.is_admin or is_owner)
    assert can_unlink_from_room(principal, takes_part=takes_part) is (
        is_operator or takes_part
    )

    expected_del_doc = is_operator or (
        user_id is not None and user_id in (owner_id, other_owner_id)
    )
    assert (
        can_delete_room_document(
            principal, room_owner_id=owner_id, document_owner_id=other_owner_id
        )
        is expected_del_doc
    )

    changes = (new_read is not None and new_read != read_vis) or (
        new_write is not None and new_write != write_vis
    )
    if changes and not expected_manage:
        with pytest.raises(PermissionError, match="Only the reference's owner can"):
            require_visibility_change(
                principal, entity, new_read, new_write, "reference"
            )
    else:
        require_visibility_change(principal, entity, new_read, new_write, "reference")


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    user_id=USER_IDS,
    owner_id=USER_IDS,
    is_admin=st.booleans(),
    is_operator=st.booleans(),
    tenant_role=st.sampled_from([None, "member", "admin", "owner"]),
    organization_role=st.sampled_from([None, "member", "org_admin"]),
    linked_org_admin=st.booleans(),
    is_default=st.booleans(),
    is_last_open=st.booleans(),
    key_type=st.sampled_from(["registration", "agent", "bootstrap", "retired"]),
    an_agent_holds_it=st.booleans(),
)
def test_tenant_admin_workspace_and_api_key_rules(
    user_id: str | None,
    owner_id: str | None,
    is_admin: bool,
    is_operator: bool,
    tenant_role: str | None,
    organization_role: str | None,
    linked_org_admin: bool,
    is_default: bool,
    is_last_open: bool,
    key_type: str,
    an_agent_holds_it: bool,
) -> None:
    """Complete model check for `administers_tenant`,
    `can_change_workspace_member`, `admin_by_own_membership`,
    `can_delete_workspace`, and `can_delete_api_key`."""
    assert administers_tenant(
        is_operator=is_operator,
        tenant_role=tenant_role,
        organization_role=organization_role,
    ) is (is_operator or organization_role == "org_admin" or tenant_role == "admin")

    assert can_change_workspace_member(
        administers=is_admin, member_is_organization_admin=linked_org_admin
    ) is (is_admin and not linked_org_admin)

    own_admin = linked_org_admin or tenant_role == "admin"
    assert (
        admin_by_own_membership(tenant_role, linked_org_admin=linked_org_admin)
        is own_admin
    )
    assert can_delete_workspace(
        tenant_role=tenant_role,
        linked_org_admin=linked_org_admin,
        is_default=is_default,
        is_last_open=is_last_open,
    ) is (own_admin and not is_default and not is_last_open)

    principal = Principal(user_id, is_admin=is_admin, is_operator=is_operator)
    is_owner = owner_id is not None and owner_id == user_id
    expected_del_key = (
        is_owner or (is_admin and key_type in ADMIN_REMOVABLE_KEY_TYPES)
    ) and not an_agent_holds_it
    assert (
        can_delete_api_key(
            principal, owner_id, key_type, an_agent_holds_it=an_agent_holds_it
        )
        is expected_del_key
    )


@pytest.mark.property("authz.admin-privacy-boundary")
@given(
    read=st.sampled_from(["private", "public", "hidden"]),
    write=st.sampled_from(["private", "public", "secret"]),
)
def test_validate_visibility_pair_enforces_enum_and_write_subset_read(
    read: str, write: str
) -> None:
    """`validate_visibility_pair` accepts only valid enum pairs where
    `write == 'public'` implies `read == 'public'`."""
    if read not in VISIBILITIES or write not in VISIBILITIES:
        with pytest.raises(ValueError, match="expected public|private"):
            validate_visibility_pair(read, write)
    elif write == "public" and read != "public":
        with pytest.raises(ValueError, match="read_visibility=public"):
            validate_visibility_pair(read, write)
    else:
        validate_visibility_pair(read, write)
