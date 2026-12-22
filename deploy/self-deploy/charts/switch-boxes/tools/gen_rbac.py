#!/usr/bin/env python3
"""Writes the switch-boxes chart's RBAC from the cluster contract (`deploy/hosted/contract/rbac.json`).

Every service account the contract records gets exactly the calls its code makes, and nothing else:

- a call in a fixed namespace is granted by a Role there;
- a call in a box namespace, or on a cluster-scoped object, is granted by a ClusterRole bound cluster-wide (RBAC can't
  name a namespace by pattern), narrowed by name wherever the contract names the object. The admission policies narrow
  it further;
- a cross-namespace `list` gets a ClusterRole of its own, per resource, so the widest read each account has is one
  object a reviewer can find by name (`switch-boxes-<account>-list-<resource>`);
- the controller's calls on a box's pod and events come through the two RoleBindings the operator makes in every box
  (`switch-box-watch`, `switch-operator-restart`), to the ClusterRoles of the same names made here; the operator may
  bind those two and no other.

A name the contract records as a placeholder (`(node)`, `(drain-room)`, ...) stands for every name of a shape, so its
grant can't carry `resourceNames`. A `create` is narrowed by name only on a subresource (an eviction names its pod in
the path), and a `list` is never asked by name.

Accounts the contract lists as `unrecorded` (the node gate, the placer) aren't written here: their RBAC is hand-written
in `templates/node-gate.yaml`. Kubernetes' own controllers (`builtin`) use the cluster's built-in roles. People in the
contract's `groups` (the v1 migration runner's operators) are written behind `rbac.migrationRunners`, off by default:
a new deployment has no v1 boxes to migrate.

    python3 -I tools/gen_rbac.py            # rewrite templates/rbac.yaml
    python3 -I tools/gen_rbac.py --check    # exit 1 if templates/rbac.yaml is stale
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CHART = HERE.parent
REPO = CHART.parents[3]
CONTRACT = REPO / "deploy" / "hosted" / "contract" / "rbac.json"
OUT = CHART / "templates" / "rbac.yaml"

BOX = "(box)"
PREFIX = "switch-boxes"
WATCH, RESTART = "switch-box-watch", "switch-operator-restart"
CONTROLLER = "system:serviceaccount:switch-hosted:switch-hosted-controller"
PROVISIONER = "system:serviceaccount:switch-hosted:switch-hosted-provisioner"
# The controller's calls each per-box ClusterRole grants: (verb, group, resource, name).
WATCH_CALLS = {
    ("get", "", "pods", "box-0"),
    ("patch", "", "pods", "box-0"),
    ("create", "", "events", ""),
    ("list", "", "events", ""),
    ("get", "metrics.k8s.io", "pods", "box-0"),
}
RESTART_CALLS = {("get", "", "pods", "box-0"), ("delete", "", "pods", "box-0")}
LABELS = {
    "app.kubernetes.io/part-of": "switch-boxes",
    "switch.dev/rbac-from": "contract",
}


def _fixed(name: str) -> bool:
    """A name the contract records as itself, not a placeholder for every name of a shape."""
    return bool(name) and not name.startswith("(")


def _resource(call: dict[str, str]) -> str:
    return call["resource"] + (f"/{call['subresource']}" if call["subresource"] else "")


def _key(call: dict[str, str]) -> tuple[str, str, str, str]:
    return (call["verb"], call["group"], call["resource"], call["name"])


def rules(calls: list[dict[str, str]]) -> list[dict[str, Any]]:
    """RBAC rules granting exactly these calls: per group and resource, the verbs that name an object with their
    names, and the rest without."""
    grouped: dict[tuple[str, str, bool], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for call in calls:
        # A create names its object only on a subresource (the name is in the path: an eviction of box-0).
        named = (
            _fixed(call["name"])
            and call["verb"] != "list"
            and (call["verb"] != "create" or call["subresource"])
        )
        grouped[(call["group"], _resource(call), named)][call["verb"]].add(
            call["name"] if named else ""
        )
    out: list[dict[str, Any]] = []
    for (group, resource, named), verbs in sorted(grouped.items()):
        if named:
            by_names: dict[tuple[str, ...], set[str]] = defaultdict(set)
            for verb, names in verbs.items():
                by_names[tuple(sorted(names))].add(verb)
            for names, verb_set in sorted(by_names.items()):
                out.append(
                    {
                        "apiGroups": [group],
                        "resources": [resource],
                        "resourceNames": list(names),
                        "verbs": sorted(verb_set),
                    }
                )
        else:
            out.append(
                {"apiGroups": [group], "resources": [resource], "verbs": sorted(verbs)}
            )
    return out


def _meta(name: str, namespace: str | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": name, "labels": dict(LABELS)}
    if namespace is not None:
        meta["namespace"] = namespace
    return meta


def _role_pair(
    kind: str,
    name: str,
    namespace: str | None,
    role_rules: list[dict[str, Any]],
    subjects: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    binding = "RoleBinding" if kind == "Role" else "ClusterRoleBinding"
    return [
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": kind,
            "metadata": _meta(name, namespace),
            "rules": role_rules,
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": binding,
            "metadata": _meta(name, namespace),
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": kind,
                "name": name,
            },
            "subjects": subjects,
        },
    ]


def _short(account: str) -> str:
    return account.rsplit(":", 1)[-1]


def _subjects(account: str, contract: dict[str, Any]) -> list[dict[str, Any]]:
    if account.startswith("system:serviceaccount:"):
        _, _, namespace, name = account.split(":")
        return [{"kind": "ServiceAccount", "name": name, "namespace": namespace}]
    return [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": group}
        for group in contract["groups"][account]
    ]


def account_objects(
    account: str, calls: list[dict[str, str]], contract: dict[str, Any]
) -> list[dict[str, Any]]:
    short = _short(account)
    subjects = _subjects(account, contract)
    objects: list[dict[str, Any]] = []
    if account == CONTROLLER:
        through_bindings = WATCH_CALLS | RESTART_CALLS
        calls = [
            c
            for c in calls
            if not (
                c["namespace"] == BOX
                and not c["subresource"]
                and _key(c) in through_bindings
            )
        ]
    for namespace in sorted({c["namespace"] for c in calls} - {"", BOX}):
        objects += _role_pair(
            "Role",
            f"{PREFIX}-{short}",
            namespace,
            rules([c for c in calls if c["namespace"] == namespace]),
            subjects,
        )
    anywhere = [c for c in calls if c["namespace"] in ("", BOX)]
    wide_lists = [c for c in anywhere if c["verb"] == "list"]
    rest = [c for c in anywhere if c["verb"] != "list"]
    cluster_rules = rules(rest)
    if account == PROVISIONER:
        cluster_rules.append(
            {
                "apiGroups": ["rbac.authorization.k8s.io"],
                "resources": ["clusterroles"],
                "resourceNames": [WATCH, RESTART],
                "verbs": ["bind"],
            }
        )
    if cluster_rules:
        objects += _role_pair(
            "ClusterRole", f"{PREFIX}-{short}", None, cluster_rules, subjects
        )
    for resource in sorted({_resource(c) for c in wide_lists}):
        objects += _role_pair(
            "ClusterRole",
            f"{PREFIX}-{short}-list-{resource.replace('/', '-')}",
            None,
            rules([c for c in wide_lists if _resource(c) == resource]),
            subjects,
        )
    return objects


def manifests(
    contract: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the services' RBAC, the migration runners' RBAC)."""
    services: list[dict[str, Any]] = []
    controller = contract["calls"][CONTROLLER]
    per_box = [c for c in controller if c["namespace"] == BOX and not c["subresource"]]
    for role, wanted in ((WATCH, WATCH_CALLS), (RESTART, RESTART_CALLS)):
        granted = [c for c in per_box if _key(c) in wanted]
        missing = wanted - {_key(c) for c in granted}
        if missing:
            raise SystemExit(
                f"{role}: the contract no longer records {sorted(missing)}; update gen_rbac.py"
            )
        services.append(
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRole",
                "metadata": _meta(role),
                "rules": rules(granted),
            }
        )
    runners: list[dict[str, Any]] = []
    skip = set(contract["builtin"]) | set(contract["unrecorded"])
    for account in sorted(contract["calls"]):
        if account in skip:
            continue
        objects = account_objects(account, contract["calls"][account], contract)
        (runners if account in contract["groups"] else services).extend(objects)
    return services, runners


def _yaml(value: Any, indent: int = 0) -> str:
    """A small YAML writer for these objects (strings, lists, dicts): stdlib only, stable output."""
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(_yaml(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {_scalar(v)}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                body = _yaml(item, indent + 1).split("\n")
                lines.append(f"{pad}- {body[0].lstrip()}")
                lines.extend(body[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
        return "\n".join(lines)
    return pad + _scalar(value)


def _scalar(value: Any) -> str:
    if value == [] or value == {}:
        return json.dumps(value)
    return json.dumps(value) if isinstance(value, str) else str(value).lower()


def render(contract: dict[str, Any]) -> str:
    services, runners = manifests(contract)
    head = (
        "# GENERATED by tools/gen_rbac.py from deploy/hosted/contract/rbac.json. Do not edit by hand:\n"
        "#   python3 -I deploy/self-deploy/charts/switch-boxes/tools/gen_rbac.py\n"
        "# CI fails when this file is stale, and checks the rendered chart grants exactly the contract's calls.\n"
    )
    parts = [head, "{{- if .Values.rbac.create }}\n"]
    for obj in services:
        parts.append("---\n" + _yaml(obj) + "\n")
    parts.append("{{- if .Values.rbac.migrationRunners }}\n")
    for obj in runners:
        parts.append("---\n" + _yaml(obj) + "\n")
    parts.append("{{- end }}\n{{- end }}\n")
    return "".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="fail if templates/rbac.yaml is stale"
    )
    parser.add_argument("--contract", type=Path, default=CONTRACT)
    args = parser.parse_args()
    text = render(json.loads(args.contract.read_text()))
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(
                f"{OUT.relative_to(REPO)} is stale: run tools/gen_rbac.py",
                file=sys.stderr,
            )
            return 1
        print("rbac.yaml matches the contract")
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
