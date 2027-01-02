"""The system lane's RBAC (`deploy/hosted/system-lane/lane_rbac.py`) grants each hosted service every call the
contract records for it, and nothing it doesn't, but the operator's right to bind the two per-box roles."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

LANE = Path(__file__).resolve().parents[2] / "system-lane" / "lane_rbac.py"
_spec = importlib.util.spec_from_file_location("lane_rbac", LANE)
assert _spec is not None and _spec.loader is not None
lane_rbac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lane_rbac)

CONTRACT = json.loads(lane_rbac.CONTRACT.read_text())
OBJECTS = lane_rbac.manifests(CONTRACT)
BOX_NS = "agents-box-k1-0000000000000021"


def _granted(account: str) -> list[tuple[str | None, dict[str, Any]]]:
    """(namespace the rule applies in, or None for every namespace; the rule), for each rule bound to the
    account, the per-box roles included as the operator's bindings in a box give them."""
    name = account.rsplit(":", 1)[1]
    roles = {
        (o["kind"], o["metadata"]["name"], o["metadata"].get("namespace")): o["rules"]
        for o in OBJECTS
        if o["kind"] in ("Role", "ClusterRole")
    }
    found: list[tuple[str | None, dict[str, Any]]] = []
    for o in OBJECTS:
        if o["kind"] not in ("RoleBinding", "ClusterRoleBinding"):
            continue
        if not any(s["name"] == name for s in o["subjects"]):
            continue
        ref = o["roleRef"]
        namespace = o["metadata"].get("namespace")
        rules = roles[(ref["kind"], ref["name"], namespace if ref["kind"] == "Role" else None)]
        found.extend((namespace, rule) for rule in rules)
    if name == "switch-hosted-controller":
        for role in (lane_rbac.WATCH, lane_rbac.RESTART):
            found.extend((BOX_NS, rule) for rule in roles[("ClusterRole", role, None)])
    return found


def _allows(granted: list[tuple[str | None, dict[str, Any]]], call: dict[str, str]) -> bool:
    namespace = BOX_NS if call["namespace"] == "(box)" else call["namespace"]
    resource = call["resource"] + (f"/{call['subresource']}" if call["subresource"] else "")
    name = BOX_NS if call["name"] == "(box)" else call["name"]
    for where, rule in granted:
        if where is not None and where != namespace:
            continue
        if call["group"] not in rule["apiGroups"] or resource not in rule["resources"]:
            continue
        if call["verb"] not in rule["verbs"]:
            continue
        names = rule.get("resourceNames")
        if names and name not in names:
            continue
        return True
    return False


def test_every_call_the_contract_records_is_granted() -> None:
    for name in lane_rbac.SERVICES:
        account = lane_rbac._account(name)
        granted = _granted(account)
        # A list shard's placeholder stands for each of its fifteen names, and each must be granted.
        calls = lane_rbac._named_shards(CONTRACT["calls"][account])
        missing = [c for c in calls if not _allows(granted, c)]
        assert missing == [], (name, missing)


def test_nothing_is_granted_that_no_recorded_call_needs() -> None:
    for name in lane_rbac.SERVICES:
        account = lane_rbac._account(name)
        calls = lane_rbac._named_shards(CONTRACT["calls"][account])
        for where, rule in _granted(account):
            for group in rule["apiGroups"]:
                for resource in rule["resources"]:
                    for verb in rule["verbs"]:
                        if (name, resource, verb) == (
                            "switch-hosted-provisioner",
                            "clusterroles",
                            "bind",
                        ):
                            assert rule["resourceNames"] == [
                                lane_rbac.WATCH,
                                lane_rbac.RESTART,
                            ]
                            continue
                        base, _, sub = resource.partition("/")
                        assert any(
                            c["group"] == group
                            and c["resource"] == base
                            and c["subresource"] == sub
                            and c["verb"] == verb
                            for c in calls
                        ), (name, where, group, resource, verb)
                        for granted_name in rule.get("resourceNames") or []:
                            assert any(
                                c["name"] == granted_name and c["verb"] == verb for c in calls
                            ), (name, resource, verb, granted_name)
