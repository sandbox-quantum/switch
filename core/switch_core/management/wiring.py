"""Building the management module and attaching it to the two apps.

`create_management` builds it: the authenticator goes to the middleware as the agent
bridge app is built, `install` adds the routes once both apps exist, and
`load_bindings` tells Core which controller runs each agent before the bridge
serves. `install` also hands Core the agent-facing side
(`ManagementAgentOperations`), which is what makes the agent operations on
machines and managed agents exist.

Each process writes its controllers' connection transitions
(`connection_ledger.py`), read against the lease the server holds for the
process (`switch_core/process_lease.py`): `run` writes
transitions until cancelled, and `flush` writes what is left as the process
drains, before the server marks its lease stopped. `load_connections` reads
which controllers the other processes hold, before the bridge serves.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_replies import set_reply_observer
from switch_core.box_cluster import require_box_cluster_here
from switch_core.bridges.agent.controller_auth_cache import ControllerAuthCache
from switch_core.bridges.agent.operations.agent_management import (
    enable_agent_management,
)
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.controller_presence import ControllerPresence
from switch_core.config import ControllerRelease, SwitchConfig
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_operation_store import (
    AgentControllerOperationStore,
)
from switch_core.db.stores.agent_controller_store import AgentControllerStore
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.switch_core_process_store import SwitchCoreProcessStore
from switch_core.gateway.cloud_controllers import (
    PendingFirstReplies,
    set_cloud_enrollment,
    set_pending_replies,
)
from switch_core.management.agent_operations import ManagementAgentOperations
from switch_core.management.auth import ManagementAuthenticator
from switch_core.management.bindings import load_bindings
from switch_core.management.box_identity import BoxIdentity, jwks_client
from switch_core.management.connection_ledger import ControllerConnectionLedger
from switch_core.management.controller_routes import router as controller_router
from switch_core.management.dependencies import (
    init_management_dependencies,
    require_management_workspace,
)
from switch_core.management.gateway_routes import box_router as gateway_box_router
from switch_core.management.gateway_routes import router as gateway_router
from switch_core.management.notifier import ControllerNotifier
from switch_core.management.organization_devices import (
    router as organization_devices_router,
)
from switch_core.management.service import ManagementService, ManagementSettings
from switch_core.management.signals import ControllerSignals
from switch_core.process_lease import ProcessLease
from switch_core.providers.hosted import load_hosted_settings, tenant_allowed
from switch_core.signals import SignalBus
from switch_core.telemetry import TelemetryService
from switch_core.user_changes import UserChangePublisher

logger = logging.getLogger(__name__)

GATEWAY_PREFIX = "/management"


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Management:
    service: ManagementService
    authenticator: ManagementAuthenticator
    agent_operations: ManagementAgentOperations
    session_factory: async_sessionmaker[AsyncSession]
    lease: ProcessLease
    ledger: ControllerConnectionLedger

    def install(
        self,
        *,
        agent_bridge_app: FastAPI,
        gateway_app: FastAPI,
        protocol: AgentCore,
    ) -> None:
        init_management_dependencies(
            service=self.service,
            authenticator=self.authenticator,
            session_factory=self.session_factory,
        )
        agent_bridge_app.include_router(controller_router)
        mount_gateway_routes(gateway_app)
        protocol.set_agent_removal_listener(self.agent_removed)
        protocol.set_agent_rename_listener(self.agent_renamed)
        enable_agent_management(
            self.agent_operations,
            self.authenticator.workspace_allowed,
            self.authenticator.workspace_restricted,
        )

    async def agent_removed(self, tenant_id: str, agent_id: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self.service.forget_deleted_agent(session, tenant_id, agent_id)

    async def agent_renamed(self, tenant_id: str, agent_id: str, old_name: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self.service.agent_renamed(session, tenant_id, agent_id, old_name)

    async def run(self) -> None:
        """Write connection transitions as they happen, until cancelled. The
        process lease they are read against is the server's to renew."""
        await self.ledger.run()

    async def flush(self) -> None:
        """Write the transitions still queued. Called as the process drains,
        before its lease is marked stopped, so the machines it held read as
        closed by the server rather than lost with it."""
        await self.ledger.flush_all()

    async def load_connections(self) -> None:
        """Read which controllers' sockets the other processes hold, before
        the bridge serves: until then every agent they run reads offline
        here. The signal bus keeps it current from then on."""
        await self.service.signals.read_connections()

    async def load_bindings(self) -> int:
        return await load_bindings(
            session_factory=self.session_factory,
            definitions=self.service.definitions,
            presence=self.service.presence,
        )


def build_management(
    *,
    token_secret: str,
    status_interval_seconds: int,
    server_url: str | None,
    third_party_avatars: bool,
    feature_flags: Mapping[str, bool],
    controller_release: ControllerRelease | None,
    session_factory: async_sessionmaker[AsyncSession],
    wait_limit_seconds: int = 600,
    presence: ControllerPresence,
    auth_cache: ControllerAuthCache,
    clock: Callable[[], datetime],
    signal_bus: SignalBus,
    lease: ProcessLease,
    user_changes: UserChangePublisher,
    box_identity: BoxIdentity,
    workspace_allowed: Callable[[str], bool] = lambda _tenant_id: True,
    workspace_restricted: bool = False,
    telemetry: TelemetryService | None,
) -> Management:
    process_id = lease.process_id
    if signal_bus.process_id != process_id:
        raise ValueError(
            f"The signal bus speaks for process {signal_bus.process_id!r} and "
            f"the lease for {process_id!r}; one process has one name."
        )
    controllers = AgentControllerStore()
    definitions = AgentDefinitionStore()
    operations = AgentControllerOperationStore()
    processes = SwitchCoreProcessStore()
    presence.use_auth_cache(auth_cache)
    auth_cache.follow(signal_bus)
    signals = ControllerSignals(
        notifier=ControllerNotifier(),
        presence=presence,
        bus=signal_bus,
        session_factory=session_factory,
        controllers=controllers,
        operations=operations,
        definitions=definitions,
        rooms=RoomStore(),
        processes=processes,
        clock=clock,
        user_changes=user_changes,
    )
    ledger = ControllerConnectionLedger(
        process_id=process_id,
        session_factory=session_factory,
        controllers=controllers,
        clock=clock,
        announce=signals.connection_changed,
    )
    presence.use_ledger(ledger)
    service = ManagementService(
        settings=ManagementSettings(
            token_secret=token_secret,
            status_interval_seconds=status_interval_seconds,
            server_url=server_url,
            third_party_avatars=third_party_avatars,
            feature_flags=feature_flags,
            controller_release=controller_release,
            wait_limit_seconds=wait_limit_seconds,
        ),
        signals=signals,
        user_changes=user_changes,
        controllers=controllers,
        definitions=definitions,
        operations=operations,
        api_keys=ApiKeyStore(),
        agents=AgentStore(),
        processes=processes,
        presence=presence,
        box_identity=box_identity,
        clock=clock,
        telemetry=telemetry,
        session_factory=session_factory,
    )
    # Switch Cloud machines that run the controller enroll with codes it mints.
    set_cloud_enrollment(service)
    # A box start's first reply is timed from an agent's next message.
    pending_replies = PendingFirstReplies(session_factory)
    set_pending_replies(pending_replies)
    set_reply_observer(pending_replies.observe)
    authenticator = ManagementAuthenticator(
        session_factory=session_factory,
        controllers=controllers,
        token_secret=token_secret,
        presence=presence,
        auth_cache=auth_cache,
        workspace_allowed=workspace_allowed,
        workspace_restricted=workspace_restricted,
    )
    return Management(
        service=service,
        authenticator=authenticator,
        agent_operations=ManagementAgentOperations(
            service=service, session_factory=session_factory
        ),
        session_factory=session_factory,
        lease=lease,
        ledger=ledger,
    )


def mount_gateway_routes(gateway_app: FastAPI) -> None:
    """Every route agent management adds to the gateway.

    The one place they are mounted: `Management.install` calls it, and so does
    the end-to-end surface snapshot (`scripts/e2e_surface.py`), which is how a
    route added here reaches the coverage gate. Each answers only in a workspace
    agent management serves: `require_management_workspace` for the workspace
    routes, and per workspace for the organization's
    (`organization_devices._require_served`).
    """
    gateway_app.include_router(
        gateway_router,
        prefix=GATEWAY_PREFIX,
        dependencies=[Depends(require_management_workspace)],
    )
    gateway_app.include_router(
        gateway_box_router,
        prefix=GATEWAY_PREFIX,
        # The gate first: without a box cluster, absent before anything else.
        dependencies=[
            Depends(require_box_cluster_here),
            Depends(require_management_workspace),
        ],
    )
    gateway_app.include_router(organization_devices_router)


def _management_tenant_ids(path: str | None, boxes: bool) -> list[str] | None:
    """The workspaces agent management serves, from the hosted config's
    `management_tenant_ids`, or None for every workspace. It belongs to hosted
    agents, so without a box cluster it has no effect: said once at start, so
    an operator who set it isn't left expecting a restriction."""
    settings = load_hosted_settings(path)
    tenant_ids = None if settings is None else settings.management_tenant_ids
    if tenant_ids is not None and not boxes:
        logger.warning(
            "management_tenant_ids is set but no box cluster is configured; it has "
            "no effect"
        )
        return None
    return tenant_ids


def _box_identity(path: str | None, boxes: bool) -> BoxIdentity:
    """How a box proves its pod at enrollment, from the hosted config. With a
    box cluster and no issuer, no box is verified: said at start."""
    settings = load_hosted_settings(path)
    identity = BoxIdentity(
        issuer=None if settings is None else settings.box_identity_issuer,
        required_after=None
        if settings is None
        else settings.box_identity_required_after,
        keys_for=jwks_client,
    )
    if boxes and identity.issuer is None:
        logger.error(
            "box_identity_issuer is not set in the hosted controller config, so no "
            "box's pod identity can be verified: a box sending a proof is refused, "
            "and one without enrolls unverified, as before, %s.",
            "with no cutoff (box_identity_required_after) set"
            if identity.required_after is None
            else f"until {identity.required_after.isoformat()}, then not at all",
        )
    return identity


def create_management(
    config: SwitchConfig,
    session_factory: async_sessionmaker[AsyncSession],
    presence: ControllerPresence,
    signal_bus: SignalBus,
    lease: ProcessLease,
    user_changes: UserChangePublisher,
    *,
    box_cluster: bool,
    telemetry: TelemetryService | None,
) -> Management:
    if config.controller_token_secret is None:
        raise RuntimeError(
            "CONTROLLER_TOKEN_SECRET is not set; the config validator should have refused this"
        )
    tenant_ids = _management_tenant_ids(
        config.hosted_controller_config_path, box_cluster
    )
    return build_management(
        token_secret=config.controller_token_secret,
        status_interval_seconds=config.controller_status_interval_seconds,
        server_url=config.gateway_public_url,
        third_party_avatars=config.third_party_avatars_enabled,
        feature_flags=config.feature_flags,
        controller_release=config.controller_release,
        session_factory=session_factory,
        wait_limit_seconds=config.hosted_wait_limit_minutes * 60,
        presence=presence,
        # The agent API-key cache's bound: the longest a controller revoked
        # by any path that does not go through `ControllerPresence` could go
        # on authenticating.
        auth_cache=ControllerAuthCache(
            ttl_seconds=config.agent_auth_cache_ttl_seconds,
            max_entries=config.agent_auth_cache_max_entries,
            max_agents=config.controller_auth_cache_max_agents,
        ),
        clock=utc_now,
        signal_bus=signal_bus,
        lease=lease,
        user_changes=user_changes,
        box_identity=_box_identity(config.hosted_controller_config_path, box_cluster),
        workspace_allowed=partial(tenant_allowed, tenant_ids),
        workspace_restricted=tenant_ids is not None,
        telemetry=telemetry,
    )
