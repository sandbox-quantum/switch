"""The audit logs: append an event in the caller's transaction, read it back.

A tenant's changes go to `audit_events`; a change to an organization as a
whole, its members and workspaces, goes to `organization_audit_events`; a
change to the server as a whole, which no tenant owns, goes to
`server_audit_events`.

Functions rather than an injected store because there is nothing to hold: each
call takes the session of the change it records, so the event commits or rolls
back with that change.

Each event is also written to the security event stream once its transaction
commits (`security_events.py`), which is how it reaches a log pipeline.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.audit_history_ddl import WORKSPACE_DELETED_ACTION
from switch_core.db.models import (
    AuditEvent,
    OrganizationAuditEvent,
    ServerAuditEvent,
)
from switch_core.logging_context import current_log_context
from switch_core.security_events import (
    SecurityEvent,
    SecurityScope,
    emit_after_commit,
    subject_ids,
)

# Set, to true, in the details of every audit event a platform operator's
# server command records (`switch-accounts`, `switch-auto-route`,
# `switch-connector-apps`, `switch-promote-org-admin`, `switch-suspend`): no
# account is behind the change, so the event names no actor.
PLATFORM_OPERATOR_COMMAND = "platform_operator_command"


class AuditAction(StrEnum):
    TENANT_CREATED = "tenant.created"
    TENANT_DELETED = "tenant.deleted"
    TENANT_RENAMED = "tenant.renamed"
    TENANT_ARCHIVED = "tenant.archived"
    TENANT_RESTORED = "tenant.restored"
    INVITATION_CREATED = "invitation.created"
    INVITATION_REVOKED = "invitation.revoked"
    INVITATION_ACCEPTED = "invitation.accepted"
    MEMBER_JOINED_BY_DOMAIN = "member.joined_by_domain"
    MEMBER_ROLE_CHANGED = "member.role_changed"
    MEMBER_REMOVED = "member.removed"
    # One of the organization's admins added someone already in it.
    MEMBER_ADDED_BY_ORGANIZATION = "member.added_by_organization"
    # Someone in the workspace only as their organization's `org_admin` stopped
    # being one, and their keys and connections here were removed.
    ORGANIZATION_ADMIN_ACCESS_ENDED = "organization_admin.access_ended"
    # The platform operator acting in a workspace on the operator flag alone:
    # entering it, and every write while there.
    PLATFORM_ACCESS = "platform.access"
    ACCOUNT_DELETED = "account.deleted"
    JOIN_DOMAIN_ADDED = "join_domain.added"
    JOIN_DOMAIN_REMOVED = "join_domain.removed"
    API_KEY_CREATED = "api_key.created"
    API_KEY_REVEALED = "api_key.revealed"
    API_KEY_DELETED = "api_key.deleted"
    BRIDGE_CREATED = "collaboration_bridge.created"
    BRIDGE_UPDATED = "collaboration_bridge.updated"
    BRIDGE_DEFAULT_SET = "collaboration_bridge.default_set"
    BRIDGE_RESTARTED = "collaboration_bridge.restarted"
    BRIDGE_DELETED = "collaboration_bridge.deleted"
    # A claim took effect. Once links needed confirming from the account
    # (CHOO-3881), that is when the account confirmed one, not when someone
    # asked for it (`BRIDGE_IDENTITY_LINK_REQUESTED`).
    BRIDGE_IDENTITY_CLAIMED = "collaboration_bridge.identity_claimed"
    BRIDGE_IDENTITY_LINK_REQUESTED = "collaboration_bridge.identity_link_requested"
    BRIDGE_IDENTITY_LINK_CANCELLED = "collaboration_bridge.identity_link_cancelled"
    BRIDGE_IDENTITY_CONFIRMATION_REQUIRED = (
        "collaboration_bridge.identity_confirmation_required"
    )
    BRIDGE_IDENTITY_RELEASED = "collaboration_bridge.identity_released"
    MESSAGING_INSTALL_STARTED = "messaging_install.started"
    MESSAGING_INSTALL_CONNECTED = "messaging_install.connected"
    MESSAGING_INSTALL_DISCONNECTED = "messaging_install.disconnected"
    SERVICE_CONNECTED = "service.connected"
    SERVICE_DISCONNECTED = "service.disconnected"
    # A workspace admin ended someone else's connection to a service.
    SERVICE_CONNECTION_REVOKED = "service.connection_revoked"
    SERVICE_GRANT_SET = "service_grant.set"
    SERVICE_GRANT_REMOVED = "service_grant.removed"
    # A grant placed again on what its service reaches now: moved to another
    # installation of a GitHub App, or repositories missing or back.
    SERVICE_GRANT_PLACED = "service_grant.placed"
    # Its owner dropped repositories a grant no longer reached.
    SERVICE_GRANT_REPOSITORIES_DROPPED = "service_grant.repositories_dropped"
    # A person's own secret, and its grants to their agents; never a value.
    AGENT_SECRET_CREATED = "agent_secret.created"
    AGENT_SECRET_UPDATED = "agent_secret.updated"
    AGENT_SECRET_DELETED = "agent_secret.deleted"
    AGENT_SECRET_GRANTED = "agent_secret.granted"
    AGENT_SECRET_REVOKED = "agent_secret.revoked"
    # An agent asked its owner for a secret (`request_secret`), and the owner
    # declined it; a request the owner grants is `AGENT_SECRET_GRANTED`.
    AGENT_SECRET_REQUESTED = "agent_secret.requested"
    AGENT_SECRET_DECLINED = "agent_secret.declined"
    AGENT_DELETION_REQUESTED = "agent.deletion_requested"
    # An agent changed another of its owner's agents, or created one, with
    # nobody confirming (`bridges/agent/agent_change_requests.py`).
    AGENT_CHANGED_BY_AGENT = "agent.changed_by_agent"
    AGENT_CREATED_BY_AGENT = "agent.created_by_agent"
    # An agent asked for a change its owner has to confirm, and the owner
    # confirmed one, which was then made.
    AGENT_CHANGE_REQUESTED = "agent.change_requested"
    AGENT_CHANGE_CONFIRMED = "agent.change_confirmed"
    # Someone other than its owner, a workspace admin, narrowed who may
    # address an agent.
    AGENT_ADDRESSING_CHANGED = "agent.addressing_changed"
    AGENT_DELETED = "agent.deleted"
    WORKSPACE_SERVICE_ENABLED = "workspace_service.enabled"
    WORKSPACE_SERVICE_DISABLED = "workspace_service.disabled"
    SKILL_SAVED_BY_AGENT = "skill.saved_by_agent"
    SKILL_ATTACHED_BY_AGENT = "skill.attached_by_agent"
    SKILL_DETACHED_BY_AGENT = "skill.detached_by_agent"
    SKILL_SHARED_BY_AGENT = "skill.shared_by_agent"
    SKILL_UNSHARED_BY_AGENT = "skill.unshared_by_agent"
    # Switch posted "I was restarted…" in a room as a managed agent: for its
    # controller or for a box that never came back.
    AGENT_RESTART_NOTICE_POSTED = "agent.restart_notice_posted"
    AGENT_REST_NOTICE_POSTED = "agent.rest_notice_posted"
    # Switch posted "I couldn't reset my session…" for a controller whose box
    # had no session to take the reset.
    AGENT_RESET_REFUSED_POSTED = "agent.reset_refused_posted"
    # Visibility. A workspace admin turned hosted agents off or
    # on for one person (A2).
    HOSTED_PERSON_TURNED_OFF = "hosted.person_turned_off"
    HOSTED_PERSON_TURNED_ON = "hosted.person_turned_on"
    # The workspace's copy of an operator action on its people, shown to its
    # admins as "Switch operator". The operator's own entry is server-wide.
    HOSTED_OPERATOR_ACTION = "hosted.operator_action"
    # A workspace admin added, changed or removed a usage budget: who, which budget, and the limit and period before and after.
    BUDGET_CREATED = "budget.created"
    BUDGET_UPDATED = "budget.updated"
    BUDGET_DELETED = "budget.deleted"
    WORKSPACE_SERVICE_CLEARED = "workspace_service.cleared"
    OWNERSHIP_TRANSFERRED = "ownership.transferred"
    ROOM_ADMIN_ADDED = "room_admin.added"
    ROOM_ADMIN_REMOVED = "room_admin.removed"
    # A workspace admin turned "Members can share skills" on or off
    # (`details.agents_resynced`: the agents told to fetch their skills again).
    SKILL_SHARING_ENABLED = "skill_sharing.enabled"
    SKILL_SHARING_DISABLED = "skill_sharing.disabled"
    # A workspace admin removed a shared skill from the workspace, with every
    # copy kept of it. The details name its files and their hashes, never the
    # content.
    SKILL_REMOVED_BY_ADMIN = "skill.removed_by_admin"
    RETENTION_POLICY_SET = "retention_policy.set"
    RETENTION_POLICY_CLEARED = "retention_policy.cleared"
    PERSON_ERASURE_REQUESTED = "person_erasure.requested"
    PERSON_ERASURE_COMPLETED = "person_erasure.completed"
    # A workspace admin made a Public room on a private channel Private, from
    # the clean-up of rooms made before rooms followed their channel
    # (`private_channel_rooms.py`).
    ROOM_MADE_PRIVATE = "room.made_private"
    # Switch Console signed a browser in to the workspace with a one-time
    # link, opening a dashboard page (`details.next`).
    BROWSER_HANDOFF = "auth.browser_handoff"
    ROOM_CREATED = "room.created"
    ROOM_ARCHIVED = "room.archived"
    ROOM_UNARCHIVED = "room.unarchived"
    ROOM_DELETED = "room.deleted"
    # A client joined or left a room (`client_rooms`): an agent, a person in
    # Switch Console, or a person on a bridged platform. Bridges and Switch's
    # own system clients are not recorded. `details.client_type` says which.
    ROOM_MEMBER_ADDED = "room.member_added"
    ROOM_MEMBER_REMOVED = "room.member_removed"
    AGENT_REGISTERED = "agent.registered"
    # An existing agent registered again, which issues it a new key.
    AGENT_REREGISTERED = "agent.reregistered"
    AGENT_MANAGEMENT_GRANTED = "agent.can_manage_agents_granted"
    AGENT_MANAGEMENT_REVOKED = "agent.can_manage_agents_revoked"
    # A managed agent was created with, or changed to, `auto_approve`: its
    # sessions run tools without asking anyone.
    AGENT_AUTO_APPROVE_ENABLED = "agent.auto_approve_enabled"
    CONTROLLER_ENROLLED = "controller.enrolled"
    CONTROLLER_REVOKED = "controller.revoked"
    # Switch Trust blocked a message, or redacted it before it was delivered
    # (`trust/client.py`): the policy, the outcome and what each finding
    # was, never the text found. Alerts and errors are log-only.
    TRUST_MESSAGE_BLOCKED = "trust.message_blocked"
    TRUST_MESSAGE_REDACTED = "trust.message_redacted"
    # Incident control by a workspace admin or the server's operator
    # (`room_moderation.py`): an agent or a person taken out of every room
    # they were in, the rooms named in `details.rooms`; and a room made
    # read-only, or writable again.
    MEMBER_REMOVED_FROM_ALL_ROOMS = "member.removed_from_all_rooms"
    ROOM_FROZEN = "room.frozen"
    ROOM_UNFROZEN = "room.unfrozen"

    # Suspending and lifting a suspension (`accounts/suspension.py`), and
    # re-issuing an agent's key on request; `details.reason` says why. A
    # person's are recorded in every workspace they are in or own agents in.
    AGENT_SUSPENDED = "agent.suspended"
    AGENT_UNSUSPENDED = "agent.unsuspended"
    AGENT_KEY_ROTATED = "agent.key_rotated"
    USER_SUSPENDED = "user.suspended"
    USER_UNSUSPENDED = "user.unsuspended"
    # Workspace Apps lifecycle and configuration events.
    APP_INSTALLED = "app.installed"
    APP_UPDATED = "app.updated"
    APP_VERSION_LIVE = "app.version_live"
    APP_REMOVED = "app.removed"
    APP_SECRET_ROTATED = "app.secret_rotated"
    APP_PUBLIC_CONFIG_CHANGED = "app.public_config_changed"
    APP_EXPORTED = "app.exported"
    APP_SETUP_UPDATED = "app.setup_updated"
    APP_VISIBILITY_CHANGED = "app.visibility_changed"
    APP_OFFICIAL_HIDDEN = "app.official_hidden"
    APP_OFFICIAL_RESTORED = "app.official_restored"


class OrganizationAuditAction(StrEnum):
    ORGANIZATION_CREATED = "organization.created"
    ORGANIZATION_RENAMED = "organization.renamed"
    WORKSPACE_CREATED = "organization.workspace_created"
    WORKSPACE_RENAMED = "organization.workspace_renamed"
    WORKSPACE_ARCHIVED = "organization.workspace_archived"
    WORKSPACE_RESTORED = "organization.workspace_restored"
    MEMBER_ADDED_TO_WORKSPACE = "organization.member_added_to_workspace"
    # An org admin changed someone's role in one of its workspaces, from the
    # organization's pages (Manage admins included), or removed them from one.
    MEMBER_WORKSPACE_ROLE_CHANGED = "organization.member_workspace_role_changed"
    MEMBER_REMOVED_FROM_WORKSPACE = "organization.member_removed_from_workspace"
    # Someone new to the organization joined one of its workspaces.
    MEMBER_JOINED_BY_INVITATION = "organization.member_joined_by_invitation"
    MEMBER_JOINED_BY_DOMAIN = "organization.member_joined_by_domain"
    ROLE_CHANGED = "organization.role_changed"
    MEMBER_REMOVED = "organization.member_removed"
    # Someone in none of its workspaces left it themselves.
    MEMBER_LEFT = "organization.member_left"
    CONNECTOR_APP_SAVED = "organization.connector_app_saved"
    CONNECTOR_APP_REMOVED = "organization.connector_app_removed"
    SERVICE_SET = "organization.service_set"
    SERVICE_CLEARED = "organization.service_cleared"
    GUARDRAILS_CONNECTED = "organization.guardrails_connected"
    GUARDRAILS_DISCONNECTED = "organization.guardrails_disconnected"
    GUARDRAILS_INSTRUCTIONS_SHARING_CHANGED = (
        "organization.guardrails_instructions_sharing_changed"
    )
    # Changes made in a directory kept outside Switch, brought in at sign-in,
    # from its events or by the daily check (`details.source`).
    MEMBER_ADDED_FROM_DIRECTORY = "organization.member_added_from_directory"
    MEMBER_PROMOTED_FROM_DIRECTORY = "organization.member_promoted_from_directory"
    MEMBER_DEMOTED_FROM_DIRECTORY = "organization.member_demoted_from_directory"
    MEMBER_REMOVED_FROM_DIRECTORY = "organization.member_removed_from_directory"
    # A change brought in from the directory broke a rule Switch keeps itself
    # (the last Org Admin, agents left with an owner who can't act); applied
    # anyway, and recorded for the organization's admins (`details.kind`).
    DIRECTORY_CONFLICT = "organization.directory_conflict"
    # An operator made the organization follow one in the directory.
    LINKED_TO_DIRECTORY = "organization.linked_to_directory"
    # One of its admins invited someone to it through the directory, which
    # sends the invitation, or resent or revoked one
    # (`gateway/organizations.py`).
    DIRECTORY_INVITATION_SENT = "organization.directory_invitation_sent"
    DIRECTORY_INVITATION_RESENT = "organization.directory_invitation_resent"
    DIRECTORY_INVITATION_REVOKED = "organization.directory_invitation_revoked"
    # One of its admins made or revoked an organization invite link, or
    # someone joined with one, which added them to the directory
    # (`gateway/organization_invite_links.py`).
    INVITE_LINK_CREATED = "organization.invite_link_created"
    INVITE_LINK_REVOKED = "organization.invite_link_revoked"
    MEMBER_JOINED_BY_LINK = "organization.member_joined_by_link"
    # Someone finished a second sign-in to the organization's directory to
    # act as one of its admins. No longer recorded: kept so the events
    # recorded before can still be read.
    DIRECTORY_SIGN_IN = "organization.directory_sign_in"


class OrganizationIssueKind(StrEnum):
    """What can need an organization admin's attention
    (`organization_issues.py`). `directory_organization_deleted` is also the
    `details.kind` of the `DIRECTORY_CONFLICT` that reports it. Mirrored by
    hand as `OrganizationIssueKind` in the gateway's `data/api.ts`."""

    NO_ORG_ADMIN = "no_org_admin"
    WORKSPACE_WITHOUT_ADMIN = "workspace_without_admin"
    AGENTS_WITHOUT_ACTING_OWNER = "agents_without_acting_owner"
    DIRECTORY_ORGANIZATION_DELETED = "directory_organization_deleted"


class ServerAuditAction(StrEnum):
    # The operator turned auto-route off, or back on, for the whole server
    # (`switch-auto-route`), with the reason given.
    AUTO_ROUTE_TURNED_OFF = "auto_route.turned_off"
    AUTO_ROUTE_TURNED_ON = "auto_route.turned_on"
    CONNECTOR_APP_SAVED = "connector_app.saved"
    CONNECTOR_APP_IMPORTED = "connector_app.imported"
    CONNECTOR_APP_REMOVED = "connector_app.removed"
    # An operator added an account, in no workspace (`switch-accounts create`).
    USER_CREATED = "user.created"
    # An operator made an account a platform operator, or a platform operator
    # a regular account (`switch-accounts grant-operator`, `revoke-operator`).
    USER_PROMOTED = "user.promoted"
    USER_DEMOTED = "user.demoted"
    USER_DELETED = "user.deleted"
    # An account's deletion, or a test-account reset, began tearing down its
    # cloud machines (`AccountDeletion.tear_down_machines`): who asked, once
    # per deletion however often it's asked again.
    USER_MACHINES_TEARDOWN = "user.machines_teardown"
    USER_DELETION_REFUSED = "user.deletion_refused"
    USER_DELETION_FAILED = "user.deletion_failed"
    # Every session the account held was ended, by the person ("Sign out of
    # all devices") or by the operator for them.
    USER_SESSIONS_ENDED = "user.sessions_ended"
    # The operator lifted the lock failed password sign-ins put on an account's
    # email address, so its owner could try again at once.
    USER_SIGN_IN_LOCK_CLEARED = "user.sign_in_lock_cleared"
    # Platform-operator Apps rollout and emergency kill-switch controls.
    APPS_ACCESS_CHANGED = "apps.access_changed"
    APPS_ROLLOUT_MODE_CHANGED = "apps.rollout_mode_changed"
    APP_OPERATOR_DISABLED = "apps.operator_disabled"
    APP_OPERATOR_ENABLED = "apps.operator_enabled"
    OFFICIAL_APPS_SYNCED = "apps.official_synced"
    # The operator recorded that an account owns its e-mail address
    # (`switch-accounts verify-email`).
    USER_EMAIL_VERIFIED = "user.email_verified"
    WORKSPACE_DELETED = WORKSPACE_DELETED_ACTION
    # A run of the operator's purge of an organization at its owner's request
    # (`accounts/organization_purge.py`) began deleting, naming the accounts
    # it is to delete: the record a run that stops part-way is resumed from.
    ORGANIZATION_PURGE_STARTED = "organization.purge_started"
    # The purge deleted the organization's own rows, after its workspaces.
    # Each account it deleted, or failed to, is recorded on its own.
    ORGANIZATION_PURGED = "organization.purged"
    # What a run of the purge did at WorkOS, or that it could not (no API
    # key), and what it had Switch Trust delete (`accounts/purge_elsewhere.py`).
    ORGANIZATION_PURGE_WORKOS = "organization.purge_workos"
    # Operator skill storage commands (`switch-skill-storage migrate/sweep --execute`).
    SKILL_STORAGE_MIGRATED = "skill_storage.migrated"
    SKILL_STORAGE_SWEPT = "skill_storage.swept"
    ORGANIZATION_PURGE_TRUST = "organization.purge_trust"
    # The operator exported everything Switch holds for an organization at
    # its owner's request (`accounts/organization_export.py`): the archive's
    # digest and what it held. Changes nothing else.
    ORGANIZATION_EXPORTED = "organization.exported"
    # WorkOS refused where the directory mirror had got to in its events, and
    # the mirror started again from now, with a full check of every linked
    # organization.
    DIRECTORY_EVENTS_RESTARTED = "directory.events_restarted"
    # Visibility: the operator list, name reveals, operator
    # actions, and the server-wide copy of each workspace admin change, so the
    # operators' log is this one table.
    OPERATOR_GRANTED = "operator.granted"
    OPERATOR_REMOVED = "operator.removed"
    OPERATOR_NAME_REVEALED = "operator.name_revealed"
    HOSTED_USER_PAUSED = "hosted.user_paused"
    HOSTED_USER_RESUMED = "hosted.user_resumed"
    HOSTED_BOX_RESTARTED = "hosted.box_restarted"
    # A hosted agents v2 box asked its egress proxy for a host on a threat list
    # (a policy `halt` host category): the box, the host, the list, and what
    # Core did about it (`gateway/hosted_network.py`): its owner suspended by
    # the operator and the box stopped, or why not. One per hit the box
    # cluster reports; the security line it writes pages.
    HOSTED_BOX_EGRESS_THREAT = "hosted.box_egress_threat"
    HOSTED_MACHINE_DRAINED = "hosted.machine_drained"
    HOSTED_ADMIN_CHANGE = "hosted.admin_change"
    # Core asks the provisioner for a new user's box; claims and the
    # result are linked entries.
    HOSTED_BOX_PROVISION = "hosted.box_provision"
    # A user's cleaned-up machine row brought back, same id, for a new box.
    HOSTED_BOX_REVIVED = "hosted.box_revived"
    # A deleted machine's box was scaled to 0, so Core counts the machine
    # deleted, but its disk (the person's files and saved logins) is still in
    # the cluster until it's removed. Server-wide, so it outlives a workspace
    # purge; the box removal runbook lists these.
    HOSTED_BOX_TO_REMOVE = "hosted.box_to_remove"
    # Its revival withdraws that: the revived box reuses the namespace and
    # disk, so the runbook skips an entry with a later cancel for the box.
    HOSTED_BOX_TO_REMOVE_CANCELLED = "hosted.box_to_remove_cancelled"
    # A box the box scaler found missing had its workspace controllers
    # revoked, so a new box enrols afresh: Core's one re-ask, or the owner's
    # Retry. Written and committed before the revokes, so none is unrecorded.
    HOSTED_BOX_CONTROLLERS_REVOKED = "hosted.box_controllers_revoked"
    # The move of a person's v1 machine to a v2 box, one entry per step, with
    # the operator who ran it as the actor.
    HOSTED_MIGRATION_STARTED = "hosted.migration_started"
    HOSTED_MIGRATION_STEP = "hosted.migration_step"
    HOSTED_MIGRATION_DONE = "hosted.migration_done"
    HOSTED_MIGRATION_ROLLED_BACK = "hosted.migration_rolled_back"
    HOSTED_MIGRATION_RETRIED = "hosted.migration_retried"
    HOSTED_MIGRATION_CLEANED = "hosted.migration_cleaned"
    # A deleted account's v1 machine, disk and snapshot, left outside Core for
    # the operator to destroy.
    HOSTED_MIGRATION_LEFTOVERS = "hosted.migration_leftovers"
    # A box still awake on an older image past a critical update's notice
    # time: its owner was told (once per box and image), and then stopped at
    # the deadline (`visibility/box_updates.py`). Machine, image and times only.
    HOSTED_BOX_UPDATE_NOTIFIED = "hosted.box_update_notified"
    HOSTED_BOX_UPDATE_STOPPED = "hosted.box_update_stopped"
    # A box's owner pressed Update (`box_update_now`): who, the box's keyed id,
    # the mode and what came of the press; and each update's outcome.
    HOSTED_BOX_UPDATE_NOW = "hosted.box_update_now"
    # The operator destroyed those leftovers, and read each back as gone.
    HOSTED_MIGRATION_LEFTOVERS_DESTROYED = "hosted.migration_leftovers_destroyed"
    # The warm pool: a pool box given to its person (the claim), and one the
    # reaper destroyed after Core retired it (never a person's).
    HOSTED_POOL_BOX_CLAIMED = "hosted.pool_box_claimed"
    HOSTED_POOL_BOX_RETIRED = "hosted.pool_box_retired"
    # Box removal: the provisioner claimed a box named for removal (its
    # namespace and a lease; the claim's token only as a hash), and its
    # confirmation that the namespace and its volumes are gone.
    HOSTED_BOX_REMOVAL_CLAIMED = "hosted.box_removal_claimed"
    HOSTED_BOX_REMOVED = "hosted.box_removed"
    # Operator alerts: one row per raise and per clear, with no actor.
    # `alert.` is one of the operators' log's prefixes; it leaves them out
    # unless asked for.
    ALERT_RAISED = "alert.raised"
    ALERT_CLEARED = "alert.cleared"
    # An operator held a cloud machine stopped, so its owner cannot start it,
    # or released it again (`switch-cloud-machine`).
    CLOUD_MACHINE_ADMIN_STOPPED = "cloud_machine.admin_stopped"
    CLOUD_MACHINE_ADMIN_RELEASED = "cloud_machine.admin_released"
    # A person signed in to the gateway. A failed sign-in is a log-only
    # security event (`security_events.SecuritySignal.SIGN_IN_FAILED`): it
    # names no account it can trust, and a row per attempt would let anyone
    # grow this table at will.
    USER_SIGNED_IN = "user.signed_in"
    # An account suspended or let back in (`accounts/suspension.py`), by
    # whoever did it; `details.reason` says why.
    USER_SUSPENDED = "user.suspended"
    USER_UNSUSPENDED = "user.unsuspended"
    # Workspace Apps lifecycle and configuration events.
    APP_INSTALLED = "app.installed"
    APP_UPDATED = "app.updated"
    APP_VERSION_LIVE = "app.version_live"
    APP_REMOVED = "app.removed"
    APP_SECRET_ROTATED = "app.secret_rotated"
    APP_PUBLIC_CONFIG_CHANGED = "app.public_config_changed"
    APP_EXPORTED = "app.exported"
    APP_SETUP_UPDATED = "app.setup_updated"
    APP_VISIBILITY_CHANGED = "app.visibility_changed"
    APP_OFFICIAL_HIDDEN = "app.official_hidden"
    APP_OFFICIAL_RESTORED = "app.official_restored"


def request_actor() -> tuple[str | None, str | None]:
    """Who the current request acts for, as authentication bound it: the
    signed-in person, or the owner of the agent or controller calling
    (`gateway/auth.py`, `bridges/agent/auth.py`), and the calling agent when
    an agent is calling. `(None, None)` outside a request.

    For a change made deep below the route, in a function many callers share,
    where threading the actor through every caller would be the alternative.
    """
    context = current_log_context()
    return context.user_id, context.agent_id


def escalation_details(
    *, owner_id: str | None, actor_user_id: str | None, acting_agent_id: str | None
) -> dict[str, Any]:
    """Who gave an agent more power, for the details of
    `AGENT_AUTO_APPROVE_ENABLED` and `AGENT_MANAGEMENT_GRANTED`.

    `by_owner` is true only when the agent's owner did it themselves: not an
    agent acting for them, and not anyone else. A change with no request
    behind it counts as not by the owner. The security monitor alerts on
    `by_owner` false, so an owner setting up their own agent does not page.
    """
    return {
        "acting_agent_id": acting_agent_id,
        "by_owner": acting_agent_id is None
        and actor_user_id is not None
        and actor_user_id == owner_id,
    }


async def record_audit_event(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_user_id: str | None,
    action: AuditAction,
    target_type: str,
    target_id: str | None,
    details: dict[str, Any] | None,
) -> AuditEvent:
    """Add an event to `session`; it lands when the caller commits."""
    event = AuditEvent(
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=action.value,
        target_type=target_type,
        target_id=target_id,
        details=details,
    )
    session.add(event)
    await session.flush()
    _mirror(
        session,
        event,
        SecurityScope.TENANT,
        tenant_id=tenant_id,
        organization_id=None,
    )
    return event


async def seconds_since_last(
    session: AsyncSession, *, action: AuditAction, target_id: str
) -> float | None:
    """How long ago `action` was last recorded on `target_id` in the bound
    tenant, by the database's clock, or None if it never was.

    Takes a lock on the pair until the caller's transaction ends, so two
    requests asking at once are answered one after the other and the second
    sees the event the first recorded."""
    await session.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"{action.value}:{target_id}", 0)
            )
        )
    )
    seconds = await session.scalar(
        select(
            func.extract(
                "epoch", func.clock_timestamp() - func.max(AuditEvent.occurred_at)
            )
        ).where(AuditEvent.action == action.value, AuditEvent.target_id == target_id)
    )
    return None if seconds is None else float(seconds)


async def record_organization_audit_event(
    session: AsyncSession,
    *,
    organization_id: str,
    actor_user_id: str | None,
    action: OrganizationAuditAction,
    target_type: str,
    target_id: str | None,
    details: dict[str, Any] | None,
) -> OrganizationAuditEvent:
    """Add an organization event to `session`; it lands when the caller commits.

    `session` may be bound to the organization or to any of its workspaces:
    the policy derives the organization from either.
    """
    event = OrganizationAuditEvent(
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        action=action.value,
        target_type=target_type,
        target_id=target_id,
        details=details,
    )
    session.add(event)
    await session.flush()
    _mirror(
        session,
        event,
        SecurityScope.ORGANIZATION,
        tenant_id=None,
        organization_id=organization_id,
    )
    return event


async def record_server_audit_event(
    session: AsyncSession,
    *,
    actor_user_id: str | None,
    action: ServerAuditAction,
    target_type: str,
    target_id: str | None,
    details: dict[str, Any] | None,
) -> ServerAuditEvent:
    """Add a server-wide event to `session`; it lands when the caller commits."""
    event = ServerAuditEvent(
        actor_user_id=actor_user_id,
        action=action.value,
        target_type=target_type,
        target_id=target_id,
        details=details,
    )
    session.add(event)
    await session.flush()
    _mirror(session, event, SecurityScope.SERVER, tenant_id=None, organization_id=None)
    return event


def _mirror(
    session: AsyncSession,
    event: AuditEvent | OrganizationAuditEvent | ServerAuditEvent,
    scope: SecurityScope,
    *,
    tenant_id: str | None,
    organization_id: str | None,
) -> None:
    agent_id, room_id = subject_ids(event.target_type, event.target_id, event.details)
    emit_after_commit(
        session,
        SecurityEvent(
            action=event.action,
            scope=scope,
            tenant_id=tenant_id,
            organization_id=organization_id,
            actor_user_id=event.actor_user_id,
            target_type=event.target_type,
            target_id=event.target_id,
            agent_id=agent_id,
            room_id=room_id,
            details=None if event.details is None else dict(event.details),
            audit_event_id=event.id,
        ),
    )


async def list_audit_events(
    session: AsyncSession,
    *,
    tenant_id: str,
    limit: int,
    before: datetime | None,
) -> list[AuditEvent]:
    """Newest first. Names its tenant as well as relying on the policy, for the
    reason `JoinDomainStore` gives."""
    query = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
    if before is not None:
        query = query.where(AuditEvent.occurred_at < before)
    result = await session.execute(
        query.order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def last_removed_by_someone_else(
    session: AsyncSession, *, tenant_id: str, user_id: str
) -> bool:
    """Whether the last time `user_id` was removed from `tenant_id`, someone
    other than themselves removed them: an admin, an organization admin, or
    the organization's directory. False for someone never removed, or who
    last left on their own.

    Read from the workspace's own log, the one record of who removed whom,
    which the runtime role can add to but not rewrite. Names its tenant as
    `list_audit_events` does.
    """
    actor = await session.execute(
        select(AuditEvent.actor_user_id)
        .where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.action == AuditAction.MEMBER_REMOVED.value,
            AuditEvent.target_type == "user",
            AuditEvent.target_id == user_id,
        )
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        .limit(1)
    )
    row = actor.first()
    return row is not None and row[0] != user_id


async def list_organization_audit_events(
    session: AsyncSession,
    *,
    organization_id: str,
    limit: int,
    before: datetime | None,
) -> list[OrganizationAuditEvent]:
    """Newest first. Names its organization as well as relying on the policy,
    as `list_audit_events` does."""
    query = select(OrganizationAuditEvent).where(
        OrganizationAuditEvent.organization_id == organization_id
    )
    if before is not None:
        query = query.where(OrganizationAuditEvent.occurred_at < before)
    result = await session.execute(
        query.order_by(
            OrganizationAuditEvent.occurred_at.desc(),
            OrganizationAuditEvent.id.desc(),
        ).limit(limit)
    )
    return list(result.scalars().all())
