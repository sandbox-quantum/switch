"""The system lane's scenario driver: people sign in and ask for their boxes, then wait until the boxes serve them.

    python3 drive.py STATE_DIR claim [--timeout 300]     # the administrator asks for one box
    python3 drive.py STATE_DIR people [--people 2]       # each person makes two workspaces and asks for a box in
                                                         # each, twice at once

`people` makes its accounts with `switch-accounts create` in Core's pod (named for the run, so a second run on the
same lane makes new ones), signs each in, makes two workspaces through `POST /gateway/organizations`, and in each
workspace sends two `ensure` requests at once on one session: both must answer with the same machine. It waits until
every machine is ready.

Talks to Core over HTTPS through a `kubectl port-forward` of its own (127.0.0.1:18443, the lane's context only),
trusting the lane's CA. Prints one JSON line per state change and exits 0 once every machine is ready with a
controller that has reported, 1 if one fails, an answer is refused, or the timeout passes. Prints no token or
password.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import secrets
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PORT = 18443
BASE = f"https://localhost:{PORT}"
CONTEXT = "kind-switch-system-lane"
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("scenario", choices=["claim", "people"])
    parser.add_argument("--people", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=420.0)
    args = parser.parse_args()
    kept = json.loads((args.state / "secrets.json").read_text())
    forward = subprocess.Popen(
        [
            "kubectl",
            "--context",
            CONTEXT,
            "-n",
            "switch-core",
            "port-forward",
            "svc/switch-core",
            f"{PORT}:443",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_forward(Core(args.state))
        if args.scenario == "claim":
            return claim(args.state, kept["admin_password"], args.timeout)
        return people(args.state, args.people, args.timeout)
    except urllib.error.HTTPError as error:
        print(json.dumps({"refused": error.code, "url": error.url}), flush=True)
        return 1
    finally:
        forward.terminate()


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
