"""Creating organizations and the workspaces in them.

Two routes create: `POST /organizations` makes an organization and its first
workspace for anyone signed in, and `POST /organizations/current/workspaces`
adds a workspace to an organization its `org_admin` is in. `POST /tenants` is
the first of those under its old name, kept for one release. What they share
is here: the per-person allowance, slugs, and the provisioning itself.

At sign-in, Switch makes and links the row of each directory organization it
does not follow yet (`link_directory_organization`). It makes a "Default"
workspace for each organization linked to a directory
(`ensure_default_workspace`).
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.clients.client_lifecycle_service import (
    ClientLifecycleService,
    TenantIsolationNotInForce,
)
from switch_core.config import SwitchConfig
from switch_core.db.audit import (
    AuditAction,
    OrganizationAuditAction,
    record_audit_event,
    record_organization_audit_event,
)
from switch_core.db.models import Organization, OrganizationMember, Tenant, User
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.organization_store import (
    OrganizationCustomerTaken,
    OrganizationFollowedAlready,
    OrganizationSlugTaken,
    OrganizationStore,
)
from switch_core.db.stores.tenant_store import TenantSlugTaken
from switch_core.db.stores.user_store import UserStore
from switch_core.db.tenant_lookup import organizations_named, tenants_of_organization
from switch_core.gateway.auth import (
    AuthenticatedCaller,
    SignedIn,
    creation_refusal,
    every_workspace_of,
    list_tenant_memberships,
    set_session_cookie,
)
from switch_core.gateway.dependencies import current_telemetry
from switch_core.gateway.directory_errors import (
    CONNECT_IT_AGAIN,
    NOT_IN_IT_ANY_MORE,
    NOTHING_CHANGED,
    OPERATOR_CANNOT_CREATE,
    LicenseFirst,
    directory_failed,
    directory_sign_in_required,
)
from switch_core.gateway.license_acceptance import current_license
from switch_core.gateway.schemas import (
    OrganizationCreateResponse,
    OrganizationSummary,
    TenantMembershipResponse,
)
from switch_core.organization_directory import (
    CreatorToken,
    DirectoryError,
    DirectoryMembership,
    DirectoryOrganization,
    DirectorySignInRequired,
    DirectoryUnavailable,
    OrganizationCreatedNotRead,
    OrganizationDirectory,
)
from switch_core.organization_mirror import (
    ORGANIZATION_CREATED,
    SIGN_IN,
    bring_in_memberships,
    ensure_workspace_memberships,
)
from switch_core.telemetry import emit_safely
from switch_core.telemetry.people import report_workspace_join
from switch_core.tenant_context import no_tenant

logger = logging.getLogger(__name__)

_SLUG_INVALID_CHARS = re.compile(r"[^a-z0-9]+")

# A first choice and this many suffixed ones. Four hex characters make a
# repeat collision on the same name vanishingly unlikely, so running out means
# something other than bad luck is wrong.
_SLUG_ATTEMPTS = 4

_LOCK_NOT_AVAILABLE = "55P03"

# The one workspace of an organization the directory keeps, as the directory
# names it too.
DEFAULT_WORKSPACE_NAME = "Default"
ORGANIZATION_CREATED_SOURCE = ORGANIZATION_CREATED


def _derive_slug(name: str) -> str:
    """A URL-safe slug from an organization's or workspace's name.

    The slug is an identifier, not the name: the row keeps the name its
    creator typed exactly, and a slug that is already taken gets a short
    random suffix (`_slugs` below). A workspace's name may repeat across
    organizations; an organization's may not
    (`refuse_an_organization_name_taken`).
    """
    slug = _SLUG_INVALID_CHARS.sub("-", name.strip().lower()).strip("-")
    if not slug:
        raise HTTPException(
            status_code=400,
            detail="Name must contain at least one letter or digit",
        )
    return slug


def _slugs_for(name: str, *, directory_named: bool) -> list[str]:
    """`_slugs`, but for a name the directory chose, which may have no letter
    or digit a slug can take ("株式会社"), a generic one: the organization
    already exists there, so refusing its name would refuse every retry."""
    if not directory_named or _SLUG_INVALID_CHARS.sub("", name.strip().lower()):
        return _slugs(name)
    return _slugs("organization")


def _slugs(name: str) -> list[str]:
    return _slug_candidates(_derive_slug(name))


def _slug_candidates(base: str) -> list[str]:
    return [base] + [
        f"{base}-{secrets.token_hex(2)}" for _ in range(_SLUG_ATTEMPTS - 1)
    ]


def _no_free_slug(kind: str, name: str) -> HTTPException:
    logger.error(
        "Could not find a free slug for %s %r after %d attempts",
        kind,
        name,
        _SLUG_ATTEMPTS,
    )
    return HTTPException(
        status_code=503, detail=f"Could not create the {kind}; please try again"
    )


async def refuse_a_workspace_name_taken(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: str,
    name: str,
    *,
    renaming: str | None,
) -> None:
    """409 when another of the organization's workspaces is called `name`, in
    any case: two of the same name could not be told apart in the switcher.
    `renaming` is the workspace being renamed, which may take its own name in
    another case. A check made before the change, not a constraint, so two
    made or renamed at the same moment could still share one, which nothing
    breaks.

    `session` is the request's, bound to one of the organization's
    workspaces. It is committed first, so the request holds no connection
    while each workspace is read on a short session of its own."""
    await session.commit()
    wanted = name.strip().casefold()
    for tenant in await every_workspace_of(session_factory, organization_id):
        if tenant.id != renaming and tenant.name.strip().casefold() == wanted:
            organization = await session.get(Organization, organization_id)
            if organization is None:
                raise RuntimeError(
                    f"Organization {organization_id} is not visible here"
                )
            raise HTTPException(
                status_code=409,
                detail=f"{organization.name} already has a workspace called “{tenant.name}”.",
            )


async def refuse_an_organization_name_taken(
    session_factory: async_sessionmaker[AsyncSession], name: str
) -> None:
    """409 when an organization is already called `name`, in any case.

    Two of the same name cannot be told apart, and people of one company who
    each make one end up apart without knowing it. Refusing tells whoever
    asks that the name is in use, and lets the first to take a name keep
    others from it; both are accepted for that. A check made before the
    organization is, not a constraint, so two made at the same moment could
    still share a name."""
    if await organizations_named(session_factory, name):
        raise HTTPException(
            status_code=409,
            detail=(
                f"An organization called “{name.strip()}” already exists. Ask "
                "its admin to invite you, or choose another name."
            ),
        )


async def lock_workspace_allowance(
    session: AsyncSession,
    user_id: str,
    config: SwitchConfig,
    *,
    new_organization: bool,
) -> User:
    """Lock the caller's row and raise 403 unless they may create one more
    workspace, or 409 for a `new_organization` when they have created one
    already (`creation_refusal`). Returns the locked row, for the
    caller to count the creation on.

    Creating a workspace is not just a row: `all_tenant_ids()` drives a fan-out
    per tenant at boot and a sweep every few seconds, so unbounded creation
    buys the deployment steady-state work
    (`docs/old/multi-tenancy-phase2-tenants.md`, §5). A limit of 0 closes
    creation entirely, which is how a deployment that is not ready to offer
    self-service says so; `invite_only` sign-up closes creating organizations.
    What is refused, and why, is `creation_refusal`'s, so
    `GET /auth/session` reports the same answer this enforces.

    The bound is on workspaces created (`users.workspaces_created`), not on
    workspaces administered: a workspace can be handed to another admin, so a
    count of those could be reset by creating, handing over and stepping down,
    over and over. An invitation into someone else's workspace spends nothing.

    The row lock is what makes the check hold under concurrent requests. It
    is taken `NOWAIT`, so a second request from the same person is refused
    with 409 at once rather than holding a pool connection while it waits —
    the request holding the lock needs more connections to provision, and a
    burst of waiters could starve it of them. `FOR NO KEY UPDATE` rather than
    `FOR UPDATE`, because the new admin membership's foreign key takes a key
    share on this same row from another session, and `FOR UPDATE` would make
    the request wait on itself.
    """
    try:
        user = await session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update(key_share=True, nowait=True)
            # The row may already be loaded on this session, read before the
            # lock was taken.
            .execution_options(populate_existing=True)
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise HTTPException(
            status_code=409,
            detail="Another workspace is being created for you; try again shortly",
        ) from exc
    if user is None:
        raise HTTPException(status_code=401, detail="Unknown user")
    refusal = creation_refusal(
        config, user, is_operator=False, new_organization=new_organization
    )
    if refusal is not None:
        raise refusal
    return user


@dataclass(frozen=True)
class PlannedOrganization:
    """An organization the directory has recorded, as Switch is to create it:
    the names it takes (`record_organization`) and their slugs."""

    recorded: DirectoryOrganization
    name: str
    organization_slugs: list[str]
    workspace_name: str
    workspace_slugs: list[str]


async def create_organization_for(
    response: Response,
    caller: AuthenticatedCaller,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    client_lifecycle: ClientLifecycleService,
    config: SwitchConfig,
    creator_token: CreatorToken,
    *,
    name: str,
    workspace_name: str,
    signed_in: SignedIn,
) -> OrganizationCreateResponse:
    """Create an organization and its first workspace for `caller`, count it
    against their allowance, and switch their session into the workspace.

    `session` is unbound: it reads and locks the caller's `users` row, which
    carries no tenant, for the length of a creation that has no tenant yet.
    The platform operator is exempt from the allowance, both because the
    bypass is what `is_operator` means everywhere else (`authz.py`) and
    because the person provisioning for other people is the one caller a
    self-service bound must not stop; nothing is counted for them.

    The directory is asked first, with the allowance checked but not locked:
    it can take a minute (`members_service.py`), and the lock holds a
    connection. The allowance is checked again under the lock before
    Switch's rows are written, and the directory asked to discard what it
    recorded if that refuses. Where the directory creates it, the caller must
    have accepted the current license (`gateway/license_acceptance.py`).
    """
    allowance: User | None = None
    if caller.is_operator and config.organizations_created_in_directory:
        raise HTTPException(status_code=409, detail=OPERATOR_CANNOT_CREATE)
    user = await user_store.get(session, caller.id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    if not caller.is_operator:
        refusal = creation_refusal(
            config, user, is_operator=False, new_organization=True
        )
        if refusal is not None:
            raise refusal
        # Where the organization is made in the shared account, nothing is
        # sent there until its creator has accepted the current license; the
        # dashboard's onboarding asks for it first. Elsewhere the web sign-up
        # asks for it first too, but Console asks for none, so it is not
        # required here.
        if (
            config.organizations_created_in_directory
            and user.license_accepted_version != current_license().version
        ):
            raise LicenseFirst(config)
    subject = (
        await _creator_subject(session, user_store, organization_directory, user)
        if config.organizations_created_in_directory
        else None
    )
    # Nothing is held while the directory is asked.
    await session.commit()
    await refuse_an_organization_name_taken(session_factory, name)
    try:
        planned = await record_organization(
            organization_directory,
            user,
            creator_token,
            name,
            workspace_name,
        )
    except DirectorySignInRequired as error:
        raise directory_sign_in_required(
            error,
            workos_organization_id=None,
            outcome=NOTHING_CHANGED,
            access_ended=False,
        ) from None
    except OrganizationCreatedNotRead as error:
        # Record it as theirs, as for a creation that was read back.
        await user_store.record_created_directory_organization(
            session, user, error.workos_organization_id
        )
        await session.commit()
        raise directory_failed(error, "") from None
    except DirectoryError as error:
        raise directory_failed(error, NOTHING_CHANGED) from None
    role = ORGANIZATION_ADMIN_ROLE
    if planned.recorded.workos_organization_id is not None:
        # Only a server whose organizations are created in the directory is
        # answered with one, and that knows the creator there.
        assert subject is not None
        await user_store.record_created_directory_organization(
            session, user, planned.recorded.workos_organization_id
        )
        await session.commit()
        try:
            found = await organization_directory.creator_role(planned.recorded, subject)
        except DirectoryError as error:
            raise directory_failed(error, CONNECT_IT_AGAIN) from None
        if found is None:
            raise HTTPException(status_code=409, detail=NOT_IN_IT_ANY_MORE)
        role = found
    if not caller.is_operator:
        try:
            user = allowance = await lock_workspace_allowance(
                session, caller.id, config, new_organization=True
            )
        except BaseException:
            await _discard(organization_directory, planned)
            raise
    organization, tenant, made = await create_recorded_organization(
        session_factory,
        user_store,
        organization_store,
        organization_directory,
        client_lifecycle,
        user,
        planned,
        role,
    )
    if allowance is not None and made:
        allowance.workspaces_created += 1
        allowance.organizations_created += 1
    await session.commit()

    await user_store.record_last_tenant(session, user, tenant.id)
    await session.commit()
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        tenant.id,
        signed_in,
    )
    return OrganizationCreateResponse(
        organization=OrganizationSummary(
            id=organization.id,
            slug=organization.slug,
            name=organization.name,
            role=role,
        ),
        workspace=TenantMembershipResponse(
            id=tenant.id,
            slug=tenant.slug,
            name=tenant.name,
            # The directory's organizations are administered through the
            # organization's role alone: their workspaces hold no admin rows.
            role="admin"
            if planned.recorded.workos_organization_id is None
            else "member",
            organization_role=role,
            organization_id=organization.id,
            archived_at=None,
        ),
    )


async def _creator_subject(
    session: AsyncSession,
    user_store: UserStore,
    organization_directory: OrganizationDirectory,
    user: User,
) -> str:
    """The directory's id for `user`, who signs in through it: what its
    memberships and the organization's are read by."""
    issuer = organization_directory.identity_issuer
    subject = (
        None
        if issuer is None
        else await user_store.oidc_subject(session, user.id, issuer)
    )
    if subject is None:
        raise HTTPException(
            status_code=409,
            detail="Sign in through your organization's account before creating "
            "an organization.",
        )
    return subject


async def in_a_directory_organization(
    session: AsyncSession,
    user_store: UserStore,
    organization_directory: OrganizationDirectory,
    user: User,
) -> bool | None:
    """Whether `user` belongs to an organization in the shared account that
    they didn't create (`_member_elsewhere`), or None if that can't be read
    now. The session asks this only for someone in no workspace. For them,
    such an organization is one that did not link at sign-in. Onboarding
    says so and does not offer to create one. Someone not known there belongs
    to none. Commits `session` before the directory is asked."""
    issuer = organization_directory.identity_issuer
    subject = (
        None
        if issuer is None
        else await user_store.oidc_subject(session, user.id, issuer)
    )
    await session.commit()
    if subject is None:
        return False
    try:
        return await _member_elsewhere(organization_directory, subject, user)
    except DirectoryError as error:
        logger.warning(
            "Could not read user %s's organizations for the session: %s",
            user.id,
            error.message,
        )
        return None


async def _member_elsewhere(
    organization_directory: OrganizationDirectory, subject: str, user: User
) -> bool:
    """Whether the person belongs to an organization in the shared account
    that they didn't create (`User.created_directory_organization_id`, or the
    directory's record of who created it). Read live, so an invitation
    accepted since signing in counts."""
    listed = [
        membership.workos_organization_id
        for membership in await organization_directory.memberships_at_sign_in(subject)
        or []
    ]
    if not listed or user.created_directory_organization_id in listed:
        return False
    for workos_organization_id in listed:
        if await organization_directory.created_by(workos_organization_id) == subject:
            return False
    return True


async def record_organization(
    organization_directory: OrganizationDirectory,
    creator: User,
    creator_token: CreatorToken,
    name: str,
    workspace_name: str,
) -> PlannedOrganization:
    """Have the directory record a new organization named `name` for
    `creator` (`organization_directory.py`), before any of Switch's rows are
    written, since the row keeps what the directory knows it by; a
    `DirectoryError` here leaves nothing anywhere.

    An organization the directory keeps has exactly one workspace, named
    `DEFAULT_WORKSPACE_NAME` whatever was asked, and takes the directory's
    name for it: asked again, the directory answers with the one the
    creator made before.
    """
    # Both names are checked before the directory is asked.
    _slugs(workspace_name)
    _slugs(name)
    recorded = await organization_directory.create_organization(
        creator, name, creator_token
    )
    if recorded.workos_organization_id is not None:
        name = recorded.name or name
        workspace_name = DEFAULT_WORKSPACE_NAME
    return PlannedOrganization(
        recorded=recorded,
        name=name,
        organization_slugs=_slugs_for(name, directory_named=recorded.name is not None),
        workspace_name=workspace_name,
        workspace_slugs=_slugs(workspace_name),
    )


async def create_recorded_organization(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    client_lifecycle: ClientLifecycleService,
    creator: User,
    planned: PlannedOrganization,
    role: str,
) -> tuple[Organization, Tenant, bool]:
    """Create the organization `record_organization` planned and the
    workspace to open, with `creator` its `role` (`org_admin` unless the
    directory says otherwise). Answers the organization, the workspace, and
    whether the organization was made now.

    Switch's own organization gets its first workspace with the creator its
    `admin`. One the directory keeps gets its one workspace through
    `ensure_default_workspace`, the path sign-in takes too, and its members,
    the creator included, join it as members: its `org_admin`s administer it
    through the organization. One an organization here already follows (the
    directory answered with the one the creator made before) is opened for
    them instead. If the rows cannot be created for any other reason, the
    directory is asked to discard what it recorded.
    """
    if planned.recorded.workos_organization_id is None:
        try:
            organization, tenant = await _create_organization_rows(
                session_factory,
                user_store,
                organization_store,
                client_lifecycle,
                creator,
                planned.recorded,
                planned.name,
                planned.organization_slugs,
                planned.workspace_name,
                planned.workspace_slugs,
            )
        except BaseException:
            await _discard(organization_directory, planned)
            raise
        return organization, tenant, True
    try:
        organization = await _create_directory_organization_row(
            session_factory, organization_store, creator, planned, role
        )
    except OrganizationFollowedAlready:
        return await _open_followed_organization(
            session_factory, user_store, client_lifecycle, creator, planned, role
        )
    except BaseException:
        await _discard(organization_directory, planned)
        raise
    first_workspace = not await list_tenant_memberships(
        session_factory, user_store, creator.id
    )
    tenant = await _directory_workspace(
        session_factory, user_store, client_lifecycle, organization.id, creator.id
    )
    emit_safely(
        current_telemetry(),
        "workspace_created",
        {"new_organization": True, "is_first_workspace": first_workspace},
    )
    return organization, tenant, True


async def _create_directory_organization_row(
    session_factory: async_sessionmaker[AsyncSession],
    organization_store: OrganizationStore,
    creator: User,
    planned: PlannedOrganization,
    role: str,
) -> Organization:
    """The row of an organization the directory keeps, with its creator a
    `role` member, committed together: the workspace comes after
    (`_directory_workspace`). Raises `OrganizationFollowedAlready` when an
    organization here follows the same one already."""

    async def add_creator(session: AsyncSession, organization: Organization) -> None:
        session.add(
            OrganizationMember(
                organization_id=organization.id, user_id=creator.id, role=role
            )
        )
        await record_organization_audit_event(
            session,
            organization_id=organization.id,
            actor_user_id=creator.id,
            action=OrganizationAuditAction.ORGANIZATION_CREATED,
            target_type="organization",
            target_id=organization.id,
            details={"name": organization.name, "slug": organization.slug},
        )

    return await _insert_directory_organization(
        session_factory,
        organization_store,
        planned.recorded,
        planned.name,
        planned.organization_slugs,
        add_creator,
    )


async def link_directory_organization(
    session_factory: async_sessionmaker[AsyncSession],
    organization_store: OrganizationStore,
    recorded: DirectoryOrganization,
) -> None:
    """At sign-in, make the row of a directory organization that no
    organization here follows yet, with no member. Its members, Default
    workspace and workspace memberships come later, as for any linked
    organization. The row counts against nobody's allowance."""
    assert recorded.name is not None

    async def record_link(session: AsyncSession, organization: Organization) -> None:
        await record_organization_audit_event(
            session,
            organization_id=organization.id,
            actor_user_id=None,
            action=OrganizationAuditAction.LINKED_TO_DIRECTORY,
            target_type="organization",
            target_id=organization.id,
            details={
                "workos_organization_id": recorded.workos_organization_id,
                "customer_id": recorded.customer_id,
                "source": SIGN_IN,
            },
        )

    try:
        await _insert_directory_organization(
            session_factory,
            organization_store,
            recorded,
            recorded.name,
            _slugs_for(recorded.name, directory_named=True),
            record_link,
        )
    except OrganizationFollowedAlready:
        # Another sign-in or a create linked it first.
        return
    except OrganizationCustomerTaken:
        logger.warning(
            "WorkOS organization %s was not linked because another organization "
            "holds its customer %s",
            recorded.workos_organization_id,
            recorded.customer_id,
        )


async def _insert_directory_organization(
    session_factory: async_sessionmaker[AsyncSession],
    organization_store: OrganizationStore,
    recorded: DirectoryOrganization,
    name: str,
    slugs: list[str],
    write_with_it: Callable[[AsyncSession, Organization], Awaitable[None]],
) -> Organization:
    """Insert the row of directory organization `recorded` under the first
    free slug, with what `write_with_it` adds in the same commit."""
    for slug in slugs:
        organization = Organization(
            id=str(uuid.uuid4()),
            name=name,
            slug=slug,
            workos_organization_id=recorded.workos_organization_id,
            customer_id=recorded.customer_id and recorded.customer_id.lower(),
        )
        try:
            async with organization_session(
                session_factory, organization.id
            ) as session:
                await organization_store.create(session, organization)
                await write_with_it(session, organization)
                await session.commit()
        except OrganizationSlugTaken:
            continue
        return organization
    raise _no_free_slug("organization", name)


async def _open_followed_organization(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    client_lifecycle: ClientLifecycleService,
    creator: User,
    planned: PlannedOrganization,
    role: str,
) -> tuple[Organization, Tenant, bool]:
    """The directory answered with an organization here already follows:
    bring the creator into it as the directory has them, as signing in
    does, and open its workspace. Nothing is made."""
    workos_organization_id = planned.recorded.workos_organization_id
    assert workos_organization_id is not None
    listed = (
        await bring_in_memberships(
            session_factory,
            creator.id,
            [DirectoryMembership(workos_organization_id, role)],
        )
    ).listed
    if not listed:
        raise DirectoryUnavailable(
            "The organization your organization's account answered with can't "
            "be found here."
        )
    tenant = await _directory_workspace(
        session_factory, user_store, client_lifecycle, listed[0], creator.id
    )
    async with organization_session(session_factory, listed[0]) as session:
        organization = await session.get(Organization, listed[0])
    if organization is None:
        raise RuntimeError(f"Organization {listed[0]} vanished while opening it")
    return organization, tenant, False


async def _directory_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    client_lifecycle: ClientLifecycleService,
    organization_id: str,
    creator_id: str,
) -> Tenant:
    """The workspace an organization the directory keeps opens on, with the
    creator in it: its Default, made now if it has none
    (`ensure_default_workspace`, waiting for a sign-in making it at the same
    moment rather than making a second), else its first open one."""
    made = await ensure_default_workspace(
        session_factory,
        client_lifecycle,
        user_store,
        organization_id,
        source=ORGANIZATION_CREATED_SOURCE,
        wait_for_lock=True,
        actor_id=creator_id,
    )
    if made is not None:
        return made
    await ensure_workspace_memberships(
        session_factory,
        user_store,
        organization_id,
        user_ids=[creator_id],
        source=ORGANIZATION_CREATED_SOURCE,
    )
    for tenant_id in await tenants_of_organization(session_factory, organization_id):
        async with tenant_session(session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
        if tenant is not None and tenant.archived_at is None:
            return tenant
    raise HTTPException(
        status_code=409,
        detail="Every workspace of this organization is archived. Ask its admin "
        "to restore one.",
    )


async def _discard(
    organization_directory: OrganizationDirectory, planned: PlannedOrganization
) -> None:
    try:
        await organization_directory.discard_organization(planned.recorded)
    except Exception:
        logger.exception(
            "Could not discard organization %r from the directory after "
            "creating it in Switch failed; it is left there",
            planned.name,
        )


async def _create_organization_rows(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    organization_store: OrganizationStore,
    client_lifecycle: ClientLifecycleService,
    creator: User,
    recorded: DirectoryOrganization,
    name: str,
    organization_slugs: list[str],
    workspace_name: str,
    workspace_slugs: list[str],
) -> tuple[Organization, Tenant]:
    """The organization's row, its first workspace and its creator's
    memberships. The organization is committed first, because the workspace
    references it; if the workspace then cannot be created, the organization
    is deleted again."""
    organization: Organization | None = None
    for slug in organization_slugs:
        candidate = Organization(
            id=str(uuid.uuid4()),
            name=name,
            slug=slug,
            workos_organization_id=recorded.workos_organization_id,
            customer_id=recorded.customer_id,
        )
        try:
            async with organization_session(session_factory, candidate.id) as session:
                await organization_store.create(session, candidate)
                await session.commit()
        except OrganizationSlugTaken:
            continue
        organization = candidate
        break
    if organization is None:
        raise _no_free_slug("organization", name)

    try:
        tenant = await _create_tenant(
            client_lifecycle,
            organization.id,
            workspace_name,
            workspace_slugs,
        )
    except BaseException:
        # A failure after the workspace committed leaves it referencing the
        # organization, and the discard is refused; the workspace's own
        # failure is the one to report.
        try:
            await _discard_organization(
                session_factory, organization_store, organization.id
            )
        except Exception:
            logger.exception(
                "Could not discard organization %s after creating its first "
                "workspace %r failed",
                organization.id,
                workspace_name,
            )
        raise

    await _add_creator(
        session_factory,
        user_store,
        tenant,
        creator.id,
        organization_role=ORGANIZATION_ADMIN_ROLE,
        new_organization=organization,
    )
    return organization, tenant


async def create_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    client_lifecycle: ClientLifecycleService,
    organization_id: str,
    creator_id: str,
    name: str,
) -> Tenant:
    """Create a workspace named `name` in `organization_id`, with `creator_id`,
    its `org_admin`, as its `admin`.

    The creator administers it through the organization already; the
    membership row makes them a member there in their own right, as creating
    an organization does for its first workspace, so it stays theirs if they
    stop being `org_admin`.
    """
    tenant = await _create_tenant(client_lifecycle, organization_id, name, _slugs(name))
    await _add_creator(
        session_factory,
        user_store,
        tenant,
        creator_id,
        # Already the organization's `org_admin`, a row joining leaves as it is.
        organization_role="member",
        new_organization=None,
    )
    return tenant


async def ensure_default_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    client_lifecycle: ClientLifecycleService,
    user_store: UserStore,
    organization_id: str,
    *,
    source: str,
    wait_for_lock: bool,
    actor_id: str | None,
) -> Tenant | None:
    """Make the "Default" workspace for a linked organization that has none,
    with every member in it. Returns it, or None if nothing was made.
    `actor_id` is who it is recorded as made by: the organization's creator,
    or None for Switch at a sign-in.

    Nothing is made for an unlinked organization, one with any workspace
    (archived counts), or while another holds the lock and `wait_for_lock`
    is off. It has no admin row because the Org Admins administer it. A
    sign-in skips the lock (`SKIP LOCKED`) so waiting sign-ins don't hold
    pooled connections; creating the organization waits for it, so it never
    makes a second. `NO KEY UPDATE` lets the new workspace's foreign key take
    its key share on the row.
    """
    if await tenants_of_organization(session_factory, organization_id):
        return None
    async with organization_session(session_factory, organization_id) as session:
        organization = await session.scalar(
            select(Organization)
            .where(Organization.id == organization_id)
            .with_for_update(key_share=True, skip_locked=not wait_for_lock)
            .execution_options(populate_existing=True)
        )
        if organization is None or organization.workos_organization_id is None:
            return None
        # Sessions opened under the lock must not inherit its organization binding.
        with no_tenant():
            if await tenants_of_organization(session_factory, organization_id):
                return None
            tenant = await _create_tenant(
                client_lifecycle,
                organization_id,
                DEFAULT_WORKSPACE_NAME,
                _slug_candidates(f"{organization.slug}-default"),
            )
            await _record_default_workspace(
                session_factory, tenant, organization_id, source, actor_id
            )
            await ensure_workspace_memberships(
                session_factory,
                user_store,
                organization_id,
                user_ids=None,
                source=source,
            )
        await session.commit()
    logger.info(
        "Made Default workspace %s for organization %s", tenant.id, organization_id
    )
    return tenant


async def _record_default_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    tenant: Tenant,
    organization_id: str,
    source: str,
    actor_id: str | None,
) -> None:
    details = {"name": tenant.name, "slug": tenant.slug, "source": source}
    async with tenant_session(session_factory, tenant.id) as session:
        await record_audit_event(
            session,
            tenant_id=tenant.id,
            actor_user_id=actor_id,
            action=AuditAction.TENANT_CREATED,
            target_type="tenant",
            target_id=tenant.id,
            details={**details, "organization_id": organization_id},
        )
        await record_organization_audit_event(
            session,
            organization_id=organization_id,
            actor_user_id=actor_id,
            action=OrganizationAuditAction.WORKSPACE_CREATED,
            target_type="workspace",
            target_id=tenant.id,
            details=details,
        )
        await session.commit()


async def _create_tenant(
    client_lifecycle: ClientLifecycleService,
    organization_id: str,
    name: str,
    slugs: list[str],
) -> Tenant:
    for slug in slugs:
        try:
            return await client_lifecycle.create_tenant(name, slug, organization_id)
        except TenantSlugTaken:
            continue
        except TenantIsolationNotInForce as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise _no_free_slug("workspace", name)


async def _add_creator(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    tenant: Tenant,
    creator_id: str,
    *,
    organization_role: str,
    new_organization: Organization | None,
) -> None:
    """Make `creator_id` the new workspace's `admin` and record its creation:
    in the workspace's audit log, and in its organization's, with the
    organization's own creation first when `new_organization` was made for it.

    A transaction of its own, after the workspace's: the tenant row has to be
    committed before `ensure_system_client` can provision against it, and that
    happens inside `ClientLifecycleService.create_tenant`. The gap is real — a
    failure here leaves a workspace nobody belongs to — so it is logged with
    what an operator needs to repair it.
    """
    first_workspace = not await list_tenant_memberships(
        session_factory, user_store, creator_id
    )
    try:
        async with tenant_session(session_factory, tenant.id) as session:
            await user_store.add_membership(
                session,
                tenant_id=tenant.id,
                user_id=creator_id,
                role="admin",
                organization_role=organization_role,
            )
            report_workspace_join(
                session,
                current_telemetry(),
                via="created",
                role="admin",
                person=creator_id,
            )
            await record_audit_event(
                session,
                tenant_id=tenant.id,
                actor_user_id=creator_id,
                action=AuditAction.TENANT_CREATED,
                target_type="tenant",
                target_id=tenant.id,
                details={
                    "name": tenant.name,
                    "slug": tenant.slug,
                    "organization_id": tenant.organization_id,
                },
            )
            assert tenant.organization_id is not None
            if new_organization is not None:
                await record_organization_audit_event(
                    session,
                    organization_id=tenant.organization_id,
                    actor_user_id=creator_id,
                    action=OrganizationAuditAction.ORGANIZATION_CREATED,
                    target_type="organization",
                    target_id=new_organization.id,
                    details={
                        "name": new_organization.name,
                        "slug": new_organization.slug,
                    },
                )
            await record_organization_audit_event(
                session,
                organization_id=tenant.organization_id,
                actor_user_id=creator_id,
                action=OrganizationAuditAction.WORKSPACE_CREATED,
                target_type="workspace",
                target_id=tenant.id,
                details={"name": tenant.name, "slug": tenant.slug},
            )
            await session.commit()
    except Exception:
        logger.error(
            "Workspace %s (slug %s) was created but its admin membership for "
            "user %s was not written: it now has no members and its slug is "
            "taken. Insert the membership to repair it.",
            tenant.id,
            tenant.slug,
            creator_id,
        )
        raise
    emit_safely(
        current_telemetry(),
        "workspace_created",
        {
            "new_organization": new_organization is not None,
            "is_first_workspace": first_workspace,
        },
    )


async def _discard_organization(
    session_factory: async_sessionmaker[AsyncSession],
    organization_store: OrganizationStore,
    organization_id: str,
) -> None:
    """Delete the organization made for a workspace that could not be created."""
    async with organization_session(session_factory, organization_id) as session:
        await organization_store.delete_empty(session, organization_id)
        await session.commit()
