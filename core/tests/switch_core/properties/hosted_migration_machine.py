"""A Hypothesis state machine for `hosted.migration-all-or-back`.

One person's v1 machine, serving one workspace with one agent on it, is moved
to a box by an operator (`HostedMigrations`): runs that take the next step,
copy reports good and failed, rollbacks, retries and the clean-up, one at a
time or two runs at once. Around them the machine converges on what Core
wants of it (the v1 machine or the box reports stopped or ready), a machine
that is up enrols a controller where its workspace's was revoked (moving the
agents across unless the move holds them), the removal step confirms a
rolled-back box gone, the person clicks start in either workspace, the sweep
runs and time passes. The operator's process may die at a revoke or just
before a step's own commit, leaving whatever it committed on the way.

After every step:

- the move only steps along the edges it has, and the machine row stays the
  person's one, same id;
- while the move holds the machine (frozen, or the box held for the copy),
  nothing starts it;
- once the move has started and until it ends, no claim of the person's
  succeeds or changes their machines;
- the agent keeps its id throughout;
- a move done has the box serving the workspace, the agent on the box's
  controller once it enrols; a move rolled back has the v1 machine back with
  its disk, the box named for removal if there was one, and nothing holding
  the agent from moving to the v1 machine's next controller.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import invariant, rule
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    AgentController,
    AgentDefinition,
    CloudMachine,
    HostedMigration,
    MachineWorkspace,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import MOVE_HOLD_STEPS
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_removal import (
    claim_removal,
    record_removal_gone,
    removal_state,
)
from switch_core.visibility.hosted_migration import (
    AFTER_FLIP,
    FINISHED,
    CopyReport,
    HostedMigrations,
    MigrationRefused,
)
from tests.switch_core.hosted_machine_helpers import (
    link_controller,
    place_managed_agent,
    seed_machine,
)
from tests.switch_core.properties.hosted_core import (
    KEY,
    HostedMachine,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

HOME = "ws-a"
OTHER = "ws-b"
VOLUME = "vol-0123456789abcdef0"
INSTANCE = "i-0123456789abcdef0"
SNAPSHOT = "snap-0123456789abcdef0"
OPERATOR = "operator"

# Each step and the steps a run, a rollback or a retry may take it to.
EDGES: dict[str | None, set[str]] = {
    None: {"freezing", "frozen"},
    "freezing": {"frozen"},
    "frozen": {"snapshot"},
    "snapshot": {"flipped"},
    "flipped": {"holding"},
    "holding": {"held"},
    "held": {"copied", "copy_failed"},
    "copy_failed": {"copied", "copy_failed"},
    "copied": {"released"},
    "released": {"done"},
    "done": {"cleaned"},
    "rolled_back": {"freezing", "frozen"},
    "cleaned": set(),
}
for _step in ("freezing", "frozen", "snapshot", *AFTER_FLIP):
    EDGES[_step].add("rolled_back")

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a move is done",
    "a move is rolled back before its flip",
    "a move is rolled back after its flip",
    "a move is retried",
    "a failed copy is run again",
    "the operator dies at a revoke",
    "the operator dies before a step commits",
    "two runs at once",
    "a claim is refused mid-move",
    "the agent moves to a new controller",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


class ProcessDied(BaseException):
    """The operator's process died: nothing after it runs."""


class HostedMove(HostedMachine):
    def set_up(self) -> None:
        for workspace in (HOME, OTHER):
            self.run(make_workspace(self.factory, workspace))
        self.person: User = self.run(make_member(self.factory, "moving", [HOME, OTHER]))
        self.operator: User = self.run(make_member(self.factory, OPERATOR, [HOME]))
        self.enter(hosted_config(hosted_pool_size=0), [HOME, OTHER])
        self.machine_id, self.agent_id = self.run(self._v1_machine())
        # Where the operator's process dies next: "revoke", "commit" or None.
        self.dies_at: str | None = None
        self.migrations = HostedMigrations(
            self.factory,
            self.config,  # type: ignore[arg-type]
            revoke=self._revoke,
            box_allowed=self._box_allowed,
            key=KEY,
        )
        audit = self.migrations._audit

        async def audit_then_maybe_die(*args: Any, **kwargs: Any) -> None:
            await audit(*args, **kwargs)
            if self.dies_at == "commit":
                raise ProcessDied

        self.migrations._audit = audit_then_maybe_die  # type: ignore[method-assign]
        self.step: str | None = None
        # How many steps the last rule may have taken the move: two runs at
        # once may both take one.
        self.steps_taken = 1

    async def _v1_machine(self) -> tuple[str, str]:
        async with tenant_session(self.factory, HOME) as session:
            machine = await seed_machine(
                session,
                owner_id=self.person.id,
                state="ready",
                desired_state="running",
                stop_reason=None,
                revision=3,
            )
            machine.instance_id = INSTANCE
            machine.data_volume_id = VOLUME
            machine.instance_type = "m6i.large"
            machine.heartbeat = {"disk": {"total_bytes": 100, "available_bytes": 40}}
            controller = await link_controller(session, machine)
            definition = await place_managed_agent(
                session,
                owner_id=self.person.id,
                controller_id=controller.id,
                name="reviewer",
            )
            await session.commit()
            return machine.id, definition.agent_id

    async def _box_allowed(self, _machine: CloudMachine) -> bool:
        return True

    async def _revoke(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        if self.dies_at == "revoke":
            raise ProcessDied
        controller = await session.get(AgentController, controller_id)
        if controller is not None and controller.revoked_at is None:
            controller.revoked_at = datetime.now(UTC)

    # ── Reading ───────────────────────────────────────────────────────────

    async def _machine(self) -> CloudMachine:
        (machine,) = await scalars(
            self.factory, select(CloudMachine).where(CloudMachine.id == self.machine_id)
        )
        assert isinstance(machine, CloudMachine)
        return machine

    async def _record(self) -> HostedMigration | None:
        found = await scalars(
            self.factory,
            select(HostedMigration).where(HostedMigration.owner_id == self.person.id),
        )
        return found[0] if found else None

    async def _workspace(self) -> MachineWorkspace | None:
        async with tenant_session(self.factory, HOME) as session:
            row = await session.scalar(
                select(MachineWorkspace).where(
                    MachineWorkspace.tenant_id == HOME,
                    MachineWorkspace.machine_id == self.machine_id,
                )
            )
            await session.commit()
            return row

    async def _agent(self) -> AgentDefinition | None:
        async with tenant_session(self.factory, HOME) as session:
            found = await session.scalar(
                select(AgentDefinition).where(AgentDefinition.agent_id == self.agent_id)
            )
            await session.commit()
            return found

    async def _revoked(self, controller_id: str | None) -> bool:
        if controller_id is None:
            return True
        async with tenant_session(self.factory, HOME) as session:
            controller = await session.get(AgentController, controller_id)
            await session.commit()
            return controller is None or controller.revoked_at is not None

    async def _persons_machines(self) -> dict[str, tuple[Any, ...]]:
        machines = await scalars(
            self.factory,
            select(CloudMachine).where(CloudMachine.owner_id == self.person.id),
        )
        return {
            m.id: (m.state, m.desired_state, m.stop_reason, m.revision)
            for m in machines
        }

    # ── The operator ──────────────────────────────────────────────────────

    async def _run_once(self, copy: str) -> None:
        record = await self._record()
        extra: dict[str, Any] = {"snapshot_id": SNAPSHOT}
        if copy == "failed":
            extra["copy_failed"] = True
        elif copy == "ok":
            extra["copied"] = CopyReport(
                self.machine_id,
                (HOME,),
                files=3,
                bytes=10,
                symlinks_skipped=0,
                refused=0,
                checksum_mismatches=0,
                source_volume_id="vol-0fedcba9876543210",
                seconds=42,
            )
        if copy != "none" and record is not None and record.step == "copy_failed":
            note("a failed copy is run again")
        with contextlib.suppress(MigrationRefused):
            await self.migrations.run(
                self.person.id, operator_id=self._operator_id(), execute=True, **extra
            )

    def _operator_id(self) -> str:
        return self.operator.id

    def _dying(self, where: str | None, action: Any) -> None:
        self.dies_at = where
        try:
            self.run(action)
        except ProcessDied:
            note(
                "the operator dies at a revoke"
                if where == "revoke"
                else "the operator dies before a step commits"
            )
        finally:
            self.dies_at = None

    @rule(
        copy=st.sampled_from(["none", "none", "ok", "ok", "failed"]),
        dies=st.sampled_from([None, None, None, None, "revoke", "commit"]),
    )
    def operator_runs(self, copy: str, dies: str | None) -> None:
        self._dying(dies, self._run_once(copy))

    @rule(rounds=st.integers(min_value=1, max_value=12), copy_fails=st.booleans())
    def everyone_carries_on(self, rounds: int, copy_fails: bool) -> None:
        """A few rounds of the machine catching up, enrolling, and the
        operator taking the next step with a good copy: the way a move gets
        far, which single steps chosen at random rarely do."""
        for _ in range(rounds):
            self.machine_converges()
            self.machine_enrols()
            self.removal_runs()
            record = self.run(self._record())
            step = record.step if record is not None else None
            if step == "held" and copy_fails:
                copy = "failed"
            elif step in ("held", "copy_failed"):
                copy = "ok"
            else:
                copy = "none"
            self.run(self._run_once(copy))
            self.run(self._check())

    @rule(copy=st.sampled_from(["none", "ok"]))
    def two_runs_at_once(self, copy: str) -> None:
        note("two runs at once")

        async def go() -> None:
            await asyncio.gather(self._run_once(copy), self._run_once(copy))

        self.steps_taken = 2

        self.run(go())

    @rule(dies=st.sampled_from([None, None, None, "revoke", "commit"]))
    def operator_rolls_back(self, dies: str | None) -> None:
        async def go() -> None:
            with contextlib.suppress(MigrationRefused):
                await self.migrations.rollback(
                    self.person.id, operator_id=self._operator_id(), execute=True
                )

        self._dying(dies, go())

    @rule(
        cause=st.sampled_from(["copy_failed", "box_failed", "other"]),
        dies=st.sampled_from([None, None, "commit"]),
    )
    def operator_retries(self, cause: str, dies: str | None) -> None:
        async def go() -> None:
            with contextlib.suppress(MigrationRefused):
                await self.migrations.retry(
                    self.person.id,
                    operator_id=self._operator_id(),
                    cause=cause,
                    execute=True,
                )
                note("a move is retried")

        self._dying(dies, go())

    @rule()
    def operator_cleans_up(self) -> None:
        async def go() -> None:
            with contextlib.suppress(MigrationRefused):
                await self.migrations.clean_up(
                    self.person.id, operator_id=self._operator_id(), execute=True
                )

        self.run(go())

    # ── The machine, its controllers and the removal step ─────────────────

    @rule()
    def machine_converges(self) -> None:
        """The v1 machine or the box reaches what Core wants of it, as its
        controller's or the scaler's report records it."""

        async def go() -> None:
            with no_tenant():
                async with self.factory() as session:
                    machine = await session.get(
                        CloudMachine, self.machine_id, with_for_update=True
                    )
                    assert machine is not None
                    if machine.desired_state == "running":
                        machine.state = "ready"
                    elif machine.desired_state == "stopped":
                        machine.state = "stopped"
                    await session.commit()

        self.run(go())

    @rule()
    def machine_enrols(self) -> None:
        """A machine that is up, whose workspace's controller was revoked,
        enrols a new one, which moves the agents from the one it replaces
        unless the move holds them there."""

        async def go() -> None:
            machine = await self._machine()
            if machine.state != "ready":
                return
            async with tenant_session(self.factory, HOME) as session:
                row = await session.scalar(
                    select(MachineWorkspace).where(
                        MachineWorkspace.tenant_id == HOME,
                        MachineWorkspace.machine_id == self.machine_id,
                    )
                )
                if row is None:
                    return
                replaced = row.controller_id
                if replaced is not None:
                    current = await session.get(AgentController, replaced)
                    if current is not None and current.revoked_at is None:
                        return
                controller = AgentController(
                    owner_id=self.person.id, name="Switch Cloud", kind="daemon"
                )
                session.add(controller)
                await session.flush()
                controller.status = {"agents": []}
                if replaced is not None and replaced != row.moving_from_controller_id:
                    moved = await session.execute(
                        update(AgentDefinition)
                        .where(
                            AgentDefinition.tenant_id == HOME,
                            AgentDefinition.controller_id == replaced,
                        )
                        .values(controller_id=controller.id)
                    )
                    if moved.rowcount:  # type: ignore[attr-defined]
                        note("the agent moves to a new controller")
                row.controller_id = controller.id
                await session.commit()

        self.run(go())

    @rule()
    def removal_runs(self) -> None:
        async def go() -> None:
            with no_tenant():
                async with self.factory() as session:
                    claimed = await claim_removal(session, datetime.now(UTC))
                    await session.commit()
                if claimed is None:
                    return
                with no_tenant():
                    async with self.factory() as session:
                        await record_removal_gone(
                            session,
                            claimed.machine_id,
                            claimed.claim_token,
                            datetime.now(UTC),
                        )
                        await session.commit()

        self.run(go())

    # ── The person, the sweep, time ───────────────────────────────────────

    @rule(workspace=st.sampled_from([HOME, OTHER]))
    def person_clicks(self, workspace: str) -> None:
        """The person clicks start. In the other workspace only once a move
        has started: before it, a v1 machine joining a second workspace is
        never moved (`several_workspaces`), which would end the search."""
        if workspace == OTHER and self.step is None:
            workspace = HOME

        async def go() -> None:
            record = await self._record()
            moving = record is not None and record.step not in FINISHED
            before = await self._persons_machines()
            answer = await self.core.ensure(self.person, workspace)
            assert answer.status_code in (200, 409, 503), answer.text
            if not moving:
                return
            # A machine already serving the workspace comes back as it is,
            # blocked by the move (`ensure_machine`): a 200 that grants nothing.
            note("a claim is refused mid-move")
            after = await self._persons_machines()
            assert after == before, (
                f"a claim in {workspace} mid-move (at {self.step}) changed the "
                f"person's machines: {before} to {after}"
            )

        self.run(go())

    @rule()
    def sweep(self) -> None:
        self.run(self.core.sweep())

    @rule(days=st.sampled_from([0.01, 1, 8]))
    def time_passes(self, days: float) -> None:
        self.run(self.core.age(timedelta(days=days)))

    # ── Invariants ────────────────────────────────────────────────────────

    @invariant()
    def the_move_holds(self) -> None:
        self.run(self._check())

    async def _check(self) -> None:
        record = await self._record()
        step = record.step if record is not None else None
        if step != self.step:
            reachable = {self.step}
            for _ in range(self.steps_taken):
                reachable |= {after for before in reachable for after in EDGES[before]}
            assert step in reachable, f"the move went from {self.step} to {step}"
            if step == "done":
                note("a move is done")
            if step == "rolled_back":
                assert record is not None
                note(
                    "a move is rolled back after its flip"
                    if record.rolled_back_from in AFTER_FLIP
                    else "a move is rolled back before its flip"
                )
            self.step = step
        self.steps_taken = 1

        machine = await self._machine()
        assert machine.owner_id == self.person.id and machine.state != "deleted"
        agent = await self._agent()
        assert agent is not None, f"the agent {self.agent_id} is gone"
        if step in MOVE_HOLD_STEPS:
            assert (machine.desired_state, machine.stop_reason) == (
                "stopped",
                "migration",
            ), (
                f"at {step} the machine is wanted {machine.desired_state} "
                f"({machine.stop_reason})"
            )
        if step in ("done", "cleaned"):
            assert machine.backend == "box", f"a move {step} left a {machine.backend}"
        if step == "rolled_back":
            assert record is not None
            assert (machine.backend, machine.data_volume_id, machine.instance_id) == (
                "vm",
                VOLUME,
                INSTANCE,
            ), (
                f"a rolled-back move left a {machine.backend} on "
                f"{machine.data_volume_id}"
            )
            if record.rolled_back_from in AFTER_FLIP:
                with no_tenant():
                    async with self.factory() as session:
                        named = await removal_state(session, self.machine_id)
                        await session.commit()
                assert named != "none", "a box rolled back is not named for removal"
        if step in FINISHED | {"released"}:
            workspace = await self._workspace()
            assert workspace is not None, f"a move at {step} left no workspace row"
            assert workspace.moving_from_controller_id is None, (
                f"a move at {step} still holds the agent on controller "
                f"{workspace.moving_from_controller_id}"
            )
            if not await self._revoked(workspace.controller_id):
                assert agent.controller_id == workspace.controller_id, (
                    f"a move at {step}: the agent is on {agent.controller_id}, "
                    f"the workspace's controller is {workspace.controller_id}"
                )


def machine_on(url: str) -> type[HostedMove]:
    """The machine, on the database at `url`."""
    return type("HostedMigrationOn", (HostedMove,), {"url": url})
