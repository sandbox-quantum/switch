"""What `room_service.py`'s tenant bindings do, asked of Postgres (CHOO-2623).

`room_service.py` is the largest single piece of the tenant rework and it had
no test that could tell the rework from its absence. The proof was mechanical:
shadow the three names it imports for binding and enumeration —
`tenant_scope`, `tenant_session` and `all_tenant_ids` — with no-ops inside
that one module, and the wider suite still passed. This file is what changed
that: the same shadowing fails five of its own eight tests, because those
five each read a binding back off the database rather than off the service's
say-so.

This module is built so that experiment fails. Two things make that possible
where the rest of the suite could not:

**It asks the database, not the service.** Every binding assertion here reads
``current_setting('app.tenant_id')`` on the very session the service handed the
store — the value ``db/tenant_session.py``'s ``after_begin`` hook wrote, which
is what the policies compare and what every scoped write is filed under. An
assertion about rows cannot see a missing binding on this fixture's
connection, which is the tables' owner: Postgres exempts an owner from its own
policies, so a session that forgot its tenant reads and writes exactly as much
as one that remembered. The setting is the one thing that still differs. (The
deployment now runs as a restricted role the policies do apply to, and so does
the integration suite — but the unit suite still connects as the owner, so
this file has to be able to tell without them.)

**It uses two tenants.** Half of what these bindings are for only has an
observable effect once a second tenant owns something, which no other test in
the suite arranges.

`_TenantRecordingRoomStore` is a real `RoomStore` — the queries, the composite
foreign keys and the policies are all the production ones. It notes what
Postgres thought the tenant was, and delegates.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import Callable, Collection
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import room_service
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    ClientRoom,
    Room,
    RoomGroup,
    Tenant,
    TenantNotBoundError,
    User,
    require_tenant_id,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.room_service import (
    LinkedRoomSpec,
    RoomCreateConfig,
    RoomService,
    _in_bound_tenant,
)
from switch_core.tenant_context import current_tenant_id, tenant_scope
from tests.ownership import NeverOwned

pytestmark = pytest.mark.no_ambient_tenant

TENANT_B = "11111111-1111-1111-1111-111111111111"

_APP_TENANT = text("SELECT current_setting('app.tenant_id', true)")


class _TenantRecordingRoomStore(RoomStore):
    """A real `RoomStore` that records the tenant Postgres saw for each call.

    The setting is read on the session the service passed in, as its first
    statement, so it reports what `after_begin` stamped on that transaction.
    An unset `app.tenant_id` reads back as NULL on a fresh connection and as
    the empty string on a pooled one whose previous transaction released an
    `is_local` setting (see `db/rls_ddl.py`); both mean "nothing bound", so
    both are normalised to `None`.
    """

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    async def _note(self, method: str, session: AsyncSession) -> None:
        value = (await session.execute(_APP_TENANT)).scalar()
        self.seen.append((method, value or None))

    def tenants_for(self, method: str) -> list[str | None]:
        return [tenant for name, tenant in self.seen if name == method]

    async def get_all(
        self, session: AsyncSession, *, include_archived: bool = False
    ) -> list[Room]:
        await self._note("get_all", session)
        return await super().get_all(session, include_archived=include_archived)

    async def rooms_missing_clients(
        self,
        session: AsyncSession,
        tenant_id: str,
        system_client_ids: Collection[str],
    ) -> list[str]:
        await self._note("rooms_missing_clients", session)
        return await super().rooms_missing_clients(
            session, tenant_id, system_client_ids
        )

    async def get(self, session: AsyncSession, room_id: str) -> Room | None:
        await self._note("get", session)
        return await super().get(session, room_id)

    async def get_client_ids(self, session: AsyncSession, room_id: str) -> list[str]:
        await self._note("get_client_ids", session)
        return await super().get_client_ids(session, room_id)

    async def client_ids_by_room(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, list[str]]:
        await self._note("client_ids_by_room", session)
        return await super().client_ids_by_room(session, room_ids)

    async def add_client(
        self, session: AsyncSession, client_id: str, room_id: str
    ) -> None:
        await self._note("add_client", session)
        await super().add_client(session, client_id, room_id)

    async def add_agents(
        self,
        session: AsyncSession,
        room_id: str,
        agent_ids: list[str],
        *,
        join_event_listeners: set[str] | None = None,
    ) -> list[str]:
        await self._note("add_agents", session)
        return await super().add_agents(
            session, room_id, agent_ids, join_event_listeners=join_event_listeners
        )

    async def set_archived(
        self, session: AsyncSession, room_id: str, archived: bool
    ) -> None:
        await self._note("set_archived", session)
        await super().set_archived(session, room_id, archived)


class _FakeProvisioning:
    """Provisioning, which room_service calls with no session open."""

    def __init__(self, *, fail_for: set[str] | None = None) -> None:
        self.invited: list[tuple[str, str]] = []
        self._fail_for = fail_for or set()

    async def record_join(
        self, session: object, room_id: str, user_id: str
    ) -> Callable[[], None]:
        raise NotImplementedError

    async def invite_to_room(
        self,
        transport_room_id: str,
        transport_user_id: str,
        *,
        quiet: bool = False,
    ) -> None:
        if transport_room_id in self._fail_for:
            raise RuntimeError(f"platform refused the invite to {transport_room_id}")
        self.invited.append((transport_room_id, transport_user_id))


class _RunningClient:
    def __init__(self, client_id: str, transport_user_id: str) -> None:
        self.client_id = client_id
        self.transport_user_id = transport_user_id


class _AgentRegistry:
    """Only the agent-client half of `ClientLifecycleService`.

    The *system*-client half is the real service (`_registry` below), because
    that lookup is where the cross-tenant bug lived and a stand-in would have
    reimplemented the fix rather than exercised it. Building real
    `AgentActor`s for the agent half would add a transport to a test about
    bindings; the registry's own tenant filter is tested against the real
    service in `clients/test_client_lifecycle_agent_lookup.py`. Each agent's
    client is held under its tenant, and the tenants asked for are recorded.
    """

    def __init__(self, agents: dict[str, tuple[str, _RunningClient]]) -> None:
        self._agents = agents
        self.asked: list[tuple[str, str]] = []

    def get_by_type(self, client_type: str, tenant_id: str) -> list[_RunningClient]:
        return []

    def get_tenant_agent(self, agent_id: str, tenant_id: str) -> _RunningClient | None:
        self.asked.append((agent_id, tenant_id))
        found = self._agents.get(agent_id)
        if found is None or found[0] != tenant_id:
            return None
        return found[1]

    def get(self, client_id: str) -> _RunningClient | None:
        return None


class _StubClient:
    """A client that stays running until stopped, and touches nothing else.

    `_start_task` removes a client from the registry the moment `connect`
    returns, so a stub that finished immediately would empty the registry
    these tests are about.
    """

    def __init__(self, record: Client) -> None:
        self.client_id = record.id
        self.tenant_id = record.tenant_id
        self.transport_user_id = record.transport_user_id
        self.display_name = record.display_name
        self._stopped = asyncio.Event()

    async def connect(self) -> None:
        await self._stopped.wait()

    async def close(self) -> None:
        self._stopped.set()


class _StubFactory:
    """The stub reads for itself: it is the actor and its own consumer, and
    runs in every process."""

    def create_actor(self, record: Client) -> Any:
        return _StubClient(record)

    def create_consumer(self, client_type: str, actor: Any) -> Any:
        return actor

    def has_consumer(self, client_type: str) -> bool:
        return False


def _registry(
    session_factory: async_sessionmaker[AsyncSession],
    running: list[tuple[str, str, str]],
) -> ClientLifecycleService:
    """The real registry, holding `(tenant_id, client_id, transport_user_id)`.

    The real one on purpose: `reconcile_room_clients` asks it which system
    clients belong to a room's tenant, and getting that answer from the whole
    deployment instead of from one tenant is the defect these tests exist for.
    """
    service = ClientLifecycleService(
        provisioning=MagicMock(),
        client_store=ClientStore(),
        tenant_store=TenantStore(),
        client_factory=_StubFactory(),  # type: ignore[arg-type]
        session_factory=session_factory,
        config=SimpleNamespace(id_server_name="switch.local"),  # type: ignore[arg-type]
        tenants_isolated=True,
        ownership=NeverOwned(),  # type: ignore[arg-type]
        cursor_writer=MagicMock(),
    )
    for tenant_id, client_id, transport_user_id in running:
        service.start_client(
            Client(
                id=client_id,
                tenant_id=tenant_id,
                transport_user_id=transport_user_id,
                display_name="admin",
                type="admin",
            )
        )
    return service


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    store: _TenantRecordingRoomStore,
    clients: Any,
    matrix: _FakeProvisioning,
) -> RoomService:
    svc = object.__new__(RoomService)
    svc._session_factory = session_factory  # type: ignore[assignment]
    svc._room_store = store  # type: ignore[assignment]
    svc._client_lifecycle = clients  # type: ignore[assignment]
    svc._provisioning = matrix  # type: ignore[assignment]
    svc._collab_lifecycle = None  # type: ignore[assignment]
    svc._agent_store = AgentStore()
    return svc


async def _seed_tenant_b(session: AsyncSession) -> None:
    session.add(Tenant(id=TENANT_B, slug="tenant-b", name="Tenant B"))
    await session.flush()


async def _seed_room(
    session: AsyncSession, *, tenant_id: str, room_id: str, transport_room_id: str
) -> None:
    """Insert a room directly, naming its tenant.

    Core-level so no tenant needs binding to build the fixture: which tenants
    a test's fixtures live in is the test's own decision, and going through
    the ORM default here would make it the ambient context's.
    """
    await session.execute(
        insert(Room.__table__).values(
            id=room_id,
            tenant_id=tenant_id,
            name=room_id,
            description="d",
            matrix_room_id=transport_room_id,
        )
    )


async def _seed_client(
    session: AsyncSession,
    *,
    tenant_id: str,
    client_id: str,
    transport_user_id: str,
    client_type: str = "admin",
) -> None:
    await session.execute(
        insert(Client.__table__).values(
            id=client_id,
            tenant_id=tenant_id,
            matrix_user_id=transport_user_id,
            display_name=client_type,
            type=client_type,
        )
    )


async def _seed_agent(
    session: AsyncSession, *, tenant_id: str, agent_id: str, client_id: str
) -> None:
    """An agent and the user/key/client rows its foreign keys need."""
    user_id = str(uuid.uuid4())
    session.add(
        User(id=user_id, name=agent_id, email=f"{agent_id}@x.test", role="user")
    )
    await session.flush()
    key_id = str(uuid.uuid4())
    await session.execute(
        insert(ApiKey.__table__).values(
            id=key_id,
            tenant_id=tenant_id,
            user_id=user_id,
            key_hash=f"hash-{agent_id}",
            encrypted_key="enc",
            label=agent_id,
            type="agent",
        )
    )
    await _seed_client(
        session,
        tenant_id=tenant_id,
        client_id=client_id,
        transport_user_id=f"@{agent_id}:switch.local",
        client_type="agent",
    )
    await session.execute(
        insert(Agent.__table__).values(
            id=agent_id,
            tenant_id=tenant_id,
            name=agent_id,
            description="d",
            agent_type="external",
            connector_type="test",
            integration_profile={},
            client_id=client_id,
            api_key_id=key_id,
            owner_id=user_id,
        )
    )


async def _client_room_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> set[tuple[str, str, str]]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(ClientRoom.tenant_id, ClientRoom.client_id, ClientRoom.room_id)
            )
        ).all()
    return {(t, c, r) for t, c, r in rows}


class TestReconcileRoomClients:
    """The one room_service entry point genuinely reached with nothing bound.

    `main.run()` calls it inline at startup, before uvicorn is listening, so
    everything it does has to name its own tenant and anything it raises is a
    deployment that does not start.
    """

    async def test_each_room_gets_its_own_tenants_admin_client(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Two tenants, an admin client each, a room each.

        Before this, the admin clients were resolved once for the whole
        fan-out from a registry holding every tenant's, so tenant B's room was
        offered tenant zero's admin client. `client_rooms` carries a composite
        foreign key on `(tenant_id, client_id)`, so that is not a wrong row —
        it is a `ForeignKeyViolationError` out of startup.
        """
        async with session_factory() as session:
            await _seed_tenant_b(session)
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id="room-zero",
                transport_room_id="!zero:switch.local",
            )
            await _seed_room(
                session,
                tenant_id=TENANT_B,
                room_id="room-b",
                transport_room_id="!b:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_ZERO_ID,
                client_id="admin-zero",
                transport_user_id="@switch-admin:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_B,
                client_id="admin-b",
                transport_user_id="@switch-admin:switch.local",
            )
            await session.commit()

        store = _TenantRecordingRoomStore()
        registry = _registry(
            session_factory,
            [
                (TENANT_ZERO_ID, "admin-zero", "@switch-admin:switch.local"),
                (TENANT_B, "admin-b", "@switch-admin:switch.local"),
            ],
        )
        svc = _service(
            session_factory,
            store=store,
            clients=registry,
            matrix=_FakeProvisioning(),
        )

        try:
            await svc.reconcile_room_clients()
        finally:
            await registry.stop_all()

        assert await _client_room_rows(session_factory) == {
            (TENANT_ZERO_ID, "admin-zero", "room-zero"),
            (TENANT_B, "admin-b", "room-b"),
        }
        # Each room's work ran under that room's tenant, not under whichever
        # room happened to come first.
        assert sorted(store.tenants_for("add_client")) == sorted(
            [TENANT_ZERO_ID, TENANT_B]
        )
        # Each tenant's memberships were read under that tenant, once.
        assert store.tenants_for("client_ids_by_room") == [TENANT_ZERO_ID, TENANT_B]

    async def test_the_room_enumeration_refuses_the_callers_tenant(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """ "Which tenants exist" must answer for all of them, whether or not
        one is bound, and never narrow to whatever the caller had bound.

        That is `all_tenant_ids`'s whole contract (`db/tenant_lookup.py`): it
        opens its own session with nothing bound (`tenant_lookup._call` enters
        `no_tenant()` first), so the caller's ambient tenant — tenant zero
        here — cannot narrow the list of tenants reconciled. A version that
        inherited it would have the hook stamp tenant zero on that lookup's
        transaction, `all_tenant_ids` would answer with tenant zero alone, and
        this boot would reconcile tenant zero's rooms and quietly skip tenant
        B's — the one tenant this test gives a room to reconcile.
        """
        async with session_factory() as session:
            await _seed_tenant_b(session)
            await _seed_room(
                session,
                tenant_id=TENANT_B,
                room_id="room-b",
                transport_room_id="!b:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_B,
                client_id="admin-b",
                transport_user_id="@switch-admin:switch.local",
            )
            await session.commit()

        store = _TenantRecordingRoomStore()
        registry = _registry(
            session_factory, [(TENANT_B, "admin-b", "@switch-admin:switch.local")]
        )
        svc = _service(
            session_factory,
            store=store,
            clients=registry,
            matrix=_FakeProvisioning(),
        )

        try:
            with tenant_scope(TENANT_ZERO_ID):
                await svc.reconcile_room_clients()
                # And it hands the caller's context back untouched.
                assert current_tenant_id() == TENANT_ZERO_ID
        finally:
            await registry.stop_all()

        # One `rooms_missing_clients` per tenant `all_tenant_ids` named — tenant zero *and*
        # tenant B, in the order `all_tenant_ids` returns them (oldest first),
        # not tenant zero alone. Had the lookup inherited the ambient tenant
        # bound around the whole call, this would read `[TENANT_ZERO_ID]` and
        # tenant B's room would never be visited.
        assert store.tenants_for("rooms_missing_clients") == [
            TENANT_ZERO_ID,
            TENANT_B,
        ], (
            "the room enumeration inherited the caller's tenant; under the "
            "policies it would have returned none of tenant B's rooms"
        )
        assert await _client_room_rows(session_factory) == {
            (TENANT_B, "admin-b", "room-b")
        }

    async def test_one_rooms_failure_does_not_take_the_others_down(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """This runs before the server is listening. An exception escaping it
        is not a skipped room, it is a deployment that does not start — for
        every tenant, because of one room belonging to one of them."""
        async with session_factory() as session:
            await _seed_tenant_b(session)
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id="room-broken",
                transport_room_id="!broken:switch.local",
            )
            await _seed_room(
                session,
                tenant_id=TENANT_B,
                room_id="room-b",
                transport_room_id="!b:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_ZERO_ID,
                client_id="admin-zero",
                transport_user_id="@switch-admin:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_B,
                client_id="admin-b",
                transport_user_id="@switch-admin:switch.local",
            )
            await session.commit()

        registry = _registry(
            session_factory,
            [
                (TENANT_ZERO_ID, "admin-zero", "@switch-admin:switch.local"),
                (TENANT_B, "admin-b", "@switch-admin:switch.local"),
            ],
        )
        svc = _service(
            session_factory,
            store=_TenantRecordingRoomStore(),
            clients=registry,
            matrix=_FakeProvisioning(fail_for={"!broken:switch.local"}),
        )

        try:
            await svc.reconcile_room_clients()
        finally:
            await registry.stop_all()

        assert await _client_room_rows(session_factory) == {
            (TENANT_B, "admin-b", "room-b")
        }

    async def test_the_failure_is_reported_not_swallowed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Contained, but not quiet: a room left unreconciled is an operator's
        problem, so it is logged at `error` naming the room."""
        async with session_factory() as session:
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id="room-broken",
                transport_room_id="!broken:switch.local",
            )
            await _seed_client(
                session,
                tenant_id=TENANT_ZERO_ID,
                client_id="admin-zero",
                transport_user_id="@switch-admin:switch.local",
            )
            await session.commit()

        registry = _registry(
            session_factory,
            [(TENANT_ZERO_ID, "admin-zero", "@switch-admin:switch.local")],
        )
        svc = _service(
            session_factory,
            store=_TenantRecordingRoomStore(),
            clients=registry,
            matrix=_FakeProvisioning(fail_for={"!broken:switch.local"}),
        )

        try:
            with caplog.at_level("ERROR", logger="switch_core.room_service"):
                await svc.reconcile_room_clients()
        finally:
            await registry.stop_all()

        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert any("room-broken" in message for message in errors), errors


class TestBindingsOnTheRoomsOwnTenant:
    """The rest of the file's shape: read the room, then act as *its* tenant.

    Exercised with nothing bound, which is what makes the binding observable
    at all — with the caller's tenant already equal to the room's, a helper
    that bound nothing and one that bound the right thing are the same run.
    """

    async def test_adding_an_agent_files_the_membership_under_the_rooms_tenant(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """`room_agents.tenant_id` has no server default — its Python-side
        default is `require_tenant_id`, which raises rather than guessing. So
        this write does not merely land in the wrong tenant without the
        binding; it does not land at all."""
        # The whole arrangement on a session opened *inside* tenant B's
        # binding, rather than a bare session with a `tenant_scope` around the
        # part that needs one. `_seed_agent` writes an `ApiKey`, which is
        # scoped; binding after the session's first statement rebinds a
        # contextvar and nothing the database can see, so the write would be
        # filed under tenant B while the transaction still said tenant zero —
        # which the policies refuse outright, and which this test used to do.
        async with tenant_session(session_factory, TENANT_B) as session:
            await _seed_tenant_b(session)
            await _seed_room(
                session,
                tenant_id=TENANT_B,
                room_id="room-b",
                transport_room_id="!b:switch.local",
            )
            await _seed_agent(
                session,
                tenant_id=TENANT_B,
                agent_id="agent-b",
                client_id="client-b",
            )
            await session.commit()

        store = _TenantRecordingRoomStore()
        svc = _service(
            session_factory,
            store=store,
            clients=_AgentRegistry(
                {
                    "agent-b": (
                        TENANT_B,
                        _RunningClient("client-b", "@agent-b:switch.local"),
                    )
                }
            ),
            matrix=_FakeProvisioning(),
        )

        with pytest.raises(TenantNotBoundError):
            await svc.add_agents_to_room("room-b", agent_ids=["agent-b"])

        with (
            tenant_scope(TENANT_ZERO_ID),
            pytest.raises(ValueError, match="Room not found: room-b"),
        ):
            await svc.add_agents_to_room("room-b", agent_ids=["agent-b"])
        assert store.tenants_for("add_agents") == []

        with tenant_scope(TENANT_B):
            await svc.add_agents_to_room("room-b", agent_ids=["agent-b"])

        assert store.tenants_for("add_agents") == [TENANT_B]
        assert store.tenants_for("add_client") == [TENANT_B]
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(room_agents.c.tenant_id, room_agents.c.agent_id)
                )
            ).all()
        assert [(t, a) for t, a in rows] == [(TENANT_B, "agent-b")]
        assert await _client_room_rows(session_factory) == {
            (TENANT_B, "client-b", "room-b")
        }

    async def test_an_update_runs_under_the_rooms_tenant_and_lets_go_after(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """`tenant_session` binds for the block and unbinds in a `finally`.

        The unbinding half matters as much as the binding: room_service is
        reached from long-lived callers, and a tenant that outlived its block
        would decide what the next unit of work reads.
        """
        async with session_factory() as session:
            await _seed_tenant_b(session)
            await _seed_room(
                session,
                tenant_id=TENANT_B,
                room_id="room-b",
                transport_room_id="!b:switch.local",
            )
            await session.commit()

        store = _TenantRecordingRoomStore()
        svc = _service(
            session_factory,
            store=store,
            clients=_AgentRegistry({}),
            matrix=_FakeProvisioning(),
        )

        with pytest.raises(TenantNotBoundError):
            await svc.set_room_archived("room-b", True, acting_user_id=None)

        with (
            tenant_scope(TENANT_ZERO_ID),
            pytest.raises(ValueError, match="Room not found: room-b"),
        ):
            await svc.set_room_archived("room-b", True, acting_user_id=None)
        assert store.tenants_for("set_archived") == []

        with tenant_scope(TENANT_B):
            await svc.set_room_archived("room-b", True, acting_user_id=None)

        assert store.tenants_for("set_archived") == [TENANT_B]
        assert current_tenant_id() is None, (
            "the room's tenant outlived the block that bound it"
        )
        async with session_factory() as session:
            archived_at = (
                await session.execute(
                    select(Room.archived_at).where(Room.id == "room-b")
                )
            ).scalar()
        assert archived_at is not None

    async def test_a_scoped_write_with_nothing_bound_raises_rather_than_guessing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The floor everything above rests on, stated once.

        `require_tenant_id` used to answer tenant zero when nothing was bound.
        It raises now, which is what turns "this call site forgot to bind"
        from a row quietly filed under a real customer into a failure — and
        what makes the tests above able to tell the difference at all.
        """
        async with session_factory() as session:
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id="room-zero",
                transport_room_id="!zero:switch.local",
            )
            await session.commit()

        async with session_factory() as session:
            # SQLAlchemy wraps a column default that raises, so the cause is
            # where the rule is stated rather than the type pytest sees.
            with pytest.raises(StatementError) as raised:
                await RoomStore().add_agents(session, "room-zero", ["agent-x"])
        assert isinstance(raised.value.orig, TenantNotBoundError)


class TestAnotherTenantsAgent:
    """An agent id from another tenant is answered as an unknown one.

    The running registry holds every tenant's clients, so before the lookup
    named the room's tenant, another tenant's agent got past it and failed
    later, on the membership write's composite foreign key, as an error of a
    different kind: enough to tell that the id exists elsewhere.
    """

    async def _arrange(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        async with session_factory() as session:
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id="room-zero",
                transport_room_id="!zero:switch.local",
            )
            await session.commit()
        async with tenant_session(session_factory, TENANT_B) as session:
            await _seed_tenant_b(session)
            await _seed_agent(
                session, tenant_id=TENANT_B, agent_id="agent-b", client_id="client-b"
            )
            await session.commit()

    def _registry(self) -> _AgentRegistry:
        return _AgentRegistry(
            {
                "agent-b": (
                    TENANT_B,
                    _RunningClient("client-b", "@agent-b:switch.local"),
                )
            }
        )

    async def _refusal(self, svc: RoomService, agent_id: str) -> str:
        with tenant_scope(TENANT_ZERO_ID), pytest.raises(ValueError) as raised:
            await svc.add_agents_to_room("room-zero", agent_ids=[agent_id])
        return str(raised.value).replace(agent_id, "<id>")

    async def test_adding_it_fails_exactly_as_adding_an_unknown_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._arrange(session_factory)
        store = _TenantRecordingRoomStore()
        registry = self._registry()
        provisioning = _FakeProvisioning()
        svc = _service(
            session_factory, store=store, clients=registry, matrix=provisioning
        )

        foreign = await self._refusal(svc, "agent-b")
        unknown = await self._refusal(svc, "agent-nobody")

        assert foreign == unknown
        assert registry.asked == [
            ("agent-b", TENANT_ZERO_ID),
            ("agent-nobody", TENANT_ZERO_ID),
        ]
        assert store.tenants_for("add_agents") == []
        assert provisioning.invited == []
        async with session_factory() as session:
            rows = (await session.execute(select(room_agents.c.agent_id))).all()
        assert rows == []

    async def test_removing_it_fails_exactly_as_removing_an_unknown_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._arrange(session_factory)
        svc = _service(
            session_factory,
            store=_TenantRecordingRoomStore(),
            clients=self._registry(),
            matrix=_FakeProvisioning(),
        )

        messages = []
        for agent_id in ("agent-b", "agent-nobody"):
            with tenant_scope(TENANT_ZERO_ID), pytest.raises(ValueError) as raised:
                await svc.remove_agents_from_room("room-zero", [agent_id])
            messages.append(str(raised.value).replace(agent_id, "<id>"))
        assert messages[0] == messages[1]


class TestTheStandInMatchesTheRealSignature:
    """`_AgentRegistry` covers the half of `ClientLifecycleService` these
    tests do not use for real.

    A stand-in that drifts from the thing it stands for is how a suite keeps
    passing against an interface nobody implements any more, so the shapes are
    compared rather than assumed.
    """

    def test_get_by_type_takes_a_tenant(self) -> None:
        real = inspect.signature(ClientLifecycleService.get_by_type)
        stand_in = inspect.signature(_AgentRegistry.get_by_type)
        assert list(real.parameters) == list(stand_in.parameters)

    def test_get_tenant_agent_takes_a_tenant(self) -> None:
        real = inspect.signature(ClientLifecycleService.get_tenant_agent)
        stand_in = inspect.signature(_AgentRegistry.get_tenant_agent)
        assert list(real.parameters) == list(stand_in.parameters)


class _ScopedFakeSession:
    def __init__(
        self,
        seen_tenants: list[str | None],
        rows: dict[tuple[Any, str], Any] | None = None,
    ) -> None:
        self._seen_tenants = seen_tenants
        self._rows = rows or {}

    async def __aenter__(self) -> _ScopedFakeSession:
        self._seen_tenants.append(current_tenant_id())
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def add(self, _instance: Any) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def scalar(self, *_: Any) -> int:
        return 0

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        return None

    async def get(
        self, model: Any, ident: str, *, populate_existing: bool = False
    ) -> Any:
        return self._rows.get((model, ident))


class _InMemoryTenantRoomStore:
    def __init__(self, rooms: dict[str, Any]) -> None:
        self._rooms = rooms
        self.mutations: list[tuple[str, str, str | None]] = []

    async def get(self, session: Any, room_id: str) -> Any:
        return self._rooms.get(room_id)

    async def get_by_external_channel(
        self, session: Any, bridge_id: str, external_channel_id: str
    ) -> Any:
        for room in self._rooms.values():
            if (
                getattr(room, "bridge_id", None) == bridge_id
                and getattr(room, "external_channel_id", None) == external_channel_id
            ):
                return room
        return None

    async def get_by_channel_elsewhere(
        self, session: Any, bridge_id: str, external_channel_id: str
    ) -> list[Any]:
        return [
            room
            for room in self._rooms.values()
            if getattr(room, "external_channel_id", None) == external_channel_id
            and getattr(room, "bridge_id", None) is not None
            and getattr(room, "bridge_id", None) != bridge_id
        ]

    async def clear_bridge(self, session: Any, room_id: str) -> None:
        self.mutations.append(("clear_bridge", room_id, current_tenant_id()))

    async def visible_room_ids(
        self, session: Any, room_ids: Collection[str], *_: Any
    ) -> set[str]:
        return set(room_ids)

    async def update_fields(self, session: Any, room_id: str, **kwargs: Any) -> None:
        self.mutations.append(("update_fields", room_id, current_tenant_id()))

    async def set_platform_name(
        self, session: Any, room_id: str, name: str, channel_name: str
    ) -> None:
        self.mutations.append(("set_platform_name", room_id, current_tenant_id()))

    async def follow_channel_name(
        self, session: Any, room_id: str, **kwargs: Any
    ) -> bool:
        self.mutations.append(("follow_channel_name", room_id, current_tenant_id()))
        return True

    async def record_channel_name(
        self, session: Any, room_id: str, channel_name: str
    ) -> None:
        self.mutations.append(("record_channel_name", room_id, current_tenant_id()))

    async def set_receives_join_events(
        self, session: Any, room_id: str, agent_id: str, value: bool
    ) -> None:
        self.mutations.append(
            ("set_receives_join_events", room_id, current_tenant_id())
        )

    async def update_observe_config(
        self, session: Any, room_id: str, config: dict[str, object]
    ) -> None:
        self.mutations.append(("update_observe_config", room_id, current_tenant_id()))

    async def set_archived(self, session: Any, room_id: str, archived: bool) -> None:
        self.mutations.append(("set_archived", room_id, current_tenant_id()))

    async def get_client_ids(self, session: Any, room_id: str) -> list[str]:
        return []

    async def get_agent_ids(self, session: Any, room_id: str) -> list[str]:
        return []

    async def add_client(self, session: Any, client_id: str, room_id: str) -> None:
        self.mutations.append(("add_client", room_id, current_tenant_id()))

    async def create(self, session: Any, room: Any) -> Any:
        room.id = room.id or "room-created"
        room.tenant_id = room.tenant_id or current_tenant_id()
        self.mutations.append(("create", room.name, current_tenant_id()))
        return room

    async def set_group(
        self,
        session: Any,
        room_id: str,
        group_id: str | None,
        *,
        acting_is_admin: bool,
    ) -> None:
        self.mutations.append(
            ("set_group", f"{room_id}:{group_id}", current_tenant_id())
        )


class TestLoadRoomCrossTenantIsolation:
    """`_load_room` must read under the caller's bound tenant and refuse rows
    belonging to another tenant before any `tenant_session(room.tenant_id)` can
    elevate privileges."""

    def _make_service(
        self,
    ) -> tuple[RoomService, _InMemoryTenantRoomStore, list[str | None]]:
        seen_tenants: list[str | None] = []
        rooms = {
            "room-b": SimpleNamespace(
                id="room-b",
                tenant_id=TENANT_B,
                name="Room B",
                transport_room_id="!b:switch.local",
                archived_at=None,
                bridge_id="bridge-b",
                external_channel_id="chan-b",
            )
        }
        store = _InMemoryTenantRoomStore(rooms)
        clients = SimpleNamespace(
            get=lambda cid: SimpleNamespace(
                client_id=cid,
                tenant_id=TENANT_B,
                transport_user_id="@u:switch.local",
            )
        )
        svc = _service(
            lambda: _ScopedFakeSession(seen_tenants),  # type: ignore[arg-type]
            store=store,  # type: ignore[arg-type]
            clients=clients,
            matrix=_FakeProvisioning(),
        )

        async def _no_audit(*_a: Any, **_kw: Any) -> None:
            return None

        svc._record_room_change = _no_audit  # type: ignore[method-assign]
        return svc, store, seen_tenants

    def test_in_bound_tenant_fails_closed(self) -> None:
        room_b: Any = SimpleNamespace(id="room-b", tenant_id=TENANT_B)
        tenantless: Any = SimpleNamespace(id="room-x")
        with pytest.raises(TenantNotBoundError):
            _in_bound_tenant(room_b)
        with pytest.raises(TenantNotBoundError):
            _in_bound_tenant(None)
        with tenant_scope(TENANT_ZERO_ID):
            assert _in_bound_tenant(room_b) is None
            assert _in_bound_tenant(tenantless) is None
            assert _in_bound_tenant(None) is None
        with tenant_scope(TENANT_B):
            assert _in_bound_tenant(room_b) is room_b
            assert _in_bound_tenant(tenantless) is None

    async def test_unbound_caller_is_refused(self) -> None:
        svc, store, seen_tenants = self._make_service()
        calls = [
            lambda: svc.update_room("room-b", name="Hijacked"),
            lambda: svc.take_platform_name("room-b", "Slack: gen", "gen"),
            lambda: svc.follow_channel_name(
                "room-b",
                old_name="old",
                new_name="new",
                bridge_display_name="Slack",
                channel_name_for=lambda s: s,
            ),
            lambda: svc.record_channel_name("room-b", "new"),
            lambda: svc.set_join_event_listeners("room-b", {"agent-1": True}),
            lambda: svc.update_observe_config("room-b", {"enabled": True}),
            lambda: svc.set_room_archived("room-b", True, acting_user_id=None),
            lambda: svc.ensure_client_in_room("room-b", "client-1"),
            lambda: svc.delete_room("room-b", retire_channel=False),
            lambda: svc.add_agents_to_room("room-b", agent_ids=["agent-1"]),
            lambda: svc.remove_agents_from_room("room-b", ["agent-1"]),
            lambda: svc.add_users_to_room("room-b", ["alice"]),
            lambda: svc.remove_users_from_room("room-b", ["alice"], removed_by="bob"),
            lambda: svc.remove_people_from_room("room-b", ["U1"]),
            lambda: svc.link_bridge_to_room(
                "room-b",
                "bridge-1",
                "channel_public",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.unlink_bridge_from_room("room-b"),
            lambda: svc.unlink_bridge_channel("bridge-b", "chan-b"),
            lambda: svc.change_bridge(
                "room-b",
                bridge_id="bridge-1",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.take_over_room("room-b", bridge_id="bridge-1"),
            lambda: svc.let_go_of_people("room-b", []),
            lambda: svc._validate_attachments(
                RoomCreateConfig(
                    name="r",
                    description="d",
                    linked_rooms=[
                        LinkedRoomSpec(target_room_id="room-b", label="link")
                    ],
                )
            ),
        ]
        for call in calls:
            with pytest.raises(TenantNotBoundError):
                await call()
        assert seen_tenants == []
        assert store.mutations == []

    async def test_cross_tenant_caller_cannot_mutate_or_elevate_to_other_tenant(
        self,
    ) -> None:
        svc, store, seen_tenants = self._make_service()
        calls = [
            lambda: svc.update_room("room-b", name="Hijacked"),
            lambda: svc.take_platform_name("room-b", "Slack: gen", "gen"),
            lambda: svc.follow_channel_name(
                "room-b",
                old_name="old",
                new_name="new",
                bridge_display_name="Slack",
                channel_name_for=lambda s: s,
            ),
            lambda: svc.record_channel_name("room-b", "new"),
            lambda: svc.set_join_event_listeners("room-b", {"agent-1": True}),
            lambda: svc.update_observe_config("room-b", {"enabled": True}),
            lambda: svc.set_room_archived("room-b", True, acting_user_id=None),
            lambda: svc.ensure_client_in_room("room-b", "client-1"),
            lambda: svc.delete_room("room-b", retire_channel=False),
            lambda: svc.add_agents_to_room("room-b", agent_ids=["agent-1"]),
            lambda: svc.remove_agents_from_room("room-b", ["agent-1"]),
            lambda: svc.add_users_to_room("room-b", ["alice"]),
            lambda: svc.remove_users_from_room("room-b", ["alice"], removed_by="bob"),
            lambda: svc.remove_people_from_room("room-b", ["U1"]),
            lambda: svc.link_bridge_to_room(
                "room-b",
                "bridge-1",
                "channel_public",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.unlink_bridge_from_room("room-b"),
            lambda: svc.change_bridge(
                "room-b",
                bridge_id="bridge-1",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.take_over_room("room-b", bridge_id="bridge-1"),
            lambda: svc.let_go_of_people("room-b", []),
            lambda: svc._validate_attachments(
                RoomCreateConfig(
                    name="r",
                    description="d",
                    linked_rooms=[
                        LinkedRoomSpec(target_room_id="room-b", label="link")
                    ],
                )
            ),
        ]
        with tenant_scope(TENANT_ZERO_ID):
            for call in calls:
                with pytest.raises(ValueError, match="room-b"):
                    await call()
            await svc.unlink_bridge_channel("bridge-b", "chan-b")
        assert all(t == TENANT_ZERO_ID for t in seen_tenants)
        assert store.mutations == []

    async def test_same_tenant_caller_succeeds(self) -> None:
        svc, store, seen_tenants = self._make_service()
        with tenant_scope(TENANT_B):
            await svc.update_room("room-b", name="Renamed")
            await svc.set_room_archived("room-b", True, acting_user_id=None)
        assert seen_tenants == [TENANT_B, TENANT_B, TENANT_B, TENANT_B]
        assert store.mutations == [
            ("update_fields", "room-b", TENANT_B),
            ("set_archived", "room-b", TENANT_B),
        ]


class _InMemoryTenantBridgeStore:
    def __init__(self, bridges: dict[str, Any], default: Any = None) -> None:
        self._bridges = bridges
        self._default = default

    async def get(self, session: Any, bridge_id: str) -> Any:
        return self._bridges.get(bridge_id)

    async def get_default(self, session: Any) -> Any:
        return self._default


class TestRequireTenantBridgeCrossTenantIsolation:
    """`_require_tenant_bridge` (and its siblings) must require a bound tenant,
    open a scoped session with `tenant_session`, and verify `bridge.tenant_id`
    matches the bound tenant before any collaboration bridge operation runs."""

    def _make_service(
        self,
    ) -> tuple[
        RoomService,
        _InMemoryTenantRoomStore,
        list[str | None],
        list[str],
    ]:
        seen_tenants: list[str | None] = []
        collab_calls: list[str] = []
        rooms = {
            "room-zero": SimpleNamespace(
                id="room-zero",
                tenant_id=TENANT_ZERO_ID,
                name="Room 0",
                description="d",
                transport_room_id="!0:switch.local",
                archived_at=None,
                bridge_id=None,
                external_channel_id=None,
                channel_type=None,
                read_visibility="public",
                owner_id=None,
            )
        }
        bridge_b = SimpleNamespace(
            id="bridge-b",
            tenant_id=TENANT_B,
            type="mattermost",
            display_name="MM B",
            channel_creation_enabled=True,
            connection_config={},
        )
        bridge_tenantless = SimpleNamespace(
            id="bridge-tenantless",
            type="mattermost",
            display_name="MM X",
            channel_creation_enabled=True,
            connection_config={},
        )
        store = _InMemoryTenantRoomStore(rooms)
        bridge_store = _InMemoryTenantBridgeStore(
            {"bridge-b": bridge_b, "bridge-tenantless": bridge_tenantless},
            default=bridge_b,
        )

        async def _resolve_users(names: list[str]) -> dict[str, str]:
            collab_calls.append("resolve_external_user_id_map")
            return {n: f"ext-{n}" for n in names}

        core_b = SimpleNamespace(
            resolve_external_user_id_map=_resolve_users,
        )
        lifecycle = SimpleNamespace(
            get=lambda bid: (
                core_b if bid in ("bridge-b", "bridge-tenantless") else None
            ),
            channel_creation_blocker=lambda *_: None,
        )
        svc = _service(
            lambda: _ScopedFakeSession(seen_tenants),  # type: ignore[arg-type]
            store=store,  # type: ignore[arg-type]
            clients=SimpleNamespace(),
            matrix=_FakeProvisioning(),
        )
        svc._collab_bridge_store = bridge_store  # type: ignore[assignment]
        svc._collab_lifecycle = lifecycle  # type: ignore[assignment]
        return svc, store, seen_tenants, collab_calls

    async def test_unbound_caller_is_refused(self) -> None:
        svc, store, seen_tenants, collab_calls = self._make_service()
        calls = [
            lambda: svc._require_tenant_bridge("bridge-b"),
            lambda: svc._require_channel_creation("bridge-b"),
            lambda: svc._resolve_bridge_id(RoomCreateConfig(name="r", description="d")),
            lambda: svc.create_room(
                RoomCreateConfig(name="r", description="d", bridge_id="bridge-b")
            ),
            lambda: svc.resolve_bridge_users("bridge-b", ["alice"]),
            lambda: svc.room_for_channel_elsewhere("bridge-b", "C1"),
        ]
        for call in calls:
            with pytest.raises(TenantNotBoundError):
                await call()
        assert seen_tenants == []
        assert collab_calls == []
        assert store.mutations == []

    async def test_cross_tenant_bridge_is_refused_across_all_entry_points(
        self,
    ) -> None:
        svc, store, seen_tenants, collab_calls = self._make_service()
        calls = [
            lambda: svc._require_tenant_bridge("bridge-b"),
            lambda: svc._require_tenant_bridge("bridge-tenantless"),
            lambda: svc._require_channel_creation("bridge-b"),
            lambda: svc.create_room(
                RoomCreateConfig(name="r", description="d", bridge_id="bridge-b")
            ),
            lambda: svc.link_bridge_to_room(
                "room-zero",
                "bridge-b",
                "channel_public",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.change_bridge(
                "room-zero",
                bridge_id="bridge-b",
                acting_user_id=None,
                acting_is_operator=True,
            ),
            lambda: svc.resolve_bridge_users("bridge-b", ["alice"]),
            lambda: svc.room_for_channel_elsewhere("bridge-b", "C1"),
        ]
        with tenant_scope(TENANT_ZERO_ID):
            assert (
                await svc._resolve_bridge_id(
                    RoomCreateConfig(name="r", description="d")
                )
                is None
            )
            for call in calls:
                with pytest.raises(ValueError, match="Bridge not found:"):
                    await call()
        assert seen_tenants
        assert all(t == TENANT_ZERO_ID for t in seen_tenants)
        assert collab_calls == []
        assert store.mutations == []

    async def test_same_tenant_bridge_succeeds(self) -> None:
        svc, _store, seen_tenants, collab_calls = self._make_service()
        with tenant_scope(TENANT_B):
            await svc._require_tenant_bridge("bridge-b")
            await svc._require_channel_creation("bridge-b")
            assert (
                await svc._resolve_bridge_id(
                    RoomCreateConfig(name="r", description="d")
                )
                == "bridge-b"
            )
            resolved = await svc.resolve_bridge_users("bridge-b", ["alice"])
        assert resolved == {"alice": "ext-alice"}
        assert seen_tenants == [TENANT_B, TENANT_B, TENANT_B, TENANT_B]
        assert collab_calls == ["resolve_external_user_id_map"]

    async def test_room_for_channel_elsewhere_isolates_tenants(self) -> None:
        seen_tenants: list[str | None] = []
        room_b = SimpleNamespace(
            id="room-b",
            tenant_id=TENANT_B,
            bridge_id="bridge-b-other",
            external_channel_id="C1",
        )
        room_zero = SimpleNamespace(
            id="room-zero",
            tenant_id=TENANT_ZERO_ID,
            bridge_id="bridge-zero-other",
            external_channel_id="C1",
        )
        store = _InMemoryTenantRoomStore({"room-b": room_b, "room-zero": room_zero})
        bridges = {
            "bridge-zero": SimpleNamespace(
                id="bridge-zero",
                tenant_id=TENANT_ZERO_ID,
                type="slack",
                connection_config={"workspace_id": "E1"},
            ),
            "bridge-zero-other": SimpleNamespace(
                id="bridge-zero-other",
                tenant_id=TENANT_ZERO_ID,
                type="slack",
                connection_config={"workspace_id": "E1"},
            ),
            "bridge-b-other": SimpleNamespace(
                id="bridge-b-other",
                tenant_id=TENANT_B,
                type="slack",
                connection_config={"workspace_id": "E1"},
            ),
        }
        adapter = SimpleNamespace(
            channel_scope=lambda: frozenset({"E1"}),
        )
        cores = {
            bid: SimpleNamespace(
                bridge_id=bid,
                tenant_id=b.tenant_id,
                bridge_type="slack",
                adapter=adapter,
            )
            for bid, b in bridges.items()
        }
        svc = _service(
            lambda: _ScopedFakeSession(seen_tenants),  # type: ignore[arg-type]
            store=store,  # type: ignore[arg-type]
            clients=SimpleNamespace(),
            matrix=_FakeProvisioning(),
        )
        svc._collab_bridge_store = _InMemoryTenantBridgeStore(bridges)  # type: ignore[assignment]
        svc._collab_lifecycle = SimpleNamespace(get=cores.get)  # type: ignore[assignment]

        # When only a foreign tenant's room matches, None is returned.
        store._rooms = {"room-b": room_b}
        with tenant_scope(TENANT_ZERO_ID):
            assert await svc.room_for_channel_elsewhere("bridge-zero", "C1") is None

        # When both a foreign room and a same-tenant room exist, only the same-tenant room is returned.
        store._rooms = {"room-b": room_b, "room-zero": room_zero}
        with tenant_scope(TENANT_ZERO_ID):
            found = await svc.room_for_channel_elsewhere("bridge-zero", "C1")
        assert found is room_zero
        assert seen_tenants == [
            TENANT_ZERO_ID,
            TENANT_ZERO_ID,
            TENANT_ZERO_ID,
            TENANT_ZERO_ID,
        ]


class TestRoomGroupFilingCrossTenantIsolation:
    """`create_room` and `RoomStore.set_group` must verify that `group_id`
    belongs to the bound tenant before provisioning or filing a room."""

    def _make_service(
        self,
    ) -> tuple[
        RoomService,
        _InMemoryTenantRoomStore,
        list[str | None],
        list[str],
        dict[tuple[Any, str], Any],
    ]:
        seen_tenants: list[str | None] = []
        provisioned: list[str] = []
        group_zero = SimpleNamespace(
            id="group-zero",
            tenant_id=TENANT_ZERO_ID,
            name="Group 0",
        )
        group_b = SimpleNamespace(
            id="group-b",
            tenant_id=TENANT_B,
            name="Group B",
        )
        group_tenantless = SimpleNamespace(
            id="group-tenantless",
            name="Group X",
        )
        room_zero = SimpleNamespace(
            id="room-zero",
            tenant_id=TENANT_ZERO_ID,
            name="Room 0",
            group_id=None,
        )
        rows: dict[tuple[Any, str], Any] = {
            (RoomGroup, "group-zero"): group_zero,
            (RoomGroup, "group-b"): group_b,
            (RoomGroup, "group-tenantless"): group_tenantless,
            (Room, "room-zero"): room_zero,
        }
        store = _InMemoryTenantRoomStore({"room-zero": room_zero})
        provisioning = _FakeProvisioning()

        async def _create_transport_room(name: str, _desc: str) -> str:
            provisioned.append(name)
            return f"!{name}:switch.local"

        provisioning.create_room = _create_transport_room  # type: ignore[attr-defined]
        clients = SimpleNamespace(
            get_by_type=lambda _t, _tid: [],
        )
        svc = _service(
            lambda: _ScopedFakeSession(seen_tenants, rows),  # type: ignore[arg-type]
            store=store,  # type: ignore[arg-type]
            clients=clients,
            matrix=provisioning,
        )
        return svc, store, seen_tenants, provisioned, rows

    async def test_unbound_caller_is_refused(self) -> None:
        svc, store, seen_tenants, provisioned, rows = self._make_service()
        session = _ScopedFakeSession(seen_tenants, rows)
        with pytest.raises(TenantNotBoundError):
            await svc.create_room(
                RoomCreateConfig(
                    name="r",
                    description="d",
                    internal_only=True,
                    group_id="group-b",
                    acting_is_admin=True,
                )
            )
        with pytest.raises(TenantNotBoundError):
            await RoomStore().set_group(
                session,  # type: ignore[arg-type]
                "room-zero",
                "group-b",
                acting_is_admin=True,
            )
        with pytest.raises(TenantNotBoundError):
            await RoomStore().set_group_bulk(
                session,  # type: ignore[arg-type]
                ["room-zero"],
                "group-b",
                acting_is_admin=True,
            )
        assert seen_tenants == []
        assert provisioned == []
        assert store.mutations == []

    async def test_cross_tenant_group_is_refused_before_provisioning(self) -> None:
        svc, store, seen_tenants, provisioned, rows = self._make_service()
        session = _ScopedFakeSession(seen_tenants, rows)
        with tenant_scope(TENANT_ZERO_ID):
            for bad_group in ("group-b", "group-tenantless", "no-such-group"):
                with pytest.raises(
                    ValueError, match=f"Room group not found: {bad_group}"
                ):
                    await svc.create_room(
                        RoomCreateConfig(
                            name="r",
                            description="d",
                            internal_only=True,
                            group_id=bad_group,
                            acting_is_admin=True,
                        )
                    )
                with pytest.raises(
                    ValueError, match=f"Room group not found: {bad_group}"
                ):
                    await RoomStore().set_group(
                        session,  # type: ignore[arg-type]
                        "room-zero",
                        bad_group,
                        acting_is_admin=True,
                    )
                with pytest.raises(
                    ValueError, match=f"Room group not found: {bad_group}"
                ):
                    await RoomStore().set_group_bulk(
                        session,  # type: ignore[arg-type]
                        ["room-zero"],
                        bad_group,
                        acting_is_admin=True,
                    )
        assert seen_tenants
        assert all(t == TENANT_ZERO_ID for t in seen_tenants)
        assert provisioned == []
        assert store.mutations == []
        assert rows[(Room, "room-zero")].group_id is None

    async def test_same_tenant_group_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _no_audit(*_a: Any, **_kw: Any) -> None:
            return None

        monkeypatch.setattr("switch_core.room_service.record_audit_event", _no_audit)
        svc, store, seen_tenants, provisioned, rows = self._make_service()
        session = _ScopedFakeSession(seen_tenants, rows)
        with tenant_scope(TENANT_B):
            result = await svc.create_room(
                RoomCreateConfig(
                    name="Room B",
                    description="d",
                    internal_only=True,
                    group_id="group-b",
                    acting_is_admin=True,
                )
            )
        assert result.room.tenant_id == TENANT_B
        assert provisioned == ["Room B"]
        assert ("set_group", f"{result.room.id}:group-b", TENANT_B) in store.mutations
        assert all(t == TENANT_B for t in seen_tenants)

        with tenant_scope(TENANT_ZERO_ID):
            await RoomStore().set_group(
                session,  # type: ignore[arg-type]
                "room-zero",
                "group-zero",
                acting_is_admin=True,
            )
        assert rows[(Room, "room-zero")].group_id == "group-zero"

    async def test_room_group_store_refuses_cross_tenant_groups(self) -> None:
        _, _, seen_tenants, _, rows = self._make_service()
        rows[(Room, "room-tenantless")] = SimpleNamespace(
            id="room-tenantless",
            name="Room X",
            group_id=None,
        )
        session = _ScopedFakeSession(seen_tenants, rows)
        group_store = RoomGroupStore()

        with tenant_scope(TENANT_ZERO_ID):
            assert (
                await group_store.get(session, "group-zero")
                is rows[(RoomGroup, "group-zero")]
            )  # type: ignore[arg-type]
            for bad_group in ("group-b", "group-tenantless", "no-such-group"):
                assert await group_store.get(session, bad_group) is None  # type: ignore[arg-type]
                with pytest.raises(
                    ValueError, match=f"Parent group not found: {bad_group}"
                ):
                    await group_store.create(
                        session,  # type: ignore[arg-type]
                        name="Child",
                        description=None,
                        color=None,
                        parent_group_id=bad_group,
                    )
                with pytest.raises(
                    ValueError, match=f"Room group not found: {bad_group}"
                ):
                    await group_store.update_fields(
                        session,  # type: ignore[arg-type]
                        bad_group,
                        name="Renamed",
                    )
                assert await group_store.delete(session, bad_group) is False  # type: ignore[arg-type]

            with pytest.raises(ValueError, match="Room not found: room-tenantless"):
                await RoomStore().set_group(
                    session,  # type: ignore[arg-type]
                    "room-tenantless",
                    "group-zero",
                    acting_is_admin=True,
                )


class TestEnsureClientInRoomCrossTenantIsolation:
    """`ensure_client_in_room` must verify `client.tenant_id == room.tenant_id`
    before inviting the client on the transport layer or recording membership."""

    def _make_service(
        self,
    ) -> tuple[
        RoomService,
        _InMemoryTenantRoomStore,
        _FakeProvisioning,
        list[str | None],
    ]:
        seen_tenants: list[str | None] = []
        rooms = {
            "room-zero": SimpleNamespace(
                id="room-zero",
                tenant_id=TENANT_ZERO_ID,
                name="Room 0",
                transport_room_id="!0:switch.local",
                archived_at=None,
            )
        }
        running = {
            "client-zero": SimpleNamespace(
                client_id="client-zero",
                tenant_id=TENANT_ZERO_ID,
                transport_user_id="@u0:switch.local",
            ),
            "client-b": SimpleNamespace(
                client_id="client-b",
                tenant_id=TENANT_B,
                transport_user_id="@ub:switch.local",
            ),
            "client-tenantless": SimpleNamespace(
                client_id="client-tenantless",
                transport_user_id="@ux:switch.local",
            ),
        }
        store = _InMemoryTenantRoomStore(rooms)
        provisioning = _FakeProvisioning()
        clients = SimpleNamespace(get=lambda cid: running.get(cid))
        svc = _service(
            lambda: _ScopedFakeSession(seen_tenants),  # type: ignore[arg-type]
            store=store,  # type: ignore[arg-type]
            clients=clients,
            matrix=provisioning,
        )
        return svc, store, provisioning, seen_tenants

    async def test_cross_tenant_or_tenantless_client_is_refused_before_invite(
        self,
    ) -> None:
        svc, store, provisioning, seen_tenants = self._make_service()
        with tenant_scope(TENANT_ZERO_ID):
            for cid in ("client-b", "client-tenantless", "client-missing"):
                with pytest.raises(ValueError, match=f"^No running client: {cid}$"):
                    await svc.ensure_client_in_room("room-zero", cid)
                with pytest.raises(ValueError, match=f"^No running client: {cid}$"):
                    await svc.ensure_client_in_room("room-zero", cid, quiet=True)
        assert provisioning.invited == []
        assert store.mutations == []
        assert all(t == TENANT_ZERO_ID for t in seen_tenants)

    async def test_same_tenant_client_is_invited_and_recorded(self) -> None:
        svc, store, provisioning, seen_tenants = self._make_service()
        with tenant_scope(TENANT_ZERO_ID):
            await svc.ensure_client_in_room("room-zero", "client-zero")
        assert provisioning.invited == [("!0:switch.local", "@u0:switch.local")]
        assert store.mutations == [("add_client", "room-zero", TENANT_ZERO_ID)]
        assert seen_tenants == [TENANT_ZERO_ID, TENANT_ZERO_ID, TENANT_ZERO_ID]
