"""The box operator's Core and Kubernetes clients, and its loop (`switch-box-operator`).

It runs in the cluster as one replica in `switch-hosted`, on its own service account (RBAC and the admission policies
are the deployment's), with its own Core credential, which may only claim and report provision actions. Its configuration
is one JSON file (`SWITCH_BOX_OPERATOR_CONFIG`), refused whole if anything in it is off, plus the CA certificate and
the managed settings file it hands each box, both mounted read-only.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import signal
import ssl
import time
from collections.abc import Callable
from dataclasses import replace as with_fields
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from . import list_shards
from .box_image_update import BoxImageKubeApi
from .box_names import REMOVALS_SECRET
from .box_operator import (
    ACTION_ID_RE,
    BIND_FAILURES,
    BOX_OWNERS_SECRET,
    CLAIM_TOKEN_RE,
    EXISTS_UNREAD,
    FAILURES,
    MACHINE_ID_RE,
    NAMESPACE_RE,
    POOL_MAP_SECRET,
    PRESS_HELD_DATA,
    ROLLOUT_CONFIGMAP,
    ROLLOUT_KEY,
    ROLLOUT_PROGRESS_KEY,
    ROLLOUT_RECHECK_S,
    UPDATE_FAILURES,
    BoxMapConflict,
    BoxOperator,
    Refused,
    config_from,
)
from .list_shards import ShardedList, ShardWrite

logger = logging.getLogger(__name__)

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
CALL_TIMEOUT_S = 10.0
# The claim long-polls: Core answers as soon as an action is open, or with nothing (204) after this many seconds.
CLAIM_WAIT_S = 25
IDLE_WAIT_S = 5.0
ERROR_WAIT_S = 15.0
HOME_NAMESPACE = "switch-hosted"
BOX_MAP_SECRET = (
    "box-map"  # one key per box: machine id -> namespace (policy P5 checks it add-only)
)


class NoRedirect(HTTPRedirectHandler):
    """Never follow a redirect: it would carry the bearer to wherever it points. A 3xx is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise HTTPError(req.full_url, code, "redirect refused", headers, fp)


def opener(context: ssl.SSLContext):  # type: ignore[no-untyped-def]
    return build_opener(HTTPSHandler(context=context), NoRedirect())


def read_token(path: Path) -> str:
    """A bearer read fresh on every call: the cluster's projected token rotates (platform), and a renewed Core
    credential is picked up without a restart. Never logged."""
    token = path.read_text().strip()
    if not token:
        raise ValueError("a token file is empty")
    return token


_PATHS = {
    "Namespace": "/api/v1/namespaces",
    "NetworkPolicy": "/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies",
    "ResourceQuota": "/api/v1/namespaces/{ns}/resourcequotas",
    "ServiceAccount": "/api/v1/namespaces/{ns}/serviceaccounts",
    "ConfigMap": "/api/v1/namespaces/{ns}/configmaps",
    "Secret": "/api/v1/namespaces/{ns}/secrets",
    "PersistentVolumeClaim": "/api/v1/namespaces/{ns}/persistentvolumeclaims",
    "StatefulSet": "/apis/apps/v1/namespaces/{ns}/statefulsets",
    "RoleBinding": "/apis/rbac.authorization.k8s.io/v1/namespaces/{ns}/rolebindings",
}


_LISTS = (BOX_MAP_SECRET, POOL_MAP_SECRET, BOX_OWNERS_SECRET, REMOVALS_SECRET)


class OperatorKubeApi:
    """The calls the operator makes, and no others: create (or read back) the fixed objects in a box namespace, and
    read and write the add-only lists' shards. Every namespace is checked against the box pattern before any call."""

    def __init__(self, server: str, token_file: Path, ca_file: str):
        self._server = server.rstrip("/")
        self._token_file = token_file
        self._ctx = ssl.create_default_context(cafile=ca_file)

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        req = Request(
            self._server + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + read_token(self._token_file),
                "Accept": "application/json",
                # The API server takes a PATCH only as a named patch type: the image update is a JSON merge patch.
                "Content-Type": (
                    "application/merge-patch+json" if method == "PATCH" else "application/json"
                ),
            },
        )
        with opener(self._ctx).open(req, timeout=CALL_TIMEOUT_S) as r:
            raw = r.read()
            return json.loads(raw) if raw else None

    def open_list(self, path: str, timeout: float) -> Any:
        """A GET whose reply is read as it streams in (the box StatefulSet LIST, `box_listing`)."""
        req = Request(
            self._server + path,
            method="GET",
            headers={
                "Authorization": "Bearer " + read_token(self._token_file),
                "Accept": "application/json",
            },
        )
        return opener(self._ctx).open(req, timeout=timeout)

    def create_or_get(self, obj: dict) -> dict | None:
        kind, meta = obj["kind"], obj["metadata"]
        ns = meta["name"] if kind == "Namespace" else meta.get("namespace", "")
        if not NAMESPACE_RE.fullmatch(ns):
            raise ValueError("not a box namespace")
        collection = _PATHS[kind].format(ns=quote(ns))
        try:
            self._call("POST", collection, obj)
            return None
        except HTTPError as error:
            if error.code == 409:
                if kind == "Secret":
                    return EXISTS_UNREAD  # never read: the operator has no `get` on Secrets
                return self._call("GET", f"{collection}/{quote(meta['name'])}")
            if error.code in (403, 422):
                raise Refused(error.code) from None
            raise

    def replace(self, obj: dict, resource_version: str) -> dict:
        """PUT a box's `agent-egress` at `resource_version`: the operator's one update, to bring an existing box's
        rule out up to date. Refused on 403 or 422; a 409 (it changed meanwhile) is raised for the next pass."""
        if obj.get("kind") != "NetworkPolicy" or obj["metadata"].get("name") != "agent-egress":
            raise ValueError("only a box's agent-egress is ever replaced")
        ns = obj["metadata"].get("namespace", "")
        if (
            not NAMESPACE_RE.fullmatch(ns)
            or obj["metadata"].get("resourceVersion") != resource_version
        ):
            raise ValueError("not a box namespace")
        path = _PATHS["NetworkPolicy"].format(ns=quote(ns)) + "/agent-egress"
        try:
            return self._call("PUT", path, obj)
        except HTTPError as error:
            if error.code in (403, 422):
                raise Refused(error.code) from None
            raise

    def get_policy(self, namespace: str, name: str) -> dict | None:
        if not NAMESPACE_RE.fullmatch(namespace) or name not in ("agent-egress", "default-deny"):
            raise ValueError("not a box's network policy")
        path = _PATHS["NetworkPolicy"].format(ns=quote(namespace)) + "/" + quote(name)
        try:
            return self._call("GET", path)
        except HTTPError as error:
            if error.code == 404:
                return None
            raise

    def get_box(self, namespace: str) -> dict | None:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a box namespace")
        path = _PATHS["StatefulSet"].format(ns=quote(namespace)) + "/box"
        try:
            return self._call("GET", path)
        except HTTPError as error:
            if error.code == 404:
                return None
            raise

    def admits(self, obj: dict) -> bool | None:
        """A server-side dry run of creating `obj` (a namespace): the admission policies run and nothing is made.
        True when admitted, False when refused (403 or 422), None for anything else (the caller keeps its last
        answer). Logs the status only."""
        if obj.get("kind") != "Namespace" or not NAMESPACE_RE.fullmatch(obj["metadata"]["name"]):
            raise ValueError("only a box namespace is ever checked")
        try:
            self._call("POST", "/api/v1/namespaces?dryRun=All", obj)
            return True
        except HTTPError as error:
            if error.code in (403, 422):
                logger.info("Dry run refused (%d).", error.code)
                return False
            return None
        except (URLError, OSError):
            return None

    def box_map(self) -> tuple[dict[str, str], ShardedList]:
        return self.read_list(BOX_MAP_SECRET)

    def write_box_map(self, boxes: dict[str, str], read: ShardedList) -> None:
        self.write_list(BOX_MAP_SECRET, boxes, read)

    def read_list(self, name: str) -> tuple[dict[str, str], ShardedList]:
        """One of the four add-only lists in `switch-hosted` (`box-map`, `pool-map`, `box-owners`,
        `box-removals`), every shard by name (`list_shards`), with the list as read, which `write_list` takes back.
        An id in two shards with different values is left out of the entries (an alert names it), and is never
        written; every other id is read and written as usual. `box-removals` keeps it all the same: a namespace
        retired twice is retired."""
        if name not in _LISTS:
            raise ValueError("not one of the operator's lists")
        read = list_shards.read_list(
            name,
            lambda shard: self._call("GET", f"/api/v1/namespaces/{HOME_NAMESPACE}/secrets/{shard}"),
            list_shards.decode_lenient,
        )
        entries = dict(read.entries)
        if name == REMOVALS_SECRET:
            entries.update({key: min(found) for key, found in read.conflicts.items()})
        return entries, read

    def write_list(self, name: str, data: dict[str, str], read: ShardedList) -> None:
        """`data` is the list as read with one entry added or changed. It goes into the shard `plan_write` picks:
        replaced whole at the version read (a 409 means someone wrote between: read again), or made new when the
        newest is sealed (a 409 means someone made it first: read again). An existing shard keeps its labels and
        annotations, which the cluster's policy holds it to; a shard made new is `Opaque` with `SHARD_LABELS`
        only (nothing copied from the base), never an annotation. If the cluster refuses making `<list>-1` (its rules don't name shards yet), the
        entry goes into the base past its seal instead, as before shards."""
        if name not in _LISTS or read.base != name:
            raise ValueError("not one of the operator's lists")
        if name == REMOVALS_SECRET:
            data = {key: value for key, value in data.items() if key not in read.conflicts}
        planned = list_shards.plan_write(read, data)
        try:
            self._write_shard(name, planned, read)
        except HTTPError as error:
            if planned.replaces is not None or planned.index != 1 or error.code not in (403, 422):
                if planned.index > 0 and error.code in (403, 422):
                    list_shards.shard_refused(planned.name, error.code)
                raise
            list_shards.shard_refused(planned.name, error.code)
            # Today's cluster: the base, past its seal, as before shards.
            self._write_shard(
                name, list_shards.plan_write(with_fields(read, shards_allowed=False), data), read
            )

    def _write_shard(self, name: str, planned: ShardWrite, read: ShardedList) -> None:
        if planned.replaces is not None:
            metadata: dict[str, Any] = {
                "resourceVersion": planned.replaces.version,
                **{key: dict(value) for key, value in planned.replaces.meta.items()},
            }
        else:
            # A fixed set, never the base's: no other tool's labels or annotations on a shard it didn't make.
            metadata = {"labels": dict(list_shards.SHARD_LABELS)}
        body: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": planned.name, "namespace": HOME_NAMESPACE, **metadata},
            "type": "Opaque",
            "data": {
                key: base64.b64encode(value.encode()).decode()
                for key, value in planned.entries.items()
            },
        }
        collection = f"/api/v1/namespaces/{HOME_NAMESPACE}/secrets"
        try:
            if planned.replaces is None:
                self._call("POST", collection, body)
                logger.info("List %s: shard %s made.", name, planned.name)
            else:
                self._call("PUT", f"{collection}/{planned.name}", body)
        except HTTPError as error:
            if error.code == 409:
                raise BoxMapConflict() from None
            raise

    def rollout_state(self) -> tuple[str | None, str | None]:
        """The update pass's saved progress (`box-rollout` in the home namespace) and its resourceVersion, or
        (None, None) when it was never saved."""
        try:
            cm = self._call(
                "GET", f"/api/v1/namespaces/{HOME_NAMESPACE}/configmaps/{ROLLOUT_CONFIGMAP}"
            )
        except HTTPError as error:
            if error.code == 404:
                return None, None
            raise
        state = (cm.get("data") or {}).get(ROLLOUT_KEY)
        return (state if isinstance(state, str) else None), cm["metadata"]["resourceVersion"]

    def rollout_progress(self) -> str | None:
        """The rest of the update pass's progress (`ROLLOUT_PROGRESS_KEY` in `box-rollout`), or None when there is
        none (never saved, or saved last by an operator from before, which writes `state` alone)."""
        try:
            cm = self._call(
                "GET", f"/api/v1/namespaces/{HOME_NAMESPACE}/configmaps/{ROLLOUT_CONFIGMAP}"
            )
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        progress = (cm.get("data") or {}).get(ROLLOUT_PROGRESS_KEY)
        return progress if isinstance(progress, str) else None

    def rollout_press_held(self) -> str | None:
        """The boxes a press moved back (`press_held` in `box-rollout`), or None when there are none saved."""
        try:
            cm = self._call(
                "GET", f"/api/v1/namespaces/{HOME_NAMESPACE}/configmaps/{ROLLOUT_CONFIGMAP}"
            )
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        held = (cm.get("data") or {}).get(PRESS_HELD_DATA)
        return held if isinstance(held, str) else None

    def write_rollout_state(
        self,
        state: str,
        resource_version: str | None,
        progress: str | None,
        press_held: str | None = None,
    ) -> str:
        """Saves the update pass's progress, `state` and (when given) `progress` and the boxes a press moved back
        (`press_held`) beside it: made the first time, then replaced at the version read (a 409 means another
        operator wrote meanwhile: BoxMapConflict, read again). Returns the new resourceVersion."""
        path = f"/api/v1/namespaces/{HOME_NAMESPACE}/configmaps"
        data = {ROLLOUT_KEY: state}
        if progress is not None:
            data[ROLLOUT_PROGRESS_KEY] = progress
        if press_held:
            data[PRESS_HELD_DATA] = press_held
        body: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": ROLLOUT_CONFIGMAP, "namespace": HOME_NAMESPACE},
            "data": data,
        }
        try:
            if resource_version is None:
                written = self._call("POST", path, body)
            else:
                body["metadata"]["resourceVersion"] = resource_version
                written = self._call("PUT", f"{path}/{ROLLOUT_CONFIGMAP}", body)
        except HTTPError as error:
            if error.code == 409:
                raise BoxMapConflict() from None
            raise
        version = ((written or {}).get("metadata") or {}).get("resourceVersion")
        if isinstance(version, str):
            return version
        # An answer without its version (the API server always sends it): read it back.
        _, read = self.rollout_state()
        if read is None:
            raise ValueError("the saved progress went missing")
        return read

    def volumes_left(self, namespace: str) -> list[str]:
        """The persistent volumes that still name a claim in `namespace`, each as `name (phase, reclaim policy)`, so a
        removal stuck on a kept volume says which (read only: `list` on volumes)."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a box namespace")
        listed = self._call("GET", "/api/v1/persistentvolumes") or {}
        return sorted(
            "{} ({}, {})".format(
                (pv.get("metadata") or {}).get("name") or "unnamed",
                (pv.get("status") or {}).get("phase") or "unknown",
                (pv.get("spec") or {}).get("persistentVolumeReclaimPolicy") or "unknown",
            )
            for pv in listed.get("items") or []
            if ((pv.get("spec") or {}).get("claimRef") or {}).get("namespace") == namespace
        )

    def get_namespace(self, name: str) -> dict | None:
        if not NAMESPACE_RE.fullmatch(name):
            raise ValueError("not a box namespace")
        try:
            return self._call("GET", f"/api/v1/namespaces/{quote(name)}")
        except HTTPError as error:
            if error.code == 404:
                return None
            raise


class OperatorCoreApi:
    """The operator's two Core calls, on its own credential (never the controller's), which Core accepts on these
    two routes only."""

    def __init__(self, base_url: str, token_file: Path, ca_file: str | None):
        self._base = base_url.rstrip("/") + "/gateway/hosted-provisioner"
        self._token_file = token_file
        self._ctx = ssl.create_default_context(cafile=ca_file)

    def _call(
        self,
        path: str,
        body: dict | None = None,
        method: str = "POST",
        claim_token: str | None = None,
        timeout: float = CALL_TIMEOUT_S,
    ) -> Any:
        headers = {
            "Authorization": "Bearer " + read_token(self._token_file),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if claim_token is not None:
            headers["X-Claim-Token"] = claim_token  # only on the two bind calls; never logged
        req = Request(
            self._base + path,
            method=method,
            data=json.dumps(body or {}).encode() if method == "POST" else None,
            headers=headers,
        )
        with opener(self._ctx).open(req, timeout=timeout) as r:
            if r.status == 204:
                return None
            raw = r.read()
            return json.loads(raw) if raw else None

    def claim(self, report: dict | None = None, wait: bool = True) -> dict | None:
        """Core's next action, telling it this build's template revision and capabilities, waiting up to
        `CLAIM_WAIT_S` for one (a Core from before answers at once). Unknown keys in the answer are ignored
        (`ProvisionAction.parse`)."""
        wait_s = CLAIM_WAIT_S if wait else 0
        return self._call(f"/claim?wait_s={wait_s}", report, timeout=wait_s + CALL_TIMEOUT_S)

    def _checked(self, action_id: str, claim_token: str) -> str:
        if not ACTION_ID_RE.fullmatch(action_id) or not CLAIM_TOKEN_RE.fullmatch(claim_token):
            raise ValueError("an action id or claim token out of form")
        return f"/actions/{quote(action_id)}"

    def is_open(self, action_id: str, claim_token: str) -> bool:
        """The re-check before B4: whether this bind is still this claim's, and open."""
        answer = self._call(
            self._checked(action_id, claim_token), method="GET", claim_token=claim_token
        )
        return isinstance(answer, dict) and answer.get("open") is True

    def step(self, action_id: str, claim_token: str, step: str) -> bool:
        """Records a step with Core before doing it (`owner_writing` before B2). False on Core's 409: the bind isn't
        open, so the step mustn't happen."""
        if step != "owner_writing":
            raise ValueError("not a step Core takes")
        try:
            self._call(
                self._checked(action_id, claim_token) + "/steps",
                {"step": step},
                claim_token=claim_token,
            )
            return True
        except HTTPError as error:
            if error.code == 409:
                return False
            raise

    def rollout_health(self, report: dict) -> dict | None:
        """Core's word on the health of the boxes the update pass is checking (box namespaces, never a person).
        HTTPError 404 from a Core from before."""
        answer = self._call("/rollout/health", report)
        return answer if isinstance(answer, dict) else None

    def removal_claim(self) -> dict | None:
        """The next box named for removal, claimed for its lease, or None (204)."""
        answer = self._call("/removals/claim", {})
        return answer if isinstance(answer, dict) else None

    def removal_gone(self, machine_id: str, claim_token: str) -> bool:
        """Confirms a removal with its claim's token. False on Core's 409 (not this claim's, or not named any more)."""
        if not MACHINE_ID_RE.fullmatch(machine_id) or not CLAIM_TOKEN_RE.fullmatch(claim_token):
            raise ValueError("a machine id or claim token out of form")
        try:
            self._call(f"/removals/{machine_id}/gone", {"claim_token": claim_token})
            return True
        except HTTPError as error:
            if error.code == 409:
                return False
            raise

    def result(
        self,
        action_id: str,
        claim_token: str,
        result: str,
        namespace: str | None,
        failed_at: str | None,
    ) -> None:
        # Checks that hold under `python -O` too: never send anything out of form.
        if not ACTION_ID_RE.fullmatch(action_id) or not CLAIM_TOKEN_RE.fullmatch(claim_token):
            raise ValueError("an action id or claim token out of form")
        if result not in ("done", "failed") or (
            failed_at is not None and failed_at not in FAILURES + BIND_FAILURES + UPDATE_FAILURES
        ):
            raise ValueError("a result or failure code out of form")
        self._call(
            f"/actions/{quote(action_id)}/result",
            {
                "claim_token": claim_token,
                "result": result,
                "namespace": namespace,
                "failed_at": failed_at,
            },
        )


def run(
    operator: BoxOperator,
    stop: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Claims and makes boxes until stopped. An error is logged by its type only and retried after a pause: an
    unfinished action's lease runs out, and the next claim carries on from its recorded step."""
    while not stop():
        started = time.monotonic()
        try:
            busy = operator.run_once()
        except (HTTPError, URLError, OSError, ValueError, KeyError) as error:
            status = getattr(error, "code", None)
            logger.warning(
                "Box operator round failed: %s%s",
                type(error).__name__,
                f" {status}" if status else "",
            )
            sleep(ERROR_WAIT_S)
            continue
        # An empty long-poll already waited; one that came back at once (a Core from before) needs the pause.
        if not busy and time.monotonic() - started < CLAIM_WAIT_S / 2:
            sleep(IDLE_WAIT_S)


def start_line(config: Any) -> str:
    """The operator's one start line: its ceiling, its default size and the configured size names (sorted, names
    only). Its form is fixed, so a deploy step can read back which size new boxes are made at."""
    return (
        f"Box operator on: ceiling={config.ceiling} default_size={config.default_size}"
        f" sizes={','.join(sorted(config.sizes))}"
    )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        config_path = Path(os.environ["SWITCH_BOX_OPERATOR_CONFIG"])
        ca_cert = Path(os.environ["SWITCH_BOX_OPERATOR_BOX_CA"]).read_text()
        settings = Path(os.environ["SWITCH_BOX_OPERATOR_MANAGED_SETTINGS"]).read_text()
        core_url = os.environ["SWITCH_BOX_OPERATOR_CORE_URL"]
        core_token_file = Path(os.environ["SWITCH_BOX_OPERATOR_CORE_TOKEN_FILE"])
    except KeyError as missing:
        logger.error("%s is not set", missing)
        return 2
    config = config_from(json.loads(config_path.read_text()), ca_cert, settings)
    core_ca = os.environ.get("SWITCH_BOX_OPERATOR_CORE_CA") or None
    server = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
    kube = OperatorKubeApi(server, SA_DIR / "token", str(SA_DIR / "ca.crt"))
    core = OperatorCoreApi(core_url, core_token_file, core_ca)
    # The update pass moves asleep boxes to the configured image, through the one write the cluster lets it make.
    operator = BoxOperator(
        core,
        kube,
        config,
        rollout_kube=BoxImageKubeApi(
            kube._call,
            kube.open_list,
            every_s=ROLLOUT_RECHECK_S,
            stale_s=3 * ROLLOUT_RECHECK_S,
            background=True,
        ),
    )
    stopping = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.__setitem__("now", True))
    logger.info("%s", start_line(config))
    run(operator, stop=lambda: stopping["now"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
