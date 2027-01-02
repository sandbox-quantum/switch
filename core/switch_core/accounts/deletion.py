"""A person deleting their own Switch account.

Everything they own goes, and everything that only names them stops naming
them, so the `users` row can be deleted without any foreign key holding it
back. What other people depend on is handed over or kept: rooms they created
stay, with no owner, for the workspace's admins to manage, and the invitations,
join domains and messaging installs they set up pass to another admin of the
workspace.

What they said in rooms stays, as part of everyone else's conversations, but
no longer under their name: their messages, the copies stored for agents, the
member client that sent them and the Console chat descriptions that listed
them all name a `FORMER_MEMBER_NAME` instead. Invitations addressed to their
e-mail address are deleted in every workspace. A workspace admin can erase
the messages themselves (`retention/erasure.py`); the audit log keeps the
account's id (`docs/design/data-retention.md`).

Nothing is deleted until every refusal has been checked, so a refused deletion
leaves the account exactly as it was. The refusals are the cases where going
ahead would strand something nobody else could reach:

- the server's own administrator account, which the server recreates on every
  start anyway;
- the agent-registration service account (`service_account.deletion_refusal`).
  `AccountDeletion.delete` and `delete_account_rows`, where every account
  deletion ends, refuse it too, with the same `AccountDeletionRefused`, so a
  path that skips the refusal is stopped before it deletes anything;
- a workspace with other people in it whose only admin is this person;
- an organization with other people in it whose only `org_admin` is this
  person. The service account is nobody to hand either to where it can be
  neither made an admin nor removed: the default workspace and its
  organization;
- a cloud machine, whose teardown is driven from its row;
- an active messaging app installed in a workspace nobody else is in, which
  would keep receiving messages for no one.

An organization they were `org_admin` of loses that row before anything
else changes. Once the account is gone, the organization's audit log records
them as removed, and the caller e-mails its admins
(`organization_admin_notices.py`). Nobody is told an account was deleted
before it is.

A workspace the person is alone in is deleted once it is empty
(`workspace_deletion.py`). Rooms they created stay, so a workspace with any
room left, or anything else that refuses its deletion, is left empty instead,
for the operator to see.

A workspace the person has left, or been removed from, can still hold rows
that name them: removing a member deletes their keys and connections but not
what they own there. Those workspaces are found too (`with_former_workspaces`)
and cleared the same way, or the final `DELETE FROM users` would fail on a
foreign key after the other workspaces were already done.

`USER_REFERENCES` names every column that points at a user and how this module
deals with it; a test holds it to the database, so a new column that points at
a user cannot be added without saying what happens to it here.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import Select, case, delete, exists, func, or_, select, update
from sqlalchemy.orm import InstrumentedAttribute

from switch_core.accounts.service_account import deletion_refusal, removal_refusal
from switch_core.accounts.workspace_deletion import (
    WorkspaceDeletionRefused,
    delete_workspace,
)
from switch_core.accounts.workspace_deletion import refusal as workspace_refusal
from switch_core.apps.object_storage import best_effort_delete_workspace_objects
from switch_core.authz import ORGANIZATION_ADMIN_ROLE, Principal
from switch_core.bridges.resource.service import ReferenceTypeInUseError
from switch_core.connections.broker import ServiceError
from switch_core.db.audit import (
    PLATFORM_OPERATOR_COMMAND,
    AuditAction,
    OrganizationAuditAction,
    ServerAuditAction,
    record_audit_event,
    record_organization_audit_event,
    record_server_audit_event,
)
from switch_core.db.base import Base
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentControllerEnrollmentCode,
    AgentControllerOperation,
    AgentDefinition,
    Client,
    CloudMachine,
    Document,
    ExternalUser,
    ExternalUserClaim,
    HostedMigration,
    Invitation,
    LegacySkill,
    MachineWorkspace,
    MessagingInstall,
    MessagingInstallState,
    OidcIdentity,
    Organization,
    OrganizationMember,
    Package,
    Reference,
    ReferenceType,
    Room,
    SealedProviderLogin,
    ServerAuditEvent,
    ServiceAppCredential,
    ServiceGrant,
    ServiceTokenIssuance,
    Skill,
    SkillFile,
    Template,
    Tenant,
    TenantJoinDomain,
    TenantMember,
    User,
    WorkspaceServiceSetting,
    require_tenant_id,
)
from switch_core.db.rls_ddl import GLOBAL_TABLES
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.erasure_store import FORMER_MEMBER_NAME, ErasureStore
from switch_core.db.stores.hosted_machine_store import lock_claims
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.invitation_revocation import revoke_invitations_made_by
from switch_core.organization_admin_notices import (
    AdminChange,
    AdminChangeKind,
    OrganizationAdminNotices,
    Person,
)
from switch_core.skill_delivery import restart_agents_on_commit
from switch_core.skill_storage import (
    best_effort_delete_workspace_skill_objects,
    get_skill_blob_store,
)
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.hosted_migration import (
    hand_over_leftovers,
    leftovers_of,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.accounts.organization_purge import PurgeOutcome
    from switch_core.bridges.resource.service import ResourceService
    from switch_core.connections.broker import ServiceBroker
    from switch_core.connections.sign_in_flows import SignInFlows
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.api_key_store import ApiKeyStore
    from switch_core.db.stores.organization_store import OrganizationStore
    from switch_core.db.stores.template_store import TemplateStore
    from switch_core.db.stores.user_store import UserStore

logger = logging.getLogger(__name__)

Handling = Literal[
    "deleted",
    "handed over",
    "cleared",
    "refused",
    "database cascades",
    "database clears",
]

# Every column with a foreign key to `users.id`, and what deleting the account
# does with it. `test_account_deletion_covers_every_user_reference` reads the
# database's own catalogue and fails on any column missing here.
USER_REFERENCES: dict[tuple[str, str], Handling] = {
    ("tenant_members", "user_id"): "deleted",
    ("oidc_identities", "user_id"): "deleted",
    ("identity_sessions", "user_id"): "database cascades",
    ("api_keys", "user_id"): "deleted",
    # Torn down first (`tear_down_machines`), then deleted with the account.
    ("cloud_machines", "owner_id"): "deleted",
    ("hosted_migrations", "owner_id"): "database cascades",
    # A person's own updates of their cloud device go with them (and with the
    # machine, torn down above); each press's audit row (`hosted.box_update_now`)
    # names the box by keyed id and stays, as every audit row does.
    ("box_update_requests", "requested_by"): "database cascades",
    ("machine_workspaces", "owner_id"): "deleted",
    ("invitations", "created_by"): "handed over",
    ("tenant_join_domains", "created_by"): "handed over",
    ("agents", "owner_id"): "deleted",
    ("skills", "created_by"): "cleared",
    ("user_skills", "owner_id"): "deleted",
    # A copy somebody else kept of this person's shared skill stays theirs; the
    # pointer back to the original owner goes with the account.
    ("user_skills", "kept_from_owner_id"): "database clears",
    # What they were told about a skill a workspace admin removed goes with them.
    ("skill_removal_notices", "user_id"): "database cascades",
    # A skill they attached to a room stays on it; who attached it is forgotten.
    ("room_user_skills", "attached_by"): "database clears",
    ("rooms", "created_by"): "cleared",
    ("rooms", "owner_id"): "cleared",
    ("rooms", "frozen_by"): "database clears",
    ("references", "owner_id"): "deleted",
    ("reference_types", "owner_id"): "deleted",
    ("documents", "owner_id"): "deleted",
    ("templates", "owner_id"): "deleted",
    ("packages", "owner_id"): "deleted",
    ("messaging_installs", "installed_by_user_id"): "handed over",
    ("messaging_install_states", "created_by_user_id"): "deleted",
    ("agent_controllers", "owner_id"): "deleted",
    ("agent_controller_enrollment_codes", "owner_id"): "deleted",
    ("agent_definitions", "owner_id"): "deleted",
    ("agent_controller_operations", "created_by"): "deleted",
    ("sealed_provider_logins", "sealed_by"): "deleted",
    ("service_grants", "created_by"): "deleted",
    ("agent_secrets", "owner_user_id"): "database cascades",
    ("agent_secret_grants", "granted_by"): "database cascades",
    ("workspace_service_settings", "updated_by"): "handed over",
    ("service_app_credentials", "updated_by"): "handed over",
    ("provider_connections", "user_id"): "database cascades",
    ("organization_members", "user_id"): "database cascades",
    ("template_installs", "owner_id"): "database cascades",
    ("external_user_claims", "user_id"): "database cascades",
    ("external_user_link_requests", "user_id"): "database cascades",
    ("external_user_link_requests", "requested_by_user_id"): "database clears",
    ("chat_operations", "user_id"): "database cascades",
    ("chat_hidden", "user_id"): "database cascades",
    ("chat_owner_grants", "user_id"): "database cascades",
    ("room_admins", "user_id"): "database cascades",
    ("room_admins", "granted_by"): "database clears",
    ("chat_reads", "user_id"): "database cascades",
    ("service_connections", "user_id"): "database cascades",
    ("custom_connectors", "owner_id"): "database cascades",
    # A app, an item and an app stay the workspace's, by a former member.
    ("apps", "created_by"): "database clears",
    ("room_items", "created_by"): "database clears",
    ("sign_in_flows", "user_id"): "database cascades",
    ("browser_handoffs", "user_id"): "database cascades",
    # A schedule speaks for its author, so it goes with them.
    ("room_schedules", "author_id"): "database cascades",
    # Kept only to count what someone sent support, so nothing to hand over.
    ("support_requests", "user_id"): "database cascades",
    # The card stays answered, by a former member.
    ("card_answers", "answered_by_user_id"): "database clears",
    ("clients", "user_id"): "cleared",
    ("organization_app_credentials", "updated_by"): "database clears",
    ("organization_service_settings", "updated_by"): "database clears",
    ("organization_trust_settings", "updated_by"): "database clears",
    ("tenants", "archived_by"): "database clears",
    ("users", "suspended_by"): "database clears",
    ("agents", "suspended_by"): "database clears",
    ("tenant_retention_policies", "updated_by_user_id"): "database clears",
    ("person_erasures", "requested_by_user_id"): "database clears",
    ("hidden_official_templates", "hidden_by"): "database clears",
    ("hidden_official_apps", "hidden_by"): "database clears",
    ("public_sandboxes", "created_by_user_id"): "database clears",
    ("template_run_records", "run_by"): "database clears",
}


#: How many of the person's messages are renamed per transaction.
RENAME_BATCH = 1000

# What a workspace keeps needing from the person, by what to call it and the
# column naming them: it passes to their successor, or goes with them when
# nobody is left to take it over (`AccountDeletion._hand_over`).
HANDED_OVER: dict[str, InstrumentedAttribute[str]] = {
    "invitation": Invitation.created_by,
    "join domain": TenantJoinDomain.created_by,
    "messaging app install": MessagingInstall.installed_by_user_id,
    "connector setting": WorkspaceServiceSetting.updated_by,
}

# The role recorded for a workspace the person is no longer a member of.
FORMER_MEMBER = "former member"


def _holds_rows_in_workspace(tenant_id: str, user_id: str) -> Select[tuple[bool]]:
    """Whether any row this module deals with in `tenant_id` names `user_id`.

    The columns come from `USER_REFERENCES`, so a column added there is
    probed here too. Membership is left out: a former member has none. Names
    its tenant as well as relying on the policy, so a connection the policy
    does not apply to cannot find another workspace's rows."""
    probes = [
        exists().where(
            Base.metadata.tables[table].c.tenant_id == tenant_id,
            Base.metadata.tables[table].c[column] == user_id,
        )
        for (table, column), handling in USER_REFERENCES.items()
        if table not in GLOBAL_TABLES
        and table != "tenant_members"
        and handling not in ("database cascades", "database clears")
    ]
    return select(or_(*probes))


def _reference_type_heir(slug: str, user_id: str) -> Select[tuple[str]]:
    """Who a reference type in use passes to: an admin of the workspace who
    has a reference of that type, else whoever owns the oldest such
    reference; ties go to the oldest reference, then the lowest id."""
    rank = case((TenantMember.role == "admin", 0), else_=1)
    return (
        select(Reference.owner_id)
        .outerjoin(
            TenantMember,
            (TenantMember.tenant_id == Reference.tenant_id)
            & (TenantMember.user_id == Reference.owner_id),
        )
        .where(Reference.type == slug, Reference.owner_id != user_id)
        .order_by(rank, Reference.created_at, Reference.id)
        .limit(1)
    )


async def workspaces_naming(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    skip: set[str],
) -> list[str]:
    """Every workspace outside `skip` that still holds a row naming
    `user_id`, membership aside: what a former member left behind."""
    found = []
    for tenant_id in sorted(await all_tenant_ids(session_factory)):
        if tenant_id in skip:
            continue
        async with tenant_session(session_factory, tenant_id) as session:
            if await session.scalar(_holds_rows_in_workspace(tenant_id, user_id)):
                found.append(tenant_id)
    return found


async def delete_account_rows(
    session_factory: async_sessionmaker[AsyncSession],
    session: AsyncSession,
    user: User,
    admin_email: str,
) -> None:
    """Delete the `users` row and what only it holds outside every
    workspace, once no workspace row names the account any more. Invitations
    to its address go in every workspace, in their own transactions; the rest
    is on `session`, which the caller commits. Raises
    `AccountDeletionRefused`, before anything is deleted, for an account no
    path may delete (`refuse_undeletable`)."""
    refuse_undeletable(user)
    for tenant_id in sorted(await all_tenant_ids(session_factory)):
        async with (
            tenant_session(session_factory, tenant_id) as own,
            own.begin(),
        ):
            await own.execute(
                delete(Invitation).where(
                    Invitation.tenant_id == tenant_id,
                    func.lower(Invitation.email) == user.email.lower(),
                )
            )
    await _hand_over_server_settings(session, user.id, admin_email)
    await session.execute(delete(OidcIdentity).where(OidcIdentity.user_id == user.id))
    await session.execute(
        delete(CloudMachine).where(
            CloudMachine.owner_id == user.id, CloudMachine.state == "deleted"
        )
    )
    await session.execute(delete(User).where(User.id == user.id))


async def _hand_over_server_settings(
    session: AsyncSession, user_id: str, admin_email: str
) -> None:
    """A service app the person last saved for the whole server stays, as
    last saved by the server's administrator account, which outlives every
    other account."""
    saved = await session.scalar(
        select(ServiceAppCredential.service)
        .where(ServiceAppCredential.updated_by == user_id)
        .limit(1)
    )
    if saved is None:
        return
    admin_id = await session.scalar(
        select(User.id).where(func.lower(User.email) == admin_email.lower())
    )
    if admin_id is None:
        raise RuntimeError(
            f"The server's administrator account ({admin_email}) is missing, "
            "so the service apps a deleted account last saved have nobody to pass to."
        )
    await session.execute(
        update(ServiceAppCredential)
        .where(ServiceAppCredential.updated_by == user_id)
        .values(updated_by=admin_id)
    )


@dataclass(frozen=True)
class Named:
    id: str
    name: str


def _named(rows: Iterable[tuple[str, str]]) -> list[Named]:
    """`rows` of (id, name), by name then id."""
    return sorted((Named(id, name) for id, name in rows), key=lambda n: (n.name, n.id))


@dataclass(frozen=True)
class Held:
    """What the person holds in a workspace that deleting the account stops
    or archives first: their agents, their machines' controllers and their
    open chats."""

    agents: list[Named]
    controllers: list[Named]
    chats: list[Named]

    def __bool__(self) -> bool:
        return bool(self.agents or self.controllers or self.chats)


@dataclass(frozen=True)
class WorkspacePreview:
    """What deleting the account would do in one workspace, found the way
    the deletion finds it there, before anything changes."""

    held: Held
    # Deleted, by label.
    api_keys: list[Named]
    # Removed, and each sign-in revoked at its vendor, by service.
    services: list[str]
    # Open rooms they created or own, besides `held.chats`: they stay, with
    # no owner, for the workspace's admins to manage.
    rooms: list[Named]
    # The e-mail of who takes over `handed_over`; None when nobody can, and
    # it is deleted instead.
    successor: str | None
    # How many of each kind in `HANDED_OVER` name the person, kinds with none
    # left out.
    handed_over: dict[str, int]


class AgentKeys(Protocol):
    def invalidate(self, key_hash: str) -> None: ...


class AgentRemoval(Protocol):
    """Deletes one of the person's agents, and forgets a key deleted with
    them. The agent bridge's (`AgentCore`)."""

    @property
    def api_key_cache(self) -> AgentKeys: ...

    async def delete_agent(
        self, *, agent_id: str | None = None, agent_name: str | None = None
    ) -> object: ...


class ChatArchive(Protocol):
    """Archives the person's chats in a workspace. The room service's."""

    async def set_rooms_archived(
        self,
        tenant_id: str,
        room_ids: Collection[str],
        archived: bool,
        *,
        acting_user_id: str | None,
    ) -> list[str]: ...


class TenantClients(Protocol):
    """Stops the clients the server runs for a deleted workspace, here and in
    every other process. The client lifecycle's."""

    async def reconcile_tenant(self, tenant_id: str) -> None: ...

    def announce(self, tenant_id: str) -> None: ...


class ControllerRevoker(Protocol):
    """Revokes a machine, as removing it in Switch Console does. Agent
    management's, handed over by the wiring: core does not import it."""

    async def revoke_controller(
        self, session: AsyncSession, tenant_id: str, owner_id: str, controller_id: str
    ) -> None: ...


class AccountDeletionRefused(Exception):
    """Deleting the account would strand something; the message says what to
    do first, in words for the person."""


def _alone(
    members: Sequence[tuple[User, TenantMember]], user_id: str, tenant_id: str
) -> bool:
    """Whether nobody but `user_id` is among `members` of `tenant_id` to hand
    the workspace to. A member who can't be removed from it
    (`service_account.removal_refusal`) can't be made an admin either, so is
    nobody to hand it to."""
    return all(
        member.id == user_id or removal_refusal(member, tenant_id) is not None
        for member, _ in members
    )


async def _default_organization_id(
    session_factory: async_sessionmaker[AsyncSession],
) -> str | None:
    """The organization the default workspace belongs to. Read before any
    lock is taken, on a session of its own."""
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        return await session.scalar(
            select(Tenant.organization_id).where(Tenant.id == TENANT_ZERO_ID)
        )


async def _others_in_organization(
    session: AsyncSession,
    organization_id: str,
    user_id: str,
    default_organization_id: str | None,
) -> list[str]:
    """The roles of everyone in `organization_id` but `user_id` it could be
    handed to. In the default workspace's organization the service account is
    not one: it can be neither made an `org_admin` nor removed there
    (`service_account.removal_refusal`)."""
    rows = await session.execute(
        select(OrganizationMember.role, User)
        .join(User, User.id == OrganizationMember.user_id)
        .where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id != user_id,
        )
    )
    return [
        role
        for role, other in rows.tuples()
        if organization_id != default_organization_id
        or removal_refusal(other, TENANT_ZERO_ID) is None
    ]


def refuse_undeletable(user: User) -> None:
    """Raise `AccountDeletionRefused` for an account no path may delete
    (`service_account.deletion_refusal`): the guard every deletion path runs
    before it changes anything, whether or not it asked `refusal` first."""
    refusal = deletion_refusal(user)
    if refusal is not None:
        raise AccountDeletionRefused(refusal)


#: What a deletion or reset waiting on its cloud machines says: no ids, so a
#: client can show it as it is. The ids are in `AccountDeletionWaiting.waiting`.
MACHINES_WAITING = (
    "Your cloud box and its files are still being removed. Ask again shortly to finish."
)


class AccountDeletionWaiting(AccountDeletionRefused):
    """The deletion (or reset) waits on something outside Switch, its cloud
    machines being torn down most often; nothing more was deleted, and asking
    again finishes it. The message is a plain sentence for the person;
    `waiting` names what's left, with ids, for logs and the operator."""

    def __init__(self, message: str, waiting: list[str]) -> None:
        super().__init__(message)
        self.waiting = waiting


class MachineTeardown(Protocol):
    """The organization purge's per-account teardown
    (`OrganizationPurge.tear_down_machines_of`), the one path that removes
    an account's cloud machines; core wires it in."""

    async def machine_refusals(self, user_id: str, tenant_ids: set[str]) -> list[str]:
        """Why the account's machines can't be torn down now. Reads only."""
        ...

    async def tear_down_machines_of(
        self, user_id: str, tenant_ids: set[str]
    ) -> PurgeOutcome: ...


@dataclass(frozen=True)
class MachineNotice:
    """What a confirm dialog tells the person about their cloud machines:
    which kind they have, if any (`box`, or `vm` for a v1 machine), how many
    are live (`boxes`: a box per workspace they use; a v1 machine counts one), and whether
    a copy from before a move to a box is still kept."""

    kind: Literal["box", "vm"] | None
    boxes: int
    pre_move_copy: bool


class AccountDeletionIncomplete(Exception):
    """Deleting the account failed partway. Each workspace is left in its own
    transaction, so the ones in `completed` stay left; the account itself and
    every other workspace are as they were. The cause is chained.

    The person's `org_admin` rows went first and stay gone, so
    `admin_changes` is what to e-mail those organizations' admins, unsent,
    as `AccountDeletion.delete` returns on success: a retry finds no admin
    role left to tell them about."""

    def __init__(
        self, user_id: str, completed: list[Workspace], admin_changes: list[AdminChange]
    ) -> None:
        super().__init__(
            f"Deleting the account of user {user_id} failed after leaving "
            f"{len(completed)} workspace(s)"
        )
        self.user_id = user_id
        self.completed = completed
        self.admin_changes = admin_changes


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str
    role: str


def _by_command(actor_id: str | None) -> dict[str, bool]:
    """Marks an audit event of a deletion a platform operator's server
    command asked for, which names no actor."""
    return {PLATFORM_OPERATOR_COMMAND: True} if actor_id is None else {}


def is_server_administrator(user: User, admin_email: str) -> bool:
    """The server's administrator account: the one at the configured admin
    e-mail, which the server recreates every time it starts, so it is never
    deleted or made a regular account. Any other platform operator may be
    either, by another operator."""
    return user.email.lower() == admin_email.lower()


async def operators_besides(session: AsyncSession, user_id: str) -> int:
    """How many platform operator accounts there are other than `user_id`.
    `users` carries no tenant, so any session reads it."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.role == "admin", User.id != user_id)
        )
    ) or 0


@dataclass
class AccountDeletion:
    session_factory: async_sessionmaker[AsyncSession]
    protocol: AgentRemoval
    management: ControllerRevoker | None
    broker: ServiceBroker
    resources: ResourceService
    rooms: ChatArchive
    sign_in_flows: SignInFlows
    users: UserStore
    organizations: OrganizationStore
    agents: AgentStore
    api_keys: ApiKeyStore
    templates: TemplateStore
    clients: TenantClients
    admin_email: str
    # Who is e-mailed about the `org_admin` rows a deletion takes: by the
    # caller, with what `delete` returns, once it holds no connection.
    admin_notices: OrganizationAdminNotices
    # Tears the account's cloud machines down before anything else changes.
    machines: MachineTeardown

    async def with_former_workspaces(
        self, user_id: str, workspaces: list[Workspace]
    ) -> list[Workspace]:
        """`workspaces`, the person's memberships, plus every other workspace
        that still holds a row naming them, as `FORMER_MEMBER`."""
        former: list[Workspace] = []
        for tenant_id in await workspaces_naming(
            self.session_factory, user_id, {workspace.id for workspace in workspaces}
        ):
            async with tenant_session(self.session_factory, tenant_id) as session:
                tenant = await session.get(Tenant, tenant_id)
                if tenant is None:
                    raise RuntimeError(f"Workspace {tenant_id} vanished during lookup")
                former.append(
                    Workspace(id=tenant_id, name=tenant.name, role=FORMER_MEMBER)
                )
        return [*workspaces, *former]

    async def refusal(
        self, session: AsyncSession, user: User, workspaces: list[Workspace]
    ) -> str | None:
        """Why the account cannot be deleted now, or None when it can. A
        cloud machine is no refusal: the deletion tears it down first, unless
        it can't be (a move to a box under way, or a box serving a workspace
        the person isn't in)."""
        reason = await self.refusal_besides_machines(user, workspaces)
        if reason is not None:
            return reason
        refusals = await self.machines.machine_refusals(
            user.id, {workspace.id for workspace in workspaces}
        )
        return " ".join(refusals) if refusals else None

    async def machine_notice(self, user_id: str) -> MachineNotice:
        """The cloud machine facts a confirm dialog words its warning by."""
        async with self.session_factory() as session:
            backends = list(
                await session.scalars(
                    select(CloudMachine.backend)
                    .where(
                        CloudMachine.owner_id == user_id,
                        CloudMachine.state != "deleted",
                    )
                    .order_by(CloudMachine.created_at.desc())
                )
            )
            move = await session.get(HostedMigration, user_id)
        kind = backends[0] if backends else None
        machine_kind: Literal["box", "vm"] | None = (
            "box" if kind == "box" else "vm" if kind == "vm" else None
        )
        return MachineNotice(
            kind=machine_kind,
            boxes=len(backends),
            # What the hand-over hands over, so the two can't disagree.
            pre_move_copy=move is not None and any(leftovers_of(move).values()),
        )

    async def tear_down_machines(
        self,
        user: User,
        workspaces: list[Workspace],
        actor_id: str | None,
        *,
        reset: bool,
    ) -> None:
        """Tear the account's cloud machines down, the first thing a deletion
        or a reset changes, through the purge's one path: each live machine
        wanted deleted and its controllers revoked, then a wait until it's
        gone and each box's disk confirmed removed. Raises
        `AccountDeletionWaiting` until then, having deleted nothing else;
        asking again finishes it. `AccountDeletionRefused` for a machine that
        can't be torn down, before anything changes.

        From the first call, `users.hosted_deleting_at` holds off any claim
        for the account (a sign-in mid-wait reviving the box), recorded once
        in the server's audit log with who asked. The caller clears it if
        the account outlives the reset (`clear_deleting`)."""
        tenant_ids = {workspace.id for workspace in workspaces}
        refusals = await self.machines.machine_refusals(user.id, tenant_ids)
        if refusals:
            raise AccountDeletionRefused(" ".join(refusals))
        await self._mark_deleting(user.id, actor_id, reset=reset)
        outcome = await self.machines.tear_down_machines_of(user.id, tenant_ids)
        for warning in outcome.warnings:
            logger.warning("Deleting user %s: %s", user.id, warning)
        if not outcome.finished:
            logger.info(
                "Deleting user %s waits on: %s", user.id, " ".join(outcome.waiting)
            )
            raise AccountDeletionWaiting(MACHINES_WAITING, list(outcome.waiting))
        # Its machines are gone: what a finished move left outside Switch is
        # handed to the operator, and the move's row, which holds a machine
        # row, goes before the account's rows do.
        with no_tenant():
            async with self.session_factory() as session:
                await hand_over_leftovers(session, user.id, actor_id)
                await session.commit()

    async def _mark_deleting(
        self, user_id: str, actor_id: str | None, *, reset: bool
    ) -> None:
        """Set the hold on claims, always: under the claims lock every claim
        takes, so a claim under way commits first (the teardown, reading
        after this, finds what it made) and none after it misses the mark,
        even for an account with no machine yet. Audited once, and only for
        an account with a machine, so one without deletes as before."""
        async with self.session_factory() as session:
            await lock_claims(session)
            marked = await session.execute(
                update(User)
                .where(User.id == user_id, User.hosted_deleting_at.is_(None))
                .values(hosted_deleting_at=func.now())
            )
            has_machines = (
                await session.scalar(
                    select(CloudMachine.id)
                    .where(CloudMachine.owner_id == user_id)
                    .limit(1)
                )
            ) is not None
            audited = (
                await session.scalar(
                    select(ServerAuditEvent.id)
                    .where(
                        ServerAuditEvent.action
                        == ServerAuditAction.USER_MACHINES_TEARDOWN,
                        ServerAuditEvent.target_id == user_id,
                        # This deletion's, not an earlier reset's.
                        ServerAuditEvent.occurred_at
                        >= select(User.hosted_deleting_at)
                        .where(User.id == user_id)
                        .scalar_subquery(),
                    )
                    .limit(1)
                )
            ) is not None
            # Once per deletion: on the ask that set the mark, or the first
            # ask to find a machine (one a claim made meanwhile).
            if has_machines and (marked.rowcount or not audited):  # type: ignore[attr-defined]
                await record_server_audit_event(
                    session,
                    actor_user_id=actor_id,
                    action=ServerAuditAction.USER_MACHINES_TEARDOWN,
                    target_type="user",
                    target_id=user_id,
                    details={
                        "requested_by": "self"
                        if actor_id == user_id
                        else ("command" if actor_id is None else "operator"),
                        "for": "reset" if reset else "deletion",
                        **_by_command(actor_id),
                    },
                )
            await session.commit()

    async def clear_deleting(self, user_id: str) -> None:
        """Lift the hold on claims, for an account that outlives its reset,
        or a deletion refused after its teardown."""
        async with self.session_factory() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(hosted_deleting_at=None)
            )
            await session.commit()

    async def refusal_besides_machines(
        self, user: User, workspaces: list[Workspace]
    ) -> str | None:
        """`refusal`, for a caller that tears the account's cloud machines
        down itself."""
        if is_server_administrator(user, self.admin_email):
            return (
                "This is Switch's administrator account, which can't be "
                "deleted. Switch recreates it every time it starts."
            )
        refusal = deletion_refusal(user)
        if refusal is not None:
            return refusal
        if user.role == "admin":
            async with self.session_factory() as session:
                others = await operators_besides(session, user.id)
            if others == 0:
                return (
                    "This is the server's only platform operator account. Add "
                    "another platform operator first."
                )
        for workspace in workspaces:
            reason = await self._workspace_refusal(user, workspace)
            if reason is not None:
                return reason
        return None

    async def _workspace_refusal(self, user: User, workspace: Workspace) -> str | None:
        async with tenant_session(self.session_factory, workspace.id) as session:
            organization_refusal = await self.organization_refusal(
                session, user, workspace.id
            )
            if organization_refusal is not None:
                return organization_refusal
            members = await self.users.list_tenant_members(session)
            # A former member is never alone in a workspace: what they left
            # there is handed over or cleared like anything else they left.
            alone = workspace.role != FORMER_MEMBER and _alone(
                members, user.id, workspace.id
            )
            # Counted without a lock, which would end with this session anyway:
            # the deletion counts again with the rows locked before it removes
            # anything (`_still_not_the_last_admin`).
            if (
                not alone
                and await self.users.tenant_role(session, workspace.id, user.id)
                == "admin"
                and await self.users.count_admins(session) <= 1
            ):
                return (
                    f"You're the only admin of {workspace.name}, which has other "
                    "users. Make one of them an admin first."
                )
            if alone:
                platform = await session.scalar(
                    select(MessagingInstall.platform).where(
                        MessagingInstall.installed_by_user_id == user.id,
                        MessagingInstall.status == "active",
                    )
                )
                if platform is not None:
                    return (
                        f"{workspace.name} is connected to {platform.title()} and "
                        "nobody else is in it. Disconnect it first."
                    )
        return None

    async def organization_refusal(
        self, session: AsyncSession, user: User, tenant_id: str
    ) -> str | None:
        """Refuse the last `org_admin` of the organization `tenant_id` belongs
        to while anyone else is in it: nobody would be left to run it."""
        if (
            await self.users.organization_role(session, tenant_id, user.id)
            != ORGANIZATION_ADMIN_ROLE
        ):
            return None
        tenant = await session.get(Tenant, tenant_id)
        assert tenant is not None and tenant.organization_id is not None
        organization = await session.get(Organization, tenant.organization_id)
        assert organization is not None
        roles = set(
            await _others_in_organization(
                session,
                organization.id,
                user.id,
                await _default_organization_id(self.session_factory),
            )
        )
        if not roles or ORGANIZATION_ADMIN_ROLE in roles:
            return None
        return (
            f"You're the only organization admin of {organization.name}, which "
            "has other users. Make one of them an organization admin, or remove "
            "them from it, first."
        )

    async def delete(
        self,
        session: AsyncSession,
        user: User,
        workspaces: list[Workspace],
        actor_id: str | None,
        *,
        delete_messages: bool = False,
    ) -> list[AdminChange]:
        """Delete the account. `session` is the caller's, and carries the
        deletion of the rows that belong to no workspace; the caller has
        checked `refusal` first. `actor_id` is who asked: the person
        themselves, or the server's operator; each workspace's audit log names
        them. None is a platform operator's server command
        (`switch-accounts delete`), which the events say instead
        (`PLATFORM_OPERATOR_COMMAND`).

        The person's `org_admin` rows go first (`_leave_organizations_as_admin`).
        Each of those organizations records the removal in its audit log only
        once the account's own rows have committed, as removed because the
        account was deleted; a deletion that fails partway records it there
        as removed by a deletion that did not finish, since the row is gone
        either way. Returns what to e-mail those organizations' admins,
        unsent: the caller sends it (`admin_notices.send_all`) once it holds
        no connection, so a slow relay holds none. A deletion that fails
        partway carries its own (`AccountDeletionIncomplete.admin_changes`),
        which the caller sends too.

        Raises `AccountDeletionRefused` before anything is changed for an
        account no path may delete (`refuse_undeletable`), or if an
        organization's last `org_admin` check no longer holds, and
        `AccountDeletionIncomplete` when it fails partway."""
        refuse_undeletable(user)
        user_id = user.id
        target = Person(user.id, user.name, user.email)
        actor = target if actor_id == user.id else await self._person(actor_id)
        await self.tear_down_machines(user, workspaces, actor_id, reset=False)
        try:
            organizations = await self._leave_organizations_as_admin(user, workspaces)
        except AccountDeletionRefused:
            # Nothing of the account but its machines went: it can claim again.
            await self.clear_deleting(user_id)
            raise
        completed: list[Workspace] = []
        try:
            for workspace in workspaces:
                await self._leave_workspace(
                    user, workspace, actor_id, delete_messages=delete_messages
                )
                completed.append(workspace)
            await delete_account_rows(
                self.session_factory, session, user, self.admin_email
            )
            await session.commit()
        except Exception as error:
            await self._record_organization_removals(
                organizations, user_id, actor_id, "account_deletion_incomplete"
            )
            raise AccountDeletionIncomplete(
                user_id,
                completed,
                [
                    AdminChange(
                        organization_id=organization_id,
                        kind=AdminChangeKind.ACCOUNT_DELETION_INCOMPLETE,
                        target=target,
                        actor=actor,
                        reason=None,
                    )
                    for organization_id in organizations
                ],
            ) from error
        await self._record_organization_removals(
            organizations, user_id, actor_id, "account_deleted"
        )
        logger.info(
            "Deleted the account of user %s at the request of %s",
            user_id,
            "a platform operator command" if actor_id is None else actor_id,
        )
        return [
            AdminChange(
                organization_id=organization_id,
                kind=AdminChangeKind.ACCOUNT_DELETED,
                target=target,
                actor=actor,
                reason=None,
            )
            for organization_id in organizations
        ]

    async def _leave_organizations_as_admin(
        self, user: User, workspaces: list[Workspace]
    ) -> list[str]:
        """Take the person's `org_admin` rows away, each under the lock every
        write that could leave an organization without an `org_admin` takes
        (`OrganizationStore.lock_admins`), so `refusal` holds against another
        admin stepping down at the same moment. Every check runs before any
        row goes. Only Switch's rows go here; the person's memberships at
        WorkOS are removed once the account is gone
        (`own_organizations.py`). Returns the organizations, by id.

        The audit log is written later, by `delete`: what it says depends on
        whether the rest of the deletion succeeds."""
        organizations = await self.organizations_administered(user.id, workspaces)
        if not organizations:
            return []
        default_organization_id = await _default_organization_id(self.session_factory)
        async with AsyncExitStack() as stack:
            held = []
            for organization_id in sorted(organizations):
                session = await stack.enter_async_context(
                    organization_session(self.session_factory, organization_id)
                )
                held.append((organization_id, session))
                admins = await self.organizations.lock_admins(session, organization_id)
                still_admin = (
                    await self.organizations.role(session, organization_id, user.id)
                    == ORGANIZATION_ADMIN_ROLE
                )
                others = await _others_in_organization(
                    session, organization_id, user.id, default_organization_id
                )
                if still_admin and admins <= 1 and others:
                    organization = await session.get(Organization, organization_id)
                    assert organization is not None
                    raise AccountDeletionRefused(
                        f"You're the only organization admin of {organization.name}, "
                        "which has other users. Make one of them an "
                        "organization admin first."
                    )
            for organization_id, session in held:
                await session.execute(
                    delete(OrganizationMember).where(
                        OrganizationMember.organization_id == organization_id,
                        OrganizationMember.user_id == user.id,
                    )
                )
                await session.commit()
        return sorted(organizations)

    async def _record_organization_removals(
        self,
        organization_ids: list[str],
        user_id: str,
        actor_id: str | None,
        reason: Literal["account_deleted", "account_deletion_incomplete"],
    ) -> None:
        """Record in each organization's audit log that the person's
        `org_admin` row went with their account's deletion, which by now has
        committed or failed: `reason` says which. Each organization in a
        transaction of its own. A write that fails is logged, not raised: the
        deletion has finished, one way or the other, and raising would
        misreport it."""
        for organization_id in organization_ids:
            try:
                async with organization_session(
                    self.session_factory, organization_id
                ) as session:
                    await record_organization_audit_event(
                        session,
                        organization_id=organization_id,
                        actor_user_id=actor_id,
                        action=OrganizationAuditAction.MEMBER_REMOVED,
                        target_type="user",
                        target_id=user_id,
                        details={
                            "role": ORGANIZATION_ADMIN_ROLE,
                            "reason": reason,
                            # Anyone but the person is the operator, there on
                            # the operator flag alone.
                            **(
                                {"platform_access": True} if actor_id != user_id else {}
                            ),
                            **_by_command(actor_id),
                        },
                    )
                    await session.commit()
            except Exception:
                logger.exception(
                    "User %s's org_admin row in organization %s went with their "
                    "account's deletion (%s), but its audit log does not record it",
                    user_id,
                    organization_id,
                    reason,
                )

    async def organizations_administered(
        self, user_id: str, workspaces: list[Workspace]
    ) -> dict[str, str]:
        """The organizations of `workspaces` the person is `org_admin` of:
        each one's name, by id."""
        organizations: dict[str, str] = {}
        for workspace in workspaces:
            async with tenant_session(self.session_factory, workspace.id) as session:
                if (
                    await self.users.organization_role(session, workspace.id, user_id)
                    != ORGANIZATION_ADMIN_ROLE
                ):
                    continue
                tenant = await session.get(Tenant, workspace.id)
                assert tenant is not None and tenant.organization_id is not None
                organization = await session.get(Organization, tenant.organization_id)
                assert organization is not None
                organizations[organization.id] = organization.name
        return organizations

    async def _person(self, user_id: str | None) -> Person | None:
        if user_id is None:
            return None
        with no_tenant():
            async with self.session_factory() as session:
                found = await session.get(User, user_id)
        if found is None:
            raise RuntimeError(f"User {user_id}, who asked for a deletion, is gone")
        return Person(found.id, found.name, found.email)

    async def preview(self, user_id: str, tenant_id: str) -> WorkspacePreview:
        """What deleting the account would do in `tenant_id`. Changes
        nothing; `held` is what it stops or archives, through the running
        server's services, before it removes anything."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            held = await self._held(session, user_id)
            chats = {chat.id for chat in held.chats}
            successor_id = await self._successor(session, user_id)
            successor = (
                None if successor_id is None else await session.get(User, successor_id)
            )
            handed_over = {}
            for kind, column in HANDED_OVER.items():
                count = await session.scalar(
                    select(func.count())
                    .select_from(column.class_)
                    .where(column == user_id)
                )
                if count:
                    handed_over[kind] = count
            rooms = await session.execute(
                select(Room.id, Room.name).where(
                    or_(Room.owner_id == user_id, Room.created_by == user_id),
                    Room.archived_at.is_(None),
                )
            )
            return WorkspacePreview(
                held=held,
                api_keys=_named(
                    (key.id, key.label)
                    for key in await self.api_keys.get_by_user(session, user_id)
                ),
                services=await self.broker.connections(session, user_id),
                rooms=_named(
                    (id, name) for id, name in rooms.tuples() if id not in chats
                ),
                successor=None if successor is None else successor.email,
                handed_over=handed_over,
            )

    async def _held(self, session: AsyncSession, user_id: str) -> Held:
        return Held(
            agents=_named(
                (agent.id, agent.name)
                for agent in await self.agents.get_by_owner(session, user_id)
            ),
            controllers=_named(
                (
                    await session.execute(
                        select(AgentController.id, AgentController.name).where(
                            AgentController.owner_id == user_id
                        )
                    )
                ).tuples()
            ),
            chats=_named(
                (
                    await session.execute(
                        select(Room.id, Room.name).where(
                            Room.owner_id == user_id,
                            Room.read_visibility == "private",
                            Room.archived_at.is_(None),
                        )
                    )
                ).tuples()
            ),
        )

    async def _leave_workspace(
        self,
        user: User,
        workspace: Workspace,
        actor_id: str | None,
        *,
        delete_messages: bool,
    ) -> None:
        user_id = user.id
        tenant_id = workspace.id
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self._still_not_the_last_admin(
                session,
                user_id,
                workspace,
                "Nothing of theirs there has changed",
            )
            held = await self._held(session, user_id)
        agent_ids = [agent.id for agent in held.agents]
        controller_ids = [controller.id for controller in held.controllers]
        chat_ids = [chat.id for chat in held.chats]

        with tenant_scope(tenant_id):
            for agent_id in agent_ids:
                try:
                    await self.protocol.delete_agent(agent_id=agent_id)
                except ValueError:
                    # A sub-agent goes with its parent.
                    logger.info("Agent %s was already gone", agent_id)
            if chat_ids:
                await self.rooms.set_rooms_archived(
                    tenant_id, chat_ids, True, acting_user_id=None
                )

        if controller_ids:
            await self._revoke_controllers(tenant_id, user_id, controller_ids)

        erased_messages = 0
        erased_sender_ids: list[str] = []
        if delete_messages:
            member, erased_sender_ids, erased_messages = await self._erase_messages(
                user_id, tenant_id
            )
        else:
            member = await self._rename_messages(user_id, tenant_id)

        async with tenant_session(self.session_factory, tenant_id) as session:
            await self._still_not_the_last_admin(
                session,
                user_id,
                workspace,
                "Their agents there are already deleted, their chats archived "
                "and their messages " + ("deleted" if delete_messages else "renamed"),
            )
            if delete_messages:
                erased_messages += await self._finish_erase_messages(
                    session, member, erased_sender_ids, user.name
                )
            elif member is not None:
                await self._retire_member(session, member, user.name)
            successor = await self._successor(session, user_id)
            try:
                removed_services = await self.broker.remove_connections(
                    session, user_id
                )
            except ServiceError as error:
                raise RuntimeError(
                    f"Could not remove the service connections of user {user_id} "
                    f"in workspace {tenant_id}: {error}"
                ) from error
            keys = await self.api_keys.get_by_user(session, user_id)
            key_hashes = [key.key_hash for key in keys]
            for key in keys:
                await self.api_keys.delete(session, key.id)
            await self.sign_in_flows.discard_for_user(session, user_id, None)

            await self._delete_resources(session, user_id)
            await self._release_rooms(session, user_id)
            # What they made stops working with them, before it is handed on
            # only because `invitations.created_by` must name someone; with
            # nobody to hand it to, it goes.
            if successor is not None:
                await revoke_invitations_made_by(
                    session,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    actor_id=actor_id,
                    reason="creator_account_deleted",
                )
            await self._hand_over(session, user_id, successor)
            await self._delete_controllers(session, user_id, controller_ids)

            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                action=AuditAction.ACCOUNT_DELETED,
                target_type="user",
                target_id=user_id,
                details={
                    "role": await self.users.tenant_role(session, tenant_id, user_id),
                    "organization_role": await self.users.organization_role(
                        session, tenant_id, user_id
                    ),
                    "agents_deleted": len(agent_ids),
                    "machines_deleted": len(controller_ids),
                    "messages_deleted": erased_messages,
                    "handed_to": successor,
                    **_by_command(actor_id),
                },
            )
            await session.execute(
                delete(TenantMember).where(
                    TenantMember.tenant_id == tenant_id, TenantMember.user_id == user_id
                )
            )
            await session.commit()

            for key_hash in key_hashes:
                self.protocol.api_key_cache.invalidate(key_hash)
            warning = await self.broker.finish_disconnect(
                session, user_id, removed_services
            )
            if warning:
                logger.warning(
                    "Deleting user %s left service sign-ins to revoke by hand in "
                    "workspace %s: %s",
                    user_id,
                    tenant_id,
                    warning,
                )

        if workspace.role != FORMER_MEMBER and successor is None:
            await self._close_if_empty(user_id, tenant_id, actor_id)

    async def _rename_messages(self, user_id: str, tenant_id: str) -> Client | None:
        """Rename what the person sent in the workspace from Switch Console,
        in batches of their own transactions so a long history holds no long
        lock. Returns their member client, or None if they never used one."""
        erasures = ErasureStore()
        async with tenant_session(self.session_factory, tenant_id) as session:
            member = await erasures.member_client_of(session, user_id)
        if member is None:
            return None
        while True:
            async with (
                tenant_session(self.session_factory, tenant_id) as session,
                session.begin(),
            ):
                renamed = await erasures.rename_sent_by(
                    session,
                    transport_user_id=member.transport_user_id,
                    name=FORMER_MEMBER_NAME,
                    limit=RENAME_BATCH,
                )
            if renamed < RENAME_BATCH:
                return member

    async def _retire_member(
        self, session: AsyncSession, member: Client, user_name: str
    ) -> None:
        """In the transaction that takes the person out of the workspace:
        rename anything sent since the batches, the agents' copies and the
        Console chat descriptions, then the member client itself, which
        unlinks it from the account."""
        erasures = ErasureStore()
        while (
            await erasures.rename_sent_by(
                session,
                transport_user_id=member.transport_user_id,
                name=FORMER_MEMBER_NAME,
                limit=RENAME_BATCH,
            )
            == RENAME_BATCH
        ):
            pass
        await erasures.rename_agent_copies(
            session, transport_user_id=member.transport_user_id, name=FORMER_MEMBER_NAME
        )
        await erasures.rename_in_console_chats(
            session,
            client_id=member.id,
            old_names={user_name, member.display_name},
            name=FORMER_MEMBER_NAME,
        )
        await erasures.retire_member_client(session, member.id, FORMER_MEMBER_NAME)

    async def _sender_identities_in_workspace(
        self, session: AsyncSession, user_id: str, tenant_id: str
    ) -> tuple[Client | None, list[str]]:
        """Find the Console member client and all transport_user_ids belonging
        exclusively to `user_id` in `tenant_id` (Console + solely-claimed
        external platform accounts)."""
        erasures = ErasureStore()
        member = await erasures.member_client_of(session, user_id)
        sender_ids: list[str] = []
        if member is not None:
            sender_ids.append(member.transport_user_id)
        claimed_ext_ids = list(
            (
                await session.execute(
                    select(ExternalUserClaim.external_user_id).where(
                        ExternalUserClaim.tenant_id == tenant_id,
                        ExternalUserClaim.user_id == user_id,
                        ExternalUserClaim.verified_at.is_not(None),
                    )
                )
            ).scalars()
        )
        if claimed_ext_ids:
            # Only include external accounts not claimed by another user.
            other_claimed = set(
                (
                    await session.execute(
                        select(ExternalUserClaim.external_user_id).where(
                            ExternalUserClaim.tenant_id == tenant_id,
                            ExternalUserClaim.external_user_id.in_(claimed_ext_ids),
                            ExternalUserClaim.user_id != user_id,
                        )
                    )
                ).scalars()
            )
            sole_ext_ids = [eid for eid in claimed_ext_ids if eid not in other_claimed]
            if sole_ext_ids:
                ext_senders = list(
                    (
                        await session.execute(
                            select(Client.transport_user_id)
                            .join(
                                ExternalUser,
                                (ExternalUser.tenant_id == Client.tenant_id)
                                & (ExternalUser.client_id == Client.id),
                            )
                            .where(
                                ExternalUser.tenant_id == tenant_id,
                                ExternalUser.id.in_(sole_ext_ids),
                            )
                        )
                    ).scalars()
                )
                for sid in ext_senders:
                    if sid not in sender_ids:
                        sender_ids.append(sid)
        return member, sender_ids

    async def _erase_messages(
        self, user_id: str, tenant_id: str
    ) -> tuple[Client | None, list[str], int]:
        """Delete everything the person sent in the workspace, in batches."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            member, sender_ids = await self._sender_identities_in_workspace(
                session, user_id, tenant_id
            )
        if not sender_ids:
            return member, [], 0
        messages = MessageStore()
        retention = RetentionStore()
        erasures = ErasureStore()
        total = 0
        for sender_id in sender_ids:
            while True:
                async with (
                    tenant_session(self.session_factory, tenant_id) as session,
                    session.begin(),
                ):
                    deleted = await messages.delete_sent_by(
                        session, transport_user_id=sender_id, limit=RENAME_BATCH
                    )
                    await retention.delete_bridge_mappings(session, deleted.event_ids)
                    await retention.delete_agent_copies(session, deleted)
                    await retention.delete_unreferenced_files(session, deleted.uris)
                total += len(deleted.event_ids)
                if len(deleted.event_ids) < RENAME_BATCH:
                    break
            async with (
                tenant_session(self.session_factory, tenant_id) as session,
                session.begin(),
            ):
                await erasures.scrub_approval_answers(session, sender_id)
        return member, sender_ids, total

    async def _finish_erase_messages(
        self,
        session: AsyncSession,
        member: Client | None,
        sender_ids: list[str],
        user_name: str,
    ) -> int:
        """Final in-transaction sweep of any messages sent during batching,
        plus retiring the member client and renaming Console chat descriptions."""
        messages = MessageStore()
        retention = RetentionStore()
        erasures = ErasureStore()
        total = 0
        for sender_id in sender_ids:
            while True:
                deleted = await messages.delete_sent_by(
                    session, transport_user_id=sender_id, limit=RENAME_BATCH
                )
                await retention.delete_bridge_mappings(session, deleted.event_ids)
                await retention.delete_agent_copies(session, deleted)
                await retention.delete_unreferenced_files(session, deleted.uris)
                total += len(deleted.event_ids)
                if len(deleted.event_ids) < RENAME_BATCH:
                    break
            await erasures.scrub_approval_answers(session, sender_id)
        if member is not None:
            await erasures.rename_in_console_chats(
                session,
                client_id=member.id,
                old_names={user_name, member.display_name},
                name=FORMER_MEMBER_NAME,
            )
            await erasures.retire_member_client(session, member.id, FORMER_MEMBER_NAME)
        return total

    async def _close_if_empty(
        self, user_id: str, tenant_id: str, actor_id: str | None
    ) -> None:
        """Delete a workspace the person leaves with nobody in it, once its
        tokens are revoked; leave it, saying why, when anything is left.
        Leaving it is never a reason to fail the account's deletion: the
        person has already left it, committed."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            members = await self.users.list_tenant_members(session)
            if members:
                return
            reason = await workspace_refusal(
                session, tenant_id, user_id, members_block_deletion=True
            )
            if reason is not None:
                logger.info(
                    "Workspace %s is left empty, not deleted, with user %s: %s",
                    tenant_id,
                    user_id,
                    reason,
                )
                return
            try:
                key_hashes = await delete_workspace(
                    session, tenant_id, user_id, actor_id, members_block_deletion=True
                )
            except WorkspaceDeletionRefused as refused:
                # Something arrived since the check above.
                await session.rollback()
                logger.warning(
                    "Workspace %s is left empty, not deleted, with user %s: %s",
                    tenant_id,
                    user_id,
                    refused,
                )
                return
            await session.commit()
        await best_effort_delete_workspace_skill_objects(tenant_id)
        await best_effort_delete_workspace_objects(tenant_id)
        for key_hash in key_hashes:
            self.protocol.api_key_cache.invalidate(key_hash)
        await self.clients.reconcile_tenant(tenant_id)
        self.clients.announce(tenant_id)
        logger.info(
            "Deleted workspace %s, emptied by deleting user %s", tenant_id, user_id
        )

    async def _still_not_the_last_admin(
        self, session: AsyncSession, user_id: str, workspace: Workspace, done: str
    ) -> None:
        """Check `refusal`'s last-admin rule again, with the admin rows locked:
        another admin may have been demoted or removed since `refusal` read
        them. It runs before anything in the workspace changes, and again in
        the transaction that removes the membership; `done` says, for the
        error, what has changed by then.

        Their own membership row decides, not `workspace.role`: that is the
        role they act with, which is `admin` for the organization's
        `org_admin` whatever their row says, and only an `admin` row counts
        towards keeping the workspace one."""
        if await self.users.tenant_role(session, workspace.id, user_id) != "admin":
            return
        members = await self.users.list_tenant_members(session)
        if _alone(members, user_id, workspace.id):
            return
        if await self.users.lock_admins(session) <= 1:
            raise RuntimeError(
                f"Stopped deleting user {user_id} part-way: they became the only "
                f"admin of workspace {workspace.id}, which has other members, after "
                f"the deletion was checked. {done}; make another member an admin "
                "and delete the account again."
            )

    async def _successor(self, session: AsyncSession, user_id: str) -> str | None:
        """Who takes over what the workspace still needs from this person: an
        admin, else nobody when no other admin is in it. Among several, the
        longest-standing admin, then the lowest id, so the same workspace
        always picks the same person."""
        ranked = sorted(
            (membership.created_at, member.id)
            for member, membership in await self.users.list_tenant_members(session)
            if member.id != user_id and membership.role == "admin"
        )
        return ranked[0][1] if ranked else None

    async def _revoke_controllers(
        self, tenant_id: str, user_id: str, controller_ids: list[str]
    ) -> None:
        """Tell each of the person's machines it is revoked, as removing it in
        Switch Console does."""
        if self.management is None:
            return
        async with tenant_session(self.session_factory, tenant_id) as session:
            for controller_id in controller_ids:
                await self.management.revoke_controller(
                    session, tenant_id, user_id, controller_id
                )
            await session.commit()
            await self.broker.revoke_pending(
                session,
                (
                    ServiceTokenIssuance.principal == "controller",
                    ServiceTokenIssuance.controller_id.in_(controller_ids),
                ),
            )

    async def _delete_resources(self, session: AsyncSession, user_id: str) -> None:
        for package_id in await session.scalars(
            select(Package.id).where(Package.owner_id == user_id)
        ):
            await self.resources.delete_package(
                session,
                package_id,
                principal=Principal(user_id, is_admin=False, is_operator=False),
            )
        for document_id in await session.scalars(
            select(Document.id).where(Document.owner_id == user_id)
        ):
            await self.resources.delete_document(
                session,
                document_id,
                principal=Principal(user_id, is_admin=False, is_operator=False),
            )
        for reference_id in await session.scalars(
            select(Reference.id).where(Reference.owner_id == user_id)
        ):
            await self.resources.delete_reference(
                session,
                reference_id,
                principal=Principal(user_id, is_admin=False, is_operator=False),
            )
        for slug in list(
            await session.scalars(
                select(ReferenceType.type).where(ReferenceType.owner_id == user_id)
            )
        ):
            try:
                await self.resources.delete_reference_type(
                    session,
                    slug,
                    principal=Principal(user_id, is_admin=False, is_operator=False),
                )
            except ReferenceTypeInUseError:
                # Other people's references are of this type: it passes to one
                # of them rather than leaving their references with no type.
                heir = await session.scalar(_reference_type_heir(slug, user_id))
                if heir is None:
                    raise RuntimeError(
                        f"Reference type {slug} is in use but has no other "
                        "reference owner to pass to"
                    )
                await session.execute(
                    update(ReferenceType)
                    .where(ReferenceType.type == slug)
                    .values(owner_id=heir)
                )
        for template_id in list(
            await session.scalars(
                select(Template.id).where(Template.owner_id == user_id)
            )
        ):
            await self.templates.delete(session, template_id)

    async def _release_rooms(self, session: AsyncSession, user_id: str) -> None:
        await session.execute(
            update(Room).where(Room.owner_id == user_id).values(owner_id=None)
        )
        await session.execute(
            update(Room).where(Room.created_by == user_id).values(created_by=None)
        )
        await session.execute(
            update(LegacySkill)
            .where(LegacySkill.created_by == user_id)
            .values(created_by=None)
        )
        tenant_id = require_tenant_id()
        # Their skills come off the rooms they were put on, as when they leave
        # the workspace (`_hand_over_to_heir`): each room is told, a shared
        # one by its name, never by whose it was.
        await RoomStore().drop_room_skills_of_owner(session, user_id)
        # Other people whose agents use a skill of theirs keep a copy of it
        # before the skills go; those agents carry on as they were.
        restart = await SkillStore().stop_sharing_for_owner(session, user_id, "deleted")
        await restart_agents_on_commit(session, tenant_id, restart)
        skill_blob_rows = await session.execute(
            select(SkillFile.content_sha256)
            .join(Skill, Skill.id == SkillFile.skill_id)
            .where(
                Skill.tenant_id == tenant_id,
                SkillFile.tenant_id == tenant_id,
                Skill.owner_id == user_id,
            )
        )
        candidate_skill_blobs = [row[0] for row in skill_blob_rows.all()]
        await session.execute(
            delete(Skill).where(Skill.tenant_id == tenant_id, Skill.owner_id == user_id)
        )
        if candidate_skill_blobs:
            await session.flush()
            await get_skill_blob_store().delete_unreferenced_blobs(
                session, candidate_skill_blobs
            )

    async def _hand_over(
        self, session: AsyncSession, user_id: str, successor: str | None
    ) -> None:
        """What the workspace keeps needing passes to `successor`; in a
        workspace left empty there is nobody to pass it to, and it goes."""
        for column in HANDED_OVER.values():
            if successor is not None:
                await session.execute(
                    update(column.class_)
                    .where(column == user_id)
                    .values({column: successor})
                )
            else:
                await session.execute(delete(column.class_).where(column == user_id))
        await session.execute(
            delete(MessagingInstallState).where(
                MessagingInstallState.created_by_user_id == user_id
            )
        )
        await session.execute(
            delete(ServiceGrant).where(ServiceGrant.created_by == user_id)
        )

    async def _delete_controllers(
        self, session: AsyncSession, user_id: str, controller_ids: list[str]
    ) -> None:
        await session.execute(
            delete(AgentControllerOperation).where(
                or_(
                    AgentControllerOperation.created_by == user_id,
                    AgentControllerOperation.controller_id.in_(controller_ids),
                )
            )
        )
        await session.execute(
            delete(AgentControllerEnrollmentCode).where(
                or_(
                    AgentControllerEnrollmentCode.owner_id == user_id,
                    AgentControllerEnrollmentCode.controller_id.in_(controller_ids),
                )
            )
        )
        # After the codes: a code minted for one of these names it.
        await session.execute(
            delete(MachineWorkspace).where(MachineWorkspace.owner_id == user_id)
        )
        await session.execute(
            delete(SealedProviderLogin).where(
                or_(
                    SealedProviderLogin.sealed_by == user_id,
                    SealedProviderLogin.controller_id.in_(controller_ids),
                )
            )
        )
        await session.execute(
            delete(AgentDefinition).where(AgentDefinition.owner_id == user_id)
        )
        # Someone else's agent placed on one of these machines stays, unplaced.
        await session.execute(
            update(AgentDefinition)
            .where(AgentDefinition.controller_id.in_(controller_ids))
            .values(controller_id=None)
        )
        await session.execute(
            delete(AgentController).where(AgentController.owner_id == user_id)
        )
