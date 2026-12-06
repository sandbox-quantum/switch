"""History checks for hosted boxes: what a finished system-lane run left in Core's database and in the cluster.

The run's end state is read once into a `History`: Core's machines, pool boxes, the workspaces' controllers and the
boxes Core asked for, and the cluster's lists (`box-map`, `box-owners`, `box-removals`) and box namespaces, as
`kubectl get namespaces,secrets,networkpolicies -A -o json` printed them after the run, and the API server's audit
log of every write to a box's StatefulSet (`deploy/hosted/system-lane/audit-policy.yaml`). Each check states a property
of the whole of it. They look at the end state, not the steps: the models (`specs/hosted_bind.qnt`) and the state
machines (`core/tests/switch_core/properties/hosted_*_machine.py`) check the steps. What this level adds is that the
real services, on the RBAC the cluster contract records, on a real API server, left a state that keeps them.

    DB_HOST=... DB_PORT=... DB_OWNER_USER=... DB_OWNER_PASSWORD=... DB_NAME=... \\
        uv run --project core python properties/history/hosted.py --cluster cluster.json --keyed-id-key key \\
        --audit audit.log [--turns turns.json]

reads every tenant, so it connects as the schema owner, and exits 1 with one line per violation. `--keyed-id-key`
is the file Core reads its keyed-id key from (`VISIBILITY_KEYED_ID_KEY_PATH`), to work out the owner a box's entry
must name. `--turns` lists the turns the run held on its boxes (`[{"machine_id", "start", "end"}]`, the times
from Core's clock: from when Core had the box's report of a running session to just before it ended), which the
rollout check holds Core's update stops against; without it, those stops aren't judged. No secret value is printed: only machine ids, namespaces and keyed ids. `--json` prints one object (the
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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg

from switch_core.visibility.box_updates import CRITICAL_CUT_IN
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
TEARDOWN = "user.machines_teardown"
UPDATE_STOPPED = "hosted.box_update_stopped"
SETTLED = ("ready", "error")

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
    created_at: datetime
    updated_at: datetime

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
class PoolBox:
    id: str
    state: str
    namespace: str | None
    changed_at: datetime  # its latest step: retired, claimed, ready or requested


@dataclass(frozen=True)
class Ask:
    """A box Core asked the operator for: a new box for a person, a bind of a pool box to one, or a pool box."""

    id: str
    machine_id: str
    user: str | None
    kind: str | None
    at: datetime
    decided: bool  # a result is recorded for it


@dataclass(frozen=True)
class Deletion:
    """An account whose deletion began: from when, and whether it finished (its `users` row is gone)."""

    user_id: str
    since: datetime
    finished: bool


@dataclass(frozen=True)
class OwnedController:
    id: str
    owner_id: str
    revoked: bool


@dataclass(frozen=True)
class Namespace:
    """A box namespace, with only what the checks need: never a secret's value."""

    name: str
    machine_annotation: str | None
    terminating: bool
    has_code: bool
    has_login: bool
    has_egress: bool


@dataclass(frozen=True)
class BoxWrite:
    """One write the API server accepted to a box's `box` StatefulSet or its scale, as its audit log answered it:
    the revision it made, and the replicas and images it left (None for what a scale write doesn't show)."""

    namespace: str
    revision: int
    at: datetime
    verb: str
    user: str
    replicas: int | None
    images: tuple[str, ...] | None


@dataclass(frozen=True)
class UpdateStop:
    """Core putting a box to sleep for an image update (`hosted.box_update_stopped`)."""

    machine_id: str
    at: datetime
    severity: str
    deadline: datetime


@dataclass(frozen=True)
class Turn:
    machine_id: str
    start: datetime
    end: datetime


@dataclass
class History:
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    # How long a run's last step may still be under way when the history is read: anything older that hasn't
    # settled is waiting forever.
    settle_limit: timedelta = timedelta(minutes=10)
    machines: dict[str, Machine] = field(default_factory=dict)
    pool: dict[str, PoolBox] = field(default_factory=dict)
    controllers: list[Controller] = field(default_factory=list)
    asks: list[Ask] = field(default_factory=list)
    deletions: list[Deletion] = field(default_factory=list)
    owned_controllers: list[OwnedController] = field(default_factory=list)
    box_map: dict[str, str] = field(default_factory=dict)
    box_owners: dict[str, str] = field(default_factory=dict)
    removals: dict[str, str] = field(default_factory=dict)
    namespaces: dict[str, Namespace] = field(default_factory=dict)
    box_writes: list[BoxWrite] = field(default_factory=list)
    update_stops: list[UpdateStop] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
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


def _box_images(sts: dict[str, Any]) -> tuple[str, ...]:
    spec = ((sts.get("spec") or {}).get("template") or {}).get("spec") or {}
    return tuple(
        str(c.get("image"))
        for group in ("initContainers", "containers")
        for c in spec.get(group) or []
    )


def read_audit(lines: list[str], history: History) -> None:
    """The writes to box StatefulSets the API server accepted, from its audit log (one JSON event per line)."""
    for line in lines:
        if not line.strip():
            continue
        event = json.loads(line)
        ref = event.get("objectRef") or {}
        answer = event.get("responseObject") or {}
        if (
            event.get("stage") != "ResponseComplete"
            or ref.get("resource") != "statefulsets"
            or ref.get("subresource") not in (None, "scale")
            or ref.get("name") != "box"
            or not BOX_KEYED_RE.fullmatch(ref.get("namespace") or "")
            or (event.get("responseStatus") or {}).get("code", 0) >= 300
            or answer.get("kind") not in ("StatefulSet", "Scale")
        ):
            continue
        replicas = (answer.get("spec") or {}).get("replicas")
        if answer["kind"] == "Scale" and replicas is None:
            # A Scale's `spec.replicas` is left out at zero.
            replicas = 0
        history.box_writes.append(
            BoxWrite(
                namespace=ref["namespace"],
                revision=int(answer["metadata"]["resourceVersion"]),
                at=datetime.fromisoformat(event["stageTimestamp"]),
                verb=event["verb"],
                user=(event.get("user") or {}).get("username", ""),
                replicas=replicas if isinstance(replicas, int) else None,
                images=_box_images(answer) if answer["kind"] == "StatefulSet" else None,
            )
        )


def read_turns(listed: list[dict[str, str]], history: History) -> None:
    history.turns = [
        Turn(
            t["machine_id"],
            datetime.fromisoformat(t["start"]),
            datetime.fromisoformat(t["end"]),
        )
        for t in listed
    ]


async def read_core(connection: asyncpg.Connection, history: History) -> None:
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        history.now = await connection.fetchval("SELECT now()")
        history.machines = {
            row["id"]: Machine(**dict(row))
            for row in await connection.fetch(
                "SELECT id, owner_id, tenant_id, state, desired_state, created_at, updated_at "
                "FROM cloud_machines WHERE backend = 'box'"
            )
        }
        history.pool = {
            row["id"]: PoolBox(**dict(row))
            for row in await connection.fetch(
                "SELECT id, state, namespace, "
                "coalesce(retired_at, claimed_at, ready_at, requested_at) AS changed_at "
                "FROM hosted_pool_boxes"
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
            Ask(**dict(row))
            for row in await connection.fetch(
                "SELECT r.id, r.details->>'machine_id' AS machine_id, r.details->>'user' AS user, "
                "r.details->>'kind' AS kind, r.occurred_at AS at, EXISTS (SELECT 1 FROM server_audit_events d "
                "WHERE d.action = r.action AND d.details->>'phase' = 'result' "
                "AND d.details->>'linked_to' = r.id) AS decided "
                "FROM server_audit_events r WHERE r.action = $1 AND r.details->>'phase' = 'requested'",
                BOX_PROVISION,
            )
        ]
        # An account whose deletion began: marked on its row while under way, and audited when it had a machine,
        # which is all that is left once the deletion has removed the row.
        history.deletions = [
            Deletion(**dict(row))
            for row in await connection.fetch(
                "SELECT t.user_id, min(t.since) AS since, bool_and(u.id IS NULL) AS finished FROM ("
                "SELECT id AS user_id, hosted_deleting_at AS since FROM users WHERE hosted_deleting_at IS NOT NULL "
                "UNION ALL SELECT target_id, occurred_at FROM server_audit_events WHERE action = $1"
                ") t LEFT JOIN users u ON u.id = t.user_id GROUP BY t.user_id",
                TEARDOWN,
            )
        ]
        history.update_stops = [
            UpdateStop(**dict(row))
            for row in await connection.fetch(
                "SELECT target_id AS machine_id, occurred_at AS at, details->>'severity' AS severity, "
                "(details->>'stop_at')::timestamptz AS deadline FROM server_audit_events WHERE action = $1",
                UPDATE_STOPPED,
            )
        ]
        history.owned_controllers = [
            OwnedController(**dict(row))
            for row in await connection.fetch(
                "SELECT id, owner_id, revoked_at IS NOT NULL AS revoked FROM agent_controllers "
                "WHERE owner_id = ANY($1::text[])",
                [d.user_id for d in history.deletions],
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
    for box in sorted(history.pool.values(), key=lambda b: b.id):
        if box.namespace is not None:
            pool_holders[box.namespace].append(box.id)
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
    for ask in history.asks:
        if ask.user is None:
            continue
        machine = history.machines.get(ask.machine_id)
        if machine is None:
            if not _deleted_owner(history, ask.user):
                found.append(
                    f"a box asked for machine {ask.machine_id}, which Core has no row for"
                )
        elif ask.user != history.owner_of(machine.owner_id):
            found.append(
                f"the box asked for machine {ask.machine_id} names {ask.user}, not its owner"
            )
    return found


def _deleted_owner(history: History, user: str) -> bool:
    """A finished deletion removed the person's rows, its machines' included."""
    return any(
        d.finished and history.owner_of(d.user_id) == user for d in history.deletions
    )


@checks("hosted.reaper-spares-owned")
def reaper_spares_owned(history: History) -> list[str]:
    """No namespace with an owner went without being listed for removal (`box-owners` is add-only, so it names every
    box that ever had an owner), a live machine's box is not being deleted, a pool box Core retired has no owner, and
    a pool box Core counts gone is gone."""
    found = []
    for namespace in sorted(history.box_owners):
        ns = history.namespaces.get(namespace)
        if (ns is None or ns.terminating) and namespace not in history.removals:
            found.append(
                f"{namespace} has an owner and was deleted without being listed for removal"
            )
    for machine_id, namespace in sorted(_live_box_map(history).items()):
        machine = history.machines.get(machine_id)
        ns = history.namespaces.get(namespace)
        if machine is not None and machine.live and ns is not None and ns.terminating:
            found.append(
                f"machine {machine_id}'s box {namespace} is being deleted while the machine is live"
            )
    for box in sorted(history.pool.values(), key=lambda b: b.id):
        if box.namespace is None:
            continue
        if box.state in ("retiring", "gone") and box.namespace in history.box_owners:
            found.append(
                f"Core retired pool box {box.id}, but {box.namespace} has an owner"
            )
        if box.state == "gone" and box.namespace in history.namespaces:
            found.append(
                f"Core counts pool box {box.id} gone, but {box.namespace} is there"
            )
    return found


@checks("hosted.deleted-account-leaves-no-box")
def deleted_account_leaves_no_box(history: History) -> list[str]:
    """Once an account's deletion began, Core asked for no box for it and made it no machine; once it finished, none
    of its machines is live, mapped or left in the cluster; and every controller it still owns is revoked."""
    found = []
    live_map = _live_box_map(history)
    for deletion in history.deletions:
        owner = history.owner_of(deletion.user_id)
        for ask in history.asks:
            if ask.user == owner and ask.at > deletion.since:
                found.append(
                    f"a box was asked for machine {ask.machine_id} of {owner} after the account's deletion began"
                )
        mine = {
            m.id for m in history.machines.values() if m.owner_id == deletion.user_id
        }
        mine |= {a.machine_id for a in history.asks if a.user == owner}
        for machine_id in sorted(mine):
            machine = history.machines.get(machine_id)
            if machine is not None and machine.created_at > deletion.since:
                found.append(
                    f"machine {machine_id} of {owner} was made after the account's deletion began"
                )
            if not deletion.finished:
                continue
            if machine is not None and machine.live:
                found.append(
                    f"machine {machine_id} of {owner} is live after the account was deleted"
                )
            if machine_id in live_map:
                found.append(
                    f"{live_map[machine_id]}, machine {machine_id}'s box, is still mapped after {owner} was deleted"
                )
        if deletion.finished:
            for namespace, keyed in sorted(history.box_owners.items()):
                ns = history.namespaces.get(namespace)
                if keyed == owner and ns is not None and not ns.terminating:
                    found.append(
                        f"{namespace}, a box of {owner}, is still there after the account was deleted"
                    )
        for controller in history.owned_controllers:
            if controller.owner_id == deletion.user_id and not controller.revoked:
                found.append(
                    f"controller {controller.id} of {owner} is not revoked though the account is deleting"
                )
    return found


@checks("hosted.claim-settles")
def claim_settles(history: History) -> list[str]:
    """Nothing is left waiting: a machine wanted running is at ready or error, every bind is decided, and a pool box
    asked for or retired has moved on, unless its last step is younger than the run's settle limit."""
    found = []
    old = history.now - history.settle_limit
    for machine in sorted(history.machines.values(), key=lambda m: m.id):
        if (
            machine.desired_state == "running"
            and machine.state not in SETTLED
            and machine.updated_at < old
        ):
            found.append(
                f"machine {machine.id} is still {machine.state} since {machine.updated_at.isoformat()}"
            )
    for ask in history.asks:
        if ask.kind == "bind" and not ask.decided and ask.at < old:
            found.append(
                f"the bind of {ask.machine_id}, asked at {ask.at.isoformat()}, is still open"
            )
    for box in sorted(history.pool.values(), key=lambda b: b.id):
        if box.state in ("requested", "retiring") and box.changed_at < old:
            found.append(
                f"pool box {box.id} is still {box.state} since {box.changed_at.isoformat()}"
            )
    return found


@checks("hosted.rollout-spares-running")
def rollout_spares_running(history: History) -> list[str]:
    """A box's image changes only in a write that finds it at zero replicas and leaves it there, and Core stops a box
    for an update during one of the run's turns only for a critical update past its deadline's cut-in."""
    found = []
    by_box: dict[str, list[BoxWrite]] = defaultdict(list)
    for write in history.box_writes:
        by_box[write.namespace].append(write)
    for namespace, writes in sorted(by_box.items()):
        replicas: int | None = None
        images: tuple[str, ...] | None = None
        for write in sorted(writes, key=lambda w: w.revision):
            after = write.replicas if write.replicas is not None else replicas
            if (
                write.verb != "create"
                and images is not None
                and write.images is not None
                and write.images != images
                and (replicas != 0 or after != 0)
            ):
                found.append(
                    f"box {namespace}'s image changed at revision {write.revision} ({write.at.isoformat()}, "
                    f"{write.verb} by {write.user}) with {replicas} replicas before and {after} after"
                )
            replicas = after
            if write.images is not None:
                images = write.images
    for stop in sorted(history.update_stops, key=lambda s: s.at):
        if stop.severity == "critical" and stop.at >= stop.deadline + CRITICAL_CUT_IN:
            continue
        for turn in history.turns:
            if turn.machine_id == stop.machine_id and turn.start <= stop.at <= turn.end:
                found.append(
                    f"Core stopped box {stop.machine_id} for a {stop.severity} update at {stop.at.isoformat()}, "
                    f"during a turn from {turn.start.isoformat()} to {turn.end.isoformat()} "
                    f"(deadline {stop.deadline.isoformat()})"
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
    parser.add_argument(
        "--settle-limit-s",
        type=float,
        required=True,
        help="how long the run's last step may still be under way: anything unsettled and older is a violation",
    )
    parser.add_argument(
        "--audit",
        type=Path,
        required=True,
        help="the API server's audit log of StatefulSet writes",
    )
    parser.add_argument("--turns", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    names = ("DB_HOST", "DB_PORT", "DB_OWNER_USER", "DB_OWNER_PASSWORD", "DB_NAME")
    missing = [name for name in names if name not in os.environ]
    if missing:
        print(f"history: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    key = KeyedIdKey(args.keyed_id_key.read_bytes(), args.keyed_id_version)
    history = History(
        owner_of=lambda user_id: key.keyed_id(KeyedIdKind.USER, user_id),
        settle_limit=timedelta(seconds=args.settle_limit_s),
    )
    read_cluster(json.loads(args.cluster.read_text()), history)
    read_audit(args.audit.read_text().splitlines(), history)
    if args.turns is not None:
        read_turns(json.loads(args.turns.read_text()), history)
    else:
        print(
            "history: no --turns, so Core's update stops aren't held against any turn",
            file=sys.stderr,
        )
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
        "pool_boxes": len(history.pool),
        "deletions": len(history.deletions),
        "namespaces": len(history.namespaces),
        "controllers": len(history.controllers),
        "asks": len(history.asks),
        "box_writes": len(history.box_writes),
        "update_stops": len(history.update_stops),
        "turns": len(history.turns),
    }
    if args.json:
        print(json.dumps({**counts, "violations": found}))
        return 0
    for line in found:
        print(line)
    print(
        f"history: {counts['live']} live of {counts['machines']} boxes, {counts['pool_boxes']} pool boxes, {counts['deletions']} deletions, "
        f"{counts['namespaces']} box namespaces, {counts['controllers']} controllers, {counts['asks']} boxes asked for, "
        f"{counts['box_writes']} box StatefulSet writes, {counts['update_stops']} update stops, {counts['turns']} turns; "
        f"checked {len(CHECKS)} properties: {len(found)} violations"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
