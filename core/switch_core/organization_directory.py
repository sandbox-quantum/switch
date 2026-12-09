"""Who keeps the record of organizations and their members.

Authorization reads Switch's own tables, `organizations` and
`organization_members`, on every server, so no request waits on anything
else. The directory is what decides them:

- `LocalDirectory`: Switch's tables are the record, so the write to them is
  the whole change and the directory's step is nothing.
- A directory kept outside Switch is the record, and Switch's rows follow it.

Every route that creates an organization, adds someone to one or changes or
ends their role there runs every check of its own that can refuse first (the
last Org Admin, nobody granting above their own role, removal while someone
is still in a workspace), then asks the directory, then writes and commits.
A directory that refuses or can't be reached raises `DirectoryError`, and
Switch's rows are left as they were. A failure after the directory has
changed (the commit) leaves Switch behind the directory, and it is the
directory's own record that brings Switch's rows up to date.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import Organization, User


@dataclass(frozen=True)
class DirectoryOrganization:
    """What a new organization is known by in the directory, kept on its
    `organizations` row: all None for an organization Switch keeps itself.
    `name` is the directory's name for it, which can differ from the name
    asked for when the directory answers with one the creator made before."""

    workos_organization_id: str | None
    customer_id: str | None
    name: str | None


@dataclass(frozen=True)
class DirectoryInvitation:
    """An invitation to an organization the directory keeps, which the
    directory sends: `role` is the directory's own, `state` its word for
    where the invitation stands (pending, accepted, revoked, expired).
    `accept_url` is the link the directory's e-mail carries, for the admin to
    hand over themselves when the e-mail is slow or lands in spam; the
    directory gives it only while the invitation is pending, and None where
    it gives none."""

    id: str
    email: str
    state: str
    role: str
    created_at: datetime
    expires_at: datetime
    accept_url: str | None = None


NOT_IN_A_DIRECTORY = DirectoryOrganization(
    workos_organization_id=None, customer_id=None, name=None
)


@dataclass(frozen=True)
class DirectoryMembership:
    """Someone's membership of an organization, as the directory has it: the
    directory's id for the organization (`organizations.workos_organization_id`
    for the Switch organization linked to it), and whether they are its
    `org_admin`."""

    workos_organization_id: str
    role: str


class DirectoryError(Exception):
    """The directory did not make a change. `message` says why, for people to
    read."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class DirectoryUnavailable(DirectoryError):
    """The directory could not be reached or failed: trying again may work."""


class DirectoryRefusal(DirectoryError):
    """The directory refused the change by its own rules: trying again won't."""


class OrganizationCreatedNotRead(DirectoryUnavailable):
    """The directory created the organization but could not be read back for
    what Switch keeps of it, so nothing is linked yet. Creating it again
    finds the same one there and links it then."""

    def __init__(self, workos_organization_id: str, message: str) -> None:
        super().__init__(message)
        self.workos_organization_id = workos_organization_id


class DirectoryNameRefused(DirectoryRefusal):
    """The directory refused the name. `message` is the directory's text,
    shown unchanged."""


class DirectorySignInRequired(DirectoryError):
    """The directory takes the change only from the admin as it knows them,
    and the admin's sign-in can't get a token of theirs for it as it stands
    (`gateway/admin_tokens.py`): they sign in again and try again. Raised
    before anything is changed."""


#: Gets the access token the directory issues the person creating an
#: organization, on no organization yet. Raises as `AdminToken` does.
CreatorToken = Callable[[], Awaitable[str]]

#: Gets the access token the directory issues the admin making a change, for
#: the directory's organization it is given, when the change needs one.
#: Raises `DirectorySignInRequired` when the admin has to sign in again for
#: one, `DirectoryRefusal` when the directory won't issue them one, and
#: `DirectoryUnavailable` when it can't be asked.
AdminToken = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class MemberChange:
    """What a change made from Switch to someone's membership needs the
    directory to do, worked out by `prepare_change` before anything is
    changed: the directory's own id for the membership to change, None when
    the directory needs no change, and the access token the directory issued
    the admin making it for the organization, None when there is none."""

    access_token: str | None
    membership_id: str | None


NO_DIRECTORY_CHANGE = MemberChange(access_token=None, membership_id=None)


class OrganizationDirectory(Protocol):
    """Implementations work outside Switch's database, over the network, and
    bound every call: they are handed rows, never a session, and a route may
    hold locks while it waits on them."""

    # The OIDC issuer whose subjects are the directory's ids for people, for
    # a route to look up the subject `prepare_change` takes; None where it has
    # none.
    identity_issuer: str | None

    async def prepare_change(
        self,
        organization: Organization,
        subject: str | None,
        role: str | None,
        admin_token: AdminToken | None,
    ) -> MemberChange:
        """What giving the person the directory knows as `subject` the role
        `role` in `organization`, or removing them when `role` is None, needs
        of the directory. Asked before a route changes anything, and before
        it takes any lock. Where the directory has to change and takes the
        change only from the admin, `admin_token` gets their token for it,
        and its errors are raised as they are; with no `admin_token` (an
        operator, who is no admin there) raises `DirectorySignInRequired`.
        Raises `DirectoryRefusal` when it won't take the change at all."""
        ...

    def sends_changes_for(self, organization: Organization) -> bool:
        """Whether changes made from Switch to `organization`'s members and
        name are made in the directory too, so that they last. False where
        Switch's tables are the record."""
        ...

    def keeps_any_organization(self) -> bool:
        """Whether `keeps_members_of` can be true of any organization here:
        False lets a caller skip reading organizations to ask."""
        ...

    def keeps_members_of(self, organization: Organization) -> bool:
        """Whether the directory, not Switch, is the record of who is in
        `organization` and who is its `org_admin`: then adding someone or
        making them `org_admin` is done there, and what Switch takes away
        lasts only until the directory is read again."""
        ...

    async def memberships_at_sign_in(
        self, subject: str
    ) -> list[DirectoryMembership] | None:
        """The organizations the person who signed in as `subject` (their
        OIDC `sub`) belongs to, for Switch's rows to be brought up to date
        with; None where Switch's rows are the record."""
        ...

    async def create_organization(
        self, creator: User, name: str, creator_token: CreatorToken
    ) -> DirectoryOrganization:
        """Record a new organization named `name`, with `creator` its
        `org_admin`, before its rows are written. Where the directory takes it
        only from the creator, `creator_token` gets their token for it, and
        its errors are raised as they are."""
        ...

    async def discard_organization(self, organization: DirectoryOrganization) -> None:
        """Undo `create_organization` when Switch could not create the rows
        that follow it."""
        ...

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        """The directory organization `workos_organization_id` as sign-in
        links it, or None if Switch must not link it. Raises
        `DirectoryUnavailable` when the directory cannot be read."""
        ...

    async def created_by(self, workos_organization_id: str) -> str | None:
        """The directory's id for the person who created the organization
        `workos_organization_id`, as the members service recorded it, or None
        if it recorded none: answered creating again, the service hands that
        person this same organization."""
        ...

    async def creator_role(
        self, organization: DirectoryOrganization, subject: str
    ) -> str | None:
        """The role the person signed in as `subject` holds, by the
        directory, in the organization `create_organization` answered with,
        or None if they hold none there: it may be one they created before
        and have since left or been moved out of."""
        ...

    async def rename_organization(
        self, organization: Organization, name: str, admin_token: AdminToken
    ) -> str:
        """Rename `organization` to `name` and return the name to store.

        A directory that keeps the name returns the name it stored. Where it
        takes the rename only from the admin, `admin_token` gets their token
        for it, and its errors are raised as they are. Raise
        `DirectoryNameRefused` if the directory refuses the name.
        """
        ...

    async def join(self, organization: Organization, user_id: str, role: str) -> None:
        """Make `user_id` a `role` member of `organization`. Only asked for
        someone who is not a member yet."""
        ...

    async def administers(
        self, organization: Organization, subject: str | None
    ) -> bool:
        """Whether the person the directory knows as `subject` is `org_admin`
        of `organization` there right now, read from the directory rather
        than from Switch's rows. True where Switch's rows are the record,
        which the caller has already checked."""
        ...

    async def join_by_link(
        self,
        organization: Organization,
        subject: str | None,
        maker_subject: str | None,
    ) -> None:
        """Make the person the directory knows as `subject` a Member of
        `organization` there, redeeming an organization invite link made by
        `maker_subject` (`gateway/organization_invite_links.py`). Asked after
        every write of the join and before its commit, so a refusal rolls it
        back. Raises `DirectoryRefusal` when the maker no longer administers
        the organization there, or the person may not join it this way."""
        ...

    async def other_admins(
        self, organization: Organization, subject: str | None
    ) -> int | None:
        """How many `org_admin`s of `organization` the directory lists right
        now besides the person it knows as `subject`, read from the directory
        rather than from Switch's rows, which can lag it. None where Switch's
        rows are the record, and the caller counts those."""
        ...

    async def leave(self, organization: Organization, subject: str | None) -> None:
        """Take the person the directory knows as `subject` out of
        `organization` at their own request, with the server's own
        credentials rather than an admin's: every membership they hold there,
        whatever its state, so a later invitation can bring them back and
        nothing left behind brings them back unasked. Asked after every check
        that can refuse and before Switch's rows change. Nothing where
        Switch's rows are the record, or they have no identity there."""
        ...

    async def set_role(
        self,
        organization: Organization,
        user_id: str,
        role: str,
        change: MemberChange,
    ) -> None:
        """Change a member's role in `organization` to `role`, with what
        `prepare_change` worked out for it."""
        ...

    async def remove(
        self, organization: Organization, user_id: str, change: MemberChange
    ) -> None:
        """End `user_id`'s membership of `organization`, with what
        `prepare_change` worked out for it."""
        ...

    async def invite(
        self,
        organization: Organization,
        email: str,
        role: str,
        admin_token: AdminToken,
    ) -> DirectoryInvitation:
        """Have the directory invite `email` to `organization` as a `role`
        member, with the admin's token, and send the invitation. Raises
        `DirectoryRefusal` where `organization` is not one it invites to."""
        ...

    async def invitations(
        self, organization: Organization, admin_token: AdminToken
    ) -> list[DirectoryInvitation]:
        """Every invitation the directory has to `organization`."""
        ...

    async def revoke_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None: ...

    async def resend_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None: ...


# Why a directory invitation was asked of an organization the directory does
# not invite to.
NOT_INVITED_HERE = (
    "This organization's members are kept here: invite people to one of its "
    "workspaces instead."
)


class LocalDirectory:
    """Switch's own tables are the record: each change is the route's write
    to them, and nothing is asked first."""

    identity_issuer: str | None = None

    async def prepare_change(
        self,
        organization: Organization,
        subject: str | None,
        role: str | None,
        admin_token: AdminToken | None,
    ) -> MemberChange:
        return NO_DIRECTORY_CHANGE

    def sends_changes_for(self, organization: Organization) -> bool:
        return False

    def keeps_any_organization(self) -> bool:
        return False

    def keeps_members_of(self, organization: Organization) -> bool:
        return False

    async def memberships_at_sign_in(
        self, subject: str
    ) -> list[DirectoryMembership] | None:
        return None

    async def create_organization(
        self, creator: User, name: str, creator_token: CreatorToken
    ) -> DirectoryOrganization:
        return NOT_IN_A_DIRECTORY

    async def discard_organization(self, organization: DirectoryOrganization) -> None:
        return None

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        return None

    async def created_by(self, workos_organization_id: str) -> str | None:
        return None

    async def creator_role(
        self, organization: DirectoryOrganization, subject: str
    ) -> str | None:
        # Switch's own: its creator is its `org_admin`.
        return ORGANIZATION_ADMIN_ROLE

    async def rename_organization(
        self, organization: Organization, name: str, admin_token: AdminToken
    ) -> str:
        return name

    async def join(self, organization: Organization, user_id: str, role: str) -> None:
        return None

    async def administers(
        self, organization: Organization, subject: str | None
    ) -> bool:
        return True

    async def join_by_link(
        self,
        organization: Organization,
        subject: str | None,
        maker_subject: str | None,
    ) -> None:
        return None

    async def other_admins(
        self, organization: Organization, subject: str | None
    ) -> int | None:
        return None

    async def leave(self, organization: Organization, subject: str | None) -> None:
        return None

    async def set_role(
        self,
        organization: Organization,
        user_id: str,
        role: str,
        change: MemberChange,
    ) -> None:
        return None

    async def remove(
        self, organization: Organization, user_id: str, change: MemberChange
    ) -> None:
        return None

    async def invite(
        self,
        organization: Organization,
        email: str,
        role: str,
        admin_token: AdminToken,
    ) -> DirectoryInvitation:
        raise DirectoryRefusal(NOT_INVITED_HERE)

    async def invitations(
        self, organization: Organization, admin_token: AdminToken
    ) -> list[DirectoryInvitation]:
        raise DirectoryRefusal(NOT_INVITED_HERE)

    async def revoke_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None:
        raise DirectoryRefusal(NOT_INVITED_HERE)

    async def resend_invitation(
        self, organization: Organization, invitation_id: str, admin_token: AdminToken
    ) -> None:
        raise DirectoryRefusal(NOT_INVITED_HERE)
