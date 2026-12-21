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
    "deployment": "acme",
    "adminEmail": "admin@example.com",
    "externalSecrets": {
        "dbOwner": {
            "key": "arn:aws:secretsmanager:us-east-1:000000000000:secret:rds!db-0"
        }
    },
    "switch": {
        "switchCore": {"image": CORE, "gatewayPublicUrl": f"https://{HOST}"},
        "gateway": {"image": GATEWAY},
        "clientIdentity": {"serverName": HOST},
        "postgresql": {
            "owner": {"username": "switch_master"},
            "external": {"host": "switch-db.example.us-east-1.rds.amazonaws.com"},
        },
    },
}
HOSTED = [
    "/gateway/hosted-controller",
    "/gateway/hosted-provisioner",
    "/gateway/hosted-network",
    "/gateway/hosted-machines",
]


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
    # Refused by values.schema.json, or by the guards with this message.
    ("release", "", "release must be the release's version"),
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
    ("switch.ingress.mode", "managed", "switch.ingress.mode must stay existing"),
    (
        "ingress.public.host",
        "other.example.com",
        "ingress.public.host must be the server's host name",
    ),
    (
        "switch.ingress.agentApiPaths",
        ["/agents", "/gateway/hosted-controller"],
        "never go on the public load balancer",
    ),
    (
        "switch.ingress.agentApiPaths",
        ["/agents", "/gateway"],
        "would put the box cluster's routes on the public",
    ),
    (
        "ingress.internal.annotations",
        {"alb.ingress.kubernetes.io/scheme": "internet-facing"},
        "scheme must stay internal",
    ),
    (
        "ingress",
        {
            "public": {"annotations": {"alb.ingress.kubernetes.io/group.name": "one"}},
            "internal": {
                "annotations": {"alb.ingress.kubernetes.io/group.name": "one"}
            },
        },
        "share an ALB group",
    ),
    (
        "ingress.internal",
        {
            "className": "nginx",
            "annotations": {"nginx.ingress.kubernetes.io/proxy-body-size": "1m"},
        },
        "proxy-body-size must be at least 5m",
    ),
    ("deployment", "Acme Corp", "deployment must be this install's name"),
    ("adminEmail", "not an address", "adminEmail must be"),
    ("externalSecrets.dbOwner", {"key": ""}, "externalSecrets.dbOwner.key must name"),
    (
        "externalSecrets.keys.secretKeys",
        "shared/core-secret-keys",
        "must be under server/",
    ),
    (
        "externalSecrets.keys.adminPassword",
        "elsewhere/x",
        "must be server/<name> or shared/<name>",
    ),
    ("externalSecrets.enabled", False, "externalSecrets"),
    ("switch.decision", {"enabled": True}, "decision service"),
    ("switch.switchCore.hostedMore", {"unknown": 1}, "hostedMore"),
]


def documents_of(text: str, kind: str) -> list[str]:
    return [d for d in documents(text) if re.search(rf"(?m)^kind: {kind}$", d)]


def paths(ingress: str) -> list[str]:
    return re.findall(r'- path: "?([^"\s]+)"?', ingress)


def every_property_says_when(schema: dict, path: str = "") -> list[str]:
    missing = []
    for key, value in (schema.get("properties") or {}).items():
        if "x-when-to-change" not in value or value.get("x-after-install") not in (
            "safe",
            "restart",
            "never",
        ):
            missing.append(path + key)
        missing += every_property_says_when(value, path + key + ".")
    return missing


def main() -> int:
    problems: list[str] = []
    code, out = render(GOOD)
    if code != 0:
        print(out)
        return 1
    expected = [
        "ConfigMap",
        "Deployment",
        "Deployment",
        "ExternalSecret",
        "ExternalSecret",
        "ExternalSecret",
        "ExternalSecret",
        "Ingress",
        "Ingress",
        "Job",
        "Job",
        "Service",
        "Service",
        "ServiceAccount",
    ]
    if kinds(out) != expected:
        problems.append(f"the example renders {kinds(out)}")
    if (
        "StatefulSet" in out
        or "PersistentVolumeClaim" in out
        or re.search(r"(?m)^kind: Secret$", out)
    ):
        problems.append("the example renders a database, a disk or a Secret")

    # Two load balancers: the box cluster's routes on the internal one only, each to switch-core.
    public = next(
        (d for d in documents_of(out, "Ingress") if "name: sd-public" in d), ""
    )
    internal = next(
        (d for d in documents_of(out, "Ingress") if "name: sd-internal" in d), ""
    )
    if any(p.startswith("/gateway") for p in paths(public)) or "/" not in paths(public):
        problems.append(f"the public load balancer serves {paths(public)}")
    if (
        paths(internal) != HOSTED
        or "alb.ingress.kubernetes.io/scheme: internal" not in internal
    ):
        problems.append(f"the internal load balancer serves {paths(internal)}")
    if "alb.ingress.kubernetes.io/scheme: internet-facing" not in public:
        problems.append("the public load balancer isn't internet-facing")
    if internal.count("name: sd-switch-core") != len(HOSTED):
        problems.append(
            "the internal load balancer sends a route elsewhere than switch-core"
        )

    # External Secrets: made before the hooks that read them, under switch/<deployment>/, nothing inline.
    external = documents_of(out, "ExternalSecret")
    for doc in external:
        if (
            '"helm.sh/hook-weight": "-20"' not in doc
            or "creationPolicy: Orphan" not in doc
        ):
            problems.append(
                "an ExternalSecret isn't a hook before the Jobs, or would delete its Secret on upgrade"
            )
        for key in re.findall(r"key: (\S+)", doc):
            if not (
                key.startswith("switch/acme/")
                or key.startswith("arn:aws:secretsmanager:")
            ):
                problems.append(f"an ExternalSecret reads {key}")
    controller = next(
        (d for d in external if "name: switch-hosted-controller" in d), ""
    )
    # A single-quoted YAML scalar, folded across lines: each line break and its indent read as one space.
    template = re.search(r"controller\.json: '((?:[^']|'')*)'", controller)
    if template is None:
        problems.append("controller.json isn't templated")
    else:
        filled = re.sub(
            r"\{\{ \.(\w+) \| toJson \}\}",
            lambda m: json.dumps(f'"{m.group(1)}"' + "x" * 32),
            re.sub(r"\n\s*", " ", template.group(1)).replace("''", "'"),
        )
        fields = set(json.loads(filled))
        want = {
            "allowed_tenant_ids",
            "allowed_user_ids",
            "agent_api_endpoint",
            "token",
            "provisioner_token",
            "reaper_token",
            "remover_token",
            "network_report_token",
            "egress_threat_token",
        }
        if fields != want:
            problems.append(f"controller.json has {sorted(fields)}")
    if "GATEWAY_ADMIN_EMAIL: admin@example.com" not in out:
        problems.append("the admin e-mail isn't in switch-core's Secret")

    hook = next((d for d in documents(out) if "name: sd-db-runtime-role" in d), "")
    for promise in (
        '"helm.sh/hook": pre-install,pre-upgrade',
        "NOBYPASSRLS",
        "SCRAM-SHA-256$",
        "log_statement = 'none'",
        "REVOKE CONNECT",
        "automountServiceAccountToken: false",
        f"image: {CORE}",
    ):
        if promise not in hook:
            problems.append(f"the runtime role hook lacks {promise!r}")
    inline = [
        line
        for line in re.findall(
            r"(?mi)^[ \t]+[a-z_]*(?:password|token|secret_?key)[a-z_]*:[ \t]*[^\s{|>].*$",
            out,
        )
        if not re.search(r"automountServiceAccountToken: (true|false)$", line)
        # External Secrets' own template, filled in the cluster from Secrets Manager.
        and not re.search(r": '\{\{ \.[A-Za-z_]+ \}\}'$", line)
    ]
    if inline:
        problems.append(f"a credential is rendered inline: {inline}")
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
    code, out = render(changed("ingress.internal", {"className": "nginx"}))
    internal = next(
        (d for d in documents_of(out, "Ingress") if "name: sd-internal" in d), ""
    )
    if code != 0 or "nginx.ingress.kubernetes.io/proxy-body-size: 5m" not in internal:
        problems.append("an nginx internal load balancer doesn't take 5 MiB")
    missing = every_property_says_when(
        json.loads((CHART / "values.schema.json").read_text())
    )
    if missing:
        problems.append(
            f"schema properties without x-when-to-change and x-after-install: {missing}"
        )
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
    total = len(REFUSED) + 9
    print(
        f"{total} checks, {len(problems)} failed"
        if problems
        else f"switch-server: {total} checks passed"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
