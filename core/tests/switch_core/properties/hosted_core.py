"""Core's hosted routes in one process, for the hosted property machines.

The gateway's machine, controller and provisioner routers on an ASGI app,
reached over httpx as a person, the box operator and the scaler reach them,
with the real dependencies but for three: who is signed in and which
workspace a request is bound to (`as_person`), the session (bound to that
workspace, as the gateway's middleware binds it), and agent management's
enrolment, which is `RecordingEnrollment` and keeps every controller Core
revoked.

Time. Core reads the wall clock (`datetime.now`) in its routes and Postgres's
(`clock_timestamp()`) for audit rows, and neither can be moved. So time is
moved the other way, as `ownership_machine.py` moves it: `age` makes every
stored instant older by the same amount, every timestamp column of every
table, the instants Core writes into an audit entry's details and those it
keeps in a machine's heartbeat (a controller's report time). Everything
compares as if that much time had passed, and the sweep, given the real now,
sees the timeouts it would see then.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
from fastapi import FastAPI
from hypothesis.stateful import RuleBasedStateMachine
from sqlalchemy import DateTime, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from switch_core import box_cluster
from switch_core.bridges.agent import refusals
from switch_core.bridges.agent.refusals import RefusalGuard
from switch_core.db.base import Base
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    CloudMachine,
    MachineWorkspace,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.cloud_controllers import set_cloud_enrollment
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
)
from switch_core.gateway.hosted_controller import router as controller_router
from switch_core.gateway.hosted_controller import sweep_hosted_machines
from switch_core.gateway.hosted_machines import router as machines_router
from switch_core.gateway.hosted_provisioner import router as provisioner_router
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.dependencies import set_process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKey
from tests.conftest import TEST_KEYRING, empty_the_database

KEY = KeyedIdKey(b"a-made-up-test-key-of-thirty-two-bytes-or-more", "k1")
CONTROLLER_TOKEN = "SYNTHETIC-CONTROLLER-CREDENTIAL-FOR-TESTS"
PROVISIONER_TOKEN = "SYNTHETIC-PROVISIONER-CREDENTIAL-FOR-TESTS"
REAPER_TOKEN = "SYNTHETIC-REAPER-CREDENTIAL-FOR-TESTS-ONLY"
REMOVER_TOKEN = "SYNTHETIC-REMOVER-CREDENTIAL-FOR-TESTS-ONLY"
BASE_URL = "https://switch.example.com"
OPERATOR_REVISION = "r1"
OPERATOR_CAPABILITIES = ["box_keyed_names", "pool", "bind"]

# The instants Core writes into an audit entry's details, aged with the rows.
DETAIL_INSTANTS = ("expires_at", "lease_until", "confirmed_at")

_signed_in: contextvars.ContextVar[tuple[User, str] | None] = contextvars.ContextVar(
    "hosted_core_signed_in", default=None
)


@dataclass
class Held:
    """An action the box operator claimed and has not finished."""

    action_id: str
    token: str
    kind: str
    machine_id: str
    namespace: str
    owner_reported: bool = False


@dataclass
class RecordingEnrollment:
    """Agent management's side of a cloud controller: codes minted, codes
    retired, controllers revoked and announced, each kept."""

    minted: list[tuple[str, str]] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    announced: list[str] = field(default_factory=list)

    async def machine_enrollment_code(
        self, session: AsyncSession, workspace: MachineWorkspace, now: datetime
    ) -> str:
        from switch_core.db.models import require_tenant_id

        self.minted.append((require_tenant_id(), workspace.id))
        return f"swce_synthetic-{len(self.minted)}"

    async def machine_enrollment_code_live(
        self, session: AsyncSession, code: str, now: datetime
    ) -> bool:
        return code not in self.retired

    async def retire_machine_enrollment_code(
        self, session: AsyncSession, code: str
    ) -> None:
        self.retired.append(code)

    async def revoke_machine_controller(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        self.revoked.append(controller_id)

    def announce_revoked(self, controller_ids: list[str]) -> None:
        self.announced.extend(controller_ids)


def hosted_config(**over: Any) -> SimpleNamespace:
    """The server's hosted settings, as `SwitchConfig` has them."""
    values: dict[str, Any] = {
        "keyring": TEST_KEYRING,
        "hosted_idle_stop_minutes": 0,
        "hosted_disk_retention_days": 7,
        "hosted_onboarding_grace_hours": 0,
        "hosted_launch_capacity": 6,
        "hosted_launch_capacity_per_workspace": 0,
        "hosted_boxes_per_person": 0,
        "hosted_pool_size": 2,
        "hosted_agents_enabled": True,
        "hosted_provisions_per_minute": 30,
        "hosted_box_ceiling": 50,
    }
    values.update(over)
    return SimpleNamespace(**values)


class HostedCore:
    """The app, its client, and the hooks a machine needs. Enter it with
    `async with`; it sets and puts back the process-wide switches (the box
    cluster, the keyed-id key, the enrolment, the refusal guard)."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        config: SimpleNamespace,
        tenant_ids: list[str],
    ) -> None:
        self.factory = factory
        self.config = config
        self.enrollment = RecordingEnrollment()
        self.settings = HostedControllerSettings(
            allowed_tenant_ids=list(tenant_ids),
            allowed_user_ids=["*"],
            token=CONTROLLER_TOKEN,
            provisioner_token=PROVISIONER_TOKEN,
            reaper_token=REAPER_TOKEN,
            remover_token=REMOVER_TOKEN,
            agent_api_endpoint=f"{BASE_URL}/api/agent",
        )
        app = FastAPI()
        app.state.hosted_controller_settings = self.settings
        app.include_router(controller_router)
        app.include_router(machines_router)
        app.include_router(provisioner_router)

        async def session() -> AsyncIterator[AsyncSession]:
            signed_in = _signed_in.get()
            if signed_in is None:
                with no_tenant():
                    async with factory() as opened:
                        yield opened
                return
            async with tenant_session(factory, signed_in[1]) as opened:
                yield opened

        async def current_user() -> User:
            signed_in = _signed_in.get()
            if signed_in is None:
                raise AssertionError(
                    "a person's route was called with nobody signed in"
                )
            return signed_in[0]

        app.dependency_overrides[get_session] = session
        app.dependency_overrides[get_session_factory] = lambda: factory
        app.dependency_overrides[get_config] = lambda: self.config
        app.dependency_overrides[get_current_user] = current_user
        self.app = app
        self._stack = contextlib.AsyncExitStack()

    async def __aenter__(self) -> HostedCore:
        saved_on, saved_guard = box_cluster._process_on, refusals._DEFAULT
        box_cluster._process_on = True
        refusals._DEFAULT = RefusalGuard()
        set_cloud_enrollment(self.enrollment)  # type: ignore[arg-type]
        set_process_keyed_id_key(KEY)

        def restore() -> None:
            box_cluster._process_on = saved_on
            refusals._DEFAULT = saved_guard
            set_cloud_enrollment(None)
            set_process_keyed_id_key(None)

        self._stack.callback(restore)
        self.client = await self._stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url=BASE_URL
            )
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stack.aclose()

    # ── Callers ───────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def as_person(self, person: User, tenant_id: str) -> Iterator[None]:
        token = _signed_in.set((person, tenant_id))
        try:
            with tenant_scope(tenant_id):
                yield
        finally:
            _signed_in.reset(token)

    async def ensure(self, person: User, tenant_id: str) -> httpx.Response:
        """`POST /hosted-machines/ensure`: the person's first click, or any
        start, in that workspace."""
        with self.as_person(person, tenant_id):
            return await self.client.post("/hosted-machines/ensure")

    async def operator(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {
            "Authorization": "Bearer " + PROVISIONER_TOKEN,
            **kwargs.pop("headers", {}),
        }
        return await self.client.request(
            method, f"/hosted-provisioner{path}", headers=headers, **kwargs
        )

    async def claim_action(self) -> Held | None:
        """The box operator's claim: the next action open to it, or None."""
        answer = await self.operator(
            "POST",
            "/claim",
            json={
                "template_revision": OPERATOR_REVISION,
                "capabilities": OPERATOR_CAPABILITIES,
            },
        )
        if answer.status_code == 204:
            return None
        assert answer.status_code == 200, answer.text
        body = answer.json()
        return Held(
            action_id=body["action_id"],
            token=body["claim_token"],
            kind=body["kind"],
            machine_id=body["machine_id"],
            namespace=body["namespace"],
        )

    async def report(self, held: Held, result: str, failed_at: str | None) -> int:
        """The operator's result for an action: 204, or 409 when its claim is
        stale or closed."""
        answer = await self.operator(
            "POST",
            f"/actions/{held.action_id}/result",
            json={
                "result": result,
                "namespace": held.namespace,
                "claim_token": held.token,
                "failed_at": failed_at,
            },
        )
        assert answer.status_code in (204, 409), answer.text
        return answer.status_code

    async def owner_writing(self, held: Held) -> int:
        """A bind's `owner_writing` step: 204, or 409 when the bind is closed."""
        answer = await self.operator(
            "POST",
            f"/actions/{held.action_id}/steps",
            json={"step": "owner_writing"},
            headers={"X-Claim-Token": held.token},
        )
        assert answer.status_code in (204, 409), answer.text
        if answer.status_code == 204:
            held.owner_reported = True
        return answer.status_code

    async def sweep(self) -> None:
        """One pass of the lifecycle sweep, as `hosted_sweep.sweep_once` runs
        its machines step, with any error raised rather than logged."""
        with no_tenant():
            async with self.factory() as session:
                await sweep_hosted_machines(
                    session, self.factory, self.config, self.settings, datetime.now(UTC)
                )
                await session.commit()

    # ── Time ──────────────────────────────────────────────────────────────

    async def age(self, by: timedelta) -> None:
        """Every stored instant made older by `by`: as if that much time passed."""
        seconds = by.total_seconds()
        async with self.factory() as session:
            for table in Base.metadata.sorted_tables:
                columns = [
                    column.name
                    for column in table.columns
                    if isinstance(column.type, DateTime)
                ]
                if not columns:
                    continue
                assignments = ", ".join(
                    f'"{name}" = "{name}" - make_interval(secs => :secs)'
                    for name in columns
                )
                await session.execute(
                    text(f'UPDATE "{table.name}" SET {assignments}'), {"secs": seconds}
                )
            for key in DETAIL_INSTANTS:
                await session.execute(
                    text(
                        "UPDATE server_audit_events SET details = jsonb_set(details, "
                        ":path, to_jsonb(to_char(((details ->> :key)::timestamptz "
                        "- make_interval(secs => :secs)) AT TIME ZONE 'UTC', "
                        '\'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"\'))) '
                        "WHERE details ? :key"
                    ),
                    {"path": [key], "key": key, "secs": seconds},
                )
            await session.commit()
        # The instants Core keeps in a machine's heartbeat (a controller's
        # report time, a first click, an enrolment), aged the same way.
        with no_tenant():
            async with self.factory() as session:
                for machine in (
                    await session.scalars(
                        select(CloudMachine).where(CloudMachine.heartbeat.is_not(None))
                    )
                ).all():
                    machine.heartbeat = _aged(machine.heartbeat, by)
                await session.commit()


def _aged(value: Any, by: timedelta) -> Any:
    """`value` with every ISO instant in it (a string with a time zone) made
    older by `by`; anything else as it is."""
    if isinstance(value, dict):
        return {key: _aged(item, by) for key, item in value.items()}
    if isinstance(value, list):
        return [_aged(item, by) for item in value]
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
        except ValueError:
            return value
        if instant.tzinfo is not None:
            return (instant - by).isoformat()
    return value


# ── Seeding ───────────────────────────────────────────────────────────────


async def make_workspace(factory: async_sessionmaker[AsyncSession], name: str) -> str:
    async with factory() as session:
        session.add(Tenant(id=name, slug=name, name=name))
        await session.commit()
    return name


async def make_member(
    factory: async_sessionmaker[AsyncSession], name: str, tenant_ids: list[str]
) -> User:
    async with factory() as session:
        person = User(
            name=name, email=f"{name}@example.com", role="user", password_hash="x"
        )
        session.add(person)
        await session.commit()
    for tenant_id in tenant_ids:
        async with tenant_session(factory, tenant_id) as session:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=person.id, role="member")
            )
            await session.commit()
    return person


async def scalars(factory: async_sessionmaker[AsyncSession], query: Any) -> list[Any]:
    """Rows read across every workspace."""
    with no_tenant():
        async with factory() as session:
            found = list((await session.scalars(query)).all())
            await session.commit()
            return found


class HostedMachine(RuleBasedStateMachine):
    """A state machine on `HostedCore`: its own event loop, an emptied
    database at `url`, and the app entered. A subclass seeds what it needs in
    `set_up`, calling `enter` with its config and workspaces."""

    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._scope = tenant_scope(TENANT_ZERO_ID)
        self._scope.__enter__()
        self.engine = create_async_engine(self.url)
        self._core_entered = False
        try:
            self.run(empty_the_database(self.engine))
            self.factory = create_session_factory(self.engine)
            self.set_up()
        except BaseException:
            self._release()
            raise

    def set_up(self) -> None:
        raise NotImplementedError

    def enter(self, config: SimpleNamespace, tenant_ids: list[str]) -> HostedCore:
        self.config = config
        self.core = HostedCore(self.factory, config, tenant_ids)
        self.run(self.core.__aenter__())
        self._core_entered = True
        return self.core

    def run(self, coroutine: Any) -> Any:
        return self.loop.run_until_complete(coroutine)

    def teardown(self) -> None:
        self._release()

    def _release(self) -> None:
        try:
            if self._core_entered:
                self.run(self.core.__aexit__(None, None, None))
            self.run(self.engine.dispose())
        finally:
            self.loop.close()
            self._scope.__exit__(None, None, None)
