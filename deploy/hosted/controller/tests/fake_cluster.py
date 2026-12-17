"""A Kubernetes API server in memory, for the hosted services' real clients.

The operator, reaper and remover talk to the cluster through `OperatorKubeApi`, `ReaperKubeApi` and
`RemoverKubeApi`. Here those same classes are used with only `_call` replaced, so their paths, base64, versions and
error mapping are what runs; `FakeCluster.handle` answers the request as the API server would:

- **The contract's calls** (`deploy/hosted/contract/rbac.json`, every call each account's code makes) stand in for
  RBAC: a call none of that account's recorded calls covers is a 403, always, and is kept in `contract_refusals`.
  This is narrower than the deployment's RBAC, which can't name a namespace by pattern, so admission is judged
  first, as the policies narrow what RBAC grants.
- **Admission** covers the policies the hosted properties rest on (`MODELED_POLICIES`), with the contract's
  messages: the add-only lists and each of their shards, a list's next shard made, the box map's re-map rule, what
  the reaper and the remover may delete (every shard of a list read, as the policies read each as a parameter). Every
  request one would refuse is kept in `policy_refusals`. With `enforce_policies` the request is refused (a 403),
  which is the system as deployed; without it the request goes through, so a checker sees what the code itself
  decided and finds a refusal in the list rather than a backstop hiding it.
- **Objects** are kept by path, each with a `resourceVersion` from one counter; a PUT at another version is a 409,
  before admission, as the API server's store answers it.
  Deleting a namespace marks it terminating (`deletionTimestamp`, phase `Terminating`): nothing new can be made in
  it, and it goes, with everything in it, at `finish_terminating`. Each claim made leaves a persistent volume that
  names it, and those go at `release_volumes`, as `reclaimPolicy: Delete` has them go after their namespace.
- **A box's StatefulSet** answers its `scale` subresource as the API server does (a scale is a write to the
  StatefulSet, so it moves its `resourceVersion`). Its pod comes and goes only at `kubelet`, which sets
  `readyReplicas` to what the spec asks for, so a scaled box is up only once the kubelet has run. Every change to a
  StatefulSet's container images is kept in `template_changes`, with the replicas asked for and ready at the time.
- **Interleaving**: `interject(when, do)` runs `do` once, just before the first request `when` matches, so a test
  can put another service's step between two calls of the one it is driving.

The policies here are a model of the deployment's, checked against the contract's good and bad samples by
`test_fake_cluster.py`; the deployment's own are the last word.
"""

from __future__ import annotations

import base64
import copy
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs

from switch_hosted_controller.box_image_update import BoxImageKubeApi
from switch_hosted_controller.box_names import BOX_KEYED_NAMESPACE_RE, BOX_NAMESPACE_RE
from switch_hosted_controller.box_operator_main import OperatorKubeApi
from switch_hosted_controller.box_scaler import KubeApi as ScalerKubeApi
from switch_hosted_controller.list_shards import (
    LISTS,
    Shard,
    ShardedList,
    entries_bytes,
    is_shard_name,
    merged,
    shard_names,
)
from switch_hosted_controller.reaper_main import ReaperKubeApi
from switch_hosted_controller.remover_main import RemoverKubeApi

CONTRACT = Path(__file__).resolve().parents[2] / "contract"

HOME = "switch-hosted"
LIST_LABELS = {"app.kubernetes.io/managed-by": "switch-hosted"}

OPERATOR = "system:serviceaccount:switch-hosted:switch-hosted-provisioner"
REAPER = "system:serviceaccount:switch-hosted:switch-hosted-reaper"
REMOVER = "system:serviceaccount:switch-hosted:switch-hosted-remover"
SCALER = "system:serviceaccount:switch-hosted:switch-hosted-controller"
ADMIN = "admin"

MODELED_POLICIES = frozenset(
    {
        "switch-pool-lists-add-only",
        "switch-v0-p5-box-map",
        "switch-v0-p5-box-owners",
        "switch-v0-p5-pool-map",
        "switch-reaper-deletes-unclaimed-pool-boxes",
        "switch-remover-deletes-listed-boxes",
        "switch-v0-p5-list-shards",
    }
)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KEYED_ID_RE = re.compile(r"k1-[0-9a-f]{16}")

_LIST_NOUN = {"box-map": "box map", "box-owners": "box-owners", "pool-map": "pool-map"}

_PATH_RE = re.compile(
    r"^/(?:api/v1|apis/(?P<group>[a-z0-9.-]+)/v1)"
    r"(?:/namespaces/(?P<ns>[^/]+))?/(?P<resource>[a-z]+)(?:/(?P<name>[^/?]+)(?:/(?P<sub>[a-z]+))?)?$"
)
_VERBS = {"POST": "create", "PUT": "update", "DELETE": "delete", "PATCH": "patch"}


@dataclass(frozen=True)
class Call:
    """One request as RBAC and admission see it."""

    account: str
    method: str
    verb: str
    group: str
    resource: str
    namespace: str
    name: str
    dry_run: bool
    subresource: str = ""

    @property
    def collection(self) -> str:
        prefix = f"/apis/{self.group}/v1" if self.group else "/api/v1"
        if self.namespace:
            return f"{prefix}/namespaces/{self.namespace}/{self.resource}"
        return f"{prefix}/{self.resource}"


@dataclass(frozen=True)
class Refusal:
    call: Call
    messages: tuple[str, ...]


@dataclass(frozen=True)
class TemplateChange:
    """A StatefulSet's container images changed by one write: the replicas its spec asked for and its ready pods
    just before, and the replicas asked for after."""

    namespace: str
    before: tuple[str, ...]
    after: tuple[str, ...]
    replicas_before: int
    ready_before: int
    replicas_after: int


def _images(sts: dict) -> tuple[str, ...]:
    spec = ((sts.get("spec") or {}).get("template") or {}).get("spec") or {}
    return tuple(
        c.get("image", "")
        for group in ("initContainers", "containers")
        for c in spec.get(group) or []
    )


@dataclass
class _Interjection:
    when: Callable[[Call], bool]
    do: Callable[[], None]


def _sts_path(namespace: str) -> str:
    return f"/apis/apps/v1/namespaces/{namespace}/statefulsets/box"


def _error(path: str, code: int, reason: str) -> HTTPError:
    return HTTPError(f"https://cluster.invalid{path}", code, reason, Message(), None)


def _decoded(secret: dict | None) -> dict[str, str]:
    data = (secret or {}).get("data") or {}
    return {key: base64.b64decode(value).decode() for key, value in data.items()}


def _encoded(entries: dict[str, str]) -> dict[str, str]:
    return {key: base64.b64encode(value.encode()).decode() for key, value in entries.items()}


def _merge_patch(target: Any, patch: Any) -> Any:
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge_patch(result.get(key), value)
    return result


def _load_rbac() -> tuple[
    dict[str, list[dict[str, str]]], re.Pattern[str], dict[str, re.Pattern[str]]
]:
    raw = json.loads((CONTRACT / "rbac.json").read_text())
    names = {placeholder: re.compile(pattern) for placeholder, pattern in raw["names"].items()}
    return raw["calls"], re.compile(raw["box_namespace"]), names


def one_shard(base: str, entries: dict[str, str]) -> ShardedList:
    """A list held in its base Secret alone, as every list is until its base is sealed."""
    return merged(base, [Shard(base, 0, dict(entries), entries_bytes(entries), "1", {})])


class FakeCluster:
    def __init__(self, *, enforce_policies: bool, todays_rules: bool = False) -> None:
        """`todays_rules`: the cluster as it is before its rules name the lists' shards: no account may read or
        update `<list>-1` to `<list>-15`, and the provisioner's catch-all refuses making one."""
        self.enforce_policies = enforce_policies
        self.todays_rules = todays_rules
        self.objects: dict[str, dict] = {}
        self.volumes: dict[
            str, str
        ] = {}  # persistent volume name -> the namespace of the claim it was made for
        self.policy_refusals: list[Refusal] = []
        self.contract_refusals: list[Call] = []
        self.calls: list[Call] = []
        self.template_changes: list[TemplateChange] = []
        self._version = 0
        self._interjections: list[_Interjection] = []
        self._rbac, self._box_namespace, self._names = _load_rbac()
        if todays_rules:
            self._rbac = {
                account: [g for g in grants if not g["name"].endswith("-shard)")]
                for account, grants in self._rbac.items()
            }

    @classmethod
    def deployed(cls, *, enforce_policies: bool, todays_rules: bool = False) -> FakeCluster:
        """The cluster as the deployment leaves it: the home namespace and its four empty lists."""
        cluster = cls(enforce_policies=enforce_policies, todays_rules=todays_rules)
        cluster.admin_put(
            f"/api/v1/namespaces/{HOME}",
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": HOME}},
        )
        for name in LISTS:
            cluster.admin_put(
                f"/api/v1/namespaces/{HOME}/secrets/{name}",
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": name, "namespace": HOME, "labels": dict(LIST_LABELS)},
                    "type": "Opaque",
                    "data": {},
                },
            )
        return cluster

    # ── What a test reads and steps ─────────────────────────────────────────────────────────────────────────────

    def admin_put(self, path: str, obj: dict) -> None:
        """Make or replace an object as an administrator: no RBAC, no admission (a test's setup)."""
        self._store(path, copy.deepcopy(obj))

    def list_entries(self, name: str) -> dict[str, str]:
        return _decoded(self.objects.get(f"/api/v1/namespaces/{HOME}/secrets/{name}"))

    def namespace(self, name: str) -> dict | None:
        found = self.objects.get(f"/api/v1/namespaces/{name}")
        return copy.deepcopy(found) if found is not None else None

    def box_namespaces(self) -> dict[str, dict]:
        """Every box namespace there is, terminating or not."""
        prefix = "/api/v1/namespaces/"
        return {
            path[len(prefix) :]: copy.deepcopy(obj)
            for path, obj in self.objects.items()
            if path.startswith(prefix)
            and path.count("/") == 4
            and BOX_NAMESPACE_RE.fullmatch(path[len(prefix) :])
        }

    def terminating(self, name: str) -> bool:
        found = self.objects.get(f"/api/v1/namespaces/{name}")
        return found is not None and "deletionTimestamp" in found["metadata"]

    def finish_terminating(self) -> list[str]:
        """Every terminating namespace goes, with everything in it. Returns their names."""
        gone = [
            path.rsplit("/", 1)[1]
            for path, obj in self.objects.items()
            if path.startswith("/api/v1/namespaces/")
            and path.count("/") == 4
            and "deletionTimestamp" in obj["metadata"]
        ]
        for name in gone:
            marker = f"/namespaces/{name}"
            for path in [p for p in self.objects if p.endswith(marker) or f"{marker}/" in p]:
                del self.objects[path]
        return gone

    def release_volumes(self) -> list[str]:
        """The persistent volumes whose namespace has gone are reclaimed. Returns their names."""
        released = [
            pv for pv, ns in self.volumes.items() if f"/api/v1/namespaces/{ns}" not in self.objects
        ]
        for pv in released:
            del self.volumes[pv]
        return released

    def interject(self, when: Callable[[Call], bool], do: Callable[[], None]) -> None:
        self._interjections.append(_Interjection(when, do))

    def statefulset(self, namespace: str) -> dict | None:
        found = self.objects.get(_sts_path(namespace))
        return copy.deepcopy(found) if found is not None else None

    def kubelet(self, namespace: str) -> bool:
        """The box's pod comes up, or goes, to what its StatefulSet asks for: `readyReplicas` (and `replicas`)
        follow the spec. A status write moves the `resourceVersion`, as the API server's does. True when it
        changed anything."""
        path = _sts_path(namespace)
        current = self.objects.get(path)
        if current is None:
            return False
        wanted = min(int((current.get("spec") or {}).get("replicas") or 0), 1)
        status = current.get("status") or {}
        if status.get("readyReplicas", 0) == wanted and status.get("replicas", 0) == wanted:
            return False
        updated = copy.deepcopy(current)
        updated["status"] = {**status, "replicas": wanted, "readyReplicas": wanted}
        self._store(path, updated)
        return True

    # ── The API server ──────────────────────────────────────────────────────────────────────────────────────────

    def handle(self, account: str, method: str, path: str, body: Any = None) -> Any:
        call = self._parse(account, method, path)
        for interjection in list(self._interjections):
            # One run by an earlier interjection's own calls is gone already.
            if interjection in self._interjections and interjection.when(call):
                self._interjections.remove(interjection)
                interjection.do()
        self.calls.append(call)
        if call.verb == "update":
            # As the API server's store does, a stale update is a conflict before validating admission sees it.
            self._refuse_stale(call, path, body)
        self._admit(call, self._admission(call, body), path)
        if not self._allowed(call):
            self.contract_refusals.append(call)
            raise _error(path, 403, "not a call the account's contract records")
        if call.resource == "persistentvolumes" and call.verb == "list":
            return {
                "items": [
                    {"metadata": {"name": pv}, "spec": {"claimRef": {"namespace": ns}}}
                    for pv, ns in sorted(self.volumes.items())
                ]
            }
        if call.resource == "statefulsets" and call.verb == "list" and not call.namespace:
            return self._statefulsets_everywhere(path)
        if call.subresource:
            return self._subresource(call, path, body)
        if call.verb == "get":
            found = self.objects.get(f"{call.collection}/{call.name}")
            if found is None:
                raise _error(path, 404, "not found")
            return copy.deepcopy(found)
        if call.verb == "create":
            return self._create(call, path, body)
        if call.verb == "update":
            return self._update(call, path, body)
        if call.verb == "patch":
            return self._patch(call, path, body)
        if call.verb == "delete":
            return self._delete(call, path)
        raise NotImplementedError(f"the fake cluster does not answer {method} {path}")

    def _statefulsets_everywhere(self, path: str) -> dict[str, Any]:
        """The box StatefulSet LIST across namespaces (`box_listing`), by its label selector, as an API server serving
        it from its cache answers: every match in one reply, `limit` not honoured, no page token."""
        query = parse_qs(path.partition("?")[2])
        wanted = dict(
            pair.split("=", 1)
            for pair in ",".join(query.get("labelSelector", [])).split(",")
            if "=" in pair
        )
        items = [
            copy.deepcopy(obj)
            for key, obj in sorted(self.objects.items())
            if "/statefulsets/" in key
            and all(
                ((obj.get("metadata") or {}).get("labels") or {}).get(k) == v
                for k, v in wanted.items()
            )
        ]
        return {
            "kind": "StatefulSetList",
            "metadata": {"resourceVersion": str(self._version)},
            "items": items,
        }

    def _parse(self, account: str, method: str, path: str) -> Call:
        bare, _, query = path.partition("?")
        match = _PATH_RE.match(bare)
        if match is None:
            raise NotImplementedError(f"the fake cluster does not know the path {path}")
        resource, ns, name = match["resource"], match["ns"] or "", match["name"] or ""
        subresource = match["sub"] or ""
        if resource == "namespaces" and ns and not name:
            raise NotImplementedError(f"the fake cluster does not know the path {path}")
        if method == "GET":
            verb = "get" if name else "list"
        else:
            verb = _VERBS[method]
        return Call(
            account=account,
            method=method,
            verb=verb,
            group=match["group"] or "",
            resource=resource,
            namespace=ns,
            name=name,
            dry_run="dryRun=All" in query,
            subresource=subresource,
        )

    def _allowed(self, call: Call) -> bool:
        if call.account == ADMIN:
            return True
        for grant in self._rbac.get(call.account, []):
            if (
                grant["verb"] == call.verb
                and grant["group"] == call.group
                and grant["resource"] == call.resource
                and self._covers(grant["namespace"], call.namespace)
                and self._covers(grant["name"], call.name, any_when_empty=call.verb == "create")
                and grant.get("subresource", "") == call.subresource
            ):
                return True
        return False

    def _covers(self, granted: str, asked: str, any_when_empty: bool = False) -> bool:
        if granted == "(box)":
            return bool(self._box_namespace.fullmatch(asked))
        if granted in self._names:
            return bool(self._names[granted].fullmatch(asked))
        if granted == "" and any_when_empty:
            return True
        return granted == asked

    def _admit(self, call: Call, messages: list[str], path: str) -> None:
        if not messages:
            return
        self.policy_refusals.append(Refusal(call, tuple(messages)))
        if self.enforce_policies:
            raise _error(path, 403, "; ".join(messages))

    def _store(self, path: str, obj: dict) -> dict:
        previous = self.objects.get(path)
        if previous is not None and "/statefulsets/" in path and _images(previous) != _images(obj):
            self.template_changes.append(
                TemplateChange(
                    namespace=path.split("/namespaces/", 1)[1].split("/", 1)[0],
                    before=_images(previous),
                    after=_images(obj),
                    replicas_before=int((previous.get("spec") or {}).get("replicas") or 0),
                    ready_before=int((previous.get("status") or {}).get("readyReplicas") or 0),
                    replicas_after=int((obj.get("spec") or {}).get("replicas") or 0),
                )
            )
        self._version += 1
        meta = obj.setdefault("metadata", {})
        meta["resourceVersion"] = str(self._version)
        meta.setdefault("uid", f"uid-{self._version}")
        self.objects[path] = obj
        return copy.deepcopy(obj)

    def _create(self, call: Call, path: str, body: dict) -> dict:
        name = body["metadata"]["name"]
        if call.resource == "namespaces":
            target = f"/api/v1/namespaces/{name}"
        else:
            if body["metadata"].get("namespace", call.namespace) != call.namespace:
                raise _error(path, 400, "the object's namespace is not the request's")
            target = f"{call.collection}/{name}"
            home = self.objects.get(f"/api/v1/namespaces/{call.namespace}")
            if home is None:
                raise _error(path, 404, "namespace not found")
            if "deletionTimestamp" in home["metadata"]:
                raise _error(path, 403, "namespace is being terminated")
        if target in self.objects:
            raise _error(path, 409, "already exists")
        if call.dry_run:
            return copy.deepcopy(body)
        stored = self._store(target, copy.deepcopy(body))
        if call.resource == "persistentvolumeclaims":
            self.volumes[f"pvc-00000000-0000-4000-8000-{self._version:012x}"] = call.namespace
        return stored

    def _refuse_stale(self, call: Call, path: str, body: dict) -> None:
        current = self.objects.get(f"{call.collection}/{call.name}")
        asked = body.get("metadata", {}).get("resourceVersion")
        if (
            current is not None
            and asked is not None
            and asked != current["metadata"]["resourceVersion"]
        ):
            raise _error(path, 409, "the object has been modified")

    def _update(self, call: Call, path: str, body: dict) -> dict:
        target = f"{call.collection}/{call.name}"
        current = self.objects.get(target)
        if current is None:
            raise _error(path, 404, "not found")
        stored = copy.deepcopy(body)
        stored["metadata"]["uid"] = current["metadata"]["uid"]
        return self._store(target, stored)

    def _patch(self, call: Call, path: str, body: dict) -> dict:
        target = f"{call.collection}/{call.name}"
        current = self.objects.get(target)
        if current is None:
            raise _error(path, 404, "not found")
        asked = (body.get("metadata") or {}).get("resourceVersion")
        if asked is not None and asked != current["metadata"]["resourceVersion"]:
            raise _error(path, 409, "the object has been modified")
        return self._store(target, _merge_patch(current, body))

    def _subresource(self, call: Call, path: str, body: Any) -> dict:
        if call.resource != "statefulsets" or call.subresource != "scale":
            raise NotImplementedError(f"the fake cluster does not answer {call.method} {path}")
        target = f"{call.collection}/{call.name}"
        current = self.objects.get(target)
        if current is None:
            raise _error(path, 404, "not found")
        if call.verb == "patch":
            replicas = ((body or {}).get("spec") or {}).get("replicas")
            if not isinstance(replicas, int) or replicas < 0:
                raise _error(path, 422, "spec.replicas must be a whole number")
            updated = copy.deepcopy(current)
            updated.setdefault("spec", {})["replicas"] = replicas
            current = self._store(target, updated)
        elif call.verb != "get":
            raise NotImplementedError(f"the fake cluster does not answer {call.method} {path}")
        return {
            "kind": "Scale",
            "metadata": {
                "name": call.name,
                "namespace": call.namespace,
                "resourceVersion": current["metadata"]["resourceVersion"],
            },
            "spec": {"replicas": int((current.get("spec") or {}).get("replicas") or 0)},
            "status": {"replicas": int((current.get("status") or {}).get("replicas") or 0)},
        }

    def _delete(self, call: Call, path: str) -> dict:
        if call.resource != "namespaces":
            raise NotImplementedError(f"the fake cluster does not delete {call.resource}")
        target = f"/api/v1/namespaces/{call.name}"
        current = self.objects.get(target)
        if current is None:
            raise _error(path, 404, "not found")
        if "deletionTimestamp" not in current["metadata"]:
            current["metadata"]["deletionTimestamp"] = f"t{self._version}"
            current.setdefault("status", {})["phase"] = "Terminating"
            self._store(target, current)
        return copy.deepcopy(self.objects[target])

    # ── The admission policies modelled ─────────────────────────────────────────────────────────────────────────

    def _admission(self, call: Call, body: Any) -> list[str]:
        if call.verb == "delete" and call.resource == "namespaces":
            return self._namespace_delete_refusals(call)
        if call.resource != "secrets" or call.namespace != HOME:
            return []
        if call.verb == "update" and is_shard_name(call.name):
            current = self.objects.get(f"{call.collection}/{call.name}")
            if current is not None:
                base = _base_of(call.name)
                return self._list_update_refusals(
                    base, current, body
                ) + self._shard_update_refusals(base, call.name, current, body)
        if call.verb == "create" and call.account != ADMIN:
            name = (body.get("metadata") or {}).get("name", "")
            if is_shard_name(name) and _base_of(name) != name:
                if self.todays_rules:
                    return ["the provisioner may only create a box's objects"]
                return self._shard_create_refusals(_base_of(name), body)
        return []

    def entries_anywhere(self, base: str) -> list[tuple[str, str]]:
        """Every entry of every shard of a list there is, as the policies read them all (each shard a parameter)."""
        return [
            (key, value)
            for name in shard_names(base)
            for key, value in self.list_entries(name).items()
        ]

    def _namespace_delete_refusals(self, call: Call) -> list[str]:
        name = call.name
        if call.account == REAPER:
            if not BOX_KEYED_NAMESPACE_RE.fullmatch(name):
                return ["only a box-keyed namespace"]
            if name in {key for key, _ in self.entries_anywhere("box-owners")}:
                return ["never a box that has an owner"]
            if name in {value for _, value in self.entries_anywhere("box-map")}:
                return ["never a box in the box map"]
        if call.account == REMOVER:
            if not BOX_NAMESPACE_RE.fullmatch(name):
                return ["only a box namespace"]
            if name not in {key for key, _ in self.entries_anywhere("box-removals")}:
                return ["only a namespace listed in box-removals"]
        return []

    def _shard_create_refusals(self, base: str, body: dict) -> list[str]:
        """A list's next shard made: Opaque, labelled as the lists are, mutable, with no annotations, owner
        references or finalizers, made only once the shard before it exists, and with its first entry only, of the
        list's form and held by no other shard of the list."""
        found: list[str] = []
        meta = body.get("metadata") or {}
        if (
            body.get("type") != "Opaque"
            or meta.get("labels") != LIST_LABELS
            or body.get("immutable")
        ):
            found.append("a new list shard is Opaque, labelled as the lists are, and mutable")
        if meta.get("annotations") or meta.get("ownerReferences") or meta.get("finalizers"):
            found.append("a list shard has no annotations, owner references or finalizers")
        name = meta.get("name", "")
        index = shard_names(base).index(name)
        if f"/api/v1/namespaces/{HOME}/secrets/{shard_names(base)[index - 1]}" not in self.objects:
            found.append("a list shard is made only after the one before it")
        entries = _decoded(body)
        if len(entries) != 1:
            found.append("a new list shard is made with its first entry only")
        if set(entries) & {key for key, _ in self.entries_anywhere(base)}:
            found.append("an id is held in one shard of its list only")
        return found + _entry_form_refusals(base, entries)

    def _shard_update_refusals(self, base: str, name: str, current: dict, body: dict) -> list[str]:
        """What no shard of a list (its base included) may ever take on: owner references or finalizers, or an id
        another of its shards holds; and a later shard (not the base) never an annotation, whichever list."""
        found: list[str] = []
        meta, before = body.get("metadata") or {}, current.get("metadata") or {}
        if any(
            meta.get(k) and meta.get(k) != before.get(k) for k in ("ownerReferences", "finalizers")
        ) or (name != base and meta.get("annotations")):
            found.append("a list shard has no annotations, owner references or finalizers")
        added = set(_decoded(body)) - set(_decoded(current))
        others = {
            key for shard in shard_names(base) if shard != name for key in self.list_entries(shard)
        }
        if added & others:
            found.append("an id is held in one shard of its list only")
        return found

    def _list_update_refusals(self, name: str, current: dict, body: dict) -> list[str]:
        before, after = _decoded(current), _decoded(body)
        found: list[str] = []
        meta_before = {k: current["metadata"].get(k) for k in ("labels", "annotations")}
        meta_after = {k: body.get("metadata", {}).get(k) for k in ("labels", "annotations")}
        if meta_before != meta_after:
            noun = "box map" if name == "box-map" else name
            found.append(f"the {noun}'s labels, annotations and mutability")
        added = {k: v for k, v in after.items() if k not in before}
        changed = {k: v for k, v in after.items() if k in before and before[k] != v}
        removed = [k for k in before if k not in after]

        if name == "box-map":
            removals = {key for key, _ in self.entries_anywhere("box-removals")}
            if removed:
                found.append("an existing box map entry may never change or go")
            if changed:
                if any(before[k] not in removals for k in changed):
                    found.append("an existing box map entry may never change or go")
                    found.append(
                        "an existing box map entry may change only from a namespace in box-removals"
                    )
                if len(changed) > 1:
                    found.append("a re-map changes exactly one entry")
                live = {value for _, value in self.entries_anywhere("box-map")}
                if any(v in live or v in removals for v in changed.values()):
                    found.append(
                        "a re-mapped entry's new namespace is in neither the box map nor box-removals"
                    )
            return found + _entry_form_refusals(name, added)

        if removed or changed:
            found.append("an entry in pool-map, box-owners or box-removals never changes or goes")
            if name in _LIST_NOUN:
                found.append(f"an existing {_LIST_NOUN[name]} entry may never change or go")
        return found + _entry_form_refusals(name, added)


def _base_of(name: str) -> str:
    (base,) = [base for base in LISTS if name in shard_names(base)]
    return base


def _entry_form_refusals(base: str, added: dict[str, str]) -> list[str]:
    """Each list's form for a new entry, in any of its shards."""
    if base == "box-map" and any(
        not UUID_RE.fullmatch(k) or not BOX_NAMESPACE_RE.fullmatch(v) for k, v in added.items()
    ):
        return ["a new entry is a machine id (UUID) to a box namespace"]
    if base == "pool-map" and any(
        not UUID_RE.fullmatch(k) or not BOX_KEYED_NAMESPACE_RE.fullmatch(v)
        for k, v in added.items()
    ):
        return ["a new entry is a pool box id (UUID) to its box-keyed namespace"]
    if base == "box-owners" and any(
        not BOX_KEYED_NAMESPACE_RE.fullmatch(k) or not KEYED_ID_RE.fullmatch(v)
        for k, v in added.items()
    ):
        return ["a new entry is a box-keyed namespace to its owner's keyed id"]
    return []


# ── The services' real clients, wired to a fake cluster ─────────────────────────────────────────────────────────


class _Wired:
    def __init__(self, cluster: FakeCluster, account: str) -> None:
        self._cluster = cluster
        self._account = account

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return self._cluster.handle(self._account, method, path, copy.deepcopy(body))


class OperatorKube(_Wired, OperatorKubeApi):
    pass


class ReaperKube(_Wired, ReaperKubeApi):
    pass


class RemoverKube(_Wired, RemoverKubeApi):
    pass


def operator_kube(cluster: FakeCluster) -> OperatorKubeApi:
    return OperatorKube(cluster, OPERATOR)


def reaper_kube(cluster: FakeCluster) -> ReaperKubeApi:
    return ReaperKube(cluster, REAPER)


def remover_kube(cluster: FakeCluster) -> RemoverKubeApi:
    return RemoverKube(cluster, REMOVER)


class ScalerKube(ScalerKubeApi):
    def __init__(self, cluster: FakeCluster) -> None:
        self._cluster = cluster
        self._template_images = {}

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 0.0) -> dict:
        answer: dict = self._cluster.handle(SCALER, method, path, copy.deepcopy(body))
        return answer


def scaler_kube(cluster: FakeCluster) -> ScalerKubeApi:
    return ScalerKube(cluster)


def image_kube(cluster: FakeCluster) -> BoxImageKubeApi:
    """The operator's image write, as `box_operator_main` wires it: on the operator's own calls."""
    return BoxImageKubeApi(_Wired(cluster, OPERATOR)._call)
