"""Organizations kept in WorkOS (`ORGANIZATION_DIRECTORY=workos`).

The hosted service shares one WorkOS environment with other products. A
customer is one organization there, and a product may give it organizations
of its own beneath that one. A Switch organization follows exactly one WorkOS
organization, the one its `workos_organization_id` names. Sign-in links each
WorkOS organization the person belongs to that no Switch organization
follows, if its `external_id` has the tenant id format and equals
`metadata.tenant_id` (`applicable_customer_id`). Metadata alone never links
one, because any product in the environment may write it. Switch reads
`external_id` only when it links. An operator can also link one
(`workos_linking.py`). Only memberships of that one organization count here:
an `org_admin` of some other organization of the same customer is nothing in
Switch until they are made one in the linked organization.

WorkOS holds who belongs to a linked organization and who is its `org_admin`;
Switch holds which workspaces, and the roles there. At sign-in the person's
memberships are read from WorkOS (`memberships_at_sign_in`), by their WorkOS
user id, which the sign-in's `sub` is.

Changes made from Switch to a linked organization go through the members
service (`members_service.py`), with the admin's own WorkOS token for it, not
through this module's API key, so each product's rules apply in one place.
Two writes use the API key, because nobody is there to send them through the
service as an admin: redeeming an invite link (`join_by_link`), and someone
leaving the organization themselves (`leave`), which the service refuses
from the person.
Renames also go through the service, because WorkOS holds a linked
organization's name. The mirror copies renames made in WorkOS
(`workos_mirror.py`).
Making someone Org Admin makes them `org_admin` in WorkOS; making an
`org_admin` there a Member makes them `viewer`, the least a member of a shared
organization can be. A change WorkOS doesn't need is not sent. Adding someone stays refused: nobody from Switch can add a person to
the organization yet. Where no members service is configured, those that
grant are refused, and those that take away (a removal, a demotion) change
only Switch, so an Org Admin can end access WorkOS has already ended, until
WorkOS is read again. An organization with no link is Switch's own, as under
the local directory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import Organization, User
from switch_core.members_service import MembersService
from switch_core.organization_directory import (
    NO_DIRECTORY_CHANGE,
    NOT_IN_A_DIRECTORY,
    NOT_INVITED_HERE,
    AdminToken,
    CreatorToken,
    DirectoryInvitation,
    DirectoryMembership,
    DirectoryOrganization,
    DirectoryRefusal,
    DirectorySignInRequired,
    DirectoryUnavailable,
    MemberChange,
    OrganizationCreatedNotRead,
)
from switch_core.outbound import OutboundHostUnresolved, OutboundURLRefused

logger = logging.getLogger(__name__)

# Bounds every call: a sign-in waits on these.
WORKOS_TIMEOUT_SECONDS = 10.0
# WorkOS's largest page.
_PAGE = 100
# The metadata key a customer's organizations carry its id under. Recorded as
# `organizations.customer_id` when an organization is linked, never trusted
# alone to link one.
CUSTOMER_ID_KEY = "tenant_id"
# A customer's id is "ten_" and a hyphenated UUID, compared in lowercase.
TENANT_ID_PATTERN = re.compile(
    r"ten_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)

NOT_FROM_SWITCH_YET = (
    "This organization's members are managed in your organization's account "
    "settings, not here yet."
)
# Joining a linked organization through Switch, by a workspace invitation or
# its domain, for someone it does not have: the organization's own
# invitation, sent by e-mail, is how they join it.
ACCEPT_THE_ORGANIZATION_INVITATION = (
    "Accept the email invitation to this organization first."
)
# Redeeming an organization invite link (`gateway/organization_invite_links.py`).
LINK_MAKER_GONE = (
    "This invite link no longer works: whoever made it is no longer an admin "
    "of this organization. Ask an admin for a new one."
)
REMOVED_FROM_ORGANIZATION = (
    "You were removed from this organization. Ask an admin to invite you again."
)
# A pending membership whose invitation WorkOS no longer lists as pending.
INVITATION_PENDING = (
    "You already have an invitation to this organization, and it can no "
    "longer be accepted. Ask an admin to invite you again."
)
NO_IDENTITY_TO_ADD = (
    "Your account isn't signed in through your organization's account, so it "
    "can't be added to it. Sign in through it, then open the link again."
)
NOT_IN_THE_ACCOUNT = (
    "They are not a member of your organization's account; add them there first."
)
SIGN_IN_FIRST = "Sign in through your organization's account to change its members."
RENAME_IN_ACCOUNT_SETTINGS = (
    "Rename this organization in your organization's account settings."
)
# The WorkOS role of a member Switch makes a Member: the least a member of a
# shared organization can be.
MEMBER_ROLE_IN_WORKOS = "viewer"

# Seconds between reads of a creator's membership of the organization the
# members service answered with, before it counts as theirs no more.
_CREATOR_ROLE_WAITS = (0.5, 1.0)

# Every status a WorkOS membership can have.
_EVERY_STATUS = ("active", "inactive", "pending")

# The WorkOS roles Switch expects; any other is logged.
_KNOWN_WORKOS_ROLES = frozenset(
    {ORGANIZATION_ADMIN_ROLE, MEMBER_ROLE_IN_WORKOS, "admin", "editor"}
)


def customer_id_of(organization: dict[str, Any]) -> str | None:
    """The customer a WorkOS organization says it belongs to, or None if it
    names none."""
    metadata = organization.get("metadata")
    value = metadata.get(CUSTOMER_ID_KEY) if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else None


def applicable_customer_id(organization: dict[str, Any]) -> str | None:
    """The customer a WorkOS organization belongs to, in lowercase, if its
    `external_id` has the tenant id format and equals its `metadata.tenant_id`.
    Otherwise None, and Switch does not link it."""
    external_id = organization.get("external_id")
    customer_id = customer_id_of(organization)
    if not isinstance(external_id, str) or customer_id is None:
        return None
    external_id = external_id.lower()
    if not TENANT_ID_PATTERN.fullmatch(external_id):
        return None
    return external_id if external_id == customer_id.lower() else None


def switch_role(workos_role: str) -> str:
    """WorkOS's `org_admin` is Switch's; every other role there is a member
    here, since Switch adds no role of its own to a shared environment."""
    return (
        ORGANIZATION_ADMIN_ROLE if workos_role == ORGANIZATION_ADMIN_ROLE else "member"
    )


def _report_unrecognized_role(
    membership_id: str | None, workos_organization_id: str, workos_role: str
) -> None:
    """Log a role Switch has no name for, so it can be found and corrected."""
    if workos_role in _KNOWN_WORKOS_ROLES:
        return
    logger.warning(
        "WorkOS membership %s of organization %s has role %r, "
        "which Switch does not recognize; it is treated as a Member.",
        membership_id,
        workos_organization_id,
        workos_role,
    )


class WorkOSRefused(DirectoryUnavailable):
    """WorkOS answered, with something other than 200. `detail` is what it
    said, as it said it, for the log and for telling one refusal from
    another."""

    def __init__(self, message: str, status_code: int, detail: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class EventCursorRejected(DirectoryUnavailable):
    """WorkOS refused where the events were asked from: an event id or a
    start time it no longer keeps."""


# A refusal of where the events are read from names the parameter it refused;
# one of the request itself (an event type, how the list is sent) does not,
# and starting again from now would not cure it.
_NAMES_THE_CURSOR = re.compile(r"\b(after|range_start)\b")
# Enough of a refusal to say what it was, not a page of it in the log.
_DETAIL_LIMIT = 500


def _refusal_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:_DETAIL_LIMIT]
    return json.dumps(body)[:_DETAIL_LIMIT]


def _unreadable(what: str) -> DirectoryUnavailable:
    return DirectoryUnavailable(f"WorkOS answered with {what} Switch cannot read.")


def _refused(response: httpx.Response, path: str) -> WorkOSRefused:
    detail = _refusal_detail(response)
    return WorkOSRefused(
        f"WorkOS answered {response.status_code} for {path}: {detail}",
        response.status_code,
        detail,
    )


def _object_of(response: httpx.Response, path: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as error:
        raise DirectoryUnavailable(f"WorkOS answered {path} with no JSON.") from error
    if not isinstance(body, dict):
        raise DirectoryUnavailable(f"WorkOS answered {path} with no object.")
    return body


class WorkOSDirectory:
    def __init__(
        self,
        http: httpx.AsyncClient,
        api_key: str,
        api_url: str,
        identity_issuer: str,
        members: MembersService | None,
    ) -> None:
        self._http = http
        self._api_key = api_key
        self._api_url = api_url.rstrip("/")
        self.identity_issuer: str | None = identity_issuer
        self._members = members

    async def _send(self, method: str, path: str, **request: Any) -> httpx.Response:
        """`method` on `path` with the API key, a failure to reach WorkOS
        raised as `DirectoryUnavailable`; whatever WorkOS answers is the
        caller's to judge."""
        try:
            return await self._http.request(
                method,
                f"{self._api_url}{path}",
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=WORKOS_TIMEOUT_SECONDS,
                **request,
            )
        except httpx.HTTPError as error:
            raise DirectoryUnavailable(
                f"WorkOS could not be reached ({type(error).__name__})."
            ) from error
        except OutboundHostUnresolved as error:
            logger.error("WorkOS's host does not resolve: %s", error)
            raise DirectoryUnavailable(
                "WorkOS could not be reached (its host does not resolve)."
            ) from error
        except OutboundURLRefused as error:
            logger.error("WorkOS is refused as a destination: %s", error)
            raise DirectoryUnavailable(
                "WorkOS could not be reached (its address is refused)."
            ) from error

    async def _get(
        self, path: str, params: Mapping[str, str | list[str]]
    ) -> dict[str, Any]:
        response = await self._send("GET", path, params=params)
        if response.status_code != 200:
            raise _refused(response, path)
        return _object_of(response, path)

    async def _post(self, path: str, body: Mapping[str, str]) -> dict[str, Any]:
        """`_get`'s POST: the same refusals, for a create WorkOS answers 200
        or 201."""
        response = await self._send("POST", path, json=dict(body))
        if response.status_code not in (200, 201):
            raise _refused(response, path)
        return _object_of(response, path)

    async def _delete(self, path: str) -> None:
        """`_get`'s DELETE: the same refusals, and what WorkOS no longer has
        (404) is gone already."""
        response = await self._send("DELETE", path)
        if response.status_code == 404:
            logger.info("WorkOS has no %s; already deleted", path)
            return
        if not 200 <= response.status_code < 300:
            raise _refused(response, path)

    async def _list(
        self, path: str, params: Mapping[str, str | list[str]]
    ) -> list[dict[str, Any]]:
        """Every item of a paginated list, page by page."""
        found: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            page_params = {**params, "limit": str(_PAGE)}
            if after is not None:
                page_params["after"] = after
            page = await self._get(path, page_params)
            data = page.get("data")
            list_metadata = page.get("list_metadata") or {}
            if not isinstance(data, list) or not isinstance(list_metadata, dict):
                raise _unreadable(f"a list for {path}")
            if not all(isinstance(item, dict) for item in data):
                raise _unreadable(f"an item of {path}")
            found.extend(data)
            after = list_metadata.get("after")
            if not after:
                return found
            if not isinstance(after, str):
                raise _unreadable(f"a page cursor for {path}")

    async def memberships_at_sign_in(
        self, subject: str
    ) -> list[DirectoryMembership] | None:
        """The active memberships of WorkOS user `subject`, one per WorkOS
        organization. Which of those organizations Switch follows is for the
        caller to read from its own rows."""
        return self._read_memberships(
            await self._list(
                "/user_management/organization_memberships",
                {"user_id": subject, "statuses": "active"},
            )
        )

    @staticmethod
    def _read_memberships(items: list[dict[str, Any]]) -> list[DirectoryMembership]:
        memberships = []
        for membership in items:
            organization_id = membership.get("organization_id")
            role = membership.get("role")
            slug = role.get("slug") if isinstance(role, dict) else None
            if not isinstance(organization_id, str) or not isinstance(slug, str):
                raise _unreadable("a membership")
            _report_unrecognized_role(membership.get("id"), organization_id, slug)
            memberships.append(
                DirectoryMembership(
                    workos_organization_id=organization_id, role=switch_role(slug)
                )
            )
        return memberships

    async def membership_role(
        self, subject: str, workos_organization_id: str
    ) -> str | None:
        """Switch's role for WorkOS user `subject`'s active membership of
        `workos_organization_id`, or None if they hold none."""
        membership = await self._active_membership(subject, workos_organization_id)
        if membership is None:
            return None
        membership_id, workos_role = membership
        _report_unrecognized_role(membership_id, workos_organization_id, workos_role)
        return switch_role(workos_role)

    async def _active_membership(
        self, subject: str, workos_organization_id: str
    ) -> tuple[str, str] | None:
        """The id and WorkOS role of WorkOS user `subject`'s active membership
        of `workos_organization_id`, or None if they hold none. One filtered
        read, however many members the organization has."""
        for item in await self._list(
            "/user_management/organization_memberships",
            {
                "user_id": subject,
                "organization_id": workos_organization_id,
                "statuses": "active",
            },
        ):
            if item.get("organization_id") != workos_organization_id:
                continue
            membership_id = item.get("id")
            role = item.get("role")
            slug = role.get("slug") if isinstance(role, dict) else None
            if not isinstance(membership_id, str) or not isinstance(slug, str):
                raise _unreadable("a membership")
            return membership_id, slug
        return None

    async def organization_members(self, workos_organization_id: str) -> dict[str, str]:
        """Switch's role for each WorkOS user with an active membership of
        `workos_organization_id`, by their WorkOS user id."""
        members: dict[str, str] = {}
        for item in await self._list(
            "/user_management/organization_memberships",
            {"organization_id": workos_organization_id, "statuses": "active"},
        ):
            user_id = item.get("user_id")
            if not isinstance(user_id, str):
                raise _unreadable("a membership")
            [membership] = self._read_memberships([item])
            members[user_id] = membership.role
        return members

    async def events(
        self, types: tuple[str, ...], *, after: str | None, range_start: datetime
    ) -> list[dict[str, Any]]:
        """One page of events of `types`, oldest first: those after event
        `after`, or from `range_start` when there is none yet.
        Empty once there are no more. Each event is returned as WorkOS sent
        it, for the caller to skip one it can't read rather than lose the
        page. Raises `EventCursorRejected` when WorkOS refuses `after` or
        `range_start`."""
        params: dict[str, str | list[str]] = {
            "events": list(types),
            "limit": str(_PAGE),
            "order": "asc",
        }
        if after:
            params["after"] = after
        else:
            params["range_start"] = _workos_time(range_start)
        try:
            page = await self._get("/events", params)
        except WorkOSRefused as error:
            if error.status_code in (400, 404, 422) and _NAMES_THE_CURSOR.search(
                error.detail
            ):
                raise EventCursorRejected(error.message) from error
            raise
        data = page.get("data")
        if not isinstance(data, list) or not all(
            isinstance(event, dict) for event in data
        ):
            raise _unreadable("a list of events")
        return data

    async def organization(self, workos_organization_id: str) -> dict[str, Any]:
        """The WorkOS organization `workos_organization_id`, read when it is
        linked and when the mirror copies its name."""
        return await self._get(
            f"/organizations/{quote(workos_organization_id, safe='')}", {}
        )

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        """The WorkOS organization `workos_organization_id` as sign-in links
        it, or None if Switch must not link it (`applicable_customer_id`)."""
        organization = await self.organization(workos_organization_id)
        customer_id = applicable_customer_id(organization)
        if customer_id is None:
            return None
        name = organization.get("name")
        if not isinstance(name, str) or not name:
            raise _unreadable("an organization with no name")
        return DirectoryOrganization(
            workos_organization_id=workos_organization_id,
            customer_id=customer_id,
            name=name,
        )

    async def users_with_email(self, email: str) -> list[dict[str, Any]]:
        """The WorkOS users whose address is `email`, for an operator linking
        existing accounts."""
        return await self._list("/user_management/users", {"email": email})

    async def user(self, user_id: str) -> dict[str, Any] | None:
        """The WorkOS user with id `user_id`, or None when this environment has
        none (or it is not a WorkOS user id at all), for an operator copying
        identities across issuers. Raises `DirectoryUnavailable` otherwise."""
        try:
            return await self._get(
                f"/user_management/users/{quote(user_id, safe='')}", {}
            )
        except WorkOSRefused as refused:
            if refused.status_code in (400, 404, 422):
                return None
            raise

    async def prepare_change(
        self,
        organization: Organization,
        subject: str | None,
        role: str | None,
        admin_token: AdminToken | None,
    ) -> MemberChange:
        """Nothing for an organization nobody linked. Through the members
        service, WorkOS changes only where it has to: making someone Org Admin
        is refused for someone WorkOS doesn't list, and needs nothing for
        someone it already has as `org_admin`; making them a Member changes
        WorkOS only where it has them as `org_admin`, so a role they hold
        there for another product stays; a removal ends the membership WorkOS
        has. Someone with no WorkOS identity is in no WorkOS organization, and
        someone WorkOS no longer lists needs nothing: Switch is catching up.
        Without the service, granting is refused and taking away changes only
        Switch."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None:
            return NO_DIRECTORY_CHANGE
        promoting = role == ORGANIZATION_ADMIN_ROLE
        if self._members is None:
            if promoting:
                raise DirectoryRefusal(NOT_FROM_SWITCH_YET)
            return NO_DIRECTORY_CHANGE
        membership = (
            None
            if subject is None
            else await self._active_membership(subject, workos_organization_id)
        )
        if membership is None:
            if promoting:
                raise DirectoryRefusal(NOT_IN_THE_ACCOUNT)
            return NO_DIRECTORY_CHANGE
        membership_id, workos_role = membership
        if role is not None and (workos_role == ORGANIZATION_ADMIN_ROLE) == promoting:
            return NO_DIRECTORY_CHANGE
        if admin_token is None:
            raise DirectorySignInRequired(SIGN_IN_FIRST)
        return MemberChange(
            access_token=await admin_token(workos_organization_id),
            membership_id=membership_id,
        )

    def sends_changes_for(self, organization: Organization) -> bool:
        return (
            organization.workos_organization_id is not None
            and self._members is not None
        )

    def keeps_any_organization(self) -> bool:
        return True

    def keeps_members_of(self, organization: Organization) -> bool:
        """Only a linked organization follows WorkOS. Any other is Switch's
        own."""
        return organization.workos_organization_id is not None

    async def create_organization(
        self, creator: User, name: str, creator_token: CreatorToken
    ) -> DirectoryOrganization:
        """Through the members service, the customer's account in WorkOS,
        created with the creator's own token and read back with the API key:
        its name (that of the one they made before, if they did) and its
        customer. Without the service, Switch's own
        until an operator links it."""
        if self._members is None:
            return NOT_IN_A_DIRECTORY
        workos_organization_id = await self._members.create_tenant(
            await creator_token(), name
        )
        try:
            organization = await self.organization(workos_organization_id)
        except DirectoryUnavailable as error:
            raise OrganizationCreatedNotRead(
                workos_organization_id,
                "Your organization was created in your organization's account, "
                "but Switch couldn't read it back to connect it "
                f"({error.message}). Try again in a moment: trying again "
                "connects the same one.",
            ) from error
        listed_name = organization.get("name")
        return DirectoryOrganization(
            workos_organization_id=workos_organization_id,
            customer_id=customer_id_of(organization),
            name=listed_name if isinstance(listed_name, str) and listed_name else None,
        )

    async def discard_organization(self, organization: DirectoryOrganization) -> None:
        """Nothing is taken back from WorkOS: the service deletes no account.
        Creating it again finds the same one, and links it then."""
        if organization.workos_organization_id is not None:
            logger.warning(
                "WorkOS organization %s was created for an organization Switch "
                "then failed to create; it is left in WorkOS, and creating the "
                "organization again links it",
                organization.workos_organization_id,
            )

    async def created_by(self, workos_organization_id: str) -> str | None:
        """From the organization's `created_by` metadata, which the members
        service writes when it creates one."""
        metadata = (await self.organization(workos_organization_id)).get("metadata")
        creator = metadata.get("created_by") if isinstance(metadata, dict) else None
        return creator if isinstance(creator, str) and creator else None

    async def creator_role(
        self, organization: DirectoryOrganization, subject: str
    ) -> str | None:
        """Read a few times before answering None: the membership of an
        organization the members service has just created can take a moment
        to be listed (`_CREATOR_ROLE_WAITS`)."""
        if organization.workos_organization_id is None:
            return ORGANIZATION_ADMIN_ROLE
        for wait in (*_CREATOR_ROLE_WAITS, None):
            role = await self.membership_role(
                subject, organization.workos_organization_id
            )
            if role is not None or wait is None:
                return role
            await asyncio.sleep(wait)
        return None

    async def rename_organization(
        self, organization: Organization, name: str, admin_token: AdminToken
    ) -> str:
        """Send a linked organization's rename to the members service, because
        WorkOS holds the name. Refuse it when no service is configured."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None:
            return name
        if self._members is None:
            raise DirectoryRefusal(RENAME_IN_ACCOUNT_SETTINGS)
        return await self._members.rename(
            await admin_token(workos_organization_id), name
        )

    async def join(self, organization: Organization, user_id: str, role: str) -> None:
        if organization.workos_organization_id is None:
            return None
        raise DirectoryRefusal(ACCEPT_THE_ORGANIZATION_INVITATION)

    async def administers(
        self, organization: Organization, subject: str | None
    ) -> bool:
        """From WorkOS's own membership, with the API key: what Switch's rows
        say can lag the mirror by up to its poll."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None:
            return True
        if subject is None:
            return False
        role = await self.membership_role(subject, workos_organization_id)
        return role == ORGANIZATION_ADMIN_ROLE

    async def other_admins(
        self, organization: Organization, subject: str | None
    ) -> int | None:
        """The active `org_admin` memberships of a linked organization other
        than `subject`'s, read with the API key."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None:
            return None
        members = await self.organization_members(workos_organization_id)
        return sum(
            1
            for user_id, role in members.items()
            if role == ORGANIZATION_ADMIN_ROLE and user_id != subject
        )

    async def leave(self, organization: Organization, subject: str | None) -> None:
        """With the API key, since Switch Trust takes no change from the
        person themselves: every membership `subject` holds in the linked
        organization is deleted, not deactivated. An inactive one left
        behind would make an invite link refuse them (`join_by_link`), and a
        pending one would bring them back when they accept an old
        invitation."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None or subject is None:
            return None
        try:
            await self._delete_memberships(subject, workos_organization_id)
        except WorkOSRefused as error:
            logger.warning(
                "WorkOS refused to take WorkOS user %s out of WorkOS "
                "organization %s: %s",
                subject,
                workos_organization_id,
                error.message,
            )
            raise DirectoryUnavailable(
                f"WorkOS refused to remove your membership (it answered "
                f"{error.status_code})."
            ) from error

    async def _delete_memberships(
        self, subject: str, workos_organization_id: str
    ) -> None:
        for item in await self._list(
            "/user_management/organization_memberships",
            {
                "user_id": subject,
                "organization_id": workos_organization_id,
                "statuses": list(_EVERY_STATUS),
            },
        ):
            if item.get("organization_id") != workos_organization_id:
                continue
            membership_id = item.get("id")
            if not isinstance(membership_id, str):
                raise _unreadable("a membership")
            await self._delete(
                "/user_management/organization_memberships/"
                f"{quote(membership_id, safe='')}"
            )
            logger.info(
                "WorkOS user %s left WorkOS organization %s: membership %s deleted",
                subject,
                workos_organization_id,
                membership_id,
            )

    async def join_by_link(
        self,
        organization: Organization,
        subject: str | None,
        maker_subject: str | None,
    ) -> None:
        """With the API key, since nobody who administers the organization is
        signed in to send it through the members service: the maker's role is
        read again, then the person's memberships of the organization in any
        state, and a Member (`viewer`) membership created only where they hold
        none. WorkOS's create reactivates an inactive membership, which would
        undo an admin's removal, so one is refused; a pending one belongs to
        an invitation e-mailed to them, which is accepted for them, at the
        role it names; an active one needs nothing.

        Called before the join commits. Should the commit fail after WorkOS
        has made the membership, the person is in the directory's organization
        without a use spent, and the mirror (`workos_mirror.py`) brings them
        into Switch's on their next sign-in, as for any membership made in
        WorkOS."""
        workos_organization_id = organization.workos_organization_id
        if workos_organization_id is None:
            return None
        if not await self.administers(organization, maker_subject):
            raise DirectoryRefusal(LINK_MAKER_GONE)
        if subject is None:
            raise DirectoryRefusal(NO_IDENTITY_TO_ADD)
        statuses = {
            item.get("status")
            for item in await self._list(
                "/user_management/organization_memberships",
                {
                    "user_id": subject,
                    "organization_id": workos_organization_id,
                    # WorkOS lists only active memberships unless asked for
                    # others, and an inactive one unseen here would be
                    # reactivated by the create below.
                    "statuses": list(_EVERY_STATUS),
                },
            )
            if item.get("organization_id") == workos_organization_id
        }
        if "active" in statuses:
            return None
        if "inactive" in statuses:
            raise DirectoryRefusal(REMOVED_FROM_ORGANIZATION)
        if "pending" in statuses:
            await self._accept_invitation(subject, workos_organization_id)
            return None
        await self._post(
            "/user_management/organization_memberships",
            {
                "user_id": subject,
                "organization_id": workos_organization_id,
                "role_slug": MEMBER_ROLE_IN_WORKOS,
            },
        )
        logger.info(
            "WorkOS user %s made a Member of WorkOS organization %s by an "
            "organization invite link",
            subject,
            workos_organization_id,
        )

    async def _accept_invitation(
        self, subject: str, workos_organization_id: str
    ) -> None:
        """Accept the pending invitation WorkOS e-mailed `subject` to the
        organization, which makes their pending membership of it active."""
        user = await self._get(f"/user_management/users/{quote(subject, safe='')}", {})
        email = user.get("email")
        if not isinstance(email, str):
            raise _unreadable("a user")
        pending = [
            item.get("id")
            for item in await self._list(
                "/user_management/invitations",
                {"email": email, "organization_id": workos_organization_id},
            )
            if item.get("organization_id") == workos_organization_id
            and item.get("state") == "pending"
        ]
        if not pending:
            raise DirectoryRefusal(INVITATION_PENDING)
        invitation_id = pending[0]
        if not isinstance(invitation_id, str):
            raise _unreadable("an invitation")
        await self._post(
            f"/user_management/invitations/{quote(invitation_id, safe='')}/accept",
            {},
        )
        logger.info(
            "WorkOS user %s joined WorkOS organization %s by an organization "
            "invite link: invitation %s, e-mailed to them, accepted",
            subject,
            workos_organization_id,
            invitation_id,
        )

    async def set_role(
        self,
        organization: Organization,
        user_id: str,
        role: str,
        change: MemberChange,
    ) -> None:
        if change.membership_id is None:
            return None
        await self._members_service().set_role(
            _token_of(change),
            change.membership_id,
            ORGANIZATION_ADMIN_ROLE
            if role == ORGANIZATION_ADMIN_ROLE
            else MEMBER_ROLE_IN_WORKOS,
        )

    async def remove(
        self, organization: Organization, user_id: str, change: MemberChange
    ) -> None:
        if change.membership_id is None:
            return None
        await self._members_service().remove(_token_of(change), change.membership_id)

    async def invite(
        self,
        organization: Organization,
        email: str,
        role: str,
        admin_token: AdminToken,
    ) -> DirectoryInvitation:
        """Through the members service, as the admin: an Org Admin is invited
        as `org_admin`, anyone else as `viewer`, the least a member of a
        shared organization can be (`switch_role`)."""
        workos_organization_id = self._invites_to(organization)
        return await self._members_service().invite(
            await admin_token(workos_organization_id),
            email,
            ORGANIZATION_ADMIN_ROLE
            if role == ORGANIZATION_ADMIN_ROLE
            else MEMBER_ROLE_IN_WORKOS,
        )

    async def invitations(
        self, organization: Organization, admin_token: AdminToken
    ) -> list[DirectoryInvitation]:
        workos_organization_id = self._invites_to(organization)
        return await self._members_service().invitations(
            await admin_token(workos_organization_id)
        )

    async def revoke_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None:
        workos_organization_id = self._invites_to(organization)
        await self._members_service().revoke_invitation(
            await admin_token(workos_organization_id), invitation_id
        )

    async def resend_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None:
        workos_organization_id = self._invites_to(organization)
        await self._members_service().resend_invitation(
            await admin_token(workos_organization_id), invitation_id
        )

    def _invites_to(self, organization: Organization) -> str:
        """The WorkOS organization invitations to `organization` go to, or a
        refusal where it follows none, or there is no service to send them."""
        if organization.workos_organization_id is None or self._members is None:
            raise DirectoryRefusal(NOT_INVITED_HERE)
        return organization.workos_organization_id

    def _members_service(self) -> MembersService:
        if self._members is None:
            raise RuntimeError(
                "A membership change for the members service, where there is none"
            )
        return self._members


def _token_of(change: MemberChange) -> str:
    """The admin's token; `prepare_change` has refused a change that needs
    one without it, so its absence here is a route's mistake."""
    if change.access_token is None:
        raise DirectorySignInRequired(SIGN_IN_FIRST)
    return change.access_token


def _workos_time(moment: datetime) -> str:
    """`moment` as WorkOS reads a time: UTC, to the millisecond, ending in
    `Z`. It refuses an offset such as `+00:00` as not ISO 8601."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{moment!r} has no timezone, so it names no moment")
    return (
        moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )
