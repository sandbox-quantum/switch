"""A Hypothesis state machine over Core's hosted claims, warm pool and binds.

Everything runs through Core's own routes on one Postgres (`hosted_core.py`):
people in two workspaces click start (`POST /hosted-machines/ensure`), one at
a time or two at once; a box operator claims actions and reports their steps
and results, or dies holding them; the scaler asks for a box's enrolment
codes (`prepare`); the lifecycle sweep runs, which expires binds and refills
the pool; time passes; and the server's limits change between steps, as an
operator editing the configuration would.

After every step the machine reads the tables and checks:

- `hosted.one-live-box`: a person has at most one live box per workspace, a
  machine's owner never changes once it has one (so a pool box is never given
  to a second person), and a pool box moves only forward through its states,
  claimed only from waiting.
- `hosted.capacity-bounded`: a step that adds a box (a live machine, or a pool
  box requested or waiting) leaves no more than the capacity in effect, and
  no person or workspace over its limit.
- `hosted.box-serves-its-owner`, Core's half: a box serves the workspace it was
  claimed in, its bind names its owner and no one else, and the scaler gets
  no enrolment code for a pool box before the operator has said it is writing
  the owner.

What is not here: the cluster (the operator here only reports; the machine in
`deploy/hosted/controller/tests/properties/` drives the real one), account
deletion and migration (machines of their own), and the box's own start.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, ClassVar

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from switch_core.db.audit import ServerAuditAction
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    CloudMachine,
    HostedPoolBox,
    ServerAuditEvent,
    User,
)
from switch_core.tenant_context import tenant_scope
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.conftest import empty_the_database
from tests.switch_core.properties.hosted_core import (
    CONTROLLER_TOKEN,
    KEY,
    HostedCore,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

WORKSPACES = ("ws-a", "ws-b")
PEOPLE = ("p0", "p1", "p2")
REVISION = "r1"
CAPABILITIES = ["box_keyed_names", "pool", "bind"]

# A pool box's states in the only order it may pass through them.
POOL_ORDER = {"requested": 0, "waiting": 1, "claimed": 2, "retiring": 3, "gone": 4}

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a person takes a waiting pool box",
    "a person's box is made from scratch",
    "the operator makes a pool box",
    "a bind is done",
    "a bind fails before its owner is written",
    "a bind times out after its owner is written",
    "a claim is refused at capacity",
    "the scaler gets an enrolment code",
    "the scaler is refused a code before the owner is written",
    "two people click at once",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


@dataclass
class Held:
    """An action the operator claimed and has not finished."""

    action_id: str
    token: str
    kind: str
    machine_id: str
    namespace: str
    owner_reported: bool = False


@dataclass(frozen=True)
class Counts:
    total: int  # live boxes and the pool's requested and waiting
    per_person: dict[str, int]
    per_workspace: dict[str, int]


class HostedClaims(RuleBasedStateMachine):
    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._scope = tenant_scope(TENANT_ZERO_ID)
        self._scope.__enter__()
        self.engine = create_async_engine(self.url)
        self._core_entered = False
        try:
            self._set_up()
        except BaseException:
            self._release()
            raise

    def _set_up(self) -> None:
        self.run(empty_the_database(self.engine))
        self.factory = create_session_factory(self.engine)
        self.config = hosted_config(hosted_launch_capacity=10)
        for name in WORKSPACES:
            self.run(make_workspace(self.factory, name))
        self.people: dict[str, User] = {
            name: self.run(make_member(self.factory, name, list(WORKSPACES)))
            for name in PEOPLE
        }
        self.core = HostedCore(self.factory, self.config, list(WORKSPACES))
        self.run(self.core.__aenter__())
        self._core_entered = True
        self.held: list[Held] = []
        # The model: each machine's owner and workspace from the claim that
        # made it, and the machines whose owner the operator said it is
        # writing (`owner_writing` accepted).
        self.claimed_by: dict[str, tuple[str, str]] = {}
        self.owner_reported: set[str] = set()
        self.pool_seen: dict[str, str] = {}
        self.before = self.run(self._counts())
        # A warm pool waiting from the start: the operator says what it can do
        # (its first claim), the sweep asks for the pool, the operator makes it.
        self.run(self._warm_pool())

    async def _warm_pool(self) -> None:
        await self._operator_claim()
        await self.core.sweep()
        while await self._operator_claim():
            pass
        for held in list(self.held):
            self.held.remove(held)
            assert await self._report(held, "done", None) == 204
        self.before = await self._counts()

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

    # ── Reading the tables ────────────────────────────────────────────────

    async def _machines(self) -> list[CloudMachine]:
        return await scalars(self.factory, select(CloudMachine))

    async def _pool(self) -> list[HostedPoolBox]:
        return await scalars(self.factory, select(HostedPoolBox))

    async def _counts(self) -> Counts:
        live = [
            m
            for m in await self._machines()
            if m.state != "deleted" and m.backend == "box"
        ]
        pooled = [b for b in await self._pool() if b.state in ("requested", "waiting")]
        return Counts(
            total=len(live) + len(pooled),
            per_person=dict(Counter(m.owner_id for m in live)),
            per_workspace=dict(Counter(m.tenant_id or "" for m in live)),
        )

    # ── Steps ─────────────────────────────────────────────────────────────

    async def _ensure(self, person: str, workspace: str) -> None:
        answer = await self.core.ensure(self.people[person], workspace)
        if answer.status_code == 200:
            machine_id = answer.json()["machine_id"]
            if machine_id not in self.claimed_by and machine_id not in {
                b.id for b in await self._pool()
            }:
                note("a person's box is made from scratch")
            self.claimed_by.setdefault(machine_id, (self.people[person].id, workspace))
            return
        assert answer.status_code in (409, 503), answer.text
        if "in use" in answer.text:
            note("a claim is refused at capacity")

    @rule(person=st.sampled_from(PEOPLE), workspace=st.sampled_from(WORKSPACES))
    def click(self, person: str, workspace: str) -> None:
        self.run(self._ensure(person, workspace))

    @rule(
        first=st.tuples(st.sampled_from(PEOPLE), st.sampled_from(WORKSPACES)),
        second=st.tuples(st.sampled_from(PEOPLE), st.sampled_from(WORKSPACES)),
    )
    def click_together(self, first: tuple[str, str], second: tuple[str, str]) -> None:
        async def both() -> None:
            await asyncio.gather(self._ensure(*first), self._ensure(*second))

        self.run(both())
        note("two people click at once")

    async def _operator_claim(self) -> bool:
        answer = await self.core.operator(
            "POST",
            "/claim",
            json={"template_revision": REVISION, "capabilities": CAPABILITIES},
        )
        if answer.status_code == 204:
            return False
        assert answer.status_code == 200, answer.text
        body = answer.json()
        self.held.append(
            Held(
                action_id=body["action_id"],
                token=body["claim_token"],
                kind=body["kind"],
                machine_id=body["machine_id"],
                namespace=body["namespace"],
            )
        )
        return True

    @rule(every=st.booleans())
    def operator_claims(self, every: bool) -> None:
        """The operator claims the next action, or every one open."""

        async def go() -> None:
            while await self._operator_claim() and every:
                pass

        self.run(go())

    async def _report(self, held: Held, result: str, failed_at: str | None) -> int:
        answer = await self.core.operator(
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

    async def _owner_writing(self, held: Held) -> int:
        answer = await self.core.operator(
            "POST",
            f"/actions/{held.action_id}/steps",
            json={"step": "owner_writing"},
            headers={"X-Claim-Token": held.token},
        )
        assert answer.status_code in (204, 409), answer.text
        if answer.status_code == 204:
            held.owner_reported = True
            self.owner_reported.add(held.machine_id)
        return answer.status_code

    @precondition(lambda self: self.held)
    @rule(
        pick=st.integers(min_value=0),
        how=st.sampled_from(
            [
                "done",
                "owner_then_done",
                "owner_then_fail",
                "fail",
                "owner_then_die",
                "die",
            ]
        ),
    )
    def operator_carries_on(self, pick: int, how: str) -> None:
        """The operator takes one action it holds a step further: reports it
        done or failed, writes a bind's owner first, or dies holding it."""
        held = self.held[pick % len(self.held)]

        async def go() -> None:
            if how == "die":
                self.held.remove(held)
                return
            if (
                held.kind == "bind"
                and how.startswith("owner_then")
                and not held.owner_reported
            ):
                if await self._owner_writing(held) != 204:
                    self.held.remove(held)
                    return
            if how == "owner_then_die":
                self.held.remove(held)
                return
            self.held.remove(held)
            if how in ("done", "owner_then_done"):
                if await self._report(held, "done", None) == 204:
                    if held.kind == "bind":
                        # A bind done has written its owner, whether or not
                        # it said so first.
                        self.owner_reported.add(held.machine_id)
                        note("a bind is done")
                    elif held.kind == "pool":
                        note("the operator makes a pool box")
            else:
                if held.owner_reported:
                    failed_at = "box_map_failed"
                else:
                    failed_at = (
                        "bind_closed" if held.kind == "bind" else "object_refused"
                    )
                if (
                    await self._report(held, "failed", failed_at) == 204
                    and held.kind == "bind"
                    and not held.owner_reported
                ):
                    note("a bind fails before its owner is written")

        self.run(go())

    @rule()
    def sweep(self) -> None:
        bound = set(self.owner_reported)
        self.run(self.core.sweep())
        machines = {m.id: m for m in self.run(self._machines())}
        for machine_id in bound:
            machine = machines.get(machine_id)
            if (
                machine is not None
                and machine.error_code == "bind_failed"
                and machine.desired_state == "deleted"
            ):
                note("a bind times out after its owner is written")

    @rule(seconds=st.sampled_from([20, 60, 95, 130, 310]))
    def time_passes(self, seconds: int) -> None:
        self.run(self.core.age(timedelta(seconds=seconds)))

    @rule(
        capacity=st.sampled_from([3, 4, 5, 10]),
        per_workspace=st.sampled_from([0, 1, 2, 3]),
        per_person=st.sampled_from([0, 1, 2]),
        pool=st.integers(min_value=0, max_value=3),
    )
    def limits_change(
        self, capacity: int, per_workspace: int, per_person: int, pool: int
    ) -> None:
        """An operator edits the limits; Core refuses to start with a pool
        that would leave fewer than two boxes for people (`config.py`)."""
        self.config.hosted_launch_capacity = capacity
        self.config.hosted_launch_capacity_per_workspace = per_workspace
        self.config.hosted_boxes_per_person = per_person
        self.config.hosted_pool_size = min(pool, capacity - 2)

    @precondition(lambda self: self.claimed_by)
    @rule(pick=st.integers(min_value=0))
    def scaler_asks_for_codes(self, pick: int) -> None:
        machine_id = list(self.claimed_by)[pick % len(self.claimed_by)]

        async def go() -> None:
            answer = await self.core.client.post(
                f"/hosted-controller/machines/{machine_id}/prepare",
                headers={"Authorization": "Bearer " + CONTROLLER_TOKEN},
                json={},
            )
            pool_box = machine_id in {b.id for b in await self._pool()}
            if answer.status_code == 200:
                codes = [
                    c
                    for c in answer.json().get("controllers", [])
                    if c.get("enrollment_code")
                ]
                if codes:
                    note("the scaler gets an enrolment code")
                    assert not pool_box or machine_id in self.owner_reported, (
                        f"a code for pool box {machine_id} before its owner was written"
                    )
                return
            assert answer.status_code in (404, 409), answer.text
            if pool_box and machine_id not in self.owner_reported:
                note("the scaler is refused a code before the owner is written")

        self.run(go())

    # ── Invariants ────────────────────────────────────────────────────────

    @invariant()
    def one_live_box(self) -> None:
        machines = self.run(self._machines())
        live = Counter(
            (m.owner_id, m.tenant_id)
            for m in machines
            if m.state != "deleted" and m.backend == "box"
        )
        doubled = {key: n for key, n in live.items() if n > 1}
        assert not doubled, (
            f"more than one live box for a person in a workspace: {doubled}"
        )
        for machine in machines:
            owner, _ = self.claimed_by.get(machine.id, (machine.owner_id, ""))
            assert machine.owner_id == owner, (
                f"machine {machine.id} changed hands: claimed by {owner}, now {machine.owner_id}"
            )
        for box in self.run(self._pool()):
            before = self.pool_seen.get(box.id)
            if before is not None:
                assert POOL_ORDER[box.state] >= POOL_ORDER[before], (
                    f"pool box {box.id} went back from {before} to {box.state}"
                )
                if box.state == "claimed" and before != "claimed":
                    assert before == "waiting", (
                        f"pool box {box.id} was claimed from {before}, not waiting"
                    )
            if box.state == "claimed" and before != "claimed":
                if box.id in self.claimed_by:
                    note("a person takes a waiting pool box")
            self.pool_seen[box.id] = box.state

    @invariant()
    def capacity_bounded(self) -> None:
        after = self.run(self._counts())
        before, self.before = self.before, after
        if after.total > before.total:
            assert after.total <= self.config.hosted_launch_capacity, (
                f"{after.total} boxes (live and pooled) against a capacity of "
                f"{self.config.hosted_launch_capacity}"
            )
        per_person = self.config.hosted_boxes_per_person
        for owner, n in after.per_person.items():
            if per_person and n > before.per_person.get(owner, 0):
                assert n <= per_person, f"{owner} has {n} boxes, over {per_person}"
        per_workspace = self.config.hosted_launch_capacity_per_workspace
        for tenant_id, n in after.per_workspace.items():
            if per_workspace and n > before.per_workspace.get(tenant_id, 0):
                assert n <= per_workspace, (
                    f"{tenant_id} has {n} boxes, over {per_workspace}"
                )

    @invariant()
    def serves_its_owner(self) -> None:
        machines = {m.id: m for m in self.run(self._machines())}
        for machine_id, (owner_id, workspace) in self.claimed_by.items():
            machine = machines.get(machine_id)
            if machine is None:
                continue
            assert machine.tenant_id == workspace, (
                f"machine {machine_id} claimed in {workspace} serves {machine.tenant_id}"
            )
        binds = self.run(
            scalars(
                self.factory,
                select(ServerAuditEvent).where(
                    ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_PROVISION,
                    ServerAuditEvent.details["phase"].astext == "requested",
                    ServerAuditEvent.details["kind"].astext == "bind",
                ),
            )
        )
        for bind in binds:
            details = bind.details or {}
            machine = machines.get(details["machine_id"])
            assert machine is not None, f"a bind for no machine: {details}"
            assert details["user"] == KEY.keyed_id(
                KeyedIdKind.USER, machine.owner_id
            ), f"the bind of {machine.id} names someone other than its owner"


def machine_on(url: str) -> type[HostedClaims]:
    """The machine, on the database at `url`."""
    return type("HostedClaimsOn", (HostedClaims,), {"url": url})
