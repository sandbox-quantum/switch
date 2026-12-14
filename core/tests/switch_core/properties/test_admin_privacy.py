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
    VISIBILITIES,
    Action,
    Principal,
    can,
    can_manage,
    can_read_in_package,
    can_unlink_from_room,
    owns,
    require_visibility_change,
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
