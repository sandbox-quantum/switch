"""A Hypothesis state machine over Core and the box services on one cluster.

The real box operator, reaper and remover (`deploy/hosted/controller`) run
against Core's own routes (`hosted_core.py`) and a Kubernetes API server in
memory (`fake_cluster.py`): only their transport is replaced, so each service's
calls, checks and order are what runs. People click start in two workspaces;
the operator claims and makes boxes, fills the warm pool, binds pool boxes and
lists boxes for removal; the reaper deletes retired pool boxes; the remover
deletes listed ones; the box scaler reports what it sees; the cluster finishes
deleting what was deleted; the sweep runs and time passes. Any of those may
run in the middle of another service's step: just before one of its cluster
or Core calls (`interject`), which is where the races are.

The cluster refuses nothing here (`enforce_policies=False`): every request an
admission policy would refuse is kept, so a service relying on the backstop
is seen, not hidden.

After every step:

- `hosted.one-live-box`, the cluster's half: a namespace is the live box of
  at most one machine, and no service ever asked for anything the deployed
  policies refuse (the pool lists add-only, the box map's re-map rule).
- `hosted.box-serves-its-owner`, the operator's half: a live machine's box
  carries that machine's id, and a box-keyed one names its owner, the
  machine's owner, in `box-owners`.
- No person's box is deleted while it is theirs: a live machine's box is
  never terminating, and a namespace with an owner is deleted only once
  listed in `box-removals`. What Core counts gone is gone from the cluster.
"""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from email.message import Message
from typing import Any
from urllib.error import HTTPError, URLError

import hypothesis.strategies as st
from fake_cluster import FakeCluster, operator_kube, reaper_kube, remover_kube
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import invariant, rule
from sqlalchemy import select
from switch_hosted_controller.box_names import BOX_KEYED_NAMESPACE_RE
from switch_hosted_controller.box_operator import BoxOperator
from switch_hosted_controller.box_operator_main import OperatorCoreApi
from switch_hosted_controller.reaper import reap_once
from switch_hosted_controller.reaper_main import ReaperCoreApi
from switch_hosted_controller.remover import MACHINE_ANNOTATION, remove_once
from switch_hosted_controller.remover_main import RemoverCoreApi
from test_box_operator import cfg

from switch_core.db.models import CloudMachine, HostedPoolBox, User
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_removal import removal_state
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.switch_core.properties.hosted_core import (
    CONTROLLER_TOKEN,
    KEY,
    PROVISIONER_TOKEN,
    REAPER_TOKEN,
    REMOVER_TOKEN,
    HostedMachine,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

WORKSPACES = ("ws-a", "ws-b")
PEOPLE = ("p0", "p1", "p2")

# Where another step may cut in: just before the first call of the service's
# step that matches. Core calls by route, cluster calls by method and list.
CUT_INS = (
    "core:owner_writing",
    "core:is_open",
    "core:result",
    "core:removal_gone",
    "kube:box-owners",
    "kube:box-map",
    "kube:box-removals",
    "kube:delete",
)
OTHERS = ("reaper", "remover", "operator", "sweep", "bind_times_out", "scaler")

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a pool box is made",
    "a pool box is bound",
    "a box is made from scratch",
    "the reaper deletes a pool box",
    "Core counts a pool box gone",
    "the remover deletes a box",
    "Core counts a removal gone",
    "a step cuts into another",
    "a bind times out mid-bind",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


def _http_error(path: str, status: int, text: str) -> HTTPError:
    return HTTPError(f"https://switch.invalid{path}", status, text, Message(), None)


class _OverCore:
    """A service's Core client with only its transport replaced: the request
    goes to `HostedCore` over its ASGI client, and an error status raises
    `HTTPError` as urllib would."""

    machine: HostedCluster
    token: str

    def _send(self, method: str, path: str, body: Any, headers: dict[str, str]) -> Any:
        route = path.removeprefix("https://switch.example.com").removeprefix("/gateway")
        self.machine.cut_in("core", method, route)
        # The operator waits for work in its claim; here an empty claim answers
        # at once.
        route = route.replace("?wait_s=", "?wait_s=0&_was=")
        answer = self.machine.run(
            self.machine.core.client.request(
                method,
                route,
                headers={"Authorization": "Bearer " + self.token, **headers},
                content=None if body is None else json.dumps(body),
            )
        )
        if answer.status_code >= 400:
            raise _http_error(route, answer.status_code, answer.text)
        if "/removals/" in route and route.endswith("/gone"):
            note("Core counts a removal gone")
        if answer.status_code == 204 or not answer.content:
            return None
        return answer.json()


class OperatorCore(_OverCore, OperatorCoreApi):
    def __init__(self, machine: HostedCluster) -> None:
        self.machine, self.token = machine, PROVISIONER_TOKEN
        self._base = "/hosted-provisioner"

    def _call(
        self,
        path: str,
        body: dict | None = None,
        method: str = "POST",
        claim_token: str | None = None,
        timeout: float = 0,
    ) -> Any:
        headers = {"Content-Type": "application/json"}
        if claim_token is not None:
            headers["X-Claim-Token"] = claim_token
        return self._send(
            method,
            self._base + path,
            (body or {}) if method == "POST" else None,
            headers,
        )


class ReaperCore(_OverCore, ReaperCoreApi):
    def __init__(self, machine: HostedCluster) -> None:
        self.machine, self.token = machine, REAPER_TOKEN
        self._base = "/hosted-provisioner"

    def _call(self, method: str, path: str) -> Any:
        return self._send(
            method,
            self._base + path,
            {} if method == "POST" else None,
            {"Content-Type": "application/json"},
        )


class RemoverCore(_OverCore, RemoverCoreApi):
    def __init__(self, machine: HostedCluster) -> None:
        self.machine, self.token = machine, REMOVER_TOKEN
        self._base = "/hosted-provisioner"

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return self._send(
            method, self._base + path, body, {"Content-Type": "application/json"}
        )


def _core_route_matches(cut: str, method: str, route: str) -> bool:
    if cut == "core:owner_writing":
        return route.endswith("/steps")
    if cut == "core:is_open":
        return method == "GET" and "/actions/" in route
    if cut == "core:result":
        return route.endswith("/result")
    if cut == "core:removal_gone":
        return "/removals/" in route and route.endswith("/gone")
    return False


class HostedCluster(HostedMachine):
    def set_up(self) -> None:
        for workspace in WORKSPACES:
            self.run(make_workspace(self.factory, workspace))
        self.people: dict[str, User] = {
            name: self.run(make_member(self.factory, name, list(WORKSPACES)))
            for name in PEOPLE
        }
        self.enter(
            hosted_config(
                hosted_pool_size=2,
                hosted_launch_capacity=8,
                hosted_idle_stop_minutes=5,
            ),
            list(WORKSPACES),
        )
        self.cluster = FakeCluster.deployed(enforce_policies=False)
        self.operator = BoxOperator(
            OperatorCore(self), operator_kube(self.cluster), cfg()
        )
        self.reaper_core = ReaperCore(self)
        self.remover_core = RemoverCore(self)
        # A cut-in armed for the next step: (service, cut, other).
        self.armed: tuple[str, str, str] | None = None
        self.running: str | None = None
        self.seen_namespaces: set[str] = set()

    # ── Cutting in ────────────────────────────────────────────────────────

    def cut_in(self, kind: str, method: str, route: str) -> None:
        """Called before each Core call; the cluster calls its own hook."""
        if self.armed is None or self.armed[0] != self.running:
            return
        _, cut, other = self.armed
        if kind == "core" and _core_route_matches(cut, method, route):
            self.armed = None
            self._other(other)

    def _arm(self, service: str, cut: str | None, other: str) -> None:
        if cut is None:
            return
        self.armed = (service, cut, other)
        if cut.startswith("kube:"):
            target = cut.removeprefix("kube:")

            def when(call: Any) -> bool:
                if self.armed is None or self.armed[0] != self.running:
                    return False
                if target == "delete":
                    return call.verb == "delete" and call.resource == "namespaces"
                return call.verb == "update" and call.name == target

            def do() -> None:
                self.armed = None
                self._other(other)

            self.cluster.interject(when, do)

    def _other(self, other: str) -> None:
        note("a step cuts into another")
        saved, self.running = self.running, other
        try:
            if other == "reaper":
                self._reap()
            elif other == "remover":
                self._remove()
            elif other == "operator":
                self._operate()
            elif other == "sweep":
                self.run(self.core.sweep())
            elif other == "bind_times_out":
                if saved == "operator":
                    note("a bind times out mid-bind")
                self.run(self.core.age(timedelta(seconds=100)))
                self.run(self.core.sweep())
            elif other == "scaler":
                self._scaler("running")
        finally:
            self.running = saved

    def _service(self, name: str, step: Callable[[], None]) -> None:
        saved, self.running = self.running, name
        try:
            step()
        finally:
            self.running = saved

    # ── The services ──────────────────────────────────────────────────────

    def _operate(self) -> None:
        before = self._pool_states()
        mapped_before = set(self.cluster.list_entries("box-map"))
        # What `box_operator_main.run` catches: the round fails, and the next
        # one carries on from Core's record.
        try:
            self.operator.run_once()
        except (HTTPError, URLError, OSError, ValueError, KeyError):
            note("an operator round fails")
        after = self._pool_states()
        if any(
            state == "waiting" and before.get(box_id) == "requested"
            for box_id, state in after.items()
        ):
            note("a pool box is made")
        for machine_id in set(self.cluster.list_entries("box-map")) - mapped_before:
            note(
                "a pool box is bound"
                if after.get(machine_id) == "claimed"
                else "a box is made from scratch"
            )

    def _reap(self) -> None:
        # What `reaper_main` catches: the pass fails, and the next one starts over.
        try:
            counts = reap_once(self.reaper_core, reaper_kube(self.cluster))
        except AssertionError:
            raise
        except Exception:
            note("a reaper pass fails")
            return
        if counts["deleted"]:
            note("the reaper deletes a pool box")
        if counts["gone"]:
            note("Core counts a pool box gone")

    def _remove(self) -> None:
        try:
            counts = remove_once(self.remover_core, remover_kube(self.cluster))
        except AssertionError:
            raise
        except Exception:
            note("a remover pass fails")
            return
        if counts["deleted"]:
            note("the remover deletes a box")

    def _scaler(self, state: str) -> None:
        """The scaler's report on each of Core's boxes, at the revision it
        read: a box wanted deleted is at 0, so stopped."""

        async def go() -> None:
            for machine in await self._boxes():
                if machine.state == "deleted":
                    continue
                observed = "stopped" if machine.desired_state != "running" else state
                body: dict[str, Any] = {
                    "state": observed,
                    "revision": machine.revision,
                }
                if observed == "error":
                    body["error_code"] = "no_room"
                answer = await self.core.client.post(
                    f"/hosted-controller/machines/{machine.id}/observation",
                    headers={"Authorization": "Bearer " + CONTROLLER_TOKEN},
                    json=body,
                )
                assert answer.status_code == 200, answer.text

        self.run(go())

    # ── Reading ───────────────────────────────────────────────────────────

    async def _boxes(self) -> list[CloudMachine]:
        return await scalars(
            self.factory,
            select(CloudMachine)
            .where(CloudMachine.backend == "box")
            .order_by(CloudMachine.created_at, CloudMachine.id),
        )

    def _pool_states(self) -> dict[str, str]:
        boxes = self.run(scalars(self.factory, select(HostedPoolBox)))
        return {box.id: box.state for box in boxes}

    # ── Rules ─────────────────────────────────────────────────────────────

    @rule(person=st.sampled_from(PEOPLE), workspace=st.sampled_from(WORKSPACES))
    def click(self, person: str, workspace: str) -> None:
        answer = self.run(self.core.ensure(self.people[person], workspace))
        assert answer.status_code in (200, 409, 503), answer.text

    @rule(
        cut=st.sampled_from([None, None, *CUT_INS]),
        other=st.sampled_from(OTHERS),
    )
    def operator_runs(self, cut: str | None, other: str) -> None:
        self._arm("operator", cut, other)
        self._service("operator", self._operate)
        self.armed = None

    @rule(
        cut=st.sampled_from([None, "kube:delete"]),
        other=st.sampled_from(["operator", "sweep", "bind_times_out"]),
    )
    def reaper_runs(self, cut: str | None, other: str) -> None:
        self._arm("reaper", cut, other)
        self._service("reaper", self._reap)
        self.armed = None

    @rule(
        cut=st.sampled_from([None, "kube:delete"]),
        other=st.sampled_from(["operator", "sweep", "scaler"]),
    )
    def remover_runs(self, cut: str | None, other: str) -> None:
        self._arm("remover", cut, other)
        self._service("remover", self._remove)
        self.armed = None

    @rule(state=st.sampled_from(["running", "running", "stopped", "error"]))
    def scaler_reports(self, state: str) -> None:
        self._scaler(state)

    @rule(
        state=st.sampled_from(["running", "stopped", "error"]),
        rounds=st.integers(min_value=1, max_value=4),
        age_past_retention=st.booleans(),
    )
    def everyone_takes_a_turn(
        self, state: str, rounds: int, age_past_retention: bool = False
    ) -> None:
        """Each service once, in the order a box's removal needs them: the
        scaler, the sweep, the operator (which lists a box for removal), the
        remover, the cluster, the reaper. The way a box gets all the way
        out, which single steps chosen at random rarely do."""
        for _ in range(rounds):
            self._scaler(state)
            if age_past_retention and state == "stopped":
                self.run(self.core.age(timedelta(days=8)))
            self.run(self.core.sweep())
            self._service("operator", self._operate)
            self._service("remover", self._remove)
            self.cluster_finishes_deleting()
            self._service("reaper", self._reap)

    @rule()
    def cluster_finishes_deleting(self) -> None:
        self.cluster.finish_terminating()
        self.cluster.release_volumes()

    @rule()
    def sweep(self) -> None:
        self.run(self.core.sweep())

    @rule(seconds=st.sampled_from([30, 100, 700, 8 * 24 * 3600]))
    def time_passes(self, seconds: int) -> None:
        self.run(self.core.age(timedelta(seconds=seconds)))

    # ── Invariants ────────────────────────────────────────────────────────

    @invariant()
    def nothing_relies_on_the_backstop(self) -> None:
        assert not self.cluster.policy_refusals, (
            "a service asked for what admission refuses: "
            f"{[(r.call.account, r.call.method, r.call.name, r.messages) for r in self.cluster.policy_refusals]}"
        )
        assert not self.cluster.contract_refusals, (
            "a service made a call outside its contract: "
            f"{self.cluster.contract_refusals}"
        )

    @invariant()
    def a_live_box_is_its_owners(self) -> None:
        box_map = self.cluster.list_entries("box-map")
        owners = self.cluster.list_entries("box-owners")
        removals = self.cluster.list_entries("box-removals")
        namespaces = self.cluster.box_namespaces()
        self.seen_namespaces |= set(namespaces)
        live = [
            m
            for m in self.run(self._boxes())
            if m.desired_state != "deleted" and m.state != "deleted"
        ]
        holders: dict[str, str] = {}
        for machine in live:
            namespace = box_map.get(machine.id)
            if namespace is None or namespace in removals:
                continue
            assert namespace not in holders, (
                f"{namespace} is the live box of {holders[namespace]} and {machine.id}"
            )
            holders[namespace] = machine.id
            found = namespaces.get(namespace)
            assert found is not None, (
                f"machine {machine.id}'s box {namespace} is gone while it is live"
            )
            assert not self.cluster.terminating(namespace), (
                f"machine {machine.id}'s box {namespace} is being deleted while live"
            )
            annotations = (found.get("metadata") or {}).get("annotations") or {}
            assert annotations.get(MACHINE_ANNOTATION) == machine.id, (
                f"{namespace} is machine {machine.id}'s box but carries "
                f"{annotations.get(MACHINE_ANNOTATION)}"
            )
            if BOX_KEYED_NAMESPACE_RE.fullmatch(namespace):
                owner = KEY.keyed_id(KeyedIdKind.USER, machine.owner_id)
                assert owners.get(namespace) == owner, (
                    f"{namespace}, machine {machine.id}'s box, names "
                    f"{owners.get(namespace)} as its owner, not {owner}"
                )
        for namespace in owners:
            if namespace in self.seen_namespaces and (
                namespace not in namespaces or self.cluster.terminating(namespace)
            ):
                assert namespace in removals, (
                    f"{namespace} has an owner and was deleted without being "
                    "listed for removal"
                )

    @invariant()
    def what_core_counts_gone_is_gone(self) -> None:
        namespaces = self.cluster.box_namespaces()
        owners = self.cluster.list_entries("box-owners")
        for box in self.run(scalars(self.factory, select(HostedPoolBox))):
            if box.namespace is None:
                continue
            if box.state == "gone":
                assert box.namespace not in namespaces, (
                    f"Core counts pool box {box.id} gone but {box.namespace} is there"
                )
            if box.state in ("retiring", "gone"):
                # The reaper refuses a box with an owner, so one would never go.
                assert box.namespace not in owners, (
                    f"Core retired pool box {box.id}, but {box.namespace} has an owner"
                )
        for namespace, machine_id in self.cluster.list_entries("box-removals").items():
            if self.run(self._removal_state(machine_id)) == "gone":
                assert namespace not in namespaces, (
                    f"Core counts machine {machine_id}'s removal gone but "
                    f"{namespace} is there"
                )

    async def _removal_state(self, machine_id: str) -> str:
        with no_tenant():
            async with self.factory() as session:
                state = await removal_state(session, machine_id)
                await session.commit()
                return state


def machine_on(url: str) -> type[HostedCluster]:
    """The machine, on the database at `url`."""
    return type("HostedClusterOn", (HostedCluster,), {"url": url})
