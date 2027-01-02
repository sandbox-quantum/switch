"""The cluster contract: what this package's services really send to the Kubernetes API, written out as files that a
deployment repository checks against its own admission policies and RBAC, for the switch commit it pins.

    python -m switch_hosted_controller.contract --out <dir>       write the files (replacing the folder's contents)
    python -m switch_hosted_controller.contract --check <dir>     exit 1 if the folder differs from a fresh run

Nothing here is hand-written: each request is made by the services' own Kubernetes clients (`OperatorKubeApi`,
`ReaperKubeApi`, `RemoverKubeApi`, the scaler's `KubeApi`), driven by their own code (`BoxOperator`, `reap_once`,
`remove_once`), with only the HTTP transport replaced by an in-memory API server that records every call. So a
change to what a service sends changes the files, and the drift check in this package's tests fails until they are
written again.

Every value is a placeholder (`fills.json`): example registry, digests of one repeated hex digit, documentation
addresses (RFC 5737), a made-up zone and made-up keyed ids. No real zone, subnet, registry, digest, CA, account id,
hostname, keyed id, egress list or namespace is ever written; `placeholder_problems` refuses the files if one slips
in. The files are public.

What the files hold (`index.json` lists them all, each with its sha256):
- `admission/good/*.json`: one request a service makes, which the deployed policies must admit, replayed exactly as a
  server-side dry run: `as` (the service account to impersonate), `setup` (the objects that exist first, to be made
  as an administrator in order, without `resourceVersion`), `request` (`method`, `path`, `body`) and `expect`.
- `rbac.json`: per service account, every API call its code made (verb, group, resource, subresource, namespace,
  name). The deployed RBAC must grant these.
- `log-lines.json`: the alert lines monitors page on, by service, with the fixed words each monitor keys on.
- `tiers.json`: the box sizes the operator's configuration must offer, as `OperatorConfig.sizes` takes them.
- `fills.json`: one placeholder value for each `__TOKEN__` the deployed manifests use, matching the samples.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import io
import ipaddress
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from . import (
    box_image_update,
    box_operator,
    box_scaler,
    cluster_watch,
    drain_actions,
    egress_lists,
    list_shards,
    migration_runner,
    reaper,
    remover,
    restart_actions,
)
from .box_names import REMOVALS_SECRET, box_namespace, user_namespace
from .box_operator_main import OperatorKubeApi
from .reaper import BOX_MAP_SECRET, BOX_OWNERS_SECRET, POOL_MAP_SECRET
from .reaper_main import ReaperKubeApi
from .remover_main import RemoverKubeApi
from .workers_main import InClusterKubeApi

FORMAT = 1
HOME = "switch-hosted"

# ---------------------------------------------------------------- placeholders (public: made up, every one)


def _digest(digit: str) -> str:
    return "sha256:" + digit * 64


IMAGE = {
    "box": "registry.example/hosted-agents-box@" + _digest("a"),
    "box_previous_1": "registry.example/hosted-agents-box@" + _digest("b"),
    "box_previous_2": "registry.example/hosted-agents-box@" + _digest("c"),
    "box_previous_3": "registry.example/hosted-agents-box@" + _digest("d"),
    "controller": "registry.example/switch-hosted-controller@" + _digest("e"),
    "egress_lists": "registry.example/switch-hosted-controller@" + _digest("e"),
    "pause": "registry.example/pause@" + _digest("f"),
}
#: The digest a box update moves boxes to: listed in the update fence's allowed digests, as the pin bump fills them.
IMAGE_NEXT = "registry.example/hosted-agents-box@" + _digest("9")
#: Core's host name and the range its private endpoint's addresses sit in: a documentation name and range.
SERVER_HOST = "switch-core.example.net"
SERVER_CIDRS = ("192.0.2.0/28",)
API_SERVER_IPS = ("192.0.2.11", "192.0.2.12")
AGENTS_SUBNET = "198.51.100.0/24"
CLUSTER_VPC_CIDR = "198.51.100.0/22"
CLUSTER_SERVICE_CIDR = "203.0.113.0/24"
KUBERNETES_SERVICE_IP = "203.0.113.1"
PROXY_SERVICE_IP = "203.0.113.10"
ZONE = "xx-example-1a"
# squid's Service address, inside the service range: boxes have no DNS, so they reach squid by address.
SQUID_IP = "203.0.113.53"
PROXY_HOST = SQUID_IP
PROXY_PORT = 3128
STORAGE_CLASS = "gp3"
MANAGED_SETTINGS = '{"permissions": {}}'


# Made-up keyed ids and machine ids, one per box: hex digits counting up, never derived from anyone.
def _keyed(n: int) -> str:
    return "k1-" + f"{n:x}" * 16 if n < 16 else "k1-" + f"{n:016x}"


def _machine(n: int) -> str:
    return f"0000000{n:x}-0000-4000-8000-0000000000{n:02x}"


# The box sizes the operator offers new boxes (`switch-v0-p4-box-pod` admits exactly these), and the earlier size an
# existing box may still be held at. A deployment's operator configuration must offer the first three as written.
TIERS: dict[str, dict[str, str]] = {
    "base": {
        "disk": "40Gi",
        "cpu_request": "400m",
        "cpu_limit": "4",
        "memory_request": "11008Mi",
        "memory_limit": "11008Mi",
    },
    "plus": {
        "disk": "80Gi",
        "cpu_request": "900m",
        "cpu_limit": "8",
        "memory_request": "23808Mi",
        "memory_limit": "23808Mi",
    },
    "max": {
        "disk": "160Gi",
        "cpu_request": "1900m",
        "cpu_limit": "16",
        "memory_request": "48384Mi",
        "memory_limit": "48384Mi",
    },
}


def operator_config() -> box_operator.OperatorConfig:
    return box_operator.config_from(
        {
            "server_host": SERVER_HOST,
            "server_cidrs": list(SERVER_CIDRS),
            "server_url": "https://" + SERVER_HOST,
            "image": IMAGE["box"],
            "storage_class": STORAGE_CLASS,
            "proxy_host": PROXY_HOST,
            "proxy_port": PROXY_PORT,
            "zones": [ZONE],
            "sizes": TIERS,
            "ceiling": 20,
            "default_size": "base",
            "split": True,
            "allowed_images": [IMAGE["box_previous_1"], IMAGE["box_previous_2"]],
        },
        _ca_pem(),
        MANAGED_SETTINGS,
    )


def _ca_pem() -> str:
    return (Path(__file__).parent / "contract_ca.pem").read_text()


def fills() -> dict[str, Any]:
    """A placeholder value for each `__TOKEN__` in the deployed manifests, matching the samples."""
    return {
        "__AGENTS_SUBNET__": AGENTS_SUBNET,
        "__API_SERVER_IP_1__": API_SERVER_IPS[0],
        "__API_SERVER_IP_2__": API_SERVER_IPS[1],
        "__BOX_CA_CERT__": _ca_pem(),
        "__BOX_IMAGE__": IMAGE["box"],
        "__CLUSTER_SERVICE_CIDR__": CLUSTER_SERVICE_CIDR,
        "__CLUSTER_VPC_CIDR__": CLUSTER_VPC_CIDR,
        "__CONTROLLER_IMAGE__": IMAGE["controller"],
        "__EGRESS_LISTS_IMAGE__": IMAGE["egress_lists"],
        "__MIGRATION_COPIER_IMAGE__": IMAGE["controller"],
        "__PAUSE_IMAGE__": IMAGE["pause"],
        "__PREVIOUS_BOX_IMAGE_1__": IMAGE["box_previous_1"],
        "__PREVIOUS_BOX_IMAGE_2__": IMAGE["box_previous_2"],
        "__PREVIOUS_BOX_IMAGE_3__": IMAGE["box_previous_3"],
        "__SERVER_HOST__": SERVER_HOST,
        "__SERVER_CIDR__": SERVER_CIDRS[0],
        "__SQUID_IP__": SQUID_IP,
        "__ZONE__": ZONE,
        "kubernetes_service_ip": KUBERNETES_SERVICE_IP,
    }


# ---------------------------------------------------------------- the in-memory API server


ACCOUNT = {
    "provisioner": f"system:serviceaccount:{HOME}:switch-hosted-provisioner",
    "reaper": f"system:serviceaccount:{HOME}:switch-hosted-reaper",
    "remover": f"system:serviceaccount:{HOME}:switch-hosted-remover",
    "controller": f"system:serviceaccount:{HOME}:switch-hosted-controller",
    "drain": f"system:serviceaccount:{HOME}:switch-drain",
    "egress_lists": "system:serviceaccount:egress-lists:egress-lists",
}

_VERB = {"POST": "create", "PUT": "update", "PATCH": "patch", "DELETE": "delete"}
_OPERATION = {"POST": "CREATE", "PUT": "UPDATE", "PATCH": "UPDATE", "DELETE": "DELETE"}
_RESOURCE_KIND = {
    "namespaces": ("", "v1", "Namespace"),
    "secrets": ("", "v1", "Secret"),
    "configmaps": ("", "v1", "ConfigMap"),
    "services": ("", "v1", "Service"),
    "serviceaccounts": ("", "v1", "ServiceAccount"),
    "resourcequotas": ("", "v1", "ResourceQuota"),
    "persistentvolumeclaims": ("", "v1", "PersistentVolumeClaim"),
    "persistentvolumes": ("", "v1", "PersistentVolume"),
    "pods": ("", "v1", "Pod"),
    "nodes": ("", "v1", "Node"),
    "events": ("", "v1", "Event"),
    "networkpolicies": ("networking.k8s.io", "v1", "NetworkPolicy"),
    "statefulsets": ("apps", "v1", "StatefulSet"),
    "rolebindings": ("rbac.authorization.k8s.io", "v1", "RoleBinding"),
    "deployments": ("apps", "v1", "Deployment"),
    "jobs": ("batch", "v1", "Job"),
    "storageclasses": ("storage.k8s.io", "v1", "StorageClass"),
    "volumesnapshots": ("snapshot.storage.k8s.io", "v1", "VolumeSnapshot"),
    "volumesnapshotcontents": ("snapshot.storage.k8s.io", "v1", "VolumeSnapshotContent"),
}


@dataclass(frozen=True)
class Target:
    group: str
    resource: str
    subresource: str
    namespace: str
    name: str
    version: str = "v1"

    @property
    def item(self) -> str:
        """The object's own path (a subresource's object is its parent)."""
        prefix = "/api/v1" if self.group == "" else f"/apis/{self.group}/{self.version}"
        if self.resource == "namespaces":
            return f"{prefix}/namespaces/{self.name}"
        ns = f"/namespaces/{self.namespace}" if self.namespace else ""
        return f"{prefix}{ns}/{self.resource}/{self.name}"


def parse_path(path: str) -> Target:
    parts = urlsplit(path).path.strip("/").split("/")
    if parts[0] == "api":
        group, version, rest = "", parts[1], parts[2:]
    elif parts[0] == "apis":
        group, version, rest = parts[1], parts[2], parts[3:]
    else:
        raise ValueError(f"not an API path: {path}")
    namespace = ""
    if rest[:1] == ["namespaces"] and len(rest) >= 3:
        namespace, rest = rest[1], rest[2:]
    elif rest[:1] == ["namespaces"]:
        return Target(group, "namespaces", "", "", rest[1] if len(rest) > 1 else "", version)
    resource = rest[0]
    name = rest[1] if len(rest) > 1 else ""
    subresource = rest[2] if len(rest) > 2 else ""
    return Target(group, resource, subresource, namespace, name, version)


def _merge(base: Any, patch: Any) -> Any:
    if not isinstance(patch, dict) or not isinstance(base, dict):
        return copy.deepcopy(patch)
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = _merge(out.get(key), value)
    return out


def _strip(obj: dict) -> dict:
    """An object as a sample states it: no server-set fields."""
    out = copy.deepcopy(obj)
    meta = out.get("metadata", {})
    for key in ("resourceVersion", "uid", "creationTimestamp", "generation"):
        meta.pop(key, None)
    out.pop("status", None)
    return out


@dataclass
class Sample:
    service: str
    request: dict
    setup: list[dict]
    note: str
    groups: tuple[str, ...] = ()


@dataclass
class Cluster:
    """Objects by path, a resource version counter, and what each account asked for."""

    objects: dict[str, dict] = field(default_factory=dict)
    version: int = 0
    calls: dict[str, set[tuple[str, str, str, str, str, str]]] = field(default_factory=dict)
    samples: list[Sample] = field(default_factory=list)
    account: str = ""
    note: str = ""
    groups: tuple[str, ...] = ()

    def put(self, path: str, obj: dict) -> None:
        """Made by an administrator, before the services run."""
        self.version += 1
        stored = copy.deepcopy(obj)
        stored.setdefault("metadata", {})["resourceVersion"] = str(self.version)
        self.objects[path] = stored

    def _setup_for(self, target: Target) -> list[dict]:
        """The objects a dry run of this request needs to exist first: the home namespace and its lists (the
        policies' parameters), the target namespace, and everything in it."""
        wanted = []
        for path, obj in self.objects.items():
            t = parse_path(path)
            in_home = t.namespace == HOME or (t.resource == "namespaces" and t.name == HOME)
            in_target = target.namespace and (
                t.namespace == target.namespace
                or (t.resource == "namespaces" and t.name == target.namespace)
            )
            own_ns = (
                target.resource == "namespaces"
                and t.resource == "namespaces"
                and t.name == target.name
            )
            itself = bool(target.name) and path == target.item  # a cluster-scoped object: a node
            if in_home or in_target or own_ns or itself:
                wanted.append({"path": path, "object": _strip(obj)})
        # Namespaces first, so each object's namespace exists before it.
        wanted.sort(key=lambda s: 0 if parse_path(s["path"]).resource == "namespaces" else 1)
        return wanted

    def call(
        self, method: str, path: str, body: Any = None, content_type: str | None = None
    ) -> Any:
        if not self.account:
            # Every call is some service's: one made outside `acting` would be granted to nobody.
            raise RuntimeError(f"a call outside any service's account: {method} {path}")
        target = parse_path(path)
        dry = "dryRun=All" in path
        verb = _VERB.get(method) or ("get" if target.name else "list")
        self.calls.setdefault(self.account, set()).add(
            (verb, target.group, target.resource, target.subresource, target.namespace, target.name)
        )
        item = target.item if target.name else ""
        if method == "GET":
            if target.name:
                found = self.objects.get(item)
                if found is None:
                    raise HTTPError(path, 404, "not found", {}, None)  # type: ignore[arg-type]
                if target.subresource == "scale":
                    replicas = found.get("spec", {}).get("replicas", 0)
                    return {"spec": {"replicas": replicas}, "status": {"replicas": replicas}}
                return copy.deepcopy(found)
            if target.resource == "statefulsets" and not target.namespace:
                return self._list_everywhere(path, target)
            prefix = urlsplit(path).path.rstrip("/") + "/"
            return {
                "items": [copy.deepcopy(o) for p, o in self.objects.items() if p.startswith(prefix)]
            }
        if method == "POST" and target.subresource:
            self._record(method, path, body, target)  # an eviction: acted on, never stored
            return {}
        if method == "POST":
            name = (body or {}).get("metadata", {}).get("name", "")
            if target.resource == "namespaces":
                item = f"/api/v1/namespaces/{name}"
            elif target.resource == "events" and not name:
                name = body["metadata"]["generateName"] + "contract"
                item = Target(
                    target.group, target.resource, "", target.namespace, name, target.version
                ).item
            else:
                item = Target(
                    target.group, target.resource, "", target.namespace, name, target.version
                ).item
            if item in self.objects and not dry:
                raise HTTPError(path, 409, "exists", {}, None)  # type: ignore[arg-type]
            self._record(method, path, body, target)
            if not dry:
                self.put(item, body)
            return copy.deepcopy(body)
        if method in ("PUT", "PATCH"):
            current = self.objects.get(item)
            if current is None:
                raise HTTPError(path, 404, "not found", {}, None)  # type: ignore[arg-type]
            if method == "PUT":
                want = (body or {}).get("metadata", {}).get("resourceVersion")
                if want is not None and want != current["metadata"]["resourceVersion"]:
                    raise HTTPError(path, 409, "conflict", {}, None)  # type: ignore[arg-type]
                new = copy.deepcopy(body)
            elif target.subresource == "scale":
                new = _merge(current, {"spec": {"replicas": body["spec"]["replicas"]}})
            else:
                new = _merge(current, body)
            self._record(method, path, body, target, content_type)
            self.put(item, new)
            return copy.deepcopy(new)
        if method == "DELETE":
            if item not in self.objects:
                raise HTTPError(path, 404, "not found", {}, None)  # type: ignore[arg-type]
            self._record(method, path, body, target)
            del self.objects[item]
            if target.resource == "namespaces":
                for p in [p for p in self.objects if parse_path(p).namespace == target.name]:
                    del self.objects[p]
            return {}
        raise ValueError(method)

    def _list_everywhere(self, path: str, target: Target) -> dict:
        """A LIST across every namespace (the box StatefulSets'), with its label selector (`key=value`, comma
        separated) and its pages (`limit`, `continue`), as the API server answers one."""
        query = parse_qs(urlsplit(path).query)
        wanted = [
            tuple(term.split("=", 1))
            for term in (query.get("labelSelector") or [""])[0].split(",")
            if term
        ]
        items = []
        for p, o in sorted(self.objects.items()):
            t = parse_path(p)
            labels = (o.get("metadata") or {}).get("labels") or {}
            if (t.group, t.resource) == (target.group, target.resource) and all(
                labels.get(k) == v for k, v in wanted
            ):
                items.append(copy.deepcopy(o))
        start = int((query.get("continue") or ["0"])[0])
        limit = int((query.get("limit") or [str(len(items) or 1)])[0])
        page = items[start : start + limit]
        more = start + limit < len(items)
        return {"items": page, "metadata": {"continue": str(start + limit) if more else ""}}

    def _record(
        self, method: str, path: str, body: Any, target: Target, content_type: str | None = None
    ) -> None:
        request: dict[str, Any] = {"method": method, "path": path}
        if method == "PATCH":
            # Every client here sends a JSON merge patch (the scaler's `KubeApi`, which the egress lists generator
            # and the cluster report share, and the drain worker's cordon): never a strategic merge.
            request["content_type"] = content_type or "application/merge-patch+json"
        if body is not None:
            request["body"] = _strip(body) if method != "PATCH" else copy.deepcopy(body)
        self.samples.append(
            Sample(self.account, request, self._setup_for(target), self.note, self.groups)
        )

    @contextmanager
    def acting(self, account: str, note: str, groups: tuple[str, ...] = ()) -> Iterator[None]:
        """Calls made as `account`: a service account, or a person signed in with `groups` (the migration
        runner's operators)."""
        before = self.account, self.note, self.groups
        self.account, self.note, self.groups = account, note, groups
        try:
            yield
        finally:
            self.account, self.note, self.groups = before


@contextmanager
def _fixed_clock() -> Iterator[None]:
    """One fixed time for what a service stamps, so the files are the same on every run."""
    real = box_scaler.time.gmtime
    box_scaler.time.gmtime = lambda *_a: real(1_798_761_600)  # type: ignore[assignment]
    try:
        yield
    finally:
        box_scaler.time.gmtime = real  # type: ignore[assignment]


def _client(cls: type, cluster: Cluster, *args: Any) -> Any:
    """A service's real Kubernetes client, its transport replaced by the in-memory server."""
    client = cls.__new__(cls)
    client._server = "https://kubernetes.example"
    client._call = lambda method, path, body=None, content_type=None, **_: cluster.call(
        method, path, body, content_type
    )
    # A LIST's reply as a stream, from the same server (`box_listing`).
    client.open_list = lambda path, timeout=None: io.BytesIO(
        json.dumps(cluster.call("GET", path)).encode()
    )
    for name, value in args:
        setattr(client, name, value)
    return client


# ---------------------------------------------------------------- what each service does


def _list_secret(name: str, entries: dict[str, str]) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": name,
            "namespace": HOME,
            "labels": {"app.kubernetes.io/managed-by": "switch-hosted"},
        },
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in entries.items()},
    }


def _home(cluster: Cluster) -> None:
    """The home namespace and its four add-only lists, each with one earlier entry, as a running cluster has."""
    cluster.put(
        f"/api/v1/namespaces/{HOME}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": HOME}},
    )
    earlier_box, earlier_machine = box_namespace(_keyed(15)), _machine(15)
    for name, entries in (
        (BOX_MAP_SECRET, {earlier_machine: earlier_box}),
        (POOL_MAP_SECRET, {_machine(14): box_namespace(_keyed(14))}),
        (BOX_OWNERS_SECRET, {earlier_box: _keyed(13)}),
        (REMOVALS_SECRET, {box_namespace(_keyed(12)): _machine(12)}),
    ):
        cluster.put(f"/api/v1/namespaces/{HOME}/secrets/{name}", _list_secret(name, entries))


class _Core:
    """Core's side of the operator: the actions queued, every answer yes."""

    def __init__(self) -> None:
        self.actions: list[dict] = []
        self.removals: list[dict] = []

    def claim(self, report: dict | None = None) -> dict | None:
        return self.actions.pop(0) if self.actions else None

    def is_open(self, action_id: str, claim_token: str) -> bool:
        return True

    def step(self, action_id: str, claim_token: str, step: str) -> bool:
        return True

    def result(
        self,
        action_id: str,
        claim_token: str,
        result: str,
        namespace: str | None,
        failed_at: str | None,
    ) -> None:
        if result != "done":
            raise RuntimeError(f"the contract's {action_id} failed at {failed_at}")

    def removal_claim(self) -> dict | None:
        return self.removals.pop(0) if self.removals else None

    def removal_gone(self, machine_id: str, claim_token: str) -> bool:
        return True


TOKEN = "contract-claim-token-0123456789abcdef"


def _provision(
    cluster: Cluster, core: _Core, op: box_operator.BoxOperator, n: int, tier: str, box_keyed: bool
) -> str:
    user = _keyed(n)
    raw: dict[str, Any] = {
        "action_id": f"contract-{n}",
        "machine_id": _machine(n),
        "user_keyed_id": user,
        "size": tier,
        "claim_token": TOKEN,
    }
    if box_keyed:
        raw["box_keyed_id"] = _keyed(n + 32)
        raw["namespace"] = box_namespace(_keyed(n + 32))
    namespace = raw.get("namespace") or user_namespace(user)
    shape = "box-keyed" if box_keyed else "person-keyed"
    with cluster.acting(ACCOUNT["provisioner"], f"provisioner: a {tier} box, {shape}"):
        op.provision(box_operator.ProvisionAction.parse(raw))
    return namespace


def run_services() -> Cluster:
    """Every service's requests, through its own client and its own code, against one in-memory cluster."""
    cluster = Cluster()
    _home(cluster)
    core = _Core()
    kube = _client(OperatorKubeApi, cluster)
    op = box_operator.BoxOperator(core, kube, operator_config(), sleep=lambda _s: None)

    # The provisioner's probe, then one box per tier (box-keyed, as new boxes are), and a person-keyed one.
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: the box-keyed names check"):
        op._check_names()
    boxes = {tier: _provision(cluster, core, op, i + 1, tier, True) for i, tier in enumerate(TIERS)}
    _provision(cluster, core, op, 4, "base", False)
    # The same box asked for again (Core's retry): each object exists, so the operator reads it back and checks it.
    _provision(cluster, core, op, 1, "base", True)

    # A box made under an older Switch server range (its `agent-egress` laid in as an administrator, as it was then):
    # the operator's egress check replaces it with today's rule. Every other box's rule is current, and untouched.
    _stale_egress(cluster, boxes["base"])
    with cluster.acting(
        ACCOUNT["provisioner"], "provisioner: a box's out-of-date agent-egress brought up to date"
    ):
        op.refresh_egress()

    # A warm pool box made, then bound to its person.
    pool_ns = box_namespace(_keyed(5 + 32))
    pool = {
        "action_id": "contract-pool",
        "machine_id": _machine(5),
        "user_keyed_id": None,
        "kind": "pool",
        "box_keyed_id": _keyed(5 + 32),
        "namespace": pool_ns,
        "size": "base",
        "claim_token": TOKEN,
    }
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: a warm pool box"):
        op.pool(box_operator.ProvisionAction.parse(pool))
    bind = {**pool, "action_id": "contract-bind", "kind": "bind", "user_keyed_id": _keyed(5)}
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: the pool box bound to its person"):
        op.bind(box_operator.ProvisionAction.parse(bind))

    # A box named for removal: the provisioner lists it, the remover deletes it.
    retired_ns = boxes["plus"]
    core.removals.append(
        {
            "machine_id": _machine(2),
            "namespace": retired_ns,
            "claim_token": TOKEN,
            "lease_seconds": 900,
        }
    )
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: a box named for removal, listed"):
        op.removal_once()

    class RemoverCore:
        def removable(self, machine_id: str, namespace: str) -> bool:
            return True

        def listed(self, entries: list[dict[str, str]]) -> None:
            return None

    with cluster.acting(ACCOUNT["remover"], "remover: a listed box's namespace deleted"):
        remover.remove_once(RemoverCore(), _client(RemoverKubeApi, cluster))
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: a removed box confirmed gone"):
        op.removal_once()

    # A pool box nobody claimed, retired: the reaper deletes it.
    spare = {**pool, "action_id": "contract-spare", "machine_id": _machine(6), "box_keyed_id": _keyed(6 + 32),
             "namespace": box_namespace(_keyed(6 + 32))}  # fmt: skip
    with cluster.acting(
        ACCOUNT["provisioner"], "provisioner: a second warm pool box, never claimed"
    ):
        op.pool(box_operator.ProvisionAction.parse(spare))

    class ReaperCore:
        def retiring(self) -> list[dict[str, Any]]:
            return [{"pool_box_id": _machine(6), "namespace": spare["namespace"]}]

        def gone(self, pool_box_id: str) -> bool:
            return True

    with cluster.acting(ACCOUNT["reaper"], "reaper: an unclaimed pool box's namespace deleted"):
        reaper.reap_once(ReaperCore(), _client(ReaperKubeApi, cluster))
    with cluster.acting(ACCOUNT["reaper"], "reaper: a deleted pool box confirmed gone"):
        reaper.reap_once(ReaperCore(), _client(ReaperKubeApi, cluster))

    # The scaler (and the eviction watch, on the same account): a box started and stopped, its enrolment code set,
    # a Warning event on it, and the lists it reads and the one it writes.
    cluster.put(
        f"/api/v1/namespaces/{HOME}/configmaps/{box_scaler.EGRESS_HELD_CONFIGMAP}",
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": box_scaler.EGRESS_HELD_CONFIGMAP, "namespace": HOME}, "data": {}},
    )  # fmt: skip
    scaler = _client(
        InClusterKubeApi, cluster, ("_token", ""), ("_token_file", None), ("_template_images", {})
    )
    base = boxes["base"]
    with cluster.acting(ACCOUNT["controller"], "scaler: the lists read"):
        scaler.box_map()
        scaler.box_removals()
    with cluster.acting(ACCOUNT["controller"], "scaler: every box's StatefulSet listed"):
        scaler.begin_round()
        assert scaler.from_listing(base)
        scaler.end_round()
    with cluster.acting(ACCOUNT["controller"], "scaler: a box looked at"):
        scaler.scale(base)
        scaler.box_pods(base)
        # No metrics yet (they can't be set up as an object), but it's still the call RBAC must grant.
        scaler.box_metrics(base)
        scaler.events(base)
    with cluster.acting(ACCOUNT["controller"], "scaler: a box held without its proxy login"):
        scaler.write_egress_held({base})
    with (
        cluster.acting(ACCOUNT["controller"], "eviction watch: a Warning event on a box"),
        _fixed_clock(),
    ):
        scaler.warn_box(base, "BoxPushedOff", "The box was pushed off its node.")
    with cluster.acting(ACCOUNT["controller"], "scaler: a box started"):
        scaler.set_replicas(base, 1)
    with cluster.acting(ACCOUNT["controller"], "scaler: a box stopped"):
        scaler.set_replicas(base, 0)
    with cluster.acting(ACCOUNT["controller"], "scaler: a box's enrolment code set"):
        scaler.set_enrol_code(base, "contract-enrolment-code")
    with cluster.acting(ACCOUNT["controller"], "scaler: a box's enrolment code read"):
        scaler.enrol_code(base)

    # The egress lists generator: the box's proxy login written into its login Secret.
    egress = egress_lists.EgressKubeApi(
        lambda method, path, body=None, **_: cluster.call(method, path, body)
    )
    box = egress_lists.BoxEgress(namespace=base, parts=(), split=True)
    # The read of the box's current login is the generator's own call too, so it's on its account.
    with cluster.acting(ACCOUNT["egress_lists"], "egress lists: a box's proxy login written"):
        ensured = egress_lists._ensure_login(
            egress,
            box,
            f"{PROXY_HOST}:{PROXY_PORT}",
            {},
            lambda: "contract-password",
            lambda: "contractsalt",
        )
        assert ensured is not None
        egress.set_login(base, ensured[0])
    # Its reads, and its two writes in egress-proxy (with placeholder content: the real allow lists stay out).
    for path, obj in (
        ("/api/v1/namespaces/egress-proxy", _ns_obj("egress-proxy")),
        ("/api/v1/namespaces/egress-lists", _ns_obj("egress-lists")),
        (f"/api/v1/namespaces/egress-proxy/configmaps/{egress_lists.BOXES_CONFIGMAP}",
         {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": egress_lists.BOXES_CONFIGMAP,
                                                               "namespace": "egress-proxy"}, "data": {}}),
        (f"/api/v1/namespaces/egress-proxy/secrets/{egress_lists.PASSWD_SECRET}",
         {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
          "metadata": {"name": egress_lists.PASSWD_SECRET, "namespace": "egress-proxy"}, "data": {}}),
        *((f"/api/v1/namespaces/egress-proxy/secrets/{egress_lists.passwd_shard_secret(n)}",
           {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": egress_lists.passwd_shard_secret(n), "namespace": "egress-proxy"}, "data": {}})
          for n in range(egress_lists.PASSWD_SHARDS)),
        (f"/api/v1/namespaces/egress-lists/secrets/{egress_lists.SETTINGS_SECRET}",
         {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
          "metadata": {"name": egress_lists.SETTINGS_SECRET, "namespace": "egress-lists"},
          "data": {egress_lists.SETTINGS_KEY: base64.b64encode(b"{}").decode()}}),
    ):  # fmt: skip
        cluster.put(path, obj)
    with cluster.acting(ACCOUNT["egress_lists"], "egress lists: what it reads"):
        egress.box_map()
        egress.box_owners()
        egress.box_removals()
        egress.egress_held()
        egress.settings()
        egress.boxes_files()
        egress.passwd()
        for n in range(egress_lists.PASSWD_SHARDS):  # the sharded layout's login shards
            egress.passwd_shard(n)
        egress.squid_reads()  # what proves squid reads the login shards (`sharded_proven`)
        # The one past the last login shard, checked not there (`shards_beyond`).
        egress.passwd_shard_or_none(egress_lists.PASSWD_SHARDS)
    with cluster.acting(ACCOUNT["egress_lists"], "egress lists: squid's box files written"):
        egress.patch_boxes_files({"contract.conf": "# placeholder\n"})
    with cluster.acting(ACCOUNT["egress_lists"], "egress lists: squid's logins written"):
        egress.set_passwd(
            "x\n"
        )  # a placeholder, short: a real-looking hash would read as a credential
    with cluster.acting(
        ACCOUNT["egress_lists"], "egress lists: a login shard written (sharded layout)"
    ):
        for n in range(egress_lists.PASSWD_SHARDS):
            egress.patch_passwd_shard(n, {f"passwd-{n}": "x\n"})

    # The drain worker: an agents node cordoned, a box evicted, a placeholder made and taken away.
    node = "contract-agents-node-1"
    cluster.put(
        f"/api/v1/nodes/{node}",
        {"apiVersion": "v1", "kind": "Node",
         "metadata": {"name": node, "uid": "00000000-0000-4000-8000-00000000000a",
                      "labels": {drain_actions.POOL_LABEL: drain_actions.AGENTS_POOL,
                                 drain_actions.ZONE_KEY: ZONE}},
         "spec": {}},
    )  # fmt: skip
    cluster.put(
        f"/api/v1/namespaces/{drain_actions.ROOM_NAMESPACE}",
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": drain_actions.ROOM_NAMESPACE},
        },
    )
    pod = f"/api/v1/namespaces/{base}/pods/{drain_actions.POD}"
    cluster.put(pod, _box_pod(base))
    drain = _client(drain_actions.DrainKubeApi, cluster, ("_pool", drain_actions.AGENTS_POOL))
    with cluster.acting(ACCOUNT["drain"], "drain worker: what it reads"):
        drain.nodes()
        drain.node(node)
        drain.box_pod(base)
        drain.placeholder("drain-room-contract1")
    with cluster.acting(ACCOUNT["drain"], "drain worker: an agents node cordoned"):
        drain.cordon(node, "00000000-0000-4000-8000-00000000000a")
    with cluster.acting(ACCOUNT["drain"], "drain worker: a box evicted"):
        drain.evict(base, "00000000-0000-4000-8000-00000000000b")
    room = "drain-room-contract1"
    with cluster.acting(ACCOUNT["drain"], "drain worker: a placeholder made"):
        drain.create_placeholder(
            drain_actions.placeholder_body(room, IMAGE["pause"], drain_actions.AGENTS_POOL, ZONE)
        )
    with cluster.acting(ACCOUNT["drain"], "drain worker: a placeholder taken away"):
        drain.delete_placeholder(room)

    # The cluster report (the scaler's account): agents nodes, their memory, and the services' Deployments.
    cluster.put(f"/apis/metrics.k8s.io/v1beta1/nodes/{node}", {"usage": {"memory": "1Gi"}})
    for ns, name in ((HOME, "switch-hosted-controller"), ("egress-proxy", "squid")):
        cluster.put(
            f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": ns},
             "spec": {"replicas": 1}, "status": {"readyReplicas": 1}},
        )  # fmt: skip
    report = cluster_watch.ClusterKubeApi(
        lambda method, path, body=None, **_: cluster.call(method, path, body)
    )
    with cluster.acting(ACCOUNT["controller"], "cluster report: what it reads"):
        report.nodes()
        report.node_memory_used(node)
        report.deployment(HOME, "switch-hosted-controller")
        report.deployment("egress-proxy", "squid")

    # The scaler: a running box's starter waiting, its pod nudged so the kubelet shows it the code at once.
    with cluster.acting(ACCOUNT["controller"], "scaler: a waiting box nudged"):
        scaler.nudge_box(base, 1_800_000_000)

    # The restart worker: a box's pod deleted, so its StatefulSet makes it again.
    restart = _client(restart_actions.RestartKubeApi, cluster, ("_token", ""))
    with cluster.acting(ACCOUNT["controller"], "restart worker: a box's pod restarted"):
        restart.delete_box_pod(base, "00000000-0000-4000-8000-00000000000b")

    # A box moved to the next image (the update pass, while it's asleep): only its containers' images change. Late,
    # so no earlier sample's setup carries the new image.
    images = box_image_update.BoxImageKubeApi(
        lambda method, path, body=None, **_: cluster.call(method, path, body)
    )
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: every box's StatefulSet listed"):
        listed = images.statefulsets()
        assert listed is not None and boxes[list(boxes)[-1]] in listed
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: a box moved to the next image"):
        images.update_image(boxes[list(boxes)[-1]], IMAGE_NEXT)

    _migration_copy(cluster, 6, box_keyed=False)
    _migration_copy(cluster, 7, box_keyed=True)
    # Last, as these add entries to the home lists, which every later sample's setup would carry.
    _retry_takes_over_box_map(cluster, core, op)
    # The same person's box in another workspace: a second machine, box-keyed (never their person-keyed name), with
    # its own box-map entry and a second `box-owners` entry naming the same person.
    second = {
        "action_id": "contract-second-workspace",
        "machine_id": _machine(11),
        "user_keyed_id": _keyed(1),
        "size": "base",
        "claim_token": TOKEN,
        "box_keyed_id": _keyed(11 + 32),
        "namespace": box_namespace(_keyed(11 + 32)),
    }
    with cluster.acting(
        ACCOUNT["provisioner"], "provisioner: the same person's box in another workspace"
    ):
        op.provision(box_operator.ProvisionAction.parse(second))

    # After it, so no sample's setup carries it: the update pass's progress, kept in the home namespace so a
    # restarted operator carries on: read back (none yet), saved the first time, then replaced at the version read.
    with cluster.acting(ACCOUNT["provisioner"], "provisioner: the update pass's progress saved"):
        _, version = kube.rollout_state()
        version = kube.write_rollout_state('{"image":""}', version, '{"image":""}')
        kube.rollout_state()
        kube.rollout_progress()
        kube.rollout_press_held()
        kube.write_rollout_state(
            '{"image":""}',
            version,
            '{"image":""}',
            '{"image":"","namespaces":["agents-box-k1-0000000000000000"]}',
        )

    # Last of all, so no earlier sample's setup carries a shard: each list's base full, and the next shard made.
    _lists_past_their_base(cluster, core, op, scaler, egress)
    _past_each_lists_last(cluster)

    return cluster


@contextmanager
def _small_seals() -> Iterator[None]:
    """Every base sealed as soon as it holds anything, and no later shard sealed: the services make and use each
    list's next shard as they will once a real base fills (`list_shards.BASE_SEAL_BYTES`), with samples that stay
    small. A seal is the services' own choice; the cluster's rules don't depend on it."""
    real = list_shards.BASE_SEAL_BYTES, list_shards.SHARD_SEAL_BYTES
    list_shards.BASE_SEAL_BYTES, list_shards.SHARD_SEAL_BYTES = 1, list_shards.HARD_MAX_BYTES
    try:
        yield
    finally:
        list_shards.BASE_SEAL_BYTES, list_shards.SHARD_SEAL_BYTES = real


def _lists_past_their_base(
    cluster: Cluster,
    core: _Core,
    op: box_operator.BoxOperator,
    scaler: InClusterKubeApi,
    egress: egress_lists.EgressKubeApi,
) -> None:
    """Each list's base sealed: a box made, two pool boxes made and one bound, a box named for removal and removed,
    and an unclaimed pool box reaped, each list's next shard made and then added to, and every reader reading
    every shard."""

    def laid_in(raw: dict[str, Any], pool: bool) -> box_operator.ProvisionAction:
        # The box's own objects laid in as an administrator, so only what changes here (the lists) is recorded.
        action = box_operator.ProvisionAction.parse(raw)
        for _step, obj in box_operator.box_objects(action, operator_config()):
            if not (
                pool
                and obj["kind"] == "NetworkPolicy"
                and obj["metadata"]["name"] == "agent-egress"
            ):
                cluster.put(_path_of(obj), obj)
        return action

    with _small_seals():
        box = {"action_id": "contract-10", "machine_id": _machine(10), "user_keyed_id": _keyed(10), "size": "base",
               "claim_token": TOKEN, "box_keyed_id": _keyed(10 + 32), "namespace": box_namespace(_keyed(10 + 32))}  # fmt: skip
        action = laid_in(box, False)
        with cluster.acting(
            ACCOUNT["provisioner"], "provisioner: a box made, the lists past their base"
        ):
            op.provision(action)
        pools = []
        for n in (8, 13):
            pool = {"action_id": f"contract-pool-{n}", "machine_id": _machine(n), "user_keyed_id": None,
                    "kind": "pool", "box_keyed_id": _keyed(n + 32), "namespace": box_namespace(_keyed(n + 32)),
                    "size": "base", "claim_token": TOKEN}  # fmt: skip
            action = laid_in(pool, True)
            with cluster.acting(
                ACCOUNT["provisioner"], "provisioner: a warm pool box, the lists past their base"
            ):
                op.pool(action)
            pools.append(pool)
        bind = {
            **pools[0],
            "action_id": "contract-bind-8",
            "kind": "bind",
            "user_keyed_id": _keyed(8),
        }
        with cluster.acting(
            ACCOUNT["provisioner"], "provisioner: a pool box bound, the lists past their base"
        ):
            op.bind(box_operator.ProvisionAction.parse(bind))

        core.removals.append(
            {
                "machine_id": _machine(10),
                "namespace": box_namespace(_keyed(10 + 32)),
                "claim_token": TOKEN,
                "lease_seconds": 900,
            }
        )
        with cluster.acting(
            ACCOUNT["provisioner"],
            "provisioner: a box named for removal, the lists past their base",
        ):
            op.removal_once()

        class RemoverCore:
            def removable(self, machine_id: str, namespace: str) -> bool:
                return True

            def listed(self, entries: list[dict[str, str]]) -> None:
                return None

        with cluster.acting(
            ACCOUNT["remover"], "remover: a box listed in a later shard, its namespace deleted"
        ):
            remover.remove_once(RemoverCore(), _client(RemoverKubeApi, cluster))
        with cluster.acting(
            ACCOUNT["provisioner"],
            "provisioner: a removed box confirmed gone, the lists past their base",
        ):
            op.removal_once()
        # A second removal, added to the shard the first made.
        core.removals.append(
            {
                "machine_id": _machine(8),
                "namespace": pools[0]["namespace"],
                "claim_token": TOKEN,
                "lease_seconds": 900,
            }
        )
        with cluster.acting(
            ACCOUNT["provisioner"],
            "provisioner: a second box named for removal, the lists past their base",
        ):
            op.removal_once()

        class ReaperCore:
            def retiring(self) -> list[dict[str, Any]]:
                return [{"pool_box_id": _machine(13), "namespace": pools[1]["namespace"]}]

            def gone(self, pool_box_id: str) -> bool:
                return True

        with cluster.acting(
            ACCOUNT["reaper"],
            "reaper: an unclaimed pool box in a later shard, its namespace deleted",
        ):
            reaper.reap_once(ReaperCore(), _client(ReaperKubeApi, cluster))

        with cluster.acting(ACCOUNT["controller"], "scaler: the lists read, past their base"):
            scaler.box_map()
            scaler.box_removals()
        with cluster.acting(
            ACCOUNT["egress_lists"], "egress lists: the lists read, past their base"
        ):
            egress.box_map()
            egress.box_owners()
            egress.box_removals()


def _past_each_lists_last(cluster: Cluster) -> None:
    """Every service that reads a list also asks for the one name past its last shard (`<list>-16`), to check it isn't
    there (`list_shards._none_past_the_last`). It asks only once it has read every shard before it, so it's stated
    here for each list each service reads."""
    readers = sorted(
        {
            (account, name)
            for account, calls in cluster.calls.items()
            for verb, _group, resource, _sub, namespace, name in calls
            if verb == "get"
            and resource == "secrets"
            and namespace == HOME
            and name in list_shards.LISTS
        }
    )
    for account, base in readers:
        with cluster.acting(account, "a list reader: the name past the list's last shard checked"):
            list_shards._none_past_the_last(
                base, lambda name: cluster.call("GET", f"/api/v1/namespaces/{HOME}/secrets/{name}")
            )


def _edit_list(cluster: Cluster, name: str, add: dict[str, str]) -> None:
    """An add-only list with entries added, as an administrator (the state the request finds)."""
    path = f"/api/v1/namespaces/{HOME}/secrets/{name}"
    data = cluster.objects[path].setdefault("data", {})
    for key, value in add.items():
        data[key] = base64.b64encode(value.encode()).decode()


def _stale_egress(cluster: Cluster, namespace: str) -> None:
    """`namespace`'s `agent-egress` as an older configuration made it: DNS, a direct route to Core at another private
    range, and the proxy, on a box whose controller now reaches Core through the proxy."""
    config = operator_config()
    path = _path_of(box_operator.egress_policy(namespace, config))
    old = box_operator._before_core_through_proxy_egress(
        copy.deepcopy(cluster.objects[path]), config
    )
    for rule in old["spec"]["egress"]:
        for peer in rule["to"]:
            if "ipBlock" in peer:
                peer["ipBlock"]["cidr"] = "198.51.100.0/28"
    cluster.put(path, old)


def _retry_takes_over_box_map(cluster: Cluster, core: _Core, op: box_operator.BoxOperator) -> None:
    """A migration retry after a rollback: the machine's box map entry still names its old person-keyed box,
    which is retired (`box-removals`) and already removed from the cluster. The retry's box-keyed box (laid in as
    an administrator, so only the operator's list writes are recorded) takes over the machine's entry."""
    n = 9
    machine_id, person = _machine(n), _keyed(n)
    old = user_namespace(person)
    _edit_list(cluster, BOX_MAP_SECRET, {machine_id: old})
    _edit_list(cluster, REMOVALS_SECRET, {old: machine_id})
    raw = {
        "action_id": f"contract-{n}",
        "machine_id": machine_id,
        "user_keyed_id": person,
        "size": "base",
        "claim_token": TOKEN,
        "box_keyed_id": _keyed(n + 32),
        "namespace": box_namespace(_keyed(n + 32)),
    }
    action = box_operator.ProvisionAction.parse(raw)
    for _step, obj in box_operator.box_objects(action, operator_config()):
        cluster.put(_path_of(obj), obj)
    with cluster.acting(
        ACCOUNT["provisioner"], "provisioner: a migration retry's box takes over its machine"
    ):
        op.provision(action)


# ---------------------------------------------------------------- the migration copy runner

# An operator signed in through their own role, in the group the runner's ClusterRole is bound to: a person, not a
# service account, so the audit log names them.
MIGRATION_OPERATOR = "contract-migration-operator"
MIGRATION_GROUPS = ("switch:migration-runners",)
JOB_CONTROLLER = "system:serviceaccount:kube-system:job-controller"
MIGRATION_SNAPSHOT = "snap-0aaaaaaaaaaaaaaaa"
MIGRATION_V1_DISK = "vol-0bbbbbbbbbbbbbbbb"
MIGRATION_RESTORED = "vol-0cccccccccccccccc"
MIGRATION_BOX_DISK = "vol-0dddddddddddddddd"
MIGRATION_INSTALLATION = "contract-installation"
MIGRATION_KMS_KEY = "contract-cluster-key"


class _MigrationEc2:
    """EC2 as the runner reads it: the move's snapshot, tagged as `switch-hosted-migration-cloud` tags it."""

    def __init__(self, machine_id: str, person: str):
        self._snapshot = {
            "SnapshotId": MIGRATION_SNAPSHOT,
            "State": "completed",
            "Encrypted": True,
            "VolumeId": MIGRATION_V1_DISK,
            "VolumeSize": 40,
            "Tags": [
                {"Key": migration_runner.TAG_INSTALLATION, "Value": MIGRATION_INSTALLATION},
                {"Key": migration_runner.TAG_MACHINE, "Value": machine_id},
                {"Key": migration_runner.TAG_OWNER, "Value": person},
                {"Key": migration_runner.TAG_SOURCE, "Value": MIGRATION_V1_DISK},
                {"Key": migration_runner.TAG_PURPOSE, "Value": migration_runner.PURPOSE},
            ],
        }

    def describe_snapshots(self, **_kw: Any) -> dict:
        return {"Snapshots": [copy.deepcopy(self._snapshot)]}

    def describe_snapshot_attribute(self, **_kw: Any) -> dict:
        return {"CreateVolumePermissions": []}


class _StillClock:
    def now(self) -> float:
        return 0.0

    def sleep(self, _seconds: float) -> None:
        return None


def _pv(name: str, handle: str, claim_ns: str, claim: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {"name": name},
        "spec": {
            "capacity": {"storage": "40Gi"},
            "accessModes": ["ReadWriteOnce"],
            "storageClassName": STORAGE_CLASS,
            "claimRef": {"namespace": claim_ns, "name": claim},
            "csi": {"driver": migration_runner.CSI_DRIVER, "volumeHandle": handle},
            "nodeAffinity": {
                "required": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "topology.kubernetes.io/zone",
                                    "operator": "In",
                                    "values": [ZONE],
                                }
                            ]
                        }
                    ]
                }
            },
        },
    }


def _path_of(obj: dict) -> str:
    """An object's own path, from its kind (`_RESOURCE_KIND`) and metadata."""
    kind = obj["kind"]
    resource, (group, version, _k) = next((r, v) for r, v in _RESOURCE_KIND.items() if v[2] == kind)
    meta = obj["metadata"]
    return Target(group, resource, "", meta.get("namespace", ""), meta["name"], version).item


def _job_pod(job: dict) -> dict:
    """The copy pod as the job controller makes it from the Job's template."""
    template = copy.deepcopy(job["spec"]["template"])
    name = job["metadata"]["name"]
    uid = "00000000-0000-4000-8000-0000000000c0"
    # What the API server and the job controller add to the template before the pod is made: the default
    # termination message path, and the job controller's own labels.
    for container in template["spec"]["containers"]:
        container.setdefault("terminationMessagePath", "/dev/termination-log")
    template["metadata"]["labels"] = {
        **template["metadata"]["labels"],
        "batch.kubernetes.io/controller-uid": uid,
        "batch.kubernetes.io/job-name": name,
        "controller-uid": uid,
        "job-name": name,
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": f"{name}-contract",
            "namespace": job["metadata"]["namespace"],
            "labels": template["metadata"]["labels"],
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": name,
                    "uid": uid,
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
        "spec": copy.deepcopy(template["spec"]),
    }


def _migration_copy(cluster: Cluster, n: int, box_keyed: bool) -> None:
    """The migration copy runner's requests: one person's copy into their held box, then `verify`. The runner's own
    code and client (`CopyRunner`, `KubeHttp`), with the cluster's controllers played here as an administrator:
    the snapshot import becomes ready, the job controller makes the copy pod (its request recorded as the job
    controller's), the pod ends with its two notes, and the claim binds to a restored volume. `box_keyed`: a retry's
    box, which Core names box-keyed after a rollback past the flip."""
    person, machine_id = _keyed(n), _machine(n)
    box_keyed_id = _keyed(n + 32)
    namespace = box_namespace(box_keyed_id) if box_keyed else user_namespace(person)
    shape = ", box-keyed" if box_keyed else ""
    volume = "c" if box_keyed else "b"
    box_pv = f"pvc-00000000-0000-4000-8000-0000000000{volume}1"
    restored_pv = f"pvc-00000000-0000-4000-8000-0000000000{volume}2"
    # The held box, made earlier: laid in as an administrator from the operator's own objects, so the operator's
    # requests aren't recorded twice.
    action = box_operator.ProvisionAction.parse(
        {
            "action_id": f"contract-{n}",
            "machine_id": machine_id,
            "user_keyed_id": person,
            "size": "base",
            "claim_token": TOKEN,
            **({"box_keyed_id": box_keyed_id, "namespace": namespace} if box_keyed else {}),
        }
    )
    for _step, obj in box_operator.box_objects(action, operator_config()):
        cluster.put(_path_of(obj), obj)
    claim_path = (
        f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/{migration_runner.BOX_CLAIM}"
    )
    claim = cluster.objects[claim_path]
    claim["spec"]["volumeName"] = box_pv
    claim["status"] = {"phase": "Bound"}
    cluster.put(
        f"/api/v1/persistentvolumes/{box_pv}",
        _pv(
            box_pv,
            MIGRATION_BOX_DISK,
            namespace,
            migration_runner.BOX_CLAIM,
        ),
    )
    # The egress proxy's Service, whose address the copier probes (`network-probes.json`).
    if f"/api/v1/namespaces/{migration_runner.PROXY_NAMESPACE}" not in cluster.objects:
        cluster.put(
            f"/api/v1/namespaces/{migration_runner.PROXY_NAMESPACE}",
            _ns_obj(migration_runner.PROXY_NAMESPACE),
        )
    cluster.put(
        f"/api/v1/namespaces/{migration_runner.PROXY_NAMESPACE}/services/{migration_runner.PROXY_SERVICE}",
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": migration_runner.PROXY_SERVICE,
                "namespace": migration_runner.PROXY_NAMESPACE,
            },
            "spec": {
                "clusterIP": PROXY_SERVICE_IP,
                "ports": [{"port": migration_runner.PROXY_PORT, "protocol": "TCP"}],
            },
        },
    )
    cluster.put(
        f"/apis/storage.k8s.io/v1/storageclasses/{STORAGE_CLASS}",
        {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "StorageClass",
            "metadata": {"name": STORAGE_CLASS},
            "provisioner": migration_runner.CSI_DRIVER,
            "volumeBindingMode": "WaitForFirstConsumer",
            "parameters": {"type": "gp3", "encrypted": "true", "kmsKeyId": MIGRATION_KMS_KEY},
        },
    )
    report = {
        "machine_id": machine_id,
        "workspaces": ["contract-workspace"],
        "files": 3,
        "bytes": 1024,
        "symlinks_skipped": 0,
        "refused": 0,
        "checksum_mismatches": 0,
        "source_volume_id": None,
        "seconds": 1,
    }

    def controllers(method: str, path: str, body: Any) -> None:
        target = parse_path(path)
        if method == "POST" and target.resource == "volumesnapshots":
            snap = cluster.objects[
                target.item if target.name else f"{path.split('?')[0]}/{body['metadata']['name']}"
            ]
            snap["status"] = {"readyToUse": True}
        if method == "POST" and target.resource == "jobs":
            pod = _job_pod(body)
            with cluster.acting(JOB_CONTROLLER, f"job controller: the migration copy pod{shape}"):
                cluster.call("POST", f"/api/v1/namespaces/{namespace}/pods", pod)
            stored = cluster.objects[
                f"/api/v1/namespaces/{namespace}/pods/{pod['metadata']['name']}"
            ]
            stored["status"] = {
                "containerStatuses": [
                    {"name": "read", "state": {"terminated": {"exitCode": 0, "message": json.dumps(
                        {"read": "done", "skipped_agents": [], "skipped_total": 0})}}},
                    {"name": "write", "state": {"terminated": {"exitCode": 0, "message": json.dumps(report)}}},
                ]
            }  # fmt: skip
            cluster.objects[f"{path.split('?')[0]}/{body['metadata']['name']}"]["status"] = {
                "succeeded": 1
            }
            source = f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/{migration_runner.SOURCE_CLAIM}"
            cluster.objects[source]["spec"]["volumeName"] = restored_pv
            cluster.put(
                f"/api/v1/persistentvolumes/{restored_pv}",
                _pv(
                    restored_pv,
                    MIGRATION_RESTORED,
                    namespace,
                    migration_runner.SOURCE_CLAIM,
                ),
            )

    def send(method: str, path: str, body: Any = None, content_type: str | None = None) -> Any:
        try:
            answer = cluster.call(method, path, body, content_type)
        except HTTPError as error:
            raise migration_runner.ApiError(error.code, str(error.reason)) from None
        controllers(method, path, body)
        return answer

    manifest = migration_runner.load_manifest(
        json.dumps(
            {
                "machine_id": machine_id,
                "person": person,
                "namespace": namespace,
                "snapshot_id": MIGRATION_SNAPSHOT,
                "workspaces": [{"tenant_id": "contract-workspace", "agents": []}],
            }
        )
    )
    record = migration_runner.load_record(
        json.dumps(
            {
                "machine_id": machine_id,
                "owner_keyed_id": person,
                "step": "held",
                "v1_instance_id": "i-0eeeeeeeeeeeeeeee",
                "v1_data_volume_id": MIGRATION_V1_DISK,
                "snapshot_id": MIGRATION_SNAPSHOT,
                "done_at": None,
                "attempt": 0,
            }
        )
    )
    kube = migration_runner.KubeHttp(send)
    runner = migration_runner.CopyRunner(
        kube, _MigrationEc2(machine_id, person), _StillClock(), lambda _l: None
    )
    with tempfile.TemporaryDirectory() as folder:
        with cluster.acting(
            MIGRATION_OPERATOR, f"migration runner: the copy{shape}", MIGRATION_GROUPS
        ):
            runner.run(
                record,
                manifest,
                installation_id=MIGRATION_INSTALLATION,
                image=IMAGE["controller"],
                saved_egress=Path(folder) / "egress.json",
            )
        assert runner.egress_sha256 is not None
        with cluster.acting(
            MIGRATION_OPERATOR, f"migration runner: verify{shape}", MIGRATION_GROUPS
        ):
            migration_runner.verify(kube, manifest, runner.egress_sha256)


def _box_pod(namespace: str) -> dict:
    """The box's pod as its StatefulSet makes it, for the drain and restart workers to act on."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "box-0", "namespace": namespace, "uid": "00000000-0000-4000-8000-00000000000b",
                     "labels": {"app": "switch-box"}},
        "spec": {"runtimeClassName": "gvisor", "containers": [{"name": "agents", "image": IMAGE["box"]}]},
    }  # fmt: skip


# ---------------------------------------------------------------- bad samples: one per policy rule

# An administrator, for the rules every account meets (the namespace identity rule, the gVisor class scope), which
# no service account here may otherwise reach past its RBAC.
ADMIN = {"as": "contract-admin", "groups": ["system:masters"]}


@dataclass(frozen=True)
class Bad:
    """A good sample, changed so that one policy rule refuses it. `policies` are every policy that refuses it
    (usually one: where two policies guard the same thing, both are named). `message` is the refusing rule's
    message, as the policy states it. `rbac` marks a change RBAC refuses before admission is reached."""

    slug: str
    base: str
    change: Callable[[dict], None]
    policies: tuple[str, ...] = ()
    message: str = ""
    rbac: bool = False


def _body(s: dict) -> dict:
    return s["request"]["body"]


def _tmpl(s: dict) -> dict:
    return _body(s)["spec"]["template"]["spec"]


def _container(s: dict, name: str) -> dict:
    return next(c for c in _tmpl(s)["containers"] if c["name"] == name)


def _setup(s: dict, suffix: str) -> dict:
    return next(o["object"] for o in s["setup"] if o["path"].endswith(suffix))


def _add_setup(s: dict, path: str, obj: dict) -> None:
    s["setup"].insert(
        0 if "/namespaces/" not in path.split("/api/v1")[-1][11:] else len(s["setup"]),
        {"path": path, "object": obj},
    )


def _ns_obj(name: str, labels: dict | None = None) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": name, "labels": labels or {}},
    }


def _unlabel_namespace(s: dict) -> None:
    ns = parse_path(s["request"]["path"]).namespace
    _setup(s, f"/namespaces/{ns}")["metadata"]["labels"] = {}


def _secret_data(s: dict, key: str, value: str | None) -> None:
    data = _body(s).setdefault("data", {})
    if value is None:
        data.pop(key)
    else:
        data[key] = base64.b64encode(value.encode()).decode()


def _change_old_entry(value: str) -> Callable[[dict], None]:
    """The list written back with one of the entries it already held pointing somewhere else (still a value of the
    right shape, so only the add-only rule can refuse it)."""

    def apply(s: dict) -> None:
        path = urlsplit(s["request"]["path"]).path
        (old,) = [o["object"] for o in s["setup"] if o["path"] == path]
        key = sorted(old["data"])[0]
        _body(s)["data"][key] = base64.b64encode(value.encode()).decode()

    return apply


def _drop_old_entry(s: dict) -> None:
    """The list written back without one of the entries it already held (one in the setup's copy of it, the state
    the write replaces), not merely without the entry this write adds."""
    path = urlsplit(s["request"]["path"]).path
    (old,) = [o["object"] for o in s["setup"] if o["path"] == path]
    data = _body(s)["data"]
    data.pop(sorted(old["data"])[0])


def _to(s: dict, method: str, path: str, body: dict | None = None) -> None:
    s["request"] = {"method": method, "path": path, **({"body": body} if body is not None else {})}


def _as_admin(s: dict) -> None:
    s["as"] = ADMIN["as"]
    s["groups"] = ADMIN["groups"]


def _ns_update(change: Callable[[dict], None], admin: bool = True) -> Callable[[dict], None]:
    """The namespace sample turned into an update of that namespace: by an administrator, or (`admin=False`) by the
    provisioner itself."""

    def apply(s: dict) -> None:
        obj = copy.deepcopy(_body(s))
        s["setup"].append(
            {"path": f"/api/v1/namespaces/{obj['metadata']['name']}", "object": copy.deepcopy(obj)}
        )
        change(obj)
        _to(s, "PUT", f"/api/v1/namespaces/{obj['metadata']['name']}", obj)
        if admin:
            _as_admin(s)

    return apply


def _admin_pod(spec: dict, namespace: str = "contract-plain") -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "contract-pod", "namespace": namespace},
            "spec": spec,
        }
        s["setup"] = [{"path": f"/api/v1/namespaces/{namespace}", "object": _ns_obj(namespace)}]
        _to(s, "POST", f"/api/v1/namespaces/{namespace}/pods", pod)
        _as_admin(s)

    return apply


G = "admission/good/"
NS = G + "provisioner-a-base-box-box-keyed-post-namespace-box-namespace.json"
STS = G + "provisioner-a-base-box-box-keyed-post-statefulset-box.json"
CA = G + "provisioner-a-base-box-box-keyed-post-configmap-switch-ca.json"
DENY = G + "provisioner-a-base-box-box-keyed-post-networkpolicy-default-deny.json"
EGRESS = G + "provisioner-a-base-box-box-keyed-post-networkpolicy-agent-egress.json"
QUOTA = G + "provisioner-a-base-box-box-keyed-post-resourcequota-no-shared-services-priority.json"
PVC = G + "provisioner-a-base-box-box-keyed-post-persistentvolumeclaim-data-agents.json"
SA = G + "provisioner-a-base-box-box-keyed-post-serviceaccount-box.json"
ENROL = G + "provisioner-a-base-box-box-keyed-post-secret-switch-enrol.json"
WATCH = G + "provisioner-a-base-box-box-keyed-post-rolebinding-switch-box-watch.json"
BOX_MAP = G + "provisioner-a-base-box-box-keyed-put-secret-box-map.json"
OWNERS = G + "provisioner-a-base-box-box-keyed-put-secret-box-owners.json"
POOL_MAP = G + "provisioner-a-warm-pool-box-put-secret-pool-map.json"
REMOVALS = G + "provisioner-a-box-named-for-removal-listed-put-secret-box-removals.json"
REAP = G + "reaper-an-unclaimed-pool-box-s-namespace-deleted-delete-namespace-box-namespace.json"
REMOVE = G + "remover-a-listed-box-s-namespace-deleted-delete-namespace-box-namespace.json"
ENROL_CODE = G + "scaler-a-box-s-enrolment-code-set-patch-secret-switch-enrol.json"
SCALE = G + "scaler-a-box-started-patch-statefulset-scale-box.json"
RESTART = G + "restart-worker-a-box-s-pod-restarted-delete-pod-box-0.json"
NUDGE = G + "scaler-a-waiting-box-nudged-patch-pod-box-0.json"
NEXT_IMAGE = G + "provisioner-a-box-moved-to-the-next-image-patch-statefulset-box.json"
LOGIN = G + "egress-lists-a-box-s-proxy-login-written-patch-secret-switch-proxy-login.json"
CORDON = G + "drain-worker-an-agents-node-cordoned-patch-node-contract-agents-node-1.json"
EVICT = G + "drain-worker-a-box-evicted-post-pod-eviction-box-0.json"
ROOM = G + "drain-worker-a-placeholder-made-post-pod-drain-room-contract1.json"
RETRY_MAP = G + "provisioner-a-migration-retry-s-box-takes-over-its-machine-put-secret-box-map.json"
_SH = G + "provisioner-a-"
SH_POOL = _SH + "warm-pool-box-the-lists-past-their-base-post-secret-pool-map-1.json"
SH_POOL_PUT = _SH + "warm-pool-box-the-lists-past-their-base-put-secret-pool-map-1.json"
SH_MAP = _SH + "box-made-the-lists-past-their-base-post-secret-box-map-1.json"
SH_MAP_PUT = _SH + "pool-box-bound-the-lists-past-their-base-put-secret-box-map-1.json"
SH_OWNERS = _SH + "box-made-the-lists-past-their-base-post-secret-box-owners-1.json"
SH_OWNERS_PUT = _SH + "pool-box-bound-the-lists-past-their-base-put-secret-box-owners-1.json"
SH_REMOVALS_PUT = (
    _SH + "second-box-named-for-removal-the-lists-past-their-base-put-secret-box-removals-1.json"
)
SH_REAP = (
    G
    + "reaper-an-unclaimed-pool-box-in-a-later-shard-its-namespace-deleted-delete-namespace-box-namespace.json"
)
SH_REMOVE = (
    G
    + "remover-a-box-listed-in-a-later-shard-its-namespace-deleted-delete-namespace-box-namespace.json"
)
EGRESS_PUT = (
    G
    + "provisioner-a-box-s-out-of-date-agent-egress-brought-up-to-date-put-networkpolicy-agent-egress.json"
)

P1, P2, P3C, P3N = (
    "switch-v0-p1-namespaces",
    "switch-v0-p2-box-objects",
    "switch-v0-p3-configmaps",
    "switch-v0-p3-networkpolicies",
)
P3Q, P3S, P4 = "switch-v0-p3-quota-disks-account", "switch-v0-p3-secrets", "switch-v0-p4-box-pod"
P5, P5P, P5O = "switch-v0-p5-box-map", "switch-v0-p5-pool-map", "switch-v0-p5-box-owners"
# A list's next shard made (`list_shards`): what it holds when it's made. The rules for writing to it are its list's.
P5S = "switch-v0-p5-list-shards"
ADD_ONLY, REAPER, REMOVER = (
    "switch-pool-lists-add-only",
    "switch-reaper-deletes-unclaimed-pool-boxes",
    "switch-remover-deletes-listed-boxes",
)
IDENTITY, P6, P7, P8 = (
    "switch-box-namespace-identity",
    "switch-v0-p6-provisioner-catch-all",
    "switch-v0-p7-box-writes",
    "switch-v0-p8-box-watch-binding",
)
# The migration copy runner's samples (`_migration_copy`), and its policies (napoleon's, from the runner's spec).
_M = G + "migration-runner-the-copy-"
M_BASELINE = _M + "patch-namespace-box-namespace.json"
M_RESTRICTED = _M + "patch-namespace-box-namespace-2.json"
M_EGRESS_DEL = _M + "delete-networkpolicy-agent-egress.json"
M_EGRESS_POST = _M + "post-networkpolicy-agent-egress.json"
M_CONTENT = (
    _M + "post-volumesnapshotcontent-migration-copy-00000006-0000-4000-8000-000000000006.json"
)
M_SNAPSHOT = _M + "post-volumesnapshot-migration-copy.json"
M_CLAIM = _M + "post-persistentvolumeclaim-migration-source.json"
M_CLAIM_DEL = _M + "delete-persistentvolumeclaim-migration-source.json"
M_CONFIGMAP = _M + "post-configmap-migration-manifest.json"
M_JOB = _M + "post-job-migration-copy.json"
M_POD = G + "job-controller-the-migration-copy-pod-post-pod-migration-copy-contract.json"
M_POD_DEL = _M + "delete-pod-migration-copy-contract.json"
M1 = "switch-migration-m1-namespace-window"
M1B = "switch-migration-m1b-window-is-the-runners"
M2 = "switch-migration-m2-runner-objects"
M2B = "switch-migration-m2b-window-network"
M3 = "switch-migration-m3-snapshot-import"
M6 = "switch-migration-m6-copy-pod"
M7 = "switch-migration-m7-no-scale-in-window"
M8 = "switch-migration-m8-runner-stays-in-box-namespaces"
GVISOR, CORDON_ONLY = "switch-gvisor-class-scope", "switch-operator-cordon-only"
EVICT_ONLY, PLACEHOLDER = "switch-operator-evict-boxes-only", "switch-operator-placeholder-shape"
# The scaler's nudge (`starter_nudge.py`): on box-0, in a box namespace, one annotation set to a time, nothing else.
NUDGE_ONLY = "switch-scaler-nudge-only"
# The box update (`box_image_update.py`): on the box StatefulSet in a box namespace, only its containers' images, only
# to a digest the policy itself lists.
IMAGE_ONLY = "switch-operator-box-image-only"
_IMAGE_FIELDS = "the operator may change only the box's container images"
_IMAGE_LISTED = "a box image must be a digest the policy lists"
_IMAGE_WHERE = "the operator may update only the box StatefulSet in a box namespace"


def _window(value: str) -> Callable[[dict], None]:
    """The box namespace in the sample's setup with its `enforce` label at `value`: `restricted` is outside the
    copy window, `baseline` inside it."""

    def apply(s: dict) -> None:
        ns = parse_path(s["request"]["path"]).namespace or parse_path(s["request"]["path"]).name
        _setup(s, f"/namespaces/{ns}")["metadata"]["labels"][
            "pod-security.kubernetes.io/enforce"
        ] = value

    return apply


def _labels_patch(labels: dict[str, str]) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        _body(s)["metadata"]["labels"] = labels

    return apply


def _pod_container(s: dict, name: str) -> dict:
    return next(c for c in _body(s)["spec"]["containers"] if c["name"] == name)


def _then(*changes: Callable[[dict], None]) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        for change in changes:
            change(s)

    return apply


def _elsewhere(namespace: str) -> Callable[[dict], None]:
    """The runner's request moved to a namespace that isn't a box's (it exists, as in any cluster)."""

    def apply(s: dict) -> None:
        target = parse_path(s["request"]["path"])
        query = s["request"]["path"].partition("?")[2]
        if target.resource == "namespaces":
            path = f"/api/v1/namespaces/{namespace}"
        else:
            path = Target(
                target.group, target.resource, "", namespace, "", target.version
            ).item.rstrip("/")
        s["request"]["path"] = path + (f"?{query}" if query else "")
        body = s["request"].get("body") or {}
        if body.get("metadata", {}).get("namespace"):
            body["metadata"]["namespace"] = namespace
        s["setup"] = [{"path": f"/api/v1/namespaces/{namespace}", "object": _ns_obj(namespace)}]

    return apply


def _delete_other_claim(s: dict) -> None:
    s["request"]["path"] = s["request"]["path"].replace("/migration-source", "/data-agents")


def _added_volume(s: dict) -> None:
    spec = _body(s)["spec"]
    spec["volumes"].append({"name": "host", "hostPath": {"path": "/"}})
    _pod_container(s, "read")["volumeMounts"].append(
        {"name": "host", "mountPath": "/host", "readOnly": True}
    )


def _delete_the_box_pod(s: dict) -> None:
    """The runner deleting the box's own pod: it exists (in the setup), so the delete reaches admission."""
    namespace = parse_path(s["request"]["path"]).namespace
    s["request"]["path"] = s["request"]["path"].replace("migration-copy-contract", "box-0")
    _add_setup(s, f"/api/v1/namespaces/{namespace}/pods/box-0", _box_pod(namespace))


def _another_machines_content(s: dict) -> None:
    _body(s)["spec"]["source"]["volumeSnapshotContentName"] = (
        "migration-copy-00000007-0000-4000-8000-000000000007"
    )


def _re_map_of_a_live_entry(s: dict) -> None:
    """The retry's re-map, but the machine's old box was never retired: no `box-removals` entry for it."""
    removals = next(
        o["object"] for o in s["setup"] if o["path"].endswith(f"/secrets/{REMOVALS_SECRET}")
    )
    removals["data"].pop(user_namespace(_keyed(9)))


def _re_map_onto(namespace: str) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        _body(s)["data"][_machine(9)] = base64.b64encode(namespace.encode()).decode()

    return apply


def _re_map_a_second_entry(s: dict) -> None:
    _body(s)["data"][_machine(15)] = base64.b64encode(box_namespace(_keyed(10)).encode()).decode()


def _set(path: tuple[str, ...], value: Any) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        node = _body(s)
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return apply


def _pod_set(key: str, value: Any) -> Callable[[dict], None]:
    return lambda s: _tmpl(s).__setitem__(key, value)


def _room_set(key: str, value: Any) -> Callable[[dict], None]:
    return lambda s: _body(s)["spec"].__setitem__(key, value)


def _room_container(key: str, value: Any) -> Callable[[dict], None]:
    return lambda s: _body(s)["spec"]["containers"][0].__setitem__(key, value)


def _name_out_of_form(s: dict) -> None:
    """A valid Kubernetes name, so only the policy can refuse it: a box namespace's shape with a "g" for its last
    hex digit."""
    name = "agents-box-k1-0123456789abcdeg"
    meta = _body(s)["metadata"]
    meta["name"] = name
    meta["labels"]["switch.dev/box"] = name.removeprefix("agents-")


def _label(key: str, value: str | None) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        labels = _body(s)["metadata"].setdefault("labels", {})
        if value is None:
            labels.pop(key)
        else:
            labels[key] = value

    return apply


def _starter_command(s: dict) -> None:
    _tmpl(s)["initContainers"][0]["command"][-1] += "; true"


def _agents_memory(s: dict) -> None:
    res = _container(s, "agents")["resources"]
    res["requests"]["memory"] = res["limits"]["memory"] = "12000Mi"


def _controller_mounts_agents_disk(s: dict) -> None:
    _container(s, "controller")["volumeMounts"].append(
        {"name": "data-agents", "mountPath": "/data/agents-too"}
    )


def _egress_port(s: dict) -> None:
    _body(s)["spec"]["egress"][0]["ports"][0]["port"] = 3129


def _before_proxy(s: dict) -> list[dict]:
    """The sample's agent-egress in its other template, from before Core went through the proxy (DNS, Core's
    ranges on 443, the proxy), set in place; its rules."""
    _body(s)["spec"] = box_operator._before_core_through_proxy_egress(_body(s), operator_config())[
        "spec"
    ]
    return _body(s)["spec"]["egress"]


def _egress_mixed(s: dict) -> None:
    """Neither of agent-egress's two shapes: the older template (DNS, Core, squid) with DNS dropped, which isn't
    today's squid-only template either, since it still reaches Core directly."""
    rules = _before_proxy(s)
    _body(s)["spec"]["egress"] = [rules[1], rules[2]]


def _egress_extra_rule(s: dict) -> None:
    """Today's rule with one rule more (another address, another port)."""
    _body(s)["spec"]["egress"].append(
        {"to": [{"ipBlock": {"cidr": "192.0.2.0/28"}}], "ports": [{"protocol": "TCP", "port": 22}]}
    )


def _core_range(cidr: str) -> Callable[[dict], None]:
    """The older template, with its direct route to Core (egress rule 1) to `cidr` in place of the configured
    range."""

    def apply(s: dict) -> None:
        _before_proxy(s)[1]["to"] = [{"ipBlock": {"cidr": cidr}}]

    return apply


def _named(name: str) -> Callable[[dict], None]:
    return lambda s: _body(s)["metadata"].__setitem__("name", name)


def _in_a_later_owners_shard(name: str) -> Callable[[dict], None]:
    """The reap aimed at `name`, whose owner is listed in `box-owners-1` only."""

    def apply(s: dict) -> None:
        s["setup"].append({"path": f"/api/v1/namespaces/{name}", "object": _ns_obj(name)})
        s["setup"].append(
            {
                "path": f"/api/v1/namespaces/{HOME}/secrets/box-owners-1",
                "object": _strip(_list_secret("box-owners-1", {name: _keyed(9)})),
            }
        )
        _to(s, "DELETE", f"/api/v1/namespaces/{name}")

    return apply


def _in_a_later_box_map_shard(name: str) -> Callable[[dict], None]:
    """The reap aimed at `name`, a person's box listed in `box-map-1` only."""

    def apply(s: dict) -> None:
        s["setup"].append({"path": f"/api/v1/namespaces/{name}", "object": _ns_obj(name)})
        s["setup"].append(
            {
                "path": f"/api/v1/namespaces/{HOME}/secrets/box-map-1",
                "object": _strip(_list_secret("box-map-1", {_machine(9): name})),
            }
        )
        _to(s, "DELETE", f"/api/v1/namespaces/{name}")

    return apply


def _meta(key: str, value: Any) -> Callable[[dict], None]:
    return lambda s: _body(s)["metadata"].__setitem__(key, value)


def _an_id_the_base_holds(s: dict, base: str) -> tuple[str, str]:
    (found,) = [m["object"] for m in s["setup"] if m["path"].endswith(f"/secrets/{base}")]
    key, value = next(iter(found["data"].items()))
    return key, value


def _made_with_an_id_the_base_holds(base: str) -> Callable[[dict], None]:
    """A new shard whose one entry is an id the list's base already holds."""

    def apply(s: dict) -> None:
        key, value = _an_id_the_base_holds(s, base)
        _body(s)["data"] = {key: value}

    return apply


def _given_an_id_the_base_holds(base: str) -> Callable[[dict], None]:
    """A shard's write adding an id the list's base already holds."""

    def apply(s: dict) -> None:
        key, value = _an_id_the_base_holds(s, base)
        _body(s)["data"][key] = value

    return apply


#: A Secret the cluster fills with a service account's token: what a shard must never be, made or later.
_TOKEN_TYPE = "kubernetes.io/service-account-token"
_TOKEN_ANNOTATION = {"kubernetes.io/service-account.name": "switch-hosted-provisioner"}


def _as_a_token(s: dict) -> None:
    """A shard made as a service account's token Secret, naming the account the cluster would fill it for."""
    _set(("type",), _TOKEN_TYPE)(s)
    _meta("annotations", dict(_TOKEN_ANNOTATION))(s)


_OWNER = [{"apiVersion": "v1", "kind": "ConfigMap", "name": "contract", "uid": "contract-uid"}]
_FINALIZER = ["example.com/hold"]


def _reap(name: str, in_owners: bool) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        s["setup"].append({"path": f"/api/v1/namespaces/{name}", "object": _ns_obj(name)})
        if in_owners:
            owners = _setup(s, "/secrets/box-owners")
            owners["data"][name] = base64.b64encode(_keyed(9).encode()).decode()
        _to(s, "DELETE", f"/api/v1/namespaces/{name}")

    return apply


def _remove(name: str, listed: bool) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        s["setup"].append({"path": f"/api/v1/namespaces/{name}", "object": _ns_obj(name)})
        if listed:
            removals = _setup(s, "/secrets/box-removals")
            removals["data"][name] = base64.b64encode(_machine(9).encode()).decode()
        _to(s, "DELETE", f"/api/v1/namespaces/{name}")

    return apply


def _node(change: Callable[[dict], None]) -> Callable[[dict], None]:
    return lambda s: change(_setup(s, "/nodes/contract-agents-node-1"))


def _evict_other_pod(s: dict) -> None:
    ns = parse_path(s["request"]["path"]).namespace
    pod = copy.deepcopy(_setup(s, f"/namespaces/{ns}/pods/box-0"))
    pod["metadata"]["name"] = "box-1"
    s["setup"].append({"path": f"/api/v1/namespaces/{ns}/pods/box-1", "object": pod})
    body = copy.deepcopy(_body(s))
    body["metadata"]["name"] = "box-1"
    _to(s, "POST", f"/api/v1/namespaces/{ns}/pods/box-1/eviction", body)


def _evict_outside_a_box_namespace(s: dict) -> None:
    """The drain worker's eviction, aimed at a pod named box-0 in a namespace that isn't a box's. RBAC lets it
    through (the eviction grant is by pod name, in any namespace), so only the policy can refuse it. The pod is a
    plain one: a box pod's gVisor class is refused outside the box namespaces."""
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "box-0", "namespace": "contract-plain"},
        "spec": {"containers": [{"name": "c", "image": IMAGE["pause"]}]},
    }
    s["setup"] = [
        {"path": "/api/v1/namespaces/contract-plain", "object": _ns_obj("contract-plain")},
        {"path": "/api/v1/namespaces/contract-plain/pods/box-0", "object": pod},
    ]
    body = copy.deepcopy(_body(s))
    body["metadata"]["namespace"] = "contract-plain"
    _to(s, "POST", "/api/v1/namespaces/contract-plain/pods/box-0/eviction", body)


def _patch_tmpl(s: dict) -> dict:
    return _body(s)["spec"]["template"]["spec"]


def _patch_container(s: dict, index: int = 0) -> dict:
    return _patch_tmpl(s)["containers"][index]


def _mount_existing_volume_again(s: dict) -> None:
    """A mount of one of the box's own volumes at a new path: valid Kubernetes, but not an image change."""
    container = _patch_container(s)
    existing = container["volumeMounts"][0]["name"]
    container["volumeMounts"].append({"name": existing, "mountPath": "/extra"})


def _add_a_volume(s: dict) -> None:
    """The box's volumes, kept, plus one more: a merge patch replaces the list whole, so it carries them all."""
    box = _setup(s, "/statefulsets/box")
    volumes = copy.deepcopy(box["spec"]["template"]["spec"]["volumes"])
    _patch_tmpl(s)["volumes"] = [*volumes, {"name": "extra", "emptyDir": {}}]


def _image_everywhere(image: str) -> Callable[[dict], None]:
    def apply(s: dict) -> None:
        for key in ("containers", "initContainers"):
            for container in _patch_tmpl(s).get(key) or []:
                container["image"] = image

    return apply


def _update_another_statefulset(s: dict) -> None:
    ns = parse_path(s["request"]["path"]).namespace
    sts = copy.deepcopy(_setup(s, f"/namespaces/{ns}/statefulsets/box"))
    sts["metadata"]["name"] = "other"
    s["setup"].append({"path": f"/apis/apps/v1/namespaces/{ns}/statefulsets/other", "object": sts})
    s["request"]["path"] = s["request"]["path"].replace("/statefulsets/box", "/statefulsets/other")


def _nudge_annotation(key: str, value: str) -> Callable[[dict], None]:
    return lambda s: _body(s)["metadata"]["annotations"].__setitem__(key, value)


def _nudge_other_pod(s: dict) -> None:
    ns = parse_path(s["request"]["path"]).namespace
    pod = copy.deepcopy(_setup(s, f"/namespaces/{ns}/pods/box-0"))
    pod["metadata"]["name"] = "box-1"
    s["setup"].append({"path": f"/api/v1/namespaces/{ns}/pods/box-1", "object": pod})
    s["request"]["path"] = s["request"]["path"].replace("/pods/box-0", "/pods/box-1")


def _ephemeral_container(s: dict) -> None:
    """The controller's identity asking for an ephemeral container on box-0: a debug shell into a person's box. Its
    nudge right is a patch on the pod itself, never on the `ephemeralcontainers` subresource, so RBAC refuses it."""
    ns = parse_path(s["request"]["path"]).namespace
    _to(
        s,
        "PATCH",
        f"/api/v1/namespaces/{ns}/pods/box-0/ephemeralcontainers",
        {
            "spec": {
                "ephemeralContainers": [
                    {"name": "debug", "image": IMAGE["pause"], "targetContainerName": "agents"}
                ]
            }
        },
    )


def _nudge_outside_a_box_namespace(s: dict) -> None:
    """The scaler's nudge, aimed at a pod named box-0 in a namespace that isn't a box's. The nudge right exists only
    through each box namespace's own RoleBinding, so RBAC refuses it before admission; the fence's namespace rule
    stays as a second line should a wider grant ever appear."""
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "box-0", "namespace": "contract-plain"},
        "spec": {"containers": [{"name": "c", "image": IMAGE["pause"]}]},
    }
    s["setup"] = [
        {"path": "/api/v1/namespaces/contract-plain", "object": _ns_obj("contract-plain")},
        {"path": "/api/v1/namespaces/contract-plain/pods/box-0", "object": pod},
    ]
    s["request"]["path"] = "/api/v1/namespaces/contract-plain/pods/box-0"


def _scale_elsewhere(s: dict) -> None:
    """The scaler's start, aimed at a StatefulSet named box in a namespace that isn't a box's."""
    ns = parse_path(s["request"]["path"]).namespace
    sts = copy.deepcopy(_setup(s, f"/namespaces/{ns}/statefulsets/box"))
    sts["metadata"]["namespace"] = "contract-plain"
    s["setup"] = [
        {"path": "/api/v1/namespaces/contract-plain", "object": _ns_obj("contract-plain")},
        {"path": "/apis/apps/v1/namespaces/contract-plain/statefulsets/box", "object": sts},
    ]
    s["request"]["path"] = s["request"]["path"].replace(
        f"/namespaces/{ns}/", "/namespaces/contract-plain/"
    )


def _configmap_elsewhere(s: dict) -> None:
    body = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "contract-extra", "namespace": HOME},
            "data": {"managed-settings.json": "{}"}}  # fmt: skip
    _to(s, "POST", f"/api/v1/namespaces/{HOME}/configmaps", body)


def _template_configmap(s: dict) -> None:
    body = _body(s)
    body["metadata"]["name"] = "contract-extra"
    body["data"] = {"managed-settings.json": "{}"}


def _bind_role(name: str) -> Callable[[dict], None]:
    return _set(("roleRef", "name"), name)


BAD: list[Bad] = [
    # P1: the namespaces the provisioner makes.
    Bad("p1-an-update", NS, _ns_update(lambda o: o["metadata"]["labels"].__setitem__("x", "y"), admin=False), rbac=True),
    Bad("p1-a-name-out-of-form", NS, _name_out_of_form, (P1,), "a box namespace is agents-user-k1-<16 hex> or agents-box-k1-<16 hex>"),
    Bad("p1-a-template-label-missing", NS, _label("app.kubernetes.io/part-of", None), (P1,), "the five template labels"),
    Bad("p1-an-extra-label", NS, _label("example.com/extra", "x"), (P1,), "no labels beyond the template's"),
    Bad("p1-a-machine-id-out-of-form", NS, _set(("metadata", "annotations", "switch.dev/machine-id"), "not-a-uuid"), (P1,), "exactly one annotation, switch.dev/machine-id, a UUID"),
    Bad("p1-a-finalizer", NS, _set(("metadata", "finalizers"), ["example.com/hold"]), (P1,), "no owners or finalizers"),
    # P2: the objects in a box namespace.
    Bad("p2-a-delete", CA, lambda s: _to(s, "DELETE", s["request"]["path"] + "/switch-ca"), rbac=True),
    Bad("p2-an-unlabelled-namespace", CA, _unlabel_namespace, (P2,), "only in a labelled box namespace"),
    Bad("p2-an-object-not-in-the-template", CA, _template_configmap, (P2,), "only the template's objects, by kind and name"),
    Bad("p2-a-finalizer", CA, _set(("metadata", "finalizers"), ["example.com/hold"]), (P2,), "no owners, and no finalizers except"),
    # P3: each object's content.
    Bad("p3-configmap-an-extra-key", CA, _set(("data", "extra"), "x"), (P3C,), "switch-ca holds ca.crt only"),
    Bad("p3-configmap-binary-data", CA, _set(("binaryData",), {"x": "eA=="}), (P3C,), "no binary data"),
    Bad("p3-networkpolicy-ingress-allowed", DENY, _set(("spec", "ingress"), [{}]), (P3N,), "both policies select every pod and allow nothing in"),
    Bad("p3-networkpolicy-deny-lets-egress-out", DENY, _set(("spec", "policyTypes"), ["Ingress"]), (P3N,), "default-deny must deny everything, in and out"),
    Bad("p3-networkpolicy-egress-to-another-port", EGRESS, _egress_port, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-core-another-range", EGRESS, _core_range("198.51.100.0/28"), (P3N,), "agent-egress must be exactly one of its two templates"),
    # Bringing an existing box's agent-egress up to date is held to the same shape as making it, and never runs
    # inside a migration's copy window (the runner's rule then).
    Bad("p3-networkpolicy-update-to-another-range", EGRESS_PUT, _core_range("198.51.100.0/28"), (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-update-to-another-port", EGRESS_PUT, _egress_port, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("m2b-egress-updated-inside-the-window", EGRESS_PUT, _window("baseline"), (M2B,), "inside the copy window, only the migration runner may put agent-egress back"),
    # Exactly one of agent-egress's shapes, field by field, made or updated: never a mix of the two, a rule more,
    # or a wider range.
    Bad("p3-networkpolicy-mixed-shape", EGRESS, _egress_mixed, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-update-to-a-mixed-shape", EGRESS_PUT, _egress_mixed, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-a-rule-more", EGRESS, _egress_extra_rule, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-update-with-a-rule-more", EGRESS_PUT, _egress_extra_rule, (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-update-to-a-wider-range", EGRESS_PUT, _core_range("192.0.2.0/24"), (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-networkpolicy-core-a-wider-range", EGRESS, _core_range("192.0.2.0/24"), (P3N,), "agent-egress must be exactly one of its two templates"),
    Bad("p3-quota-pods-allowed", QUOTA, _set(("spec", "hard"), {"pods": "1"}), (P3Q,), "the quota is the template's"),
    Bad("p3-disk-another-class", PVC, _set(("spec", "storageClassName"), "gp2"), (P3Q,), "a disk is gp3, ReadWriteOnce"),
    Bad("p3-account-mounts-its-token", SA, _set(("automountServiceAccountToken",), True), (P3Q,), "the box's account mounts no token"),
    Bad("p3-secret-not-opaque", ENROL, _set(("type",), "example.com/custom"), (P3S,), "Opaque Secrets only"),
    Bad("p3-secret-made-with-data", ENROL, lambda s: _secret_data(s, "code", "contract-code"), (P3S,), "switch-enrol and switch-proxy-login are made empty"),
    # P4: the box's StatefulSet.
    Bad("p4-made-running", STS, _set(("spec", "replicas"), 1), (P4,), "the box is made stopped (replicas 0)"),
    Bad("p4-another-service-name", STS, _set(("spec", "serviceName"), "other"), (P4,), "the template's selector and labels"),
    Bad("p4-not-gvisor", STS, _pod_set("runtimeClassName", "runc"), (P4,), "gVisor, the box account"),
    Bad("p4-host-network", STS, _pod_set("hostNetwork", True), (P4,), "no host access"),
    Bad("p4-starter-another-command", STS, _starter_command, (P4,), "at most one init container, the starter"),
    Bad("p4-another-zone", STS, lambda s: _tmpl(s)["nodeSelector"].__setitem__("topology.kubernetes.io/zone", "xx-example-9z"), (P4,), "agents machines in an allowed zone only"),
    Bad("p4-root-allowed", STS, lambda s: _tmpl(s)["securityContext"].__setitem__("runAsNonRoot", False), (P4,), "non-root, the default seccomp profile"),
    Bad("p4-a-container-renamed", STS, lambda s: _container(s, "agents").__setitem__("name", "agents2"), (P4,), "exactly two containers, controller and agents"),
    Bad("p4-not-a-tier", STS, _agents_memory, (P4,), "a new box is exactly one tier"),
    Bad("p4-an-image-not-allowed", STS, lambda s: _container(s, "controller").__setitem__("image", IMAGE["box_previous_3"]), (P4,), "allowed images only, pinned by digest"),
    Bad("p4-a-writable-root", STS, lambda s: _container(s, "agents")["securityContext"].__setitem__("readOnlyRootFilesystem", False), (P4,), "fixed users"),
    Bad("p4-privilege-escalation", STS, lambda s: _container(s, "agents")["securityContext"].__setitem__("allowPrivilegeEscalation", True), (P4,), "fixed users"),
    Bad("p4-a-capability-added", STS, lambda s: _container(s, "agents")["securityContext"]["capabilities"].__setitem__("add", ["NET_ADMIN"]), (P4,), "fixed users"),
    Bad("p4-privileged", STS, lambda s: _container(s, "agents")["securityContext"].update({"privileged": True, "allowPrivilegeEscalation": True}), (P4,), "fixed users"),
    Bad("p4-another-controller-command", STS, lambda s: _container(s, "controller")["args"].append("--extra"), (P4,), "the template's commands only"),
    Bad("p4-env-from-a-configmap", STS, lambda s: _container(s, "agents").__setitem__("envFrom", [{"configMapRef": {"name": "switch-ca"}}]), (P4,), "Secrets reach the containers only as the box's proxy login"),
    Bad("p4-the-agents-disk-in-the-controller", STS, _controller_mounts_agents_disk, (P4,), "the controller's disk only in controller"),
    Bad("p4-an-extra-volume", STS, lambda s: _tmpl(s)["volumes"].append({"name": "extra", "emptyDir": {}}), (P4,), "only the template's seven volumes"),
    # P5: the add-only lists.
    Bad("p5-box-map-deleted", BOX_MAP, lambda s: _to(s, "DELETE", s["request"]["path"]), rbac=True),
    Bad("p5-box-map-entry-removed", BOX_MAP, _drop_old_entry, (P5,), "an existing box map entry may never change or go"),
    Bad("p5-box-map-entry-out-of-form", BOX_MAP, lambda s: _secret_data(s, "not-a-uuid", box_namespace(_keyed(8))), (P5,), "a new entry is a machine id (UUID) to a box namespace"),
    Bad("p5-box-map-label-changed", BOX_MAP, _label("example.com/extra", "x"), (P5,), "the box map's labels, annotations and mutability"),
    Bad("p5-pool-map-deleted", POOL_MAP, lambda s: _to(s, "DELETE", s["request"]["path"]), rbac=True),
    Bad("p5-pool-map-entry-removed", POOL_MAP, _drop_old_entry, (P5P, ADD_ONLY), "an existing pool-map entry may never change or go"),
    Bad("p5-pool-map-entry-out-of-form", POOL_MAP, lambda s: _secret_data(s, _machine(8), user_namespace(_keyed(8))), (P5P,), "a new entry is a pool box id (UUID) to its box-keyed namespace"),
    Bad("p5-pool-map-label-changed", POOL_MAP, _label("example.com/extra", "x"), (P5P,), "the pool-map's labels, annotations and mutability"),
    Bad("p5-box-owners-deleted", OWNERS, lambda s: _to(s, "DELETE", s["request"]["path"]), rbac=True),
    Bad("p5-box-owners-entry-removed", OWNERS, _drop_old_entry, (P5O, ADD_ONLY), "an existing box-owners entry may never change or go"),
    Bad("p5-box-owners-entry-out-of-form", OWNERS, lambda s: _secret_data(s, box_namespace(_keyed(8)), "not-a-keyed-id"), (P5O,), "a new entry is a box-keyed namespace to its owner's keyed id"),
    Bad("p5-box-owners-label-changed", OWNERS, _label("example.com/extra", "x"), (P5O,), "the box-owners's labels, annotations and mutability"),
    Bad("p5-box-map-entry-value-changed", BOX_MAP, _change_old_entry(box_namespace(_keyed(10))), (P5,), "an existing box map entry may never change or go"),
    Bad("p5-re-map-of-a-live-entry", RETRY_MAP, _re_map_of_a_live_entry, (P5,), "an existing box map entry may change only from a namespace in box-removals"),
    Bad("p5-re-map-onto-a-retired-name", RETRY_MAP, _re_map_onto(box_namespace(_keyed(12))), (P5,), "a re-mapped entry's new namespace is in neither the box map nor box-removals"),
    Bad("p5-re-map-onto-a-name-in-the-map", RETRY_MAP, _re_map_onto(box_namespace(_keyed(15))), (P5,), "a re-mapped entry's new namespace is in neither the box map nor box-removals"),
    Bad("p5-re-map-of-a-second-entry", RETRY_MAP, _re_map_a_second_entry, (P5,), "a re-map changes exactly one entry"),
    Bad("p5-pool-map-entry-value-changed", POOL_MAP, _change_old_entry(box_namespace(_keyed(10))), (P5P, ADD_ONLY), "an existing pool-map entry may never change or go"),
    Bad("p5-box-owners-entry-value-changed", OWNERS, _change_old_entry(_keyed(10)), (P5O, ADD_ONLY), "an existing box-owners entry may never change or go"),
    Bad("add-only-a-removal-entry-value-changed", REMOVALS, _change_old_entry(_machine(10)), (ADD_ONLY,), "an entry in pool-map, box-owners or box-removals never changes or goes"),
    Bad("add-only-a-removal-entry-removed", REMOVALS, _drop_old_entry, (ADD_ONLY,), "an entry in pool-map, box-owners or box-removals never changes or goes"),
    # The reaper and the remover: one namespace delete each.
    # The lists' later shards (`list_shards`): each is held to its list's rules, a new one is made with its first
    # entry only, and only the fifteen names of each list's shards may be made at all.
    Bad("p6-a-shard-past-the-last", SH_POOL, _named("pool-map-16"), (P6,), "the provisioner may only create a box's objects"),
    Bad("p6-a-shard-named-out-of-form", SH_POOL, _named("pool-map-01"), (P6,), "the provisioner may only create a box's objects"),
    Bad("p6-another-secret-in-the-home-namespace", SH_POOL, _named("contract-other"), (P6,), "the provisioner may only create a box's objects"),
    Bad("p5s-a-shard-made-with-two-entries", SH_POOL, lambda s: _secret_data(s, _machine(4), box_namespace(_keyed(4 + 32))), (P5S,), "a new list shard is made with its first entry only"),
    Bad("p5s-a-shard-made-empty", SH_POOL, lambda s: _body(s).__setitem__("data", {}), (P5S,), "a new list shard is made with its first entry only"),
    Bad("p5s-a-shard-made-unlabelled", SH_POOL, _set(("metadata", "labels"), {}), (P5S,), "a new list shard is Opaque, labelled as the lists are, and mutable"),
    Bad("p5s-a-shard-made-immutable", SH_POOL, _set(("immutable",), True), (P5S,), "a new list shard is Opaque, labelled as the lists are, and mutable"),
    Bad("p5s-a-pool-map-shard-made-with-an-entry-out-of-form", SH_POOL, lambda s: _body(s).__setitem__("data", {_machine(8): base64.b64encode(user_namespace(_keyed(8)).encode()).decode()}), (P5S,), "a new entry is a pool box id (UUID) to its box-keyed namespace"),
    Bad("p5s-a-box-map-shard-made-with-an-entry-out-of-form", SH_MAP, lambda s: _body(s).__setitem__("data", {"not-a-uuid": base64.b64encode(box_namespace(_keyed(8)).encode()).decode()}), (P5S,), "a new entry is a machine id (UUID) to a box namespace"),
    Bad("p5s-a-box-owners-shard-made-with-an-entry-out-of-form", SH_OWNERS, lambda s: _body(s).__setitem__("data", {box_namespace(_keyed(8)): base64.b64encode(b"not-a-keyed-id").decode()}), (P5S,), "a new entry is a box-keyed namespace to its owner's keyed id"),
    Bad("p5-pool-map-shard-deleted", SH_POOL_PUT, lambda s: _to(s, "DELETE", s["request"]["path"]), rbac=True),
    Bad("p5-pool-map-shard-entry-removed", SH_POOL_PUT, _drop_old_entry, (P5P, ADD_ONLY), "an existing pool-map entry may never change or go"),
    Bad("p5-pool-map-shard-entry-value-changed", SH_POOL_PUT, _change_old_entry(box_namespace(_keyed(10))), (P5P, ADD_ONLY), "an existing pool-map entry may never change or go"),
    Bad("p5-pool-map-shard-entry-out-of-form", SH_POOL_PUT, lambda s: _secret_data(s, _machine(4), user_namespace(_keyed(4))), (P5P,), "a new entry is a pool box id (UUID) to its box-keyed namespace"),
    Bad("p5-pool-map-shard-label-changed", SH_POOL_PUT, _label("example.com/extra", "x"), (P5P,), "the pool-map's labels, annotations and mutability"),
    Bad("p5-box-map-shard-entry-removed", SH_MAP_PUT, _drop_old_entry, (P5,), "an existing box map entry may never change or go"),
    Bad("p5-box-map-shard-entry-value-changed", SH_MAP_PUT, _change_old_entry(box_namespace(_keyed(4))), (P5,), "an existing box map entry may never change or go"),
    Bad("p5-box-owners-shard-entry-removed", SH_OWNERS_PUT, _drop_old_entry, (P5O, ADD_ONLY), "an existing box-owners entry may never change or go"),
    Bad("p5-box-owners-shard-entry-value-changed", SH_OWNERS_PUT, _change_old_entry(_keyed(4)), (P5O, ADD_ONLY), "an existing box-owners entry may never change or go"),
    Bad("add-only-a-removal-shard-entry-value-changed", SH_REMOVALS_PUT, _change_old_entry(_machine(4)), (ADD_ONLY,), "an entry in pool-map, box-owners or box-removals never changes or goes"),
    Bad("add-only-a-removal-shard-entry-removed", SH_REMOVALS_PUT, _drop_old_entry, (ADD_ONLY,), "an entry in pool-map, box-owners or box-removals never changes or goes"),
    # A shard is never a Secret the cluster acts on (a service account's token, filled in for whoever may read it),
    # never owned or held by anything, is made only after the one before it, and never holds an id another holds.
    Bad("p5s-a-shard-made-as-a-service-account-token", SH_POOL, _set(("type",), _TOKEN_TYPE), (P5S,), "a new list shard is Opaque, labelled as the lists are, and mutable"),
    Bad("p5s-a-shard-made-as-a-token-for-an-account", SH_POOL, _as_a_token, (P5S,), "a new list shard is Opaque, labelled as the lists are, and mutable"),
    Bad("p5s-a-shard-made-with-a-service-account-annotation", SH_POOL, _meta("annotations", dict(_TOKEN_ANNOTATION)), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-made-with-another-annotation", SH_POOL, _meta("annotations", {"example.com/note": "x"}), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-made-with-an-owner", SH_POOL, _meta("ownerReferences", _OWNER), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-made-with-a-finalizer", SH_POOL, _meta("finalizers", _FINALIZER), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-made-before-the-one-before-it", SH_POOL, _named("pool-map-2"), (P5S,), "a list shard is made only after the one before it"),
    Bad("p5s-a-shard-made-with-an-id-the-base-holds", SH_POOL, _made_with_an_id_the_base_holds("pool-map"), (P5S,), "an id is held in one shard of its list only"),
    Bad("p5s-a-shard-given-an-owner", SH_POOL_PUT, _meta("ownerReferences", _OWNER), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-given-a-finalizer", SH_POOL_PUT, _meta("finalizers", _FINALIZER), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-shard-given-an-id-the-base-holds", SH_POOL_PUT, _given_an_id_the_base_holds("pool-map"), (P5S,), "an id is held in one shard of its list only"),
    # One rule for every list's later shards, whichever list: never an annotation, made or later.
    Bad("p5s-a-box-map-shard-given-an-annotation", SH_MAP_PUT, _meta("annotations", dict(_TOKEN_ANNOTATION)), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-box-owners-shard-given-an-annotation", SH_OWNERS_PUT, _meta("annotations", dict(_TOKEN_ANNOTATION)), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-box-removals-shard-given-an-annotation", SH_REMOVALS_PUT, _meta("annotations", dict(_TOKEN_ANNOTATION)), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5s-a-pool-map-shard-given-an-annotation", SH_POOL_PUT, _meta("annotations", {"example.com/note": "x"}), (P5S,), "a list shard has no annotations, owner references or finalizers"),
    Bad("p5-pool-map-shard-given-a-service-account-annotation", SH_POOL_PUT, _meta("annotations", dict(_TOKEN_ANNOTATION)), (P5P,), "the pool-map's labels, annotations and mutability"),
    Bad("reaper-a-box-mapped-in-a-later-shard", REAP, _in_a_later_box_map_shard(box_namespace(_keyed(9))), (REAPER,), "never a box in the box map"),
    Bad("reaper-makes-a-list-shard", SH_REAP, lambda s: _to(s, "POST", f"/api/v1/namespaces/{HOME}/secrets", _strip(_list_secret("pool-map-2", {_machine(4): box_namespace(_keyed(4))}))), rbac=True),
    Bad("reaper-a-box-owned-in-a-later-shard", REAP, _in_a_later_owners_shard(box_namespace(_keyed(9))), (REAPER,), "never a box that has an owner"),
    Bad("remover-a-box-in-no-shard", SH_REMOVE, _remove(box_namespace(_keyed(9)), False), (REMOVER,), "only a namespace listed in box-removals"),
    Bad("reaper-deletes-a-secret", REAP, lambda s: _to(s, "DELETE", f"/api/v1/namespaces/{HOME}/secrets/box-map"), rbac=True),
    Bad("remover-deletes-a-secret", REMOVE, lambda s: _to(s, "DELETE", f"/api/v1/namespaces/{HOME}/secrets/box-removals"), rbac=True),
    Bad("reaper-a-person-keyed-namespace", REAP, _reap(user_namespace(_keyed(9)), False), (REAPER,), "only a box-keyed namespace"),
    Bad("reaper-an-owned-box", REAP, _reap(box_namespace(_keyed(9)), True), (REAPER,), "never a box that has an owner"),
    Bad("remover-not-a-box-namespace", REMOVE, _remove("contract-example", True), (REMOVER,), "only a box namespace"),
    Bad("remover-a-box-not-listed", REMOVE, _remove(box_namespace(_keyed(9)), False), (REMOVER,), "only a namespace listed in box-removals"),
    # Anyone: a box namespace's identity.
    Bad("identity-machine-id-changed", NS, _ns_update(lambda o: o["metadata"]["annotations"].__setitem__("switch.dev/machine-id", _machine(9))), (IDENTITY,), "a box namespace's switch.dev/machine-id never changes"),
    Bad("identity-name-label-changed", NS, _ns_update(lambda o: o["metadata"]["labels"].__setitem__("switch.dev/box", "box-k1-" + "9" * 16)), (IDENTITY,), "a box namespace's name label never changes"),
    # P6: the provisioner's catch-all.
    Bad("p6-a-configmap-outside-a-box", CA, _configmap_elsewhere, (P6,), "the provisioner may only create a box's objects"),
    # P7: the controller's and the generator's writes.
    Bad("p7-a-write-in-an-unlabelled-namespace", RESTART, _unlabel_namespace, (P7,), "writes only to the box's fixed objects"),
    Bad("p7-generator-in-an-unlabelled-namespace", LOGIN, _unlabel_namespace, (P7,), "writes only to the box's fixed objects"),
    Bad("p7-scale-outside-a-box-namespace", SCALE, _scale_elsewhere, (P7,), "writes only to the box's fixed objects"),
    Bad("p7-enrolment-secret-another-key", ENROL_CODE, lambda s: _body(s)["data"].__setitem__("other", "eA=="), (P7,), "switch-enrol holds only code and registered"),
    # P8: the box's RoleBindings.
    Bad("p8-an-update", WATCH, lambda s: _to(s, "PUT", s["request"]["path"] + "/switch-box-watch", _body(s)), rbac=True),
    Bad("p8-an-unlabelled-namespace", WATCH, _unlabel_namespace, (P8, P2), "only in a labelled box namespace"),
    Bad("p8-another-name", WATCH, _set(("metadata", "name"), "switch-extra"), (P8, P2), "the RoleBinding is named switch-box-watch or switch-operator-restart"),
    Bad("p8-binds-another-role", WATCH, _bind_role("switch-operator-restart"), (P8,), "each binds only the ClusterRole of its own name"),
    Bad("p8-another-subject", WATCH, lambda s: _body(s)["subjects"][0].__setitem__("name", "default"), (P8,), "its one subject is the hosted controller's account"),
    Bad("p8-a-finalizer", WATCH, _set(("metadata", "finalizers"), ["example.com/hold"]), (P8, P2), "no owners or finalizers"),
    # Anyone: the gVisor classes.
    Bad("gvisor-a-class-outside-the-box-namespaces", ROOM, _admin_pod({"runtimeClassName": "gvisor", "containers": [{"name": "c", "image": IMAGE["pause"]}]}), (GVISOR,), "the gvisor classes carry the agent pool's toleration"),
    Bad("gvisor-agent-toleration-without-gvisor", ROOM, _admin_pod({"tolerations": [{"key": "switch.dev/pool", "operator": "Equal", "value": "agents", "effect": "NoSchedule"}], "containers": [{"name": "c", "image": IMAGE["pause"]}]}), (GVISOR,), "a pod that tolerates the agent pool's taint must run under a gVisor class"),
    # The drain worker: cordon, evict, placeholder.
    Bad("cordon-a-status-change", CORDON, lambda s: _to(s, "PATCH", s["request"]["path"] + "/status", _body(s)), rbac=True),
    Bad("cordon-not-an-agents-node", CORDON, _node(lambda n: n["metadata"]["labels"].__setitem__("switch.dev/pool", "system")), (CORDON_ONLY,), "the operator may only cordon agents machines"),
    Bad("cordon-already-cordoned", CORDON, _node(lambda n: n["spec"].__setitem__("unschedulable", True)), (CORDON_ONLY,), "the operator may only cordon (unschedulable false to true)"),
    Bad("cordon-and-taint", CORDON, _set(("spec", "taints"), [{"key": "example.com/x", "effect": "NoSchedule"}]), (CORDON_ONLY,), "the operator may not change a node's spec beyond cordoning it"),
    Bad("cordon-and-label", CORDON, _set(("metadata", "labels"), {"example.com/x": "y"}), (CORDON_ONLY,), "the operator may not change a node's labels"),
    Bad("evict-another-pod", EVICT, _evict_other_pod, rbac=True),  # the eviction grant names box-0 only
    Bad("evict-outside-a-box-namespace", EVICT, _evict_outside_a_box_namespace, (EVICT_ONLY,), "the operator may only evict box-0 in a box namespace"),
    # The scaler's nudge: one annotation on box-0, set to a time, and nothing else.
    # The box update: only the containers' images, to a listed digest, on the box StatefulSet in a box namespace.
    Bad("image-update-replicas", NEXT_IMAGE, lambda s: _body(s)["spec"].__setitem__("replicas", 1), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-a-template-label", NEXT_IMAGE, lambda s: _body(s)["spec"]["template"].__setitem__("metadata", {"labels": {"example.com/extra": "x"}}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-a-template-annotation", NEXT_IMAGE, lambda s: _body(s)["spec"]["template"].__setitem__("metadata", {"annotations": {"example.com/extra": "x"}}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-a-command", NEXT_IMAGE, lambda s: _patch_container(s).__setitem__("command", ["/bin/sh"]), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-args", NEXT_IMAGE, lambda s: _patch_container(s).__setitem__("args", ["--extra"]), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-env", NEXT_IMAGE, lambda s: _patch_container(s).setdefault("env", []).append({"name": "EXTRA", "value": "x"}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-resources", NEXT_IMAGE, lambda s: _patch_container(s).__setitem__("resources", {"limits": {"memory": "64Gi"}}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-security-context", NEXT_IMAGE, lambda s: _patch_container(s).__setitem__("securityContext", {"privileged": True, "allowPrivilegeEscalation": True}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-a-volume-mount", NEXT_IMAGE, _mount_existing_volume_again, (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-an-extra-container", NEXT_IMAGE, lambda s: _patch_tmpl(s)["containers"].append({**copy.deepcopy(_patch_container(s)), "name": "extra"}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-the-init-containers-dropped", NEXT_IMAGE, lambda s: _patch_tmpl(s).__setitem__("initContainers", []), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-volumes", NEXT_IMAGE, _add_a_volume, (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-node-selector", NEXT_IMAGE, lambda s: _patch_tmpl(s).__setitem__("nodeSelector", {"example.com/pool": "other"}), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-runtime-class", NEXT_IMAGE, lambda s: _patch_tmpl(s).__setitem__("runtimeClassName", "runc"), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-service-account", NEXT_IMAGE, lambda s: _patch_tmpl(s).__setitem__("serviceAccountName", "default"), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-host-network", NEXT_IMAGE, lambda s: _patch_tmpl(s).__setitem__("hostNetwork", True), (IMAGE_ONLY,), _IMAGE_FIELDS),
    Bad("image-update-a-digest-not-listed", NEXT_IMAGE, _image_everywhere("registry.example/hosted-agents-box@sha256:" + "7" * 64), (IMAGE_ONLY,), _IMAGE_LISTED),
    Bad("image-update-a-tag", NEXT_IMAGE, _image_everywhere("registry.example/hosted-agents-box:latest"), (IMAGE_ONLY,), _IMAGE_LISTED),
    Bad("image-update-another-image-for-one-container", NEXT_IMAGE, lambda s: _patch_container(s).__setitem__("image", IMAGE["pause"]), (IMAGE_ONLY,), _IMAGE_LISTED),
    Bad("image-update-another-statefulset", NEXT_IMAGE, _update_another_statefulset, rbac=True),  # the grant names the box StatefulSet only
    Bad("image-update-outside-a-box-namespace", NEXT_IMAGE, _scale_elsewhere, (IMAGE_ONLY,), _IMAGE_WHERE),
    Bad("nudge-another-annotation", NUDGE, _nudge_annotation("example.com/extra", "x"), (NUDGE_ONLY,), "the scaler may change only the switch.dev/nudge annotation on box-0"),
    Bad("nudge-a-label", NUDGE, lambda s: _body(s)["metadata"].__setitem__("labels", {"app": "other"}), (NUDGE_ONLY,), "the scaler may change only the switch.dev/nudge annotation on box-0"),
    Bad("nudge-the-spec", NUDGE, lambda s: _body(s).__setitem__("spec", {"activeDeadlineSeconds": 1}), (NUDGE_ONLY,), "the scaler may change only the switch.dev/nudge annotation on box-0"),
    Bad("nudge-a-value-not-a-time", NUDGE, _nudge_annotation("switch.dev/nudge", "contract-enrolment-code"), (NUDGE_ONLY,), "the nudge is a time in whole seconds"),
    Bad("nudge-another-pod", NUDGE, _nudge_other_pod, rbac=True),  # the grant names box-0 only
    Bad("nudge-outside-a-box-namespace", NUDGE, _nudge_outside_a_box_namespace, rbac=True),
    Bad("ephemeral-container-on-a-box", NUDGE, _ephemeral_container, rbac=True),  # no right to the subresource  # the grant is per box namespace
    Bad("placeholder-elsewhere", ROOM, lambda s: _to(s, "POST", f"/api/v1/namespaces/{HOME}/pods", _body(s)), rbac=True),
    Bad("placeholder-a-long-name", ROOM, _set(("metadata", "name"), "drain-room-" + "a" * 21), (PLACEHOLDER,), "a placeholder is named drain-room-<id>"),
    Bad("placeholder-with-env", ROOM, _room_container("env", [{"name": "X", "value": "y"}]), (PLACEHOLDER,), "a placeholder is one pause container"),
    Bad("placeholder-bigger-than-a-box", ROOM, _room_container("resources", {"requests": {"cpu": "600m", "memory": "11776Mi"}, "limits": {"cpu": "600m", "memory": "11776Mi"}}), (PLACEHOLDER,), "a placeholder is exactly one Base box in size"),
    Bad("placeholder-an-unlisted-spec-key", ROOM, _room_set("hostname", "contract"), (PLACEHOLDER,), "a placeholder's spec may only carry the listed keys"),
    Bad("placeholder-not-plain-gvisor", ROOM, _room_set("runtimeClassName", "gvisor-tuned"), (PLACEHOLDER,), "a placeholder runs under gVisor"),
    Bad("placeholder-a-port", ROOM, _room_container("ports", [{"containerPort": 8080}]), (PLACEHOLDER,), "a placeholder's container may only carry the listed keys"),
    Bad("placeholder-an-unlisted-security-key", ROOM, _room_set("securityContext", {"fsGroup": 1}), (PLACEHOLDER,), "a placeholder's security settings may only carry the listed keys"),
    Bad("placeholder-a-higher-priority", ROOM, _room_set("priorityClassName", "switch-box"), (PLACEHOLDER,), "a placeholder has priority 0 or below"),
    Bad("placeholder-another-scheduler", ROOM, _room_set("schedulerName", "contract-scheduler"), (PLACEHOLDER,), "a placeholder uses the default scheduler"),
    Bad("placeholder-another-toleration", ROOM, _room_set("tolerations", [{"key": "example.com/x", "operator": "Exists"}]), (PLACEHOLDER,), "a placeholder tolerates only"),
    Bad("placeholder-with-a-token", ROOM, _room_set("automountServiceAccountToken", True), (PLACEHOLDER,), "a placeholder has no token, no volumes and no host access"),
    Bad("placeholder-another-zone", ROOM, lambda s: _body(s)["spec"]["nodeSelector"].__setitem__("topology.kubernetes.io/zone", "xx-example-9z"), (PLACEHOLDER,), "a placeholder asks only for an agents machine in one zone"),
    # The migration copy runner (its spec's P-M1 to P-M8). P-M1 amends P1.
    Bad("m1-enforce-privileged", M_BASELINE, _labels_patch({"pod-security.kubernetes.io/enforce": "privileged"}), (M1,), "the runner may set enforce to baseline or back to restricted, nothing else"),
    Bad("m1-warn-changed", M_BASELINE, _labels_patch({"pod-security.kubernetes.io/warn": "baseline"}), (M1,), "only the enforce label may change"),
    Bad("m1-another-label", M_BASELINE, _labels_patch({"example.com/extra": "x"}), (M1,), "no labels beyond the template's"),
    Bad("m1-baseline-by-someone-else", M_BASELINE, _as_admin, (M1B,), "only the migration runner may set enforce to baseline"),
    Bad("m1-window-closed-by-someone-else", M_RESTRICTED, _as_admin, (M1B,), "while enforce is baseline, only the migration runner may change it"),
    Bad("m2-egress-deleted-outside-the-window", M_EGRESS_DEL, _window("restricted"), (M2,), "agent-egress may be set aside only inside the copy window"),
    Bad("m2-egress-recreated-by-someone-else", M_EGRESS_POST, _as_admin, (M2B,), "inside the copy window, only the migration runner may put agent-egress back"),
    Bad("m2-egress-recreated-looser", M_EGRESS_POST, _set(("spec", "egress"), [{}]), (M2,), "agent-egress must be exactly the template's"),
    Bad("m3-content-deletes-the-snapshot", M_CONTENT, _set(("spec", "deletionPolicy"), "Delete"), (M3,), "a migration snapshot import is Retain"),
    Bad("m3-content-names-a-volume", M_CONTENT, _set(("spec", "source"), {"volumeHandle": "vol-0ffffffffffffffff"}), (M3,), "a migration snapshot import names a snapshot handle only"),
    Bad("m3-content-another-machine-label", M_CONTENT, _set(("metadata", "labels", "switch.dev/machine-id"), "00000007-0000-4000-8000-000000000007"), (M3,), "the content's machine label is its name's"),
    Bad("m3-content-points-outside-a-box", M_CONTENT, _set(("spec", "volumeSnapshotRef"), {"name": "migration-copy", "namespace": "kube-system"}), (M3,), "a migration snapshot import points into a box namespace"),
    Bad("m3-snapshot-another-machines-content", M_SNAPSHOT, _another_machines_content, (M2,), "a migration snapshot names its own machine's import"),
    Bad("m4-claim-names-a-volume", M_CLAIM, _set(("spec", "volumeName"), "pvc-00000000-0000-4000-8000-0000000000b1"), (M2,), "the source claim binds only through the CSI provisioner"),
    Bad("m4-claim-clones-the-box-disk", M_CLAIM, _set(("spec", "dataSource"), {"kind": "PersistentVolumeClaim", "name": "data-agents"}), (M2,), "the source claim is restored from migration-copy only"),
    Bad("m4-delete-the-box-disk", M_CLAIM_DEL, _delete_other_claim, (M2,), "the migration runner deletes migration-source only"),
    Bad("m5-job-outside-the-window", M_JOB, _window("restricted"), (M2,), "the copy Job runs only inside the copy window"),
    Bad("m5-job-retries", M_JOB, _set(("spec", "backoffLimit"), 3), (M2,), "the copy Job never retries"),
    Bad("m6-reader-can-chown", M_POD, lambda s: _pod_container(s, "read")["securityContext"]["capabilities"].__setitem__("add", ["DAC_OVERRIDE", "CHOWN"]), (M6,), "the reader adds DAC_OVERRIDE only"),
    Bad("m6-writer-as-root", M_POD, lambda s: _pod_container(s, "write")["securityContext"].update({"runAsUser": 0, "runAsNonRoot": False}), (M6,), "the writer runs as 2000 with no capabilities"),
    Bad("m6-a-host-path", M_POD, _added_volume, (M6, "pod-security"), "the copy pod's volumes are exactly source, target, manifest and stream"),
    Bad("m6-with-a-token", M_POD, lambda s: _body(s)["spec"].__setitem__("automountServiceAccountToken", True), (M6,), "the copy pod mounts no token"),
    Bad("m6-another-image", M_POD, lambda s: _pod_container(s, "write").__setitem__("image", IMAGE["box_previous_3"]), (M6,), "the copier image is one of the allowed digests"),
    Bad("m6-outside-the-window", M_POD, _window("restricted"), (M6, "pod-security"), "the copy pod runs only inside the copy window"),
    Bad("m6-delete-another-pod", M_POD_DEL, _delete_the_box_pod, (M2,), "the migration runner deletes copy pods only"),
    Bad("m7-box-started-inside-the-window", SCALE, _window("baseline"), (M7,), "no box starts while its namespace is in the copy window"),
    Bad("m8-runner-patches-kube-system", M_BASELINE, _elsewhere("kube-system"), (M8, M1), "the migration runner writes in box namespaces only"),
    Bad("m8-runner-configmap-in-default", M_CONFIGMAP, _elsewhere("default"), (M8, M2), "the migration runner writes in box namespaces only"),
]  # fmt: skip


def bad_samples(good: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for bad in BAD:
        sample = copy.deepcopy(good[bad.base])
        bad.change(sample)
        groups = sample.pop("groups", None)
        doc = _sample_doc(
            f"refused: {bad.slug.replace('-', ' ')}",
            sample["as"],
            sample["setup"],
            sample["request"],
            "refuse",
            from_good=bad.base.removeprefix("admission/"),
            refused_by="rbac" if bad.rbac else "admission",
            policies=list(bad.policies),
            message=bad.message,
            **({"groups": groups} if groups else {}),
        )
        out[f"admission/bad/{bad.slug}.json"] = doc
    return out


# ---------------------------------------------------------------- the alert lines monitors page on


# The paging lines: the fixed words a monitor matches. `log_lines_problems` checks each is still logged.
# `service` is the Datadog service tag the service's pod carries (`tags.datadoghq.com/service`), which its monitor
# filters on. Every alert line pages: each has its monitor.
LOG_LINES: list[dict[str, Any]] = [
    {"service": "switch-hosted-remover", "words": "Remover ALERT", "source": "remover.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT", "source": "box_operator.py",
     "pages": True, "only_with_any_of": ["removal", "retired"]},
    {"service": "switch-egress-lists", "words": "egress-held ALERT", "source": "egress_lists.py", "pages": True},
    # The box StatefulSet list failing for 10 minutes: the scaler's full rounds and the update pass wait on it.
    {"service": "switch-hosted-workers", "words": "Box StatefulSets ALERT", "source": "box_listing.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box StatefulSets ALERT", "source": "box_listing.py",
     "pages": True},
    # The egress layouts: leaving `sharded` any way but `unsharding` with the login shards still holding logins, or
    # `sharded` before squid has said it reads them (`squid-reads`); and the rest of the generator's alerts.
    {"service": "switch-egress-lists", "words": "Egress ALERT", "source": "egress_lists.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: a pool box being bound already has another owner",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: an existing box runs an image that isn't pinned or allowed",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: a box didn't come ready on its new image",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: a box didn't start on its new image at its owner's press and was moved back",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: the box image update progress (",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: the box image update is paused for room",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: boxes stuck on a critical update were moved back to their old image",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: boxes moved back from the target didn't come ready on their old image either",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner",
     "words": "Box operator ALERT: more release names than Core takes",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the box image rollout stage is stalled",
     "source": "box_image_rollout.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the box image update pass keeps failing",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: Core keeps refusing the movable boxes",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the cluster refused bringing a box's agent-egress up to date",
     "source": "box_operator.py", "pages": True},
    # The saved rollout progress: it can't be read (the rollout held).
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the box image update progress",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the claim with its box lists was too large",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-provisioner", "words": "Box operator ALERT: the claim was too large even without its box list",
     "source": "box_operator.py", "pages": True},
    {"service": "switch-hosted-workers", "words": "Cluster report ALERT: too large for Core or a proxy in front of it",
     "source": "cluster_watch.py", "pages": True},
    {"service": "switch-hosted-workers", "words": "Cluster report ALERT: Core refused it",
     "source": "cluster_watch.py", "pages": True},
    {"service": "switch-egress-lists", "words": "box-owners ALERT", "source": "egress_lists.py", "pages": True},
    {"service": "switch-hosted-reaper", "words": "Reaper ALERT", "source": "reaper.py", "pages": True},
    # The add-only lists' shards (`list_shards.py`), read by every service that reads a list: a conflict between
    # shards, a list full, or the cluster refusing a shard its rules don't name yet.
    {"service": "switch-hosted-provisioner", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-hosted-reaper", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-hosted-remover", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-egress-lists", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-hosted-workers", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-drain", "words": "List shards ALERT", "source": "list_shards.py", "pages": True},
    {"service": "switch-node-gate", "words": "Node gate ALERT", "source": "node_gate_main.py", "pages": True},
    # The drain holding every step while its box map can't be read whole (`drain_main.BoxMap`).
    {"service": "switch-drain", "words": "Drain ALERT", "source": "drain_main.py", "pages": True},
    # A threat-list hit the network reporter beside squid couldn't have Core halt (squid's pod carries the
    # egress proxy's service tag). Core's own security event pages for every hit it records.
    {"service": "switch-egress-proxy", "words": "Egress threat ALERT", "source": "network_report.py", "pages": True},
]  # fmt: skip


def _covers(line: dict[str, Any], found: str) -> bool:
    """Whether a catalogue entry's monitor matches an alert line the code logs: by its words, and, for an entry
    that matches only lines carrying one of some words (`only_with_any_of`), only a line that carries one."""
    if not (found.startswith(line["words"]) or line["words"].startswith(found.rstrip(": "))):
        return False
    others = line.get("only_with_any_of")
    return not others or any(word in found for word in others)


def log_lines_problems(src: Path) -> list[str]:
    problems = []
    for line in LOG_LINES:
        if line["words"] not in (src / line["source"]).read_text():
            problems.append(
                f"{line['service']}: {line['words']!r} isn't logged in {line['source']} any more"
            )
    # Every alert line the code logs is listed, by its fixed words up to the first placeholder.
    for path in sorted(src.glob("*.py")):
        if path.name == "contract.py":
            continue
        for found in re.findall(r'"((?:[A-Za-z-]+ ){0,2}[A-Za-z-]+ ALERT[^"%]*)', path.read_text()):
            if not any(_covers(line, found) for line in LOG_LINES):
                problems.append(f"{path.name}: alert line {found!r} isn't in LOG_LINES")
    return problems


# ---------------------------------------------------------------- writing and checking


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def documents() -> dict[str, Any]:
    """Every file, by its path inside the contract folder."""
    cluster = run_services()
    out: dict[str, Any] = {}
    seen: dict[str, int] = {}
    for sample in cluster.samples:
        target = parse_path(sample.request["path"])
        kind = _RESOURCE_KIND[target.resource][2]
        label = target.name or (sample.request.get("body") or {}).get("metadata", {}).get(
            "name", ""
        )
        if re.fullmatch(BOX_NAMESPACE_PATTERN, label):
            label = "box-namespace"
        base = _slug(
            f"{sample.note} {sample.request['method']} {kind} {target.subresource} {label}"
        )
        seen[base] = seen.get(base, 0) + 1
        name = (
            f"admission/good/{base}-{seen[base]}.json"
            if seen[base] > 1
            else f"admission/good/{base}.json"
        )
        extra = {"groups": list(sample.groups)} if sample.groups else {}
        out[name] = _sample_doc(
            sample.note, sample.service, sample.setup, sample.request, "allow", **extra
        )
    out.update(bad_samples(out))
    out["rbac.json"] = {
        # Services whose calls aren't recorded here yet: their grants are unchecked, not wrong.
        "unrecorded": UNRECORDED,
        "box_namespace": BOX_NAMESPACE_PATTERN,
        # Calls made by a person rather than a service account are granted through these groups (the migration
        # runner's operators, each under their own sign-in): check the group's bindings for them.
        "groups": {MIGRATION_OPERATOR: list(MIGRATION_GROUPS)},
        # Kubernetes' own controllers: their grants are the cluster's built-in roles, not the deployment's.
        "builtin": [JOB_CONTROLLER],
        "names": {placeholder: pattern for placeholder, (_, pattern) in VARYING_NAMES.items()},
        "calls": {
            account: [
                dict(
                    zip(
                        ("verb", "group", "resource", "subresource", "namespace", "name"),
                        call,
                        strict=True,
                    )
                )
                for call in sorted({_general(c) for c in calls})
            ]
            for account, calls in sorted(cluster.calls.items())
        },
    }
    out["log-lines.json"] = LOG_LINES
    out["tiers.json"] = TIERS
    out["fills.json"] = fills()
    return out


# Box namespaces differ per box, so a call in one is stated for every box namespace: `(box)` in `namespace`, or in
# `name` for the namespace itself. Any other namespace or name is exact.
BOX_NAMESPACE_PATTERN = "^agents-(user|box)-k1-[0-9a-f]{16}$"
BOX = "(box)"
UNRECORDED = [
    "system:serviceaccount:__PLACER_NS__:switch-placer",
    "system:serviceaccount:switch-node-gate:switch-node-gate",
]
# Other names a service chooses at run time, each stated for every name of its shape.
VARYING_NAMES = {
    "(node)": ("nodes", r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*"),
    "(drain-room)": ("pods", r"drain-room-[a-z0-9]{1,20}"),
    # A move's snapshot import, named for the machine being moved.
    "(migration-content)": (
        "volumesnapshotcontents",
        r"migration-copy-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    ),
    # A volume's name, chosen by the CSI provisioner when its claim binds.
    "(pv)": (
        "persistentvolumes",
        r"pvc-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    ),
    # An add-only list's later shards (`list_shards`), `<list>-1` to `<list>-15`: RBAC can't grant a pattern, so
    # the deployment names all fifteen of each.
    **{f"({base}-shard)": ("secrets", rf"{base}-([1-9]|1[0-5])") for base in list_shards.LISTS},
}


def _general(call: tuple[str, str, str, str, str, str]) -> tuple[str, str, str, str, str, str]:
    verb, group, resource, subresource, namespace, name = call
    if re.fullmatch(BOX_NAMESPACE_PATTERN, namespace):
        namespace = BOX
    if resource == "namespaces" and re.fullmatch(BOX_NAMESPACE_PATTERN, name):
        name = BOX
    for placeholder, (where, pattern) in VARYING_NAMES.items():
        if resource == where and name and re.fullmatch(pattern, name):
            name = placeholder
    return verb, group, resource, subresource, namespace, name


def _sample_doc(
    what: str, account: str, setup: list[dict], request: dict, expect: str, **extra: Any
) -> dict:
    """One admission sample: the request to replay, and the same request as admission sees it."""
    target = parse_path(request["path"])
    group, version, _ = _RESOURCE_KIND[target.resource]
    body = request.get("body")
    return {
        "what": what,
        "as": account,
        "setup": setup,
        "request": request,
        "operation": _OPERATION[request["method"]],
        "group": group,
        "version": version,
        "resource": target.resource,
        "subresource": target.subresource,
        "namespace": target.namespace,
        "name": target.name or (body or {}).get("metadata", {}).get("name", ""),
        "object": body if request["method"] in ("POST", "PUT") else None,
        "expect": expect,
        **extra,
    }


def _render(doc: Any) -> bytes:
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode()


def rendered() -> dict[str, bytes]:
    files = {name: _render(doc) for name, doc in documents().items()}
    index = {
        "format": FORMAT,
        "template_revision": box_operator.template_revision(operator_config()),
        "tiers": list(TIERS),
        # A list, path and hash apart: a file name like `...-secret-...` beside a hash would read as a credential.
        "files": [
            {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in sorted(files.items())
        ],
    }
    files["index.json"] = _render(index)
    return files


# ---------------------------------------------------------------- the placeholders-only check

_DOC_NETWORKS = [
    ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/22", "203.0.113.0/24")
]
_ALLOWED_HOSTS = {"registry.example", "kubernetes.example", PROXY_HOST, SERVER_HOST}
_IP = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?:/\d{1,2})?(?![\d.])")
_KEYED = re.compile(r"k1-[0-9a-f]{16}")


def _made_up_keyed(value: str) -> bool:
    """One of ours: a single repeated hex digit, or a plain count."""
    tail = value[3:]
    return len(set(tail)) == 1 or tail.lstrip("0") in {f"{n:x}" for n in range(64)}


def placeholder_problems(files: dict[str, bytes]) -> list[str]:
    """What in the files isn't an obvious placeholder: a 12-digit run (an account id), an internal or tailnet
    host name, an address outside the documentation ranges, a keyed id not made up, a private key."""
    problems = []
    for name, data in files.items():
        text = data.decode()
        for bad, why in (
            (r"(?<![-0-9A-Za-z])\d{12}(?![0-9A-Za-z])", "a 12-digit run, like an account id"),
            (r"\.internal\b", "an internal host name"),
            (r"ts\.net\b", "a tailnet host name"),
            (r"amazonaws\.com", "a cloud endpoint"),
            (r"PRIVATE KEY", "a private key"),
        ):
            if re.search(bad, text):
                problems.append(f"{name}: {why}")
        for match in _IP.finditer(text):
            try:
                address = ipaddress.ip_address(match.group(1))
            except ValueError:
                continue
            if not (
                address.is_loopback or address.is_unspecified or address.is_link_local
            ) and not any(address in network for network in _DOC_NETWORKS):
                problems.append(
                    f"{name}: address {match.group(1)} outside the documentation ranges"
                )
        for match in _KEYED.finditer(text):
            if not _made_up_keyed(match.group(0)):
                problems.append(f"{name}: keyed id {match.group(0)} isn't an obviously made-up one")
        # Host names where they reach a network: in a URL, and an image's registry. (Label keys and API groups
        # look like host names too, and are fixed words of the code.)
        hosts = re.findall(r"://([a-z0-9.-]+)", text) + re.findall(
            r'"image": "([a-z0-9.-]+)/', text
        )
        for host in hosts:
            if host not in _ALLOWED_HOSTS and not _IP.fullmatch(host):
                problems.append(f"{name}: host name {host}")
    return problems


def write(out: Path) -> None:
    files = rendered()
    problems = placeholder_problems(files)
    if problems:
        raise SystemExit("refusing to write the contract:\n  " + "\n  ".join(problems))
    if out.exists():
        for child in out.iterdir():
            if child.name == "README.md":
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    for name, data in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def differences(folder: Path) -> list[str]:
    """How the folder differs from a fresh run: each file missing, changed or extra."""
    files = rendered()
    found = {
        str(p.relative_to(folder)): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file() and p.name != "README.md"
    }
    problems = [f"missing: {n}" for n in sorted(set(files) - set(found))]
    problems += [f"changed: {n}" for n in sorted(set(files) & set(found)) if files[n] != found[n]]
    problems += [f"extra: {n}" for n in sorted(set(found) - set(files))]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m switch_hosted_controller.contract")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--out", type=Path)
    group.add_argument("--check", type=Path)
    args = parser.parse_args(argv)
    if args.out:
        write(args.out)
        return 0
    problems = differences(args.check)
    for line in problems:
        print(line, file=sys.stderr)
    if problems:
        print("The contract is out of date: write it again with --out.", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
