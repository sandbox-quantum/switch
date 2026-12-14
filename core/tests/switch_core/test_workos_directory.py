"""The WorkOS directory reads a person's memberships at sign-in, against a
stand-in for the WorkOS API."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from switch_core.members_service import MembersService
from switch_core.organization_directory import (
    NO_DIRECTORY_CHANGE,
    NOT_IN_A_DIRECTORY,
    DirectoryMembership,
    DirectoryOrganization,
    DirectoryRefusal,
    DirectorySignInRequired,
    DirectoryUnavailable,
    LocalDirectory,
    MemberChange,
)
from switch_core.outbound import OutboundHostUnresolved, OutboundURLRefused
from switch_core.workos_directory import (
    REMOVED_FROM_ORGANIZATION,
    EventCursorRejected,
    WorkOSDirectory,
    WorkOSRefused,
    applicable_customer_id,
    customer_id_of,
)

API = "https://workos.example.test"
KEY = "sk_test_example"

_ANY_TIME = datetime(2026, 11, 2, tzinfo=UTC)


class _WorkOS:
    """Answers the two reads the directory makes, from `organizations` (id ->
    metadata) and `memberships` (organization id, role), a page of `page` at
    a time."""

    def __init__(
        self,
        organizations: dict[str, dict],
        memberships: list[tuple[str, str]],
        *,
        page: int = 100,
    ) -> None:
        self.organizations = organizations
        self.memberships = memberships
        self.page = page
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        path = request.url.path
        if path == "/user_management/organization_memberships":
            assert request.url.params["user_id"] == "user_EXAMPLE"
            assert request.url.params["statuses"] == "active"
            start = int(request.url.params.get("after") or 0)
            chunk = self.memberships[start : start + self.page]
            after = start + self.page
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": f"om_{organization_id}",
                            "organization_id": organization_id,
                            "role": {"slug": role},
                            "status": "active",
                        }
                        for organization_id, role in chunk
                    ],
                    "list_metadata": {
                        "after": str(after) if after < len(self.memberships) else None
                    },
                },
            )
        if path.startswith("/organizations/"):
            organization_id = path.removeprefix("/organizations/")
            return httpx.Response(
                200,
                json={
                    "id": organization_id,
                    "name": "Example",
                    "metadata": self.organizations[organization_id],
                },
            )
        return httpx.Response(404)


ISSUER = "https://sign-in.example.test"


async def _no_creator_token() -> str:
    raise AssertionError("an organization Switch keeps itself asked for a token")


def _directory(handler) -> WorkOSDirectory:
    return WorkOSDirectory(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        KEY,
        API,
        ISSUER,
        None,
    )


class TestMembershipsAtSignIn:
    async def test_one_membership_per_organization_in_switchs_roles(self) -> None:
        """Every organization is answered by its WorkOS id, whatever its
        metadata says: which ones a Switch organization follows is Switch's
        own record, not anything WorkOS holds."""
        workos = _WorkOS(
            organizations={},
            memberships=[
                ("org_root", "member"),
                ("org_child", "org_admin"),
                ("org_other", "editor"),
            ],
        )

        memberships = await _directory(workos).memberships_at_sign_in("user_EXAMPLE")

        assert memberships == [
            DirectoryMembership(workos_organization_id="org_root", role="member"),
            DirectoryMembership(workos_organization_id="org_child", role="org_admin"),
            DirectoryMembership(workos_organization_id="org_other", role="member"),
        ]
        assert all(
            not request.url.path.startswith("/organizations/")
            for request in workos.requests
        )

    async def test_every_page_is_read(self) -> None:
        workos = _WorkOS(
            organizations={},
            memberships=[(f"org_{i}", "member") for i in range(5)],
            page=2,
        )

        memberships = await _directory(workos).memberships_at_sign_in("user_EXAMPLE")

        assert [membership.workos_organization_id for membership in memberships] == [
            f"org_{i}" for i in range(5)
        ]

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(500),
            httpx.Response(401),
            httpx.Response(200, json={"data": "not a list"}),
            httpx.Response(200, content=json.dumps([1, 2])),
            httpx.Response(200, content=b"<html>not JSON</html>"),
            httpx.Response(200, json={"data": [], "list_metadata": "not a dict"}),
            httpx.Response(200, json={"data": ["not a dict"]}),
            httpx.Response(
                200,
                json={"data": [{"organization_id": "org_a", "role": "org_admin"}]},
            ),
            httpx.Response(
                200, json={"data": [], "list_metadata": {"after": {"not": "text"}}}
            ),
        ],
    )
    async def test_an_answer_switch_cannot_use_is_unavailable(
        self, answer: httpx.Response
    ) -> None:
        with pytest.raises(DirectoryUnavailable):
            await _directory(lambda request: answer).memberships_at_sign_in(
                "user_EXAMPLE"
            )

    async def test_an_unreachable_workos_is_unavailable(self) -> None:
        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with pytest.raises(DirectoryUnavailable, match="ConnectError"):
            await _directory(unreachable).memberships_at_sign_in("user_EXAMPLE")


class TestWhatAnOperatorLinks:
    async def test_an_organization_is_read_by_its_id(self) -> None:
        workos = _WorkOS(
            organizations={"org_a": {"tenant_id": "ten_a"}}, memberships=[]
        )

        organization = await _directory(workos).organization("org_a")

        assert customer_id_of(organization) == "ten_a"

    async def test_users_are_found_by_address(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/user_management/users"
            assert request.url.params["email"] == "person@example.test"
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "user_A", "email": "person@example.test"}],
                    "list_metadata": {"after": None},
                },
            )

        users = await _directory(handler).users_with_email("person@example.test")

        assert [user["id"] for user in users] == ["user_A"]


_TENANT = "ten_00000000-0000-0000-0000-00000000000a"


class TestTheCustomerSwitchLinksBy:
    """Switch links a WorkOS organization only when its `external_id` is a
    tenant id and equals its `metadata.tenant_id`."""

    @pytest.mark.parametrize(
        ("external_id", "tenant_id", "expected"),
        [
            (_TENANT, _TENANT, _TENANT),
            (_TENANT.upper(), _TENANT, _TENANT),
            (_TENANT, _TENANT.upper(), _TENANT),
            (_TENANT, "ten_00000000-0000-0000-0000-000000000002", None),
            ("ten_example", "ten_example", None),
            (
                "00000000-0000-0000-0000-000000000001",
                "00000000-0000-0000-0000-000000000001",
                None,
            ),
            (f"{_TENANT}x", f"{_TENANT}x", None),
            (None, _TENANT, None),
            (_TENANT, None, None),
        ],
        ids=[
            "match",
            "external_id_in_capitals",
            "tenant_id_in_capitals",
            "mismatch",
            "not_a_uuid",
            "no_prefix",
            "trailing_characters",
            "no_external_id",
            "no_tenant_id",
        ],
    )
    def test_only_a_tenant_id_both_fields_agree_on(
        self, external_id: str | None, tenant_id: str | None, expected: str | None
    ) -> None:
        organization: dict[str, object] = {
            "id": "org_a",
            "metadata": {} if tenant_id is None else {"tenant_id": tenant_id},
        }
        if external_id is not None:
            organization["external_id"] = external_id
        assert applicable_customer_id(organization) == expected


def _organization_answer(body: dict[str, object]):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/organizations/org_a"
        return httpx.Response(200, json={"id": "org_a", **body})

    return handler


class TestWhatSignInLinks:
    async def test_an_applicable_organization_is_linked_by_its_customer_and_name(
        self,
    ) -> None:
        directory = _directory(
            _organization_answer(
                {
                    "name": "Acme",
                    "external_id": _TENANT.upper(),
                    "metadata": {"tenant_id": _TENANT},
                }
            )
        )
        assert await directory.linkable_organization("org_a") == DirectoryOrganization(
            workos_organization_id="org_a", customer_id=_TENANT, name="Acme"
        )

    async def test_one_that_is_not_applicable_is_none(self) -> None:
        directory = _directory(
            _organization_answer({"name": "Acme", "metadata": {"tenant_id": _TENANT}})
        )
        assert await directory.linkable_organization("org_a") is None

    async def test_one_with_no_name_is_unavailable(self) -> None:
        directory = _directory(
            _organization_answer(
                {"external_id": _TENANT, "metadata": {"tenant_id": _TENANT}}
            )
        )
        with pytest.raises(DirectoryUnavailable):
            await directory.linkable_organization("org_a")

    async def test_workos_failing_is_unavailable(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))
        with pytest.raises(DirectoryUnavailable):
            await directory.linkable_organization("org_a")


class TestChangesFromSwitch:
    """Without a members service, changes from Switch to a linked
    organization that grant are refused, and an organization nobody linked
    stays Switch's own."""

    async def test_a_linked_organization_refuses_those_that_grant(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))
        linked = SimpleNamespace(workos_organization_id="org_a")

        for change in (
            directory.join(linked, "u", "member"),  # type: ignore[arg-type]
            directory.prepare_change(linked, "user_u", "org_admin", _no_token),  # type: ignore[arg-type]
        ):
            with pytest.raises(DirectoryRefusal):
                await change

    async def test_a_linked_organization_lets_switch_take_away(self) -> None:
        """So an Org Admin can end in Switch what WorkOS has ended; a sign-in
        brings back whatever WorkOS still grants."""
        directory = _directory(lambda request: httpx.Response(500))
        linked = SimpleNamespace(workos_organization_id="org_a")

        for role in ("member", None):
            assert (
                await directory.prepare_change(linked, "user_u", role, _no_token)  # type: ignore[arg-type]
                == NO_DIRECTORY_CHANGE
            )

    def test_it_keeps_the_members_of_a_linked_organization_only(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))

        assert directory.keeps_members_of(
            SimpleNamespace(workos_organization_id="org_a")  # type: ignore[arg-type]
        )
        assert not directory.keeps_members_of(
            SimpleNamespace(workos_organization_id=None)  # type: ignore[arg-type]
        )

    async def test_an_organization_switch_keeps_itself_needs_nothing(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))
        local = SimpleNamespace(workos_organization_id=None)

        await directory.join(local, "u", "member")  # type: ignore[arg-type]
        await directory.set_role(local, "u", "org_admin", NO_DIRECTORY_CHANGE)  # type: ignore[arg-type]
        await directory.remove(local, "u", NO_DIRECTORY_CHANGE)  # type: ignore[arg-type]

    async def test_a_new_organization_is_switchs_own_until_linked(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))

        created = await directory.create_organization(
            SimpleNamespace(),  # type: ignore[arg-type]
            "Example",
            _no_creator_token,
        )

        assert created == NOT_IN_A_DIRECTORY
        await directory.discard_organization(created)


def _with_members(
    listed: dict[str, tuple[str, str]], changes: list[tuple[str, str, object]]
) -> WorkOSDirectory:
    """A directory over a WorkOS organization `org_a` listing `listed` (WorkOS
    user -> (membership id, WorkOS role)), whose members service records each
    change as (method, membership id, body)."""

    def workos(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user_management/organization_memberships"
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        assert request.url.params["organization_id"] == "org_a"
        subject = request.url.params["user_id"]
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": listed[subject][0],
                        "user_id": subject,
                        "organization_id": "org_a",
                        "role": {"slug": listed[subject][1]},
                    }
                ]
                if subject in listed
                else [],
                "list_metadata": {"after": None},
            },
        )

    def members_service(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        changes.append((request.method, request.url.path.rsplit("/", 1)[1], body))
        return httpx.Response(200, json={})

    return WorkOSDirectory(
        httpx.AsyncClient(transport=httpx.MockTransport(workos)),
        KEY,
        API,
        ISSUER,
        MembersService(
            httpx.AsyncClient(transport=httpx.MockTransport(members_service)),
            "https://members.example.test",
        ),
    )


LINKED = SimpleNamespace(workos_organization_id="org_a")
TOKEN = "admin-token"


async def _admin_token(workos_organization_id: str) -> str:
    assert workos_organization_id == "org_a"
    return TOKEN


async def _no_token(workos_organization_id: str) -> str:
    raise AssertionError("a change WorkOS needs nothing for asked for a token")


async def _change(
    directory: WorkOSDirectory, subject: str | None, role: str | None
) -> None:
    """Prepare the change and make it, as a route does."""
    change = await directory.prepare_change(LINKED, subject, role, _admin_token)  # type: ignore[arg-type]
    if role is None:
        await directory.remove(LINKED, "bob", change)  # type: ignore[arg-type]
    else:
        await directory.set_role(LINKED, "bob", role, change)  # type: ignore[arg-type]


class TestChangesThroughTheMembersService:
    async def test_a_change_workos_needs_waits_for_the_admins_token(self) -> None:
        directory = _with_members({"user_bob": ("om_bob", "viewer")}, [])

        with pytest.raises(DirectorySignInRequired):
            await directory.prepare_change(LINKED, "user_bob", "org_admin", None)  # type: ignore[arg-type]
        assert await directory.prepare_change(
            LINKED,  # type: ignore[arg-type]
            "user_bob",
            "org_admin",
            _admin_token,
        ) == MemberChange(access_token=TOKEN, membership_id="om_bob")
        assert directory.sends_changes_for(LINKED)  # type: ignore[arg-type]

    async def test_the_admins_sign_in_failing_is_raised_as_it_is(self) -> None:
        directory = _with_members({"user_bob": ("om_bob", "viewer")}, [])

        async def ended(workos_organization_id: str) -> str:
            raise DirectorySignInRequired("Your sign-in has ended.")

        with pytest.raises(DirectorySignInRequired, match="has ended"):
            await directory.prepare_change(LINKED, "user_bob", "org_admin", ended)  # type: ignore[arg-type]

    async def test_an_organization_nobody_linked_needs_nothing(self) -> None:
        directory = _with_members({}, [])

        assert (
            await directory.prepare_change(
                SimpleNamespace(workos_organization_id=None),  # type: ignore[arg-type]
                "user_bob",
                "org_admin",
                _no_token,
            )
            == NO_DIRECTORY_CHANGE
        )

    def test_without_the_service_changes_are_not_sent(self) -> None:
        directory = _directory(lambda request: httpx.Response(500))

        assert not directory.sends_changes_for(LINKED)  # type: ignore[arg-type]

    async def test_org_admin_is_org_admin_and_an_org_admin_made_member_is_viewer(
        self,
    ) -> None:
        changes: list[tuple[str, str, object]] = []

        await _change(
            _with_members({"user_bob": ("om_bob", "viewer")}, changes),
            "user_bob",
            "org_admin",
        )
        await _change(
            _with_members({"user_bob": ("om_bob", "org_admin")}, changes),
            "user_bob",
            "member",
        )

        assert changes == [
            ("PATCH", "om_bob", {"role": "org_admin"}),
            ("PATCH", "om_bob", {"role": "viewer"}),
        ]

    async def test_a_role_workos_already_has_is_not_sent_and_needs_no_token(
        self,
    ) -> None:
        """Someone `editor` in WorkOS for another product keeps that role when
        Switch makes them a Member."""
        for listed_as, role in (("org_admin", "org_admin"), ("editor", "member")):
            directory = _with_members({"user_bob": ("om_bob", listed_as)}, [])

            assert (
                await directory.prepare_change(LINKED, "user_bob", role, _no_token)  # type: ignore[arg-type]
                == NO_DIRECTORY_CHANGE
            )

    async def test_a_removal_removes_their_membership(self) -> None:
        changes: list[tuple[str, str, object]] = []

        await _change(
            _with_members({"user_bob": ("om_bob", "editor")}, changes),
            "user_bob",
            None,
        )

        assert changes == [("DELETE", "om_bob", None)]

    async def test_taking_away_what_workos_has_ended_needs_nothing(self) -> None:
        directory = _with_members({}, [])

        for role in ("member", None):
            assert (
                await directory.prepare_change(LINKED, "user_bob", role, _no_token)  # type: ignore[arg-type]
                == NO_DIRECTORY_CHANGE
            )

    async def test_someone_with_no_workos_identity_is_in_no_workos_organization(
        self,
    ) -> None:
        directory = _with_members({}, [])

        for role in ("member", None):
            assert (
                await directory.prepare_change(LINKED, None, role, _no_token)  # type: ignore[arg-type]
                == NO_DIRECTORY_CHANGE
            )
        with pytest.raises(DirectoryRefusal, match="add them there first"):
            await directory.prepare_change(LINKED, None, "org_admin", _no_token)  # type: ignore[arg-type]

    async def test_someone_workos_does_not_list_cannot_be_made_org_admin(
        self,
    ) -> None:
        directory = _with_members({}, [])

        with pytest.raises(DirectoryRefusal, match="add them there first"):
            await directory.prepare_change(LINKED, "user_bob", "org_admin", _no_token)  # type: ignore[arg-type]

    async def test_joining_without_the_organizations_invitation_is_refused(
        self,
    ) -> None:
        directory = _with_members({}, [])

        with pytest.raises(
            DirectoryRefusal,
            match="Accept the email invitation to this organization first.",
        ):
            await directory.join(LINKED, "bob", "member")  # type: ignore[arg-type]


class TestReachingWorkOS:
    @pytest.mark.parametrize(
        ("refusal", "said"),
        [
            (
                OutboundHostUnresolved("api.example.test does not resolve"),
                "its host does not resolve",
            ),
            (
                OutboundURLRefused("api.example.test resolves to 10.0.0.1"),
                "its address is refused",
            ),
        ],
    )
    async def test_an_address_switch_will_not_reach_is_unavailable(
        self, refusal: OutboundURLRefused, said: str
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise refusal

        with pytest.raises(DirectoryUnavailable, match=said):
            await _directory(handler).organization("org_1")


class TestWhatTheMirrorReads:
    async def test_events_are_asked_for_by_type_from_the_cursor_oldest_first(
        self,
    ) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "event_1",
                            "event": "organization_membership.created",
                            "data": {"user_id": "user_A", "organization_id": "org_a"},
                        }
                    ],
                    "list_metadata": {"after": None},
                },
            )

        directory = _directory(handler)
        types = ("organization_membership.created", "organization.deleted")

        first = await directory.events(
            types,
            after=None,
            range_start=datetime(2026, 11, 2, 1, 2, 3, 456789, tzinfo=UTC),
        )
        await directory.events(types, after="event_1", range_start=_ANY_TIME)

        assert [event["id"] for event in first] == ["event_1"]
        assert seen[0].url.path == "/events"
        assert seen[0].url.params.get_list("events") == list(types)
        assert seen[0].url.params["order"] == "asc"
        assert seen[0].url.params["range_start"] == "2026-11-02T01:02:03.456Z"
        assert "after" not in seen[0].url.params
        assert seen[1].url.params["after"] == "event_1"
        assert "range_start" not in seen[1].url.params

    async def test_a_time_with_no_timezone_is_refused_before_asking(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"data": [], "list_metadata": {}})

        with pytest.raises(ValueError, match="no timezone"):
            await _directory(handler).events(
                ("organization.deleted",),
                after=None,
                range_start=datetime(2026, 11, 2),
            )
        assert seen == []

    async def test_a_page_switch_cannot_read_is_unavailable(self) -> None:
        directory = _directory(
            lambda request: httpx.Response(200, json={"data": ["not an event"]})
        )

        with pytest.raises(DirectoryUnavailable):
            await directory.events(
                ("organization.deleted",), after=None, range_start=_ANY_TIME
            )

    async def test_an_event_is_handed_back_as_sent_for_the_caller_to_judge(
        self,
    ) -> None:
        directory = _directory(
            lambda request: httpx.Response(200, json={"data": [{"id": "event_1"}]})
        )

        assert await directory.events(
            ("organization.deleted",), after=None, range_start=_ANY_TIME
        ) == [{"id": "event_1"}]

    @pytest.mark.parametrize("status", [400, 404, 422])
    async def test_a_refused_cursor_says_so(self, status: int) -> None:
        directory = _directory(
            lambda request: httpx.Response(
                status,
                json={
                    "code": "invalid_request_parameters",
                    "errors": [{"field": "after", "code": "not_found"}],
                },
            )
        )

        with pytest.raises(EventCursorRejected):
            await directory.events(
                ("organization.deleted",), after="event_old", range_start=_ANY_TIME
            )

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (401, {"message": "Unauthorized"}),
            (
                400,
                {
                    "code": "invalid_request_parameters",
                    "errors": [{"field": "events", "code": "invalid_enum_value"}],
                },
            ),
        ],
    )
    async def test_other_refusals_are_not_the_cursor_and_say_what_they_were(
        self, status: int, body: dict
    ) -> None:
        """A refusal of the request itself would come back however far the
        events were read from: starting again from now would not cure it."""
        directory = _directory(lambda request: httpx.Response(status, json=body))

        with pytest.raises(DirectoryUnavailable) as refused:
            await directory.events(
                ("organization.deleted",), after="event_1", range_start=_ANY_TIME
            )
        assert not isinstance(refused.value, EventCursorRejected)
        assert str(status) in refused.value.message
        assert (
            next(iter(body.values())) if status == 401 else "invalid_enum_value"
        ) in refused.value.message

    async def test_one_membership_is_read_as_it_is_now(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["user_id"] == "user_A"
            assert request.url.params["organization_id"] == "org_a"
            assert request.url.params["statuses"] == "active"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "om_A",
                            "organization_id": "org_a",
                            "role": {"slug": "org_admin"},
                        }
                    ]
                },
            )

        assert (
            await _directory(handler).membership_role("user_A", "org_a") == "org_admin"
        )

    async def test_no_membership_is_none(self) -> None:
        directory = _directory(lambda request: httpx.Response(200, json={"data": []}))

        assert await directory.membership_role("user_A", "org_a") is None

    async def test_an_organizations_members_are_read_by_user(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["organization_id"] == "org_a"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "user_id": "user_A",
                            "organization_id": "org_a",
                            "role": {"slug": "org_admin"},
                        },
                        {
                            "user_id": "user_B",
                            "organization_id": "org_a",
                            "role": {"slug": "editor"},
                        },
                    ]
                },
            )

        assert await _directory(handler).organization_members("org_a") == {
            "user_A": "org_admin",
            "user_B": "member",
        }


class TestReadingAUserById:
    async def test_a_user_this_environment_has_is_read(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/user_management/users/user_A"
            return httpx.Response(200, json={"id": "user_A", "email": "a@example.test"})

        assert await _directory(handler).user("user_A") == {
            "id": "user_A",
            "email": "a@example.test",
        }

    @pytest.mark.parametrize("status", [400, 404, 422])
    async def test_one_it_does_not_have_is_none(self, status: int) -> None:
        assert (
            await _directory(lambda request: httpx.Response(status)).user("x") is None
        )

    @pytest.mark.parametrize("status", [429, 500, 503])
    async def test_workos_failing_stops_the_run(self, status: int) -> None:
        with pytest.raises(DirectoryUnavailable):
            await _directory(lambda request: httpx.Response(status)).user("user_A")


def _unrecognized(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "switch_core.workos_directory" and r.levelno == logging.WARNING
    ]


class TestUnrecognizedRoles:
    async def test_are_members_at_sign_in_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        workos = _WorkOS(
            organizations={},
            memberships=[
                ("org_a", "viewer"),
                ("org_b", "auditor"),
                ("org_c", "contractor"),
            ],
        )

        memberships = await _directory(workos).memberships_at_sign_in("user_EXAMPLE")

        assert [m.role for m in memberships] == ["member", "member", "member"]
        records = _unrecognized(caplog)
        assert len(records) == 2
        assert "om_org_b" in records[0].getMessage()
        assert "'auditor'" in records[0].getMessage()
        assert "om_org_c" in records[1].getMessage()
        assert "'contractor'" in records[1].getMessage()

    async def test_expected_roles_are_not_reported(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        workos = _WorkOS(
            organizations={},
            memberships=[
                ("org_a", "org_admin"),
                ("org_b", "admin"),
                ("org_c", "editor"),
                ("org_d", "viewer"),
            ],
        )

        await _directory(workos).memberships_at_sign_in("user_EXAMPLE")

        assert _unrecognized(caplog) == []

    async def test_are_members_through_membership_role_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "om_A",
                            "organization_id": "org_a",
                            "role": {"slug": "auditor"},
                        }
                    ]
                },
            )

        assert await _directory(handler).membership_role("user_A", "org_a") == "member"
        [record] = _unrecognized(caplog)
        assert "om_A" in record.getMessage()
        assert "org_a" in record.getMessage()
        assert "'auditor'" in record.getMessage()


class TestCreatingThroughTheMembersService:
    """The customer's account is created with the creator's own token, then
    read back with the API key for what Switch keeps of it."""

    def _directory(self, created: list[tuple[str, object]]) -> WorkOSDirectory:
        def workos(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/organizations/org_NEW"
            assert request.headers["Authorization"] == f"Bearer {KEY}"
            return httpx.Response(
                200,
                json={
                    "id": "org_NEW",
                    "name": "Acme Made Before",
                    "metadata": {"tenant_id": "ten_EXAMPLE"},
                },
            )

        def members_service(request: httpx.Request) -> httpx.Response:
            created.append(
                (request.headers["Authorization"], json.loads(request.content))
            )
            return httpx.Response(201, json={"org_id": "org_NEW"})

        return WorkOSDirectory(
            httpx.AsyncClient(transport=httpx.MockTransport(workos)),
            KEY,
            API,
            ISSUER,
            MembersService(
                httpx.AsyncClient(transport=httpx.MockTransport(members_service)),
                "https://members.example.test",
            ),
        )

    async def test_it_keeps_the_accounts_name_and_customer(self) -> None:
        created: list[tuple[str, object]] = []

        async def creator_token() -> str:
            return "creator-token"

        recorded = await self._directory(created).create_organization(
            SimpleNamespace(),  # type: ignore[arg-type]
            "Acme",
            creator_token,
        )

        assert created == [("Bearer creator-token", {"name": "Acme"})]
        assert recorded == DirectoryOrganization(
            workos_organization_id="org_NEW",
            customer_id="ten_EXAMPLE",
            name="Acme Made Before",
        )

    async def test_the_creators_sign_in_failing_is_raised_as_it_is(self) -> None:
        created: list[tuple[str, object]] = []

        async def ended() -> str:
            raise DirectorySignInRequired("Your sign-in has ended.")

        with pytest.raises(DirectorySignInRequired):
            await self._directory(created).create_organization(
                SimpleNamespace(),  # type: ignore[arg-type]
                "Acme",
                ended,
            )
        assert created == []

    async def test_nothing_is_taken_back_from_workos(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        await self._directory([]).discard_organization(
            DirectoryOrganization(
                workos_organization_id="org_NEW",
                customer_id="ten_EXAMPLE",
                name=None,
            )
        )
        assert "left in WorkOS" in caplog.text


class TestWhoCreatedAnOrganization:
    """Read from the `created_by` metadata the members service writes."""

    @pytest.mark.parametrize(
        ("metadata", "creator"),
        [
            ({"created_by": "user_ADA", "tenant_id": "ten_EXAMPLE"}, "user_ADA"),
            ({"tenant_id": "ten_EXAMPLE"}, None),
            ({"created_by": ""}, None),
            (None, None),
        ],
    )
    async def test_the_creator_is_its_metadatas(
        self, metadata: dict[str, str] | None, creator: str | None
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/organizations/org_A"
            return httpx.Response(
                200, json={"id": "org_A", "name": "A", "metadata": metadata}
            )

        assert await _directory(handler).created_by("org_A") == creator

    async def test_an_organization_that_cannot_be_read_is_raised(self) -> None:
        with pytest.raises(DirectoryUnavailable):
            await _directory(
                lambda request: httpx.Response(503, json={"message": "Down."})
            ).created_by("org_A")


class TestDeletingWithTheAPIKey:
    @pytest.mark.parametrize("status", [200, 202, 204])
    async def test_a_deletion_workos_accepts_is_done(self, status: int) -> None:
        asked: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == f"Bearer {KEY}"
            asked.append((request.method, request.url.path))
            return httpx.Response(status)

        await _directory(handler)._delete(
            "/user_management/organization_memberships/om_1"
        )

        assert asked == [("DELETE", "/user_management/organization_memberships/om_1")]

    async def test_what_workos_no_longer_has_is_gone_already(self) -> None:
        directory = _directory(lambda request: httpx.Response(404))

        await directory._delete("/user_management/organization_memberships/om_1")

    @pytest.mark.parametrize("status", [400, 401, 403, 409, 500])
    async def test_a_refusal_says_what_workos_answered(self, status: int) -> None:
        directory = _directory(
            lambda request: httpx.Response(status, json={"message": "Not allowed."})
        )

        with pytest.raises(WorkOSRefused) as refused:
            await directory._delete("/user_management/organization_memberships/om_1")

        assert refused.value.status_code == status
        assert "Not allowed." in refused.value.message

    async def test_an_unreachable_workos_is_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        with pytest.raises(DirectoryUnavailable, match="could not be reached"):
            await _directory(handler)._delete(
                "/user_management/organization_memberships/om_1"
            )


class _Memberships:
    """WorkOS's memberships, `(id, user, organization, status)`, listed to the
    API key filtered as asked and deleted with it."""

    def __init__(self, memberships: list[tuple[str, str, str, str]]) -> None:
        self.memberships = memberships
        self.requests: list[httpx.Request] = []
        self.deleted: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        path = "/user_management/organization_memberships"
        if request.method == "DELETE":
            membership_id = request.url.path.removeprefix(f"{path}/")
            self.deleted.append(membership_id)
            self.memberships = [m for m in self.memberships if m[0] != membership_id]
            return httpx.Response(202)
        assert request.url.path == path
        params = request.url.params
        statuses = params.get_list("statuses") or ["active"]
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": membership_id,
                        "user_id": user_id,
                        "organization_id": organization_id,
                        "role": {"slug": "viewer"},
                        "status": status,
                    }
                    for membership_id, user_id, organization_id, status in (
                        self.memberships
                    )
                    if user_id == params.get("user_id", user_id)
                    and organization_id
                    == params.get("organization_id", organization_id)
                    and status in statuses
                ],
                "list_metadata": {"after": None},
            },
        )


class TestLeaving:
    """Someone leaving a linked organization themselves: their memberships
    of it are deleted with the API key, whatever their status."""

    async def test_every_membership_of_the_organization_is_deleted(self) -> None:
        workos = _Memberships(
            [
                ("om_active", "user_ada", "org_a", "active"),
                ("om_inactive", "user_ada", "org_a", "inactive"),
                ("om_pending", "user_ada", "org_a", "pending"),
                ("om_elsewhere", "user_ada", "org_b", "active"),
                ("om_bob", "user_bob", "org_a", "active"),
            ]
        )

        await _directory(workos).leave(LINKED, "user_ada")  # type: ignore[arg-type]

        assert sorted(workos.deleted) == ["om_active", "om_inactive", "om_pending"]
        assert [m[0] for m in workos.memberships] == ["om_elsewhere", "om_bob"]
        [listed] = [r for r in workos.requests if r.method == "GET"]
        assert listed.url.params.get_list("statuses") == [
            "active",
            "inactive",
            "pending",
        ]
        assert listed.url.params["organization_id"] == "org_a"

    async def test_a_membership_of_another_organization_listed_is_left_alone(
        self,
    ) -> None:
        """Only what names the linked organization goes, whatever WorkOS
        answers the filter with."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET", "nothing should be deleted"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "om_b", "organization_id": "org_b", "status": "active"}
                    ]
                },
            )

        await _directory(handler).leave(LINKED, "user_ada")  # type: ignore[arg-type]

    async def test_an_organization_nobody_linked_asks_nothing(self) -> None:
        workos = _Memberships([("om_a", "user_ada", "org_a", "active")])

        await _directory(workos).leave(
            SimpleNamespace(workos_organization_id=None),  # type: ignore[arg-type]
            "user_ada",
        )

        assert workos.requests == []

    async def test_someone_with_no_workos_identity_asks_nothing(self) -> None:
        workos = _Memberships([("om_a", "user_ada", "org_a", "active")])

        await _directory(workos).leave(LINKED, None)  # type: ignore[arg-type]

        assert workos.requests == []

    async def test_a_deletion_workos_refuses_is_raised(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                return httpx.Response(403, json={"message": "Not allowed."})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "om_a", "organization_id": "org_a", "status": "active"}
                    ]
                },
            )

        with pytest.raises(DirectoryUnavailable) as raised:
            await _directory(handler).leave(LINKED, "user_ada")  # type: ignore[arg-type]
        assert raised.value.message == (
            "WorkOS refused to remove your membership (it answered 403)."
        )
        assert isinstance(raised.value.__cause__, WorkOSRefused)

    async def test_switchs_own_directory_does_nothing(self) -> None:
        directory = LocalDirectory()

        await directory.leave(LINKED, "user_ada")  # type: ignore[arg-type]
        assert await directory.other_admins(LINKED, "user_ada") is None  # type: ignore[arg-type]


class TestCountingOtherOrgAdmins:
    """The Org Admins WorkOS lists now, besides the person asking."""

    @staticmethod
    def _listing(roles: dict[str, str]):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["organization_id"] == "org_a"
            assert "user_id" not in request.url.params
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "user_id": user_id,
                            "organization_id": "org_a",
                            "role": {"slug": role},
                        }
                        for user_id, role in roles.items()
                    ]
                },
            )

        return handler

    async def test_another_org_admin_is_counted(self) -> None:
        directory = _directory(
            self._listing(
                {"user_ada": "org_admin", "user_cy": "org_admin", "user_bob": "viewer"}
            )
        )

        assert await directory.other_admins(LINKED, "user_ada") == 1  # type: ignore[arg-type]

    async def test_none_besides_them_is_none_left(self) -> None:
        directory = _directory(
            self._listing({"user_ada": "org_admin", "user_bob": "editor"})
        )

        assert await directory.other_admins(LINKED, "user_ada") == 0  # type: ignore[arg-type]

    async def test_someone_with_no_workos_identity_counts_every_one(self) -> None:
        directory = _directory(self._listing({"user_cy": "org_admin"}))

        assert await directory.other_admins(LINKED, None) == 1  # type: ignore[arg-type]

    async def test_an_organization_nobody_linked_is_switchs_to_count(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("WorkOS was asked about an unlinked organization")

        directory = _directory(handler)

        assert (
            await directory.other_admins(
                SimpleNamespace(workos_organization_id=None),  # type: ignore[arg-type]
                "user_ada",
            )
            is None
        )


class TestJoiningByLink:
    """Only memberships of the linked organization count when redeeming an
    organization invite link, whatever other organizations WorkOS lists."""

    @staticmethod
    def _handler(
        joiner_memberships: list[dict[str, object]],
        created: list[dict[str, object]],
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/user_management/organization_memberships"
            if request.method == "POST":
                body = json.loads(request.content)
                created.append(body)
                return httpx.Response(201, json={"id": "om_new", **body})
            if request.url.params["user_id"] == "user_maker":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "om_maker",
                                "organization_id": "org_a",
                                "role": {"slug": "org_admin"},
                                "status": "active",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": joiner_memberships})

        return handler

    @pytest.mark.parametrize("other_status", ["active", "inactive", "pending"])
    async def test_a_membership_of_another_organization_listed_is_ignored(
        self, other_status: str
    ) -> None:
        created: list[dict[str, object]] = []
        directory = _directory(
            self._handler(
                [
                    {
                        "id": "om_b",
                        "organization_id": "org_b",
                        "role": {"slug": "viewer"},
                        "status": other_status,
                    }
                ],
                created,
            )
        )

        await directory.join_by_link(LINKED, "user_bea", "user_maker")  # type: ignore[arg-type]

        assert created == [
            {
                "user_id": "user_bea",
                "organization_id": "org_a",
                "role_slug": "viewer",
            }
        ]

    async def test_an_inactive_membership_of_the_organization_is_refused(self) -> None:
        created: list[dict[str, object]] = []
        directory = _directory(
            self._handler(
                [
                    {
                        "id": "om_a",
                        "organization_id": "org_a",
                        "role": {"slug": "viewer"},
                        "status": "inactive",
                    }
                ],
                created,
            )
        )

        with pytest.raises(DirectoryRefusal, match=REMOVED_FROM_ORGANIZATION):
            await directory.join_by_link(LINKED, "user_bea", "user_maker")  # type: ignore[arg-type]
        assert created == []
