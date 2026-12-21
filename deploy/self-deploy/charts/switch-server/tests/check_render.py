#!/usr/bin/env python3
"""The switch-server chart keeps the self-deploy rules: the example renders as promised, and each rule refuses the
values that break it, with its message. Needs `helm` on the path (or HELM); the standard library only.

    python3 deploy/self-deploy/charts/switch-server/tests/check_render.py
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CHART = Path(__file__).resolve().parents[1]
HELM = os.environ.get("HELM", "helm")
CORE = "registry.example.com/switch/switch-core@sha256:" + "1" * 64
GATEWAY = "registry.example.com/switch/gateway@sha256:" + "2" * 64
HOST = "switch.example.com"

GOOD: dict = {
    "release": "2027.01.0",
    "switch": {
        "ingress": {"className": "alb", "host": HOST},
        "switchCore": {"image": CORE, "gatewayPublicUrl": f"https://{HOST}"},
        "gateway": {"image": GATEWAY},
        "clientIdentity": {"serverName": HOST},
        "postgresql": {
            "owner": {"username": "switch_owner"},
            "external": {"host": "switch-db.example.us-east-1.rds.amazonaws.com"},
        },
    },
}


def render(values: dict) -> tuple[int, str]:
    with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
        json.dump(values, file)
        file.flush()
        done = subprocess.run(
            [HELM, "template", "sd", str(CHART), "-f", file.name],
            capture_output=True,
            text=True,
            check=False,
        )
    return done.returncode, done.stdout + done.stderr


def changed(path: str, value: object) -> dict:
    values = copy.deepcopy(GOOD)
    *parents, last = path.split(".")
    node = values
    for key in parents:
        node = node.setdefault(key, {})
    node[last] = value
    return values


def documents(text: str) -> list[str]:
    return [d for d in text.split("\n---\n") if "\nkind: " in "\n" + d]


def kinds(text: str) -> list[str]:
    return sorted(re.search(r"(?m)^kind: (\S+)", d).group(1) for d in documents(text))  # type: ignore[union-attr]


REFUSED = [
    ("release", "", "release must be the release's version"),
    # Refused by values.schema.json, or by the guards with this message.
    (
        "switch.switchCore.image",
        "registry.example.com/switch/switch-core:latest",
        "switch.switchCore.image must be",
    ),
    (
        "switch.gateway.image",
        "gateway@sha256:" + "2" * 64,
        "switch.gateway.image must be",
    ),
    (
        "switch.secrets.secretKeys",
        "202701:" + "x" * 40,
        "switch.secrets.secretKeys is set",
    ),
    (
        "switch.secrets.postgresPassword",
        "hunter2",
        "switch.secrets.postgresPassword is set",
    ),
    ("switch.secrets.existingSecret", "", "switch.secrets.existingSecret must name"),
    ("switch.postgresql.mode", "managed", "postgresql.mode"),
    ("switch.postgresql.sslMode", "require", "sslMode"),
    (
        "switch.postgresql.caBundle",
        {"existingConfigMap": "", "contents": "x"},
        "caBundle.existingConfigMap must name",
    ),
    ("switch.postgresql.owner", {"username": "switch_app"}, "must differ"),
    ("switch.postgresql.requireRestrictedRole", False, "requireRestrictedRole"),
    (
        "switch.switchCore.hostedControllerSecret",
        "",
        "hostedControllerSecret must name",
    ),
    (
        "switch.switchCore.visibilityKeyedIdKeySecret",
        "",
        "visibilityKeyedIdKeySecret must name",
    ),
    (
        "switch.switchCore.gatewayPublicUrl",
        f"http://{HOST}",
        "gatewayPublicUrl must be https",
    ),
    (
        "switch.clientIdentity.serverName",
        "switch.local",
        "serverName must be the server's host name",
    ),
    ("switch.retainTuwunelData", True, "retainTuwunelData"),
    (
        "switch.ingress.host",
        "other.example.com",
        "ingress.host must be the server's host name",
    ),
    ("switch.ingress.tls", {"enabled": False}, "tls.enabled must be true"),
    (
        "switch.ingress.agentApiPaths",
        ["/agents", "/v1"],
        "/gateway/hosted-controller to switch-core",
    ),
    (
        "switch.ingress.annotations",
        {"nginx.ingress.kubernetes.io/proxy-body-size": "1m"},
        "proxy-body-size must be at least 5m",
    ),
    ("switch.decision", {"enabled": True}, "decision service"),
    ("switch.switchCore.hostedMore", {"unknown": 1}, "hostedMore"),
]


def main() -> int:
    problems: list[str] = []
    code, out = render(GOOD)
    if code != 0:
        print(out)
        return 1
    if kinds(out) != [
        "ConfigMap",
        "Deployment",
        "Deployment",
        "Ingress",
        "Job",
        "Job",
        "Service",
        "Service",
        "ServiceAccount",
    ]:
        problems.append(f"the example renders {kinds(out)}")
    if "StatefulSet" in out or "PersistentVolumeClaim" in out:
        problems.append("the example renders a database or a disk in the cluster")
    for path in (
        "/gateway/hosted-controller",
        "/gateway/hosted-provisioner",
        "/gateway/hosted-network",
        "/gateway/hosted-machines",
    ):
        if not re.search(
            rf'path: "{re.escape(path)}"\n\s+pathType: Prefix\n\s+backend:\n\s+service:\n\s+name: sd-switch-core',
            out,
        ):
            problems.append(f"{path} isn't routed to switch-core")
    hook = next((d for d in documents(out) if "name: sd-db-runtime-role" in d), "")
    for promise in (
        '"helm.sh/hook": pre-install,pre-upgrade',
        "NOBYPASSRLS",
        "automountServiceAccountToken: false",
        f"image: {CORE}",
    ):
        if promise not in hook:
            problems.append(f"the runtime role hook lacks {promise!r}")
    # A value set inline under a credential-sounding key (a volume's `secret:` block opens on the next line).
    inline = [
        line
        for line in re.findall(
            r"(?mi)^[ \t]+[a-z_]*(?:password|token|secret_?key)[a-z_]*:[ \t]*[^\s{|>].*$",
            out,
        )
        if not re.search(r"automountServiceAccountToken: (true|false)$", line)
    ]
    if inline:
        problems.append("a credential is rendered inline")
    for name in (
        "DB_SSL_MODE",
        "HOSTED_CONTROLLER_CONFIG_PATH",
        "VISIBILITY_KEYED_ID_KEY_PATH",
    ):
        if f"name: {name}" not in out:
            problems.append(f"switch-core lacks {name}")
    code, out = render(
        changed("switch.switchCore.hostedMore", {"waitLimitMinutes": 15})
    )
    if (
        code != 0
        or 'name: HOSTED_WAIT_LIMIT_MINUTES\n              value: "15"' not in out
    ):
        problems.append("hostedMore.waitLimitMinutes doesn't reach switch-core")
    for path, value, message in REFUSED:
        code, out = render(changed(path, value))
        if code == 0:
            problems.append(f"{path}={value!r} renders")
        elif (
            message not in out
            and "don't meet the specifications of the schema" not in out
        ):
            problems.append(
                f"{path}={value!r} is refused without saying {message!r}: {out.strip()[-300:]}"
            )
    for problem in problems:
        print("FAIL:", problem)
    print(
        f"{len(REFUSED) + 2 - len(problems)} checks, {len(problems)} failed"
        if problems
        else f"switch-server: {len(REFUSED) + 2} checks passed"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
