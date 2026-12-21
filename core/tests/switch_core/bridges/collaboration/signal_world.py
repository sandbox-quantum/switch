"""Two workspaces, the server's Signal daemon faked over HTTP, and the
official app's installer, link flow and upkeep wired to them on Postgres
under row-level security. Shared by the link-flow and upkeep tests."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.signal.adapter import SignalAdapter
from switch_core.bridges.collaboration.signal.config import SignalConnectionConfig
from switch_core.bridges.collaboration.signal.install import SignalInstaller
from switch_core.bridges.collaboration.signal.linking import SignalLinks
from switch_core.bridges.collaboration.signal.upkeep import SignalUpkeep
from switch_core.db.models import (
    Client,
    CollaborationBridge,
    MessagingInstall,
    MessagingLinkFlow,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.messaging_daemon_store import MessagingDaemonStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.messaging_link_flow_store import MessagingLinkFlowStore
from switch_core.db.stores.messaging_link_lease_store import MessagingLinkLeaseStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.keys import Keyring
from switch_core.outbound import OutboundPolicy
from tests.conftest import RLSHarness
from tests.ownership import SoleOwner

from .signal_fakes import FakeSignalCli

KEYRING = Keyring.parse("test:" + "s" * 40, legacy_secret=None)
PRIVATE = OutboundPolicy.parse("signal-cli.test,127.0.0.0/8")

ACI_A = "aaaaaaaa-1111-4111-8111-111111111111"
ACI_B = "bbbbbbbb-2222-4222-8222-222222222222"
ACI_C = "cccccccc-3333-4333-8333-333333333333"
ACI_D = "dddddddd-4444-4444-8444-444444444444"
NUMBER_A = "+15550100001"
NUMBER_B = "+15550100002"


def _claims(
    factory: async_sessionmaker[AsyncSession],
) -> CollaborationBridgeLifecycleService:
    """The real lifecycle, with Signal registered, for its claim checks."""
    service = CollaborationBridgeLifecycleService(
        bridge_store=CollaborationBridgeStore(),
        external_user_store=MagicMock(),
        bridge_message_map_store=MagicMock(),
        room_store=RoomStore(),
        agent_store=MagicMock(),
        client_store=ClientStore(),
        client_lifecycle=MagicMock(),
        room_service=MagicMock(),
        provisioning=MagicMock(),
        session_factory=factory,
        config=MagicMock(),
        client_factory=MagicMock(),
        session_activity_listener=MagicMock(),
        session_activity_service=MagicMock(),
        connections=MagicMock(),
        ownership=SoleOwner(),
        cursor_writer=SoleOwner.cursor_writer(factory),
    )
    service.register_adapter("signal", SignalAdapter, SignalConnectionConfig)
    return service


class FakeLifecycle:
    """Registers real bridge rows on a plain session, as the real lifecycle
    does, letting the tenant bound around the call decide where each lands;
    restarts and removes are recorded. With `register_gate` set, a register
    waits for it, having set `registering`. Claims are checked by the real
    lifecycle, against every workspace's stored connections."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory
        self._claims = _claims(factory)
        self.registered: list[dict[str, Any]] = []
        self.restarted: list[str] = []
        self.removed: list[str] = []
        self.fail_next: Exception | None = None
        self.register_gate: asyncio.Event | None = None
        self.registering = asyncio.Event()

    async def register(self, **kwargs: Any) -> CollaborationBridge:
        if self.fail_next is not None:
            failure, self.fail_next = self.fail_next, None
            raise failure
        self.registering.set()
        if self.register_gate is not None:
            await self.register_gate.wait()
        self.registered.append(kwargs)
        async with self._factory() as session:
            client = Client(
                transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
                display_name=str(kwargs["display_name"]),
                type="collaboration_bridge",
            )
            session.add(client)
            await session.flush()
            bridge = CollaborationBridge(
                type=str(kwargs["bridge_type"]),
                display_name=str(kwargs["display_name"]),
                connection_config=dict(kwargs["connection_config"]),
                client_id=client.id,
                status="active",
            )
            session.add(bridge)
            await session.flush()
            bridge_id = bridge.id
            await session.commit()
        return CollaborationBridge(id=bridge_id)

    async def restart(self, bridge_id: str) -> None:
        self.restarted.append(bridge_id)

    async def reject_held_claims(
        self,
        bridge_type: str,
        *,
        wanted_resource: str | None,
        wanted_workspace: str | None,
        exclude_bridge_id: str | None,
    ) -> None:
        await self._claims.reject_held_claims(
            bridge_type,
            wanted_resource=wanted_resource,
            wanted_workspace=wanted_workspace,
            exclude_bridge_id=exclude_bridge_id,
        )

    def is_connected(self, bridge_id: str) -> bool:
        return True

    async def remove(self, bridge_id: str) -> None:
        self.removed.append(bridge_id)
        async with self._factory() as session:
            bridge = await session.get(CollaborationBridge, bridge_id)
            if bridge is not None:
                await session.delete(bridge)
                await session.commit()


@dataclass
class World:
    harness: RLSHarness
    fake: FakeSignalCli
    tenant_a: str
    tenant_b: str
    admin_a: str
    admin_b: str
    lifecycle: FakeLifecycle
    installer: SignalInstaller
    links: SignalLinks
    upkeep: SignalUpkeep
    installs: MessagingInstallStore = field(default_factory=MessagingInstallStore)
    flows: MessagingLinkFlowStore = field(default_factory=MessagingLinkFlowStore)
    leases: MessagingLinkLeaseStore = field(default_factory=MessagingLinkLeaseStore)
    daemon_accounts: MessagingDaemonStore = field(default_factory=MessagingDaemonStore)

    @property
    def factory(self) -> async_sessionmaker[AsyncSession]:
        return self.harness.restricted

    def links_for(self, holder: str, *, server_daemon: bool = True) -> SignalLinks:
        """Another process's link flow, on the same database and daemon; or,
        without `server_daemon`, a server's that runs no daemon of its own."""
        return SignalLinks(
            installer=self.installer if server_daemon else None,
            session_factory=self.factory,
            flows=self.flows,
            leases=self.leases,
            daemon_accounts=self.daemon_accounts,
            installs=self.installs,
            bridges=CollaborationBridgeStore(),
            lifecycle=self.lifecycle,  # type: ignore[arg-type]
            outbound_policy=PRIVATE,
            holder=holder,
        )

    async def settle(self, links: SignalLinks | None = None) -> None:
        """Wait for every link the flow is waiting on to end."""
        tasks = list((links or self.links)._tasks)
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    async def flow(self, tenant_id: str, flow_id: str) -> MessagingLinkFlow:
        async with tenant_session(self.factory, tenant_id) as session:
            flow = await self.flows.get(session, flow_id)
            assert flow is not None
            return flow

    async def active_installs(self, tenant_id: str) -> list[MessagingInstall]:
        async with tenant_session(self.factory, tenant_id) as session:
            return await self.installs.list_active(session, platform="signal")

    async def install_row(self, tenant_id: str, install_id: str) -> MessagingInstall:
        async with tenant_session(self.factory, tenant_id) as session:
            return await self.installs.get(session, install_id=install_id)

    async def bridge(self, tenant_id: str, bridge_id: str) -> CollaborationBridge:
        async with tenant_session(self.factory, tenant_id) as session:
            bridge = await session.get(CollaborationBridge, bridge_id)
            assert bridge is not None
            return bridge

    async def lease(self) -> Any:
        async with self.factory() as session:
            return await self.leases.get(session, "server")

    async def install(
        self, tenant_id: str, aci: str, *, user_id: str, bridge_id: str | None = None
    ) -> str:
        """An official install of `aci` in `tenant_id`, as a link leaves one."""
        async with tenant_session(self.factory, tenant_id) as session:
            install = await self.installs.record_install(
                session,
                platform="signal",
                external_workspace_id=aci,
                encrypted_bot_token=None,
                scopes="",
                platform_data={},
                user_id=user_id,
            )
            if bridge_id is not None:
                await self.installs.attach_bridge(
                    session, install_id=install.id, bridge_id=bridge_id
                )
            install_id = install.id
            await session.commit()
        return install_id

    async def ended_flow(
        self,
        tenant_id: str,
        aci: str | None,
        *,
        user_id: str,
        mode: str = "official",
        status: str = "failed",
        ago: timedelta = timedelta(hours=2),
    ) -> str:
        """A flow that linked `aci` and ended `ago`, written as the flow
        store writes one and then dated back."""
        flow_id = str(uuid.uuid4())
        async with tenant_session(self.factory, tenant_id) as session:
            await self.flows.create_pending(
                session,
                flow_id=flow_id,
                platform="signal",
                mode=mode,  # type: ignore[arg-type]
                created_by_user_id=user_id,
                ttl=timedelta(seconds=90),
            )
            if aci is not None:
                await self.flows.set_account(
                    session, flow_id, account_aci=aci, account_number=None
                )
            if status == "failed":
                await self.flows.fail(session, flow_id, error="refused")
            elif status == "cancelled":
                await self.flows.cancel(session, flow_id)
            elif status == "expired":
                await self.flows.expire(session, flow_id)
            elif status == "linked":
                await self.flows.mark_linked(session, flow_id)
            await session.commit()
        await self.date_flow(flow_id, ago)
        return flow_id

    async def date_flow(self, flow_id: str, ago: timedelta) -> None:
        """Move every time on a flow back by `ago`, as the owner."""
        async with self.harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.id == flow_id)
                .values(
                    created_at=MessagingLinkFlow.created_at - ago,
                    updated_at=MessagingLinkFlow.updated_at - ago,
                    heartbeat_at=MessagingLinkFlow.heartbeat_at - ago,
                    expires_at=MessagingLinkFlow.expires_at - ago,
                )
            )
            await session.commit()

    async def keep_waiting(self, flow_id: str) -> None:
        """A flow its process is still waiting on: beating, and not past
        its expiry, however long ago it last changed."""
        async with self.harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.id == flow_id)
                .values(
                    heartbeat_at=func.now(),
                    expires_at=func.now() + timedelta(seconds=60),
                )
            )
            await session.commit()

    async def shared_bridge(
        self,
        tenant_id: str,
        aci: str,
        *,
        issued_at: datetime,
        confirmed: bool,
    ) -> str:
        """A bridge on the official app whose adapter saved a confirmation
        code issued at `issued_at`."""
        async with self.harness.owner() as session:
            client = Client(
                transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
                display_name="Signal",
                type="collaboration_bridge",
                tenant_id=tenant_id,
            )
            session.add(client)
            await session.flush()
            bridge = CollaborationBridge(
                tenant_id=tenant_id,
                type="signal",
                display_name="Signal",
                connection_config={
                    "event_delivery": "shared",
                    "account": aci,
                    "number": None,
                },
                client_id=client.id,
                status="active",
                adapter_state={
                    "confirmation": {
                        "code": "123456",
                        "account": aci,
                        "issued_at": issued_at.isoformat(),
                        "confirmed_at": issued_at.isoformat() if confirmed else None,
                    }
                },
            )
            session.add(bridge)
            await session.commit()
            return bridge.id

    async def own_bridge(
        self, tenant_id: str, *, account: str, daemon_url: str, secret: str | None
    ) -> str:
        """A connection to a daemon the workspace runs, as the form makes one,
        confirmed from its phone."""
        async with self.harness.owner() as session:
            client = Client(
                transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
                display_name="Signal",
                type="collaboration_bridge",
                tenant_id=tenant_id,
            )
            session.add(client)
            await session.flush()
            bridge = CollaborationBridge(
                tenant_id=tenant_id,
                type="signal",
                display_name="Team Signal",
                connection_config={
                    "event_delivery": "own_connection",
                    "daemon_url": daemon_url,
                    "daemon_secret": secret,
                    "account": account,
                },
                client_id=client.id,
                status="active",
            )
            session.add(bridge)
            await session.commit()
            return bridge.id

    async def flows_of(self, tenant_id: str) -> list[MessagingLinkFlow]:
        async with tenant_session(self.factory, tenant_id) as session:
            return list(
                await session.scalars(
                    select(MessagingLinkFlow).order_by(MessagingLinkFlow.created_at)
                )
            )


async def make_world(harness: RLSHarness, fake: FakeSignalCli) -> World:
    suffix = uuid.uuid4().hex[:8]
    tenant_a, tenant_b = str(uuid.uuid4()), str(uuid.uuid4())
    async with harness.owner() as session:
        for tenant_id in (tenant_a, tenant_b):
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        admins = {}
        for label, tenant_id in (("admin-a", tenant_a), ("admin-b", tenant_b)):
            user = User(name=label, email=f"{label}-{suffix}@example.test", role="user")
            session.add(user)
            await session.flush()
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="admin")
            )
            admins[label] = user.id
        await session.commit()
    lifecycle = FakeLifecycle(harness.restricted)
    installs = MessagingInstallStore()
    flows = MessagingLinkFlowStore()
    leases = MessagingLinkLeaseStore()
    daemon_accounts = MessagingDaemonStore()
    installer = SignalInstaller(
        daemon=fake.daemon(), session_factory=harness.restricted, installs=installs
    )
    links = SignalLinks(
        installer=installer,
        session_factory=harness.restricted,
        flows=flows,
        leases=leases,
        daemon_accounts=daemon_accounts,
        installs=installs,
        bridges=CollaborationBridgeStore(),
        lifecycle=lifecycle,  # type: ignore[arg-type]
        outbound_policy=PRIVATE,
        holder="process-1",
    )
    upkeep = SignalUpkeep(
        daemon=installer.daemon,
        session_factory=harness.restricted,
        installs=installs,
        flows=flows,
        leases=leases,
        accounts=daemon_accounts,
    )
    return World(
        harness=harness,
        fake=fake,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        admin_a=admins["admin-a"],
        admin_b=admins["admin-b"],
        lifecycle=lifecycle,
        installer=installer,
        links=links,
        upkeep=upkeep,
        installs=installs,
        flows=flows,
        leases=leases,
        daemon_accounts=daemon_accounts,
    )
