"""Tests for Phase 4 (Target-agnostic harness, cross-replica presence,
Quint ITF trace replay, gate extensions, and differential oracle):

- `properties/gate/gate.py` `divergences.yaml` validation and Rust assertion scanning
- `EphemeralBus` cross-replica fan-out and per-room ordering over `SignalBus`
- Quint ITF trace replay (`properties/specs/replay/`) against real Postgres
- Differential oracle (`properties/diff/oracle.py`) `python` vs `python` self-check
  and planted-divergence detection
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.transport.ephemeral import EPHEMERAL_SIGNAL_KIND, EphemeralBus
from switch_core.transport.types import InboundCustomEvent

REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return mod


if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))
from properties.specs.replay.itf import load_itf_trace  # noqa: E402
from properties.specs.replay.steering_driver import SteeringTraceDriver  # noqa: E402


def test_gate_divergences_manifest_and_rust_assertion_scanning(tmp_path: Path) -> None:
    """`gate.py` validates `properties/divergences.yaml` (catching bad authorities
    and duplicate ids) and discovers `antithesis_sdk::assert_*!` tags in `rust/**/*.rs`
    (including nested parentheses, while ignoring comments)."""
    gate = _load_module("_p4_gate", REPO_ROOT / "properties" / "gate" / "gate.py")

    # Live repo passes with zero problems.
    props, _ = gate.load_catalog(REPO_ROOT)
    by_id = {p.id: p for p in props}
    assert gate._divergences_problems(REPO_ROOT, by_id) == []

    # Planted broken divergences.yaml: bad authority + duplicate id.
    (tmp_path / "properties").mkdir(parents=True)
    (tmp_path / "properties" / "divergences.yaml").write_text(
        "divergences:\n"
        "  - id: div.dup\n"
        "    area: api\n"
        "    target_a_behavior: a\n"
        "    target_b_behavior: b\n"
        "    authority: properties/contracts/does-not-exist.json\n"
        "    status: temporary\n"
        "  - id: div.dup\n"
        "    area: api\n"
        "    target_a_behavior: a\n"
        "    target_b_behavior: b\n"
        "    authority: bus.room-seq-dense\n"
        "    status: intentional\n",
        encoding="utf-8",
    )
    problems = gate._divergences_problems(tmp_path, by_id)
    assert any("duplicate divergence id 'div.dup'" in p for p in problems), problems
    assert any(
        "neither a catalog property ID nor an existing file" in p for p in problems
    ), problems

    # Rust Antithesis assertion scanning handles nested parens and strips comments.
    rust_file = tmp_path / "rust" / "src" / "bus.rs"
    rust_file.parent.mkdir(parents=True)
    rust_file.write_text(
        'antithesis_sdk::assert_always!(seqs.is_sorted(), "bus.room-seq-dense: monotonic");\n'
        'assert_unreachable!("delivery.no-silent-loss: gap without drop");\n'
        '// assert_always!(true, "delivery.decided-at-write: commented out");\n'
        '/* assert_unreachable!("bridge.no-echo-loop: block comment"); */\n',
        encoding="utf-8",
    )
    tags, tag_problems = gate.find_tags(tmp_path)
    assert tag_problems == []
    assert any(
        t.level == "system" and t.file == "rust/src/bus.rs"
        for t in tags["bus.room-seq-dense"]
    )
    assert any(
        t.level == "system" and t.file == "rust/src/bus.rs"
        for t in tags["delivery.no-silent-loss"]
    )
    assert "delivery.decided-at-write" not in tags
    assert "bridge.no-echo-loop" not in tags


async def test_ephemeral_bus_cross_replica_signal_fanout_and_ordering() -> None:
    """Presence published on Replica A's `EphemeralBus` fans out over
    `SignalBus` (`ephemeral.event`) to watchers on Replica B in strict
    per-room arrival order (e.g. `busy` then `idle` never reorders even when
    the first handler awaits)."""

    class _FakeSignalBus:
        def __init__(self, peers: list[_FakeSignalBus], name: str) -> None:
            self.name = name
            self.peers = peers
            self.handlers: dict[str, Any] = {}
            self.peers.append(self)

        def handle(self, kind: str, handler: Any) -> None:
            self.handlers[kind] = handler

        def publish(self, kind: str, **fields: Any) -> None:
            for other in self.peers:
                if other is not self and kind in other.handlers:
                    other.handlers[kind](fields)

    network: list[_FakeSignalBus] = []
    bus_a = EphemeralBus(_FakeSignalBus(network, "replica-1"))
    bus_b = EphemeralBus(_FakeSignalBus(network, "replica-2"))

    seen_a: list[str] = []
    seen_b: list[str] = []

    async def _on_a(ev: InboundCustomEvent) -> None:
        seen_a.append(str(ev.content["state"]))

    async def _on_b(ev: InboundCustomEvent) -> None:
        state = str(ev.content["state"])
        if state == "busy":
            await asyncio.sleep(0.03)
        seen_b.append(state)

    bus_a.subscribe("!room-1:test", _on_a)
    bus_b.subscribe("!room-1:test", _on_b)

    await bus_a.publish(
        "!room-1:test",
        InboundCustomEvent(
            room_id="!room-1:test",
            event_id="$presence-1",
            sender="@agent:test",
            event_type="com.switch.runtime_state",
            content={"state": "busy"},
            timestamp=1700000000000,
        ),
    )
    await bus_a.publish(
        "!room-1:test",
        InboundCustomEvent(
            room_id="!room-1:test",
            event_id="$presence-2",
            sender="@agent:test",
            event_type="com.switch.runtime_state",
            content={"state": "idle"},
            timestamp=1700000000050,
        ),
    )
    await asyncio.sleep(0.08)

    assert seen_a == ["busy", "idle"]
    assert seen_b == ["busy", "idle"]
    assert EPHEMERAL_SIGNAL_KIND == "ephemeral.event"


@pytest.mark.parametrize(
    "trace_name",
    [
        "steering-steer-seed42.itf.json",
        "steering-queue-seed7.itf.json",
    ],
)
async def test_quint_itf_steering_traces_replay_against_postgres(
    session_factory: async_sessionmaker[AsyncSession],
    trace_name: str,
) -> None:
    """Seeded Quint ITF traces from `steering.qnt` replay step-by-step against
    real Postgres `AgentSessionActivityService` with matching projected state."""
    replay_dir = REPO_ROOT / "properties" / "specs" / "replay"
    trace = load_itf_trace(replay_dir / "traces" / trace_name)
    assert len(trace.steps) >= 5
    driver = SteeringTraceDriver(session_factory)
    result = await driver.replay(trace)
    assert result.steps_replayed == len(trace.steps)
    assert "init" in result.actions_seen


async def test_differential_oracle_python_vs_python_and_divergences() -> None:
    """Differential oracle self-check:
    1. Two identical Python ASGI targets produce 0 unexpected diffs (even with
       distinct UUIDs and timestamps).
    2. An unlisted response diff fails `report.ok`.
    3. A matching `DivergenceRule` classifies the diff under `matched_divergences`
       so `report.ok` becomes True."""
    oracle = _load_module("_p4_oracle", REPO_ROOT / "properties" / "diff" / "oracle.py")

    def _make_app(*, status_override: int = 200, extra_field: bool = False) -> FastAPI:
        app = FastAPI()

        @app.get("/health")
        async def health() -> dict[str, Any]:
            return {
                "status": "ok",
                "request_id": "11111111-1111-4111-8111-111111111111"
                if not extra_field
                else "22222222-2222-4222-8222-222222222222",
                "timestamp": "2026-12-15T10:00:00Z"
                if not extra_field
                else "2026-12-15T10:05:00Z",
            }

        @app.post("/items")
        async def items() -> Any:
            body: dict[str, Any] = {"ok": True}
            if extra_field:
                body["target_b_only"] = True
            return JSONResponse(body, status_code=status_override)

        return app

    workload = [
        oracle.WorkloadRequest("GET", "/health"),
        oracle.WorkloadRequest("POST", "/items", json_body={"name": "a"}),
    ]

    # 1. Python vs Python self-check -> 0 diffs.
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app()), base_url="http://target-a"
        ) as a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app()), base_url="http://target-b"
        ) as b,
    ):
        report = await oracle.run_differential(a, b, workload)
        assert report.ok is True
        assert report.unexpected_diffs == []
        assert report.total_requests == 2

    # 2. Planted divergence (status 200 vs 422) fails when unlisted.
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app(status_override=200)),
            base_url="http://target-a",
        ) as a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app(status_override=422)),
            base_url="http://target-b",
        ) as b,
    ):
        unlisted = await oracle.run_differential(a, b, workload)
        assert unlisted.ok is False
        assert len(unlisted.unexpected_diffs) == 1
        assert unlisted.unexpected_diffs[0].kind == "status"

        # 3. Matching DivergenceRule scoped to kind="status" classifies it.
        status_rule = [
            oracle.DivergenceRule(
                id="div.items-strict-422",
                area="api",
                status="intentional",
                method="POST",
                path_prefix="/items",
                kind="status",
            )
        ]
        classified = await oracle.run_differential(
            a, b, workload, divergences=status_rule
        )
        assert classified.ok is True
        assert len(classified.matched_divergences) == 1
        assert classified.matched_divergences[0].divergence_id == "div.items-strict-422"

    # 3b. A status-scoped rule must NOT mask an unrelated body diff, while a
    # field-scoped body rule matches only when that field is the sole diff.
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app(extra_field=False)),
            base_url="http://target-a",
        ) as a,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_make_app(extra_field=True)),
            base_url="http://target-b",
        ) as b,
    ):
        not_masked = await oracle.run_differential(
            a, b, workload, divergences=status_rule
        )
        assert not_masked.ok is False
        assert len(not_masked.unexpected_diffs) == 1
        assert not_masked.unexpected_diffs[0].kind == "body"

        field_rule = [
            oracle.DivergenceRule(
                id="div.items-extra-field",
                area="api",
                status="temporary",
                method="POST",
                path_prefix="/items",
                kind="body",
                field="target_b_only",
            )
        ]
        matched_field = await oracle.run_differential(
            a, b, workload, divergences=field_rule
        )
        assert matched_field.ok is True
        assert len(matched_field.matched_divergences) == 1

    # 4. Snapshot comparison is order-independent, preserves bijective UUID
    # identity across tables, and detects both row diffs and wrong-object UUIDs.
    u_a1 = "11111111-1111-4111-8111-111111111111"
    u_a2 = "33333333-3333-4333-8333-333333333333"
    u_b1 = "22222222-2222-4222-8222-222222222222"
    u_b2 = "44444444-4444-4444-8444-444444444444"
    snap_a = {
        "rooms": [{"id": u_a1, "name": "ops"}, {"id": u_a2, "name": "eng"}],
        "messages": [{"room_id": u_a1, "body": "hi"}],
    }
    snap_b = {
        # Reversed row order in rooms, distinct UUIDs, same FK target ("ops").
        "rooms": [{"id": u_b2, "name": "eng"}, {"id": u_b1, "name": "ops"}],
        "messages": [{"room_id": u_b1, "body": "hi"}],
    }
    assert oracle.compare_snapshots(snap_a, snap_b) == []

    # Same rows, but message points to the WRONG room UUID ("eng" instead of "ops").
    snap_wrong_fk = {
        "rooms": [{"id": u_b2, "name": "eng"}, {"id": u_b1, "name": "ops"}],
        "messages": [{"room_id": u_b2, "body": "hi"}],
    }
    fk_diffs = oracle.compare_snapshots(snap_a, snap_wrong_fk)
    assert len(fk_diffs) == 1


def test_property_models_runner_shards_cover_all_checks_and_mutants() -> None:
    """`properties/specs/run.py --shard K/N` partitions `CHECKS` and `MUTANTS`
    disjointly and exhaustively across all N shards."""
    runner = _load_module(
        "_p4_specs_run", REPO_ROOT / "properties" / "specs" / "run.py"
    )
    total = 6
    seen_checks: list[str] = []
    seen_mutants: list[str] = []
    for k in range(1, total + 1):
        shard = runner._parse_shard(f"{k}/{total}")
        seen_checks.extend(m for m, _ in runner._take_shard(runner.CHECKS, shard))
        seen_mutants.extend(m for m, _ in runner._take_shard(runner.MUTANTS, shard))
    assert sorted(seen_checks) == sorted(m for m, _ in runner.CHECKS)
    assert len(seen_checks) == len(runner.CHECKS)
    assert sorted(seen_mutants) == sorted(m for m, _ in runner.MUTANTS)
    assert len(seen_mutants) == len(runner.MUTANTS)
