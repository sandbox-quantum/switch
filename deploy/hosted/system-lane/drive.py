"""The system lane's scenario driver: a person signs in and asks for their box, then waits until it serves them.

    python3 drive.py STATE_DIR claim [--timeout 300]

Talks to Core over HTTPS through a `kubectl port-forward` of its own (127.0.0.1:18443, the lane's context only),
trusting the lane's CA. Prints one JSON line per state change and exits 0 once the machine is ready with a
controller that has reported, 1 if it fails or the timeout passes. Prints no token or password.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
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

    def sign_in(self, password: str) -> None:
        self.call("POST", "/gateway/auth/login", {"email": ADMIN, "password": password})


def claim(core: Core, timeout_s: float) -> int:
    machine = core.call("POST", "/gateway/hosted-machines/ensure", {})
    machine_id = machine["machine_id"]
    deadline = time.monotonic() + timeout_s
    last: tuple[Any, ...] | None = None
    while time.monotonic() < deadline:
        m = core.call("GET", f"/gateway/hosted-machines/{machine_id}")
        now = (
            m["state"],
            m["controller_id"] is not None,
            m["heartbeat_at"] is not None,
            m["error_code"],
        )
        if now != last:
            print(json.dumps({"machine": machine_id, "state": now[0], "controller": now[1],
                              "reported": now[2], "error": now[3]}), flush=True)  # fmt: skip
            last = now
        if (
            m["state"] in ("ready", "running")
            and m["controller_id"]
            and m["heartbeat_at"]
        ):
            return 0
        if m["state"] == "error":
            return 1
        time.sleep(3)
    print(json.dumps({"machine": machine_id, "timeout": timeout_s}), flush=True)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("scenario", choices=["claim"])
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args()
    secrets = json.loads((args.state / "secrets.json").read_text())
    core = Core(args.state)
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
        _wait_for_forward(core)
        core.sign_in(secrets["admin_password"])
        return claim(core, args.timeout)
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
