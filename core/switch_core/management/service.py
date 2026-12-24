"""What the management routes do, behind both doors.

The controller routes (bearer, on the agent bridge) and the owner's routes
(cookie, on the gateway) are thin: they authenticate, parse, and call in
here. Every method that changes something commits and only then nudges the
controllers it affected, so a controller woken by a nudge always finds the
change already visible.

Every change that affects what a controller should run bumps that
controller's `assignment_revision`; every change to one agent's definition,
desired state or placement bumps the definition's own `revision`. A move
bumps both controllers.

Placement is also told to Core, after the commit: which controller runs each
agent is Core's `ControllerPresence`, which lets that controller act as the
agent and carries the agent's events on that controller's stream alone. A move
rebinds the agent, which is what fences the old controller out.
"""

from __future__ import annotations

import logging
import ntpath
import posixpath
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.suspension import owner_is_suspended
from switch_core.agent_icon import (
    InvalidIconUrl,
    drop_third_party_avatar,
    new_icon_url,
    normalise_icon_url,
)
from switch_core.archived_workspace import WORKSPACE_ARCHIVED, is_archived
from switch_core.box_cluster import box_cluster_on, controller_backend, on_box
from switch_core.bridges.agent.auth import ControllerPrincipal
from switch_core.bridges.agent.protocol.agent_core import AgentCore, AgentExistsError
from switch_core.bridges.agent.protocol.controller_presence import (
    DETACH_DELETED,
    DETACH_UNASSIGNED,
    DISCONNECT_REVOKED,
    ConnectionNotLetGoError,
    ControllerConnection,
    ControllerPresence,
    ControllerRevokedError,
    ControllerTakenOverError,
    UnknownControllerConnectionError,
)
from switch_core.bridges.agent.protocol.liveness import HEARTBEAT_LAPSED, TAKEN_OVER
from switch_core.config import ControllerRelease
from switch_core.db.audit import (
    AuditAction,
    escalation_details,
    record_audit_event,
    request_actor,
)
from switch_core.db.models import (
    CONTROLLER_ENROLLMENT_KEY_TYPE,
    CONTROLLER_KEY_TYPE,
    Agent,
    AgentController,
    AgentControllerEnrollmentCode,
    AgentControllerOperation,
    ApiKey,
    CloudMachine,
    HostedMigration,
    MachineWorkspace,
    ServiceTokenIssuance,
    require_tenant_id,
)
from switch_core.db.models import AgentDefinition as AgentDefinitionRow
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_operation_store import (
    AgentControllerOperationStore,
)
from switch_core.db.stores.agent_controller_store import AgentControllerStore
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_STOPPED_BY_ADMIN,
    CloudMachineStore,
    admin_stopped,
    note_onboarding_activity,
    owner_stopped,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.switch_core_process_store import SwitchCoreProcessStore
from switch_core.db.stores.template_install_store import TemplateInstallStore
from switch_core.db.tenant_lookup import tenants_with_login_checks_to_sweep
from switch_core.feature_flags import (
    ADDITIONAL_AGENT_PROVIDERS,
    CONTROLLER_FEATURE_FLAGS,
    skills_enabled,
)
from switch_core.gateway.cloud_controllers import (
    enroll_revoked_again,
    machine_of_controller,
    note_enrolled,
    record_controller_status,
    wake_controller_machine,
)
from switch_core.gateway.known_agents import KnownAgent, provider_known_agent
from switch_core.management import reason_codes, tokens
from switch_core.management.bindings import binding_of
from switch_core.management.device_identity import device_hash, is_device_id
from switch_core.management.errors import ManagementError, not_found
from switch_core.management.placement import (
    ControllerState,
    attached_report_within_s,
    controller_state,
    is_revoked,
    provider_auth,
    require_placement,
)
from switch_core.management.room_settings import RoomAgentSettings
from switch_core.management.schemas import (
    ControllerDescription,
    CreateManagedAgentRequest,
    DefinitionV1,
    KiroSignInChoice,
    StatusReport,
    assignment_entry,
    can_sign_in_through_a_browser,
    controller_release_view,
    controller_view,
    managed_agent_view,
    operation_view,
    operation_wire,
    sealed_login_view,
    supports_isolated_skills,
    supports_room_skills,
    supports_skill_pieces,
    takes_compact_at_tokens,
    takes_kiro_choice,
    takes_model_logins,
    workspaces_dir_of,
)
from switch_core.management.sealed_logins import PublicKey
from switch_core.management.signals import ControllerSignals
from switch_core.process_lease import ProcessLeases, read_leases
from switch_core.providers.box_model_logins import (
    BOX_MODEL_PROVIDERS,
    MODEL_LOGIN_CONFIG_KEY,
    is_model_login,
    model_provider_of,
)
from switch_core.providers.registry import (
    ProviderNotOffered,
    agent_provider,
    agent_providers,
    browser_sign_in_offered,
    kept_on_box,
    provider_ids,
    require_offered_provider,
)
from switch_core.quotas import (
    UNLIMITED,
    CreationQuotas,
    QuotaExceeded,
    require_controller_room,
    require_enrollment_code_room,
)
from switch_core.sealed_envelope import SealedLogin, key_id
from switch_core.skill_delivery import (
    SkillPiece,
    resolve_own_skills,
    skill_pieces,
    unavailable_skill,
)
from switch_core.skill_validation import (
    log_unrenderable_skill_once,
    render_skill_markdown_cached,
)
from switch_core.skills_service import room_skill_piece, room_skill_pieces_for
from switch_core.telemetry.attribution import Attribution, current_attribution
from switch_core.telemetry.catalogue import PROVIDER
from switch_core.telemetry.milestones import reach
from switch_core.telemetry.service import emit_safely_as
from switch_core.user_changes import MACHINE, MANAGED_AGENT, UserChangePublisher
from switch_core.visibility.awake_usage import (
    record_awake_minutes,
)
from switch_core.visibility.stop_reason_sources import (
    ReasonSignals,
    agent_stop_reason,
    load_reason_signals,
)
from switch_core.working_directory import check_directory, check_workspace_agent_name

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

_INSTALLS = TemplateInstallStore()
logger = logging.getLogger(__name__)

OPERATION_LEASE = timedelta(minutes=5)
# An operation still open this long after it was created is expired rather
# than offered again: nothing is left pending for ever.
OPERATION_TTL = timedelta(hours=1)
OPERATION_LIST_LIMIT = 200

V1_OPERATION_KINDS = frozenset(
    {"agent.restart", "provider.recheck", "controller.restart"}
)

# A login sent to a machine only to be checked, never kept as its login: the
# sealed copy rides in the operation until the machine answers, or until the
# operation expires, sooner than others, and is then cut from it.
CHECK_LOGIN_KIND = "provider.check_login"
CHECK_LOGIN_TTL = timedelta(minutes=15)
# Checks asked of one machine in a while: enough to fix a typo or two, too few
# to try a list of keys through it.
CHECK_LOGIN_LIMIT = 10
CHECK_LOGIN_WINDOW = timedelta(hours=1)
# Signing out a provider whose login a box keeps itself (`kept_on_box`).
SIGN_OUT_KIND = "provider.sign_out"

# What a Switch Cloud machine's controller is called, whatever enrolled it.
CLOUD_MACHINE_NAME = "Switch Cloud"

# How long a device just enrolled or taken over is left to the process that
# did it, before another enrolling on the same device may take it over: long
# enough for that process to start and report, so two enrolling at once do
# not take it from each other.
TAKE_OVER_GRACE = timedelta(minutes=1)


@dataclass(frozen=True)
class Enrolled:
    """A controller enrolled, with the credential only its process holds.
    `adopted`: an existing device of its owner's on the same machine and
    account was taken over, agents and all, rather than a new one added."""

    controller: AgentController
    credential: str
    adopted: bool


@dataclass(frozen=True)
class ManagementSettings:
    token_secret: str
    status_interval_seconds: int
    # The public origin of the agent bridge, which a controller enrolls
    # against (`GATEWAY_PUBLIC_URL`). None when the deployment has not said,
    # and then nothing can tell an owner what `--server` to enroll with.
    server_url: str | None
    # `THIRD_PARTY_AVATARS_ENABLED`. Off, a new agent with no chosen icon
    # stores none rather than the generated one, which carries its name.
    third_party_avatars: bool
    # The deployment's feature flags (`FEATURE_FLAGS_ENABLED`), for the
    # providers a new agent may name.
    feature_flags: Mapping[str, bool]
    # The controller release every controller is told to run; None when the
    # deployment names none, and then controllers are told nothing.
    controller_release: ControllerRelease | None
    # How long a box lets a message wait for room before it lets it go and its agent shows
    # `waiting_too_long`: `hosted_wait_limit_minutes`, sent in every status answer.
    wait_limit_seconds: int = 600
    # What one person may enroll and issue (`quotas.py`).
    quotas: CreationQuotas = UNLIMITED


@dataclass(frozen=True)
class _Placement:
    controller_id: str | None
    desired_state: str
    definition: dict[str, Any]


async def revoke_controller_rows(
    session: AsyncSession,
    tenant_id: str,
    controller_id: str,
    *,
    now: datetime,
    controllers: AgentControllerStore,
    api_keys: ApiKeyStore,
    operations: AgentControllerOperationStore,
    revoked_by: Literal["pause", "turn_off"] | None = None,
) -> None:
    """`ManagementService._revoke`'s rows, for a caller without the service
    (the hosted migration's command): mark revoked, delete the credential,
    audit the revoke, cancel open operations and drop sealed logins. Already
    revoked is fine. The caller commits; nothing is announced."""
    controller = await controllers.get(session, tenant_id, controller_id)
    if controller is None:
        return
    if controller.revoked_at is not None:
        if revoked_by is None and controller.revoked_by is not None:
            await controllers.clear_revoked_by(session, tenant_id, controller_id)
        return
    actor_user_id, acting_agent_id = request_actor()
    await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AuditAction.CONTROLLER_REVOKED,
        target_type="controller",
        target_id=controller_id,
        details={
            "name": controller.name,
            "kind": controller.kind,
            "owner_id": controller.owner_id,
            "acting_agent_id": acting_agent_id,
        },
    )
    key_id = controller.api_key_id
    await controllers.mark_revoked(
        session, tenant_id, controller_id, now, revoked_by=revoked_by
    )
    if key_id is not None:
        await api_keys.delete(session, key_id)
    await operations.cancel_open(
        session, tenant_id, controller_id=controller_id, agent_id=None
    )
    await controllers.delete_sealed_logins(session, tenant_id, controller_id, None)


class ManagementService:
    def __init__(
        self,
        *,
        settings: ManagementSettings,
        signals: ControllerSignals,
        user_changes: UserChangePublisher,
        controllers: AgentControllerStore,
        definitions: AgentDefinitionStore,
        operations: AgentControllerOperationStore,
        api_keys: ApiKeyStore,
        agents: AgentStore,
        rooms: RoomStore,
        processes: SwitchCoreProcessStore,
        presence: ControllerPresence,
        clock: Callable[[], datetime],
        telemetry: TelemetryService | None,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self.settings = settings
        self.telemetry = telemetry
        # For the milestones, which are claimed after the request's own
        # session has committed.
        self.session_factory = session_factory
        self.signals = signals
        self.notifier = signals.notifier
        self.user_changes = user_changes
        self.presence = presence
        self.controllers = controllers
        self.definitions = definitions
        self.operations = operations
        self.api_keys = api_keys
        self.agents = agents
        self.rooms = rooms
        self.processes = processes
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def _require_offered(self, provider: str) -> None:
        """Refuses a provider this deployment's feature flags leave off, for
        anything that would start using it; an agent already on it is not
        checked."""
        try:
            require_offered_provider(provider, self.settings.feature_flags)
        except ProviderNotOffered as exc:
            raise ManagementError(422, reason_codes.VALIDATION_ERROR, str(exc)) from exc

    def _model_logins_offered(self) -> bool:
        """Whether this deployment's flags offer box model logins."""
        flags = getattr(self.settings, "feature_flags", None) or {}
        return bool(flags.get(ADDITIONAL_AGENT_PROVIDERS, False))

    def _require_model_logins_offered(self) -> None:
        if not self._model_logins_offered():
            raise ManagementError(
                422,
                reason_codes.VALIDATION_ERROR,
                "Box model logins are not offered on this server: they need the "
                f"{ADDITIONAL_AGENT_PROVIDERS!r} feature flag.",
            )

    def _require_model_login_config_offered(
        self, definition: DefinitionV1, existing: dict[str, Any] | None
    ) -> None:
        """Refuses a definition that newly names the box model login its agent
        uses (`MODEL_LOGIN_CONFIG_KEY`) where this deployment's flags don't
        offer box model logins. One an agent already names is left as it is,
        so the flag turned off doesn't stop its other settings being changed."""
        config = definition.advanced_config or {}
        if MODEL_LOGIN_CONFIG_KEY not in config or self._model_logins_offered():
            return
        # A provider's own setting of that name is not a box model login.
        if any(
            field.key == MODEL_LOGIN_CONFIG_KEY
            for field in agent_provider(definition.provider).advanced_fields
        ):
            return
        if (
            existing is not None
            and existing.get("provider") == definition.provider
            and (existing.get("advanced_config") or {}).get(MODEL_LOGIN_CONFIG_KEY)
            == config[MODEL_LOGIN_CONFIG_KEY]
        ):
            return
        self._require_model_logins_offered()

    async def _require_model_login_box(
        self, session: AsyncSession, tenant_id: str, controller: AgentController
    ) -> None:
        """Refuses a box model login for a machine that isn't a Switch Cloud
        box: only a box's provider gateway fronts one for its providers."""
        if not await on_box(session, tenant_id, controller.id):
            raise ManagementError(
                422,
                reason_codes.VALIDATION_ERROR,
                "Only a Switch Cloud box takes a model login of its own. Give the "
                "model key to a provider on this device instead.",
            )

    @staticmethod
    def _require_model_logins_reported(controller: AgentController) -> None:
        """Refuses a box model login for a box whose controller hasn't said
        it takes one: an older one would ignore it."""
        if takes_model_logins(controller):
            return
        if controller.status is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This machine is still starting. Try again in a moment.",
            )
        raise ManagementError(
            409,
            reason_codes.VALIDATION_ERROR,
            "This box's controller is too old to take a model login. Update it, "
            "then try again.",
        )

    async def leases(self, session: AsyncSession) -> ProcessLeases:
        """Every switch-core process's lease, which a controller's state
        needs: read once per request, before the states it decides."""
        return await read_leases(session, self.processes)

    @staticmethod
    def state_of(controller: AgentController, leases: ProcessLeases) -> ControllerState:
        return controller_state(controller, leases)

    # ── Credentials and enrollment ────────────────────────────────────────────

    async def _new_hash_only_key(
        self, session: AsyncSession, *, owner_id: str, key_type: str, label: str
    ) -> tuple[ApiKey, str]:
        secret = (
            tokens.new_credential()
            if key_type == CONTROLLER_KEY_TYPE
            else tokens.new_enrollment_code()
        )
        key = ApiKey(
            user_id=owner_id,
            key_hash=tokens.hash_secret(secret),
            encrypted_key="",
            label=label,
            type=key_type,
        )
        await self.api_keys.create(session, key)
        return key, secret

    async def create_controller(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        description: ControllerDescription,
        public_key: PublicKey | None,
    ) -> Enrolled:
        """Create a controller and its credential, or take over the owner's
        device on the same machine, account and data folder (`_device_to_take_over`), and
        commit."""
        tenant_id = require_tenant_id()
        await self._refuse_archived(session, tenant_id)
        same_device = (
            None
            if description.device_id is None
            else device_hash(owner_id, description.device_id)
        )
        twin = await self._device_to_take_over(
            session, tenant_id, owner_id, description.kind, same_device
        )
        if twin is not None:
            credential = await self._take_over(
                session, tenant_id, twin, description, public_key
            )
            await session.commit()
            self.signals.credential_replaced(twin.id)
            self.user_changes.publish(tenant_id, owner_id, MACHINE, twin.id)
            return Enrolled(twin, credential, adopted=True)
        await self._require_controller_room(session, owner_id)
        key, credential = await self._new_hash_only_key(
            session,
            owner_id=owner_id,
            key_type=CONTROLLER_KEY_TYPE,
            label=f"controller {description.name}",
        )
        controller = await self.controllers.create(
            session,
            owner_id=owner_id,
            name=description.name,
            description=description.description,
            kind=description.kind,
            platform=description.platform.model_dump(),
            version=description.version,
            public_key=public_key.model_dump() if public_key is not None else None,
            api_key_id=key.id,
            device_hash=same_device,
        )
        await self._record_enrolled(session, controller, via="console")
        await session.commit()
        self.user_changes.publish(
            controller.tenant_id, owner_id, MACHINE, controller.id
        )
        logger.info(
            "Enrolled agent controller %s (%s) for user %s",
            controller.id,
            controller.kind,
            owner_id,
        )
        return Enrolled(controller, credential, adopted=False)

    async def _require_controller_room(
        self, session: AsyncSession, owner_id: str
    ) -> None:
        """Refuse a new controller past its owner's quota."""
        try:
            await require_controller_room(session, self.settings.quotas, owner_id)
        except QuotaExceeded as exc:
            raise ManagementError(403, reason_codes.FORBIDDEN, str(exc)) from exc

    async def _device_to_take_over(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        kind: str,
        same_device: str | None,
    ) -> AgentController | None:
        """The owner's device in the workspace on the machine, account and
        data folder `same_device` names, which a controller enrolling there
        takes over: not revoked, not running, and not enrolled or taken over
        in the last `TAKE_OVER_GRACE` without having reported since; the one
        seen last.

        A device running now has a process of its own on that data folder,
        which is left to it: the new one is a device of its own. The rows are
        locked until the caller commits.

        A box's controller is never taken over, whatever device id is sent: a
        box enrolls again only after its controller was revoked or lost, and
        the box's own path (`_move_placed`, under the box's revocation and
        removal rules) is the only one that moves its agents. A v1 machine's
        controller (kind `ec2` too) is taken over as before boxes: hosted
        agents v1 is frozen, not changed."""
        if same_device is None:
            return None
        twins = [
            twin
            for twin in await self.controllers.lock_same_device(
                session,
                tenant_id,
                owner_id=owner_id,
                kind=kind,
                device_hash=same_device,
            )
            if not (twin.kind == "ec2" and await on_box(session, tenant_id, twin.id))
        ]
        if not twins:
            return None
        leases = await self.leases(session)
        # The database's clock, as it stamped `updated_at`: the app's need not
        # agree with it.
        database_now = (await session.execute(select(func.now()))).scalar_one()
        settled_before = database_now - TAKE_OVER_GRACE
        idle = [
            twin
            for twin in twins
            if self.state_of(twin, leases) != "online"
            and not (twin.status is None and twin.updated_at > settled_before)
        ]
        return max(
            idle,
            key=lambda twin: (twin.last_seen_at or twin.created_at, twin.created_at),
            default=None,
        )

    async def _take_over(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller: AgentController,
        description: ControllerDescription,
        public_key: PublicKey | None,
    ) -> str:
        """Give a device (`_device_to_take_over`) to the controller enrolling
        on it: a new credential, the old one deleted, and the key its provider
        logins are sealed to, or none until it registers one. What was given or
        asked of the process that held it goes with that process: the logins
        sealed to its key, its open operations, and the service tokens issued to
        it, queued for revocation. The device keeps its id,
        name, description and agents. The caller commits.

        An access token the old process still holds names the old credential,
        and is refused from now (`ManagementAuthenticator.current`), so that
        process cannot act for the device again. Once the caller has
        committed, `ControllerSignals.credential_replaced` has every process
        end any stream the old holder still has there; each drops its cached
        answer for the controller too, as it does on the row's credential
        changing."""
        key, credential = await self._new_hash_only_key(
            session,
            owner_id=controller.owner_id,
            key_type=CONTROLLER_KEY_TYPE,
            label=f"controller {controller.name}",
        )
        old_key_id = controller.api_key_id
        await self.controllers.take_over(
            session,
            controller,
            api_key_id=key.id,
            platform=description.platform.model_dump(),
            version=description.version,
            public_key=public_key.model_dump() if public_key is not None else None,
        )
        if old_key_id is not None:
            await self.api_keys.delete(session, old_key_id)
        await self.operations.cancel_open(
            session, tenant_id, controller_id=controller.id, agent_id=None
        )
        await self.controllers.delete_sealed_logins(
            session, tenant_id, controller.id, None
        )
        # Its service tokens are the old process's too. Nothing else queues
        # them, as the device keeps its grants, owner and agents; the route
        # revokes them at the vendor once this commits.
        await ServiceConnectionStore().queue_revocation(
            session,
            ServiceTokenIssuance.principal == "controller",
            ServiceTokenIssuance.controller_id == controller.id,
            ServiceTokenIssuance.revoke_requested.is_(False),
        )
        logger.info(
            "Agent controller %s (%s) of user %s was taken over by a controller "
            "enrolling on the same device",
            controller.id,
            controller.kind,
            controller.owner_id,
        )
        return credential

    async def issue_enrollment_code(
        self, session: AsyncSession, *, owner_id: str
    ) -> tuple[str, datetime]:
        await self._refuse_archived(session, require_tenant_id())
        try:
            await require_enrollment_code_room(
                session, self.settings.quotas, owner_id, self.now()
            )
        except QuotaExceeded as exc:
            raise ManagementError(403, reason_codes.FORBIDDEN, str(exc)) from exc
        key, code = await self._new_hash_only_key(
            session,
            owner_id=owner_id,
            key_type=CONTROLLER_ENROLLMENT_KEY_TYPE,
            label="controller enrollment code",
        )
        expires_at = self.now() + tokens.ENROLLMENT_CODE_LIFETIME
        await self.controllers.create_enrollment_code(
            session,
            owner_id=owner_id,
            api_key_id=key.id,
            expires_at=expires_at,
            machine_workspace_id=None,
        )
        await session.commit()
        return code, expires_at

    async def machine_enrollment_code(
        self, session: AsyncSession, workspace: MachineWorkspace, now: datetime
    ) -> str:
        """A code for a Switch Cloud machine's controller in the bound workspace
        to enroll with: the owner's, valid long enough for the machine to boot,
        and binding what enrolls with it to the workspace's row on the machine.
        The caller commits."""
        key, code = await self._new_hash_only_key(
            session,
            owner_id=workspace.owner_id,
            key_type=CONTROLLER_ENROLLMENT_KEY_TYPE,
            label="cloud machine enrollment code",
        )
        await self.controllers.create_enrollment_code(
            session,
            owner_id=workspace.owner_id,
            api_key_id=key.id,
            expires_at=now + await _machine_code_lifetime(session, workspace),
            machine_workspace_id=workspace.id,
        )
        return code

    async def _machine_code_row(
        self, session: AsyncSession, code: str
    ) -> tuple[ApiKey, AgentControllerEnrollmentCode] | None:
        key = await self.api_keys.get_by_hash(session, tokens.hash_secret(code))
        if key is None or key.type != CONTROLLER_ENROLLMENT_KEY_TYPE:
            return None  # used (its key is deleted on enrollment) or never issued
        row = await session.scalar(
            select(AgentControllerEnrollmentCode).where(
                AgentControllerEnrollmentCode.api_key_id == key.id
            )
        )
        return None if row is None else (key, row)

    async def machine_enrollment_code_live(
        self, session: AsyncSession, code: str, now: datetime
    ) -> bool:
        found = await self._machine_code_row(session, code)
        if found is None:
            return False
        _key, row = found
        return row.used_at is None and row.expires_at > now

    async def revoke_machine_controller(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        """Revoke a cleaned-up cloud machine's old controller as its row is
        revived. Nothing is announced: the machine had no box. The caller
        commits."""
        await self._revoke(session, tenant_id, controller_id)

    async def retire_machine_enrollment_code(
        self, session: AsyncSession, code: str
    ) -> None:
        found = await self._machine_code_row(session, code)
        if found is None:
            return  # already spent: nothing holds it any more
        key, row = found
        if row.controller_id is not None:
            return  # never cut off what enrolled with it
        await self.api_keys.delete(session, key.id)

    async def enroll(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        code: str,
        description: ControllerDescription,
        public_key: PublicKey | None,
    ) -> Enrolled:
        """Spend an enrollment code on a new controller, or on taking over the
        owner's device on the same machine, account and data folder
        (`_device_to_take_over`); a Switch Cloud machine's controller never
        does, as its machine names its device. The session must be bound to
        the tenant the code resolved to."""
        invalid = ManagementError(
            401,
            reason_codes.ENROLLMENT_CODE_INVALID,
            "The enrollment code is invalid, already used, or expired.",
        )
        key = await self.api_keys.get_by_hash(session, tokens.hash_secret(code))
        if (
            key is None
            or key.type != CONTROLLER_ENROLLMENT_KEY_TYPE
            or key.expired(self.now())
        ):
            raise invalid
        if await owner_is_suspended(session, key.user_id):
            raise ManagementError(
                403,
                reason_codes.ACCOUNT_SUSPENDED,
                "The account this enrollment code belongs to is suspended.",
            )
        consumed = await self.controllers.consume_enrollment_code(
            session, tenant_id, key.id, self.now()
        )
        if consumed is None:
            raise invalid
        workspace = (
            None
            if consumed.machine_workspace_id is None
            else await session.get(
                MachineWorkspace, (tenant_id, consumed.machine_workspace_id)
            )
        )
        machine = (
            None
            if workspace is None
            else await CloudMachineStore().locked(session, workspace.machine_id)
        )
        if consumed.machine_workspace_id is not None and (
            workspace is None or machine is None or machine.state == "deleted"
        ):
            raise invalid
        if consumed.machine_workspace_id is not None:
            await _refuse_for_box(
                session,
                None if machine is None else machine.backend,
                consumed.owner_id,
                tenant_id,
            )
        same_device = (
            None
            if machine is not None or description.device_id is None
            else device_hash(consumed.owner_id, description.device_id)
        )
        twin = await self._device_to_take_over(
            session, tenant_id, consumed.owner_id, description.kind, same_device
        )
        if twin is not None:
            controller = twin
            credential = await self._take_over(
                session, tenant_id, twin, description, public_key
            )
        else:
            # A Switch Cloud machine's is bounded by the hosted capacity instead.
            if machine is None:
                await self._require_controller_room(session, consumed.owner_id)
            controller_key, credential = await self._new_hash_only_key(
                session,
                owner_id=consumed.owner_id,
                key_type=CONTROLLER_KEY_TYPE,
                label=f"controller {description.name}",
            )
            controller = await self.controllers.create(
                session,
                owner_id=consumed.owner_id,
                name=CLOUD_MACHINE_NAME if machine is not None else description.name,
                description=description.description,
                # A Switch Cloud machine's controller is the cloud's, whatever the
                # program that enrolled says it is.
                kind="ec2" if machine is not None else description.kind,
                platform=description.platform.model_dump(),
                version=description.version,
                public_key=public_key.model_dump() if public_key is not None else None,
                api_key_id=controller_key.id,
                device_hash=same_device,
            )
        await self.controllers.complete_enrollment(
            session, tenant_id, consumed.id, controller.id
        )
        await self._record_enrolled(session, controller, via="enrollment_code")
        await self.api_keys.delete(session, key.id)
        replaced: str | None = None
        moved: list[AgentDefinitionRow] = []
        revisions: dict[str, int] = {}
        if workspace is not None:
            replaced = workspace.controller_id
            workspace.controller_id = controller.id
            if machine is not None:
                note_enrolled(machine, datetime.now(UTC))
            # The code is spent: forget the encrypted copy kept for retried
            # prepares. A box's only: a v1 machine keeps it, as upstream.
            if machine is not None and machine.backend == "box":
                workspace.enrollment_code_encrypted = None
                workspace.enrollment_code_revision = None
            # A box enrolling while an operator moves the machine from v1 takes
            # none of the agents yet: they stay on the v1 controller until the
            # copy is verified (the migration's hold; never set otherwise).
            held = (
                replaced is not None and replaced == workspace.moving_from_controller_id
            )
            if replaced is not None and replaced != controller.id:
                await self._revoke(session, tenant_id, replaced)
                if not held:
                    moved = await self._move_placed(
                        session, tenant_id, replaced, controller.id
                    )
                revisions = await self._bump_and_collect(
                    session, tenant_id, {replaced, controller.id}
                )
        await session.commit()
        if twin is not None:
            self.signals.credential_replaced(twin.id)
        if replaced is not None and replaced != controller.id:
            self._announce_revoked(replaced)
            for row in moved:
                await self._bind(session, tenant_id, row)
            self._nudge(tenant_id, revisions)
            logger.info(
                "Cloud machine %s enrolled again; revoked its previous controller %s "
                "and moved its %d agent(s) to %s",
                workspace.machine_id if workspace is not None else None,
                replaced,
                len(moved),
                controller.id,
            )
        self.user_changes.publish(tenant_id, consumed.owner_id, MACHINE, controller.id)
        logger.info(
            "Enrolled agent controller %s (%s) by code for user %s",
            controller.id,
            controller.kind,
            consumed.owner_id,
        )
        return Enrolled(controller, credential, adopted=twin is not None)

    async def exchange_token(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        controller_id: str,
        credential: str,
    ) -> tuple[str, datetime]:
        invalid = ManagementError(
            401, reason_codes.INVALID_CREDENTIAL, "The credential is not valid."
        )
        key = await self.api_keys.get_by_hash(session, tokens.hash_secret(credential))
        if key is None or key.type != CONTROLLER_KEY_TYPE or key.expired(self.now()):
            raise invalid
        controller = await self.controllers.get_by_api_key(session, tenant_id, key.id)
        if controller is None or controller.id != controller_id:
            raise invalid
        if is_revoked(controller):
            raise ManagementError(
                401, reason_codes.CONTROLLER_REVOKED, "The controller has been revoked."
            )
        # Refused, not revoked: the same credential is exchanged again once
        # the suspension is lifted.
        if await owner_is_suspended(session, controller.owner_id):
            raise ManagementError(
                403,
                reason_codes.ACCOUNT_SUSPENDED,
                "The account this controller belongs to is suspended.",
            )
        if controller.kind == "ec2":
            await _refuse_for_box(
                session,
                await _controller_backend(session, tenant_id, controller.id),
                controller.owner_id,
                tenant_id,
            )
        return tokens.mint_access_token(
            secret=self.settings.token_secret,
            controller_id=controller.id,
            tenant_id=tenant_id,
            owner_id=controller.owner_id,
            key_id=key.id,
            now=self.now(),
        )

    async def rotate_credential(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> str:
        controller = await self._principal_controller(session, principal)
        if controller.kind == "ec2":
            await _refuse_for_box(
                session,
                await _controller_backend(session, principal.tenant_id, controller.id),
                controller.owner_id,
                principal.tenant_id,
            )
        key, credential = await self._new_hash_only_key(
            session,
            owner_id=controller.owner_id,
            key_type=CONTROLLER_KEY_TYPE,
            label=f"controller {controller.name}",
        )
        old_key_id = controller.api_key_id
        await self.controllers.set_credential(
            session, principal.tenant_id, controller.id, key.id
        )
        if old_key_id is not None:
            await self.api_keys.delete(session, old_key_id)
        await session.commit()
        return credential

    # ── The controller's own view ─────────────────────────────────────────────

    async def _principal_controller(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> AgentController:
        controller = await self.controllers.get(
            session, principal.tenant_id, principal.controller_id
        )
        if controller is None:
            raise not_found("Controller")
        return controller

    async def assignment_takes_compact_at_tokens(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> bool:
        """Whether this controller's assignment carries `compactAtTokens`: part
        of its shape, so its ETag (`controller_routes._etag`) changes when the
        controller upgrades past the setting's first version."""
        controller = await self._principal_controller(session, principal)
        return takes_compact_at_tokens(controller)

    async def assignment(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> dict[str, Any]:
        controller = await self._principal_controller(session, principal)
        rows = await self.definitions.list_for_controller(
            session, principal.tenant_id, controller.id
        )
        pieces = supports_skill_pieces(controller)
        compact_at_tokens = takes_compact_at_tokens(controller)
        archived = await is_archived(session, principal.tenant_id)
        attached = await self._attached_wire_skills(
            session, controller, [agent.id for _, agent in rows]
        )
        room_pieces = await self._room_skill_pieces(
            session, controller, [agent.id for _, agent in rows]
        )
        room_settings = await self.rooms.agent_settings_by_room(
            session, [agent.id for _row, agent in rows]
        )
        return {
            "revision": controller.assignment_revision,
            "agents": [
                assignment_entry(
                    row,
                    agent,
                    workspace_archived=archived,
                    room_settings=room_settings.get(agent.id, {}),
                    attached_skills=attached.get(agent.id, []),
                    skill_pieces=pieces,
                    room_skill_pieces=room_pieces.get(agent.id),
                    compact_at_tokens=compact_at_tokens,
                )
                for row, agent in rows
            ],
        }

    async def _attached_wire_skills(
        self,
        session: AsyncSession,
        controller: AgentController,
        agent_ids: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Each agent's attached Library skills as the assignment sends them
        (`{name, content, files?}`, rendered), for a controller that takes
        them with the `skills` flag on; empty otherwise. A skill that can't be
        read or rendered is logged and keeps its place as `unavailable_skill`,
        so it can't stall the others, still counts under the skill limit as
        the Skills list counts it, and the index can still name it."""
        if not (
            supports_isolated_skills(controller)
            and skills_enabled(getattr(self.settings, "feature_flags", None) or {})
        ):
            return {}
        store = SkillStore()
        order: dict[str, list[str]] = {}
        bundles = await store.list_bundles_for_agents(
            session,
            agent_ids,
            sharing_on=await store.sharing_on(session),
            order=order,
        )
        wire_by_agent: dict[str, list[dict[str, Any]]] = {}
        for agent_id, slugs in order.items():
            readable: dict[str, dict[str, Any]] = {}
            for bundle in bundles.get(agent_id, []):
                try:
                    rendered = render_skill_markdown_cached(
                        bundle.skill.slug, bundle.skill.description, bundle.content
                    )
                except Exception as exc:
                    log_unrenderable_skill_once(
                        "assignment",
                        bundle.skill.id,
                        bundle.skill.slug,
                        bundle.skill.updated_at,
                        exc,
                    )
                    continue
                entry: dict[str, Any] = {
                    "name": bundle.skill.slug,
                    "content": rendered,
                }
                if bundle.files:
                    entry["files"] = dict(bundle.files)
                readable[bundle.skill.slug] = entry
            wire_by_agent[agent_id] = [
                readable.get(slug) or unavailable_skill(slug) for slug in slugs
            ]
        return wire_by_agent

    async def skill_piece(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        agent_id: str,
        digest: str,
    ) -> SkillPiece | None:
        """The piece named ``digest`` that ``agent_id`` is delivered now, for
        the controller it is placed on, or None.

        Only an agent placed on the calling controller, in its tenant, and only
        a digest in that agent's current set, rebuilt as the assignment builds
        it: so a controller fetches nothing its assignment doesn't name."""
        controller = await self._principal_controller(session, principal)
        rows = await self.definitions.list_for_controller(
            session, principal.tenant_id, controller.id
        )
        row = next((row for row, agent in rows if agent.id == agent_id), None)
        if row is None:
            return None
        # A room skill this process noted the digest of reads just that skill.
        if self._takes_room_skills(controller):
            found = await room_skill_piece(session, agent_id, digest)
            if found is not None:
                return found
        attached = await self._attached_wire_skills(session, controller, [agent_id])
        delivered = resolve_own_skills(
            list(row.definition.get("skills") or []), attached.get(agent_id, [])
        ).delivered
        own = next(
            (piece for piece in skill_pieces(delivered) if piece.digest == digest),
            None,
        )
        if own is not None:
            return own
        # And the room skills its index names, for a device that takes them.
        rooms = (await self._room_skill_pieces(session, controller, [agent_id])).get(
            agent_id, {}
        )
        return next(
            (
                piece
                for pieces in rooms.values()
                for piece in pieces
                if piece.digest == digest
            ),
            None,
        )

    async def _room_skill_pieces(
        self,
        session: AsyncSession,
        controller: AgentController,
        agent_ids: list[str],
    ) -> dict[str, dict[str, list[SkillPiece]]]:
        """Each agent's room skills as pieces by room id, for a controller
        that puts them on disk (`skills.rooms`) with the `skills` flag on;
        empty otherwise, so an older device keeps getting them only by name."""
        if not self._takes_room_skills(controller):
            return {}
        return await room_skill_pieces_for(session, agent_ids)

    def _takes_room_skills(self, controller: AgentController) -> bool:
        return supports_room_skills(controller) and skills_enabled(
            getattr(self.settings, "feature_flags", None) or {}
        )

    async def assignment_revision(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> int:
        return (
            await self._principal_controller(session, principal)
        ).assignment_revision

    async def controls_agent(
        self, session: AsyncSession, principal: ControllerPrincipal, agent_id: str
    ) -> bool:
        """Whether `agent_id` is bound to the calling controller: the only
        agents a controller may act for."""
        return any(
            agent.id == agent_id
            for _row, agent in await self.definitions.list_for_controller(
                session, principal.tenant_id, principal.controller_id
            )
        )

    async def record_status(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        report: StatusReport,
    ) -> dict[str, Any]:
        """Store a status report unless a newer one is stored, and tell the
        controller its assignment revision either way.

        The owner's Console is told only when what the report says changed,
        not on every report: free disk and memory, and the times a report and
        its provider checks were taken, move on every one of them.

        A report that changes nothing a person would see, from a controller
        whose socket is attached, is not stored at all while the stored one is
        recent (`_report_changes_nothing`): the socket says the controller is
        alive, and a controller from before `attached_report_within_s` still
        reports every status interval.
        """
        status = report.model_dump(mode="json", exclude_unset=True)
        seen_at = self.now()
        bound_clients: dict[str, str] = {}
        previous_seen_at: datetime | None = None
        # Without a box cluster, the report is stored as before boxes: no read of
        # the bound agents, no lock on the previous report, every field as sent.
        if box_cluster_on():
            # A session state is kept only for agents bound to this controller,
            # so a box can't set "Resting" or "Running" on anyone else's agent.
            # (Each agent's view reads only its own controller's report anyway.)
            bound_clients = {
                agent.id: agent.client_id
                for _row, agent in await self.definitions.list_for_controller(
                    session, principal.tenant_id, principal.controller_id
                )
            }
            for entry in status.get("agents", []):
                if entry.get("agent_id") not in bound_clients and "session" in entry:
                    entry.pop("session")
                    # Not an error a box can cause by accident: worth a look.
                    logger.warning(
                        "Controller %s reported a session state for agent %s, "
                        "which is not bound to it; the state was dropped",
                        principal.controller_id,
                        entry.get("agent_id"),
                    )
        controller = await self._principal_controller(session, principal)
        new_status = status
        # Kept as the device hash only, never in the status the device's
        # owner and the workspace's admins are shown.
        new_status["machine"].pop("device_id", None)
        reported = report.machine.device_id
        if reported is not None and not is_device_id(reported):
            logger.warning(
                "Controller %s reported a device id that is not one; keeping the "
                "device it had",
                principal.controller_id,
            )
            reported = None
        new_device_hash = (
            None
            if reported is None or controller.kind == "ec2"
            else device_hash(controller.owner_id, reported)
        )
        platform = report.machine.platform.model_dump(mode="json")
        if self._report_changes_nothing(
            controller,
            seq=report.seq,
            status=new_status,
            version=report.controller.version,
            features=report.controller.features,
            platform=platform,
            device_hash=new_device_hash,
            seen_at=seen_at,
        ):
            return self._status_answer(controller, on_a_box=False)
        if box_cluster_on():
            (
                previous_seen_at,
                previous_status,
            ) = await self.controllers.lock_previous_report(
                session, principal.tenant_id, principal.controller_id
            )
        else:
            previous_status = controller.status
        before = _status_signature(previous_status)
        logins_before = _provider_logins(previous_status)
        shape_before = _assignment_shape(controller)
        stored = await self.controllers.record_status(
            session,
            principal.tenant_id,
            principal.controller_id,
            seq=report.seq,
            status=new_status,
            version=report.controller.version,
            features=report.controller.features,
            platform=platform,
            device_hash=new_device_hash,
            seen_at=seen_at,
        )
        if not stored:
            logger.info(
                "Ignored status seq %s from controller %s: not newer than the stored one",
                report.seq,
                principal.controller_id,
            )
        # Read again: the store wrote the row without touching the copy loaded
        # above, and the release the controller is told depends on the status
        # it just reported.
        await session.refresh(controller)
        if stored and _assignment_shape(controller) != shape_before:
            # The assignment it is sent takes another shape now (skills as
            # pieces, room skills on disk), but its revision is unchanged, and
            # the controller pulls only for a newer one: a device updated to
            # take room skills would keep its old assignment until something
            # else changed. Moved on here, the answer below tells it to pull.
            await self.controllers.bump_assignment_revision(
                session, principal.tenant_id, principal.controller_id
            )
            await session.refresh(controller)
        owner_id = controller.owner_id
        if stored and controller.kind == "ec2":
            await record_controller_status(
                session,
                controller.id,
                report.machine.model_dump(mode="json"),
                new_status.get("agents", []),
                new_status.get("providers", []),
                report.controller.started_at,
            )
        on_a_box = controller.kind == "ec2" and await on_box(
            session, principal.tenant_id, controller.id
        )
        if stored and on_a_box:
            # Hosted agents' awake time, for usage and awake-time budgets.
            await record_awake_minutes(
                session,
                tenant_id=principal.tenant_id,
                previous_seen_at=previous_seen_at,
                seen_at=seen_at,
                agents=status.get("agents", []),
                bound=bound_clients,
            )
        await session.commit()
        if stored and _status_signature(new_status) != before:
            self.user_changes.publish(
                principal.tenant_id, owner_id, MACHINE, principal.controller_id
            )
        if stored:
            logins_after = _provider_logins(new_status) or {}
            if logins_before is not None:
                self._report_login_changes(logins_before, logins_after, controller)
            self._reach_provider_connected(
                logins_before or {}, logins_after, controller
            )
        return self._status_answer(controller, on_a_box=on_a_box)

    def _status_answer(
        self, controller: AgentController, *, on_a_box: bool
    ) -> dict[str, Any]:
        return {
            "assignment_revision": controller.assignment_revision,
            "report_within_s": self.settings.status_interval_seconds,
            # The "waiting too long" limit, for a box only; absent for any
            # other controller.
            **(
                {"wait_limit_seconds": self.settings.wait_limit_seconds}
                if on_a_box
                else {}
            ),
            "controller_release": controller_release_view(
                controller, self.settings.controller_release
            ),
            # The flags a controller acts on itself, each on or off.
            "feature_flags": self._controller_flags(),
            # The providers this deployment's flags offer. A box offers a
            # flagged provider only once this names it (`providersFor` in the
            # controller), so with the flag off it neither checks, reports
            # nor runs one; a server without this field gets only the
            # providers every deployment offers.
            "offered_providers": self._offered_ids(),
        }

    def _controller_flags(self) -> dict[str, bool]:
        """The flags a controller acts on itself (`CONTROLLER_FEATURE_FLAGS`),
        each on or off, a flag the deployment does not name counting as off."""
        flags = getattr(self.settings, "feature_flags", None) or {}
        return {key: flags.get(key, False) for key in sorted(CONTROLLER_FEATURE_FLAGS)}

    def _offered_ids(self) -> list[str]:
        """The ids of the providers this deployment's feature flags offer
        (`offered_providers`), a flag it does not name counting as off."""
        # Settings built without flags (a test's stand-in, say) offer only
        # the providers every deployment offers.
        flags = getattr(self.settings, "feature_flags", None) or {}
        return [
            p.id
            for p in agent_providers()
            if p.flag is None or flags.get(p.flag, False)
        ]

    def _report_login_changes(
        self,
        before: dict[str, str],
        after: dict[str, str],
        controller: AgentController,
    ) -> None:
        """`provider_login_changed` for each provider whose login the device
        reported in a different state than last time, as the device owner's.
        A provider it did not report before is not a change: it was just
        installed, or the device is new."""
        if self.telemetry is None or not self.telemetry.enabled:
            return
        placement = (
            controller.kind
            if controller.kind in ("console", "daemon", "ec2")
            else "unknown"
        )
        for provider, auth in sorted(after.items()):
            if provider not in before or before[provider] == auth:
                continue
            if provider not in PROVIDER.values:
                continue
            emit_safely_as(
                self.telemetry,
                "provider_login_changed",
                # The device's owner's, reported by the device: not them.
                Attribution(
                    source=current_attribution().source,
                    person=controller.owner_id,
                    on_behalf=True,
                ),
                {"provider": provider, "auth": auth, "placement": placement},
            )

    def _reach_provider_connected(
        self,
        before: dict[str, str],
        after: dict[str, str],
        controller: AgentController,
    ) -> None:
        """The device owner's `provider_connected` milestone, the first time
        one of their devices reports a provider it can sign in to, whether it
        was given a login through Switch or signed in on the device itself."""
        if self.telemetry is None or not self.telemetry.enabled:
            return
        if any(
            auth == "ok" and before.get(provider) != "ok"
            for provider, auth in after.items()
        ):
            reach(
                self.telemetry,
                self.session_factory,
                person=controller.owner_id,
                milestone="provider_connected",
                route="none",
                source=current_attribution().source,
            )

    def _report_changes_nothing(
        self,
        controller: AgentController,
        *,
        seq: int,
        status: dict[str, Any],
        version: str,
        features: list[str] | None,
        platform: dict[str, Any],
        device_hash: str | None,
        seen_at: datetime,
    ) -> bool:
        """Whether storing this report can be skipped: it says what the stored
        one says, bar the fields that move on every report, and the stored one
        is recent enough to keep the controller current.

        Only while the controller's socket is attached, since the socket is
        what says it is alive, and only once a report received a full status
        interval after the socket attached is stored: Console reads a
        machine's provider list as complete from such a report. Never for a
        Switch Cloud machine, whose awake time is counted per stored report.
        """
        if controller.kind == "ec2":
            return False
        if (
            controller.status is None
            or controller.status_seq is None
            or controller.last_seen_at is None
            or controller.connected_at is None
            or controller.disconnected_at is not None
        ):
            return False
        if seq <= controller.status_seq:
            return False
        interval = timedelta(seconds=self.settings.status_interval_seconds)
        if controller.last_seen_at < controller.connected_at + interval:
            return False
        attached = timedelta(
            seconds=attached_report_within_s(
                controller, self.settings.status_interval_seconds
            )
        )
        if seen_at - controller.last_seen_at >= attached / 2:
            return False
        return (
            version == controller.version
            and features == controller.features
            and platform == controller.platform
            and (device_hash is None or device_hash == controller.device_hash)
            and _status_signature(status) == _status_signature(controller.status)
        )

    async def record_opened(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        *,
        connection_id: str,
        generation: int,
        resume_cursors: dict[str, int | None],
    ) -> None:
        """Record the connection the controller is opening and tell every
        other process: its socket may attach through any of them, and a
        connection another process holds for this controller has been taken
        over.

        Committed before the connection is held here, so a read of the row
        that lands in between finds the new connection named there, or finds
        the earlier one while this process still holds only that one.

        Without a box cluster, a box's controller can't reconnect."""
        _refuse_box_without_cluster(
            await _controller_backend(
                session, principal.tenant_id, principal.controller_id
            )
        )
        await self.controllers.record_opened(
            session,
            principal.tenant_id,
            principal.controller_id,
            connection_id=connection_id,
            generation=generation,
            process_id=self.signals.process_id,
            resume_cursors=resume_cursors,
        )
        await session.commit()
        self.signals.connection_changed(principal.tenant_id, principal.controller_id)

    async def hold_connection(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        connection_id: str,
        generation: int,
    ) -> ControllerConnection:
        """The connection a socket attaching names, held here, or the refusal.

        Decided on the controller's row rather than on this process's memory,
        which may be a moment behind what another process has done: only a
        connection older than the one the row names is refused as taken
        over. The row names the connection the controller opened last and the
        process holding it:

        - this connection, held by this process: the copy here is the one
          that counts, and none here means it ended here (its heartbeat
          lapsed, say), which is final, as it always was;
        - another connection: the controller has opened a newer one, so a
          copy of this one still here is closed `taken_over`, and the attach
          refused as this process answers for it;
        - this connection, held by another process: it is taken up here,
          replacing any copy this process kept from holding it before.
        """
        presence = self.presence
        controller_id = principal.controller_id
        controller = await self.controllers.get(
            session, principal.tenant_id, controller_id
        )
        if controller is None:
            raise UnknownControllerConnectionError(connection_id)
        if is_revoked(controller):
            raise ControllerRevokedError(controller_id)
        if controller.open_connection_id != connection_id:
            local = presence.current_connection(controller_id)
            if local is not None and local.id == connection_id:
                presence.supersede(controller_id)
            return presence.require(controller_id, connection_id, generation)
        if controller.open_process_id == self.signals.process_id:
            return presence.require(controller_id, connection_id, generation)
        return await self._take_up(
            session, principal, controller, connection_id, generation
        )

    async def _take_up(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        controller: AgentController,
        connection_id: str,
        generation: int,
    ) -> ControllerConnection:
        """Hold here the connection the controller opened last, which another
        process holds or held, unless something has ended it. Recorded before
        it is held, as an open is.

        Its stream resumes each agent from the cursors recorded with it, which
        are the open's until a socket on it goes and its holder writes them.
        A socket attached to it whose going was never written (its holder
        died, or has not written it yet) may have sent past them, and the
        beats confirming how far went with that holder: resuming there would
        skip what it sent after, so the controller is told to open again,
        with its own cursors.

        A holder that has not written the going yet may be about to: the
        refusal for that is `ConnectionNotLetGoError`, which the attach waits
        out for a moment before passing it on. A holder whose lease has
        lapsed or stopped never will, since a process records its sockets
        going before it marks its lease stopped, so the controller is told
        to open again at once."""
        if controller.open_generation != generation or (
            controller.connection_id == connection_id
            and controller.disconnect_reason in _ENDING_REASONS
        ):
            raise UnknownControllerConnectionError(connection_id)
        if (
            controller.connection_id == connection_id
            and controller.disconnected_at is None
        ):
            leases = await self.leases(session)
            if not leases.holds(controller.connection_process_id):
                raise UnknownControllerConnectionError(connection_id)
            raise ConnectionNotLetGoError(connection_id)
        resume_cursors = _resume_cursors(controller.open_cursors)
        if not await self.controllers.record_taken_up(
            session,
            principal.tenant_id,
            principal.controller_id,
            connection_id=connection_id,
            process_id=self.signals.process_id,
        ):
            # The controller opened another connection since the row was read.
            raise ControllerTakenOverError(connection_id)
        await session.commit()
        conn = self.presence.adopt(
            controller_id=principal.controller_id,
            tenant_id=principal.tenant_id,
            connection_id=connection_id,
            generation=generation,
            resume_cursors=resume_cursors,
        )
        self.signals.connection_changed(principal.tenant_id, principal.controller_id)
        return conn

    async def connection_state(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> dict[str, Any]:
        controller = await self._principal_controller(session, principal)
        return {
            "controller_id": principal.controller_id,
            "assignment_revision": controller.assignment_revision,
            "report_within_s": self.settings.status_interval_seconds,
            "attached_report_within_s": attached_report_within_s(
                controller, self.settings.status_interval_seconds
            ),
        }

    # ── Operations, controller side ───────────────────────────────────────────

    async def _expire_overdue(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        await self.operations.expire_overdue(
            session,
            tenant_id,
            controller_id,
            self.now() - CHECK_LOGIN_TTL,
            kind=CHECK_LOGIN_KIND,
        )
        await self._scrub_checks(session, tenant_id, controller_id)
        expired = await self.operations.expire_overdue(
            session, tenant_id, controller_id, self.now() - OPERATION_TTL
        )
        if expired:
            logger.warning(
                "Expired %d operation(s) on controller %s left open past %s: %s",
                len(expired),
                controller_id,
                OPERATION_TTL,
                ", ".join(expired),
            )

    async def offered_operations(
        self, session: AsyncSession, principal: ControllerPrincipal
    ) -> list[dict[str, Any]]:
        await self._expire_overdue(
            session, principal.tenant_id, principal.controller_id
        )
        offered = await self.operations.list_offered(
            session, principal.tenant_id, principal.controller_id, self.now()
        )
        await session.commit()
        return [operation_wire(operation) for operation in offered]

    async def _controller_operation(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        operation_id: str,
    ) -> AgentControllerOperation:
        operation = await self.operations.get(
            session, principal.tenant_id, operation_id
        )
        if operation is None or operation.controller_id != principal.controller_id:
            raise not_found("Operation")
        return operation

    def _no_longer_yours(self, operation: AgentControllerOperation) -> ManagementError:
        if operation.state == "cancelled":
            return ManagementError(
                410, reason_codes.CANCELLED, "The operation was cancelled."
            )
        if operation.state == "expired":
            return ManagementError(
                410, reason_codes.LEASE_EXPIRED, "The operation has expired."
            )
        if operation.state == "pending":
            return ManagementError(
                409,
                reason_codes.LEASE_EXPIRED,
                "The operation is not claimed; claim it first.",
            )
        return ManagementError(
            409, reason_codes.ALREADY_CLAIMED, "The operation already has a result."
        )

    async def claim_operation(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        operation_id: str,
    ) -> dict[str, Any]:
        """Claim under a five-minute lease. Claiming again while the lease is
        live returns the same claim: the operation is this controller's alone,
        so a repeat is a retry, not a contest."""
        await self._controller_operation(session, principal, operation_id)
        await self._expire_overdue(
            session, principal.tenant_id, principal.controller_id
        )
        now = self.now()
        claimed = await self.operations.claim(
            session,
            principal.tenant_id,
            operation_id,
            now=now,
            lease_expires_at=now + OPERATION_LEASE,
        )
        if claimed is None:
            current = await self._controller_operation(session, principal, operation_id)
            await session.commit()
            if current.state == "claimed":
                return operation_wire(current)
            raise self._no_longer_yours(current)
        await session.commit()
        return operation_wire(claimed)

    async def renew_operation(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        operation_id: str,
        progress: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Renew the lease and record `progress` when sent. Answers what the
        owner sent the operation since (`{"code": ...}`), handed over once, or
        None."""
        await self._controller_operation(session, principal, operation_id)
        now = self.now()
        renewed = await self.operations.renew_lease(
            session,
            principal.tenant_id,
            operation_id,
            now + OPERATION_LEASE,
            progress,
        )
        if renewed is None:
            current = await self._controller_operation(session, principal, operation_id)
            raise self._no_longer_yours(current)
        given = await self.operations.take_input(
            session, principal.tenant_id, operation_id, now
        )
        await session.commit()
        return given

    async def complete_operation(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        operation_id: str,
        result: dict[str, Any],
    ) -> None:
        """Record the result. A repeat after the first result is accepted and
        changes nothing: the first result stands."""
        operation = await self._controller_operation(session, principal, operation_id)
        state = "succeeded" if result["outcome"] == "succeeded" else "failed"
        completed = await self.operations.complete(
            session,
            principal.tenant_id,
            operation_id,
            state=state,
            result=result,
            # A login sent only to be checked goes once it is answered.
            params=_without_sealed(operation.params)
            if operation.kind == CHECK_LOGIN_KIND
            else None,
        )
        if completed is None:
            current = await self._controller_operation(session, principal, operation_id)
            if current.state in ("succeeded", "failed"):
                return
            raise self._no_longer_yours(current)
        await session.commit()

    # ── Controllers, owner side ───────────────────────────────────────────────

    async def owned_controller(
        self, session: AsyncSession, tenant_id: str, owner_id: str, controller_id: str
    ) -> AgentController:
        """The caller's controller, or 404 — also for someone else's, so a
        controller's existence is not disclosed to anyone but its owner."""
        controller = await self.controllers.get(session, tenant_id, controller_id)
        if controller is None or controller.owner_id != owner_id:
            raise not_found("Controller")
        return controller

    async def list_controllers(
        self, session: AsyncSession, tenant_id: str, owner_id: str
    ) -> list[dict[str, Any]]:
        controllers = await self.controllers.list_for_owner(
            session, tenant_id, owner_id
        )
        leases = await self.leases(session)
        return [
            controller_view(
                controller,
                self.state_of(controller, leases),
                leases,
                self.settings.controller_release,
            )
            for controller in controllers
        ]

    async def update_controller(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        changes: dict[str, str | None],
    ) -> dict[str, Any]:
        """Rename the caller's controller or change its description.

        A revoked one may still be renamed: its agents stay shown against it
        until they are moved. A new name reaches Core's bindings too, since
        that is the name the room is told when the machine is offline. A cloud
        device is Switch's to name (`refuse_cloud`).
        """
        controller = await self.owned_controller(
            session, tenant_id, owner_id, controller_id
        )
        refuse_cloud(controller, "renamed")
        return await self._update_details(session, tenant_id, controller_id, changes)

    async def update_own_controller(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        """The controller renames itself or changes its description, with the
        same limits and effects as its owner's change, and registers the key its
        provider logins are sealed to.

        A key is registered once: replacing it would let whoever holds the
        controller's credential have the next login sealed to a key of their
        choosing, so a different one is refused and the machine is enrolled
        again instead. The same key again is not a change."""
        controller = await self._principal_controller(session, principal)
        details = dict(changes)
        key = details.pop("public_key", None)
        if isinstance(key, PublicKey):
            wanted = key.model_dump()
            if controller.public_key is None:
                await self.controllers.set_public_key(
                    session, principal.tenant_id, controller.id, wanted
                )
                logger.info("Agent controller %s registered its key", controller.id)
            elif controller.public_key != wanted:
                raise ManagementError(
                    409,
                    reason_codes.VALIDATION_ERROR,
                    "This controller already has a different public key. Enroll "
                    "the device again to give it a new one.",
                )
        if not details:
            leases = await self.leases(session)
            view = controller_view(
                controller,
                self.state_of(controller, leases),
                leases,
                self.settings.controller_release,
            )
            await session.commit()
            return view
        return await self._update_details(
            session, principal.tenant_id, principal.controller_id, details
        )

    async def _update_details(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        changes: dict[str, str | None],
    ) -> dict[str, Any]:
        controller = await self.controllers.update_details(
            session, tenant_id, controller_id, changes
        )
        leases = await self.leases(session)
        view = controller_view(
            controller,
            self.state_of(controller, leases),
            leases,
            self.settings.controller_release,
        )
        owner_id = controller.owner_id
        await session.commit()
        self.user_changes.publish(tenant_id, owner_id, MACHINE, controller_id)
        if "name" in changes:
            self.presence.rename_controller(controller_id, controller.name)
            self.signals.renamed(tenant_id, controller_id)
        logger.info(
            "Updated agent controller %s (%s)",
            controller_id,
            ", ".join(sorted(changes)),
        )
        return view

    async def revoke_controller(
        self, session: AsyncSession, tenant_id: str, owner_id: str, controller_id: str
    ) -> None:
        """Revoke the owner's controller, as `remove_controller` does, a cloud
        device's too: its machine enrolls a new controller in its place, which
        the agents move onto. For taking everything of a person's away, when
        their account goes."""
        controller = await self.owned_controller(
            session, tenant_id, owner_id, controller_id
        )
        await self._remove(session, tenant_id, controller)

    async def remove_controller(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        owner_id: str | None,
    ) -> None:
        """Remove a device: revoke it, and take its agents off it.

        With `owner_id`, only that person's device, 404 for anyone else's;
        without, anyone's, for a caller that has made sure it may (an admin of
        the workspace, or of its organization). A cloud device is not removed
        here (`refuse_cloud`).
        """
        controller = (
            await self.controllers.get(session, tenant_id, controller_id)
            if owner_id is None
            else await self.owned_controller(
                session, tenant_id, owner_id, controller_id
            )
        )
        if controller is None:
            raise not_found("Controller")
        refuse_cloud(controller, "removed")
        await self._remove(session, tenant_id, controller)

    async def _remove(
        self, session: AsyncSession, tenant_id: str, controller: AgentController
    ) -> None:
        """Revoke: delete the credential, cancel open operations, and nudge.

        Its agents stop, and are taken off it: placed nowhere until their owner
        places them again. A cloud device's machine enrolls again instead, and
        the agents move onto the controller it enrolls (`enroll`).
        """
        # Two removals take turns, so only the first revokes and takes the
        # agents off.
        locked = await self.controllers.locked(session, tenant_id, controller.id)
        if locked is None:
            return
        if locked.revoked_at is not None:
            if locked.revoked_by is None:
                # Already revoked for good: nothing to do.
                return
            # Revoked by a pause or turn-off: the owner's removal now wins, so
            # no resume may wake its box again.
            await self._revoke(session, tenant_id, locked.id)
            await session.commit()
            return
        controller = locked
        controller_id, owner_id = controller.id, controller.owner_id
        await self._revoke(session, tenant_id, controller_id)
        detached: list[AgentDefinitionRow] = []
        machine = None
        if controller.kind == "ec2":
            machine = await enroll_revoked_again(session, controller_id, self.now())
        else:
            detached = await self._detach_placed(session, tenant_id, controller)
        await session.commit()
        self.user_changes.publish(tenant_id, owner_id, MACHINE, controller_id)
        for row in detached:
            self.user_changes.publish(
                tenant_id, row.owner_id, MANAGED_AGENT, row.agent_id
            )
        logger.info(
            "Revoked agent controller %s, taking %d agent(s) off it",
            controller_id,
            len(detached),
        )
        if machine is not None:
            logger.info(
                "Cloud machine %s enrolls a new controller for workspace %s at revision %s",
                machine.id,
                tenant_id,
                machine.revision,
            )
        self._announce_revoked(controller_id)
        for row in detached:
            await self._bind(session, tenant_id, row)

    async def _detach_placed(
        self, session: AsyncSession, tenant_id: str, controller: AgentController
    ) -> list[AgentDefinitionRow]:
        """Take every agent off `controller`, as they were otherwise. A
        workspace it made for one means nothing on the next device, so the
        definition stops naming it. The caller commits, then unbinds them."""
        detached = []
        for row, _agent in await self.definitions.list_for_controller(
            session, tenant_id, controller.id
        ):
            definition = dict(row.definition)
            directory = definition.get("directory")
            if isinstance(directory, str) and _inside_workspaces(controller, directory):
                definition["directory"] = None
            detached.append(
                await self.definitions.update(
                    session,
                    tenant_id,
                    row.agent_id,
                    controller_id=None,
                    desired_state=row.desired_state,
                    definition=definition,
                    expected_revision=None,
                )
            )
        return detached

    async def _record_auto_approve(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        agent_id: str,
        agent_name: str,
        change: str,
    ) -> None:
        actor_user_id, acting_agent_id = request_actor()
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=owner_id,
            action=AuditAction.AGENT_AUTO_APPROVE_ENABLED,
            target_type="agent",
            target_id=agent_id,
            details={
                "agent_name": agent_name,
                "change": change,
                **escalation_details(
                    owner_id=owner_id,
                    actor_user_id=actor_user_id,
                    acting_agent_id=acting_agent_id,
                ),
            },
        )

    async def _record_enrolled(
        self, session: AsyncSession, controller: AgentController, *, via: str
    ) -> None:
        await record_audit_event(
            session,
            tenant_id=controller.tenant_id,
            actor_user_id=controller.owner_id,
            action=AuditAction.CONTROLLER_ENROLLED,
            target_type="controller",
            target_id=controller.id,
            details={
                "name": controller.name,
                "kind": controller.kind,
                "via": via,
            },
        )

    async def _revoke(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        revoked_by: Literal["pause", "turn_off"] | None = None,
    ) -> None:
        """Mark revoked, delete the credential, cancel open operations and
        drop sealed logins. The caller commits, then announces it.

        `revoked_by` is only for an operator's pause or an admin's turn-off:
        a message after the lift may then wake the hosted box to enrol a new
        controller. Every other caller leaves it None,
        which also clears the mark on a row a pause already revoked, so a path
        added later is safe without knowing about it."""
        await revoke_controller_rows(
            session,
            tenant_id,
            controller_id,
            now=self.now(),
            controllers=self.controllers,
            api_keys=self.api_keys,
            operations=self.operations,
            revoked_by=revoked_by,
        )

    async def _move_placed(
        self, session: AsyncSession, tenant_id: str, source: str, target: str
    ) -> list[AgentDefinitionRow]:
        """Place every agent of `source` on `target`, as they were. The caller
        commits, then binds them."""
        moved = []
        for row, _agent in await self.definitions.list_for_controller(
            session, tenant_id, source
        ):
            moved.append(
                await self.definitions.update(
                    session,
                    tenant_id,
                    row.agent_id,
                    controller_id=target,
                    desired_state=row.desired_state,
                    definition=row.definition,
                    expected_revision=None,
                )
            )
        return moved

    def _announce_revoked(self, controller_id: str) -> None:
        self.signals.revoked(controller_id)

    async def revoke_controllers(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_ids: list[str],
        revoked_by: Literal["pause", "turn_off"] | None = None,
    ) -> None:
        """Revoke these controllers as a replaced one is revoked on enrolment,
        for an operator's pause and an admin's per-person switch. The caller
        commits, then calls `announce_revoked`: each live
        stream then gets `credential.revoked`, and its box controller stops its
        agents and exits."""
        for controller_id in controller_ids:
            await self._revoke(session, tenant_id, controller_id, revoked_by)

    def announce_revoked(self, controller_ids: list[str]) -> None:
        for controller_id in controller_ids:
            self._announce_revoked(controller_id)

    # ── Provider logins sealed to a controller ────────────────────────────────

    async def list_sealed_logins(
        self, session: AsyncSession, tenant_id: str, owner_id: str, controller_id: str
    ) -> list[dict[str, Any]]:
        await self.owned_controller(session, tenant_id, owner_id, controller_id)
        rows = await self.controllers.sealed_logins(session, tenant_id, controller_id)
        return [sealed_login_view(row) for row in rows]

    async def _note_setup(
        self, session: AsyncSession, controller: AgentController
    ) -> None:
        """Its owner setting up a cloud box (giving, withdrawing or checking a
        provider login on it) is activity on a box with no agents yet: it keeps
        the idle clock from running out mid-onboarding."""
        if controller.kind != "ec2":
            return
        found = await machine_of_controller(session, controller.id)
        if found is not None:
            await note_onboarding_activity(session, *found, self.now())

    async def _wake_for_provider(
        self, session: AsyncSession, controller: AgentController
    ) -> None:
        """Its owner signing a provider in or checking one wakes a cloud box
        put to sleep when idle, as a message to one of its agents would: the
        operation waits for it and runs once it is back. A box its owner
        stopped, or one held stopped, is left as it is and the request is
        refused, so nothing waits on a machine nobody is starting."""
        if controller.kind != "ec2":
            return
        machine = await wake_controller_machine(
            session, controller.id, self.now(), "provider_setup"
        )
        if machine is None:
            return
        if admin_stopped(machine):
            raise ManagementError(
                409, reason_codes.MACHINE_STOPPED, MACHINE_STOPPED_BY_ADMIN
            )
        if owner_stopped(machine):
            raise ManagementError(
                409,
                reason_codes.MACHINE_STOPPED,
                "Switch Cloud is stopped. Start it, then try again.",
            )

    async def give_sealed_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
        sealed: SealedLogin,
    ) -> dict[str, Any]:
        """Give the owner's machine a provider login the owner's client sealed
        to it, and have the controller take it up now: a `provider.login`
        operation, whose result says whether the provider signs in with it."""
        controller = await self._sealed_to(
            session, tenant_id, owner_id, controller_id, provider, sealed
        )
        await self._wake_for_provider(session, controller)
        await self._note_setup(session, controller)
        row = await self.controllers.put_sealed_login(
            session,
            tenant_id,
            controller_id,
            provider,
            sealed.model_dump(),
            owner_id,
        )
        login = sealed_login_view(row)
        operation = await self.operations.create(
            session,
            controller_id=controller_id,
            agent_id=None,
            kind="provider.login",
            params={"provider": provider, "method": "sealed", "revision": row.revision},
            created_by=owner_id,
        )
        view = operation_view(operation, with_output=True)
        await session.commit()
        logger.info(
            "Gave agent controller %s a sealed %s login (revision %s)",
            controller_id,
            provider,
            row.revision,
        )
        self.signals.operation_pending(
            controller_id,
            operation_id=operation.id,
            kind="provider.login",
            agent_id=None,
        )
        return {"login": login, "operation": view}

    async def check_sealed_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
        sealed: SealedLogin,
    ) -> dict[str, Any]:
        """Have the owner's machine check a login sealed to it, without giving
        it: a `provider.check_login` operation whose result is the machine's
        verdict alone. Nothing is stored as the machine's login, and the
        sealed copy is cut from the operation once it is answered or expires.
        At most `CHECK_LOGIN_LIMIT` checks a machine in `CHECK_LOGIN_WINDOW`."""
        controller = await self._sealed_to(
            session, tenant_id, owner_id, controller_id, provider, sealed
        )
        recent = await self.operations.count_created_since(
            session,
            tenant_id,
            controller_id,
            CHECK_LOGIN_KIND,
            self.now() - CHECK_LOGIN_WINDOW,
        )
        if recent >= CHECK_LOGIN_LIMIT:
            raise ManagementError(
                429,
                reason_codes.RATE_LIMITED,
                "This device has checked too many logins in the last hour. Try "
                "again later.",
            )
        await self._scrub_checks(session, tenant_id, controller_id)
        await self._wake_for_provider(session, controller)
        operation = await self.operations.create(
            session,
            controller_id=controller_id,
            agent_id=None,
            kind=CHECK_LOGIN_KIND,
            params={"provider": provider, "sealed": sealed.model_dump()},
            created_by=owner_id,
        )
        view = operation_view(operation, with_output=True)
        await session.commit()
        # The provider and the operation only: nothing of the login.
        logger.info(
            "Asked agent controller %s to check a sealed %s login (operation %s)",
            controller_id,
            provider,
            operation.id,
        )
        self.signals.operation_pending(
            controller_id,
            operation_id=operation.id,
            kind=CHECK_LOGIN_KIND,
            agent_id=None,
        )
        return {"operation": view}

    async def _sealed_to(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
        sealed: SealedLogin,
    ) -> AgentController:
        """The owner's machine a login was sealed to, refusing one that can't
        take a login now or was sealed to a key it no longer has, and a
        provider this deployment's flags leave off: nothing would use its
        login, and taking one up runs its CLI."""
        controller = await self._sealing_target(
            session, tenant_id, owner_id, controller_id, provider
        )
        if is_model_login(provider):
            self._require_model_logins_offered()
            await self._require_model_login_box(session, tenant_id, controller)
            self._require_model_logins_reported(controller)
        else:
            self._require_offered(provider)
        await _refuse_while_migrating(session, tenant_id, controller_id)
        public_key = controller.public_key
        if public_key is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This device has no key to seal a login to yet. Update its "
                "controller, which registers one when it next runs.",
            )
        if sealed.key_id != key_id(public_key["key"]):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "The login was sealed to a key this device no longer has. Seal "
                "it again to the key the device shows now.",
            )
        return controller

    async def _scrub_checks(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        """Cut the sealed copy from every finished check on the controller."""
        await self.operations.scrub_finished(
            session, tenant_id, controller_id, CHECK_LOGIN_KIND, keep=("provider",)
        )

    async def start_browser_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
        *,
        kiro: KiroSignInChoice | None,
    ) -> dict[str, Any]:
        """Have the owner's machine sign `provider` in through a browser: a
        `provider.login` operation with `method: "browser"`, in which the
        controller runs the provider's own sign-in, reports the page to open
        as progress, takes a code pasted back (`give_sign_in_code`) when the
        page shows one, and keeps the login it ends with as a login given to
        it, sealed to its own key (`keep_browser_login`). A sign-in already
        running for the provider there is cancelled: only the newest stands.
        `kiro` names the account a Kiro sign-in is with (`params.kiro`), for
        a controller that takes it (`provider.login.kiro_choice`); without
        it Kiro signs in with its default, a Builder ID."""
        controller = await self._sealing_target(
            session, tenant_id, owner_id, controller_id, provider
        )
        await _refuse_while_migrating(session, tenant_id, controller_id)
        # A provider this deployment's flags leave off is refused as one with
        # no browser sign-in, as before Copilot and Kiro had one.
        if (
            is_model_login(provider)
            or not browser_sign_in_offered(provider, cloud=controller.kind == "ec2")
            or provider not in self._offered_ids()
        ):
            raise ManagementError(
                422,
                reason_codes.VALIDATION_ERROR,
                f"{provider} can't be signed in through a browser on this device; "
                "give it a key or token instead.",
            )
        if not can_sign_in_through_a_browser(controller):
            if controller.status is None:
                # Not reported yet (a box still starting): its features
                # aren't known, so it isn't "too old" either.
                raise ManagementError(
                    409,
                    reason_codes.VALIDATION_ERROR,
                    "This machine is still starting. Try again in a moment.",
                )
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This machine's controller is too old to sign in through a "
                "browser. Give it a key or token instead, or update it.",
            )
        if controller.public_key is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This device has no key to keep a login with yet. Update its "
                "controller, which registers one when it next runs.",
            )
        params: dict[str, Any] = {"provider": provider, "method": "browser"}
        if kiro is not None:
            if provider != "kiro":
                raise ManagementError(
                    422,
                    reason_codes.VALIDATION_ERROR,
                    f"Only a Kiro sign-in takes the account to sign in with, not {provider}'s.",
                )
            if not takes_kiro_choice(controller):
                raise ManagementError(
                    409,
                    reason_codes.VALIDATION_ERROR,
                    "This machine's controller signs Kiro in only with an AWS Builder ID. "
                    "Update it to sign in with Google, GitHub or Identity Center.",
                )
            params["kiro"] = kiro.as_param()
        await self._wake_for_provider(session, controller)
        # Any open browser sign-in for the provider, whichever account it was for.
        replaced = await self.operations.cancel_open_matching(
            session,
            tenant_id,
            controller_id=controller_id,
            kind="provider.login",
            params={"provider": provider, "method": "browser"},
        )
        operation = await self.operations.create(
            session,
            controller_id=controller_id,
            agent_id=None,
            kind="provider.login",
            params=params,
            created_by=owner_id,
        )
        view = operation_view(operation, with_output=True)
        await session.commit()
        logger.info(
            "Started a browser sign-in for %s on agent controller %s%s",
            provider,
            controller_id,
            f", replacing {', '.join(replaced)}" if replaced else "",
        )
        self.signals.operation_pending(
            controller_id,
            operation_id=operation.id,
            kind="provider.login",
            agent_id=None,
        )
        return {"operation": view}

    async def give_sign_in_code(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        operation_id: str,
        code: str,
    ) -> None:
        """Send the code the sign-in page showed to the browser sign-in
        waiting for it on the owner's machine. Once per sign-in: a second
        code, or one the sign-in is not waiting for, is refused."""
        operation = await self.operations.get(session, tenant_id, operation_id)
        if operation is None:
            raise not_found("Operation")
        await self.owned_controller(
            session, tenant_id, owner_id, operation.controller_id
        )
        if not _is_browser_login(operation):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "That operation is not a browser sign-in.",
            )
        sign_in = (operation.progress or {}).get("sign_in")
        if (
            operation.state != "claimed"
            or not isinstance(sign_in, dict)
            or sign_in.get("needs_code") is not True
        ):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "The sign-in is not waiting for a code. Start it again.",
            )
        given = await self.operations.give_input(
            session, tenant_id, operation_id, {"code": code}
        )
        if given is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "A code was already sent to this sign-in. Start it again to "
                "send another.",
            )
        await session.commit()
        logger.info(
            "Sent a sign-in code to operation %s on agent controller %s",
            operation_id,
            operation.controller_id,
        )

    async def keep_browser_login(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        operation_id: str,
        sealed: SealedLogin,
    ) -> dict[str, Any]:
        """Keep the login a browser sign-in on the machine ended with, sealed
        by the controller to its own key, as a login its owner gave it: the
        controller then takes it up as it would one pasted, and Switch never
        sees inside. Only while the controller holds that sign-in."""
        operation = await self._controller_operation(session, principal, operation_id)
        if not _is_browser_login(operation):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "That operation is not a browser sign-in.",
            )
        if operation.state != "claimed":
            raise self._no_longer_yours(operation)
        controller = await self.controllers.get(
            session, principal.tenant_id, principal.controller_id
        )
        if controller is None or controller.public_key is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This device has no key registered to keep a login with.",
            )
        if sealed.key_id != key_id(controller.public_key["key"]):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "The login is sealed to a key Switch does not hold for this device.",
            )
        provider = operation.params["provider"]
        row = await self.controllers.put_sealed_login(
            session,
            principal.tenant_id,
            principal.controller_id,
            provider,
            sealed.model_dump(),
            operation.created_by,
        )
        await session.commit()
        logger.info(
            "Agent controller %s kept the %s login a browser sign-in ended with "
            "(revision %s)",
            principal.controller_id,
            provider,
            row.revision,
        )
        return sealed_login_view(row)

    async def replace_own_sealed_login(
        self,
        session: AsyncSession,
        principal: ControllerPrincipal,
        provider: str,
        sealed: SealedLogin,
        replaces: int,
    ) -> dict[str, Any]:
        """Keep a login a box's controller renewed itself (a Codex ChatGPT
        sign-in, whose refresh token rotates and is refused once used), sealed
        to its own key, in place of revision `replaces`, which it came from.
        Refused (409) once the owner has given another login or withdrawn it,
        so a renewal never overwrites a newer login. Only a box's controller:
        no other renews a login for its agents."""
        backend = await _controller_backend(
            session, principal.tenant_id, principal.controller_id
        )
        _refuse_box_without_cluster(backend)
        if backend != "box":
            raise ManagementError(
                403,
                reason_codes.VALIDATION_ERROR,
                "Only a Switch Cloud box keeps a login it renewed itself.",
            )
        controller = await self.controllers.get(
            session, principal.tenant_id, principal.controller_id
        )
        if controller is None or controller.public_key is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This device has no key registered to keep a login with.",
            )
        if sealed.key_id != key_id(controller.public_key["key"]):
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "The login is sealed to a key Switch does not hold for this device.",
            )
        row = await self.controllers.replace_sealed_login(
            session,
            principal.tenant_id,
            principal.controller_id,
            provider,
            sealed.model_dump(),
            replaces,
            # A renewal only ever replaces the controller owner's own login.
            controller.owner_id,
        )
        if row is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                f"The {provider} login is no longer at revision {replaces}.",
            )
        await session.commit()
        logger.info(
            "Agent controller %s kept the %s login it renewed (revision %s)",
            principal.controller_id,
            provider,
            row.revision,
        )
        return sealed_login_view(row)

    async def withdraw_sealed_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
    ) -> None:
        """Take the provider login back, and have the controller check the
        provider again, which stops using it. On a box, a provider whose
        sign-in the box keeps itself (`kept_on_box`: Cursor's and
        Antigravity's) and that Switch gave no login to take back has the box
        sign it out instead (`provider.sign_out`), which checks it again too.
        A login Switch gave such a provider (Antigravity's Vertex AI login) is
        taken back alone, leaving the sign-in the box keeps."""
        controller = await self._sealing_target(
            session, tenant_id, owner_id, controller_id, provider
        )
        model_login = is_model_login(provider)
        if model_login:
            await self._require_model_login_box(session, tenant_id, controller)
        removed = await self.controllers.delete_sealed_logins(
            session, tenant_id, controller_id, provider
        )
        kept = (
            not removed
            and not model_login
            and kept_on_box(provider)
            and await on_box(session, tenant_id, controller.id)
        )
        if not removed and not kept:
            raise not_found("Sealed login")
        kind = SIGN_OUT_KIND if kept else "provider.recheck"
        operation = await self.operations.create(
            session,
            controller_id=controller_id,
            agent_id=None,
            kind=kind,
            params={"provider": provider},
            created_by=owner_id,
        )
        await session.commit()
        if kept:
            logger.info(
                "Asked agent controller %s to sign %s out on its box",
                controller_id,
                provider,
            )
        else:
            logger.info(
                "Withdrew agent controller %s's sealed %s login",
                controller_id,
                provider,
            )
        self.signals.operation_pending(
            controller_id, operation_id=operation.id, kind=kind, agent_id=None
        )

    async def _sealing_target(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str,
        provider: str,
    ) -> AgentController:
        if is_model_login(provider):
            if model_provider_of(provider) is None:
                raise ManagementError(
                    422,
                    reason_codes.VALIDATION_ERROR,
                    f"Unknown model provider in {provider!r}; one of "
                    f"{', '.join(sorted(BOX_MODEL_PROVIDERS))}.",
                )
        elif provider not in provider_ids():
            raise ManagementError(
                422,
                reason_codes.VALIDATION_ERROR,
                f"Unknown provider {provider!r}; one of "
                f"{', '.join(sorted(provider_ids()))}.",
            )
        controller = await self.owned_controller(
            session, tenant_id, owner_id, controller_id
        )
        if is_revoked(controller):
            raise ManagementError(
                409, reason_codes.CONTROLLER_REVOKED, "The controller has been revoked."
            )
        return controller

    async def own_sealed_login(
        self, session: AsyncSession, principal: ControllerPrincipal, provider: str
    ) -> dict[str, Any]:
        """The controller's sealed login for `provider`, as it opens it. Without
        a box cluster, never to a box's controller."""
        _refuse_box_without_cluster(
            await _controller_backend(
                session, principal.tenant_id, principal.controller_id
            )
        )
        model_provider = model_provider_of(provider)
        if model_provider is not None and not self._model_logins_offered():
            # Missing rather than refused, so the box stops using one it holds.
            raise ManagementError(
                404,
                reason_codes.PROVIDER_LOGIN_MISSING,
                "Box model logins are not offered on this server: they need the "
                f"{ADDITIONAL_AGENT_PROVIDERS!r} feature flag.",
            )
        row = await self.controllers.sealed_login(
            session, principal.tenant_id, principal.controller_id, provider
        )
        if row is None:
            raise ManagementError(
                404,
                reason_codes.PROVIDER_LOGIN_MISSING,
                f"No {provider} login has been given to this device.",
            )
        if model_provider is not None:
            emit_safely_as(
                self.telemetry,
                "box_model_login_fetched",
                # The login's giver's, fetched by their box: not them.
                Attribution(
                    source=current_attribution().source,
                    person=row.sealed_by,
                    on_behalf=True,
                ),
                {"model_provider": model_provider},
            )
        return {
            "provider": row.provider,
            "revision": row.revision,
            "sealed": row.sealed,
            # Whose login it is: a box's gateway fronts it only for that
            # person's agents.
            "sealed_by": row.sealed_by,
        }

    # ── Managed agents, owner side ────────────────────────────────────────────

    async def _view(
        self,
        session: AsyncSession,
        tenant_id: str,
        row: AgentDefinitionRow,
        agent: Agent,
        controllers: dict[str, AgentController],
        leases: ProcessLeases,
        templates: dict[str, dict[str, Any]] | None = None,
        signals: ReasonSignals | None = None,
        inline_bytes: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """The managed agent as the API shows it. `templates` is what
        `templates_of_agents` read for a list of agents at once, and
        `inline_bytes` what `_inline_skills_bytes` read; without them, this
        agent's are read."""
        controller = None
        if row.controller_id is not None:
            controller = controllers.get(row.controller_id)
            if controller is None:
                controller = await self.controllers.get(
                    session, tenant_id, row.controller_id
                )
                if controller is not None:
                    controllers[controller.id] = controller
        if templates is None:
            templates = await _INSTALLS.templates_of_agents(session, [agent.id])
        on = box_cluster_on()
        if signals is None and on:
            signals = await load_reason_signals(
                session,
                tenant_id,
                [agent.id],
                controller_ids=[controller.id] if controller is not None else [],
                owner_ids=[agent.owner_id] if agent.owner_id else [],
            )
        if inline_bytes is None:
            inline_bytes = await self._inline_skills_bytes(
                session, [(agent.id, controller)]
            )
        view = managed_agent_view(
            row,
            agent,
            controller,
            self.state_of(controller, leases) if controller is not None else None,
            templates.get(agent.id),
            inline_skills_bytes=inline_bytes.get(agent.id, 0),
        )
        if not on or signals is None:
            # Without a box cluster, no reason and nothing read for it, as before.
            return view
        # Why it stopped: a fixed code and times, worked out by Core.
        provider = (row.definition or {}).get("provider")
        view["stop_reason"] = agent_stop_reason(
            agent,
            controller,
            leases,
            signals,
            self.now(),
            provider=provider if isinstance(provider, str) else None,
        )
        return view

    async def _inline_skills_bytes(
        self,
        session: AsyncSession,
        agents: list[tuple[str, AgentController | None]],
    ) -> dict[str, int]:
        """Per agent, the bytes of the Library skills it is sent inline: only
        on an older controller (one that takes skills, not as pieces), and
        only with the `skills` flag on, as `_attached_wire_skills` sends
        them. Two statements for any number of agents; none when no agent
        is on such a controller."""
        inline = [
            agent_id
            for agent_id, controller in agents
            if supports_isolated_skills(controller)
            and not supports_skill_pieces(controller)
        ]
        if not inline or not skills_enabled(
            getattr(self.settings, "feature_flags", None) or {}
        ):
            return {}
        store = SkillStore()
        return await store.attached_bytes_by_agent(
            session, inline, sharing_on=await store.sharing_on(session)
        )

    async def list_managed_agents(
        self, session: AsyncSession, tenant_id: str, owner_id: str
    ) -> list[dict[str, Any]]:
        controllers = {
            controller.id: controller
            for controller in await self.controllers.list_for_owner(
                session, tenant_id, owner_id
            )
        }
        leases = await self.leases(session)
        rows = await self.definitions.list_for_owner(session, tenant_id, owner_id)
        templates = await _INSTALLS.templates_of_agents(
            session, [agent.id for _, agent in rows]
        )
        # The reasons' signals for every agent at once: four queries, not four
        # per agent. None without a box cluster: no reasons then.
        signals = (
            await load_reason_signals(
                session,
                tenant_id,
                [agent.id for _, agent in rows],
                controller_ids=list(controllers),
                owner_ids=[owner_id],
            )
            if box_cluster_on()
            else None
        )
        inline_bytes = await self._inline_skills_bytes(
            session,
            [
                (
                    agent.id,
                    controllers.get(row.controller_id)
                    if row.controller_id is not None
                    else None,
                )
                for row, agent in rows
            ],
        )
        return [
            await self._view(
                session,
                tenant_id,
                row,
                agent,
                controllers,
                leases,
                templates,
                signals,
                inline_bytes,
            )
            for row, agent in rows
        ]

    async def _owned_agent(
        self, session: AsyncSession, owner_id: str, agent_id: str
    ) -> Agent:
        agent = await self.agents.get(session, agent_id)
        if agent is None or agent.owner_id != owner_id:
            raise not_found("Agent")
        return agent

    async def _owned_definition(
        self, session: AsyncSession, tenant_id: str, owner_id: str, agent_id: str
    ) -> tuple[AgentDefinitionRow, Agent]:
        agent = await self._owned_agent(session, owner_id, agent_id)
        row = await self.definitions.get_for_agent(session, tenant_id, agent_id)
        if row is None:
            raise not_found("Managed agent")
        return row, agent

    async def get_managed_agent(
        self, session: AsyncSession, tenant_id: str, owner_id: str, agent_id: str
    ) -> dict[str, Any]:
        row, agent = await self._owned_definition(
            session, tenant_id, owner_id, agent_id
        )
        return await self._view(
            session, tenant_id, row, agent, {}, await self.leases(session)
        )

    async def _check_target(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str | None,
        provider: str,
        *,
        check_placement: bool,
    ) -> AgentController | None:
        if controller_id is None:
            return None
        controller = await self.owned_controller(
            session, tenant_id, owner_id, controller_id
        )
        if check_placement and controller.kind == "ec2":
            await _refuse_for_box(
                session,
                await _controller_backend(session, tenant_id, controller.id),
                controller.owner_id,
                tenant_id,
            )
        if check_placement:
            # Placing an agent on a sleeping Switch Cloud machine wakes it.
            machine = (
                await wake_controller_machine(
                    session, controller.id, self.now(), "agent_placed"
                )
                if controller.kind == "ec2"
                else None
            )
            require_placement(
                controller,
                provider,
                leases=await self.leases(session),
                now=self.now(),
                interval_seconds=attached_report_within_s(
                    controller, self.settings.status_interval_seconds
                ),
                waking=machine is not None
                and machine.desired_state == "running"
                and machine.state != "ready",
                box_starting=machine is not None
                and machine.backend == "box"
                and machine.desired_state == "running"
                and machine.state != "ready",
            )
        return controller

    async def _bump_and_collect(
        self, session: AsyncSession, tenant_id: str, controller_ids: set[str | None]
    ) -> dict[str, int]:
        revisions: dict[str, int] = {}
        for controller_id in sorted(c for c in controller_ids if c is not None):
            revisions[controller_id] = await self.controllers.bump_assignment_revision(
                session, tenant_id, controller_id
            )
        return revisions

    def _nudge(self, tenant_id: str, revisions: dict[str, int]) -> None:
        for controller_id, revision in revisions.items():
            self.signals.assignment_changed(tenant_id, controller_id, revision)

    async def _bind(
        self, session: AsyncSession, tenant_id: str, row: AgentDefinitionRow
    ) -> None:
        """Tell Core where the agent runs now, after the change has committed."""
        if row.controller_id is None:
            self.presence.unbind(row.agent_id, DETACH_UNASSIGNED)
            return
        controller = await self.controllers.get(session, tenant_id, row.controller_id)
        if controller is None:
            raise RuntimeError(
                f"agent {row.agent_id} is placed on controller {row.controller_id}, "
                "which does not exist"
            )
        self.presence.bind(
            binding_of(
                tenant_id,
                row,
                controller,
                workspace_archived=await is_archived(session, tenant_id),
                agent_suspended=await self.definitions.agent_suspended(
                    session, tenant_id, row.agent_id
                ),
            )
        )

    async def _refuse_archived(self, session: AsyncSession, tenant_id: str) -> None:
        """Refuse setting up a new device or managed agent in an archived
        workspace, which would never run there. A Switch cloud machine that
        already serves it is left to its own flow (`machine_enrollment_code`):
        refusing it would put the machine in an error state its owner's other
        workspaces share, while its agents are assigned stopped regardless."""
        if await is_archived(session, tenant_id):
            raise ManagementError(
                409, reason_codes.WORKSPACE_ARCHIVED, WORKSPACE_ARCHIVED
            )

    async def workspace_archive_changed(
        self, session: AsyncSession, tenant_id: str
    ) -> None:
        """The workspace was archived or restored, and that has committed:
        each of its controllers fetches its assignment again, which now has
        every agent stopped or as its owner set it (`assignment_entry`), and
        Core's bindings follow, here and in every other process."""
        controller_ids: set[str | None] = set(
            await session.scalars(
                select(AgentController.id).where(
                    AgentController.tenant_id == tenant_id,
                    AgentController.revoked_at.is_(None),
                )
            )
        )
        revisions = await self._bump_and_collect(session, tenant_id, controller_ids)
        placed = await self.definitions.list_placed(session, tenant_id)
        await session.commit()
        for row in placed:
            await self._bind(session, tenant_id, row)
        self._nudge(tenant_id, revisions)

    async def agent_skills_changed(
        self,
        session: AsyncSession,
        tenant_id: str,
        agent_ids: list[str],
    ) -> dict[str, int]:
        """Bump definitions and controller assignment revisions for `agent_ids`
        after Library skills were attached, detached, edited, or deleted.
        Caller commits `session` and passes the returned map to `nudge_controllers`."""
        if not agent_ids:
            return {}
        bumped = await self.definitions.bump_revisions(session, tenant_id, agent_ids)
        controller_ids: set[str | None] = {
            row.controller_id for row in bumped if row.controller_id
        }
        if not controller_ids:
            return {}
        return await self._bump_and_collect(session, tenant_id, controller_ids)

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        """Notify controllers after a skill-related change has committed."""
        if revisions:
            self._nudge(tenant_id, revisions)

    async def agents_suspension_changed(
        self,
        session: AsyncSession,
        tenant_id: str,
        agent_ids: list[str],
        revisions: dict[str, int],
    ) -> None:
        """The agents were suspended or let back in, and that has committed
        with their controllers' revisions moved on (`accounts/suspension.py`):
        Core's bindings follow, here and in every other process, and each
        controller pulls its assignment, which has a suspended agent stopped
        and any other as its owner set it (`assignment_entry`)."""
        rows = [
            row
            for agent_id in agent_ids
            if (
                row := await self.definitions.get_for_agent(
                    session, tenant_id, agent_id
                )
            )
            is not None
            and row.controller_id is not None
        ]
        for row in rows:
            await self._bind(session, tenant_id, row)
        await session.commit()
        self._nudge(tenant_id, revisions)

    def owner_suspended(self, controller_ids: list[str]) -> None:
        """The controllers' owner was suspended, and that has committed: each
        controller's stream ends, here and in every other process, and it is
        refused until the suspension is lifted (`management/auth.py`). Not a
        revocation: its credential stays, and lets it back in after."""
        for controller_id in controller_ids:
            self.signals.owner_suspended(controller_id)

    async def check_new_managed_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        request: CreateManagedAgentRequest,
    ) -> None:
        """The checks `create_managed_agent` makes before it registers
        anything, raising as it would, with nothing created."""
        await self._refuse_archived(session, tenant_id)
        self._require_offered(request.definition.provider)
        self._require_model_login_config_offered(request.definition, None)
        await self._check_target(
            session,
            tenant_id,
            owner_id,
            request.controller_id,
            request.definition.provider,
            check_placement=True,
        )
        try:
            check_workspace_agent_name(request.name)
            normalise_icon_url(request.icon_url)
        except (ValueError, InvalidIconUrl) as exc:
            raise ManagementError(422, reason_codes.VALIDATION_ERROR, str(exc)) from exc

    async def create_managed_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        request: CreateManagedAgentRequest,
        protocol: AgentCore,
        *,
        from_template: bool = False,
    ) -> dict[str, Any]:
        """Register a new agent through the known-agent spec for its provider,
        and place it. Placement is checked before anything is registered, so a
        refusal leaves nothing behind."""
        await self._refuse_archived(session, tenant_id)
        self._require_offered(request.definition.provider)
        self._require_model_login_config_offered(request.definition, None)
        controller = await self._check_target(
            session,
            tenant_id,
            owner_id,
            request.controller_id,
            request.definition.provider,
            check_placement=True,
        )
        try:
            definition = with_directory(request.definition, controller, request.name)
            icon_url = drop_third_party_avatar(
                normalise_icon_url(request.icon_url),
                third_party_avatars=self.settings.third_party_avatars,
            )
            if icon_url is None and self.settings.third_party_avatars:
                icon_url = new_icon_url(request.name)
        except (ValueError, InvalidIconUrl) as exc:
            raise ManagementError(422, reason_codes.VALIDATION_ERROR, str(exc)) from exc
        spec, options, metadata = _known_agent_registration(
            definition, None, provider_changed=False
        )
        placement = controller.kind if controller is not None else "none"
        await session.commit()
        try:
            result = await protocol.register_agent(
                registration_path="managed",
                placement=placement,
                name=request.name,
                description=request.description,
                display_name=request.display_name,
                icon_url=icon_url,
                connector_type=spec.connector_type,
                integration_profile=spec.build_profile(options),
                tools=spec.tools,
                models=spec.models,
                metadata=metadata,
                owner_id=owner_id,
                from_template=from_template,
            )
        except AgentExistsError as exc:
            raise ManagementError(409, reason_codes.VALIDATION_ERROR, str(exc)) from exc
        except ValueError as exc:
            raise ManagementError(422, reason_codes.VALIDATION_ERROR, str(exc)) from exc
        row = await self.definitions.create(
            session,
            agent_id=result.agent_id,
            owner_id=owner_id,
            controller_id=request.controller_id,
            desired_state=request.desired_state,
            definition=definition.model_dump(),
        )
        if definition.auto_approve:
            await self._record_auto_approve(
                session, tenant_id, owner_id, result.agent_id, request.name, "created"
            )
        revisions = await self._bump_and_collect(
            session, tenant_id, {request.controller_id}
        )
        await session.commit()
        self.user_changes.publish(tenant_id, owner_id, MANAGED_AGENT, result.agent_id)
        await self._bind(session, tenant_id, row)
        self._nudge(tenant_id, revisions)
        logger.info(
            "Created managed agent %s on controller %s",
            result.agent_id,
            request.controller_id,
        )
        agent = await self._owned_agent(session, owner_id, result.agent_id)
        return await self._view(
            session, tenant_id, row, agent, {}, await self.leases(session)
        )

    async def put_managed_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        agent_id: str,
        target: _Placement,
        protocol: AgentCore,
    ) -> dict[str, Any]:
        """Adopt an agent the caller owns, or replace its definition and placement."""
        agent = await self._owned_agent(session, owner_id, agent_id)
        existing = await self.definitions.get_for_agent(session, tenant_id, agent_id)
        return await self._apply(
            session,
            tenant_id,
            owner_id,
            agent,
            existing,
            target,
            protocol,
            expected_revision=None,
        )

    async def check_managed_agent_patch(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        agent_id: str,
        *,
        definition: DefinitionV1 | None,
        desired_state: str | None,
        controller_id: str | None,
        controller_id_given: bool,
    ) -> None:
        """The checks `patch_managed_agent` makes before it writes anything,
        raising as it would, with nothing changed."""
        existing, _agent = await self._owned_definition(
            session, tenant_id, owner_id, agent_id
        )
        target_controller_id = (
            controller_id if controller_id_given else existing.controller_id
        )
        target_state = desired_state or existing.desired_state
        provider = (
            definition.provider
            if definition is not None
            else str(existing.definition.get("provider"))
        )
        provider_changed = existing.definition.get("provider") != provider
        if provider_changed:
            self._require_offered(provider)
        if definition is not None:
            self._require_model_login_config_offered(definition, existing.definition)
        await self._check_target(
            session,
            tenant_id,
            owner_id,
            target_controller_id,
            provider,
            check_placement=existing.controller_id != target_controller_id
            or (target_state == "running" and existing.desired_state != "running")
            or provider_changed,
        )

    async def patch_managed_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        agent_id: str,
        *,
        definition: DefinitionV1 | None,
        desired_state: str | None,
        controller_id: str | None,
        controller_id_given: bool,
        protocol: AgentCore,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        existing, agent = await self._owned_definition(
            session, tenant_id, owner_id, agent_id
        )
        target = _Placement(
            controller_id=controller_id
            if controller_id_given
            else existing.controller_id,
            desired_state=desired_state or existing.desired_state,
            definition=(
                definition.model_dump()
                if definition is not None
                else existing.definition
            ),
        )
        return await self._apply(
            session,
            tenant_id,
            owner_id,
            agent,
            existing,
            target,
            protocol,
            expected_revision=expected_revision,
        )

    async def _apply(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        agent: Agent,
        existing: AgentDefinitionRow | None,
        target: _Placement,
        protocol: AgentCore,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """Write `target` over `existing`. With `expected_revision`, only
        while the definition is still at that revision (`DefinitionChanged`
        otherwise), for a change worked out from what it was."""
        try:
            definition = DefinitionV1.model_validate(target.definition)
        except ValidationError as exc:
            # A definition stored before a rule it now breaks (a directory
            # with a `..` in it, say) is the person's to correct.
            raise ManagementError(
                422,
                reason_codes.VALIDATION_ERROR,
                "The agent's definition is not valid: "
                + "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}"
                    for e in exc.errors()
                ),
            ) from exc
        # Read now: updating the definition writes over `existing` in place.
        was_auto_approve = existing is not None and bool(
            existing.definition.get("auto_approve")
        )
        provider_changed = (
            existing is not None
            and existing.definition.get("provider") != definition.provider
        )
        if existing is None or provider_changed:
            self._require_offered(definition.provider)
        self._require_model_login_config_offered(
            definition, existing.definition if existing is not None else None
        )
        moved = existing is None or existing.controller_id != target.controller_id
        to_running = target.desired_state == "running" and (
            existing is None or existing.desired_state != "running"
        )
        controller = await self._check_target(
            session,
            tenant_id,
            owner_id,
            target.controller_id,
            definition.provider,
            check_placement=moved or to_running or provider_changed,
        )
        directory = definition.directory
        if (
            moved
            and directory is not None
            and existing is not None
            and existing.controller_id is not None
        ):
            previous = await self.controllers.get(
                session, tenant_id, existing.controller_id
            )
            # The old machine's workspace for the agent means nothing on the
            # new one. Matched on the workspaces folder rather than the exact
            # path, because a rename pins the folder under the agent's old name.
            if _inside_workspaces(previous, directory):
                directory = None
        if directory is None:
            try:
                directory = default_directory(controller, agent.name)
            except ValueError as exc:
                raise ManagementError(
                    422, reason_codes.VALIDATION_ERROR, str(exc)
                ) from exc
        if directory != definition.directory:
            definition = definition.model_copy(update={"directory": directory})
            target = replace(
                target, definition={**target.definition, "directory": directory}
            )
        if existing is not None and (
            existing.controller_id == target.controller_id
            and existing.desired_state == target.desired_state
            and existing.definition == target.definition
        ):
            return await self._view(
                session, tenant_id, existing, agent, {}, await self.leases(session)
            )

        previous_controller_id = existing.controller_id if existing else None
        if existing is None or existing.definition != target.definition:
            spec, options, metadata = _known_agent_registration(
                definition, agent.metadata_, provider_changed=provider_changed
            )
            await session.commit()
            await protocol.update_agent(
                agent.id,
                integration_profile=spec.build_profile(options).model_dump(),
                metadata=metadata,
            )

        if existing is None:
            row = await self.definitions.create(
                session,
                agent_id=agent.id,
                owner_id=owner_id,
                controller_id=target.controller_id,
                desired_state=target.desired_state,
                definition=target.definition,
            )
            affected: set[str | None] = {target.controller_id}
        else:
            row = await self.definitions.update(
                session,
                tenant_id,
                agent.id,
                controller_id=target.controller_id,
                desired_state=target.desired_state,
                definition=target.definition,
                expected_revision=expected_revision,
            )
            affected = {previous_controller_id, target.controller_id}
            if provider_changed:
                await self._drop_provider_room_settings(session, agent.id)
            if previous_controller_id is not None and moved:
                await self.operations.cancel_open(
                    session,
                    tenant_id,
                    controller_id=previous_controller_id,
                    agent_id=agent.id,
                )
        if target.definition.get("auto_approve") and not was_auto_approve:
            await self._record_auto_approve(
                session,
                tenant_id,
                owner_id,
                agent.id,
                agent.name,
                "adopted" if existing is None else "updated",
            )
        revisions = await self._bump_and_collect(session, tenant_id, affected)
        await session.commit()
        self.user_changes.publish(tenant_id, owner_id, MANAGED_AGENT, agent.id)
        await self._bind(session, tenant_id, row)
        self._nudge(tenant_id, revisions)
        agent = await self._owned_agent(session, owner_id, agent.id)
        return await self._view(
            session, tenant_id, row, agent, {}, await self.leases(session)
        )

    async def delete_managed_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        agent_id: str,
        *,
        owner_id: str | None,
    ) -> None:
        """Stop managing the agent. Its controller stops it; the agent itself
        is not deleted.

        With `owner_id`, only that person's agent, 404 for anyone else's;
        without, anyone's, for a caller that has made sure it may (an admin of
        the workspace, or of its organization)."""
        if owner_id is None:
            found = await self.definitions.get_for_agent(session, tenant_id, agent_id)
            if found is None:
                raise not_found("Managed agent")
            row = found
        else:
            row, _agent = await self._owned_definition(
                session, tenant_id, owner_id, agent_id
            )
        await self.definitions.delete(session, tenant_id, agent_id)
        if row.controller_id is not None:
            await self.operations.cancel_open(
                session, tenant_id, controller_id=row.controller_id, agent_id=agent_id
            )
        revisions = await self._bump_and_collect(
            session, tenant_id, {row.controller_id}
        )
        await session.commit()
        self.user_changes.publish(tenant_id, row.owner_id, MANAGED_AGENT, agent_id)
        self.presence.unbind(agent_id, DETACH_UNASSIGNED)
        self._nudge(tenant_id, revisions)

    async def _drop_provider_room_settings(
        self, session: AsyncSession, agent_id: str
    ) -> None:
        """Clear the model and advanced settings the agent has in each room,
        which were its old provider's, keeping the room's instructions."""
        by_room = (await self.rooms.agent_settings_by_room(session, [agent_id])).get(
            agent_id, {}
        )
        for room_id, settings in by_room.items():
            kept = RoomAgentSettings.model_validate(settings).model_copy(
                update={"model": None, "advanced_config": {}}
            )
            await self.rooms.set_agent_settings(
                session, room_id, agent_id, kept.stored()
            )

    async def room_settings(
        self, session: AsyncSession, tenant_id: str, agent_id: str, room_id: str
    ) -> dict[str, Any] | None:
        """The agent's own settings in the room (`room_settings.py`), or None
        when it runs there as defined."""
        return await self.rooms.get_agent_settings(session, room_id, agent_id)

    async def set_room_settings(
        self,
        session: AsyncSession,
        tenant_id: str,
        agent_id: str,
        room_id: str,
        settings: RoomAgentSettings,
    ) -> dict[str, Any] | None:
        """Replace the managed agent's own settings in the room with
        `settings` (empty settings: it runs there as defined again), and hand
        them to the machine that runs it. Returns what is stored.

        Whoever calls has made sure the change may be made: this checks only
        that the agent is managed, a member of the room, and that its provider
        takes the settings."""
        row = await self.definitions.get_for_agent(session, tenant_id, agent_id)
        if row is None:
            raise ManagementError(
                409,
                reason_codes.VALIDATION_ERROR,
                "This agent is not one Switch runs on a machine, so it has no "
                "settings Switch can change for one room.",
            )
        try:
            settings.check_for(str(row.definition.get("provider")))
        except ValueError as exc:
            raise ManagementError(422, reason_codes.VALIDATION_ERROR, str(exc)) from exc
        if agent_id not in await self.rooms.get_agent_ids(session, room_id):
            raise not_found("The agent's membership of that room")
        stored = settings.stored()
        if await self.rooms.get_agent_settings(session, room_id, agent_id) == stored:
            return stored
        await self.rooms.set_agent_settings(session, room_id, agent_id, stored)
        # A new revision is what has the machine read the assignment again,
        # and its watcher restart the room's conversation under the settings.
        await self.definitions.update(
            session,
            tenant_id,
            agent_id,
            controller_id=row.controller_id,
            desired_state=row.desired_state,
            definition=row.definition,
            expected_revision=None,
        )
        revisions = await self._bump_and_collect(
            session, tenant_id, {row.controller_id}
        )
        await session.commit()
        self.user_changes.publish(tenant_id, row.owner_id, MANAGED_AGENT, agent_id)
        self._nudge(tenant_id, revisions)
        return stored

    async def agent_renamed(
        self, session: AsyncSession, tenant_id: str, agent_id: str, old_name: str
    ) -> None:
        """Hand a renamed agent's new name to the machine that runs it.

        The assignment carries the agent's name live, so all a rename needs is
        a new revision for the controller to pull. A definition naming no
        directory would have the controller derive the workspace from the name,
        moving the agent to an empty folder, so the old one is pinned first.
        """
        row = await self.definitions.get_for_agent(session, tenant_id, agent_id)
        if row is None:
            return
        definition = dict(row.definition)
        if definition.get("directory") is None and row.controller_id is not None:
            controller = await self.controllers.get(
                session, tenant_id, row.controller_id
            )
            directory = default_directory(controller, old_name)
            if directory is not None:
                definition["directory"] = directory
        await self.definitions.update(
            session,
            tenant_id,
            agent_id,
            controller_id=row.controller_id,
            desired_state=row.desired_state,
            definition=definition,
            expected_revision=None,
        )
        revisions = await self._bump_and_collect(
            session, tenant_id, {row.controller_id}
        )
        await session.commit()
        self._nudge(tenant_id, revisions)
        logger.info("Told the controller of agent %s about its new name", agent_id)

    async def forget_deleted_agent(
        self, session: AsyncSession, tenant_id: str, agent_id: str
    ) -> None:
        """Unmanage an agent that is about to be deleted through Core.

        The definition would go with the agent by cascade, but its controller
        would never hear of it: its assignment revision would stand, and every
        pull would answer 304 while it kept running an agent that no longer
        exists.
        """
        row = await self.definitions.get_for_agent(session, tenant_id, agent_id)
        if row is None:
            return
        await self.definitions.delete(session, tenant_id, agent_id)
        if row.controller_id is not None:
            await self.operations.cancel_open(
                session, tenant_id, controller_id=row.controller_id, agent_id=agent_id
            )
        revisions = await self._bump_and_collect(
            session, tenant_id, {row.controller_id}
        )
        await session.commit()
        self.user_changes.publish(tenant_id, row.owner_id, MANAGED_AGENT, agent_id)
        self.presence.unbind(agent_id, DETACH_DELETED)
        self._nudge(tenant_id, revisions)
        logger.info("Stopped managing agent %s, which is being deleted", agent_id)

    # ── Operations, owner side ────────────────────────────────────────────────

    async def create_operation(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        *,
        controller_id: str,
        agent_id: str | None,
        kind: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if kind not in V1_OPERATION_KINDS:
            raise ManagementError(
                400,
                reason_codes.OPERATION_UNSUPPORTED,
                f"Operation kind {kind!r} is not supported; supported kinds are "
                f"{', '.join(sorted(V1_OPERATION_KINDS))}.",
            )
        controller = await self.owned_controller(
            session, tenant_id, owner_id, controller_id
        )
        if is_revoked(controller):
            raise ManagementError(
                409, reason_codes.CONTROLLER_REVOKED, "The controller has been revoked."
            )
        if kind == "agent.restart":
            if agent_id is None:
                raise ManagementError(
                    422,
                    reason_codes.VALIDATION_ERROR,
                    "agent.restart needs an agent_id.",
                )
            row = await self.definitions.get_for_agent(session, tenant_id, agent_id)
            if row is None or row.controller_id != controller_id:
                raise ManagementError(
                    409,
                    reason_codes.NOT_ASSIGNED,
                    "That agent is not assigned to this controller.",
                )
            if params:
                raise ManagementError(
                    422, reason_codes.VALIDATION_ERROR, "agent.restart takes no params."
                )
        elif kind == "controller.restart":
            # The controller process itself, for a fix that only a fresh start
            # picks up. A controller too old to know the kind fails it, saying
            # so, rather than doing anything else.
            if agent_id is not None or params:
                raise ManagementError(
                    422,
                    reason_codes.VALIDATION_ERROR,
                    "controller.restart takes no agent_id and no params.",
                )
        else:
            provider = params.get("provider")
            if (
                agent_id is not None
                or provider not in provider_ids()
                or set(params) != {"provider"}
            ):
                raise ManagementError(
                    422,
                    reason_codes.VALIDATION_ERROR,
                    "provider.recheck takes no agent_id and params.provider naming "
                    f"one of {', '.join(sorted(provider_ids()))}.",
                )
        if kind == "provider.recheck":
            await self._wake_for_provider(session, controller)
        await self._note_setup(session, controller)
        operation = await self.operations.create(
            session,
            controller_id=controller_id,
            agent_id=agent_id,
            kind=kind,
            params=params,
            created_by=owner_id,
        )
        view = operation_view(operation, with_output=True)
        await session.commit()
        self.signals.operation_pending(
            controller_id, operation_id=operation.id, kind=kind, agent_id=agent_id
        )
        return view

    async def list_operations(
        self,
        session: AsyncSession,
        tenant_id: str,
        owner_id: str,
        controller_id: str | None,
        *,
        with_output: bool,
    ) -> list[dict[str, Any]]:
        if controller_id is not None:
            await self.owned_controller(session, tenant_id, owner_id, controller_id)
            controller_ids = [controller_id]
        else:
            controller_ids = [
                controller.id
                for controller in await self.controllers.list_for_owner(
                    session, tenant_id, owner_id
                )
            ]
        operations = await self.operations.list_for_controllers(
            session, tenant_id, controller_ids, OPERATION_LIST_LIMIT
        )
        return [
            operation_view(operation, with_output=with_output)
            for operation in operations
        ]


async def sweep_login_checks(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    """Expire every check left open past `CHECK_LOGIN_TTL` and cut the sealed
    copy from every finished one, on every controller: so a check on a box
    that never polls again (asleep, or gone) holds it no longer than that.
    From the hosted sweep: each tenant with such a check is bound in turn and
    swept in a transaction of its own, under its own policy."""
    store = AgentControllerOperationStore()
    created_before = now - CHECK_LOGIN_TTL
    expired = cut = 0
    for tenant_id in await tenants_with_login_checks_to_sweep(
        session_factory, CHECK_LOGIN_KIND, created_before
    ):
        async with tenant_session(session_factory, tenant_id) as session:
            tenant_expired, tenant_cut = await store.cut_sealed_in_tenant(
                session, CHECK_LOGIN_KIND, created_before
            )
            await session.commit()
        expired += tenant_expired
        cut += tenant_cut
    if expired or cut:
        logger.info(
            "Login checks: expired %d left open past %s, cut the sealed login from %d",
            expired,
            CHECK_LOGIN_TTL,
            cut,
        )


def _without_sealed(params: dict[str, Any] | None) -> dict[str, Any]:
    """An operation's params with any sealed login cut out."""
    return {k: v for k, v in (params or {}).items() if k != "sealed"}


# Why a connection ended for good: a socket going for any of these leaves
# nothing to reattach to, and the controller opens another.
_ENDING_REASONS = frozenset(
    {HEARTBEAT_LAPSED.code, TAKEN_OVER.code, DISCONNECT_REVOKED}
)


def _resume_cursors(recorded: dict[str, Any] | None) -> dict[str, int | None]:
    """The cursors recorded with a connection, as the presence holds them."""
    if not recorded:
        return {}
    return {
        agent_id: cursor if isinstance(cursor, int) else None
        for agent_id, cursor in recorded.items()
    }


def _is_browser_login(operation: AgentControllerOperation) -> bool:
    return (
        operation.kind == "provider.login"
        and operation.params.get("method") == "browser"
    )


def refuse_cloud(controller: AgentController, done: str) -> None:
    """Raise unless `controller` is one its owner names and removes. Switch
    does that for a cloud device: it serves its owner in every workspace they
    hold one in, and comes and goes with its machine."""
    if controller.kind == "ec2":
        raise ManagementError(
            409,
            reason_codes.CLOUD_MANAGED,
            f"Switch manages cloud devices, so this one can't be {done}.",
        )


def placement_from(
    controller_id: str | None, desired_state: str, definition: DefinitionV1
) -> _Placement:
    return _Placement(
        controller_id=controller_id,
        desired_state=desired_state,
        definition=definition.model_dump(),
    )


def default_directory(controller: AgentController | None, name: str) -> str | None:
    """The workspace `controller` makes for an agent named `name` when its
    definition names no directory (the controller's `DataLayout.workspace`),
    or None when the controller has not reported where it keeps them."""
    check_workspace_agent_name(name)
    if controller is None:
        return None
    root = workspaces_dir_of(controller)
    if root is None:
        return None
    platform = controller.platform or {}
    path_mod = ntpath if platform.get("os") == "windows" else posixpath
    directory = check_directory(path_mod.join(root, name))
    if not _inside_workspaces(controller, directory):
        raise ValueError(
            f"Invalid workspace directory {directory!r} for agent name {name!r}: "
            "must stay inside the controller's workspaces directory."
        )
    return directory


def _inside_workspaces(controller: AgentController | None, directory: str) -> bool:
    """Whether `directory` is one of the workspaces `controller` makes for its
    agents: a folder directly inside its workspaces folder."""
    if controller is None:
        return False
    root = workspaces_dir_of(controller)
    if root is None:
        return False
    platform = controller.platform or {}
    path_mod = ntpath if platform.get("os") == "windows" else posixpath
    norm_dir = path_mod.normpath(directory)
    norm_root = path_mod.normpath(root)
    return bool(norm_dir != norm_root and path_mod.dirname(norm_dir) == norm_root)


def with_directory(
    definition: DefinitionV1, controller: AgentController | None, name: str
) -> DefinitionV1:
    """The definition, naming its machine's workspace for the agent when it
    names no directory and the machine has said where that is."""
    check_workspace_agent_name(name)
    if definition.directory is not None:
        return definition
    directory = default_directory(controller, name)
    if directory is None:
        return definition
    return definition.model_copy(update={"directory": directory})


def _known_agent_registration(
    definition: DefinitionV1,
    existing_metadata: dict[str, Any] | None,
    *,
    provider_changed: bool,
) -> tuple[KnownAgent, Any, dict[str, Any]]:
    """The known-agent spec, options and metadata a definition registers with.

    Options the definition does not speak to (Claude Code's `channels_enabled`,
    say) keep whatever the agent already had. A managed agent changing provider
    (`provider_changed`) is registered as the new provider's type, with none
    of the old type's options; any other agent registered as a different known
    type (one being adopted) is refused rather than silently converted.
    """
    spec = provider_known_agent(definition.provider)
    known_type = spec.provider.known_agent_type
    metadata = dict(existing_metadata) if isinstance(existing_metadata, dict) else {}
    current_type = metadata.get("known_agent_type")
    if current_type is not None and current_type != known_type and not provider_changed:
        raise ManagementError(
            409,
            reason_codes.VALIDATION_ERROR,
            f"This agent is registered as {current_type!r}, which does not run "
            f"provider {definition.provider!r}.",
        )
    current_options = (
        metadata.get("known_agent_options") if current_type == known_type else None
    )
    raw_options = dict(current_options) if isinstance(current_options, dict) else {}
    raw_options["auto_session"] = True
    raw_options["repo_dir"] = definition.directory
    options = spec.parse_options(raw_options)
    metadata["known_agent_type"] = known_type
    metadata["known_agent_options"] = options.model_dump()
    return spec, options, metadata


# Status fields that change on every report whether or not anything happened.
_VOLATILE_MACHINE = ("disk_free_bytes", "mem_free_bytes")


def _provider_logins(status: dict[str, Any] | None) -> dict[str, str] | None:
    """Each provider's login state in a status report (`provider_auth`), or
    None for no report at all: a device's first."""
    if status is None:
        return None
    providers = status.get("providers")
    return {
        entry["provider"]: provider_auth(entry)
        for entry in (providers if isinstance(providers, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("provider"), str)
    }


def _status_signature(status: dict[str, Any] | None) -> dict[str, Any] | None:
    """A status report without the fields that move on every report, so two
    reports compare equal when nothing a person would see has changed."""
    if status is None:
        return None
    signature = {k: v for k, v in status.items() if k not in ("seq", "observed_at")}
    machine = signature.get("machine")
    if isinstance(machine, dict):
        signature["machine"] = {
            k: v for k, v in machine.items() if k not in _VOLATILE_MACHINE
        }
    providers = signature.get("providers")
    if isinstance(providers, list):
        signature["providers"] = [
            {k: v for k, v in p.items() if k != "checked_at"}
            if isinstance(p, dict)
            else p
            for p in providers
        ]
    return signature


# One reader for the machine behind a controller, shared with the switch.
_controller_backend = controller_backend


def _assignment_shape(controller: AgentController) -> tuple[bool, bool]:
    """What in the controller's features changes the shape of the assignment
    it is sent: skills as pieces, and room skills in the index."""
    return supports_skill_pieces(controller), supports_room_skills(controller)


def _refuse_box_without_cluster(backend: str | None) -> None:
    """Without a box cluster, a box's controller is refused: no enrolment, no
    token, no reconnect, no sealed login, no placement. A person's own
    computer's never is. The reason code stays `hosted_v2_off`: released box
    controllers read it as "keep the given login", never as withdrawn."""
    if backend == "box" and not box_cluster_on():
        from switch_core.providers.hosted import NOT_AVAILABLE

        raise ManagementError(403, reason_codes.HOSTED_V2_OFF, NOT_AVAILABLE)


async def _machine_code_lifetime(
    session: AsyncSession, workspace: MachineWorkspace
) -> timedelta:
    """15 minutes for a box's code; upstream's 30 for a v1 machine's."""
    backend = await session.scalar(
        select(CloudMachine.backend).where(CloudMachine.id == workspace.machine_id)
    )
    if backend == "box":
        return tokens.MACHINE_ENROLLMENT_CODE_LIFETIME
    return tokens.V1_MACHINE_ENROLLMENT_CODE_LIFETIME


async def _refuse_for_box(
    session: AsyncSession, backend: str | None, owner_id: str, tenant_id: str
) -> None:
    """A box at a controller's doors: refused without a box cluster
    (`hosted_v2_off`), and while its owner is paused or turned off. Pause and
    turn-off are powers over boxes, so a person's own computer is never refused
    here."""
    _refuse_box_without_cluster(backend)
    if backend == "box":
        await _refuse_if_blocked(session, owner_id, tenant_id)


async def _refuse_while_migrating(
    session: AsyncSession, tenant_id: str, controller_id: str
) -> None:
    """No login is given to a machine an operator is moving from v1 to a v2
    box, until the move is done: 409 `migration_in_progress` (the migration
    design)."""
    machine_id = await session.scalar(
        select(MachineWorkspace.machine_id).where(
            MachineWorkspace.tenant_id == tenant_id,
            (MachineWorkspace.controller_id == controller_id)
            | (MachineWorkspace.moving_from_controller_id == controller_id),
        )
    )
    if machine_id is None:
        return
    moving = await session.scalar(
        select(HostedMigration.step).where(
            HostedMigration.machine_id == machine_id,
            HostedMigration.step.not_in(("done", "rolled_back", "cleaned")),
        )
    )
    if moving is not None:
        raise ManagementError(
            409,
            reason_codes.HOSTED_MIGRATING,
            "migration_in_progress",
        )


async def _refuse_if_blocked(
    session: AsyncSession, owner_id: str, tenant_id: str
) -> None:
    """Refuse a cloud box's controller work for an owner an operator paused, or
    a workspace admin turned off here."""
    from switch_core.visibility.hosted_access import block_reason_in
    from switch_core.visibility.reason_codes import StopReason

    blocked = await block_reason_in(session, owner_id, tenant_id)
    if blocked is StopReason.PAUSED_BY_SWITCH:
        raise ManagementError(
            403, reason_codes.HOSTED_PAUSED, "Hosted agents are paused for this user."
        )
    if blocked is StopReason.TURNED_OFF_BY_ADMIN:
        raise ManagementError(
            403,
            reason_codes.HOSTED_TURNED_OFF,
            "Hosted agents are turned off for this user in this workspace.",
        )
