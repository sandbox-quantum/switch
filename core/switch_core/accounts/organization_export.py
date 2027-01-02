"""Exporting an organization at its owner's request: the operator's side of
"give us back everything you hold about us", before or instead of a purge
(`organization_purge.py`). `switch-purge-organization ORGANIZATION --export
PATH --request REFERENCE` (`purge_organization.py`) runs it.

**What it reads.** The organization is found as the purge finds it
(`find_organization`), and its workspaces through the same lookup the purge
uses (`tenants_of_organization`). Every table is in exactly one of
`EXPORTED` and `EXCLUDED_TABLES`, and a test holds the two to the schema and
to the purge's own inventory (`workspace_deletion.WORKSPACE_TABLES`, the
organization-scoped tables and the global ones), so a table added later
cannot be deleted by a purge and silently left out of an export. Within an
exported table, `EXCLUDED_COLUMNS` names each column left out and why: the
credentials Switch keeps (encrypted secrets, token and password hashes,
sealed provider logins). Those columns are never selected. Internal
plumbing (delivery queues and cursors, leases, live connections, pending
queues, platform display bookkeeping) is left out whole, each table with its
reason; what people wrote, configured and decided stays in.

An organization holding the server's default workspace is refused, as the
purge refuses it: every new account starts there, so its export would hold
other organizations' people. A self-hosted server with one organization
overrides that (`include_default_workspace`); with any other organization on
the server, the override is refused too.

- Workspace tables: every row of each of the organization's workspaces.
- Organization tables: the organization's rows, its audit log included.
- People: the `users` and `oidc_identities` rows of everyone who is a member
  of the organization or of one of its workspaces. Accounts are global, so
  only these are read; what they did elsewhere is not.

**One snapshot.** Everything is read on one connection, in one `REPEATABLE
READ READ ONLY` transaction, so the archive is the organization as it stood
at one moment. Row-level security still applies: the workspace (or the
organization alone) is bound for each read with `set_config`, local to the
transaction, as `db/tenant_session.py` binds a session. The workspaces are
looked up just before and just after the snapshot is taken; if they differ,
a workspace came or went at that moment, and the export refuses rather than
guess which were in the snapshot.

**Files.** Attachments are stored in Postgres, in `media_blobs.data`
(`transport/postgres.py` writes them through `MediaStore`). Their bytes are
read in the same snapshot, a few rows at a time, and written under
`attachments/`, each row of `media_blobs.jsonl` naming its file. Skill file
blobs (`skill_blobs`) live inline in Postgres (`storage='db'`) by default, or
in S3 (`storage='s3'`) when optional S3 skill storage is enabled; `db` rows
keep their base64 `data` in `skill_blobs.jsonl`, while `s3` rows are fetched
from S3 and written under `skill_blobs/<workspace>/<sha256>`, with each row
naming its `file` (or noting that the object was missing from storage).

**The archive.** A zip, created exclusively (an existing path is refused)
and readable by its owner alone:
`manifest.json` (what was exported, from which schema revision, for which
request, the row counts, what was left out and why, and what Switch does not
hold), `tables/<table>.jsonl` (one JSON object per row, in the schema's
foreign-key order) and `attachments/<workspace>/<blob id>/<file name>`. Large
tables are streamed from the database to the archive, never held whole.

**What it changes.** Nothing, but one row: the server's audit log records the
export (`organization.exported`), with the request reference and the
archive's SHA-256, once the archive is complete. If that write fails the
archive is removed, so no export exists that the log does not show.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal

from alembic.runtime.migration import MigrationContext
from sqlalchemy import ARRAY, Table, Text, any_, bindparam, select, text
from sqlalchemy.engine import Connection

from switch_core.accounts.organization_purge import PurgeRefused, find_organization
from switch_core.accounts.workspace_deletion import WORKSPACE_TABLES
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.base import Base
from switch_core.db.models import (
    TENANT_ZERO_ID,
    OidcIdentity,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.rls_ddl import (
    GLOBAL_TABLES,
    organization_scoped_tables,
    scoped_tables,
)
from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStorageUnavailableError,
)
from switch_core.db.tenant_lookup import (
    only_organization_id,
    tenants_of_organization,
)
from switch_core.skill_object_client import (
    ObjectCorruptError,
    ObjectNotFoundError,
    build_skill_object_key,
)
from switch_core.skill_storage import get_skill_blob_store

logger = logging.getLogger(__name__)
_SKILL_BLOB_EXPORT_CONCURRENCY = 8

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import (
        AsyncConnection,
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
    )

FORMAT_VERSION = 1

Scope = Literal["workspace", "organization", "people"]

# Every table the export writes, and which rows of it: a workspace's, the
# organization's, or those of the people in it.
EXPORTED: dict[str, Scope] = {
    # The workspaces themselves, their members and setup.
    "tenants": "workspace",
    "tenant_members": "workspace",
    "tenant_join_domains": "workspace",
    "tenant_retention_policies": "workspace",
    "tenant_usage": "workspace",
    "usage_budgets": "workspace",
    "invitations": "workspace",
    "support_requests": "workspace",
    "workspace_service_settings": "workspace",
    "decision_settings": "workspace",
    "hidden_official_templates": "workspace",
    "hidden_official_apps": "workspace",
    "person_erasures": "workspace",
    "audit_events": "workspace",
    "api_keys": "workspace",
    # Rooms, their configuration and what is in them.
    "rooms": "workspace",
    "room_groups": "workspace",
    "room_admins": "workspace",
    "room_agents": "workspace",
    "room_links": "workspace",
    "room_roles": "workspace",
    "room_schedules": "workspace",
    "room_documents": "workspace",
    "room_packages": "workspace",
    "room_references": "workspace",
    "room_user_skills": "workspace",
    "room_items": "workspace",
    "room_skills": "workspace",
    "clients": "workspace",
    "client_rooms": "workspace",
    "messages": "workspace",
    "message_attachments": "workspace",
    "card_answers": "workspace",
    "media_blobs": "workspace",
    "chat_hidden": "workspace",
    "chat_owner_grants": "workspace",
    "tasks": "workspace",
    # Agents, their configuration and their sessions.
    "agents": "workspace",
    "agent_definitions": "workspace",
    "agent_skills": "workspace",
    "agent_user_skills": "workspace",
    "agent_sessions": "workspace",
    "agent_controllers": "workspace",
    "machine_workspaces": "workspace",
    "sealed_provider_logins": "workspace",
    "agent_secrets": "workspace",
    "agent_secret_grants": "workspace",
    "agent_secret_deliveries": "workspace",
    "provider_connections": "workspace",
    "approval_requests": "workspace",
    "session_activity_items": "workspace",
    "models": "workspace",
    "tools": "workspace",
    # Knowledge: documents, references, packages, skills and templates.
    "documents": "workspace",
    "references": "workspace",
    "reference_types": "workspace",
    "packages": "workspace",
    "package_documents": "workspace",
    "package_references": "workspace",
    "skills": "workspace",
    "user_skills": "workspace",
    "skill_files": "workspace",
    "skill_removal_notices": "workspace",
    "skill_blobs": "workspace",
    "templates": "workspace",
    "template_installs": "workspace",
    "template_install_resources": "workspace",
    "template_run_records": "workspace",
    # Connectors and messaging integrations.
    "service_connections": "workspace",
    "custom_connectors": "workspace",
    "apps": "workspace",
    # The packages of apps Switch hosts and the items it keeps for them:
    # each version, its files, and the files' bytes (base64 in the row).
    "app_versions": "workspace",
    "app_looks": "workspace",
    "app_files": "workspace",
    "app_blobs": "workspace",
    "app_item_files": "workspace",
    "app_uploads": "workspace",
    "app_object_deletions": "workspace",
    "service_grants": "workspace",
    "service_token_issuances": "workspace",
    "collaboration_bridges": "workspace",
    # Which of the workspace's channels were told they are connected to Switch.
    "channel_connection_notices": "workspace",
    "messaging_installs": "workspace",
    "external_users": "workspace",
    "external_user_claims": "workspace",
    "external_user_link_requests": "workspace",
    # The organization's own rows.
    "organizations": "organization",
    "organization_members": "organization",
    "organization_audit_events": "organization",
    "organization_service_settings": "organization",
    "organization_app_credentials": "organization",
    "organization_trust_settings": "organization",
    # The people in it.
    "users": "people",
    "oidc_identities": "people",
}

# Every table the export leaves out whole, and why.
EXCLUDED_TABLES: dict[str, str] = {
    # Internal plumbing: queues, cursors, leases and live state, which say
    # how Switch was delivering the organization's data, not what it is.
    "delivery_cursors": "How far each client's delivery loop has read each room: plumbing.",
    "agent_events": "Each agent's delivery queue: its own copy of the messages addressed to it, which are in messages. Plumbing.",
    "agent_event_heads": "The bounds of each agent's delivery queue: plumbing.",
    "agent_event_drops": "Where an agent's delivery queue was trimmed: plumbing.",
    "agent_poll_positions": "Where each agent's readers have got to in its queue: plumbing.",
    "agent_position_tickets": "Handles for positions in an agent's queue: plumbing.",
    "agent_room_reads": "How far each agent has caught up in each room: plumbing.",
    "agent_connections": "Agents' live connections to a server process: plumbing.",
    "agent_connection_rooms": "Which rooms each live agent connection serves: plumbing.",
    "agent_session_placements": "Which connection holds each agent session now: plumbing.",
    "agent_session_command_relays": "Session commands waiting for the process that can deliver them: a queue.",
    "agent_runtime_states": "Whether each agent is busy right now, refreshed as it works: transient state.",
    "agent_controller_operations": "Commands queued for a device (start or stop an agent) and their results: a queue.",
    "agent_controller_enrollment_codes": "One-time codes a device enrolls with, used or expired within minutes; the devices are in agent_controllers.",
    "role_leases": "Which agent session holds a room role now, renewed while it runs: leases.",
    "pending_agent_requests": "In-flight agent change and deletion confirmations, and agents' requests to their owners for a secret: a deletion lapses after two minutes, a change after ten, after which it stays only for its owner to reopen until a newer request replaces it; a secret request after seven days. Transient state.",
    "pending_attachment_groups": "Multi-file posts waiting for their last file before delivery: a queue; the files are in messages.",
    "pending_decisions": "Messages waiting for the router to decide who they are for: a queue.",
    "messaging_event_receipts": "Ids of platform events already handled, to drop repeats: plumbing.",
    "bridge_message_map": "Which platform post each message became, to carry edits and deletions across; the platforms' copies are listed under not_included.",
    "approval_request_posts": "The cards an approval request was posted as on a messaging platform, and their answer tokens; the requests are in approval_requests.",
    "steered_message_marks": "Reactions marking messages an agent took mid-turn on a messaging platform: display bookkeeping.",
    "turn_status_posts": "Status reactions and posts showing an agent's turn on a messaging platform: display bookkeeping.",
    "chat_reads": "How far each person has read each chat: plumbing.",
    "chat_operations": "Records of chat requests, to recognise a retry: plumbing.",
    "tenant_data_moves": "Which one-off data migrations have run on the workspace: bookkeeping.",
    "sign_in_flows": (
        "Service sign-ins in progress, expiring within ten minutes. The id is "
        "the OAuth state, and the rest is an encrypted PKCE verifier and "
        "hashed one-time secrets; the connections they made are in "
        "service_connections."
    ),
    "messaging_install_states": (
        "Messaging installs in progress, expiring within minutes. The id is "
        "the single-use state of the install; the installs they made are in "
        "messaging_installs."
    ),
    "server_settings": (
        "Settings the operator sets for the whole server; they name no organization."
    ),
    "server_audit_events": (
        "The server operator's own log, for the whole server. Entries about "
        "this organization, the record of this export among them, stay with "
        "the operator."
    ),
    "cloud_machines": (
        "A person's hosted machine (its instance, disk and state), global to "
        "the server and operational. Which of the organization's workspaces "
        "it serves is in machine_workspaces; its disk is not read (see "
        "not_included)."
    ),
    "hosted_migrations": (
        "The record of moving a person's hosted machine: cloud resource ids "
        "and copy counters only."
    ),
    "box_update_records": (
        "When a person's hosted box was told of and stopped for an image "
        "update: global, as cloud_machines is, and operational."
    ),
    "box_update_requests": (
        "When a person pressed Update on their hosted box and how it went: "
        "global, as cloud_machines is, and operational."
    ),
    "box_update_targets": (
        "The box image updates Core has seen (a digest, an urgency, two "
        "times): global and operational, nothing of a person or workspace."
    ),
    "hosted_operator_reports": "The hosted box operator's report about itself.",
    "hosted_pool_boxes": "Warm-pool boxes that belong to no one yet.",
    "identity_sessions": (
        "Sign-in sessions at the identity provider, holding encrypted refresh "
        "tokens: credentials, and per person rather than per organization."
    ),
    "browser_handoffs": (
        "One-time sign-in codes handed to a browser, kept as hashes and "
        "expiring within minutes: credentials."
    ),
    "auth_attempts": "Rate-limit counters on sign-in attempts: security internals.",
    "revoked_sessions": "Ids of revoked sign-in sessions: security internals.",
    "trust_settings": (
        "The server's own Switch Trust settings and API key. The "
        "organization's are in organization_trust_settings."
    ),
    "trust_inventory_targets": (
        "Switch Trust endpoints and encrypted keys the agent inventory has "
        "been sent to, shared across organizations so withdrawal outlives "
        "disconnect or deletion: operational plumbing and credentials."
    ),
    "trust_inventory_sent": (
        "Digests and retry state of agent inventory snapshots last sent to "
        "Switch Trust: operational sync bookkeeping."
    ),
    "service_oauth_clients": (
        "The server's OAuth client registrations with service vendors, and "
        "their secrets."
    ),
    "service_app_credentials": (
        "The server's own connector app credentials. The organization's are "
        "in organization_app_credentials."
    ),
    "deployment_identity": "The installation's own identity.",
    "telemetry_milestones": "The installation's own telemetry.",
    "telemetry_snapshot_watermark": "The installation's own telemetry.",
    "switch_core_processes": "The server's running processes.",
    "ownership_leases": "Which server process runs what.",
    "directory_event_cursors": (
        "How far the server has read the identity directory's events, for "
        "every organization at once."
    ),
    "schema_expand_only_revisions": (
        "Migration bookkeeping. The schema revision is in the manifest."
    ),
    "official_app_blobs": (
        "Global content-addressed blobs of official apps distributed by Switch, not owned by any organization."
    ),
    "official_app_files": (
        "Global file listings of official app releases distributed by Switch, not owned by any organization."
    ),
    "official_app_releases": (
        "Global catalog of official app releases distributed by Switch, not owned by any organization."
    ),
    "oidc_exchange_nonces": (
        "Short-lived one-time OIDC exchange nonces for hosted apps, expiring within minutes: security internals."
    ),
    "public_sandboxes": (
        "Ephemeral anonymous guest sandboxes for public apps, expiring within hours: transient state."
    ),
}

_CREDENTIAL = "A credential, kept encrypted; useless outside this server."
_HASH = "A one-way hash of a credential, kept to check it."

# Every column left out of a table the export writes, and why.
EXCLUDED_COLUMNS: dict[str, dict[str, str]] = {
    "users": {"password_hash": _HASH},
    "api_keys": {"key_hash": _HASH, "encrypted_key": _CREDENTIAL},
    "invitations": {"token_hash": _HASH},
    "external_user_link_requests": {
        "code_hash": _HASH,
        "prompt_token": (
            "The token a link prompt's buttons carry; whoever holds it can "
            "answer the prompt."
        ),
    },
    "collaboration_bridges": {
        "connection_config": (
            "The messaging app's connection settings, bot tokens and signing "
            "secrets among them, kept encrypted."
        ),
    },
    "messaging_installs": {"encrypted_bot_token": _CREDENTIAL},
    "decision_settings": {"api_key_encrypted": _CREDENTIAL},
    "machine_workspaces": {"enrollment_code_encrypted": _CREDENTIAL},
    "provider_connections": {"encrypted_credential": _CREDENTIAL},
    "service_connections": {"encrypted_secret": _CREDENTIAL},
    "apps": {"encrypted_secret": _CREDENTIAL},
    "service_token_issuances": {
        "token_sha256": _HASH,
        "encrypted_token": _CREDENTIAL,
    },
    "sealed_provider_logins": {
        "sealed": (
            "A provider login sealed to one device's key, which only that "
            "device can open."
        ),
    },
    "agent_secret_grants": {
        "sealed": (
            "A person's secret sealed to one device's key, which only that "
            "device can open."
        ),
    },
    "agent_controllers": {
        "device_hash": (
            "A one-way hash recognising the device a controller enrolls from; "
            "it means nothing outside this server."
        ),
    },
    "organization_app_credentials": {"encrypted_secrets": _CREDENTIAL},
    "organization_trust_settings": {"api_key_encrypted": _CREDENTIAL},
}

# The column holding attachment bytes: written as files, not into the table.
ATTACHMENT_TABLE = "media_blobs"
ATTACHMENT_COLUMN = "data"

# What Switch does not hold, and so cannot export, and how to get it.
NOT_INCLUDED: list[dict[str, str]] = [
    {
        "what": "Switch Trust",
        "why": (
            "When the organization connected a Switch Trust policy "
            "(organization_trust_settings), the messages Switch Trust checked "
            "are kept there, under the id of the room they were sent in. "
            "Switch has no way to read them back."
        ),
        "how": (
            "Ask the operator of the Switch Trust policy for the sessions "
            "named by the room ids in tables/rooms.jsonl."
        ),
    },
    {
        "what": "WorkOS",
        "why": (
            "Sign-in and directory records (users, organization memberships, "
            "SSO connections, directory sync) are held by WorkOS. Switch's "
            "copies of names and email addresses are in tables/users.jsonl, "
            "the WorkOS organization id in tables/organizations.jsonl and "
            "each person's WorkOS user id in tables/oidc_identities.jsonl "
            "(sub)."
        ),
        "how": "Export them from WorkOS, by those ids.",
    },
    {
        "what": "Hosted machine disks",
        "why": (
            "Files on the disks of hosted cloud machines (agents' working "
            "folders, saved logins) are not read by Switch."
        ),
        "how": "Copy them from the machine while it runs.",
    },
    {
        "what": "Messaging platforms",
        "why": (
            "Copies of messages bridged to Slack, Microsoft Teams, Discord, "
            "Mattermost or Telegram are held by those platforms."
        ),
        "how": "Export them from each platform.",
    },
    {
        "what": "People's own devices",
        "why": (
            "Agent sessions run by Switch Console or an agents controller on a "
            "person's own machine keep their local files and transcripts there."
        ),
        "how": "Copy them from the device.",
    },
    {
        "what": "Backups and logs",
        "why": (
            "Database backups and application logs are the operator's, not "
            "part of the organization's data as Switch holds it."
        ),
        "how": "Ask the operator.",
    },
]

# Rows fetched per round trip: for most tables, and for attachments, whose
# rows carry up to `agent_media_max_bytes` of data each.
_BATCH_ROWS = 1000
_BATCH_ATTACHMENTS = 4

# A column named like this, in a table the export writes, is a credential
# unless `EXCLUDED_COLUMNS` leaves it out or `NOT_SECRET` says why it is not;
# one named `..._id` refers to a row and is not.
SECRET_NAME = re.compile(
    r"secret|token|password|hash|encrypted|sealed|verifier|nonce|credential|"
    r"private|api_key"
)

# Columns whose names look like a credential and are not one.
NOT_SECRET: dict[str, dict[str, str]] = {
    "rooms": {
        "kickoff_hash": "A digest of a template run's kickoff, to recognise it.",
    },
    "app_versions": {
        "content_hash": "A SHA-256 digest of the app version's package files, not a credential.",
    },
    "sealed_provider_logins": {
        "sealed_by": "Who sealed the login: an account id.",
    },
    "agent_secret_deliveries": {
        "secret_name": "The name a secret was delivered as, never its value.",
    },
    "service_connections": {
        "secret_revision": "A counter bumped each time the secret is replaced.",
    },
    "session_activity_items": {
        "output_tokens": "How many tokens the agent wrote in a turn: a count.",
        "context_used_tokens": "How many model tokens a turn left in context.",
        "context_window_tokens": "How many model tokens the context holds.",
    },
}


class ExportRefused(Exception):
    """The export can't be made; the message says why, for the operator."""


@dataclass(frozen=True)
class ExportedWorkspace:
    id: str
    slug: str
    name: str


@dataclass
class ExportReceipt:
    path: Path
    sha256: str
    organization_id: str
    slug: str
    workspaces: list[ExportedWorkspace]
    rows: dict[str, int]
    attachments: int
    attachment_bytes: int
    skill_blob_files: int = 0
    skill_blob_bytes: int = 0
    missing_skill_blobs: int = 0
    corrupt_skill_blobs: int = 0


@dataclass
class _Snapshot:
    organization_id: str
    tenant_ids: list[str]
    people: set[str] = field(default_factory=set)
    rows: dict[str, int] = field(default_factory=dict)
    attachments: int = 0
    attachment_bytes: int = 0
    skill_blob_files: int = 0
    skill_blob_bytes: int = 0
    missing_skill_blobs: int = 0
    corrupt_skill_blobs: int = 0


def inventory_problems() -> list[str]:
    """What the inventory gets wrong about the schema, in words. Empty when
    every table is either exported or excluded, never both; every table the
    purge deletes from, or that is scoped to a workspace or organization, is
    one of them; and every excluded column exists."""
    tables = set(Base.metadata.tables)
    problems = []
    both = sorted(set(EXPORTED) & set(EXCLUDED_TABLES))
    if both:
        problems.append(f"Both exported and excluded: {both}.")
    tenant_scoped = scoped_tables(Base.metadata)
    organization_scoped = organization_scoped_tables(Base.metadata)
    must_decide = (
        set(WORKSPACE_TABLES) | set(tenant_scoped) | set(organization_scoped)
    ) | GLOBAL_TABLES
    undecided = sorted(must_decide - set(EXPORTED) - set(EXCLUDED_TABLES))
    if undecided:
        problems.append(
            f"Neither exported nor excluded: {undecided}. Add each to "
            "EXPORTED or, with a reason, to EXCLUDED_TABLES."
        )
    stale = sorted((set(EXPORTED) | set(EXCLUDED_TABLES)) - tables)
    if stale:
        problems.append(f"Not in the schema: {stale}.")
    for name, scope in EXPORTED.items():
        if name not in tables:
            continue
        expected = (
            "workspace"
            if name in tenant_scoped
            else "organization"
            if name in organization_scoped
            else "people"
        )
        if scope != expected:
            problems.append(f"{name} is exported as {scope}, but is {expected}.")
    for name, columns in EXCLUDED_COLUMNS.items():
        if name not in EXPORTED:
            problems.append(f"Columns excluded from {name}, which is not exported.")
            continue
        missing = sorted(set(columns) - set(Base.metadata.tables[name].columns.keys()))
        if missing:
            problems.append(f"{name} has no column {missing}.")
    return problems


def exported_columns(table: Table) -> list[str]:
    """The columns of `table` written to its JSON Lines file."""
    excluded = EXCLUDED_COLUMNS.get(table.name, {})
    return [
        column.name
        for column in table.columns
        if column.name not in excluded
        and not (table.name == ATTACHMENT_TABLE and column.name == ATTACHMENT_COLUMN)
    ]


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes | memoryview):
        return base64.b64encode(bytes(value)).decode("ascii")
    raise TypeError(f"Can't write a {type(value).__name__} into the export")


def _line(row: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(dict(row), default=_json_value, ensure_ascii=False, sort_keys=False)
        + "\n"
    ).encode("utf-8")


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_name(filename: str | None) -> str:
    """A file name safe to put in an archive path: the last component of
    `filename`, with anything outside a plain set replaced."""
    name = _UNSAFE.sub("_", (filename or "").rsplit("/", 1)[-1]).strip("._")
    return name[:120] or "file"


def _schema_revision(connection: Connection) -> list[str]:
    return sorted(MigrationContext.configure(connection).get_current_heads())


@dataclass
class OrganizationExport:
    session_factory: async_sessionmaker[AsyncSession]
    # The engine behind `session_factory`, for the one connection the
    # snapshot is read on.
    engine: AsyncEngine

    async def run(
        self,
        reference: str,
        path: Path,
        request: str,
        *,
        include_default_workspace: bool,
    ) -> ExportReceipt:
        """Export the organization `reference` names (by id, slug or WorkOS
        id) into a new archive at `path`, and record it in the server's audit
        log against `request`. Raises `ExportRefused`, having written
        nothing, when it can't: among others, for an organization holding
        the server's default workspace, unless `include_default_workspace`
        is set and the server has no other organization."""
        if not request.strip():
            raise ExportRefused("Say which request the export answers.")
        problems = inventory_problems()
        if problems:
            raise ExportRefused(
                "The export's table inventory does not match the schema: "
                + " ".join(problems)
            )
        try:
            organization_id = await find_organization(self.session_factory, reference)
        except PurgeRefused as error:
            raise ExportRefused(str(error)) from error
        before = sorted(
            await tenants_of_organization(self.session_factory, organization_id)
        )
        if TENANT_ZERO_ID in before and not include_default_workspace:
            raise ExportRefused(
                "The organization holds the server's default workspace, where "
                "every new account starts, so its export would hold other "
                "organizations' people too. On a server with one organization, "
                "add --include-default-workspace."
            )
        if (
            TENANT_ZERO_ID in before
            and await only_organization_id(self.session_factory) != organization_id
        ):
            raise ExportRefused(
                "The organization holds the server's default workspace, and the "
                "server has other organizations, whose people may be in it too. "
                "--include-default-workspace is only for a server with one "
                "organization."
            )
        try:
            archive = os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            )
        except FileExistsError as error:
            raise ExportRefused(
                f"{path} already exists; it is not overwritten."
            ) from error
        except OSError as error:
            raise ExportRefused(f"Can't create {path}: {error}") from error
        try:
            with archive:
                receipt = await self._write(
                    archive, path, organization_id, before, request
                )
            receipt.sha256 = _digest(path)
            await self._record(receipt, request)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return receipt

    async def _write(
        self,
        archive: IO[bytes],
        path: Path,
        organization_id: str,
        before: list[str],
        request: str,
    ) -> ExportReceipt:
        async with self.engine.connect() as plain:
            connection = await plain.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            async with connection.begin():
                isolation, read_only = (
                    await connection.execute(
                        text(
                            "SELECT current_setting('transaction_isolation'), "
                            "current_setting('transaction_read_only')"
                        )
                    )
                ).one()
                if (isolation, read_only) != ("repeatable read", "on"):
                    raise ExportRefused(
                        f"The snapshot is {isolation}, read only {read_only}, "
                        "not repeatable read and read only."
                    )
                after = sorted(
                    await tenants_of_organization(self.session_factory, organization_id)
                )
                if before != after:
                    raise ExportRefused(
                        "A workspace joined or left the organization as the "
                        "export started. Run it again."
                    )
                snapshot = _Snapshot(organization_id=organization_id, tenant_ids=after)
                return await self._read(connection, snapshot, archive, path, request)

    async def _read(
        self,
        connection: AsyncConnection,
        snapshot: _Snapshot,
        archive: IO[bytes],
        path: Path,
        request: str,
    ) -> ExportReceipt:
        organization_id = snapshot.organization_id
        await _bind(connection, None, organization_id)
        organization = (
            await connection.execute(
                select(Organization.slug, Organization.name).where(
                    Organization.id == organization_id
                )
            )
        ).one_or_none()
        if organization is None:
            raise ExportRefused(
                f"Organization {organization_id} has been purged; there is "
                "nothing left to export."
            )
        snapshot.people.update(
            (
                await connection.execute(
                    select(OrganizationMember.user_id).where(
                        OrganizationMember.organization_id == organization_id
                    )
                )
            ).scalars()
        )
        workspaces = []
        for tenant_id in snapshot.tenant_ids:
            await _bind(connection, tenant_id, organization_id)
            tenant = (
                await connection.execute(
                    select(Tenant.id, Tenant.slug, Tenant.name).where(
                        Tenant.id == tenant_id,
                        Tenant.organization_id == organization_id,
                    )
                )
            ).one_or_none()
            if tenant is None:
                raise ExportRefused(
                    f"Workspace {tenant_id} is not in the organization's snapshot. "
                    "Run it again."
                )
            workspaces.append(ExportedWorkspace(*tenant))
            snapshot.people.update(
                (
                    await connection.execute(
                        select(TenantMember.user_id).where(
                            TenantMember.tenant_id == tenant_id
                        )
                    )
                ).scalars()
            )
        revision = await connection.run_sync(_schema_revision)
        generated_at = datetime.now(UTC)

        with zipfile.ZipFile(
            archive, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
        ) as zipped:
            for table in Base.metadata.sorted_tables:
                if table.name in EXPORTED:
                    await self._table(connection, zipped, table, snapshot)
            manifest = _manifest(
                snapshot,
                slug=organization.slug,
                name=organization.name,
                workspaces=workspaces,
                generated_at=generated_at,
                revision=revision,
                request=request,
            )
            zipped.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            )
        return ExportReceipt(
            path=path,
            sha256="",
            organization_id=organization_id,
            slug=organization.slug,
            workspaces=workspaces,
            rows=snapshot.rows,
            attachments=snapshot.attachments,
            attachment_bytes=snapshot.attachment_bytes,
            skill_blob_files=snapshot.skill_blob_files,
            skill_blob_bytes=snapshot.skill_blob_bytes,
            missing_skill_blobs=snapshot.missing_skill_blobs,
            corrupt_skill_blobs=snapshot.corrupt_skill_blobs,
        )

    async def _table(
        self,
        connection: AsyncConnection,
        zipped: zipfile.ZipFile,
        table: Table,
        snapshot: _Snapshot,
    ) -> None:
        scope = EXPORTED[table.name]
        names = exported_columns(table)
        attachments = table.name == ATTACHMENT_TABLE
        selected = [table.c[name] for name in names]
        if attachments:
            selected.append(table.c[ATTACHMENT_COLUMN])
        count = 0
        # Spooled to disk first: an attachment is an archive entry of its
        # own, and a zip takes one entry at a time.
        with tempfile.TemporaryFile() as lines:
            for tenant_id, where in _scopes(table, scope, snapshot):
                await _bind(connection, tenant_id, snapshot.organization_id)
                statement = (
                    select(*selected)
                    .where(where)
                    .order_by(*table.primary_key.columns)
                    .execution_options(
                        yield_per=_BATCH_ATTACHMENTS if attachments else _BATCH_ROWS
                    )
                )
                pending_skill_rows: list[dict[str, Any]] = []
                async for row in await connection.stream(statement):
                    values = {name: row._mapping[name] for name in names}
                    if attachments:
                        values["file"] = self._attachment(
                            zipped, snapshot, values, row._mapping[ATTACHMENT_COLUMN]
                        )
                        lines.write(_line(values))
                    elif table.name == "skill_blobs":
                        pending_skill_rows.append(values)
                        if len(pending_skill_rows) >= _SKILL_BLOB_EXPORT_CONCURRENCY:
                            await self._flush_skill_blob_batch(
                                zipped, snapshot, lines, pending_skill_rows
                            )
                            pending_skill_rows.clear()
                    else:
                        lines.write(_line(values))
                    count += 1
                if pending_skill_rows:
                    await self._flush_skill_blob_batch(
                        zipped, snapshot, lines, pending_skill_rows
                    )
                    pending_skill_rows.clear()
            lines.seek(0)
            with zipped.open(
                f"tables/{table.name}.jsonl", "w", force_zip64=True
            ) as out:
                shutil.copyfileobj(lines, out)
        snapshot.rows[table.name] = count

    def _attachment(
        self,
        zipped: zipfile.ZipFile,
        snapshot: _Snapshot,
        values: dict[str, Any],
        data: bytes,
    ) -> str:
        name = (
            f"attachments/{values['tenant_id']}/{values['id']}/"
            f"{_safe_name(values['filename'])}"
        )
        with zipped.open(name, "w", force_zip64=True) as out:
            out.write(data)
        snapshot.attachments += 1
        snapshot.attachment_bytes += len(data)
        return name

    async def _flush_skill_blob_batch(
        self,
        zipped: zipfile.ZipFile,
        snapshot: _Snapshot,
        lines: IO[bytes],
        batch: list[dict[str, Any]],
    ) -> None:
        s3_rows = [v for v in batch if v.get("storage") == "s3"]
        fetched_by_idx: dict[
            int, tuple[Literal["ok", "missing", "corrupt"], bytes | None]
        ] = {}
        if s3_rows:
            s3_indices = [i for i, v in enumerate(batch) if v.get("storage") == "s3"]
            fetched = await asyncio.gather(
                *(self._fetch_skill_blob_s3(batch[i]) for i in s3_indices)
            )
            for idx, result in zip(s3_indices, fetched, strict=True):
                fetched_by_idx[idx] = result

        for idx, values in enumerate(batch):
            if idx in fetched_by_idx:
                status, raw = fetched_by_idx[idx]
                if status == "missing":
                    values["file"] = None
                    values["storage_missing"] = True
                    snapshot.missing_skill_blobs += 1
                elif status == "corrupt":
                    values["file"] = None
                    values["storage_corrupt"] = True
                    snapshot.corrupt_skill_blobs += 1
                else:
                    assert raw is not None
                    tenant_id = str(values["tenant_id"])
                    digest = str(values["content_sha256"])
                    name = f"skill_blobs/{tenant_id}/{digest}"
                    with zipped.open(name, "w", force_zip64=True) as out:
                        out.write(raw)
                    values["file"] = name
                    snapshot.skill_blob_files += 1
                    snapshot.skill_blob_bytes += len(raw)
            lines.write(_line(values))

    async def _fetch_skill_blob_s3(
        self,
        values: dict[str, Any],
    ) -> tuple[Literal["ok", "missing", "corrupt"], bytes | None]:
        store = get_skill_blob_store()
        if not isinstance(store, DefaultSkillBlobStore) or store.object_client is None:
            raise SkillBlobStorageUnavailableError(
                "Skill storage is unavailable: cannot export S3-backed skill blobs "
                "without a configured S3 bucket."
            )
        tenant_id = str(values["tenant_id"])
        digest = str(values["content_sha256"])
        size_bytes = int(values["size_bytes"])
        key = build_skill_object_key(store.key_prefix, tenant_id, digest)
        try:
            raw = await store.object_client.get(
                key, max_bytes=size_bytes + 1, deadline=None
            )
        except ObjectNotFoundError:
            logger.warning(
                "S3 skill blob missing during organization export: tenant=%s sha256=%s",
                tenant_id,
                digest,
            )
            return "missing", None
        except ObjectCorruptError as exc:
            logger.error(
                "S3 skill blob corrupt during organization export: tenant=%s sha256=%s: %s",
                tenant_id,
                digest,
                exc,
            )
            return "corrupt", None

        if len(raw) != size_bytes or hashlib.sha256(raw).hexdigest() != digest:
            logger.error(
                "S3 skill blob integrity mismatch during organization export: "
                "tenant=%s sha256=%s (expected_size=%d, got_size=%d)",
                tenant_id,
                digest,
                size_bytes,
                len(raw),
            )
            return "corrupt", None
        return "ok", raw

    async def _record(self, receipt: ExportReceipt, request: str) -> None:
        async with self.session_factory() as session:
            await record_server_audit_event(
                session,
                actor_user_id=None,
                action=ServerAuditAction.ORGANIZATION_EXPORTED,
                target_type="organization",
                target_id=receipt.organization_id,
                details={
                    "slug": receipt.slug,
                    "workspaces": [workspace.id for workspace in receipt.workspaces],
                    "request": request,
                    "sha256": receipt.sha256,
                    "rows": sum(receipt.rows.values()),
                    "attachments": receipt.attachments,
                    "skill_blob_files": receipt.skill_blob_files,
                    "skill_blob_bytes": receipt.skill_blob_bytes,
                    "missing_skill_blobs": receipt.missing_skill_blobs,
                    "corrupt_skill_blobs": receipt.corrupt_skill_blobs,
                },
            )
            await session.commit()


def _scopes(
    table: Table, scope: Scope, snapshot: _Snapshot
) -> list[tuple[str | None, Any]]:
    """Each workspace to bind for reading `table`, with the condition
    choosing its rows there."""
    if scope == "workspace":
        column = table.c[scoped_tables(Base.metadata)[table.name]]
        return [(tenant_id, column == tenant_id) for tenant_id in snapshot.tenant_ids]
    if scope == "organization":
        column = table.c[organization_scoped_tables(Base.metadata)[table.name]]
        return [(None, column == snapshot.organization_id)]
    # One array parameter, not one parameter per person: a statement takes
    # at most 32767.
    people = bindparam("people", sorted(snapshot.people), type_=ARRAY(Text))
    if table.name == User.__tablename__:
        return [(None, table.c.id == any_(people))]
    if table.name == OidcIdentity.__tablename__:
        return [(None, table.c.user_id == any_(people))]
    raise AssertionError(f"No people's rows are known for {table.name}")


async def _bind(
    connection: AsyncConnection, tenant_id: str | None, organization_id: str
) -> None:
    """Bind the workspace (or none, for the organization's own rows) for
    what is read next, for the rest of the transaction, as
    `db/tenant_session.py` binds a session at its start."""
    await connection.execute(
        text(
            "SELECT set_config('app.tenant_id', :tenant_id, true), "
            "set_config('app.organization_id', :organization_id, true)"
        ),
        {"tenant_id": tenant_id or "", "organization_id": organization_id},
    )


def _manifest(
    snapshot: _Snapshot,
    *,
    slug: str,
    name: str,
    workspaces: list[ExportedWorkspace],
    generated_at: datetime,
    revision: list[str],
    request: str,
) -> dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "organization": {"id": snapshot.organization_id, "slug": slug, "name": name},
        "workspaces": [
            {"id": workspace.id, "slug": workspace.slug, "name": workspace.name}
            for workspace in workspaces
        ],
        "generated_at": generated_at.isoformat(),
        "schema_revision": revision,
        "request": request,
        "tables": {
            table: {
                "file": f"tables/{table}.jsonl",
                "rows": rows,
                "scope": EXPORTED[table],
                "columns": exported_columns(Base.metadata.tables[table]),
            }
            for table, rows in snapshot.rows.items()
        },
        "attachments": {
            "folder": "attachments/",
            "files": snapshot.attachments,
            "bytes": snapshot.attachment_bytes,
            "note": (
                "One file per media_blobs row, at the path its 'file' field "
                "names; message_attachments rows refer to them by uri."
            ),
        },
        **(
            {
                "skill_blobs": {
                    "folder": "skill_blobs/",
                    "files": snapshot.skill_blob_files,
                    "bytes": snapshot.skill_blob_bytes,
                    "missing": snapshot.missing_skill_blobs,
                    "corrupt": snapshot.corrupt_skill_blobs,
                    "note": (
                        "One file per S3-backed skill_blobs row, at the path its "
                        "'file' field names; database-backed rows carry base64 "
                        "'data' inline in tables/skill_blobs.jsonl."
                    ),
                }
            }
            if (
                snapshot.skill_blob_files
                or snapshot.missing_skill_blobs
                or snapshot.corrupt_skill_blobs
            )
            else {}
        ),
        "excluded": {
            "tables": EXCLUDED_TABLES,
            "columns": EXCLUDED_COLUMNS,
        },
        "not_included": NOT_INCLUDED,
    }


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as archive:
        for chunk in iter(lambda: archive.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
