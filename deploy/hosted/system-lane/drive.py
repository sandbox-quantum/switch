"""The system lane's scenario driver: people sign in and ask for their boxes, then wait until the boxes serve them.

    python3 drive.py STATE_DIR claim [--timeout 300]     # the administrator asks for one box
    python3 drive.py STATE_DIR people [--people 2]       # each person makes two workspaces and asks for a box in
                                                         # each, twice at once
    python3 drive.py STATE_DIR faults                    # two people race for the warm pool's box while the box
                                                         # operator is killed, then one deletes their account
    python3 drive.py STATE_DIR rollout                   # the boxes roll to the next stub image while one holds
                                                         # a turn

`people` makes its accounts with `switch-accounts create` in Core's pod (named for the run, so a second run on the
same lane makes new ones), signs each in, makes two workspaces through `POST /gateway/organizations`, and in each
workspace sends two `ensure` requests at once on one session: both must answer with the same machine. It waits until
every machine is ready.

`faults` waits for a waiting pool box, then two new people ask for a box at once, so one bind takes the pool box,
while the box operator's pod is killed twice (a restart loses its claim token; Core offers the action again once the
lease lapses, or times the bind out and retires the pool box). Each machine must settle at ready or error. Then the
first person deletes their account (`DELETE /gateway/auth/me`, asked again until it finishes) while a second session
of theirs keeps asking for a box: no ask may be granted. Last, it waits until nothing is left provisioning and no bind
is open. Core's rows are read with `psql` in the Postgres pod.

`rollout` gives three new people a box each and waits until the box scaler has reported each box's image. Ada's box
then holds a turn (its stub reports a running session) from when Core has that report, and `lane.sh rollout` makes
the next stub image a critical update past its deadline, Bob's box the canary. Core must stop Bob's and Cy's boxes
and leave Ada's running on its old image while the turn lasts; Bob's box, once moved, is woken and must come ready on
the new image. Then the turn ends: Ada's box must be stopped and moved too, and Ada's and Cy's boxes woken on the new
image. The turn is added to `turns.json` in the state directory for the history check.

Talks to Core over HTTPS through a `kubectl port-forward` of its own (127.0.0.1:18443, the lane's context only),
trusting the lane's CA. Prints one JSON line per state change and exits 0 once every machine is ready with a
controller that has reported, 1 if one fails, an answer is refused, or the timeout passes. Prints no token or
password.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PORT = 18443
BASE = f"https://localhost:{PORT}"
CONTEXT = "kind-switch-system-lane"
HOME = "switch-hosted"
ADMIN = "admin@lane.invalid"


class Core:
    def __init__(self, state: Path) -> None:
        context = ssl.create_default_context(cafile=str(state / "ca.crt"))
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def call(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            BASE + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        with self._opener.open(request, timeout=30) as answer:
            raw = answer.read()
        return json.loads(raw) if raw else None

    def sign_in(self, email: str, password: str) -> None:
        self.call("POST", "/gateway/auth/login", {"email": email, "password": password})


def _say(**fields: Any) -> None:
    print(json.dumps(fields), flush=True)


def wait_ready(watched: list[tuple[Core, str]], timeout_s: float) -> int:
    """Until every (session, machine) is ready with a controller that reported; 1 at the first error."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, tuple[Any, ...]] = {}
    waiting = dict((machine_id, core) for core, machine_id in watched)
    while waiting and time.monotonic() < deadline:
        for machine_id, core in list(waiting.items()):
            m = core.call("GET", f"/gateway/hosted-machines/{machine_id}")
            now = (
                m["state"],
                m["controller_id"] is not None,
                m["heartbeat_at"] is not None,
                m["error_code"],
            )
            if now != last.get(machine_id):
                _say(
                    machine=machine_id,
                    state=now[0],
                    controller=now[1],
                    reported=now[2],
                    error=now[3],
                )
                last[machine_id] = now
            if (
                m["state"] in ("ready", "running")
                and m["controller_id"]
                and m["heartbeat_at"]
            ):
                del waiting[machine_id]
            elif m["state"] == "error":
                return 1
        time.sleep(3)
    if waiting:
        _say(timeout=timeout_s, waiting=sorted(waiting))
        return 1
    return 0


def claim(state: Path, password: str, timeout_s: float) -> int:
    core = Core(state)
    core.sign_in(ADMIN, password)
    machine = core.call("POST", "/gateway/hosted-machines/ensure", {})
    return wait_ready([(core, machine["machine_id"])], timeout_s)


def _make_account(email: str, password: str) -> None:
    subprocess.run(
        ["kubectl", "--context", CONTEXT, "-n", "switch-core", "exec", "-i", "deploy/switch-core", "-c", "core",
         "--", "switch-accounts", "create", email, "--name", email.split("@")[0]],
        input=password + "\n", text=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip


def people(state: Path, count: int, timeout_s: float) -> int:
    run = secrets.token_hex(3)
    watched: list[tuple[Core, str]] = []
    for i in range(count):
        email, password = f"p{i}-{run}@lane.invalid", secrets.token_urlsafe(18)
        _make_account(email, password)
        maker = Core(state)
        maker.sign_in(email, password)
        workspaces = [
            maker.call("POST", "/gateway/organizations",
                       {"name": f"lane-{run}-p{i}-{w}", "workspace_name": f"lane-{run}-p{i}-{w}"})["workspace"]["id"]
            for w in ("a", "b")
        ]  # fmt: skip
        for workspace in workspaces:
            core = Core(state)
            core.sign_in(email, password)
            core.call("POST", f"/gateway/tenants/{workspace}/switch")
            with ThreadPoolExecutor(2) as pool:
                answers = list(
                    pool.map(
                        lambda _: core.call(
                            "POST", "/gateway/hosted-machines/ensure", {}
                        ),
                        range(2),
                    )
                )
            ids = {a["machine_id"] for a in answers}
            _say(person=i, workspace=workspace, machines=sorted(ids))
            if len(ids) != 1:
                _say(
                    refused="two ensures at once gave two machines",
                    machines=sorted(ids),
                )
                return 1
            watched.append((core, ids.pop()))
    return wait_ready(watched, timeout_s)


SETTLED = ("ready", "error")


def _kubectl(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["kubectl", "--context", CONTEXT, *args],
        input=stdin,
        text=True,
        check=True,
        capture_output=True,
    ).stdout


def _sql(query: str) -> list[list[str]]:
    out = _kubectl("-n", "switch-core", "exec", "-i", "deploy/postgres", "--",
                   "psql", "-U", "switch_owner", "-d", "switch", "-AtF", "\t", "-c", query)  # fmt: skip
    return [line.split("\t") for line in out.splitlines() if line]


def _until(what: str, done: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(3)
    _say(timeout=timeout_s, waiting_for=what)
    return False


def _person(state: Path, run: str, name: str) -> tuple[str, str, Core, str]:
    """A new account with one workspace: its email, password, a session in that workspace, and the workspace."""
    email, password = f"{name}-{run}@lane.invalid", secrets.token_urlsafe(18)
    _make_account(email, password)
    core = Core(state)
    core.sign_in(email, password)
    workspace = core.call("POST", "/gateway/organizations",
                          {"name": f"lane-{run}-{name}", "workspace_name": f"lane-{run}-{name}"})["workspace"]["id"]  # fmt: skip
    core.call("POST", f"/gateway/tenants/{workspace}/switch")
    return email, password, core, workspace


def _kill_operator(after_s: Iterable[float]) -> None:
    start = time.monotonic()
    for at in after_s:
        time.sleep(max(0.0, start + at - time.monotonic()))
        _kubectl(
            "-n", HOME, "delete", "pod", "-l", "app=switch-box-operator", "--wait=false"
        )
        _say(fault="box operator killed", at=round(time.monotonic() - start, 1))


def _settled(watched: list[tuple[Core, str]], timeout_s: float) -> bool:
    def done() -> bool:
        states = {
            m: c.call("GET", f"/gateway/hosted-machines/{m}")["state"]
            for c, m in watched
        }
        return all(s in SETTLED for s in states.values())

    ok = _until("the machines to settle at ready or error", done, timeout_s)
    for core, machine_id in watched:
        m = core.call("GET", f"/gateway/hosted-machines/{machine_id}")
        _say(machine=machine_id, state=m["state"], error=m["error_code"])
    return ok


def _delete_account(core: Core, email: str, timeout_s: float) -> bool:
    """Asks until the deletion finishes, as the web dialog does."""
    said: dict[str, Any] = {}

    def finished() -> bool:
        try:
            answer = core.call(
                "DELETE", "/gateway/auth/me?progress=1", {"email": email}
            )
        except urllib.error.HTTPError as error:
            _say(
                deletion_refused=error.code,
                detail=error.read()[:200].decode(errors="replace"),
            )
            raise
        if not answer.get("finished") and answer.get("waiting") != said.get("waiting"):
            _say(deletion="waiting", on=answer.get("waiting"))
            said["waiting"] = answer.get("waiting")
        return bool(answer.get("finished"))

    return _until("the account's deletion to finish", finished, timeout_s)


def _keep_asking(core: Core, stop: threading.Event, granted: list[str]) -> None:
    """A second session of the person being deleted, asking for a box until told to stop."""
    while not stop.is_set():
        try:
            answer = core.call("POST", "/gateway/hosted-machines/ensure", {})
            granted.append(answer["machine_id"])
        except urllib.error.HTTPError as error:
            error.read()
        except urllib.error.URLError:
            pass
        stop.wait(1.5)


def _quiet(timeout_s: float) -> bool:
    """Nothing provisioning and no bind open: every machine wanted running settled, every bind asked for decided."""

    def done() -> bool:
        busy = _sql(
            "SELECT count(*) FROM cloud_machines WHERE backend = 'box' AND desired_state = 'running' "
            "AND state NOT IN ('ready', 'error')"
        )[0][0]
        open_binds = _sql(
            "SELECT count(*) FROM server_audit_events r WHERE r.action = 'hosted.box_provision' "
            "AND r.details->>'phase' = 'requested' AND r.details->>'kind' = 'bind' AND NOT EXISTS ("
            "SELECT 1 FROM server_audit_events d WHERE d.action = r.action "
            "AND d.details->>'phase' = 'result' AND d.details->>'linked_to' = r.id)"
        )[0][0]
        pool = _sql("SELECT count(*) FROM hosted_pool_boxes WHERE state = 'retiring'")[
            0
        ][0]
        return busy == "0" and open_binds == "0" and pool == "0"

    return _until(
        "nothing provisioning, no open bind and no pool box retiring", done, timeout_s
    )


def faults(state: Path, timeout_s: float) -> int:
    run = secrets.token_hex(3)
    if not _until("a waiting pool box", lambda: _sql(
        "SELECT count(*) FROM hosted_pool_boxes WHERE state = 'waiting'")[0][0] != "0", timeout_s):  # fmt: skip
        return 1
    ada = _person(state, run, "ada")
    bob = _person(state, run, "bob")
    chaos = threading.Thread(target=_kill_operator, args=([1.0, 8.0],))
    chaos.start()
    with ThreadPoolExecutor(2) as pool:
        answers = list(
            pool.map(
                lambda p: p[2].call("POST", "/gateway/hosted-machines/ensure", {}),
                (ada, bob),
            )
        )
    chaos.join()
    watched = [(ada[2], answers[0]["machine_id"]), (bob[2], answers[1]["machine_id"])]
    _say(
        raced=[m for _, m in watched],
        from_pool=[a["start"]["from_pool"] for a in answers],
    )
    if not _settled(watched, timeout_s):
        return 1
    email, password, _, _ = ada
    asker = Core(state)
    asker.sign_in(email, password)
    stop = threading.Event()
    granted: list[str] = []
    keep = threading.Thread(target=_keep_asking, args=(asker, stop, granted))
    keep.start()
    try:
        deleted = _delete_account(ada[2], email, timeout_s)
    finally:
        stop.set()
        keep.join()
    new = sorted(set(granted) - {watched[0][1]})
    _say(deleted=deleted, asks_granted_during_deletion=len(granted), new_machines=new)
    if not deleted or new:
        return 1
    return 0 if _quiet(timeout_s) else 1


MACHINE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
BUSY = "/data/controller/stub-busy"


def _machine_row(machine_id: str) -> dict[str, Any]:
    """Core's view of a box: its clock now, wanted and actual state, sessions its controllers report, image digest."""
    if not MACHINE_ID_RE.fullmatch(machine_id):
        raise SystemExit(f"unexpected machine id {machine_id!r}")
    row = _sql(
        "SELECT now(), desired_state, state, coalesce(heartbeat->'controllers', '{}'), "
        f"coalesce(heartbeat->'box'->>'image', '') FROM cloud_machines WHERE id = '{machine_id}'"
    )[0]
    return {
        "now": row[0],
        "desired": row[1],
        "state": row[2],
        "sessions": [r.get("sessions_running") for r in json.loads(row[3]).values()],
        "image": row[4],
    }


def _box_namespace(machine_id: str) -> str:
    for ns in json.loads(_kubectl("get", "namespaces", "-o", "json"))["items"]:
        if (ns["metadata"].get("annotations") or {}).get(
            "switch.dev/machine-id"
        ) == machine_id:
            return str(ns["metadata"]["name"])
    raise SystemExit(f"no box namespace for machine {machine_id}")


def _box_spec(namespace: str) -> tuple[int, str]:
    """The box StatefulSet's replicas and the digest of its controller's image."""
    sts = json.loads(
        _kubectl("-n", namespace, "get", "statefulset", "box", "-o", "json")
    )
    image = next(
        c["image"]
        for c in sts["spec"]["template"]["spec"]["containers"]
        if c["name"] == "controller"
    )
    return int(sts["spec"]["replicas"]), image.rsplit("@", 1)[-1]


def _in_box(namespace: str, command: str) -> None:
    _kubectl(
        "-n", namespace, "exec", "box-0", "-c", "controller", "--", "sh", "-c", command
    )


def _start_turn(machine_id: str, run: str) -> tuple[str, str]:
    """Record a running turn on an agent placed on `machine_id`'s controller
    so Core's `box_updates.turn_activity` sees the box as mid-turn."""
    row = _sql(
        "SELECT mw.tenant_id, mw.controller_id, m.owner_id "
        "FROM machine_workspaces mw JOIN cloud_machines m ON m.id = mw.machine_id "
        f"WHERE m.id = '{machine_id}' AND mw.controller_id IS NOT NULL LIMIT 1"
    )[0]
    tenant_id, controller_id, owner_id = row[0], row[1], row[2]
    client_id = f"lane-client-{run}"
    key_id = f"lane-key-{run}"
    agent_id = f"lane-agent-{run}"
    def_id = f"lane-def-{run}"
    name = f"lane-turn-{run}"
    _sql(
        f"INSERT INTO clients (id, tenant_id, matrix_user_id, display_name, type, created_at) "
        f"VALUES ('{client_id}', '{tenant_id}', '@{name}:lane', '{name}', 'agent', now()); "
        f"INSERT INTO api_keys (id, tenant_id, user_id, key_hash, encrypted_key, label, type, created_at) "
        f"VALUES ('{key_id}', '{tenant_id}', '{owner_id}', 'hash-{run}', 'enc-{run}', '{name}', 'agent', now()); "
        f"INSERT INTO agents (id, tenant_id, name, description, agent_type, connector_type, "
        f"integration_profile, client_id, api_key_id, owner_id, created_at) "
        f"VALUES ('{agent_id}', '{tenant_id}', '{name}', 'rollout turn', 'session_passive', 'external', "
        f"'{{\"connection_model\": \"session_passive\"}}'::jsonb, '{client_id}', '{key_id}', '{owner_id}', now()); "
        f"INSERT INTO agent_definitions (id, tenant_id, agent_id, owner_id, controller_id, revision, "
        f"desired_state, definition, created_at, updated_at) "
        f"VALUES ('{def_id}', '{tenant_id}', '{agent_id}', '{owner_id}', '{controller_id}', 1, 'running', "
        f"'{{\"provider\": \"claude\"}}'::jsonb, now(), now()); "
        f"INSERT INTO session_activity_items (tenant_id, agent_id, session_id, turn_id, item_id, "
        f"kind, revision, status, title, text, occurred_at, updated_at) "
        f"VALUES ('{tenant_id}', '{agent_id}', 's1', 'rollout-turn', 'turn', 'turn', 1, 'running', "
        f"'', '', now(), now());"
    )
    return tenant_id, agent_id


def _end_turn(tenant_id: str, agent_id: str) -> None:
    _sql(
        f"UPDATE session_activity_items SET status = 'completed', revision = 2, updated_at = now() "
        f"WHERE tenant_id = '{tenant_id}' AND agent_id = '{agent_id}' AND turn_id = 'rollout-turn'"
    )


def _wake(core: Core, machine_id: str) -> None:
    revision = core.call("GET", f"/gateway/hosted-machines/{machine_id}")["revision"]
    core.call(
        "POST",
        f"/gateway/hosted-machines/{machine_id}/lifecycle",
        {"action": "start", "revision": revision},
    )


def rollout(state: Path, forward: Forward, timeout_s: float) -> int:
    run = secrets.token_hex(3)
    images = json.loads((state / "images.json").read_text())
    old, new = (images[k].rsplit("@", 1)[-1] for k in ("stub_box", "stub_box_next"))
    people = {name: _person(state, run, name) for name in ("ada", "bob", "cy")}
    boxes = {
        name: p[2].call("POST", "/gateway/hosted-machines/ensure", {})["machine_id"]
        for name, p in people.items()
    }
    if wait_ready([(people[n][2], m) for n, m in boxes.items()], timeout_s):
        return 1
    if not _until("each box's image in its facts", lambda: all(
            _machine_row(m)["image"] == old for m in boxes.values()), timeout_s):  # fmt: skip
        return 1
    ns = {name: _box_namespace(m) for name, m in boxes.items()}
    _in_box(ns["ada"], f"touch {BUSY}")
    if not _until(
        "Core to have Ada's turn",
        lambda: _machine_row(boxes["ada"])["sessions"] == [1],
        timeout_s,
    ):
        return 1
    turn_tenant, turn_agent = _start_turn(boxes["ada"], run)
    start = _machine_row(boxes["ada"])["now"]
    _say(turn="started", machine=boxes["ada"], at=start)
    subprocess.run(
        [str(Path(__file__).parent / "lane.sh"), "rollout", ns["bob"]], check=True
    )
    forward.restart()

    def stopped(name: str) -> bool:
        return bool(_machine_row(boxes[name])["desired"] != "running")

    def spared() -> bool:
        row, (replicas, image) = _machine_row(boxes["ada"]), _box_spec(ns["ada"])
        if row["desired"] != "running" or replicas != 1 or image != old:
            raise SystemExit(
                f"Ada's box was touched during its turn: {row['desired']}, {replicas} replicas, {image}"
            )
        return False

    if not _until("Core to stop Bob's and Cy's boxes", lambda: spared() or (stopped("bob") and stopped("cy")),
                  timeout_s):  # fmt: skip
        return 1
    _say(stopped=["bob", "cy"], spared="ada")
    # Five more of Core's sweeps (every 15 s) while the turn lasts: Ada's box stays as it was.
    held = time.monotonic() + 75
    while time.monotonic() < held:
        spared()
        time.sleep(3)
    if not _until(
        "Bob's box to move", lambda: _box_spec(ns["bob"]) == (0, new), timeout_s
    ):
        return 1
    _wake(people["bob"][2], boxes["bob"])
    if wait_ready([(people["bob"][2], boxes["bob"])], timeout_s) or not _until(
        "Bob's box on the new image",
        lambda: _machine_row(boxes["bob"])["image"] == new,
        timeout_s,
    ):
        return 1
    end = _machine_row(boxes["ada"])["now"]
    turns = state / "turns.json"
    kept = json.loads(turns.read_text()) if turns.exists() else []
    kept.append({"machine_id": boxes["ada"], "start": start, "end": end})
    turns.write_text(json.dumps(kept))
    _in_box(ns["ada"], f"rm {BUSY}")
    _end_turn(turn_tenant, turn_agent)
    _say(turn="ended", machine=boxes["ada"], at=end)
    if not _until("Ada's and Cy's boxes to move", lambda: all(
            _box_spec(ns[n]) == (0, new) for n in ("ada", "cy")), timeout_s):  # fmt: skip
        return 1
    for name in ("ada", "cy"):
        _wake(people[name][2], boxes[name])
    if wait_ready([(people[n][2], boxes[n]) for n in ("ada", "cy")], timeout_s):
        return 1
    if not _until("every box on the new image", lambda: all(
            _machine_row(m)["image"] == new for m in boxes.values()), timeout_s):  # fmt: skip
        return 1
    _say(rolled=sorted(boxes.values()))
    return 0


class Forward:
    """`kubectl port-forward` to Core's Service, restarted when Core's pod is replaced."""

    def __init__(self, state: Path) -> None:
        self._state = state
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(
            ["kubectl", "--context", CONTEXT, "-n", "switch-core", "port-forward", "svc/switch-core", f"{PORT}:443"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        _wait_for_forward(Core(self._state))

    def stop(self) -> None:
        if self._process is not None:
            self._process.terminate()
            self._process.wait()

    def restart(self) -> None:
        self.stop()
        self.start()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("scenario", choices=["claim", "people", "faults", "rollout"])
    parser.add_argument("--people", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=420.0)
    args = parser.parse_args()
    kept = json.loads((args.state / "secrets.json").read_text())
    forward = Forward(args.state)
    try:
        forward.start()
        if args.scenario == "rollout":
            return rollout(args.state, forward, args.timeout)
        if args.scenario == "claim":
            return claim(args.state, kept["admin_password"], args.timeout)
        if args.scenario == "faults":
            return faults(args.state, args.timeout)
        return people(args.state, args.people, args.timeout)
    except urllib.error.HTTPError as error:
        print(json.dumps({"refused": error.code, "url": error.url}), flush=True)
        return 1
    finally:
        forward.stop()


def _wait_for_forward(core: Core) -> None:
    for _ in range(30):
        try:
            core.call("GET", "/health")
            return
        except urllib.error.URLError:
            time.sleep(1)
    raise SystemExit("the port-forward to Core never answered")


if __name__ == "__main__":
    sys.exit(main())
