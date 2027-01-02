"""Scale a user's Kubernetes box to match the machine Core wants.

Core already decides when a hosted machine should sleep (its idle sweep) and wake
(a message for one of its agents). For a machine that is a Kubernetes box rather
than an EC2 instance, this loop is the cloud side: it scales the user's `box`
StatefulSet to 1 when Core wants the machine running, to 0 when Core wants it
stopped, and reports what it sees back to Core. The disk (a PVC) is never
touched, so a stopped box keeps everything.

It may only read and scale one StatefulSet named `box` in the namespaces it is
given (a Role per namespace). For the eviction watch it also lists and watches
the box pods and the namespace's events, and creates Warning events: it never
deletes anything, and never creates anything else.
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import logging
import ssl
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import UUID

from . import list_shards
from .box_listing import PAGE_TIMEOUT_S, BoxLister, slim
from .box_names import KNOWN_BOX_NAMESPACE_RE, is_box_keyed
from .cluster_watch import ClusterWatch, RestartCounter, box_image, box_node, template_image
from .evictions import EvictionWatch, status_document
from .registration_codes import REGISTERED_KEY, REGISTERED_VALUE, RegistrationCodes
from .start_steps import StartStepWatch
from .starter_nudge import StarterNudge

logger = logging.getLogger(__name__)

BOX = "box"
# The box StatefulSet's one pod, read by name (never listed).
BOX_POD = "box-0"
ENROL_SECRET = "switch-enrol"  # the box reads its one-time registration code from here at boot
ENROL_KEY = "code"
STARTER = "starter"  # template t2's init container (`box_operator._starter`)
# The one annotation the scaler may set on a box pod (`starter_nudge.py`): a time in whole seconds, never a value
# from the Secrets it nudges for. Napoleon's admission fence lets this identity change it and nothing else.
NUDGE_ANNOTATION = "switch.dev/nudge"
ENROL_TIMEOUT_S = 10.0
# Every call the workers' round makes is capped, so a slow or unreachable API
# costs that call a few seconds and the round moves on, never minutes: the
# scaler, eviction watch, cluster report and restarts all share one loop.
KUBE_CALL_TIMEOUT_S = 5.0
CORE_CALL_TIMEOUT_S = 10.0
# The full round's box StatefulSet LIST (`box_listing`): taken at most this often, rounds in between reusing it, and
# while it backs off after a failure, its last snapshot used up to this old.
LIST_EVERY_S = 60.0
LIST_STALE_S = 600.0
RUNNING, STOPPED = "running", "stopped"
# What the readers accept from the box map: exact box-keyed names, and person-keyed ones as before (`box_names`).
NAMESPACE_RE = KNOWN_BOX_NAMESPACE_RE
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class CoreRefused(RuntimeError):
    """Core answered a call with an HTTP error status (`status`). Its text names the path and status only."""

    def __init__(self, path: str, status: int, reason: object):
        super().__init__(f"Core call {path} failed: HTTP Error {status}: {reason}")
        self.status = status


class ScalerConfigError(ValueError):
    pass


class BoxMapRead(dict[str, str]):
    """The box map as read: machine id to namespace, and the machine ids it can't say for (`unsure`: each held in two
    shards with different namespaces). An unsure id is in no box's map, but is never reported missing either."""

    def __init__(self, entries: Mapping[str, str], unsure: frozenset[str] = frozenset()):
        super().__init__(entries)
        self.unsure = unsure


def load_boxes(path: Path) -> dict[str, str]:
    """The scaler's own machine-to-namespace map. Core never chooses a namespace.

    Either a 0600 JSON file (on the Mac), or the `box-map` Secret mounted as a
    directory (in the cluster): one file per box, named by machine id and
    holding its namespace. Refuses a file others can read or write, a namespace
    that isn't a user box namespace, a machine id that isn't a UUID, or a
    namespace listed twice.
    """
    if path.is_dir():
        return _boxes_from_dir(path)
    if path.stat().st_mode & 0o077:
        raise ScalerConfigError("the box map must be readable by its owner only (0600)")
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict) or not raw:
        raise ScalerConfigError("the box map must be a non-empty object of machine id to namespace")
    boxes: dict[str, str] = {}
    for machine_id, namespace in raw.items():
        if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace):
            raise ScalerConfigError(f"not a user box namespace: {namespace!r}")
        boxes[str(UUID(machine_id))] = namespace
    if len(set(boxes.values())) != len(boxes):
        raise ScalerConfigError("a namespace is listed more than once")
    return boxes


def load_box_map(path: Path) -> BoxMapRead:
    """`load_boxes` for the mounted box map and every shard mounted beside it (`<path>-1`, `<path>-2`, …), read in
    order until the first not there (`list_shards.read_mounted`). A machine id in two shards with different
    namespaces is left out and named `unsure`; a namespace listed twice refuses the map, as within one shard."""
    read = list_shards.read_mounted("box-map", path, load_boxes)
    boxes = BoxMapRead(read.entries, frozenset(read.conflicts))
    if len(set(boxes.values())) != len(boxes):
        raise ScalerConfigError("a namespace is listed more than once")
    return boxes


def _boxes_from_dir(path: Path) -> dict[str, str]:
    """The mounted `box-map` Secret: Kubernetes adds hidden `..data` entries and
    links each key to its file, so only the visible names count, and each file's
    own mode is checked. An empty map is allowed here: a new cluster has no boxes
    until the box operator makes the first."""
    boxes: dict[str, str] = {}
    for entry in sorted(path.iterdir()):
        if entry.name.startswith("."):
            continue
        target = entry.resolve()
        # Each key links into the mount's own `..data`; anything resolving outside it is refused.
        if not target.is_relative_to(path.resolve()):
            raise ScalerConfigError(f"a box map entry points outside the mount: {entry.name!r}")
        # Kubernetes mounts a Secret with the pod's fsGroup able to read it (0440 here), so group read is
        # allowed; group write, and anything for others, is refused.
        if target.stat().st_mode & 0o037:
            raise ScalerConfigError(
                "the box map must be readable by its owner and group only (0440 at most)"
            )
        namespace = target.read_text().strip()
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ScalerConfigError(f"not a user box namespace: {namespace!r}")
        try:
            boxes[str(UUID(entry.name))] = namespace
        except ValueError:
            raise ScalerConfigError(f"not a machine id: {entry.name!r}") from None
    if len(set(boxes.values())) != len(boxes):
        raise ScalerConfigError("a namespace is listed more than once")
    return boxes


def removals_from_secret(secret: Any) -> dict[str, str]:
    """`box-removals` as the API returns it: retired box namespace to machine id. Entries that aren't a box namespace
    are skipped (the list only ever retires; a bad entry must not stop the boxes that are live)."""
    data = (secret.get("data") if isinstance(secret, dict) else None) or {}
    out: dict[str, str] = {}
    for key, value in data.items() if isinstance(data, dict) else ():
        if not NAMESPACE_RE.fullmatch(str(key)):
            continue
        try:
            out[str(key)] = base64.b64decode(str(value), validate=True).decode().strip()
        except (ValueError, UnicodeDecodeError):
            continue
    return out


def boxes_from_secret(secret: Any) -> dict[str, str]:
    """The `box-map` Secret as the API returns it (read by name): machine id to namespace, each value
    base64-decoded strictly. Refused whole, as the mounted map is, if any entry is off. An empty map
    is allowed: a new cluster has no boxes until the box operator makes the first."""
    data = secret.get("data") if isinstance(secret, dict) else None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ScalerConfigError("the box map is not machine ids to namespaces")
    boxes: dict[str, str] = {}
    for key, value in data.items():
        try:
            namespace = base64.b64decode(str(value), validate=True).decode().strip()
        except (ValueError, UnicodeDecodeError):
            raise ScalerConfigError("a box map value is not valid base64 text") from None
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ScalerConfigError("a box map entry is not a user box namespace")
        try:
            boxes[str(UUID(str(key)))] = namespace
        except ValueError:
            raise ScalerConfigError("a box map key is not a machine id") from None
    if len(set(boxes.values())) != len(boxes):
        raise ScalerConfigError("a namespace is listed more than once")
    return boxes


def check_core_origin(origin: str) -> str:
    """The controller token only goes to Core over HTTPS, or to the local tunnel."""
    url = urlsplit(origin)
    if url.scheme == "https" or (url.scheme == "http" and url.hostname in LOOPBACK):
        return origin
    raise ScalerConfigError(
        "Core's address must be https://, or http:// on this machine (the tunnel)"
    )


class Kube(Protocol):
    def scale(self, namespace: str) -> tuple[int, int]: ...  # (spec replicas, ready replicas)
    def set_replicas(self, namespace: str, replicas: int) -> None: ...


class Core(Protocol):
    def machines(self) -> list[dict[str, Any]]: ...
    def observe(
        self,
        machine_id: str,
        state: str,
        revision: int,
        error: str | None = None,
        evictions: int | None = None,
        restarts: int | None = None,
        node: str | None = None,
        error_code: str | None = None,
        image: str | None = None,
        usage: dict[str, int] | None = None,
        start_steps: dict[str, float] | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class Step:
    machine_id: str
    namespace: str
    desired: str
    replicas: int
    ready: int
    action: str | None  # "scale_up", "scale_down" or None
    observed: str
    waiting_for_room: bool = False


def _report_key(observed: str, waiting_for_room: bool, revision: int, core_state: Any) -> str:
    """What `last_observed` keeps for a box Core took a report on: what was reported (the state, and whether it's
    waiting for room), the revision it was reported at, and the state Core listed the machine in. A box is reported
    again when any of them moves: a new revision (Core needs `running` at it, or it times the start out) and a
    state Core changed on its own (an error it timed out) are not the box changing, but Core still has to hear it."""
    return f"{observed}{':room' if waiting_for_room else ''}@{revision}/{core_state}"


def decide(desired: str, replicas: int, ready: int) -> tuple[str | None, str]:
    """What to do for one box, and what to tell Core. Pure, so it is tested alone."""
    if desired == RUNNING:
        if replicas == 0:
            return "scale_up", "provisioning"
        return None, "running" if ready >= 1 else "provisioning"
    # Stopped, retained (an agentless box kept for its retention days) and
    # deleted all mean the box is not wanted running: it is scaled to 0 and
    # reported as stopped, its disk kept. This loop never deletes anything
    # (the Kube it is given can only scale): what happens to a retained or
    # deleted box's disk is not its decision.
    if replicas >= 1:
        return "scale_down", "stopping"
    return None, "stopped" if ready == 0 else "stopping"


START_LIMIT_S = 180.0
# How long a box being stopped is looked at by every fast pass, until its pod is gone: past it, by full rounds only.
STOP_LIMIT_S = 180.0
BOX_MISSING = "box_missing"
BOX_MISSING_ERROR = "This machine's box is missing from the cluster."
START_TIMEOUT_ERROR = "The box did not become ready within 3 minutes of starting."
# Waiting for room: the box's pod is Pending and the scheduler can't place it (no node with room yet; the autoscaler
# adds one in 1½ to 3 minutes). That time doesn't count against the start limit, which starts once the pod is placed.
# It has its own cap: with the start limit after it, the whole wait stays within Core's connect timeout.
ROOM_LIMIT_S = 360.0
NO_ROOM_ERROR = "There was no room in the cluster for the box within 6 minutes."
# The code that goes with it, so Core can tell "gave up waiting for room" (the cluster at its machine limit) from a box
# that failed: Core shows its own cap message with Retry. A Core without the code refuses it (422); the observation then
# goes as `machine_needs_attention`, and the code isn't sent again for an hour (`RoomSignal`, reused).
NO_ROOM_CODE = "no_room"
# Boxes Core says may not keep their proxy login (its `egress: false`: a start given up on past its grace, or a box
# being deleted). The scaler writes their namespaces, keys only, into this ConfigMap in `switch-hosted` each full pass,
# and the egress lists leave them out. Only the scaler writes it (the cluster's rule); a sleeping box is never in it.
EGRESS_HELD_CONFIGMAP = "egress-held"
# Core's machine connect timeout (10 minutes; `_connect_timed_out` in Core's hosted controller sweep). Not used to
# decide anything here: room plus start must fit inside it, which a test checks, and Core pins its side too.
CORE_CONNECT_TIMEOUT_S = 600.0
ROOM_FIELD_RETRY_S = 3600.0


class RoomSignal:
    """Whether to send `waiting_for_room` to Core. A Core without hosted agents v2's field refuses it (422); the
    observation then goes without it, and it isn't sent again for an hour (or until a restart), so no pass sends a
    request that's bound to be refused."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._refused_until = 0.0

    def allowed(self) -> bool:
        return self._clock() >= self._refused_until

    def refused(self) -> None:
        self._refused_until = self._clock() + ROOM_FIELD_RETRY_S


def unschedulable(pods: list[dict[str, Any]]) -> bool:
    """The box's pod is Pending and the scheduler has said it can't be placed (`PodScheduled` False, reason
    `Unschedulable`)."""
    for pod in pods:
        status = pod.get("status") or {}
        if status.get("phase") != "Pending":
            continue
        for condition in status.get("conditions") or []:
            if (
                condition.get("type") == "PodScheduled"
                and condition.get("status") == "False"
                and condition.get("reason") == "Unschedulable"
            ):
                return True
    return False


def starter_waiting(pods: list[dict[str, Any]]) -> bool:
    """The box's pod is in its starter container (template t2), still waiting for its code or mark and its login."""
    for pod in pods:
        for status in (pod.get("status") or {}).get("initContainerStatuses") or []:
            if status.get("name") == STARTER and "running" in (status.get("state") or {}):
                return True
    return False


def _observe(
    core: Any,
    machine_id: str,
    observed: str,
    revision: int,
    error: str | None,
    evictions: int | None,
    facts: dict[str, Any],
    watch: Any,
    box_facts: Any,
    waiting_for_room: bool = False,
    room: RoomSignal | None = None,
    error_code: str | None = None,
    code_signal: RoomSignal | None = None,
    start_steps: dict[str, float] | None = None,
    steps_signal: RoomSignal | None = None,
) -> bool:
    """Tell Core what the box is doing, and say whether Core took it. With hosted agents v2 off, Core refuses v2's
    fields (`evictions`, `restarts`, `node`) with a 422, as upstream refuses any unknown field: the observation then
    goes again with upstream's fields only, and those facts stay owed. Any other failure is logged by type and goes
    no further than this box."""
    room_field = waiting_for_room and (room is None or room.allowed())
    code = (
        error_code
        if error and error_code and (code_signal is None or code_signal.allowed())
        else None
    )
    steps = (
        start_steps if start_steps and (steps_signal is None or steps_signal.allowed()) else None
    )
    try:
        if evictions is None and not facts and not room_field and code is None and steps is None:
            core.observe(machine_id, observed, revision, error)
            return True
        try:
            core.observe(
                machine_id,
                observed,
                revision,
                error,
                **({"evictions": evictions} if evictions is not None else {}),
                **facts,
                **({"waiting_for_room": True} if room_field else {}),
                **({"error_code": code} if code is not None else {}),
                **({"start_steps": steps} if steps is not None else {}),
            )
        except CoreRefused as refused:
            if refused.status != 422:
                raise
            if room_field and room is not None:
                room.refused()
            if steps is not None and steps_signal is not None:
                steps_signal.refused()
            if code is not None and code_signal is not None:
                code_signal.refused()
            core.observe(machine_id, observed, revision, error)
            return True
        # Accepted (a refused call raises): only what came after is still owed.
        if evictions is not None and watch is not None:
            watch.reported(machine_id, evictions)
        if box_facts is not None and facts:
            box_facts.reported(machine_id, facts["restarts"])
        return True
    except Exception as exc:
        logger.warning(
            "Machine %s: Core did not take its observation (%s); the pass goes on.",
            machine_id,
            type(exc).__name__,
        )
        return False


_CPU_UNITS = {"n": 1e-6, "u": 1e-3, "m": 1.0, "": 1000.0}
_MEMORY_UNITS = {
    "": 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}


def _millicores(quantity: str) -> int | None:
    number = quantity.rstrip("num")
    try:
        return round(float(number) * _CPU_UNITS[quantity[len(number) :]])
    except (KeyError, ValueError):
        return None


def _bytes(quantity: str) -> int | None:
    for suffix in ("Ki", "Mi", "Gi", "Ti", "k", "M", "G"):
        if quantity.endswith(suffix):
            number, unit = quantity[: -len(suffix)], suffix
            break
    else:
        number, unit = quantity, ""
    try:
        return int(float(number) * _MEMORY_UNITS[unit])
    except ValueError:
        return None


def box_usage(kube: Any, namespace: str, pods: list[Mapping[str, Any]]) -> dict[str, int] | None:
    """The box pod's CPU and memory, summed over its containers, and their limits from its spec, for the
    observation's `usage`. None when the cluster has no metrics for it, or anything doesn't read as a quantity:
    usage is reported or not, never guessed."""
    if not hasattr(kube, "box_metrics"):
        return None
    try:
        metrics = kube.box_metrics(namespace)
    except Exception as exc:
        logger.warning("Box usage not read (%s).", type(exc).__name__)
        return None
    if not metrics:
        return None
    cpu = memory = 0
    for container in metrics.get("containers") or []:
        c = _millicores(str((container.get("usage") or {}).get("cpu", "")))
        m = _bytes(str((container.get("usage") or {}).get("memory", "")))
        if c is None or m is None:
            return None
        cpu, memory = cpu + c, memory + m
    usage = {"cpu_millicores": cpu, "memory_bytes": memory}
    limits_cpu = limits_memory = 0
    for pod in pods[:1]:
        for container in (pod.get("spec") or {}).get("containers") or []:
            limits = (container.get("resources") or {}).get("limits") or {}
            c = _millicores(str(limits.get("cpu", ""))) if "cpu" in limits else None
            m = _bytes(str(limits.get("memory", ""))) if "memory" in limits else None
            limits_cpu += c or 0
            limits_memory += m or 0
    if limits_cpu:
        usage["cpu_limit_millicores"] = limits_cpu
    if limits_memory:
        usage["memory_limit_bytes"] = limits_memory
    return usage


def _pods_of(kube: Any, watch: Any, machine_id: str, namespace: str) -> list[dict[str, Any]] | None:
    """The box's pod as the eviction watch just listed it, or read by its name. None when neither can: then
    there are no steps to send, and the start still goes on."""
    if watch is not None and machine_id in watch.last_pods:
        return list(watch.last_pods[machine_id])
    if not hasattr(kube, "box_pods"):
        return None
    try:
        return list(kube.box_pods(namespace))
    except Exception as exc:
        logger.warning(
            "Machine %s: its pod wasn't readable for its start steps (%s).",
            machine_id,
            type(exc).__name__,
        )
        return None


def reconcile_once(
    core: Core,
    kube: Kube,
    boxes: dict[str, str],
    waiting: dict[str, float] | None = None,
    now: Callable[[], float] = time.monotonic,
    place: Callable[[str], None] | None = None,
    rebalance: Callable[[list[dict[str, Any]], dict[str, str]], None] | None = None,
    codes: RegistrationCodes | None = None,
    watch: EvictionWatch | None = None,
    box_facts: RestartCounter | None = None,
    listed: list[dict[str, Any]] | None = None,
    only: Collection[str] | None = None,
    last_observed: dict[str, str] | None = None,
    map_read: bool = True,
    reported_missing: dict[str, int] | None = None,
    still_unmapped: Callable[[str], bool] | None = None,
    room_since: dict[str, float] | None = None,
    room: RoomSignal | None = None,
    no_room: RoomSignal | None = None,
    held: set[str] | None = None,
    start_steps: StartStepWatch | None = None,
    steps_signal: RoomSignal | None = None,
    nudge: StarterNudge | None = None,
    stopping: dict[str, float] | None = None,
) -> list[Step]:
    """One pass over the machines Core lists that map to a box namespace.

    A box changing state (being scaled, starting, or stopping with its pod still there) is always decided on a read
    of it by name, never on the round's LIST, which can be a minute old; and it is `stopped` only once its pod is
    gone (`pods_left`), not as soon as it stops being ready. `stopping`, given by the workers, remembers since when
    each box has been stopping, so the fast passes look at it until it has stopped.

    The fast passes (`workers_main`) give two more: `listed`, Core's machine
    list they already read, so it isn't read twice; and `only`, the machine ids
    to look at (the boxes starting or waking), every other box left to the
    next full round. `last_observed`, given by full rounds and fast passes
    alike, keeps what Core took for each box (`_report_key`), so a box whose
    state hasn't changed isn't reported again, every 2 s or every round. A
    report Core didn't take is forgotten, so the next pass sends it again.

    `box_missing`: a machine Core lists with `box_expected: true` (Core counts its box as made) and wants
    running, whose box isn't there: no entry in the box map, when `map_read` says this round's read of it
    succeeded (a kept, older map never counts) and `still_unmapped`, a fresh read made after Core's list,
    confirms it (the operator writes the map entry before it reports the box made, so a box made between the
    round's map read and Core's list is in the fresh read), or a 404 on its `box` StatefulSet (any other error is a failed
    step). It is reported as `error` with the code `box_missing`, at most once per machine per revision
    (`reported_missing`), and Core decides what to do. Never for a box Core doesn't want running.

    `waiting` remembers, across passes, since when each box has been wanted
    running but not ready. Past 3 minutes the box is reported to Core as an
    error instead of being waited on for ever.

    `place`, when given, is called with a stopped box's namespace just before
    it is scaled up, to write where it should start (placement). It
    never raises, and the box starts whatever it does.

    `watch`, when given, looks at each box for evictions (`evictions.py`):
    a box pushed off its machine is alerted once, and its count is sent to
    Core in the observation when the watch is set to report it.

    `rebalance`, when given, is called once at the end of the pass with Core's
    machine list and the box map (moves and placeholders). A failure
    there is logged; the pass's scaling is already done.

    `box_facts`, when given with `watch`, counts each box's restarts from the
    pods the watch just listed, and the observation carries them with the
    box's node. Off unless `SWITCH_SCALER_REPORT_BOX_FACTS=1`, since an
    older Core refuses the two fields.

    `codes`, when given, gives a box a live registration code just before its
    first start, restarts one stuck with a dead code, and empties the Secret
    once the box is registered. It never raises.

    `start_steps`, when given, remembers the boxes it saw starting (and when it
    scaled each up), and sends Core each one's cluster steps once, with the
    observation that first reports it running (`start_steps.py`). An older
    Core refuses the field (422): `steps_signal` then holds it back for an hour.

    `nudge`, when given with `codes`, sets a running box's nudge annotation while its starter waits, so the kubelet
    shows it a code or login just written now rather than at its next sync (`starter_nudge.py`). It never raises.
    """
    waiting = {} if waiting is None else waiting
    steps: list[Step] = []
    listed = core.machines() if listed is None else listed
    if only is None:  # only machines Core lists now are remembered
        current = {str(raw.get("machine_id", "")) for raw in listed}
        for kept in (reported_missing, last_observed):
            if kept is not None:
                for gone in set(kept) - current:
                    del kept[gone]
    failed = 0
    for raw in listed:
        machine_id = str(raw.get("machine_id", ""))
        namespace = boxes.get(machine_id)
        if held is not None and namespace is not None and raw.get("egress") is False:
            held.add(
                namespace
            )  # Core says no proxy login; a Core without the field never sends False
        expected = raw.get("box_expected") is True and raw.get("desired_state") == RUNNING
        if namespace is None:
            if (
                expected
                and map_read
                and only is None
                and (
                    reported_missing is None
                    or reported_missing.get(machine_id) != raw.get("revision")
                )
                and (still_unmapped is None or still_unmapped(machine_id))
            ):
                _report_missing(core, raw, reported_missing, "not in the box map")
            continue  # not one of ours
        if only is not None and machine_id not in only:
            continue  # a fast pass: this box waits for the next full round
        desired = raw.get("desired_state")
        revision = raw.get("revision")
        if desired not in (RUNNING, STOPPED, "retained", "deleted") or not isinstance(
            revision, int
        ):
            logger.warning(
                "Machine %s: skipped, Core sent an invalid desired state or revision.", machine_id
            )
            continue
        # One box failing (Kubernetes, or Core) is that box's alone: the pass goes on,
        # so every other box still gets its scale step this pass.
        try:
            try:
                replicas, ready = kube.scale(namespace)
            except HTTPError as exc:
                if exc.code != 404 or not expected:
                    raise
                _report_missing(core, raw, reported_missing, "no box StatefulSet")
                waiting.pop(machine_id, None)  # nothing to wait for: Core decides what happens next
                continue
            if reported_missing is not None:
                reported_missing.pop(machine_id, None)  # there again: a later loss is reported anew
            action, observed = _decide(kube, namespace, desired, replicas, ready)
            reported = _reported_state(last_observed, machine_id)
            changing = (
                action
                or observed in ("provisioning", "stopping")
                or (reported is not None and reported != observed)
            )
            if changing and _listed(kube, namespace):
                # From the LIST, which can be a minute old: a box to be written, one changing state (coming up or
                # going down, whose report Core waits on), or one the list shows other than it was last reported (woken
                # or stopped since the list began), is read again by name and decided on that.
                replicas, ready = kube.scale_now(namespace)  # type: ignore[attr-defined]
                action, observed = _decide(kube, namespace, desired, replicas, ready)
            if action == "scale_up":
                if codes is not None:
                    codes.before_start(machine_id, namespace)
                if place is not None:
                    try:  # placement is a preference: nothing it does may stop a start
                        place(namespace)
                    except Exception as exc:
                        logger.warning(
                            "Machine %s: placement failed (%s); starting it anyway.",
                            machine_id,
                            type(exc).__name__,
                        )
                kube.set_replicas(namespace, 1)
                if start_steps is not None:
                    start_steps.scaled(machine_id)
            elif action == "scale_down":
                kube.set_replicas(namespace, 0)
            if stopping is not None:
                if observed == "stopping":
                    stopping.setdefault(machine_id, now())
                else:
                    stopping.pop(machine_id, None)
            if action:
                logger.info(
                    "Machine %s: %s %s/%s (Core wants %s).",
                    machine_id,
                    action,
                    namespace,
                    BOX,
                    desired,
                )
            evictions = None
            facts: dict[str, Any] = {}
            if watch is not None:
                watch.check(machine_id, namespace)
                if watch.report_to_core:
                    evictions = watch.unreported(machine_id)
                if box_facts is not None and machine_id in watch.last_pods:
                    pods = watch.last_pods[machine_id]
                    box_facts.see(machine_id, pods)
                    facts = {"restarts": box_facts.unreported(machine_id), "node": box_node(pods)}
                    image = box_image(pods)
                    if image is None and hasattr(kube, "last_template_image"):
                        # Asleep: what it wakes on, so a box the update pass moved counts as moved.
                        image = kube.last_template_image(namespace)
                    if image is not None:
                        facts["image"] = image
                    usage = box_usage(kube, namespace, pods)
                    if usage is not None:
                        facts["usage"] = usage
            error = None
            error_code = None
            waiting_for_room = False
            cluster_steps: dict[str, float] | None = None
            if desired == RUNNING and observed != RUNNING:
                if start_steps is not None:
                    start_steps.starting(machine_id)
                since = waiting.setdefault(machine_id, now())
                pods = None
                if room_since is not None and replicas >= 1:
                    if watch is not None and machine_id in watch.last_pods:
                        pods = watch.last_pods[machine_id]
                    elif hasattr(kube, "box_pods"):
                        pods = kube.box_pods(namespace)
                if pods is not None and unschedulable(pods):
                    # Waiting for room: not counted against the start limit, which starts once it's placed.
                    assert room_since is not None
                    room_started = room_since.setdefault(machine_id, now())
                    if now() - room_started > ROOM_LIMIT_S:
                        observed, error = "error", NO_ROOM_ERROR
                        error_code = NO_ROOM_CODE if no_room is not None else None
                        logger.warning(
                            "Machine %s: no room for its box within 6 minutes.", machine_id
                        )
                    else:
                        waiting[machine_id] = since = now()
                        waiting_for_room = True
                elif room_since is not None:
                    room_since.pop(machine_id, None)
                if (
                    codes is not None
                    and action is None
                    and replicas >= 1
                    and error is None
                    and not waiting_for_room
                ):
                    # Already running, its starter waiting with no code (a warm pool box just given to its owner):
                    # its code now, with no restart, so it keeps its head start.
                    if pods is None:
                        if watch is not None and machine_id in watch.last_pods:
                            pods = watch.last_pods[machine_id]
                        elif hasattr(kube, "box_pods"):
                            pods = kube.box_pods(namespace)
                    if pods and starter_waiting(pods):
                        wrote = codes.starter_waiting(machine_id, namespace)
                        if nudge is not None:
                            nudge.waiting(machine_id, namespace, fresh=wrote is True)
                    elif nudge is not None:
                        nudge.done(machine_id)
                if error is not None or waiting_for_room:
                    pass
                elif (
                    codes is not None
                    and action is None
                    and replicas >= 1
                    and codes.stuck(machine_id, namespace, now() - since)
                    and _still_starting(kube, namespace)
                ):
                    # Never registered and its code went dead: a fresh one is in its
                    # Secret now, and a box reads it only at boot, so start it again.
                    kube.set_replicas(namespace, 0)
                    waiting.pop(machine_id, None)
                    logger.info(
                        "Machine %s: restarting %s/%s to register with its new code.",
                        machine_id,
                        namespace,
                        BOX,
                    )
                    observed = "provisioning"
                elif now() - since > START_LIMIT_S:
                    observed, error = "error", START_TIMEOUT_ERROR
                    logger.warning("Machine %s: not ready 3 minutes after starting.", machine_id)
            else:
                waiting.pop(machine_id, None)
                if room_since is not None:
                    room_since.pop(machine_id, None)
                if codes is not None and desired == RUNNING and observed == RUNNING:
                    codes.ready(machine_id, namespace)
                if nudge is not None:
                    nudge.done(machine_id)
                if start_steps is not None and desired != RUNNING:
                    start_steps.forget(machine_id)
                elif start_steps is not None:
                    cluster_steps = start_steps.take(
                        machine_id, lambda: _pods_of(kube, watch, machine_id, namespace)
                    )
            seen = _report_key(observed, waiting_for_room, revision, raw.get("state"))
            unchanged = (
                last_observed is not None
                and last_observed.get(machine_id) == seen
                and error is None
                and evictions is None
                and not facts
                and not cluster_steps
            )
            taken = unchanged
            if not unchanged:
                taken = _observe(
                    core,
                    machine_id,
                    observed,
                    revision,
                    error,
                    evictions,
                    facts,
                    watch,
                    box_facts,
                    waiting_for_room,
                    room,
                    error_code,
                    no_room,
                    cluster_steps,
                    steps_signal,
                )
            if last_observed is not None:
                if taken:
                    last_observed[machine_id] = seen
                else:
                    last_observed.pop(machine_id, None)
            steps.append(
                Step(
                    machine_id,
                    namespace,
                    desired,
                    replicas,
                    ready,
                    action,
                    observed,
                    waiting_for_room,
                )
            )
        except Exception as exc:
            failed += 1
            logger.warning(
                "Machine %s: its step failed this pass (%s); the pass goes on.",
                machine_id,
                type(exc).__name__,
            )
    if rebalance is not None:
        try:
            rebalance(listed, boxes)
        except Exception as exc:
            logger.warning("Placement pass failed (%s); scaling is unaffected.", type(exc).__name__)
    if failed:
        # Every other box had its step; the pass still reads as failed.
        raise RuntimeError(f"{failed} box step(s) failed this pass")
    return steps


def run(
    core: Core,
    kube: Kube,
    boxes: dict[str, str],
    interval: float = 10.0,
    stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
    place: Callable[[str], None] | None = None,
    rebalance: Callable[[list[dict[str, Any]], dict[str, str]], None] | None = None,
    codes: RegistrationCodes | None = None,
    watch: EvictionWatch | None = None,
    status_file: Path | None = None,
    cluster: ClusterWatch | None = None,
    box_facts: RestartCounter | None = None,
) -> None:
    waiting: dict[str, float] = {}
    while not stop():
        try:
            with full_round(kube):
                reconcile_once(
                    core,
                    kube,
                    boxes,
                    waiting,
                    place=place,
                    rebalance=rebalance,
                    codes=codes,
                    watch=watch,
                    box_facts=box_facts,
                )
        except Exception:  # keep going; the next pass retries
            logger.exception("Box scaler pass failed; retrying.")
        if cluster is not None:
            cluster.tick()  # at most every 30 s; never raises
        if watch is not None and status_file is not None:
            write_status(status_file, status_document(watch, boxes.keys()))
        sleep(interval)


def _reported_state(last_observed: dict[str, str] | None, machine_id: str) -> str | None:
    """The state last reported to Core for the box and taken (`_report_key`'s first part), or None."""
    key = None if last_observed is None else last_observed.get(machine_id)
    return None if key is None else key.split("@", 1)[0].split(":", 1)[0]


def _decide(
    kube: Any, namespace: str, desired: str, replicas: int, ready: int
) -> tuple[str | None, str]:
    """`decide`, and a box asked to stop that is no longer ready but whose pod is still there (shutting down) is
    `stopping`, not `stopped`, where the client can tell (`pods_left`, from the same read)."""
    action, observed = decide(desired, replicas, ready)
    pods_left = getattr(kube, "pods_left", None)
    if observed == "stopped" and pods_left is not None and pods_left(namespace) > 0:
        observed = "stopping"
    return action, observed


def _listed(kube: Any, namespace: str) -> bool:
    """Whether the client answered this box from a full round's LIST (`KubeApi.from_listing`)."""
    from_listing = getattr(kube, "from_listing", None)
    return bool(from_listing is not None and from_listing(namespace))


def _still_starting(kube: Any, namespace: str) -> bool:
    """Before restarting a box stuck with a dead code: read from the round's LIST, it's read again by name, and
    restarted only if it's still up and still not ready. Read by name already, it's as read."""
    if not _listed(kube, namespace):
        return True
    replicas, ready = kube.scale_now(namespace)
    return replicas >= 1 and ready < 1


@contextmanager
def full_round(kube: Any) -> Iterator[None]:
    """A full round's reads of every box: one LIST at the start where the client can (`begin_round`), dropped at
    the end, whatever happens in between."""
    begin = getattr(kube, "begin_round", None)
    if begin is not None:
        begin()
    try:
        yield
    finally:
        end = getattr(kube, "end_round", None)
        if end is not None:
            end()


def write_status(path: Path, document: dict[str, Any]) -> None:
    """The scaler's status file: written whole, owner-only, counts and ids only."""
    try:
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(document, sort_keys=True))
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError as exc:
        logger.warning("Could not write the scaler's status file (%s).", type(exc).__name__)


class KubeApi:
    """The Kubernetes API: the box's scale subresource, and for the eviction watch,
    its pod `box-0` by name and its events (read) and one Warning event on the box
    (create). Every call names a user box namespace, checked first."""

    def __init__(self, server: str, token: str, ca_file: str):
        self._server = server.rstrip("/")
        self._token = token
        self._ctx = ssl.create_default_context(cafile=ca_file)
        self._template_images: dict[str, str | None] = {}
        self._list_in_background = True

    def _call(
        self, method: str, path: str, body: dict | None = None, timeout: float = KUBE_CALL_TIMEOUT_S
    ) -> dict:
        req = Request(
            self._server + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json",
                "Content-Type": "application/merge-patch+json"
                if method == "PATCH"
                else "application/json",
            },
        )
        with _open(req, self._ctx, timeout) as r:
            return json.load(r)

    def begin_round(self) -> None:
        """A full round starts: every box's StatefulSet from one LIST (`box_listing`), at most every `LIST_EVERY_S`,
        which `scale` then answers from. Without the cluster's `list` grant, `scale` reads box by box as before. While
        the LIST backs off after a failure with no snapshot young enough, this raises (`ListUnavailable`) and the
        round's box steps wait; the fast passes go on starting and waking boxes, reading each by name."""
        lister = getattr(self, "_lister", None)
        if lister is None:
            lister = self._lister = BoxLister(
                self.open_list,
                every_s=LIST_EVERY_S,
                stale_s=LIST_STALE_S,
                timeout=PAGE_TIMEOUT_S,
                # Off the workers' loop, so a start or wake never waits behind it (a client made without
                # `__init__`, as the contract's, lists in line).
                background=getattr(self, "_list_in_background", False),
            )
        self._listed: dict[str, Any] | None = None
        self._listed = lister.read()

    @property
    def list_mode(self) -> str | None:
        """How the last full round read the boxes (`BoxLister.mode`), for the round's log line."""
        lister = getattr(self, "_lister", None)
        return lister.mode or None if lister is not None else None

    def open_list(self, path: str, timeout: float) -> AbstractContextManager[IO[bytes]]:
        """A GET whose reply is read as it streams in (the box StatefulSet LIST), on a connection of its own."""
        req = Request(
            self._server + path,
            method="GET",
            headers={"Authorization": "Bearer " + self._token, "Accept": "application/json"},
        )
        return _stream(req, self._ctx, timeout)

    def end_round(self) -> None:
        """The round is over: `scale` reads each box again (the fast passes look at a few boxes, freshly)."""
        self._listed = None

    def from_listing(self, namespace: str) -> bool:
        """Whether `scale` answers this box from the round's LIST, so a write needs a fresh read first."""
        listed = getattr(self, "_listed", None)
        return (
            listed is not None and namespace in listed and not self._written_since_list(namespace)
        )

    def _written_since_list(self, namespace: str) -> bool:
        """Whether this scaler wrote the box's replicas at or after the LIST behind the round's snapshot began: the
        snapshot may show it as it was before (a box woken or stopped while the LIST ran)."""
        lister = getattr(self, "_lister", None)
        written = getattr(self, "_written_at", {}).get(namespace)
        listed_at = lister.listed_at if lister is not None else None
        return written is not None and (listed_at is None or written >= listed_at)

    def scale(self, namespace: str) -> tuple[int, int]:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        listed = getattr(self, "_listed", None)
        sts = None if listed is None else listed.get(namespace)
        if sts is None or self._written_since_list(namespace):
            # Not listed (no LIST this round, or a box made since), or written since the LIST began: read by name.
            return self.scale_now(namespace)
        spec = int((sts.get("spec") or {}).get("replicas") or 0)
        ready = int((sts.get("status") or {}).get("readyReplicas") or 0)
        self._template_images[namespace] = template_image(sts)
        self._pods_left(namespace, sts)
        return spec, ready

    def _pods_left(self, namespace: str, sts: Mapping[str, Any]) -> None:
        pods: dict[str, int] | None = getattr(self, "_pods", None)
        if pods is None:
            pods = {}
            self._pods = pods
        pods[namespace] = int((sts.get("status") or {}).get("replicas") or 0)

    def pods_left(self, namespace: str) -> int:
        """The box's pods still there, a terminating one included, from the StatefulSet `scale` last read (its
        `status.replicas`): a box is stopped only once this is 0."""
        return getattr(self, "_pods", {}).get(namespace, 0)

    def scale_now(self, namespace: str) -> tuple[int, int]:
        """The box's replicas and ready replicas, read by name now: before any write, and for a box not listed."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        s = self._call("GET", f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{BOX}/scale")
        spec = int(s.get("spec", {}).get("replicas") or 0)
        sts = self._call("GET", f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{BOX}")
        ready = int(sts.get("status", {}).get("readyReplicas") or 0)
        self._template_images[namespace] = template_image(sts)
        self._pods_left(namespace, sts)
        listed = getattr(self, "_listed", None)
        fresh = slim(sts) if listed is not None and namespace in listed else None
        if fresh is not None and listed is not None:
            listed[namespace] = fresh[1]  # kept in the snapshot, which later rounds may reuse
        return spec, ready

    def last_template_image(self, namespace: str) -> str | None:
        """The box image in the pod template `scale` last read for this box,
        without another call."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        return self._template_images.get(namespace)

    def set_replicas(self, namespace: str, replicas: int) -> None:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        lister = getattr(self, "_lister", None)
        if lister is not None:
            written: dict[str, float] | None = getattr(self, "_written_at", None)
            if written is None:
                written = {}
                self._written_at = written
            listed_at = lister.listed_at
            for gone in [
                ns for ns, at in written.items() if listed_at is not None and at < listed_at
            ]:
                del written[gone]  # the snapshot now begins after that write: it shows it
            written[namespace] = lister.now()
        self._call(
            "PATCH",
            f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{BOX}/scale",
            {"spec": {"replicas": replicas}},
        )

    def _enrol_path(self, namespace: str) -> str:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        return f"/api/v1/namespaces/{namespace}/secrets/{ENROL_SECRET}"

    def enrol_code(self, namespace: str) -> str | None:
        """The registration code in the box's Secret, or None. Never logged."""
        secret = self._call("GET", self._enrol_path(namespace), timeout=ENROL_TIMEOUT_S)
        value = (secret.get("data") or {}).get(ENROL_KEY)
        return base64.b64decode(value).decode() if value else None

    def set_enrol_code(self, namespace: str, code: str | None) -> None:
        """Writes the box's registration code and takes out the `registered` mark; or, with None, removes the code
        and marks the box registered, so its starter lets it start again without one."""
        if code is None:
            data = {
                ENROL_KEY: None,
                REGISTERED_KEY: base64.b64encode(REGISTERED_VALUE.encode()).decode(),
            }
        else:
            data = {ENROL_KEY: base64.b64encode(code.encode()).decode(), REGISTERED_KEY: None}
        self._call("PATCH", self._enrol_path(namespace), {"data": data}, timeout=ENROL_TIMEOUT_S)

    def nudge_box(self, namespace: str, stamp: int) -> None:
        """Sets the box pod's one nudge annotation to `stamp` (whole seconds), so the kubelet syncs the pod at once
        and its Secret volumes show a code or proxy login just written, instead of at its next sync a minute or
        more later. Nothing else on the pod is touched, and admission refuses this identity any other change."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= 0:
            raise ValueError("the nudge is a positive whole number")
        self._call(
            "PATCH",
            f"/api/v1/namespaces/{namespace}/pods/{BOX_POD}",
            {"metadata": {"annotations": {NUDGE_ANNOTATION: str(stamp)}}},
        )

    def box_pods(self, namespace: str) -> list[dict[str, Any]]:
        """The box's one pod, read by its fixed name (`box-0`), so the
        controller needs `get` on that name only, never a pod list (the
        in-cluster controller's narrow rights). None there gives an empty list."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        try:
            pod = self._call("GET", f"/api/v1/namespaces/{namespace}/pods/{BOX_POD}")
        except HTTPError as exc:
            if exc.code == 404:
                return []
            raise
        return [pod]

    def box_metrics(self, namespace: str) -> dict[str, Any] | None:
        """The box pod's CPU and memory now, from the cluster's metrics API (metrics-server), read by the pod's
        fixed name; None when it has none yet (a pod just started, or no metrics-server)."""
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        try:
            return self._call(
                "GET", f"/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods/{BOX_POD}"
            )
        except HTTPError as exc:
            if exc.code in (403, 404, 503):
                return None
            raise

    def events(self, namespace: str) -> list[dict[str, Any]]:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        listed = self._call(
            "GET", f"/api/v1/namespaces/{namespace}/events?fieldSelector=involvedObject.kind%3DPod"
        )
        return list(listed.get("items") or [])

    def warn_box(self, namespace: str, reason: str, message: str) -> None:
        if not NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a user box namespace")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._call(
            "POST",
            f"/api/v1/namespaces/{namespace}/events",
            {
                "metadata": {"generateName": "box-pushed-off-", "namespace": namespace},
                "involvedObject": {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "name": BOX,
                    "namespace": namespace,
                },
                "reason": reason,
                "message": message,
                "type": "Warning",
                "source": {"component": "switch-box-scaler"},
                "firstTimestamp": stamp,
                "lastTimestamp": stamp,
                "count": 1,
            },
        )


# A connection kept open is used again only while it has been idle for less than this, under the idle limit servers
# commonly close kept-alive connections at (uvicorn's is 5 s): so a reused connection is one the server still holds.
_KEPT_IDLE_S = 4.0


class _Kept:
    """One server's connection, kept open between calls."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connection: http.client.HTTPConnection | None = None
        self.used = 0.0

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


_kept: dict[tuple[str, str, int, ssl.SSLContext | None], _Kept] = {}
_kept_lock = threading.Lock()
_system_context: ssl.SSLContext | None = None


def _context_or_system(ctx: ssl.SSLContext | None) -> ssl.SSLContext:
    """`ctx`, or the system's trust store, as urllib uses when given none."""
    global _system_context
    if ctx is not None:
        return ctx
    if _system_context is None:
        _system_context = ssl.create_default_context()
    return _system_context


def _open(
    req: Request, ctx: ssl.SSLContext | None, timeout: float = KUBE_CALL_TIMEOUT_S
) -> io.BytesIO:
    """Make `req` on one connection kept open to its server and used again by the calls after it, rather than a new
    TLS connection per call: a full round makes several calls per box. Its answer is returned whole. HTTPS, or plain
    HTTP to this machine only, the local tunnel `check_core_origin` allows.

    No redirects: any status from 300 up is an `HTTPError`, a 3xx included, so the bearer only ever goes to the API
    it was meant for. A failed connection is a `URLError` and a timeout a `TimeoutError`, as from urllib. A GET on a
    reused connection the server had closed is tried once more on a new one; nothing else is sent twice."""
    parts = urlsplit(req.full_url)
    tunnel = parts.scheme == "http" and parts.hostname in LOOPBACK
    if not parts.hostname or not (parts.scheme == "https" or tunnel):
        raise URLError("only an https URL, or http on this machine, is called")
    port = parts.port or (80 if tunnel else 443)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    method = req.get_method()
    headers = dict(req.header_items())
    with _kept_lock:
        kept = _kept.setdefault((parts.scheme, parts.hostname, port, ctx), _Kept())
    with kept.lock:
        for attempt in (1, 2):
            reused = kept.connection is not None and time.monotonic() - kept.used < _KEPT_IDLE_S
            if not reused:
                kept.close()
                kept.connection = (
                    http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
                    if tunnel
                    else http.client.HTTPSConnection(
                        parts.hostname, port, timeout=timeout, context=_context_or_system(ctx)
                    )
                )
            connection = kept.connection
            assert connection is not None
            connection.timeout = timeout
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            try:
                connection.request(method, path, body=req.data, headers=headers)
                response = connection.getresponse()
                data = response.read()
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as exc:
                kept.close()
                if reused and attempt == 1 and method == "GET":
                    continue
                raise URLError(exc) from None
            except TimeoutError:
                kept.close()
                raise
            except (OSError, http.client.HTTPException) as exc:
                kept.close()
                raise URLError(exc) from None
            kept.used = time.monotonic()
            if response.will_close:
                kept.close()
            if response.status >= 300:
                raise HTTPError(
                    req.full_url,
                    response.status,
                    response.reason,
                    response.headers,
                    io.BytesIO(data),
                )
            return io.BytesIO(data)
    raise AssertionError("unreachable: the second attempt returns or raises")


@contextmanager
def _stream(req: Request, ctx: ssl.SSLContext | None, timeout: float) -> Iterator[IO[bytes]]:
    """`req` on a connection of its own, its reply read as the caller goes (a large list never held whole): HTTPS, or
    plain HTTP to this machine only, as `_open`. No redirects: a status from 300 up is an `HTTPError`, with at most
    64 KiB of its body. A failed connection is a `URLError`."""
    parts = urlsplit(req.full_url)
    tunnel = parts.scheme == "http" and parts.hostname in LOOPBACK
    if not parts.hostname or not (parts.scheme == "https" or tunnel):
        raise URLError("only an https URL, or http on this machine, is called")
    port = parts.port or (80 if tunnel else 443)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    connection = (
        http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
        if tunnel
        else http.client.HTTPSConnection(
            parts.hostname, port, timeout=timeout, context=_context_or_system(ctx)
        )
    )
    try:
        try:
            connection.request(req.get_method(), path, headers=dict(req.header_items()))
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            raise URLError(exc) from None
        if response.status >= 300:
            body = response.read(64 * 1024)
            raise HTTPError(
                req.full_url, response.status, response.reason, response.headers, io.BytesIO(body)
            )
        yield response
    finally:
        connection.close()


def _report_missing(
    core: Any, raw: dict[str, Any], reported: dict[str, int] | None, why: str
) -> None:
    """One `box_missing` report for this machine at this revision; never raises."""
    try:
        machine_id = str(UUID(str(raw.get("machine_id", ""))))
    except ValueError:
        return
    revision = raw.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        return
    if reported is not None and reported.get(machine_id) == revision:
        return
    try:
        core.observe(machine_id, "error", revision, BOX_MISSING_ERROR, error_code=BOX_MISSING)
    except Exception as exc:
        logger.warning(
            "Machine %s: Core did not take its box_missing report (%s).",
            machine_id,
            type(exc).__name__,
        )
        return
    if reported is not None:
        reported[machine_id] = revision
    logger.warning("Machine %s: its box is missing (%s); told Core.", machine_id, why)


def scale_pool_boxes(core: Any, kube: Kube) -> int:
    """The waiting pool boxes Core lists (`GET /hosted-controller/pool`): started while Core wants them running
    (requested or waiting), stopped once retiring. Only scaled: a pool box is never reported on, and no code is
    ever asked for it (Core refuses `prepare` for one until it's bound). Only exact box-keyed names are touched.
    Returns how many were scaled."""
    scaled = 0
    for raw in core.pool():
        namespace, desired = raw.get("namespace"), raw.get("desired_state")
        if not isinstance(namespace, str) or not is_box_keyed(namespace):
            continue  # not made yet (Core names it once the pool action is handed out), or not one of ours
        if desired not in (RUNNING, STOPPED):
            continue
        try:
            replicas, _ = kube.scale(namespace)
            want = 1 if desired == RUNNING else 0
            if (replicas >= 1) != (want == 1) and _listed(kube, namespace):
                # Read again by name before the write.
                replicas, _ = kube.scale_now(namespace)  # type: ignore[attr-defined]
            if (replicas >= 1) != (want == 1):
                kube.set_replicas(namespace, want)
                scaled += 1
        except Exception as exc:
            logger.warning("Pool box %s: not scaled this pass (%s).", namespace, type(exc).__name__)
    return scaled


class CoreApi:
    """Core's hosted-controller routes, as the existing controller calls them."""

    def __init__(self, origin: str, token: str, context: ssl.SSLContext | None = None):
        self._origin = check_core_origin(origin).rstrip("/") + "/gateway/hosted-controller"
        self._token = token
        # With a context (Core's own CA), only that CA is trusted for Core;
        # without one, the default system store, as before.
        self._context = context

    def _call(self, path: str, body: dict | None = None) -> Any:
        req = Request(
            self._origin + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with _open(req, self._context, CORE_CALL_TIMEOUT_S) as r:
                return json.load(r)
        except HTTPError as exc:
            raise CoreRefused(path, exc.code, exc.reason) from None
        except (URLError, TimeoutError) as exc:
            raise RuntimeError(f"Core call {path} failed: {exc}") from None

    def report_cluster(self, report: dict[str, Any]) -> None:
        """The cluster report: node names, zones, shares and fixed states,
        and the listed services' copies. Nothing else."""
        self._call("/cluster", report)

    def prepare(self, machine_id: str) -> dict[str, Any]:
        """What the machine boots from: per workspace its controller, or a one-time code. The answer carries
        codes, so it is never logged."""
        answer = self._call(f"/machines/{UUID(machine_id)}/prepare", {})
        return answer if isinstance(answer, dict) else {}

    def machines(self) -> list[dict[str, Any]]:
        listed = self._call("/machines")
        return listed.get("machines", []) if isinstance(listed, dict) else []

    def pool(self) -> list[dict[str, Any]]:
        """The waiting pool boxes, with no owner (warm pool). A Core from before has no such route: none."""
        try:
            listed = self._call("/pool")
        except CoreRefused as refused:
            if refused.status == 404:
                return []
            raise
        return listed.get("boxes", []) if isinstance(listed, dict) else []

    def observe(
        self,
        machine_id: str,
        state: str,
        revision: int,
        error: str | None = None,
        evictions: int | None = None,
        restarts: int | None = None,
        node: str | None = None,
        error_code: str | None = None,
        image: str | None = None,
        waiting_for_room: bool = False,
        usage: dict[str, int] | None = None,
        start_steps: dict[str, float] | None = None,
    ) -> None:
        self._call(
            f"/machines/{UUID(machine_id)}/observation",
            {
                # Only when reported: a Core without the fields refuses unknown ones.
                **({"evictions": evictions} if evictions is not None else {}),
                **({"restarts": restarts} if restarts is not None else {}),
                **({"node": node} if node is not None else {}),
                # Only when reported: a Core without the field refuses it.
                **({"image": image} if image is not None else {}),
                **({"usage": usage} if usage is not None else {}),
                **({"waiting_for_room": True} if waiting_for_room else {}),
                **({"start_steps": start_steps} if start_steps else {}),
                "state": state,
                "revision": revision,
                "error": error,
                # v3 Core accepts only machine_needs_attention; box_missing only goes to a Core that sent
                # `box_expected` (hosted agents v2), which accepts it.
                "error_code": (error_code or "machine_needs_attention") if error else None,
                "data_volume_id": None,
                "instance_id": None,
                "instance_type": None,
            },
        )
