"""The system lane's RBAC, made from the cluster contract (`../contract/rbac.json`).

Each hosted service runs on its own account with exactly the calls the contract records for it, so a call its code
makes that the contract doesn't record is refused (403) on the lane's real API server, as it would be in a
deployment. A call in a fixed namespace is granted by a Role there. RBAC can't name a namespace by pattern, so a call in a box namespace is granted in every namespace (a
ClusterRole bound cluster-wide), narrowed by name wherever the contract names the object. In a deployment the
admission policies narrow that further; the lane runs without them, so it checks what the services themselves do.

The controller's calls on a box's pod and events come through the two RoleBindings the operator makes in every box
(`switch-box-watch`, `switch-operator-restart`), to ClusterRoles of the same names that an administrator makes; the
operator may bind those two and no other.

    python3 lane_rbac.py > rbac.json    # a List kubectl applies
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

CONTRACT = Path(__file__).resolve().parent.parent / "contract" / "rbac.json"
HOME = "switch-hosted"
BOX = "(box)"
# Each service's account and the namespace it runs in: the box operator, the reaper, the remover, the box scaler
# and its workers, and the per-box proxy logins (egress-lists).
SERVICES = {
    "switch-hosted-provisioner": HOME,
    "switch-hosted-reaper": HOME,
    "switch-hosted-remover": HOME,
    "switch-hosted-controller": HOME,
    "egress-lists": "egress-lists",
}
# Namespaces the services' calls name, made with the lane.
NAMESPACES = (HOME, "egress-lists", "egress-proxy")
WATCH, RESTART = "switch-box-watch", "switch-operator-restart"
# The controller's calls each per-box ClusterRole grants: (verb, group, resource, name).
WATCH_CALLS = {
    ("get", "", "pods", "box-0"),
    ("patch", "", "pods", "box-0"),
    ("create", "", "events", ""),
    ("list", "", "events", ""),
    ("get", "metrics.k8s.io", "pods", "box-0"),
}
RESTART_CALLS = {("get", "", "pods", "box-0"), ("delete", "", "pods", "box-0")}


def _account(name: str) -> str:
    return f"system:serviceaccount:{SERVICES[name]}:{name}"


def _fixed(name: str) -> bool:
    """A name the contract records as itself, not a placeholder for every name of a shape."""
    return bool(name) and not name.startswith("(")


def _rules(calls: list[dict[str, str]]) -> list[dict[str, Any]]:
    """RBAC rules granting exactly these calls: one rule per group and resource, with its names when every call
    names one (a `create` never can, a `list` never does)."""
    grouped: dict[tuple[str, str, bool], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for call in calls:
        resource = call["resource"] + (
            f"/{call['subresource']}" if call["subresource"] else ""
        )
        named = _fixed(call["name"]) and call["verb"] not in ("create", "list")
        grouped[(call["group"], resource, named)][call["verb"]].add(
            call["name"] if named else ""
        )
    rules: list[dict[str, Any]] = []
    for (group, resource, named), verbs in sorted(grouped.items()):
        if named:
            by_names: dict[tuple[str, ...], set[str]] = defaultdict(set)
            for verb, names in verbs.items():
                by_names[tuple(sorted(names))].add(verb)
            for name_list, verb_set in sorted(by_names.items()):
                rules.append(
                    {
                        "apiGroups": [group],
                        "resources": [resource],
                        "resourceNames": list(name_list),
                        "verbs": sorted(verb_set),
                    }
                )
        else:
            rules.append(
                {"apiGroups": [group], "resources": [resource], "verbs": sorted(verbs)}
            )
    return rules


# The add-only lists' later shards, `<list>-1` to `<list>-15`: the contract states each list's as one placeholder,
# and RBAC can't grant a pattern, so each is granted by its fifteen names.
LIST_SHARDS = {
    f"({base}-shard)": [f"{base}-{index}" for index in range(1, 16)]
    for base in ("box-map", "pool-map", "box-owners", "box-removals")
}


def _named_shards(calls: list[dict[str, str]]) -> list[dict[str, str]]:
    return [
        {**call, "name": name}
        for call in calls
        for name in LIST_SHARDS.get(call["name"], [call["name"]])
    ]


def _key(call: dict[str, str]) -> tuple[str, str, str, str]:
    return (call["verb"], call["group"], call["resource"], call["name"])


def manifests(contract: dict[str, Any]) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}
        for ns in NAMESPACES
    ]
    for name, home in SERVICES.items():
        objects.append(
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": {"name": name, "namespace": home},
            }
        )
    controller = contract["calls"][_account("switch-hosted-controller")]
    per_box = [c for c in controller if c["namespace"] == BOX and not c["subresource"]]
    for role, wanted in ((WATCH, WATCH_CALLS), (RESTART, RESTART_CALLS)):
        objects.append(
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRole",
                "metadata": {"name": role},
                "rules": _rules([c for c in per_box if _key(c) in wanted]),
            }
        )
    through_bindings = WATCH_CALLS | RESTART_CALLS
    for name in SERVICES:
        calls = _named_shards(contract["calls"][_account(name)])
        if name == "switch-hosted-controller":
            calls = [
                c
                for c in calls
                if not (
                    c["namespace"] == BOX
                    and not c["subresource"]
                    and _key(c) in through_bindings
                )
            ]
        anywhere = [c for c in calls if c["namespace"] in ("", BOX)]
        fixed = sorted({c["namespace"] for c in calls} - {"", BOX})
        subject = [
            {"kind": "ServiceAccount", "name": name, "namespace": SERVICES[name]}
        ]
        for namespace in fixed:
            objects.append(
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "Role",
                    "metadata": {"name": f"{name}-lane", "namespace": namespace},
                    "rules": _rules([c for c in calls if c["namespace"] == namespace]),
                }
            )
            objects.append(
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "RoleBinding",
                    "metadata": {"name": f"{name}-lane", "namespace": namespace},
                    "roleRef": {
                        "apiGroup": "rbac.authorization.k8s.io",
                        "kind": "Role",
                        "name": f"{name}-lane",
                    },
                    "subjects": subject,
                }
            )
        rules = _rules(anywhere)
        if name == "switch-hosted-provisioner":
            rules.append(
                {
                    "apiGroups": ["rbac.authorization.k8s.io"],
                    "resources": ["clusterroles"],
                    "resourceNames": [WATCH, RESTART],
                    "verbs": ["bind"],
                }
            )
        if rules:
            objects.append(
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "ClusterRole",
                    "metadata": {"name": f"{name}-lane"},
                    "rules": rules,
                }
            )
            objects.append(
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "ClusterRoleBinding",
                    "metadata": {"name": f"{name}-lane"},
                    "roleRef": {
                        "apiGroup": "rbac.authorization.k8s.io",
                        "kind": "ClusterRole",
                        "name": f"{name}-lane",
                    },
                    "subjects": subject,
                }
            )
    return objects


def main() -> int:
    contract = json.loads(CONTRACT.read_text())
    json.dump(
        {"apiVersion": "v1", "kind": "List", "items": manifests(contract)},
        sys.stdout,
        indent=1,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
