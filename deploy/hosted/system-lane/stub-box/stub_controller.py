"""The system lane's box controller: enrols with the code the box scaler wrote, then reports an idle box.

It does what Core sees of a real box's controller and nothing else: `POST /v1/management/controllers/enroll` with
the one-time code from `/etc/switch/enrol/code`, the credential kept on the box's controller disk so a restart
doesn't need a new code, the credential exchanged for an access token, and a status report every few seconds saying
no session runs, or one while `stub-busy` is on the controller disk (the lane's driver touches it to hold a turn). It reaches `SWITCH_SERVER` the way the real controller does: through the box's proxy
(`HTTPS_PROXY`, squid, the box's one way out; it has no DNS), trusting the box's CA (`NODE_EXTRA_CA_CERTS`). It logs
fixed words and HTTP statuses only, never a code, credential or token.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SERVER = os.environ["SWITCH_SERVER"].rstrip("/")
CA = os.environ.get("NODE_EXTRA_CA_CERTS", "/etc/switch/ca/ca.crt")
DATA = Path(os.environ.get("SWITCH_CONTROLLER_DATA_DIR", "/data/controller"))
CODE = Path("/etc/switch/enrol/code")
CREDENTIAL = DATA / "stub-credential.json"
SEQ = DATA / "stub-status-seq"
BUSY = DATA / "stub-busy"
REPORT_EVERY_S = 5.0
VERSION = "0.0.0-system-lane"
PLATFORM = {"os": "linux", "arch": "x64", "os_version": "6.1.0"}

_context = ssl.create_default_context(cafile=CA)
# The default proxy handler: HTTPS_PROXY and NO_PROXY from the box's environment.
_opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_context))


def log(words: str) -> None:
    print(f"stub-box: {words}", flush=True)


def call(method: str, path: str, body: Any, token: str | None = None) -> Any:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        SERVER + path, data=json.dumps(body).encode(), method=method, headers=headers
    )
    with _opener.open(request, timeout=10) as answer:
        raw = answer.read()
    return json.loads(raw) if raw else None


def enrolled() -> dict[str, str]:
    """The controller's id and credential: kept from an earlier start, or got now with the box's code."""
    if CREDENTIAL.exists():
        return json.loads(CREDENTIAL.read_text())
    while not CODE.exists() or not CODE.read_text().strip():
        time.sleep(1)
    answer = call(
        "POST",
        "/v1/management/controllers/enroll",
        {
            "proof": {"kind": "enrollment_code", "code": CODE.read_text().strip()},
            "controller": {
                "kind": "daemon",
                "name": "system-lane-box",
                "platform": PLATFORM,
                "version": VERSION,
            },
        },
    )
    kept = {
        "controller_id": answer["controller_id"],
        "credential": answer["credential"],
    }
    DATA.mkdir(parents=True, exist_ok=True)
    CREDENTIAL.write_text(json.dumps(kept))
    CREDENTIAL.chmod(0o600)
    log("enrolled")
    return kept


def next_seq(path: Path = SEQ, now_ms: int | None = None) -> int:
    """Monotonic status sequence persisted on the controller disk so a restarted
    box never falls behind the seq Core already stored."""
    previous = 0
    if path.exists():
        raw = path.read_text().strip()
        if raw:
            previous = int(raw)
    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    value = max(previous + 1, current_ms)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(value))
    tmp.replace(path)
    return value


def status(seq: int) -> dict[str, Any]:
    return {
        "seq": seq,
        "observed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "controller": {"version": VERSION, "protocol": 2, "assignment_revision": 0},
        "machine": {
            "platform": PLATFORM,
            "disk_free_bytes": 10 * 2**30,
            "disk_total_bytes": 20 * 2**30,
            "mem_free_bytes": 2**30,
            "mem_total_bytes": 2 * 2**30,
            "sessions_running": 1 if BUSY.exists() else 0,
            "sessions_max": 4,
        },
        "providers": [],
        "tools": [],
        "agents": [],
    }


def main() -> int:
    while True:
        try:
            me = enrolled()
            break
        except urllib.error.HTTPError as error:
            log(f"enrol refused ({error.code})")
            if error.code in (400, 401, 422):
                return 1
        except (urllib.error.URLError, OSError) as error:
            log(f"enrol failed ({type(error).__name__})")
        time.sleep(3)
    token: str | None = None
    while True:
        try:
            if token is None:
                token = call(
                    "POST",
                    f"/v1/management/controllers/{me['controller_id']}/token",
                    {"credential": me["credential"]},
                )["access_token"]
            call(
                "PUT",
                f"/v1/management/controllers/{me['controller_id']}/status",
                status(next_seq()),
                token,
            )
        except urllib.error.HTTPError as error:
            log(f"report refused ({error.code})")
            token = None
        except (urllib.error.URLError, OSError) as error:
            log(f"report failed ({type(error).__name__})")
        time.sleep(REPORT_EVERY_S)


if __name__ == "__main__":
    sys.exit(main())
