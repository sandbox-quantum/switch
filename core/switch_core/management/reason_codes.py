"""Reason codes carried in error envelopes, status reports and placement refusals.

The codes from the controller contract (§9), plus the few v1 adds for its own
routes. `no_stream` and `managed_by_controller` are also answered by Core's
bearer middleware and controller stream, which name the same strings without
importing this module. A code is part of the wire contract: a controller acts on it, so it
is never renamed.
"""

from __future__ import annotations

PROTOCOL_UNSUPPORTED = "protocol_unsupported"
TOKEN_EXPIRED = "token_expired"
CONTROLLER_REVOKED = "controller_revoked"
NOT_ASSIGNED = "not_assigned"
TAKEN_OVER = "taken_over"
STALE_GENERATION = "stale_generation"
UNKNOWN_CONNECTION = "unknown_connection"
NO_STREAM = "no_stream"
MANAGED_BY_CONTROLLER = "managed_by_controller"
# Switch names and removes a cloud device, not its owner or an admin.
CLOUD_MANAGED = "cloud_managed"
ALREADY_CLAIMED = "already_claimed"
CANCELLED = "cancelled"
LEASE_EXPIRED = "lease_expired"
PROVIDER_NOT_INSTALLED = "provider_not_installed"
PROVIDER_VERSION_UNSUPPORTED = "provider_version_unsupported"
PROVIDER_LOGIN_MISSING = "provider_login_missing"
PROVIDER_LOGIN_EXPIRED = "provider_login_expired"
CONNECTOR_NOT_CONNECTED = "connector_not_connected"
CONNECTOR_REVOKED = "connector_revoked"
GRANT_MISSING = "grant_missing"
GRANT_ACCOUNT_CHANGED = "grant_account_changed"
GRANT_NO_ACCESS = "grant_no_access"
DEFINITION_INVALID = "definition_invalid"
REPO_CLONE_FAILED = "repo_clone_failed"
CRASH_LOOP = "crash_loop"
# The config an agent's host would read is too large for it (1 MiB): the
# controller doesn't write it, and the agent runs as it was.
CONFIG_TOO_LARGE = "config_too_large"
OUT_OF_MEMORY = "out_of_memory"
DISK_FULL = "disk_full"
CAPACITY_EXCEEDED = "capacity_exceeded"
CONTROLLER_OFFLINE = "controller_offline"
# A placement on a Switch Cloud box that is still starting or coming back, whose
# controller hasn't reported yet: retry shortly (Console waits up to 2 minutes).
MACHINE_STARTING = "machine_starting"
# A provider sign-in or check on a Switch Cloud machine its owner stopped, or
# one an administrator holds stopped: nothing waits for it to start again.
MACHINE_STOPPED = "machine_stopped"
INTERNAL = "internal"

FORBIDDEN = "forbidden"
INVALID_CREDENTIAL = "invalid_credential"
ENROLLMENT_CODE_INVALID = "enrollment_code_invalid"
OPERATION_UNSUPPORTED = "operation_unsupported"
NOT_FOUND = "not_found"
VALIDATION_ERROR = "validation_error"
# The workspace is archived: nothing new is set up in it until it is restored.
WORKSPACE_ARCHIVED = "workspace_archived"
# The agent, or the account, is suspended (`accounts/suspension.py`); Core's
# bearer middleware names the same strings.
AGENT_SUSPENDED = "agent_suspended"
ACCOUNT_SUSPENDED = "account_suspended"
# The server runs agent management, but not for this workspace (the hosted
# config's `management_tenant_ids`).
WORKSPACE_NOT_ENABLED = "workspace_not_enabled"
# An operator paused this user, or a workspace admin turned hosted agents off
# for them in this workspace: their cloud box's controllers
# get no new credential, token or placement until it's undone.
HOSTED_PAUSED = "paused_by_switch"
HOSTED_TURNED_OFF = "turned_off_by_admin"
# No box cluster is configured on this server, so a box's controller is
# refused for now. Nothing about it is revoked: a box controller keeps its
# identity and backs off, and carries on once a box cluster is configured. The
# name is kept: released box controllers read it.
HOSTED_V2_OFF = "hosted_v2_off"
# An operator is moving this machine from v1 to a v2 box: no login is given to
# it until the move is done, so none is sealed to a box before its files and
# agents are there.
HOSTED_MIGRATING = "migration_in_progress"
# Too many asks of one kind in a while: wait, then ask again.
RATE_LIMITED = "rate_limited"

ALL_REASON_CODES = frozenset(
    {
        PROTOCOL_UNSUPPORTED,
        TOKEN_EXPIRED,
        CONTROLLER_REVOKED,
        NOT_ASSIGNED,
        TAKEN_OVER,
        STALE_GENERATION,
        UNKNOWN_CONNECTION,
        NO_STREAM,
        MANAGED_BY_CONTROLLER,
        CLOUD_MANAGED,
        ALREADY_CLAIMED,
        CANCELLED,
        LEASE_EXPIRED,
        PROVIDER_NOT_INSTALLED,
        PROVIDER_VERSION_UNSUPPORTED,
        PROVIDER_LOGIN_MISSING,
        PROVIDER_LOGIN_EXPIRED,
        CONNECTOR_NOT_CONNECTED,
        CONNECTOR_REVOKED,
        GRANT_MISSING,
        GRANT_ACCOUNT_CHANGED,
        DEFINITION_INVALID,
        REPO_CLONE_FAILED,
        CRASH_LOOP,
        CONFIG_TOO_LARGE,
        OUT_OF_MEMORY,
        DISK_FULL,
        CAPACITY_EXCEEDED,
        CONTROLLER_OFFLINE,
        MACHINE_STARTING,
        MACHINE_STOPPED,
        INTERNAL,
        FORBIDDEN,
        INVALID_CREDENTIAL,
        ENROLLMENT_CODE_INVALID,
        OPERATION_UNSUPPORTED,
        NOT_FOUND,
        VALIDATION_ERROR,
        WORKSPACE_ARCHIVED,
        AGENT_SUSPENDED,
        ACCOUNT_SUSPENDED,
        WORKSPACE_NOT_ENABLED,
        HOSTED_PAUSED,
        HOSTED_TURNED_OFF,
        HOSTED_V2_OFF,
        HOSTED_MIGRATING,
        RATE_LIMITED,
    }
)
