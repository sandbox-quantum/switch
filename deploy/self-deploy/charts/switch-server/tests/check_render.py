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
BOXES_API = f"boxes-api.{HOST}"
CERT = "arn:aws:acm:us-east-1:000000000000:certificate/00000000-0000-0000-0000-000000000000"
SG = "sg-00000000000000000"
DB_OWNER = "arn:aws:secretsmanager:us-east-1:000000000000:secret:rds!db-0"
DB_HOST = "switch-db.example.us-east-1.rds.amazonaws.com"

GOOD: dict = {
    "release": "2027.01.0",
    "deployment": "acme",
    "adminEmail": "admin@example.com",
    "externalSecrets": {"store": {"region": "us-east-1"}, "dbOwner": {"key": DB_OWNER}},
    "ingress": {
        "certificateArn": CERT,
        "internal": {"host": BOXES_API, "securityGroupId": SG},
    },
    "switch": {
        "switchCore": {"image": CORE, "gatewayPublicUrl": f"https://{HOST}"},
        "gateway": {"image": GATEWAY},
        "clientIdentity": {"serverName": HOST},
        "postgresql": {
            "owner": {"username": "switch_master"},
            "external": {"host": DB_HOST},
        },
    },
}
HOSTED = [
    "/gateway/hosted-controller",
    "/gateway/hosted-provisioner",
    "/gateway/hosted-network",
    "/gateway/hosted-selfcheck",
]
CONTROLLER_FIELDS = {
    "allowed_tenant_ids",
    "allowed_user_ids",
    "agent_api_endpoint",
    "token",
    "provisioner_token",
    "reaper_token",
    "remover_token",
    "network_report_token",
    "egress_threat_token",
    "operator_token",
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


def documents_of(text: str, kind: str) -> list[str]:
    return [d for d in documents(text) if re.search(rf"(?m)^kind: {kind}$", d)]


def named(text: str, kind: str, name: str) -> str:
    return next((d for d in documents_of(text, kind) if f"\n  name: {name}\n" in d), "")


def kinds(text: str) -> list[str]:
    return sorted(re.search(r"(?m)^kind: (\S+)", d).group(1) for d in documents(text))  # type: ignore[union-attr]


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


def internal(**extra: object) -> dict:
    return {"host": BOXES_API, "securityGroupId": SG, **extra}


# Refused by values.schema.json, or by the guards with this message.
REFUSED = [
    ("switch.global", {"waitImage": ""}, "switch.global.waitImage must be switch-core"),
    (
        "switch.gateway.refusedPaths",
        ["/gateway/hosted-controller"],
        "switch.gateway.refusedPaths must hold",
    ),
    (
        "ingress.public",
        {"annotations": {"alb.ingress.kubernetes.io/actions.hosted-refused": "{}"}},
        "actions.hosted-refused is the chart's own",
    ),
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
        "ingress.internal.host",
        "",
        "ingress.internal.host must be the box cluster's host",
    ),
    ("ingress.internal.host", "boxes-api.other.example", "must be a name under"),
    (
        "ingress.internal",
        {"host": BOXES_API},
        "ingress.internal.securityGroupId must name",
    ),
    ("ingress.internal", internal(openToVpc=True), "can't both be set"),
    (
        "ingress.internal",
        internal(annotations={"alb.ingress.kubernetes.io/scheme": "internet-facing"}),
        "scheme must stay internal",
    ),
    (
        "ingress",
        {
            "certificateArn": CERT,
            "public": {"annotations": {"alb.ingress.kubernetes.io/group.name": "one"}},
            "internal": internal(
                annotations={"alb.ingress.kubernetes.io/group.name": "one"}
            ),
        },
        "share an ALB group",
    ),
    (
        "ingress.internal",
        {
            "className": "nginx",
            "host": BOXES_API,
            "annotations": {"nginx.ingress.kubernetes.io/proxy-body-size": "1m"},
        },
        "proxy-body-size must be at least 5m",
    ),
    (
        "ingress.certificateArn",
        "",
        "ingress.certificateArn must be the ACM certificate",
    ),
    ("deployment", "Acme Corp", "deployment must be this install's name"),
    ("adminEmail", "not an address", "adminEmail must be"),
    ("externalSecrets.dbOwner", {"key": ""}, "externalSecrets.dbOwner.key must name"),
    ("externalSecrets.store", {"region": ""}, "externalSecrets.store.region"),
    (
        "externalSecrets.store",
        {"region": "us-east-1", "kind": "ClusterSecretStore"},
        "must be SecretStore",
    ),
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
    (
        "switch.switchCore.featureFlags",
        {"enabled": ["agent_management", "hosted_agents"]},
        "must keep private_cluster",
    ),
    ("switch.switchCore.featureFlags", {"enabled": []}, "must keep private_cluster"),
    ("switch.switchCore.hostedMore", {"unknown": 1}, "hostedMore"),
    (
        "switch.switchCore.hostedMore",
        {"awsAccountLast4": "123456789012"},
        "awsAccountLast4 must be the account id's last 4 digits",
    ),
    (
        "switch.switchCore.hostedMore",
        {"alertTargetSet": "ops@example.com"},
        "alertTargetSet must be true or false",
    ),
    (
        "switch.switchCore.hostedMore",
        {"boxUpdateMode": "nightly"},
        "boxUpdateMode must be pinned or automatic",
    ),
    (
        "switch.switchCore.hostedMore",
        {"costDeploymentTag": "someone-else"},
        "costDeploymentTag must be this install's deployment",
    ),
]


def check_example(problems: list[str]) -> None:
    code, out = render(GOOD)
    if code != 0:
        problems.append(f"the example doesn't render: {out.strip()[-300:]}")
        return
    expected = sorted(
        [
            "ConfigMap",
            "Deployment",
            "Deployment",
            "Ingress",
            "Ingress",
            "Job",
            "Job",
            "SecretStore",
            "Service",
            "Service",
            "ServiceAccount",
        ]
        + ["ExternalSecret"] * 4
    )
    if kinds(out) != expected:
        problems.append(f"the example renders {kinds(out)}")
    if (
        "StatefulSet" in out
        or "PersistentVolumeClaim" in out
        or re.search(r"(?m)^kind: Secret$", out)
    ):
        problems.append("the example renders a database, a disk or a Secret")

    # switch-core knows it's a self-deployed install: the cluster dashboard and the self-check report need it.
    flags = re.search(r'- name: FEATURE_FLAGS_ENABLED\n\s+value: "([^"]*)"', out)
    if flags is None or "private_cluster" not in flags.group(1).split(","):
        problems.append("switch-core's FEATURE_FLAGS_ENABLED lacks private_cluster")

    # Two load balancers: the box cluster's routes on the internal one only, each to switch-core.
    public = named(out, "Ingress", "sd-public")
    inner = named(out, "Ingress", "sd-internal")
    # The box cluster's routes come first on the public ALB, each its fixed 404; then nothing else under /gateway.
    refused = re.findall(
        r'path: "([^"]+)"\n\s+pathType: Prefix\n\s+backend:\n\s+service:\n\s+name: hosted-refused\n'
        r"\s+port:\n\s+name: use-annotation",
        public,
    )
    if paths(public)[: len(HOSTED)] != HOSTED or refused != HOSTED:
        problems.append(
            f"the public load balancer doesn't refuse the box cluster's routes first: {paths(public)[:4]}"
        )
    if '"statusCode":"404"' not in public or "actions.hosted-refused" not in public:
        problems.append("the public load balancer lacks its fixed-404 action")
    # The public load balancer's paths, held to an allow-list: a new public route (a vendored default, a catch-all)
    # fails here rather than turning up in a live diff.
    public_allowed = HOSTED + [
        "/agents",
        "/agent-sessions",
        "/version",
        "/deeplink",
        "/v1",
        "/mcp",
        "/oauth",
        "/.well-known",
        "/messaging",
        "/plugins",
        "/health",
        "/",
    ]
    if paths(public) != public_allowed:
        problems.append(
            f"the public load balancer's paths aren't the allow-list: {paths(public)}"
        )
    if "/apps" in paths(public):
        problems.append(
            "the public load balancer routes /apps (plug-in apps need a separate host and a review)"
        )
    rest = paths(public)[len(HOSTED) :]
    if any(p.startswith("/gateway") for p in rest) or "/" not in rest:
        problems.append(f"the public load balancer serves {paths(public)}")
    # And the dashboard's nginx refuses them too, behind the catch-all; people's own /gateway/hosted-machines stays.
    nginx = named(out, "ConfigMap", "sd-gateway-nginx")
    if (
        re.findall(r"location \^~ (\S+) \{\n\s+access_log off;\n\s+return 404;", nginx)
        != HOSTED
    ):
        problems.append("the gateway's nginx doesn't refuse the box cluster's routes")
    # QA K-2: the self-check's report, by name, so it can't drop out with a change to HOSTED.
    selfcheck = "/gateway/hosted-selfcheck"
    if selfcheck not in paths(inner):
        problems.append(
            "K-2: the internal load balancer doesn't route the self-check's report to switch-core"
        )
    if selfcheck not in refused:
        problems.append(
            "K-2: the public load balancer doesn't answer the self-check's report with its fixed 404"
        )
    if f"location ^~ {selfcheck} {{" not in nginx:
        problems.append(
            "K-2: the gateway's nginx doesn't refuse the self-check's report"
        )
    if "/gateway/hosted-machines" in public + inner + nginx:
        problems.append(
            "/gateway/hosted-machines (people's own) is refused or moved off the public load balancer"
        )
    if "alb.ingress.kubernetes.io/scheme: internet-facing" not in public:
        problems.append("the public load balancer isn't internet-facing")
    if (
        paths(inner) != HOSTED
        or "alb.ingress.kubernetes.io/scheme: internal" not in inner
    ):
        problems.append(f"the internal load balancer serves {paths(inner)}")
    if inner.count("name: sd-switch-core") != len(HOSTED):
        problems.append(
            "the internal load balancer sends a route elsewhere than switch-core"
        )
    for promise in (
        f'host: "{BOXES_API}"',
        f"alb.ingress.kubernetes.io/security-groups: {SG}",
        f"certificate-arn: {CERT}",
    ):
        if promise not in inner:
            problems.append(f"the internal load balancer lacks {promise!r}")
    if f"certificate-arn: {CERT}" not in public:
        problems.append("the public load balancer lacks the certificate")

    # The store: namespaced, made before the ExternalSecrets, which come before the Jobs that read them.
    store = named(out, "SecretStore", "switch-secrets-manager")
    if '"helm.sh/hook-weight": "-30"' not in store or "region: us-east-1" not in store:
        problems.append(
            "the SecretStore isn't a hook before the ExternalSecrets, in the region"
        )
    for doc in documents_of(out, "ExternalSecret"):
        if (
            '"helm.sh/hook-weight": "-20"' not in doc
            or "creationPolicy: Orphan" not in doc
        ):
            problems.append(
                "an ExternalSecret isn't a hook before the Jobs, or would delete its Secret on upgrade"
            )
        if "kind: SecretStore\n    name: switch-secrets-manager" not in doc:
            problems.append("an ExternalSecret reads through another store")
        for key in re.findall(r"key: (\S+)", doc):
            if not (
                key.startswith("switch/acme/")
                or key.startswith("arn:aws:secretsmanager:")
            ):
                problems.append(f"an ExternalSecret reads {key}")
    controller = named(out, "ExternalSecret", "switch-hosted-controller")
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
        if set(json.loads(filled)) != CONTROLLER_FIELDS:
            problems.append(f"controller.json has {sorted(json.loads(filled))}")
    if "GATEWAY_ADMIN_EMAIL: admin@example.com" not in out:
        problems.append("the admin e-mail isn't in switch-core's Secret")
    for name, key in (
        ("SECRET_KEYS", "server/secret-keys"),
        ("keyed-id.key", "server/visibility-key"),
        ("operator_token", "shared/operator-token"),
    ):
        if not re.search(
            rf"secretKey: {re.escape(name)}\n\s+remoteRef:\n\s+key: switch/acme/{key}\n",
            out,
        ):
            problems.append(f"{name} isn't read from switch/acme/{key}")

    hook = named(out, "Job", "sd-db-runtime-role")
    for promise in (
        '"helm.sh/hook": pre-install,pre-upgrade',
        "NOBYPASSRLS",
        "SCRAM-SHA-256$",
        "log_statement = 'none'",
        "REVOKE CONNECT",
        "automountServiceAccountToken: false",
        "WITH LOGIN PASSWORD",
        "rolbypassrls",
        "pg_has_role",
        "COMMENT ON ROLE",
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
    if "busybox" in out:
        problems.append(
            "an init container runs busybox, which the release doesn't ship"
        )
    for name in (
        "DB_SSL_MODE",
        "HOSTED_CONTROLLER_CONFIG_PATH",
        "VISIBILITY_KEYED_ID_KEY_PATH",
    ):
        if f"name: {name}" not in out:
            problems.append(f"switch-core lacks {name}")


def check_settings(problems: list[str]) -> None:
    code, out = render(
        changed("switch.switchCore.hostedMore", {"waitLimitMinutes": 15})
    )
    if (
        code != 0
        or 'name: HOSTED_WAIT_LIMIT_MINUTES\n              value: "15"' not in out
    ):
        problems.append("hostedMore.waitLimitMinutes doesn't reach switch-core")
    code, out = render(changed("ingress.public", {"className": "nginx"}))
    if code != 0 or "hosted-refused" in named(out, "Ingress", "sd-public"):
        problems.append("an nginx public ingress renders the ALB's action")
    if code == 0 and "location ^~ /gateway/hosted-controller" not in named(
        out, "ConfigMap", "sd-gateway-nginx"
    ):
        problems.append(
            "with an nginx public ingress, the gateway doesn't refuse the box cluster's routes"
        )
    code, out = render(
        changed("ingress.internal", {"className": "nginx", "host": BOXES_API})
    )
    if code != 0 or "nginx.ingress.kubernetes.io/proxy-body-size: 5m" not in named(
        out, "Ingress", "sd-internal"
    ):
        problems.append("an nginx internal load balancer doesn't take 5 MiB")
    code, out = render(
        changed("ingress.internal", {"host": BOXES_API, "openToVpc": True})
    )
    if code != 0 or "security-groups" in named(out, "Ingress", "sd-internal"):
        problems.append(
            "openToVpc doesn't render an internal load balancer without a security group"
        )
    missing = every_property_says_when(
        json.loads((CHART / "values.schema.json").read_text())
    )
    if missing:
        problems.append(
            f"schema properties without x-when-to-change and x-after-install: {missing}"
        )


def check_values_from_terraform(problems: list[str]) -> None:
    """Terraform's outputs, release.json and an e-mail make values that render, with the install's own images."""
    tf = {
        "deployment_name": {"value": "acme"},
        "server_url": {"value": f"https://{HOST}"},
        "region": {"value": "us-east-1"},
        "db_master_secret_arn": {"value": DB_OWNER},
        "certificate_arn": {"value": CERT},
        "boxes_api_host": {"value": BOXES_API},
        "db_endpoint": {"value": {"host": DB_HOST, "port": 5432}},
        "db_owner_username": {"value": "switch_master"},
        "internal_alb_subnet_ids": {
            "value": ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
        },
        "aws_account_last4": {"value": "9012"},
        "account_alias": {"value": "acme-switch"},
    }
    release = {
        "release": "2027.01.0",
        "core": "ghcr.io/example/switch-core@sha256:" + "1" * 64,
        "gateway": "ghcr.io/example/gateway@sha256:" + "2" * 64,
    }
    registry = "000000000000.dkr.ecr.us-east-1.amazonaws.com"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "tf.json").write_text(json.dumps(tf))
        (Path(tmp) / "release.json").write_text(json.dumps(release))
        command = [
            sys.executable,
            str(CHART / "values_from_terraform.py"),
            "--terraform",
            f"{tmp}/tf.json",
            "--release",
            f"{tmp}/release.json",
            "--admin-email",
            "admin@example.com",
            "--image-registry",
            registry,
            "--internal-alb-security-group",
            SG,
        ]
        made = subprocess.run(command, capture_output=True, text=True, check=False)
        if made.returncode != 0:
            problems.append(
                f"values_from_terraform.py failed: {made.stderr.strip()[-300:]}"
            )
            return
        code, out = render(json.loads(made.stdout))
        if (
            any(
                f"name: {n}" not in out
                for n in (
                    "HOSTED_AWS_ACCOUNT_LAST4",
                    "HOSTED_AWS_REGION",
                    "HOSTED_ALERT_TARGET_SET",
                    "HOSTED_BOX_UPDATE_MODE",
                    "CLUSTER_COST_DEPLOYMENT_TAG",
                )
            )
            or "123456789012" in out
        ):
            problems.append(
                "values_from_terraform.py doesn't carry the account's last 4 digits (and only those)"
            )
        if (
            "alb.ingress.kubernetes.io/subnets: subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb"
            not in named(out, "Ingress", "sd-internal")
        ):
            problems.append(
                "the internal load balancer isn't put in Terraform's internal_alb_subnet_ids"
            )
        if (
            code != 0
            or f"image: {registry}/switch-acme/switch-core@sha256:{'1' * 64}" not in out
        ):
            problems.append(
                f"values_from_terraform.py's values don't render: {out.strip()[-300:]}"
            )
        # --selfcheck: refused until Terraform has made the token, then it turns on selfcheck_token.
        if (
            subprocess.run(
                [*command, "--selfcheck"], capture_output=True, text=True, check=False
            ).returncode
            == 0
        ):
            problems.append(
                "values_from_terraform.py --selfcheck takes outputs with no shared/selfcheck-token"
            )
        tf["secret_names"] = {
            "value": {"shared/selfcheck-token": "switch/acme/shared/selfcheck-token"}
        }
        (Path(tmp) / "tf.json").write_text(json.dumps(tf))
        made = subprocess.run(
            [*command, "--selfcheck"], capture_output=True, text=True, check=False
        )
        if made.returncode != 0 or json.loads(made.stdout)["externalSecrets"].get(
            "keys"
        ) != {"selfcheckToken": "shared/selfcheck-token"}:
            problems.append(
                f"values_from_terraform.py --selfcheck doesn't set the token: {made.stderr.strip()[-200:]}"
            )
        tf["region"]["sensitive"] = True
        (Path(tmp) / "tf.json").write_text(json.dumps(tf))
        if (
            subprocess.run(
                command, capture_output=True, text=True, check=False
            ).returncode
            == 0
        ):
            problems.append("values_from_terraform.py takes a sensitive output")


def check_account_line(problems: list[str]) -> None:
    """The cluster page's account line reaches switch-core as the alias and the last 4 digits, never more."""
    code, out = render(
        changed(
            "switch.switchCore.hostedMore",
            {
                "awsAccountAlias": "acme-switch",
                "awsAccountLast4": "0012",
                "awsRegion": "us-east-2",
                "alertTargetSet": "true",
                "boxUpdateMode": "pinned",
                "costDeploymentTag": "acme",
            },
        )
    )
    core = named(out, "Deployment", "sd-switch-core") if code == 0 else ""
    for name, value in (
        ("HOSTED_AWS_ACCOUNT_ALIAS", "acme-switch"),
        ("HOSTED_AWS_ACCOUNT_LAST4", "0012"),
        ("HOSTED_AWS_REGION", "us-east-2"),
        ("HOSTED_ALERT_TARGET_SET", "true"),
        ("HOSTED_BOX_UPDATE_MODE", "pinned"),
        ("CLUSTER_COST_DEPLOYMENT_TAG", "acme"),
    ):
        if not re.search(rf"- name: {name}\n\s+value: \"?{value}\"?\n", core):
            problems.append(f"{name} doesn't reach switch-core")


def check_selfcheck(problems: list[str]) -> None:
    """The self-check intake: off by default (no selfcheck_token in controller.json, which a Core without the intake
    refuses); on, controller.json carries it, read from shared/selfcheck-token. Its route is the box cluster's: on
    the internal load balancer, refused on the public one (HOSTED, checked in check_example)."""
    code, out = render(
        changed("externalSecrets.keys.selfcheckToken", "shared/selfcheck-token")
    )
    if code != 0:
        problems.append(f"the self-check token doesn't render: {out.strip()[-300:]}")
        return
    controller = named(out, "ExternalSecret", "switch-hosted-controller")
    if '"selfcheck_token": {{ .selfcheck_token | toJson }}' not in re.sub(
        r"\n\s*", " ", controller
    ):
        problems.append("controller.json has no selfcheck_token with the self-check on")
    if not re.search(
        r"secretKey: selfcheck_token\n\s+remoteRef:\n\s+key: switch/acme/shared/selfcheck-token\n",
        out,
    ):
        problems.append(
            "selfcheck_token isn't read from switch/acme/shared/selfcheck-token"
        )
    code, out = render(copy.deepcopy(GOOD))
    if "selfcheck_token" in out:
        problems.append("selfcheck_token is in controller.json with the self-check off")


#: Core's /gateway/hosted-* routes that are people's own, reached from the dashboard and Console: public.
PEOPLES_HOSTED = {"/gateway/hosted-machines"}


def check_hosted_routes_classified(problems: list[str]) -> None:
    """Every /gateway/hosted-* prefix Core serves is either the box cluster's (internal only, refused on the public
    side: HOSTED) or people's own (PEOPLES_HOSTED). A new one fails here until someone says which, so a box-only
    route is never public by default. And every prefix the box workers call is the box cluster's."""
    repo = CHART.parents[3]
    core = repo / "core" / "switch_core"
    controller = repo / "deploy" / "hosted" / "controller" / "src"
    if not core.is_dir() or not controller.is_dir():
        problems.append(
            "Core's or the box workers' source isn't beside the chart: can't check the hosted routes"
        )
        return
    served = set()
    for path in core.rglob("*.py"):
        for prefix in re.findall(
            r'(?:APIRouter\(prefix=|@router\.[a-z]+\()"(/hosted-[a-z-]+)',
            path.read_text(),
        ):
            served.add("/gateway" + prefix)
    called = set()
    for path in controller.rglob("*.py"):
        called |= set(re.findall(r'"(/gateway/hosted-[a-z-]+)', path.read_text()))
    unclassified = served - set(HOSTED) - PEOPLES_HOSTED
    if unclassified:
        problems.append(
            f"Core serves {sorted(unclassified)}, which is neither the box cluster's (add it to switchServer.hostedPaths, "
            "switch.gateway.refusedPaths and HOSTED) nor people's own (PEOPLES_HOSTED)"
        )
    if set(HOSTED) - served:
        problems.append(
            f"the chart refuses {sorted(set(HOSTED) - served)}, which Core no longer serves"
        )
    if called - set(HOSTED):
        problems.append(
            f"the box workers call {sorted(called - set(HOSTED))}, which isn't on the internal load balancer"
        )


def main() -> int:
    problems: list[str] = []
    check_example(problems)
    check_selfcheck(problems)
    check_account_line(problems)
    check_settings(problems)
    check_values_from_terraform(problems)
    check_hosted_routes_classified(problems)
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
    total = len(REFUSED) + 6
    print(
        f"{total} groups of checks, {len(problems)} failed"
        if problems
        else f"switch-server: {total} groups of checks passed"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
