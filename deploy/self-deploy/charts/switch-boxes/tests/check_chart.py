#!/usr/bin/env python3
"""Checks the rendered switch-boxes chart against the cluster contract (`deploy/hosted/contract/`), offline.

1. RBAC equals the contract. Every call `rbac.json` records for each account is granted by the rendered RBAC, and the
   rendered RBAC grants nothing the contract doesn't record (verb, group, resource, the namespace when it's fixed, and
   the object's name wherever the contract names it). The node gate's hand-written RBAC is listed, not compared: the
   contract has it as unrecorded.
2. The admission samples. Every request in `admission/good/` is granted by the rendered RBAC and admitted by every
   ValidatingAdmissionPolicy the chart ships; every request in `admission/bad/` is refused, by RBAC where it says
   `refused_by: rbac`, or by a shipped policy it names, with that rule's message. A bad sample whose policies are all
   outside this chart is listed as not covered: those rules aren't enforced by this chart yet.
   The policies run on cel-python, outside an API server: the requests are rebuilt the way the API server would see
   them (a merge patch applied to the object in the sample's setup), without its defaulting.
3. The services' own configuration checks, when the controller package is importable: the operator's config.json
   and the node gate's config, as rendered, are read by the code that will read them in the cluster.

    helm template t deploy/self-deploy/charts/switch-boxes -f .../tests/values-contract.yaml > /tmp/boxes.yaml
    python3 tests/check_chart.py /tmp/boxes.yaml          # needs cel-python and PyYAML
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
CONTRACT = REPO / "deploy" / "hosted" / "contract"
BOX_RE = re.compile(r"^agents-(user|box)-k1-[0-9a-f]{16}$")
BOX = "(box)"
PER_BOX_ROLES = ("switch-box-watch", "switch-operator-restart")
CONTROLLER = "system:serviceaccount:switch-hosted:switch-hosted-controller"
VERBS = {
    "POST": "create",
    "PUT": "update",
    "PATCH": "patch",
    "DELETE": "delete",
    "GET": "get",
}
OPERATIONS = {"POST": "CREATE", "PUT": "UPDATE", "PATCH": "UPDATE", "DELETE": "DELETE"}
HAND_WRITTEN = {
    "switch-node-gate",
    "switch-node-gate-check",
    "switch-boxes-selfcheck",
    "switch-boxes-cluster-watch",
}  # unrecorded in the contract


# ── the rendered chart ───────────────────────────────────────────────────────────────────────────────────────────


def load(path: Path) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


class Rbac:
    """The rendered RBAC, as (subject, namespace or '*') -> rules, with the two per-box roles bound to the controller in
    every box namespace (the operator makes those bindings with each box)."""

    def __init__(self, docs: list[dict[str, Any]]):
        roles = {}
        for d in docs:
            if d["kind"] in ("Role", "ClusterRole"):
                roles[
                    (d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"])
                ] = d.get("rules") or []
        self.grants: list[
            tuple[str, str, str, dict[str, Any]]
        ] = []  # (subject, scope, role name, rule)
        for d in docs:
            if d["kind"] not in ("RoleBinding", "ClusterRoleBinding"):
                continue
            ref = d["roleRef"]
            ns = d["metadata"].get("namespace") if d["kind"] == "RoleBinding" else None
            key = (ref["kind"], ns if ref["kind"] == "Role" else None, ref["name"])
            scope = ns if d["kind"] == "RoleBinding" else "*"
            for s in d["subjects"]:
                subject = (
                    f"system:serviceaccount:{s['namespace']}:{s['name']}"
                    if s["kind"] == "ServiceAccount"
                    else f"group:{s['name']}"
                )
                for rule in roles[key]:
                    self.grants.append((subject, scope, ref["name"], rule))
        for name in PER_BOX_ROLES:
            for rule in roles.get(("ClusterRole", None, name), []):
                self.grants.append((CONTROLLER, BOX, name, rule))

    def allows(
        self,
        user: str,
        groups: list[str],
        verb: str,
        group: str,
        resource: str,
        ns: str,
        name: str,
    ) -> bool:
        if "system:masters" in groups:
            return True
        subjects = {user} | {f"group:{g}" for g in groups}
        for subject, scope, _, rule in self.grants:
            if subject not in subjects:
                continue
            if scope == BOX and not BOX_RE.match(ns or ""):
                continue
            if scope not in ("*", BOX) and scope != ns:
                continue
            if group not in rule.get("apiGroups", []) or resource not in rule.get(
                "resources", []
            ):
                continue
            if verb not in rule.get("verbs", []):
                continue
            names = rule.get("resourceNames")
            if names and name not in names:
                continue
            return True
        return False


# ── 1. RBAC equals the contract ──────────────────────────────────────────────────────────────────────────────────


def _fixed(name: str) -> bool:
    return bool(name) and not name.startswith("(")


def contract_grants(contract: dict[str, Any], runners: bool) -> set[tuple[str, ...]]:
    out = set()
    skip = set(contract["builtin"]) | set(contract["unrecorded"])
    for account, calls in contract["calls"].items():
        if account in skip:
            continue
        if account in contract["groups"]:
            if not runners:
                continue
            subjects = [f"group:{g}" for g in contract["groups"][account]]
        else:
            subjects = [account]
        for c in calls:
            resource = c["resource"] + (
                f"/{c['subresource']}" if c["subresource"] else ""
            )
            scope = "*" if c["namespace"] in ("", BOX) else c["namespace"]
            named = (
                _fixed(c["name"])
                and c["verb"] != "list"
                and (c["verb"] != "create" or bool(c["subresource"]))
            )
            for s in subjects:
                out.add(
                    (
                        s,
                        c["verb"],
                        c["group"],
                        resource,
                        scope,
                        c["name"] if named else "*",
                    )
                )
    return out


def rendered_grants(rbac: Rbac) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    """(the grants made from the contract, the hand-written ones)."""
    out, hand = set(), set()
    for subject, scope, role, rule in rbac.grants:
        target = hand if role in HAND_WRITTEN else out
        scope = "*" if scope == BOX else scope
        for group in rule.get("apiGroups", []):
            for resource in rule.get("resources", []):
                for verb in rule.get("verbs", []):
                    for name in rule.get("resourceNames") or ["*"]:
                        target.add((subject, verb, group, resource, scope, name))
    return out, hand


# The one grant the contract can't record: the operator binding the two per-box roles it hands each box.
EXTRA = {
    (
        "system:serviceaccount:switch-hosted:switch-hosted-provisioner",
        "bind",
        "rbac.authorization.k8s.io",
        "clusterroles",
        "*",
        n,
    )
    for n in PER_BOX_ROLES
}


def check_rbac(
    rbac: Rbac, contract: dict[str, Any], runners: bool, report: list[str]
) -> bool:
    want = contract_grants(contract, runners)
    have, hand = rendered_grants(rbac)
    missing = sorted(want - have)
    extra = sorted(have - want - EXTRA)
    for g in missing:
        report.append(f"RBAC missing (the contract records it): {g}")
    for g in extra:
        report.append(f"RBAC broader than the contract: {g}")
    for d in sorted(hand):
        report.append(f"  hand-written (unrecorded in the contract): {d}")
    wide = sorted({g for g in have if g[1] == "list" and g[4] == "*"})
    report.append(
        f"RBAC: {len(want)} contract grants, {len(missing)} missing, {len(extra)} broader; "
        f"{len(wide)} cluster-wide lists, each in its own ClusterRole"
    )
    return not missing and not extra


# ── 2. the admission samples ─────────────────────────────────────────────────────────────────────────────────────


def parse_path(path: str) -> dict[str, str]:
    """group, resource, namespace, name, subresource of an API path."""
    parts = path.split("?")[0].strip("/").split("/")
    if parts[0] == "api":
        group, rest = "", parts[2:]
    else:
        group, rest = parts[1], parts[3:]
    ns = ""
    if rest and rest[0] == "namespaces" and len(rest) > 2:
        ns, rest = rest[1], rest[2:]
    resource = rest[0]
    name = rest[1] if len(rest) > 1 else ""
    sub = rest[2] if len(rest) > 2 else ""
    if resource == "namespaces" and not ns:
        name = rest[1] if len(rest) > 1 else ""
    return {
        "group": group,
        "resource": resource,
        "namespace": ns,
        "name": name,
        "subresource": sub,
    }


def merge_patch(target: Any, patch: Any) -> Any:
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = copy.deepcopy(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge_patch(out.get(k), v)
    return out


def rebuild(sample: dict[str, Any]) -> dict[str, Any]:
    """The request as admission sees it: operation, object, oldObject, namespace, name."""
    store = {s["path"]: s["object"] for s in sample["setup"]}
    req = sample["request"]
    p = parse_path(req["path"])
    method = req["method"]
    base_path = req["path"].split("?")[0]
    old = obj = None
    if p["subresource"] == "scale":
        sts = store.get(base_path.rsplit("/", 1)[0])
        old = {
            "apiVersion": "autoscaling/v1",
            "kind": "Scale",
            "metadata": dict(sts["metadata"]),
            "spec": {"replicas": sts["spec"].get("replicas", 0)},
        }
    elif p["subresource"]:
        old = None
    elif method != "POST":
        old = store.get(base_path)
    if method == "POST":
        obj = copy.deepcopy(req["body"])
        if p["namespace"]:
            obj.setdefault("metadata", {}).setdefault("namespace", p["namespace"])
        name = (
            p["name"] if p["subresource"] else obj.get("metadata", {}).get("name", "")
        )
    else:
        name = p["name"]
        if method == "PUT":
            obj = copy.deepcopy(req["body"])
        elif method == "PATCH":
            obj = merge_patch(old, req["body"])
    namespaces = {
        o["metadata"]["name"]: o for o in store.values() if o.get("kind") == "Namespace"
    }
    return {
        "operation": OPERATIONS.get(method, method),
        "object": obj,
        "oldObject": old,
        "namespace": p["namespace"],
        "name": name,
        "group": p["group"],
        "resource": p["resource"],
        "subresource": p["subresource"],
        "namespaceObject": namespaces.get(p["namespace"]),
    }


class Policy:
    def __init__(self, doc: dict[str, Any]):
        import celpy

        self.name = doc["metadata"]["name"]
        spec = doc["spec"]
        self.rules = spec["matchConstraints"]["resourceRules"]
        env = celpy.Environment()
        self._compile = lambda e: env.program(env.compile(e))
        self.conditions = [
            (c["name"], self._compile(c["expression"]))
            for c in spec.get("matchConditions", [])
        ]
        self.validations = [
            (v["message"], self._compile(v["expression"]), v["expression"])
            for v in spec["validations"]
        ]

    def matches(self, r: dict[str, Any]) -> bool:
        resource = r["resource"] + (f"/{r['subresource']}" if r["subresource"] else "")
        for rule in self.rules:
            if (
                r["group"] in rule["apiGroups"]
                and resource in rule["resources"]
                and r["operation"] in rule["operations"]
            ):
                names = rule.get("resourceNames")
                if names and r["name"] not in names:
                    continue
                return True
        return False

    def evaluate(self, r: dict[str, Any], user: str, groups: list[str]) -> list[str]:
        """The messages of the rules this request breaks (an error counts as breaking it: failurePolicy Fail)."""
        import celpy

        activation = {
            "object": celpy.json_to_cel(r["object"]),
            "oldObject": celpy.json_to_cel(r["oldObject"]),
            "namespaceObject": celpy.json_to_cel(r["namespaceObject"]),
            "request": celpy.json_to_cel(
                {
                    "operation": r["operation"],
                    "namespace": r["namespace"],
                    "name": r["name"],
                    "userInfo": {"username": user, "groups": groups},
                    "resource": {"group": r["group"], "resource": r["resource"]},
                    "subResource": r["subresource"],
                }
            ),
        }
        for _, program in self.conditions:
            result = program.evaluate(activation)
            if not isinstance(result, celpy.celtypes.BoolType) or not result:
                return []
        broken = []
        for message, program, _ in self.validations:
            try:
                result = program.evaluate(activation)
            except Exception as exc:  # noqa: BLE001 - a CEL error is a refusal, reported as such
                broken.append(f"{message} [error: {type(exc).__name__}]")
                continue
            if not isinstance(result, celpy.celtypes.BoolType):
                broken.append(f"{message} [error: {result!r}]"[:300])
            elif not result:
                broken.append(message)
        return broken


def check_samples(
    rbac: Rbac,
    policies: list[Policy],
    people: set[str],
    runners: bool,
    report: list[str],
) -> bool:
    """`people`: the contract's accounts that are people (the migration runners), checked only when the chart grants
    them (`--migration-runners`)."""
    ok = True
    shipped = {p.name for p in policies}
    uncovered: dict[str, int] = defaultdict(int)
    counts = defaultdict(int)
    for path in sorted((CONTRACT / "admission").glob("*/*.json")):
        sample = json.loads(path.read_text())
        rel = path.relative_to(CONTRACT / "admission")
        r = rebuild(sample)
        user, groups = sample["as"], sample.get("groups") or []
        if user in people and not runners:
            counts["skipped"] += 1
            continue
        if user in ("system:serviceaccount:kube-system:job-controller",):
            groups = [
                "system:masters"
            ]  # Kubernetes' own controller, on its built-in role
        resource = r["resource"] + (f"/{r['subresource']}" if r["subresource"] else "")
        granted = rbac.allows(
            user,
            groups,
            VERBS[sample["request"]["method"]],
            r["group"],
            resource,
            r["namespace"],
            r["name"],
        )
        refusals = {
            p.name: p.evaluate(r, user, groups) for p in policies if p.matches(r)
        }
        refusals = {k: v for k, v in refusals.items() if v}
        if sample["expect"] == "allow":
            counts["good"] += 1
            if not granted:
                ok = False
                report.append(
                    f"FAIL {rel}: RBAC refuses a good request ({user} {resource} {r['namespace']}/{r['name']})"
                )
            if refusals:
                ok = False
                report.append(f"FAIL {rel}: refused by {refusals}")
            continue
        counts["bad"] += 1
        if sample.get("refused_by") == "rbac":
            if granted:
                ok = False
                report.append(f"FAIL {rel}: RBAC grants a request it must refuse")
            else:
                counts["bad-rbac"] += 1
            continue
        named = set(sample["policies"]) & shipped
        # A partial policy of this chart's (a different name) refusing it with the contract rule's own message.
        partial = {
            m
            for name, ms in refusals.items()
            if name not in sample["policies"]
            for m in ms
            if m.startswith(sample["message"])
        }
        if not named and partial:
            counts["bad-partial"] += 1
            continue
        if not named:
            for p in sample["policies"]:
                uncovered[p] += 1
            continue
        messages = {
            m.split(" [error")[0] for name in named for m in refusals.get(name, [])
        }
        if not messages:
            ok = False
            report.append(
                f"FAIL {rel}: admitted, but {sorted(named)} must refuse it ({sample['message']})"
            )
        elif (
            not any(m.startswith(sample["message"]) for m in messages)
            and set(sample["policies"]) <= shipped
        ):
            ok = False
            report.append(
                f"FAIL {rel}: refused for {sorted(messages)}, expected {sample['message']!r}"
            )
        else:
            counts["bad-policy"] += 1
    report.append(
        f"samples: {counts['good']} good admitted; {counts['bad-rbac']} bad refused by RBAC, "
        f"{counts['bad-policy']} by a shipped policy, {counts['bad-partial']} by a partial one; {sum(uncovered.values())} bad not covered by this chart; "
        f"{counts['skipped']} migration-runner samples skipped (rendered without them)"
    )
    for name, n in sorted(uncovered.items()):
        report.append(f"  not covered: {name} ({n} samples)")
    return ok


# ── 3. the services' own configuration checks ────────────────────────────────────────────────────────────────────


def check_configs(docs: list[dict[str, Any]], report: list[str]) -> bool:
    try:
        from switch_hosted_controller.box_operator import config_from
        from switch_hosted_controller.node_gate_jobs import gate_config_from
    except ImportError:
        report.append("configs: skipped (the controller package isn't importable)")
        return True
    ca = json.loads((CONTRACT / "fills.json").read_text())["__BOX_CA_CERT__"]
    ok = True
    for d in docs:
        if d["kind"] != "ConfigMap":
            continue
        name = d["metadata"]["name"]
        try:
            if name == "switch-box-operator":
                config_from(
                    json.loads(d["data"]["config.json"]),
                    ca,
                    d["data"]["managed-settings.json"],
                )
                report.append("configs: the operator reads its rendered config.json")
            elif name == "switch-node-gate":
                gate_config_from(json.loads(d["data"]["config.json"]))
                report.append("configs: the node gate reads its rendered config")
        except Exception as exc:  # noqa: BLE001
            ok = False
            report.append(f"FAIL configs: {name}: {exc}")
    return ok


def check_rollout(docs: list[dict[str, Any]], report: list[str]) -> bool:
    """The operator's (and the node gate's) pod template carries its config's checksum, so a config change rolls it:
    each Deployment that mounts a ConfigMap of its own has `checksum/config`."""
    ok = True
    for d in docs:
        if d["kind"] != "Deployment" or d["metadata"]["name"] not in (
            "switch-box-operator",
            "switch-node-gate",
        ):
            continue
        if "checksum/config" not in d["spec"]["template"]["metadata"].get(
            "annotations", {}
        ):
            ok = False
            report.append(
                f"FAIL rollout: {d['metadata']['name']} has no checksum/config, so a config change won't roll it"
            )
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("rendered", type=Path, help="the output of helm template")
    parser.add_argument(
        "--migration-runners",
        action="store_true",
        help="the chart was rendered with them on",
    )
    args = parser.parse_args()
    docs = load(args.rendered)
    contract = json.loads((CONTRACT / "rbac.json").read_text())
    rbac = Rbac(docs)
    policies = [Policy(d) for d in docs if d["kind"] == "ValidatingAdmissionPolicy"]
    report: list[str] = []
    results = [
        check_rbac(rbac, contract, args.migration_runners, report),
        check_samples(
            rbac, policies, set(contract["groups"]), args.migration_runners, report
        ),
        check_configs(docs, report),
        check_rollout(docs, report),
    ]
    print("\n".join(report))
    if not all(results):
        print("switch-boxes: FAILED", file=sys.stderr)
        return 1
    print(f"switch-boxes: OK ({len(policies)} policies)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
