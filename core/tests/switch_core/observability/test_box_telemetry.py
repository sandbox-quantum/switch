"""The hosted agents v2 usage gauges, a box's CPU, the start's cluster steps
and the box routes' refusals: counts, fixed words and bounded numbers only."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from switch_core.gateway.cloud_controllers import (
    ENROLLED_KEY,
    START_KEY,
    STEPS_KEY,
    note_enrolled,
    note_start_steps,
)
from switch_core.gateway.hosted_controller import Observation, StartSteps
from switch_core.gateway.hosted_refusals import refusal
from switch_core.management.schemas import MachineStatus
from switch_core.observability.catalogue import (
    CATALOGUE,
    HOSTED_AGENTS_PER_BOX_MAX,
    HOSTED_BOX_CPU_USED,
    HOSTED_BOX_START_STEP_SECONDS,
    HOSTED_BOXES,
    HOSTED_BOXES_BY_AGENTS,
    HOSTED_ROUTE_REFUSALS,
)
from switch_core.observability.hosted import (
    AGENT_BUCKETS,
    BOX_STATES,
    REFUSED_ROUTES,
    ROUTE_REFUSALS,
    START_STAGES,
    START_STEPS,
    agent_bucket,
    box_state,
    record_box_report,
    record_route_refusal,
    record_start_steps,
    snapshot_of,
    snapshot_readings,
)
from switch_core.observability.metrics import MetricsRegistry
from tests.switch_core.observability.test_hosted_metrics import (
    CANARY,
    NOW,
    _box_agent,
    _box_row,
    _box_summary,
    _machine,
    _points,
    _row,
    registry,  # noqa: F401  (a fixture)
)


def _agents(n: int) -> dict[str, Any]:
    return _box_summary(_machine(sessions_running=0), [_box_agent()] * n)


class TestBoxState:
    @pytest.mark.parametrize(
        ("state", "desired", "running", "expected"),
        [
            ("ready", "running", 1, "in_use"),
            ("ready", "running", 0, "awake_idle"),
            ("stopped", "stopped", 0, "asleep"),
            ("stopping", "stopped", 0, "asleep"),
            ("ready", "stopped", 0, "asleep"),
            ("retained", "retained", 0, "retained"),
            ("stopped", "retained", 0, "retained"),
            ("queued", "running", 0, "starting"),
            ("provisioning", "running", 0, "starting"),
            ("stopped", "running", 0, "starting"),  # waking
            ("error", "running", 0, "error"),
            ("error", "retained", 0, "error"),
            ("deleting", "deleted", 0, None),
            ("ready", "deleted", 0, None),
        ],
    )
    def test_each_state(self, state, desired, running, expected) -> None:
        row = _box_row(state=state, desired=desired)
        assert box_state(row, running) == expected

    @pytest.mark.parametrize(
        ("agents", "bucket"),
        [(0, "0"), (1, "1"), (2, "2"), (3, "3-4"), (4, "3-4"), (5, "5-8"),
         (8, "5-8"), (9, "9+"), (500, "9+"), (-1, "0")],
    )  # fmt: skip
    def test_buckets(self, agents, bucket) -> None:
        assert agent_bucket(agents) == bucket


class TestBoxGauges:
    def test_boxes_by_state_and_agents(self) -> None:
        rows = [
            # in use: a fresh report with a session running
            _box_row("a", summary=_box_summary(_machine(), [_box_agent()] * 3)),
            # awake, idle
            _box_row("b", summary=_agents(1)),
            # asleep: its last report is old, but its agents still count
            _box_row(
                "c",
                state="stopped",
                desired="stopped",
                at=timedelta(hours=5),
                summary=_agents(9),
            ),
            # starting, never reported: in `boxes`, not in `boxes_by_agents`
            _box_row("d", state="provisioning", at=None),
            # being deleted: in neither
            _box_row("e", state="deleting", desired="deleted"),
            # a v1 machine: in neither
            _row("v", summary=_agents(2)),
        ]
        snap = snapshot_of(rows, NOW)
        assert snap.boxes == {
            "in_use": 1,
            "awake_idle": 1,
            "asleep": 1,
            "retained": 0,
            "starting": 1,
            "error": 0,
        }
        assert snap.boxes_by_agents == {
            "0": 0,
            "1": 1,
            "2": 0,
            "3-4": 1,
            "5-8": 0,
            "9+": 1,
        }
        assert snap.agents_per_box_max == 9

    def test_a_stale_report_doesnt_make_a_box_in_use(self) -> None:
        row = _box_row(at=timedelta(minutes=10))
        assert snapshot_of([row], NOW).boxes["awake_idle"] == 1

    def test_agents_across_workspaces_add_up(self) -> None:
        row = _box_row(summary=_agents(2))
        controllers = dict(row.heartbeat["controllers"])
        controllers["w2"] = {**controllers["w1"]}
        row = type(row)(**{**row.__dict__, "heartbeat": {"controllers": controllers}})
        snap = snapshot_of([row], NOW)
        assert snap.boxes_by_agents["3-4"] == 1
        assert snap.agents_per_box_max == 4

    def test_a_malformed_summary_counts_nothing_and_leaks_nothing(self) -> None:
        row = _box_row(summary={"agents": {CANARY: CANARY, "running:active": 2}})
        snap = snapshot_of([row], NOW)
        assert snap.boxes_by_agents["2"] == 1
        readings = list(snapshot_readings(snap))
        assert CANARY not in json.dumps([(r.value, r.attributes) for r in readings])

    def test_every_state_and_bucket_reads_even_at_zero(self) -> None:
        readings = list(snapshot_readings(snapshot_of([], NOW)))
        boxes = {r.attributes["state"] for r in readings if r.spec is HOSTED_BOXES}
        buckets = {
            r.attributes["agents"] for r in readings if r.spec is HOSTED_BOXES_BY_AGENTS
        }
        assert boxes == set(BOX_STATES)
        assert buckets == set(AGENT_BUCKETS)
        assert [r.value for r in readings if r.spec is HOSTED_AGENTS_PER_BOX_MAX] == [
            0.0
        ]

    def test_the_new_specs_are_catalogued_with_their_attributes(self) -> None:
        for spec, attributes in (
            (HOSTED_BOXES, {"state"}),
            (HOSTED_BOXES_BY_AGENTS, {"agents"}),
            (HOSTED_AGENTS_PER_BOX_MAX, set()),
            (HOSTED_BOX_CPU_USED, set()),
            (HOSTED_BOX_START_STEP_SECONDS, {"case", "step"}),
            (HOSTED_ROUTE_REFUSALS, {"route", "reason"}),
        ):
            assert CATALOGUE[spec.name] is spec
            assert spec.attributes == attributes


class TestBoxCpu:
    def test_recorded_for_a_box_within_bounds(self, registry: MetricsRegistry) -> None:  # noqa: F811
        record_box_report(_machine(cpu_used_percent=42.5), "box")
        record_box_report(_machine(cpu_used_percent=0), "box")
        for bad in (-1, 100.5, "50", True, None, float("nan")):
            record_box_report(_machine(cpu_used_percent=bad), "box")
        record_box_report(_machine(cpu_used_percent=50), "vm")
        points = _points(registry)[HOSTED_BOX_CPU_USED.name]
        assert points == [({}, 42.5)]

    def test_the_schema_bounds_it(self) -> None:
        base = {
            k: v
            for k, v in _machine().items()
            if k in MachineStatus.model_fields and k != "platform"
        }
        base["platform"] = {"os": "linux", "arch": "x64", "os_version": "6"}
        for good in (0, 12.5, 100):
            assert MachineStatus(**base, cpu_used_percent=good).cpu_used_percent == good
        for bad in (-0.1, 100.1):
            with pytest.raises(ValidationError):
                MachineStatus(**base, cpu_used_percent=bad)
        assert MachineStatus(**base).cpu_used_percent is None


class TestStartSteps:
    def test_only_fixed_steps_within_an_hour(self, registry: MetricsRegistry) -> None:  # noqa: F811
        record_start_steps(
            "wake",
            {
                "pod_created_to_scheduled": 1.5,
                "initialized_to_started": 0,
                "started_to_ready": 3601,
                CANARY: 2,
                "scaled_to_pod_created": True,  # type: ignore[dict-item]
            },
        )
        record_start_steps(CANARY, {"started_to_ready": 1})
        points = _points(registry)[HOSTED_BOX_START_STEP_SECONDS.name]
        assert sorted((p[0]["step"], p[1]) for p in points) == [
            ("initialized_to_started", 0.0),
            ("pod_created_to_scheduled", 1.5),
        ]
        assert {p[0]["case"] for p in points} == {"wake"}

    def test_the_observation_takes_only_the_declared_steps(self) -> None:
        steps = StartSteps(**dict.fromkeys(START_STEPS, 1.0))
        assert set(steps.model_dump()) == set(START_STEPS)
        for bad in (
            {CANARY: 1.0},
            {"started_to_ready": -1},
            {"started_to_ready": 3601},
        ):
            with pytest.raises(ValidationError):
                StartSteps(**bad)
        body = Observation.model_validate(
            {
                "state": "running",
                "revision": 3,
                "start_steps": {"pod_created_to_scheduled": 2.0},
            }
        )
        assert body.start_steps is not None
        assert body.start_steps.model_dump(exclude_none=True) == {
            "pod_created_to_scheduled": 2.0
        }

    def test_counted_once_per_revision_by_the_starts_case(self) -> None:
        machine = SimpleNamespace(
            backend="box",
            revision=4,
            first_ready_at=NOW,
            heartbeat={START_KEY: {"revision": 4, "case": "first_start"}},
        )
        assert note_start_steps(machine, 4) == "first_start"  # type: ignore[arg-type]
        assert machine.heartbeat[STEPS_KEY] == 4
        assert note_start_steps(machine, 4) is None  # type: ignore[arg-type]
        assert note_start_steps(machine, 3) is None  # type: ignore[arg-type]
        machine.revision = 5
        assert note_start_steps(machine, 5) == "wake"  # type: ignore[arg-type]
        v1 = SimpleNamespace(backend="vm", revision=1, heartbeat={})
        assert note_start_steps(v1, 1) is None  # type: ignore[arg-type]

    def test_steps_are_not_stages_of_the_total(self) -> None:
        assert not set(START_STEPS) & set(START_STAGES)


class TestEnrolled:
    def test_the_first_enrolment_at_a_revision_is_kept(self) -> None:
        machine = SimpleNamespace(backend="box", revision=2, heartbeat={"x": 1})
        note_enrolled(machine, NOW)  # type: ignore[arg-type]
        note_enrolled(machine, NOW + timedelta(seconds=9))  # type: ignore[arg-type]
        assert machine.heartbeat == {
            "x": 1,
            ENROLLED_KEY: {"revision": 2, "at": NOW.isoformat()},
        }
        machine.revision = 3
        later = NOW + timedelta(minutes=1)
        note_enrolled(machine, later)  # type: ignore[arg-type]
        assert machine.heartbeat[ENROLLED_KEY] == {
            "revision": 3,
            "at": later.isoformat(),
        }

    def test_nothing_for_a_v1_machine(self) -> None:
        machine = SimpleNamespace(backend="vm", revision=2, heartbeat=None)
        note_enrolled(machine, NOW)  # type: ignore[arg-type]
        assert machine.heartbeat is None

    def test_enrolled_is_a_stage_between_running_and_reported(self) -> None:
        stages = list(START_STAGES)
        assert (
            stages.index("box_running")
            < stages.index("controller_enrolled")
            < stages.index("controller_reported")
        )


class TestRouteRefusals:
    def test_counted_by_fixed_words(self, registry: MetricsRegistry) -> None:  # noqa: F811
        record_route_refusal("start", "paused")
        record_route_refusal(CANARY, CANARY)
        error = refusal("prepare", "not_bound", 409, "detail for the caller")
        assert (error.status_code, error.detail) == (409, "detail for the caller")
        points = sorted(
            (p[0]["route"], p[0]["reason"], p[1])
            for p in _points(registry)[HOSTED_ROUTE_REFUSALS.name]
        )
        assert points == [
            ("other", "other", 1.0),
            ("prepare", "not_bound", 1.0),
            ("start", "paused", 1.0),
        ]

    def test_the_words_have_no_overlap_with_free_text(self) -> None:
        for word in (*REFUSED_ROUTES, *ROUTE_REFUSALS):
            assert word.replace("_", "").isalpha()
