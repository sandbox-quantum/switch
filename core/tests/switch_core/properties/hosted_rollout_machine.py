"""A Hypothesis state machine for the cluster's half of `hosted.rollout-spares-running`.

The box operator moves a box to a new image only while it sleeps: its update pass
(`box_image_rollout.rollout_pass`) reads the box's StatefulSet again just before
the write, skips it unless it is at zero replicas, and patches the image at the
`resourceVersion` it read, so a wake in between makes the API server refuse the
patch. The box scaler wakes and sleeps boxes through the StatefulSet's `scale`
subresource, which is a write to the same object.

Here the real services run on the fake cluster
(`deploy/hosted/controller/tests/fake_cluster.py`): the scaler's `reconcile_once`
on its own account, and two box operators' `rollout_once` (two replicas during
a rolling update, which nothing elects between), each with its own target
image and sharing the progress in `box-rollout`. Core is only what the scaler
reads from it, which boxes are wanted running. The pods come and go at the
kubelet. Cut-ins put a wake, or the other operator's pass, just before an
operator's image patch, after its read.

Checked after every step: every change the cluster made to a box's container
images was made with the StatefulSet at zero replicas, before and after.
"""

from __future__ import annotations

import base64
import contextlib
import logging
from collections import Counter
from typing import Any
from uuid import UUID

import hypothesis.strategies as st
from fake_cluster import (
    OPERATOR,
    Call,
    FakeCluster,
    OperatorKube,
    image_kube,
    scaler_kube,
)
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from switch_hosted_controller.box_image_update import BoxChanged, BoxImageKubeApi
from switch_hosted_controller.box_operator import BoxMapConflict, BoxOperator
from switch_hosted_controller.box_scaler import reconcile_once
from test_box_operator import FakeCore, cfg

BOXES = tuple(f"agents-box-k1-{i:016x}" for i in range(0x21, 0x24))
MACHINES = tuple(str(UUID(int=i + 1)) for i in range(len(BOXES)))
OLD = "registry.example/hosted-agents-box@sha256:" + "1" * 64
TARGETS = (
    "registry.example/hosted-agents-box@sha256:" + "2" * 64,
    "registry.example/hosted-agents-box@sha256:" + "3" * 64,
)
HOME = "switch-hosted"
READY_WITHIN_S = 60
WALL_START = 1_800_000_000.0

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a box is moved to a target image",
    "a wake refuses an image patch read before it",
    "a moved box wakes ready on its new image",
    "the operators' saved progress conflicts",
    "a canary goes first",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


class ScriptedCore:
    """What the scaler reads from Core: each box's machine, wanted running or stopped, at a revision moved by each
    change. Its observations are kept, not judged."""

    def __init__(self) -> None:
        self.wanted = dict.fromkeys(MACHINES, "stopped")
        self.revisions = dict.fromkeys(MACHINES, 1)
        self.observed: list[tuple[str, str, int]] = []

    def want(self, machine_id: str, desired: str) -> None:
        if self.wanted[machine_id] != desired:
            self.wanted[machine_id] = desired
            self.revisions[machine_id] += 1

    def machines(self) -> list[dict[str, Any]]:
        return [
            {
                "machine_id": machine_id,
                "desired_state": desired,
                "revision": self.revisions[machine_id],
                "state": "ready",
                "box_expected": True,
            }
            for machine_id, desired in self.wanted.items()
        ]

    def observe(
        self, machine_id: str, state: str, revision: int, *_: Any, **__: Any
    ) -> None:
        self.observed.append((machine_id, state, revision))


class RecordingImages(BoxImageKubeApi):
    def update_image(self, namespace: str, image: str, sts: dict | None = None) -> dict:
        try:
            patched: dict = super().update_image(namespace, image, sts)
        except BoxChanged:
            note("a wake refuses an image patch read before it")
            raise
        return patched


class RecordingOperatorKube(OperatorKube):
    def write_rollout_state(
        self,
        state: str,
        resource_version: str | None,
        progress: str | None,
        press_held: str | None = None,
    ) -> str:
        try:
            version: str = super().write_rollout_state(
                state, resource_version, progress, press_held
            )
        except BoxMapConflict:
            note("the operators' saved progress conflicts")
            raise
        return version


class _Swallowed(logging.Handler):
    """What the operator's update pass logs and goes on from: a pass not run, or progress not saved. The machine
    fails on either, so a broken pass is never taken for one that moved nothing."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.seen: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith(
            ("Box image update pass not run", "Box image update progress not saved")
        ):
            self.seen.append(message)


OPERATOR_LOG = logging.getLogger("switch_hosted_controller.box_operator")


def _image_patch_by_operator(call: Call) -> bool:
    return bool(
        call.account == OPERATOR
        and call.verb == "patch"
        and call.resource == "statefulsets"
        and call.subresource == ""
    )


class HostedRollout(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0
        self.swallowed = _Swallowed()
        OPERATOR_LOG.addHandler(self.swallowed)
        self.cluster = FakeCluster.deployed(enforce_policies=False)
        self.cluster.admin_put(
            f"/api/v1/namespaces/{HOME}/secrets/box-map",
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": "box-map",
                    "namespace": HOME,
                    "labels": {"app.kubernetes.io/managed-by": "switch-hosted"},
                },
                "type": "Opaque",
                "data": {
                    machine_id: base64.b64encode(namespace.encode()).decode()
                    for machine_id, namespace in zip(MACHINES, BOXES, strict=True)
                },
            },
        )
        for namespace in BOXES:
            self.cluster.admin_put(
                f"/api/v1/namespaces/{namespace}",
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {"name": namespace},
                },
            )
            self.cluster.admin_put(
                f"/apis/apps/v1/namespaces/{namespace}/statefulsets/box",
                {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "metadata": {"name": "box", "namespace": namespace},
                    "spec": {
                        "replicas": 0,
                        "template": {
                            "spec": {
                                "initContainers": [{"name": "starter", "image": OLD}],
                                "containers": [{"name": "box", "image": OLD}],
                            }
                        },
                    },
                    "status": {},
                },
            )
        self.core = ScriptedCore()
        self.scaler = scaler_kube(self.cluster)
        self.waiting: dict[str, float] = {}
        self.operators = [self._operator(TARGETS[0]) for _ in range(2)]

    # Whether a canary needs Core's word to prove a target (the default), with a Core that answers; or goes on
    # readiness and the soak, with a Core from before that doesn't.
    NEEDS_CORE = False

    def _core(self) -> FakeCore:
        core = FakeCore()
        if self.NEEDS_CORE:
            cluster = self.cluster

            def health(report: dict) -> dict:
                ready = []
                for ns in report["check"]:
                    sts = cluster.statefulset(ns)
                    if sts is not None and (sts.get("status") or {}).get(
                        "readyReplicas"
                    ):
                        ready.append(ns)
                return {
                    "image": report["image"],
                    "healthy": ready,
                    "not_healthy": [ns for ns in report["check"] if ns not in ready],
                    "generation": report.get("generation"),
                }

            core.health = health  # type: ignore[attr-defined]
        return core

    def _operator(self, target: str) -> BoxOperator:
        return BoxOperator(
            self._core(),
            RecordingOperatorKube(self.cluster, OPERATOR),
            self._config(target),
            clock=lambda: self.now,
            wall=lambda: WALL_START + self.now,
            rollout_kube=RecordingImages(image_kube(self.cluster)._call),
        )

    def _config(self, target: str) -> Any:
        return cfg(
            image=target,
            allowed_images=[OLD, *(t for t in TARGETS if t != target)],
            rollout={
                "canary": [BOXES[0]],
                "ready_within_s": READY_WITHIN_S,
                "canary_needs_core": self.NEEDS_CORE,
            },
        )

    # ── Core and the scaler ───────────────────────────────────────────────

    @rule(pick=st.integers(0, len(BOXES) - 1), running=st.booleans())
    def core_wants(self, pick: int, running: bool) -> None:
        self.core.want(MACHINES[pick], "running" if running else "stopped")

    @rule()
    def the_scaler_passes(self) -> None:
        reconcile_once(
            self.core,
            self.scaler,
            dict(zip(MACHINES, BOXES, strict=True)),
            self.waiting,
            now=lambda: self.now,
        )

    @rule(pick=st.integers(0, len(BOXES) - 1))
    def the_kubelet_syncs(self, pick: int) -> None:
        namespace = BOXES[pick]
        if self.cluster.kubelet(namespace):
            sts = self.cluster.statefulset(namespace)
            assert sts is not None
            images = {c["image"] for c in sts["spec"]["template"]["spec"]["containers"]}
            if sts["status"]["readyReplicas"] and images & set(TARGETS):
                note("a moved box wakes ready on its new image")

    # ── The operators ─────────────────────────────────────────────────────

    def _pass(self, which: int) -> None:
        before = len(self.cluster.template_changes)
        operator = self.operators[which]
        # Each call is its own update pass: the recheck gate is the operator's loop, not what's checked here.
        operator._rollout_checked = None
        operator.rollout_once()
        moved = self.cluster.template_changes[before:]
        if moved:
            note("a box is moved to a target image")
            if moved[0].namespace == BOXES[0]:
                note("a canary goes first")

    @rule(which=st.integers(0, 1))
    def an_operator_passes(self, which: int) -> None:
        self._pass(which)

    @rule(which=st.integers(0, 1), image=st.sampled_from(TARGETS))
    def an_operator_restarts_on_a_target(self, which: int, image: str) -> None:
        """A rolling update: one replica comes back with this target, its progress read from `box-rollout`."""
        self.operators[which] = self._operator(image)

    @rule(which=st.integers(0, 1), image=st.sampled_from(TARGETS))
    def an_operator_is_reconfigured(self, which: int, image: str) -> None:
        """The same replica, its target changed (and its progress reset by the next pass)."""
        operator = self.operators[which]
        operator._config = self._config(image)

    # ── Cut-ins ───────────────────────────────────────────────────────────

    @precondition(lambda self: len(self.cluster._interjections) < 2)
    @rule(pick=st.integers(0, len(BOXES) - 1))
    def a_wake_lands_before_the_next_image_patch(self, pick: int) -> None:
        """Core wants the box running, and the scaler scales it up, after an operator's read and before its patch."""

        def wake() -> None:
            self.core.want(MACHINES[pick], "running")
            self.the_scaler_passes()

        self.cluster.interject(_image_patch_by_operator, wake)

    @precondition(lambda self: len(self.cluster._interjections) < 2)
    @rule(which=st.integers(0, 1))
    def the_other_operator_passes_before_the_next_image_patch(self, which: int) -> None:
        """Operator `which` runs a whole pass between the other one's read and its patch."""
        self.cluster.interject(_image_patch_by_operator, lambda: self._pass(which))

    @rule(seconds=st.sampled_from([5, 61, READY_WITHIN_S * 3]))
    def time_passes(self, seconds: int) -> None:
        self.now += seconds

    def teardown(self) -> None:
        OPERATOR_LOG.removeHandler(self.swallowed)

    # ── The property ──────────────────────────────────────────────────────

    @invariant()
    def every_update_pass_ran(self) -> None:
        assert not self.swallowed.seen, self.swallowed.seen
        assert self.cluster.contract_refusals == [], self.cluster.contract_refusals
        assert self.cluster.policy_refusals == [], self.cluster.policy_refusals

    @invariant()
    def a_box_s_image_changes_only_at_zero_replicas(self) -> None:
        for change in self.cluster.template_changes:
            assert change.replicas_before == 0 and change.replicas_after == 0, (
                f"{change.namespace} moved from {change.before} to {change.after} at "
                f"{change.replicas_before} replica(s) ({change.ready_before} ready), "
                f"{change.replicas_after} after"
            )


def machine() -> type[HostedRollout]:
    return HostedRollout


class HostedRolloutWithCore(HostedRollout):
    """The safe default: a canary proves a target only on Core's word, from a Core that answers (healthy once the
    box is ready)."""

    NEEDS_CORE = True
