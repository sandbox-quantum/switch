from __future__ import annotations

from types import SimpleNamespace

import pytest

from switch_core.authz import (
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
    can_unlink_from_room,
    owns,
    require,
    require_manage,
    require_visibility_change,
    validate_visibility_pair,
)


def _resource(
    *, owner_id, read_visibility="private", write_visibility="private"
) -> SimpleNamespace:
    return SimpleNamespace(
        owner_id=owner_id,
        read_visibility=read_visibility,
        write_visibility=write_visibility,
    )


ADMIN = Principal("u-admin", is_admin=True, is_operator=False)
OPERATOR = Principal("u-operator", is_admin=True, is_operator=True)
ALICE = Principal("u-alice", is_admin=False, is_operator=False)
ANON = Principal(None, is_admin=False, is_operator=False)


class TestCan:
    def test_the_operator_may_do_anything(self) -> None:
        # Even on a fully private resource owned by someone else.
        res = _resource(owner_id="u-bob")
        assert can(OPERATOR, "read", res)
        assert can(OPERATOR, "write", res)
        assert can(OPERATOR, "delete", res)

    def test_an_admin_is_any_member_on_someone_elses_resource(self) -> None:
        res = _resource(owner_id="u-bob")
        assert not can(ADMIN, "read", res)
        assert not can(ADMIN, "write", res)
        assert not can(ADMIN, "delete", res)
        assert can(ADMIN, "read", _resource(owner_id="u-bob", read_visibility="public"))

    def test_owner_may_do_anything(self) -> None:
        res = _resource(owner_id="u-alice")
        assert can(ALICE, "read", res)
        assert can(ALICE, "write", res)
        assert can(ALICE, "delete", res)

    def test_non_owner_read_follows_read_visibility(self) -> None:
        assert can(ALICE, "read", _resource(owner_id="u-bob", read_visibility="public"))
        assert not can(
            ALICE, "read", _resource(owner_id="u-bob", read_visibility="private")
        )

    def test_non_owner_write_follows_write_visibility(self) -> None:
        res = _resource(
            owner_id="u-bob", read_visibility="public", write_visibility="public"
        )
        assert can(ALICE, "write", res)
        # Publicly readable but write-protected: read yes, write no.
        ro = _resource(
            owner_id="u-bob", read_visibility="public", write_visibility="private"
        )
        assert can(ALICE, "read", ro)
        assert not can(ALICE, "write", ro)

    def test_delete_never_granted_via_visibility(self) -> None:
        # Fully public room, but a non-owner still cannot delete it.
        res = _resource(
            owner_id="u-bob", read_visibility="public", write_visibility="public"
        )
        assert not can(ALICE, "delete", res)

    def test_null_owner_is_not_owned_by_anonymous_principal(self) -> None:
        # The None-guard: a null-owner private resource is not "owned" by a
        # principal whose id is also None.
        res = _resource(owner_id=None, read_visibility="private")
        assert not can(ANON, "read", res)
        # ...but a public null-owner resource is still readable.
        assert can(ANON, "read", _resource(owner_id=None, read_visibility="public"))


class TestRequire:
    def test_passes_silently_when_allowed(self) -> None:
        require(ALICE, "read", _resource(owner_id="u-alice"))

    def test_raises_permission_error_when_denied(self) -> None:
        with pytest.raises(PermissionError):
            require(ALICE, "write", _resource(owner_id="u-bob"))


class TestCanManage:
    def test_owner_may_manage(self) -> None:
        assert can_manage(ALICE, "u-alice")

    def test_the_operator_may_manage_anything(self) -> None:
        assert can_manage(OPERATOR, "u-bob")
        assert can_manage(OPERATOR, None)

    def test_an_admin_may_not_manage_someone_elses(self) -> None:
        assert not can_manage(ADMIN, "u-bob")
        assert not can_manage(ADMIN, None)

    def test_non_owner_may_not_manage(self) -> None:
        assert not can_manage(ALICE, "u-bob")

    def test_null_owner_not_managed_by_anonymous(self) -> None:
        assert not can_manage(ANON, None)

    def test_require_manage_raises_when_denied(self) -> None:
        with pytest.raises(PermissionError):
            require_manage(ALICE, "u-bob")
        require_manage(ALICE, "u-alice")  # owner — no raise


class TestCanOversee:
    def test_the_owner_and_admins_may(self) -> None:
        assert can_oversee(ALICE, "u-alice")
        assert can_oversee(ADMIN, "u-bob")
        assert can_oversee(OPERATOR, "u-bob")

    def test_anyone_else_may_not(self) -> None:
        assert not can_oversee(ALICE, "u-bob")
        assert not can_oversee(ANON, None)


class TestAdministersTenant:
    """`administers_tenant` is the one function allowed to turn a role into
    the admin bit (`authz.py` module docstring) — the operator bypass and the
    per-tenant `admin` membership role, combined."""

    def test_operator_administers_regardless_of_tenant_role(self) -> None:
        assert administers_tenant(
            is_operator=True, tenant_role=None, organization_role=None
        )
        assert administers_tenant(
            is_operator=True, tenant_role="member", organization_role=None
        )

    def test_admin_membership_administers(self) -> None:
        assert administers_tenant(
            is_operator=False, tenant_role="admin", organization_role=None
        )

    def test_owner_is_no_longer_an_admin_role(self) -> None:
        """`owner` merged into `admin`; a stray `owner` string must not
        grant anything."""
        assert not administers_tenant(
            is_operator=False, tenant_role="owner", organization_role=None
        )

    def test_plain_member_does_not_administer(self) -> None:
        assert not administers_tenant(
            is_operator=False, tenant_role="member", organization_role=None
        )

    def test_no_membership_does_not_administer(self) -> None:
        assert not administers_tenant(
            is_operator=False, tenant_role=None, organization_role=None
        )

    def test_organization_admin_administers_every_workspace_of_it(self) -> None:
        for tenant_role in (None, "member", "admin"):
            assert administers_tenant(
                is_operator=False,
                tenant_role=tenant_role,
                organization_role="org_admin",
            )

    def test_organization_member_is_no_more_than_their_workspace_role(self) -> None:
        assert not administers_tenant(
            is_operator=False, tenant_role="member", organization_role="member"
        )
        assert administers_tenant(
            is_operator=False, tenant_role="admin", organization_role="member"
        )


class TestCanUnlinkFromRoom:
    def test_those_taking_part_and_the_operator_may(self) -> None:
        assert can_unlink_from_room(ALICE, takes_part=True)
        assert can_unlink_from_room(OPERATOR, takes_part=False)

    def test_anyone_else_may_not(self) -> None:
        assert not can_unlink_from_room(ALICE, takes_part=False)
        assert not can_unlink_from_room(ADMIN, takes_part=False)
        assert not can_unlink_from_room(ANON, takes_part=False)


class TestCanDeleteRoomDocument:
    def test_its_creator_the_room_owner_and_the_operator_may(self) -> None:
        assert can_delete_room_document(
            ALICE, room_owner_id="u-bob", document_owner_id="u-alice"
        )
        assert can_delete_room_document(
            ALICE, room_owner_id="u-alice", document_owner_id="u-bob"
        )
        assert can_delete_room_document(
            OPERATOR, room_owner_id="u-bob", document_owner_id="u-carol"
        )

    def test_anyone_else_may_not(self) -> None:
        assert not can_delete_room_document(
            ALICE, room_owner_id="u-bob", document_owner_id="u-carol"
        )
        assert not can_delete_room_document(
            ADMIN, room_owner_id="u-bob", document_owner_id="u-carol"
        )

    def test_a_missing_owner_matches_nobody(self) -> None:
        # The None-guard is load-bearing, as in `can`: an unowned document
        # in an unowned room is not "owned" by a principal with no id.
        assert not can_delete_room_document(
            ANON, room_owner_id=None, document_owner_id=None
        )


class TestValidateVisibilityPair:
    @pytest.mark.parametrize(
        "read,write",
        [("private", "private"), ("public", "private"), ("public", "public")],
    )
    def test_accepts_valid_pairs(self, read: str, write: str) -> None:
        validate_visibility_pair(read, write)

    def test_rejects_writable_but_unreadable(self) -> None:
        with pytest.raises(ValueError, match="read_visibility=public"):
            validate_visibility_pair("private", "public")

    @pytest.mark.parametrize(
        "read,write",
        [("hidden", "private"), ("public", "secret")],
    )
    def test_rejects_invalid_enum(self, read: str, write: str) -> None:
        with pytest.raises(ValueError, match="expected public|private"):
            validate_visibility_pair(read, write)


class TestRequireVisibilityChange:
    """Changing who may see or edit a resource is its owner's or the
    operator's, like a room's; write access alone does not reach it, and nor
    does administering the workspace."""

    def _open(self) -> SimpleNamespace:
        return _resource(
            owner_id="u-owner", read_visibility="public", write_visibility="public"
        )

    def test_a_writer_may_not_change_visibility(self) -> None:
        with pytest.raises(PermissionError, match="Only the reference's owner can"):
            require_visibility_change(ALICE, self._open(), "private", None, "reference")
        with pytest.raises(PermissionError):
            require_visibility_change(ALICE, self._open(), None, "private", "package")

    def test_a_writer_may_send_the_current_visibility_back(self) -> None:
        require_visibility_change(ALICE, self._open(), "public", "public", "reference")
        require_visibility_change(ALICE, self._open(), None, None, "reference")

    def test_the_owner_and_the_operator_may_change_it(self) -> None:
        owner = Principal("u-owner", is_admin=False, is_operator=False)
        require_visibility_change(owner, self._open(), "private", "private", "package")
        require_visibility_change(
            OPERATOR, self._open(), "private", "private", "package"
        )

    def test_an_admin_may_not(self) -> None:
        with pytest.raises(PermissionError):
            require_visibility_change(
                ADMIN, self._open(), "private", "private", "package"
            )


class TestOwns:
    def test_only_the_owner_owns_it_whatever_their_role(self) -> None:
        assert owns(ALICE, "u-alice")
        assert not owns(ADMIN, "u-alice")

    def test_a_missing_owner_matches_nobody(self) -> None:
        assert not owns(ANON, None)


class TestCanChangeWorkspaceMember:
    def test_an_admin_may_change_a_member_themselves_included(self) -> None:
        assert can_change_workspace_member(
            administers=True, member_is_organization_admin=False
        )

    def test_a_member_may_not(self) -> None:
        assert not can_change_workspace_member(
            administers=False, member_is_organization_admin=False
        )

    def test_nobody_may_change_an_organization_admins_row_here(self) -> None:
        assert not can_change_workspace_member(
            administers=True, member_is_organization_admin=True
        )


class TestAdminByOwnMembership:
    def test_only_an_admin_membership_is(self) -> None:
        assert admin_by_own_membership("admin", linked_org_admin=False)
        assert not admin_by_own_membership("member", linked_org_admin=False)
        assert not admin_by_own_membership(None, linked_org_admin=False)

    @pytest.mark.parametrize("tenant_role", ["member", None])
    def test_a_linked_organizations_org_admin_is(self, tenant_role: str | None) -> None:
        assert admin_by_own_membership(tenant_role, linked_org_admin=True)


def _can_delete(
    tenant_role: str | None,
    *,
    linked_org_admin: bool = False,
    is_default: bool = False,
    is_last_open: bool = False,
) -> bool:
    return can_delete_workspace(
        tenant_role=tenant_role,
        linked_org_admin=linked_org_admin,
        is_default=is_default,
        is_last_open=is_last_open,
    )


class TestCanDeleteWorkspace:
    def test_an_admin_member_may_delete_it(self) -> None:
        assert _can_delete("admin")

    @pytest.mark.parametrize("tenant_role", ["member", None])
    def test_no_one_else_may_whatever_else_they_administer(
        self, tenant_role: str | None
    ) -> None:
        # An organization admin, or the operator, holds no admin row here.
        assert not _can_delete(tenant_role)

    def test_a_linked_organizations_org_admin_may(self) -> None:
        assert _can_delete("member", linked_org_admin=True)

    def test_nobody_may_delete_the_default_workspace(self) -> None:
        assert not _can_delete("admin", is_default=True)

    def test_nobody_may_delete_a_linked_organizations_last_open_one(self) -> None:
        assert not _can_delete("admin", linked_org_admin=True, is_last_open=True)


class TestCanDeleteApiKey:
    @pytest.mark.parametrize("key_type", ["registration", "agent", "bootstrap"])
    def test_the_owner_may_delete_their_own_key(self, key_type: str) -> None:
        assert can_delete_api_key(ALICE, "u-alice", key_type, an_agent_holds_it=False)

    @pytest.mark.parametrize("key_type", ["agent", "retired"])
    def test_not_one_an_agent_still_holds(self, key_type: str) -> None:
        assert not can_delete_api_key(
            ALICE, "u-alice", key_type, an_agent_holds_it=True
        )
        assert not can_delete_api_key(
            ADMIN, "u-alice", key_type, an_agent_holds_it=True
        )

    @pytest.mark.parametrize("key_type", ["registration", "retired"])
    def test_an_admin_may_delete_anyones_key_for_adding_agents(
        self, key_type: str
    ) -> None:
        assert can_delete_api_key(ADMIN, "u-alice", key_type, an_agent_holds_it=False)

    @pytest.mark.parametrize("key_type", ["agent", "bootstrap"])
    def test_not_someone_elses_agent_or_bootstrap_key_even_as_an_admin(
        self, key_type: str
    ) -> None:
        assert not can_delete_api_key(
            ADMIN, "u-alice", key_type, an_agent_holds_it=False
        )

    def test_not_someone_elses_as_a_member(self) -> None:
        assert not can_delete_api_key(
            Principal("u-bob", is_admin=False, is_operator=False),
            "u-alice",
            "registration",
            an_agent_holds_it=False,
        )
