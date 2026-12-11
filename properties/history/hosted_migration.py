"""History checks for moves from a v1 machine to a box: what a migration end-to-end run left in Core's database.

The run (`deploy/hosted/migration-e2e/run_e2e.sh`) moves one person with Core's real CLI, step by step, against a
throwaway Postgres with Core's schema, and the copy on a local cluster; with a trap or `--rollback-from` it fails or
rolls back on purpose. Whatever it did, the move left a record (the person's `hosted_migrations` row), an audit trail
of its steps, the machine row, each workspace's controller and hold, and the agents. This reads them once, with the
agents the run seeded (`--agents`, `{agent_id: tenant_id}`) and the keyed-id key the audit names the person by
(`--keyed-id-key`, the file Core reads, `VISIBILITY_KEYED_ID_KEY_PATH`), and checks `hosted.migration-all-or-back` on the whole:

- the audited steps of each person's move follow the move's edges, one after another, and end at the row's step;
- a move at a holding step keeps the machine stopped for the migration; a move done or cleaned left a box; a move
  rolled back left the v1 machine on its own instance and disk, and, past the flip, its box named for removal;
- a move released, finished or rolled back holds no agent on a controller (`moving_from_controller_id`), and each
  workspace's agents are on its controller unless that controller is revoked;
- every seeded agent is still there, in its workspace, under its id;
- the person has one machine, the one moved: no claim was granted beside the move.

    DB_HOST=... DB_PORT=... DB_USER=... DB_PASSWORD=... DB_NAME=... \\
        uv run --project core python properties/history/hosted_migration.py --agents agents.json \\
        --keyed-id-key keyed-id.key

Exits 1 with one line per violation, and fails a history with no move in it. Prints ids and step names only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import asyncpg

from switch_core.visibility.keyed_id import KeyedIdKind, load_key

PROPERTY = "hosted.migration-all-or-back"
AFTER_FLIP = ("flipped", "holding", "held", "copy_failed", "copied", "released")
HOLDING = frozenset(
    {"freezing", "frozen", "snapshot", "holding", "held", "copy_failed", "copied"}
)
FINISHED = frozenset({"done", "rolled_back", "cleaned"})
# The move's edges. `None` is before the first step; a retry starts again from a rollback.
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
STEP_ACTIONS = (
    "hosted.migration_started",
    "hosted.migration_step",
    "hosted.migration_done",
    "hosted.migration_rolled_back",
    "hosted.migration_retried",
    "hosted.migration_cleaned",
)
TO_REMOVE = "hosted.box_to_remove"


@dataclass(frozen=True)
class Move:
    owner_id: str
    machine_id: str
    step: str
    rolled_back_from: str | None
    v1_instance_id: str | None
    v1_data_volume_id: str | None


@dataclass(frozen=True)
class Machine:
    id: str
    owner_id: str
    backend: str
    state: str
    desired_state: str
    stop_reason: str | None
    instance_id: str | None
    data_volume_id: str | None


@dataclass(frozen=True)
class Workspace:
    machine_id: str
    tenant_id: str
    controller_id: str | None
    moving_from_controller_id: str | None


@dataclass(frozen=True)
class Agent:
    id: str
    tenant_id: str
    controller_id: str | None


@dataclass(frozen=True)
class StepEvent:
    """One audited step: the person (by keyed id), the step it reached, and when, in the audit's order."""

    person: str
    action: str
    step: str
    at: datetime
    seq: int


@dataclass
class History:
    moves: dict[str, Move] = field(default_factory=dict)
    machines: dict[str, Machine] = field(default_factory=dict)
    workspaces: list[Workspace] = field(default_factory=list)
    agents: dict[str, Agent] = field(default_factory=dict)
    revoked: set[str] = field(default_factory=set)
    steps: list[StepEvent] = field(default_factory=list)
    named_for_removal: set[str] = field(default_factory=set)
    seeded: dict[str, str] = field(default_factory=dict)
    owner_of: Callable[[str], str] = lambda user_id: ""


CHECKS: list[tuple[str, Callable[[History], list[str]]]] = []


def checks(
    property_id: str,
) -> Callable[[Callable[[History], list[str]]], Callable[[History], list[str]]]:
    """Register a check of the property `property_id`, which the gate reads."""

    def register(
        check: Callable[[History], list[str]],
    ) -> Callable[[History], list[str]]:
        CHECKS.append((property_id, check))
        return check

    return register


async def read_core(connection: asyncpg.Connection, history: History) -> None:
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        history.moves = {
            row["owner_id"]: Move(**dict(row))
            for row in await connection.fetch(
                "SELECT owner_id, machine_id, step, rolled_back_from, v1_instance_id, v1_data_volume_id "
                "FROM hosted_migrations"
            )
        }
        owners = list(history.moves)
        history.machines = {
            row["id"]: Machine(**dict(row))
            for row in await connection.fetch(
                "SELECT id, owner_id, backend, state, desired_state, stop_reason, instance_id, data_volume_id "
                "FROM cloud_machines WHERE owner_id = ANY($1::text[])",
                owners,
            )
        }
        machine_ids = [m.machine_id for m in history.moves.values()]
        history.workspaces = [
            Workspace(**dict(row))
            for row in await connection.fetch(
                "SELECT machine_id, tenant_id, controller_id, moving_from_controller_id "
                "FROM machine_workspaces WHERE machine_id = ANY($1::text[])",
                machine_ids,
            )
        ]
        history.agents = {
            row["id"]: Agent(**dict(row))
            for row in await connection.fetch(
                "SELECT id, tenant_id, controller_id FROM agent_definitions WHERE owner_id = ANY($1::text[])",
                owners,
            )
        }
        history.revoked = {
            row["id"]
            for row in await connection.fetch(
                "SELECT id FROM agent_controllers WHERE revoked_at IS NOT NULL AND owner_id = ANY($1::text[])",
                owners,
            )
        }
        history.steps = [
            StepEvent(row["target_id"], row["action"], row["step"], row["at"], i)
            for i, row in enumerate(
                await connection.fetch(
                    "SELECT target_id, action, details->>'step' AS step, occurred_at AS at "
                    "FROM server_audit_events WHERE action = ANY($1::text[]) ORDER BY occurred_at, id",
                    list(STEP_ACTIONS),
                )
            )
        ]
        history.named_for_removal = {
            row["machine_id"]
            for row in await connection.fetch(
                "SELECT DISTINCT details->>'machine_id' AS machine_id FROM server_audit_events WHERE action = $1",
                TO_REMOVE,
            )
        }


@checks("hosted.migration-all-or-back")
def steps_follow_the_edges(history: History) -> list[str]:
    """Each move's audited steps, in order, each one an edge from the one before, ending at the row's step. A retry
    is recorded at the rollback it starts again from; the freeze after it is the next step."""
    found = []
    by_person: dict[str, list[StepEvent]] = defaultdict(list)
    for event in history.steps:
        by_person[event.person].append(event)
    for move in sorted(history.moves.values(), key=lambda m: m.owner_id):
        before: str | None = None
        for event in sorted(
            by_person.get(history.owner_of(move.owner_id), []), key=lambda e: e.seq
        ):
            if event.action == "hosted.migration_retried":
                if before != "rolled_back" or event.step != "rolled_back":
                    found.append(
                        f"move of {move.machine_id}: a retry at {event.at.isoformat()} after {before}, "
                        f"recorded at {event.step}"
                    )
                continue
            if event.step not in EDGES.get(before, set()):
                found.append(
                    f"move of {move.machine_id}: {event.action} at {event.at.isoformat()} went from {before} "
                    f"to {event.step}"
                )
            before = event.step
        if before != move.step:
            found.append(
                f"move of {move.machine_id}: the audit ends at {before}, the record at {move.step}"
            )
    return found


@checks("hosted.migration-all-or-back")
def each_step_leaves_what_it_should(history: History) -> list[str]:
    found = []
    for move in sorted(history.moves.values(), key=lambda m: m.owner_id):
        machine = history.machines.get(move.machine_id)
        if machine is None or machine.state == "deleted":
            found.append(f"move at {move.step}: its machine {move.machine_id} is gone")
            continue
        where = f"move of {machine.id} at {move.step}"
        if move.step in HOLDING and (machine.desired_state, machine.stop_reason) != (
            "stopped",
            "migration",
        ):
            found.append(
                f"{where}: the machine is wanted {machine.desired_state} ({machine.stop_reason})"
            )
        if move.step in ("done", "cleaned") and machine.backend != "box":
            found.append(f"{where}: it left a {machine.backend}")
        if move.step == "rolled_back":
            if (machine.backend, machine.instance_id, machine.data_volume_id) != (
                "vm",
                move.v1_instance_id,
                move.v1_data_volume_id,
            ):
                found.append(
                    f"{where}: it left a {machine.backend} on instance {machine.instance_id} and disk "
                    f"{machine.data_volume_id}, not the v1 machine's {move.v1_instance_id} and "
                    f"{move.v1_data_volume_id}"
                )
            if (
                move.rolled_back_from in AFTER_FLIP
                and machine.id not in history.named_for_removal
            ):
                found.append(
                    f"{where}: rolled back from {move.rolled_back_from}, its box isn't named for removal"
                )
        workspaces = [w for w in history.workspaces if w.machine_id == machine.id]
        if not workspaces:
            found.append(f"{where}: no workspace left on the machine")
        if move.step in FINISHED | {"released"}:
            for w in workspaces:
                if w.moving_from_controller_id is not None:
                    found.append(
                        f"{where}: workspace {w.tenant_id} still holds its agents on controller "
                        f"{w.moving_from_controller_id}"
                    )
                if w.controller_id in history.revoked:
                    continue
                for agent in sorted(history.agents.values(), key=lambda a: a.id):
                    if (
                        agent.tenant_id == w.tenant_id
                        and agent.controller_id != w.controller_id
                    ):
                        found.append(
                            f"{where}: agent {agent.id} is on controller {agent.controller_id}, workspace "
                            f"{w.tenant_id}'s is {w.controller_id}"
                        )
    return found


@checks("hosted.migration-all-or-back")
def agents_keep_their_ids(history: History) -> list[str]:
    found = []
    for agent_id, tenant_id in sorted(history.seeded.items()):
        agent = history.agents.get(agent_id)
        if agent is None:
            found.append(f"agent {agent_id} of workspace {tenant_id} is gone")
        elif agent.tenant_id != tenant_id:
            found.append(
                f"agent {agent_id} moved from workspace {tenant_id} to {agent.tenant_id}"
            )
    return found


@checks("hosted.migration-all-or-back")
def no_claim_beside_the_move(history: History) -> list[str]:
    found = []
    for move in sorted(history.moves.values(), key=lambda m: m.owner_id):
        others = sorted(
            m.id
            for m in history.machines.values()
            if m.owner_id == move.owner_id
            and m.id != move.machine_id
            and m.state != "deleted"
        )
        if others:
            found.append(
                f"move of {move.machine_id}: its person also has machine(s) {', '.join(others)}"
            )
    return found


def violations(history: History) -> list[str]:
    return [
        f"{property_id}: {line}"
        for property_id, check in CHECKS
        for line in check(history)
    ]


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agents",
        type=Path,
        required=True,
        help="the agents the run seeded: {agent_id: tenant_id}",
    )
    parser.add_argument("--keyed-id-key", type=Path, required=True)
    parser.add_argument("--keyed-id-version", default="k1")
    args = parser.parse_args(argv)
    names = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")
    missing = [name for name in names if name not in os.environ]
    if missing:
        print(f"history: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    key = load_key(args.keyed_id_key, args.keyed_id_version)
    history = History(
        seeded=json.loads(args.agents.read_text()),
        owner_of=lambda user_id: key.keyed_id(KeyedIdKind.USER, user_id),
    )
    connection = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
    )
    try:
        await read_core(connection, history)
    finally:
        await connection.close()
    found = violations(history)
    if not history.moves or not history.steps:
        found.append("history: no move to check, so the run proves nothing")
    for line in found:
        print(line)
    steps = ", ".join(f"{m.machine_id} at {m.step}" for m in history.moves.values())
    print(
        f"history: {len(history.moves)} move(s) ({steps}), {len(history.steps)} audited steps, "
        f"{len(history.seeded)} seeded agents; {len(found)} violations"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
