"""History checks for hosted boxes: what a finished system-lane run left in Core's database and in the cluster.

The run's end state is read once into a `History`: Core's machines, pool boxes, the workspaces' controllers and the
boxes Core asked for, and the cluster's lists (`box-map`, `box-owners`, `box-removals`) and box namespaces, as
`kubectl get namespaces,secrets,networkpolicies -A -o json` printed them after the run. Each check states a property
of the whole of it. They look at the end state, not the steps: the models (`specs/hosted_bind.qnt`) and the state
machines (`core/tests/switch_core/properties/hosted_*_machine.py`) check the steps. What this level adds is that the
real services, on the RBAC the cluster contract records, on a real API server, left a state that keeps them.

    DB_HOST=... DB_PORT=... DB_OWNER_USER=... DB_OWNER_PASSWORD=... DB_NAME=... \\
        uv run --project core python properties/history/hosted.py --cluster cluster.json --keyed-id-key key

reads every tenant, so it connects as the schema owner, and exits 1 with one line per violation. `--keyed-id-key`
is the file Core reads its keyed-id key from (`VISIBILITY_KEYED_ID_KEY_PATH`), to work out the owner a box's entry
must name. No secret value is printed: only machine ids, namespaces and keyed ids. `--json` prints one object (the
counts of what was read, and the violations) and exits 0 whenever it could read.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncpg

from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind

HOME = "switch-hosted"
KEYED_ID = r"k1-[0-9a-f]{16}"
BOX_KEYED_RE = re.compile(rf"agents-box-{KEYED_ID}")
USER_KEYED_RE = re.compile(rf"agents-user-{KEYED_ID}")
MACHINE_ANNOTATION = "switch.dev/machine-id"
ENROL_SECRET, LOGIN_SECRET, AGENT_EGRESS = (
    "switch-enrol",
    "switch-proxy-login",
    "agent-egress",
)
BOX_PROVISION = "hosted.box_provision"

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


@dataclass(frozen=True)
class Machine:
    id: str
    owner_id: str
    tenant_id: str | None
    state: str
    desired_state: str

    @property
    def live(self) -> bool:
        return self.state != "deleted" and self.desired_state != "deleted"


@dataclass(frozen=True)
class Controller:
    """A workspace's controller on a machine, as `machine_workspaces` names it."""

    machine_id: str
    workspace_tenant_id: str
    workspace_owner_id: str
    controller_id: str
    controller_owner_id: str | None
    controller_tenant_id: str | None


@dataclass(frozen=True)
class Namespace:
    """A box namespace, with only what the checks need: never a secret's value."""

    name: str
    machine_annotation: str | None
    terminating: bool
    has_code: bool
    has_login: bool
    has_egress: bool


@dataclass
class History:
    machines: dict[str, Machine] = field(default_factory=dict)
    pool_namespaces: dict[str, str] = field(
        default_factory=dict
    )  # pool box id -> its namespace
    controllers: list[Controller] = field(default_factory=list)
    # (machine id, the user keyed id it names), for each box Core asked for for a person: a new box or a bind
    asks: list[tuple[str, str]] = field(default_factory=list)
    box_map: dict[str, str] = field(default_factory=dict)
    box_owners: dict[str, str] = field(default_factory=dict)
    removals: dict[str, str] = field(default_factory=dict)
    namespaces: dict[str, Namespace] = field(default_factory=dict)
    owner_of: Callable[[str], str] = lambda user_id: ""


def _decoded(secret: dict[str, Any] | None) -> dict[str, str]:
    return {
        k: base64.b64decode(v).decode().strip()
        for k, v in ((secret or {}).get("data") or {}).items()
    }


def read_cluster(listed: dict[str, Any], history: History) -> None:
    """The lists and the box namespaces from `kubectl get namespaces,secrets,networkpolicies -A -o json`."""
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in listed["items"]:
        by_kind[item["kind"]].append(item)
    secrets = {
        (s["metadata"]["namespace"], s["metadata"]["name"]): s
        for s in by_kind["Secret"]
    }
    history.box_map = _decoded(secrets.get((HOME, "box-map")))
    history.box_owners = _decoded(secrets.get((HOME, "box-owners")))
    history.removals = _decoded(secrets.get((HOME, "box-removals")))
    egress = {
        p["metadata"]["namespace"]
        for p in by_kind["NetworkPolicy"]
        if p["metadata"]["name"] == AGENT_EGRESS
    }
    for ns in by_kind["Namespace"]:
        name = ns["metadata"]["name"]
        if not (BOX_KEYED_RE.fullmatch(name) or USER_KEYED_RE.fullmatch(name)):
            continue
        code = _decoded(secrets.get((name, ENROL_SECRET))).get("code", "")
        login = _decoded(secrets.get((name, LOGIN_SECRET)))
        history.namespaces[name] = Namespace(
            name=name,
            machine_annotation=(ns["metadata"].get("annotations") or {}).get(
                MACHINE_ANNOTATION
            ),
            terminating=ns["metadata"].get("deletionTimestamp") is not None,
            has_code=bool(code),
            has_login=any(login.values()),
            has_egress=name in egress,
        )


async def read_core(connection: asyncpg.Connection, history: History) -> None:
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        history.machines = {
            row["id"]: Machine(**dict(row))
            for row in await connection.fetch(
                "SELECT id, owner_id, tenant_id, state, desired_state FROM cloud_machines "
                "WHERE backend = 'box'"
            )
        }
        history.pool_namespaces = {
            row["id"]: row["namespace"]
            for row in await connection.fetch(
                "SELECT id, namespace FROM hosted_pool_boxes WHERE namespace IS NOT NULL"
            )
        }
        history.controllers = [
            Controller(**dict(row))
            for row in await connection.fetch(
                "SELECT w.machine_id, w.tenant_id AS workspace_tenant_id, "
                "w.owner_id AS workspace_owner_id, w.controller_id, "
                "c.owner_id AS controller_owner_id, c.tenant_id AS controller_tenant_id "
                "FROM machine_workspaces w LEFT JOIN agent_controllers c "
                "ON c.tenant_id = w.tenant_id AND c.id = w.controller_id "
                "WHERE w.controller_id IS NOT NULL"
            )
        ]
        history.asks = [
            (row["machine_id"], row["user"])
            for row in await connection.fetch(
                "SELECT details->>'machine_id' AS machine_id, details->>'user' AS user "
                "FROM server_audit_events WHERE action = $1 "
                "AND details->>'phase' = 'requested' AND details ? 'user'",
                BOX_PROVISION,
            )
        ]


def _live_box_map(history: History) -> dict[str, str]:
    return {m: ns for m, ns in history.box_map.items() if ns not in history.removals}


@checks("hosted.one-live-box")
def one_live_box(history: History) -> list[str]:
    """A person has at most one live box in a workspace; no box namespace is mapped to two machines, a retired one
    included, so a name is never given to another box; and a pool box's namespace goes to at most one machine."""
    found = []
    live = Counter(
        (m.owner_id, m.tenant_id) for m in history.machines.values() if m.live
    )
    found += [
        f"person {owner} has {n} live boxes in workspace {tenant}"
        for (owner, tenant), n in sorted(live.items(), key=str)
        if n > 1
    ]
    holders: dict[str, list[str]] = defaultdict(list)
    for machine_id, namespace in sorted(history.box_map.items()):
        holders[namespace].append(machine_id)
    found += [
        f"{namespace} is mapped to machines {', '.join(machines)}"
        for namespace, machines in sorted(holders.items())
        if len(machines) > 1
    ]
    for namespace, retired_for in sorted(history.removals.items()):
        others = [m for m in holders.get(namespace, []) if m != retired_for]
        if others:
            found.append(
                f"{namespace} was retired for machine {retired_for} but is mapped to {', '.join(others)}"
            )
    pool_holders: dict[str, list[str]] = defaultdict(list)
    for box_id, namespace in sorted(history.pool_namespaces.items()):
        pool_holders[namespace].append(box_id)
    found += [
        f"pool boxes {', '.join(boxes)} share namespace {namespace}"
        for namespace, boxes in sorted(pool_holders.items())
        if len(boxes) > 1
    ]
    return found


@checks("hosted.box-serves-its-owner")
def box_serves_its_owner(history: History) -> list[str]:
    """A live box is its machine's: its namespace carries the machine's id and names the machine's owner (in
    `box-owners`, or in its own name for a person-keyed box). A box nobody claimed holds no code, no proxy login and
    no way out, and has no owner. No box holds a code or a login without its owner recorded. Each workspace's
    controller on a machine is the machine's owner's, in that workspace, and every box Core asked for a person (a new
    box or a bind) names the machine's owner."""
    found = []
    mapped = set(history.box_map.values())
    for machine_id, namespace in sorted(_live_box_map(history).items()):
        machine = history.machines.get(machine_id)
        if machine is None or not machine.live:
            continue
        owner = history.owner_of(machine.owner_id)
        ns = history.namespaces.get(namespace)
        if ns is None:
            found.append(
                f"machine {machine_id}'s box {namespace} is not in the cluster"
            )
            continue
        if ns.machine_annotation != machine_id:
            found.append(
                f"{namespace} is machine {machine_id}'s box but carries {ns.machine_annotation}"
            )
        if (
            BOX_KEYED_RE.fullmatch(namespace)
            and history.box_owners.get(namespace) != owner
        ):
            found.append(
                f"{namespace}, machine {machine_id}'s box, names {history.box_owners.get(namespace)} "
                f"as its owner, not {owner}"
            )
        if USER_KEYED_RE.fullmatch(namespace) and namespace != f"agents-user-{owner}":
            found.append(
                f"{namespace}, machine {machine_id}'s box, is not named for its owner {owner}"
            )
    for ns in sorted(history.namespaces.values(), key=lambda n: n.name):
        if ns.terminating or ns.name in history.removals:
            continue
        if ns.name not in mapped:
            what = [
                word
                for word, held in (
                    ("a code", ns.has_code),
                    ("a proxy login", ns.has_login),
                    ("a way out", ns.has_egress),
                    ("an owner", ns.name in history.box_owners),
                )
                if held
            ]
            if what:
                found.append(
                    f"{ns.name}, a box nobody claimed, holds {', '.join(what)}"
                )
        elif BOX_KEYED_RE.fullmatch(ns.name) and ns.name not in history.box_owners:
            for word, held in (
                ("a code", ns.has_code),
                ("a proxy login", ns.has_login),
            ):
                if held:
                    found.append(f"{ns.name} holds {word} but no owner is recorded")
    for c in history.controllers:
        machine = history.machines.get(c.machine_id)
        if machine is None:
            continue
        if c.controller_owner_id is None:
            found.append(
                f"machine {c.machine_id}'s controller {c.controller_id} is not in its workspace"
            )
        elif c.controller_owner_id != machine.owner_id:
            found.append(
                f"machine {c.machine_id}'s controller {c.controller_id} belongs to "
                f"{c.controller_owner_id}, not its owner {machine.owner_id}"
            )
        if c.workspace_owner_id != machine.owner_id:
            found.append(
                f"machine {c.machine_id} has a workspace entry for {c.workspace_owner_id}, "
                f"not its owner {machine.owner_id}"
            )
        if c.workspace_tenant_id != machine.tenant_id:
            found.append(
                f"machine {c.machine_id}, in workspace {machine.tenant_id}, runs a controller "
                f"for workspace {c.workspace_tenant_id}"
            )
    for machine_id, user in history.asks:
        machine = history.machines.get(machine_id)
        if machine is None:
            found.append(
                f"a box asked for machine {machine_id}, which Core has no row for"
            )
        elif user != history.owner_of(machine.owner_id):
            found.append(
                f"the box asked for machine {machine_id} names {user}, not its owner"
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
    parser.add_argument("--cluster", type=Path, required=True)
    parser.add_argument("--keyed-id-key", type=Path, required=True)
    parser.add_argument("--keyed-id-version", default="k1")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    names = ("DB_HOST", "DB_PORT", "DB_OWNER_USER", "DB_OWNER_PASSWORD", "DB_NAME")
    missing = [name for name in names if name not in os.environ]
    if missing:
        print(f"history: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    key = KeyedIdKey(args.keyed_id_key.read_bytes(), args.keyed_id_version)
    history = History(owner_of=lambda user_id: key.keyed_id(KeyedIdKind.USER, user_id))
    read_cluster(json.loads(args.cluster.read_text()), history)
    connection = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_OWNER_USER"],
        password=os.environ["DB_OWNER_PASSWORD"],
        database=os.environ["DB_NAME"],
    )
    try:
        await read_core(connection, history)
    finally:
        await connection.close()
    found = violations(history)
    if not any(m.live for m in history.machines.values()) or not history.controllers:
        # As the delivery checks' empty run: a history with no live box and no controller passes anything.
        found.append(
            "history: no live box with a controller to check, so the run proves nothing"
        )
    counts = {
        "machines": len(history.machines),
        "live": sum(m.live for m in history.machines.values()),
        "pool_boxes": len(history.pool_namespaces),
        "namespaces": len(history.namespaces),
        "controllers": len(history.controllers),
        "asks": len(history.asks),
    }
    if args.json:
        print(json.dumps({**counts, "violations": found}))
        return 0
    for line in found:
        print(line)
    print(
        f"history: {counts['live']} live of {counts['machines']} boxes, {counts['pool_boxes']} pool boxes, "
        f"{counts['namespaces']} box namespaces, {counts['controllers']} controllers, {counts['asks']} boxes asked for; "
        f"checked {len(CHECKS)} properties: {len(found)} violations"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
