"""A bridge runs under its own tenant, whoever started it (CHOO-2623).

The rule these pin: **nothing is ambient.** A bridge is started from two
places — boot, with no tenant bound, and an HTTP request that edited its
config, with the *requesting operator's* tenant bound — and an `asyncio.Task`
snapshots the contextvars of whoever created it. So the tenant a bridge acts
under must never be the one that happened to be bound when its task was made.

`start` reads the bridge's own row unscoped to learn its tenant, hands that
value to the task, and the task unbinds before doing anything. Each unit of
work then binds the tenant it derived from a row: the bridge's for the
bridge's own startup, the room's for anything room-scoped. `start_all` binds
nothing at all, because there is nothing left for it to bind.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import AgentIdentity, PlatformAdapter
from switch_core.bridges.collaboration.inbound_limits import DEFAULT_INBOUND_LIMITS
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import BridgeConnectionConfig
from switch_core.bridges.collaboration.signal import daemon as signal_daemon_module
from switch_core.bridges.collaboration.signal.adapter import (
    AccountHolder,
    SignalAdapter,
    SignalConnectionConfig,
)
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    ClientRoom,
    CollaborationBridge,
    Room,
    Tenant,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.keys import Keyring
from switch_core.tenant_context import current_tenant_id, tenant_scope
from tests.conftest import RLSHarness
from tests.ownership import SoleOwner

from .signal_fakes import FakeSignalCli


async def _boot(service: CollaborationBridgeLifecycleService) -> None:
    """Start every bridge as `main` does at boot: each is wanted, the bridges
    this process holds start with the ownership's first balance, and the rest
    start quietly after it."""
    await service.start_all()
    await service._owned.settle()
    await service.start_quiet_copies()


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    callback_port: int = 0,
) -> CollaborationBridgeLifecycleService:
    config = MagicMock()
    config.gateway_public_url = "https://gw.example"
    config.collaboration_callback_host = "127.0.0.1"
    config.collaboration_callback_port = callback_port
    config.keyring = Keyring.parse("test:" + "x" * 40, legacy_secret=None)
    config.bridge_inbound_files_max = DEFAULT_INBOUND_LIMITS.files_per_message
    config.bridge_inbound_downloads_max = DEFAULT_INBOUND_LIMITS.downloads_at_once
    config.bridge_people_max = None
    config.bridge_auto_rooms_max = None
    return CollaborationBridgeLifecycleService(
        bridge_store=CollaborationBridgeStore(),
        external_user_store=MagicMock(),
        bridge_message_map_store=MagicMock(),
        room_store=RoomStore(),
        agent_store=MagicMock(),
        client_store=ClientStore(),
        client_lifecycle=MagicMock(),
        room_service=MagicMock(),
        provisioning=MagicMock(),
        session_factory=session_factory,
        config=config,
        client_factory=MagicMock(),
        session_activity_listener=MagicMock(),
        session_activity_service=MagicMock(),
        connections=MagicMock(),
        ownership=SoleOwner(),
        cursor_writer=SoleOwner.cursor_writer(session_factory),
    )


class _StubAdapter(PlatformAdapter):
    """Concrete only so `start` can build one; no platform call is made."""

    display_name: ClassVar[str] = "Stub"

    def __init__(self, *, config: Any) -> None:
        self._config = config

    async def start(self, *a: Any, **k: Any) -> Any: ...
    async def stop(self, *a: Any, **k: Any) -> Any: ...
    async def send_message(self, *a: Any, **k: Any) -> Any: ...
    async def send_typing(self, *a: Any, **k: Any) -> Any: ...
    async def update_message(self, *a: Any, **k: Any) -> Any: ...
    async def delete_message(self, *a: Any, **k: Any) -> Any: ...
    async def create_channel(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_type(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_agent_names(self, *a: Any, **k: Any) -> Any: ...
    async def add_agents_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def add_users_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def create_agent_identity(self, agent: AgentIdentity) -> None: ...
    async def remove_agent_identity(self, agent: AgentIdentity) -> None: ...
    def translate_inbound(self, *a: Any, **k: Any) -> Any: ...
    def _render_outbound(self, *a: Any, **k: Any) -> Any: ...


class _StubConfig(BridgeConnectionConfig):
    pass


async def _make_tenant(session: AsyncSession, tenant_id: str) -> None:
    session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
    await session.flush()


async def _make_bridge(session: AsyncSession, *, tenant_id: str) -> tuple[str, str]:
    """A bridge row and its client, in `tenant_id`. Returns (bridge, client)."""
    client = Client(
        tenant_id=tenant_id,
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        tenant_id=tenant_id,
        type="mattermost",
        display_name="MM",
        client_id=client.id,
        status="active",
    )
    session.add(bridge)
    await session.flush()
    return bridge.id, client.id


@pytest.mark.no_ambient_tenant
async def test_start_all_binds_nothing_around_starting_a_bridge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The enumeration is unscoped and stays that way. Binding a tenant here
    would only choose what each bridge's task snapshots, which is exactly the
    dependency the design removed — `start` derives the tenant from the row."""
    tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
    tenant_b = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant_a)
        await _make_tenant(session, tenant_b)
        bridge_a, _ = await _make_bridge(session, tenant_id=tenant_a)
        bridge_b, _ = await _make_bridge(session, tenant_id=tenant_b)
        await session.commit()

    service = _service(session_factory)
    seen: dict[str, str | None] = {}

    async def _fake_start(bridge_id: str) -> None:
        seen[bridge_id] = current_tenant_id()

    service.start = _fake_start  # type: ignore[method-assign]

    assert current_tenant_id() is None
    await _boot(service)
    assert current_tenant_id() is None

    assert seen == {bridge_a: None, bridge_b: None}


@pytest.mark.no_ambient_tenant
async def test_a_failing_bridge_leaves_nothing_bound_for_the_next_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """start_all logs and continues past a bridge that fails to start; that
    must not leave the loop in a different state than it began in."""
    tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
    tenant_b = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant_a)
        await _make_tenant(session, tenant_b)
        bridge_a, _ = await _make_bridge(session, tenant_id=tenant_a)
        bridge_b, _ = await _make_bridge(session, tenant_id=tenant_b)
        await session.commit()

    service = _service(session_factory)
    seen: dict[str, str | None] = {}

    async def _fake_start(bridge_id: str) -> None:
        seen[bridge_id] = current_tenant_id()
        if bridge_id == bridge_a:
            raise RuntimeError("boom")

    service.start = _fake_start  # type: ignore[method-assign]

    await _boot(service)

    assert seen == {bridge_a: None, bridge_b: None}
    assert current_tenant_id() is None


async def test_start_hands_the_task_the_bridges_tenant_not_the_callers(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The restart path (`gateway/collaborations.py` edits a connection and
    calls `restart`) reaches `start` with the requesting operator's tenant
    bound. The tenant the bridge is then run under has to come off the bridge
    row, not out of the request."""
    bridge_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    caller_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, bridge_tenant)
        await _make_tenant(session, caller_tenant)
        bridge_id, _ = await _make_bridge(session, tenant_id=bridge_tenant)
        await session.commit()

    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    handed: list[str] = []

    async def _fake_run(bridge_id: str, tenant_id: str, *_: object) -> None:
        handed.append(tenant_id)

    service._run_bridge = _fake_run  # type: ignore[method-assign]

    with tenant_scope(caller_tenant):
        await service.start(bridge_id)
        # `start` spawns the task and returns; let it reach its first line.
        await asyncio.sleep(0)

    await service.stop(bridge_id)

    assert handed == [bridge_tenant]


async def test_the_bridge_task_unbinds_and_then_binds_per_unit_of_work(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The task body itself, created from a foreign tenant's context.

    Three things at once, because they are one rule: the membership rows the
    bridge records land in the bridge's tenant (not the creator's, which the
    composite foreign keys would reject outright); the bridge's own startup
    sees nothing bound, so anything it does has to bind for itself; and the
    client loop that runs until shutdown sees nothing bound either, leaving
    each delivery to bind the room it is for.
    """
    bridge_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    caller_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, bridge_tenant)
        await _make_tenant(session, caller_tenant)
        bridge_id, client_id = await _make_bridge(session, tenant_id=bridge_tenant)
        room = Room(
            tenant_id=bridge_tenant,
            transport_room_id=f"!room-{uuid.uuid4().hex[:8]}:test",
            name="a bridged room",
            description="",
            bridge_id=bridge_id,
            external_channel_id="C1",
        )
        session.add(room)
        await session.commit()
        room_id = room.id

    service = _service(session_factory)
    seen: dict[str, str | None] = {}

    class _Core:
        async def start(self) -> None:
            seen["core"] = current_tenant_id()

    class _Client:
        client_id = ""

        async def start(self, progress: object) -> None:
            seen["client"] = current_tenant_id()

    workspace_consumer = _Client()
    workspace_consumer.client_id = client_id

    # What `start` leaves for the task: the workspace consumer, and the
    # cursors it reads its rooms under.
    service._workspace_consumers[bridge_id] = workspace_consumer  # type: ignore[assignment]
    service._workspace_cursors[bridge_id] = MagicMock()
    leaked: list[str | None] = []
    with tenant_scope(caller_tenant):
        await service._run_bridge(
            bridge_id,
            bridge_tenant,
            _Core(),  # type: ignore[arg-type]
            workspace_consumer,  # type: ignore[arg-type]
        )
        leaked.append(current_tenant_id())

    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(ClientRoom.tenant_id).where(ClientRoom.room_id == room_id)
                )
            )
            .scalars()
            .all()
        )

    assert rows == [bridge_tenant], (
        "the bridge recorded its membership under the tenant of whoever "
        "started it rather than its own"
    )
    assert seen == {"core": None, "client": None}
    assert leaked == [caller_tenant], (
        "the task's unbinding escaped it and cleared its creator's context"
    )


async def test_a_host_resource_conflict_is_looked_for_across_every_tenant(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two tenants cannot share a Teams listen port or a Slack workspace: the
    resource belongs to the host and the platform, not to a tenant. So the
    check that refuses the second claimant has to see the first even when it
    belongs to someone else — narrowing it to the caller's tenant would make
    it miss precisely the case it exists for.

    Under row-level security an unscoped read is not available — it is
    exactly the state `require_tenant_id()` raises on — so seeing every
    tenant's bridges takes `all_tenant_ids()` (the exemption in
    `db/tenant_lookup.py`) plus one ordinary *scoped* `get_all` per tenant.
    The conflict itself is asserted, and so is what each of those reads was
    bound to: one call per tenant that exists — tenant zero seeded by the
    test schema, plus the incumbent and the newcomer created here — each
    bound to that tenant rather than to the caller's. The incumbent and the
    newcomer are both inserted inside one transaction, so `now()` — and so
    `all_tenant_ids`' `ORDER BY created_at` — ties between them; which of the
    two is visited first is not the property under test, only that every
    tenant is visited exactly once, each under its own binding, and never
    under the caller's tenant alone or left unbound.

    `test_a_tenant_scoped_read_of_the_same_data_would_have_missed_the_conflict`
    below runs the identical two-bridge fixture through the row-level-security
    policies (`rls_harness`, a role they actually apply to) and shows a read
    scoped to only the newcomer's tenant does not see the incumbent's row —
    the failure this loop over every tenant exists to avoid.
    """
    incumbent_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    newcomer_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, incumbent_tenant)
        await _make_tenant(session, newcomer_tenant)
        client = Client(
            tenant_id=incumbent_tenant,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        session.add(
            CollaborationBridge(
                tenant_id=incumbent_tenant,
                type="teams",
                display_name="Their Teams",
                client_id=client.id,
                status="active",
                connection_config={"listen_port": 3979},
            )
        )
        await session.commit()

    class _PortHoldingAdapter(_StubAdapter):
        @staticmethod
        def exclusive_resource(config: dict[str, Any]) -> str | None:
            port = config.get("listen_port")
            return f"port:{port}" if port else None

    seen: list[str | None] = []
    original = CollaborationBridgeStore.get_all

    async def _spy(self, session):  # type: ignore[no-untyped-def]
        seen.append(current_tenant_id())
        return await original(self, session)

    monkeypatch.setattr(CollaborationBridgeStore, "get_all", _spy)

    service = _service(session_factory)
    service.register_adapter("teams", _PortHoldingAdapter, _StubConfig)

    with tenant_scope(newcomer_tenant):
        with pytest.raises(ValueError, match="port:3979 is already claimed"):
            await service.reject_claim_conflict("teams", {"listen_port": 3979})

    assert sorted(seen) == sorted(
        [TENANT_ZERO_ID, incumbent_tenant, newcomer_tenant]
    ), (
        "the conflict check must read the stored bridges tenant by tenant, "
        "each scoped to the tenant being read rather than to the caller's — "
        "a read scoped only to the newcomer's tenant would not have seen "
        "the incumbent and would have let both claim the port"
    )


async def test_a_tenant_scoped_read_of_the_same_data_would_have_missed_the_conflict(
    rls_harness: RLSHarness,
) -> None:
    """The row-visibility half of the test above, made real: the same
    incumbent bridge, read through `CollaborationBridgeStore.get_all` — the
    exact method `reject_claim_conflict` calls — but scoped to the
    newcomer's tenant instead of left unscoped. It comes back empty, which is
    what would have let a second Teams listener claim the same port undetected
    had the application code above been scoped instead of deliberately
    unscoped.
    """
    incumbent_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    newcomer_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with rls_harness.owner() as session:
        await _make_tenant(session, incumbent_tenant)
        await _make_tenant(session, newcomer_tenant)
        client = Client(
            tenant_id=incumbent_tenant,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        session.add(
            CollaborationBridge(
                tenant_id=incumbent_tenant,
                type="teams",
                display_name="Their Teams",
                client_id=client.id,
                status="active",
                connection_config={"listen_port": 3979},
            )
        )
        await session.commit()

    async with tenant_session(rls_harness.restricted, newcomer_tenant) as session:
        bridges = await CollaborationBridgeStore().get_all(session)

    assert bridges == [], (
        "a read scoped to the newcomer's tenant still saw the incumbent's "
        "bridge — row-level security should have hidden it, which is what "
        "the application code avoids by calling get_all unscoped"
    )


class _PortHoldingAdapter(_StubAdapter):
    @staticmethod
    def exclusive_resource(config: dict[str, Any]) -> str | None:
        port = config.get("listen_port")
        return f"port:{port}" if port else None


async def test_a_same_tenant_conflict_names_the_incumbent_bridge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The exclusivity check still has to be *actionable* for the ordinary
    case: an operator who registers a second Teams bridge on a port their own
    first one already holds needs to be told which of their own bridges to
    delete or move. They can already see its name on their own bridge list, so
    naming it here discloses nothing they could not already read."""
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        client = Client(
            tenant_id=tenant,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        session.add(
            CollaborationBridge(
                tenant_id=tenant,
                type="teams",
                display_name="Our Existing Teams",
                client_id=client.id,
                status="active",
                connection_config={"listen_port": 3979},
            )
        )
        await session.commit()

    service = _service(session_factory)
    service.register_adapter("teams", _PortHoldingAdapter, _StubConfig)

    with tenant_scope(tenant):
        with pytest.raises(ValueError) as excinfo:
            await service.reject_claim_conflict("teams", {"listen_port": 3979})

    assert "Our Existing Teams" in str(excinfo.value)


async def test_a_cross_tenant_conflict_does_not_name_the_incumbent_or_its_tenant(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The other half of finding CHOO-2623's cross-tenant disclosure: refusing
    the conflict is still required (two tenants cannot share a Teams port or a
    Slack workspace), but the message reaching an unrelated tenant must not
    leak who holds the resource or that they exist on this instance at all.
    `wanted` (`port:3979`) is not itself a disclosure — it is an echo of the
    connection_config the caller just submitted — but the incumbent's display
    name and tenant id must appear nowhere in the raised message.
    """
    incumbent_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    newcomer_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, incumbent_tenant)
        await _make_tenant(session, newcomer_tenant)
        client = Client(
            tenant_id=incumbent_tenant,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="Their Secret Teams",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        session.add(
            CollaborationBridge(
                tenant_id=incumbent_tenant,
                type="teams",
                display_name="Their Secret Teams",
                client_id=client.id,
                status="active",
                connection_config={"listen_port": 3979},
            )
        )
        await session.commit()

    service = _service(session_factory)
    service.register_adapter("teams", _PortHoldingAdapter, _StubConfig)

    with tenant_scope(newcomer_tenant):
        with pytest.raises(ValueError) as excinfo:
            await service.reject_claim_conflict("teams", {"listen_port": 3979})

    message = str(excinfo.value)
    assert "Their Secret Teams" not in message
    assert incumbent_tenant not in message
    assert "already claimed" in message


@pytest.mark.no_ambient_tenant
async def test_a_conflict_with_nothing_bound_fails_closed_to_the_non_disclosing_message(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A call reached with no tenant bound at all (no request behind it, if
    one ever exists) must not be treated as though it were the incumbent's own
    tenant purely because `None == None` would otherwise compare equal to an
    unset `tenant_id` — there is no such column, but the principle is the
    same one `exclude_bridge_id`'s own None-guard states a few lines above:
    an absent value must not accidentally satisfy a check meant to require a
    real match. Nothing bound must get the same refusal an unrelated tenant
    gets, not the same one the incumbent's own tenant gets.
    """
    incumbent_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, incumbent_tenant)
        client = Client(
            tenant_id=incumbent_tenant,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="Their Secret Teams",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        session.add(
            CollaborationBridge(
                tenant_id=incumbent_tenant,
                type="teams",
                display_name="Their Secret Teams",
                client_id=client.id,
                status="active",
                connection_config={"listen_port": 3979},
            )
        )
        await session.commit()

    service = _service(session_factory)
    service.register_adapter("teams", _PortHoldingAdapter, _StubConfig)

    assert current_tenant_id() is None
    with pytest.raises(ValueError) as excinfo:
        await service.reject_claim_conflict("teams", {"listen_port": 3979})

    message = str(excinfo.value)
    assert "Their Secret Teams" not in message
    assert incumbent_tenant not in message
    assert "already claimed" in message


class _RunningBridge:
    def __init__(self, tenant_id: str, adapter: Any = None) -> None:
        self.tenant_id = tenant_id
        self.adapter = adapter
        self.forgotten: list[tuple[str, str]] = []

    async def forget_human(self, external_user_id: str, transport_user_id: str) -> None:
        self.forgotten.append((external_user_id, transport_user_id))


@pytest.mark.no_ambient_tenant
def test_get_hands_a_running_bridge_only_to_its_own_tenant(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    svc = _service(session_factory)
    bridge = _RunningBridge("tenant-a")
    svc._bridges["bridge-a"] = bridge  # type: ignore[assignment]

    with tenant_scope("tenant-a"):
        assert svc.get("bridge-a") is bridge
    with tenant_scope("tenant-b"):
        assert svc.get("bridge-a") is None
    assert svc.get("bridge-a") is bridge
    assert svc.get("bridge-missing") is None


@pytest.mark.no_ambient_tenant
async def test_get_adapter_hands_a_running_adapter_only_to_its_own_tenant() -> None:
    svc = _service(MagicMock())
    adapter = MagicMock()
    adapter.account_search_hint.return_value = "tenant-a custom hint"
    bridge = _RunningBridge("tenant-a", adapter=adapter)
    svc._bridges["bridge-a"] = bridge  # type: ignore[assignment]

    with tenant_scope("tenant-a"):
        assert svc.get_adapter("bridge-a") is adapter
        assert (
            svc.directory_search_hint("bridge-a", "mattermost")
            == "tenant-a custom hint"
        )
    with tenant_scope("tenant-b"):
        assert svc.get_adapter("bridge-a") is None
        assert (
            svc.directory_search_hint("bridge-a", "mattermost")
            == PlatformAdapter.directory_search_hint
        )
        with pytest.raises(ValueError, match="Bridge not found"):
            await svc.forget_human("bridge-a", "ext-1", "@u:test")
        assert bridge.forgotten == []
    assert svc.get_adapter("bridge-a") is adapter
    assert svc.get_adapter("bridge-missing") is None
    with tenant_scope("tenant-a"):
        await svc.forget_human("bridge-a", "ext-1", "@u:test")
        assert bridge.forgotten == [("ext-1", "@u:test")]


SIGNAL_ACCOUNT = "0b6c1a52-1d3c-4f0e-9a51-6f1b2a3c4d5e"
SIGNAL_PERSON = "aaaaaaaa-1111-4111-8111-111111111111"


SHARED_SIGNAL_CONFIG: dict[str, object] = {
    "event_delivery": "shared",
    "account": SIGNAL_ACCOUNT,
    "number": None,
}


async def _signal_bridge(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    connection_config: dict[str, object],
) -> str:
    async with session_factory() as session:
        await _make_tenant(session, tenant_id)
        client = Client(
            tenant_id=tenant_id,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            tenant_id=tenant_id,
            type="signal",
            display_name="Signal",
            client_id=client.id,
            status="active",
            connection_config=connection_config,
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


def _attach_as_installer(
    fake: FakeSignalCli, holder: AccountHolder
) -> Callable[[PlatformAdapter], None]:
    """The installer's bridge-starting listener (`attach_if_shared`), on
    `fake`, with `holder` holding every account."""

    async def holder_of(tenant_id: str, account: str, bridge_id: str) -> AccountHolder:
        return holder

    def attach(adapter: PlatformAdapter) -> None:
        if isinstance(adapter, SignalAdapter) and adapter.on_server_daemon:
            adapter.attach_shared_connection(fake.daemon())
            adapter.set_install_check(holder_of)

    return attach


@pytest.mark.no_ambient_tenant
async def test_forget_human_reaches_the_platform_of_a_bridge_not_running_here(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An erasure may run where the bridge isn't running (its start failed,
    or it is starting): what the platform side keeps of the person is
    forgotten anyway, through an adapter built from the bridge's row and
    handed what a starting bridge is handed."""
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    bridge_id = await _signal_bridge(session_factory, tenant_id, SHARED_SIGNAL_CONFIG)
    fake = FakeSignalCli()
    fake.add_account(SIGNAL_ACCOUNT, None)
    svc = _service(session_factory)
    svc.register_adapter("signal", SignalAdapter, SignalConnectionConfig)
    svc.add_bridge_starting_listener(_attach_as_installer(fake, "this_connection"))

    with tenant_scope(tenant_id):
        await svc.forget_human(bridge_id, SIGNAL_PERSON, "@u:test")

    assert fake.sent("removeContact") == [
        {"recipient": SIGNAL_PERSON, "forget": True, "account": SIGNAL_ACCOUNT}
    ]


@pytest.mark.no_ambient_tenant
@pytest.mark.parametrize("holder", ["nobody", "another_connection"])
async def test_forget_human_leaves_an_account_the_bridge_no_longer_holds(
    session_factory: async_sessionmaker[AsyncSession], holder: AccountHolder
) -> None:
    """A bridge left over after its install ended, whose account was then
    deleted from the daemon or linked again into another workspace under
    the same ACI: erasing one of its people touches nothing on the account,
    which is no longer this workspace's, and is done."""
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    bridge_id = await _signal_bridge(session_factory, tenant_id, SHARED_SIGNAL_CONFIG)
    fake = FakeSignalCli()
    fake.add_account(SIGNAL_ACCOUNT, None)
    svc = _service(session_factory)
    svc.register_adapter("signal", SignalAdapter, SignalConnectionConfig)
    svc.add_bridge_starting_listener(_attach_as_installer(fake, holder))

    with tenant_scope(tenant_id):
        await svc.forget_human(bridge_id, SIGNAL_PERSON, "@u:test")

    assert fake.sent("removeContact") == []


@pytest.mark.no_ambient_tenant
async def test_forget_human_on_a_signal_connection_from_an_earlier_release(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An earlier release's Signal connection keyed people by phone number,
    on a daemon that was someone's own phone. Erasing one of them reaches
    no daemon and is done, and the number is in no log at any level."""
    phone = "+15551234567"
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    bridge_id = await _signal_bridge(
        session_factory,
        tenant_id,
        {
            "daemon_url": "http://127.0.0.1:8080",
            "account": "+15550100001",
            "allowed_senders": phone,
            "default_agent": "helper",
        },
    )
    fake = FakeSignalCli()
    monkeypatch.setattr(
        signal_daemon_module,
        "guarded_async_client",
        lambda policy, **kwargs: fake.client(**kwargs),
    )
    svc = _service(session_factory)
    svc.register_adapter("signal", SignalAdapter, SignalConnectionConfig)
    svc.add_bridge_starting_listener(_attach_as_installer(fake, "this_connection"))

    with tenant_scope(tenant_id), caplog.at_level(logging.DEBUG):
        await svc.forget_human(bridge_id, phone, "@u:test")
        await svc.forget_human(bridge_id, SIGNAL_PERSON, "@u:test")

    assert fake.calls == []
    assert phone.lstrip("+") not in caplog.text


@pytest.mark.no_ambient_tenant
async def test_forget_human_fails_loudly_when_the_platform_cannot_be_reached(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A process with no official Signal app of its own cannot reach the
    account: the erasure is told, never left to think it was done."""
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    bridge_id = await _signal_bridge(session_factory, tenant_id, SHARED_SIGNAL_CONFIG)
    svc = _service(session_factory)
    svc.register_adapter("signal", SignalAdapter, SignalConnectionConfig)

    with tenant_scope(tenant_id), pytest.raises(RuntimeError, match="not turned on"):
        await svc.forget_human(bridge_id, SIGNAL_PERSON, "@u:test")


@pytest.mark.no_ambient_tenant
async def test_forget_human_builds_nothing_for_a_platform_that_keeps_no_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant_id)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant_id)
        await session.commit()
    built: list[object] = []

    class _Watched(_StubAdapter):
        def __init__(self, *, config: Any) -> None:
            built.append(config)
            super().__init__(config=config)

    svc = _service(session_factory)
    svc.register_adapter("mattermost", _Watched, _StubConfig)

    with tenant_scope(tenant_id):
        await svc.forget_human(bridge_id, "ext-1", "@u:test")

    assert built == []


async def _bridge_of_type(
    session_factory: async_sessionmaker[AsyncSession], bridge_type: str
) -> tuple[str, str]:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant_id)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant_id)
        bridge = await session.get(CollaborationBridge, bridge_id)
        assert bridge is not None
        bridge.type = bridge_type
        await session.commit()
    return tenant_id, bridge_id


@pytest.mark.no_ambient_tenant
async def test_forget_human_is_done_for_a_platform_not_offered_that_keeps_no_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A Zulip connection left over from when the server offered Zulip
    never runs, and Zulip keeps nothing for Switch to forget: erasing one of
    its people is done, not refused."""
    tenant_id, bridge_id = await _bridge_of_type(session_factory, "zulip")
    svc = _service(session_factory)

    with tenant_scope(tenant_id):
        await svc.forget_human(bridge_id, "ext-1", "@u:test")


@pytest.mark.no_ambient_tenant
async def test_forget_human_fails_for_a_platform_not_offered_that_keeps_people(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A Signal connection on a server that no longer offers Signal: the
    account still knows the person, and nothing here can reach it."""
    tenant_id, bridge_id = await _bridge_of_type(session_factory, "signal")
    svc = _service(session_factory)

    with (
        tenant_scope(tenant_id),
        pytest.raises(RuntimeError, match="doesn't offer"),
    ):
        await svc.forget_human(bridge_id, SIGNAL_PERSON, "@u:test")


@pytest.mark.no_ambient_tenant
async def test_forget_human_off_the_bridge_never_logs_whom_it_forgets(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The platform id an erasure forgets can be a phone number (an older
    Signal connection keyed its people by theirs), so none of the ways a
    forget off the bridge goes puts it in the log or the error."""
    phone = "+15550001234"
    forgotten: list[str] = []

    class _Keeping(_StubAdapter):
        keeps_people_on_platform: ClassVar[bool] = True

        async def forget_person(self, external_user_id: str) -> None:
            forgotten.append(external_user_id)

    caplog.set_level("DEBUG")
    svc = _service(session_factory)
    svc.register_adapter("mattermost", _Keeping, _StubConfig)
    keeping_tenant, keeping = await _bridge_of_type(session_factory, "mattermost")
    zulip_tenant, zulip = await _bridge_of_type(session_factory, "zulip")
    signal_tenant, signal = await _bridge_of_type(session_factory, "signal")

    with tenant_scope(keeping_tenant):
        await svc.forget_human(keeping, phone, "@u:test")
        await svc.forget_human(str(uuid.uuid4()), phone, "@u:test")
    with tenant_scope(zulip_tenant):
        await svc.forget_human(zulip, phone, "@u:test")
    with tenant_scope(signal_tenant), pytest.raises(RuntimeError) as refused:
        await svc.forget_human(signal, phone, "@u:test")

    assert forgotten == [phone]
    assert phone not in caplog.text
    assert phone not in str(refused.value)


@pytest.mark.no_ambient_tenant
async def test_forget_human_fails_for_a_type_this_build_does_not_know(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id, bridge_id = await _bridge_of_type(session_factory, "carrierpigeon")
    svc = _service(session_factory)

    with (
        tenant_scope(tenant_id),
        pytest.raises(ValueError, match="Unknown bridge type"),
    ):
        await svc.forget_human(bridge_id, "ext-1", "@u:test")


@pytest.mark.no_ambient_tenant
async def test_register_scopes_session_and_bridge_to_tenant() -> None:
    session = MagicMock()
    session.__aenter__ = MagicMock()
    session.__aexit__ = MagicMock()

    seen_tenants: list[str | None] = []
    created_bridges: list[CollaborationBridge] = []

    async def _aenter() -> Any:
        seen_tenants.append(current_tenant_id())
        return session

    async def _aexit(*_: object) -> None:
        return None

    async def _commit() -> None:
        seen_tenants.append(current_tenant_id())

    session.__aenter__.side_effect = _aenter
    session.__aexit__.side_effect = _aexit
    session.commit = _commit

    factory = MagicMock(return_value=session)
    service = _service(factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)

    async def _create(
        sess: AsyncSession, bridge: CollaborationBridge
    ) -> CollaborationBridge:
        assert sess is session
        seen_tenants.append(current_tenant_id())
        created_bridges.append(bridge)
        return bridge

    async def _create_client(**_: Any) -> Client:
        return Client(
            id="client-a",
            tenant_id="tenant-a",
            transport_user_id="@bridge-a:test",
            display_name="bridge client",
            type="bridge",
        )

    async def _noop_start(bridge_id: str) -> None:
        return None

    service._bridge_store.create = _create  # type: ignore[method-assign,assignment]
    service._client_lifecycle.create_client = _create_client  # type: ignore[method-assign]
    service.start = _noop_start  # type: ignore[method-assign]

    assert current_tenant_id() is None
    bridge = await service.register(
        bridge_type="mattermost",
        display_name="Tenant A MM",
        connection_config={},
        channel_creation_enabled=False,
        preconfigured=False,
    )

    assert bridge.tenant_id == "tenant-a"
    assert created_bridges == [bridge]
    assert seen_tenants == ["tenant-a", "tenant-a", "tenant-a"]
    assert current_tenant_id() is None


@pytest.mark.no_ambient_tenant
async def test_register_uses_bound_tenant_when_client_has_none() -> None:
    session = MagicMock()
    seen_tenants: list[str | None] = []

    async def _aenter() -> Any:
        seen_tenants.append(current_tenant_id())
        return session

    async def _aexit(*_: object) -> None:
        return None

    async def _commit() -> None:
        seen_tenants.append(current_tenant_id())

    session.__aenter__ = MagicMock(side_effect=_aenter)
    session.__aexit__ = MagicMock(side_effect=_aexit)
    session.commit = _commit

    factory = MagicMock(return_value=session)
    service = _service(factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)

    async def _create(
        sess: AsyncSession, bridge: CollaborationBridge
    ) -> CollaborationBridge:
        assert sess is session
        seen_tenants.append(current_tenant_id())
        return bridge

    client_mock = MagicMock()
    client_mock.id = "client-b"

    async def _create_client(**_: Any) -> Any:
        return client_mock

    async def _noop_start(bridge_id: str) -> None:
        return None

    service._bridge_store.create = _create  # type: ignore[method-assign,assignment]
    service._client_lifecycle.create_client = _create_client  # type: ignore[method-assign]
    service.start = _noop_start  # type: ignore[method-assign]

    with tenant_scope("tenant-b"):
        bridge = await service.register(
            bridge_type="mattermost",
            display_name="Tenant B MM",
            connection_config={},
            channel_creation_enabled=False,
            preconfigured=False,
        )

    assert bridge.tenant_id == "tenant-b"
    assert seen_tenants == ["tenant-b", "tenant-b", "tenant-b"]
