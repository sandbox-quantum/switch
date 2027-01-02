"""`switch-hosted-workers`: the in-cluster loop for Kubernetes boxes.

One process, one loop, and four workers that already exist on their own, each
turned on by its own switch (`1` or `0`, off when unset):

- `SWITCH_HOSTED_WORKERS_SCALER`: the box scaler (`box_scaler.py`) scales each
  box to what Core wants and reports what it sees. With it, the registration
  codes (`registration_codes.py`): a box made empty gets its one-time
  code from Core's `prepare` just before it first starts, and the code is
  cleared once the box has registered. With it, `SWITCH_SCALER_NUDGE=1` sets
  a running box's nudge annotation while its starter waits, so its code and
  proxy login show at once (`starter_nudge.py`): only once the cluster grants
  the patch and admission fences it to that one annotation.
- `SWITCH_HOSTED_WORKERS_EVICTIONS`: the eviction watch (`evictions.py`) alerts
  each box pushed off its machine. With it, `SWITCH_SCALER_REPORT_EVICTIONS=1`
  sends the count to Core, and `SWITCH_SCALER_REPORT_BOX_FACTS=1` sends each
  box's restarts and node (`cluster_watch.RestartCounter`), as on the Mac.
- `SWITCH_HOSTED_WORKERS_CLUSTER_REPORT`: the cluster report
  (`cluster_watch.ClusterWatch`), with its namespaces set as on the Mac.
- `SWITCH_HOSTED_WORKERS_RESTART`: the restart worker (`restart_actions.py`)
  carries out an operator's restart of a box.

Each worker runs in its own guard, so one failing is logged by its error type
and the others carry on. With the scaler off, or Core out of reach for its
pass, the eviction watch still looks at every box in the map.

Where things come from (the Deployment):

- Kubernetes: the pod's service account (`SA_DIR`). Its token is read with
  `read_token` on every call, since the projected token rotates hourly.
- Core: `SWITCH_HOSTED_WORKERS_CORE_URL`, https with no user, password, query
  or fragment, and the box workers' controller bearer (Core's
  `box_controller_token`; v1's `token` until it's set) in the Secret file named by
  `SWITCH_HOSTED_WORKERS_CORE_TOKEN_FILE`, read on every call. With the
  restart worker on, the operator API's own bearer, for its two operator
  routes (`/actions`), in the file named by
  `SWITCH_HOSTED_WORKERS_OPERATOR_TOKEN_FILE`, read on every call: required,
  and a different bearer from the controller's, since Core takes the
  controller's there only until its move-over window ends.
  `SWITCH_HOSTED_WORKERS_CORE_CA`, when set, is the only CA trusted for Core.
- The box map: the `box-map` Secret in `switch-hosted`, read through the API
  by name every round (the account's `get` on that one name; no list or
  watch), so a new box is seen at once rather than after the kubelet's sync.
  A map that fails to read keeps the last good one. Outside the cluster
  (`Workers` given a path), `SWITCH_HOSTED_WORKERS_BOX_MAP`, read with
  `load_boxes`.

Between full rounds, the scaler looks again quickly (`fast_tick`), so a box
starts within seconds of Core wanting it:

- Every `CHECK_S` (5 s), one read of Core's machine list, and nothing else.
  A box whose desired state or revision changed gets a scaler pass at once.
  A machine not in the map that changed makes the box map be read again
  (one `get`), for a box the provisioner has just made.
- While any box is starting or waking, a pass every `FAST_S` (2 s) for those
  boxes only, up to the scaler's start limit (3 minutes). A box's state
  is reported to Core only when it changes.
- A failed check backs off, doubling up to the round interval.

Evictions, the cluster report and restarts stay on the full round.

Neither token nor the Core URL is ever logged: errors are logged by type (and
HTTP status) only. Nothing is written to disk.
"""

from __future__ import annotations

import logging
import os
import signal
import ssl
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import urlsplit

from . import list_shards
from .box_names import REMOVALS_SECRET, is_legacy, live_boxes
from .box_operator_main import BOX_MAP_SECRET, HOME_NAMESPACE, SA_DIR, read_token
from .box_scaler import (
    EGRESS_HELD_CONFIGMAP,
    KUBE_CALL_TIMEOUT_S,
    NAMESPACE_RE,
    START_LIMIT_S,
    STOP_LIMIT_S,
    BoxMapRead,
    CoreApi,
    KubeApi,
    RoomSignal,
    ScalerConfigError,
    boxes_from_secret,
    full_round,
    load_boxes,
    reconcile_once,
    removals_from_secret,
    scale_pool_boxes,
)
from .cluster_watch import (
    ENV_BOX_FACTS,
    ENV_SWITCH,
    ClusterWatch,
    RestartCounter,
    cluster_watch_from_env,
)
from .evictions import Eviction, EvictionWatch
from .list_shards import ShardedList
from .registration_codes import RegistrationCodes
from .restart_actions import RestartCoreApi, RestartKubeApi, RestartWorker
from .start_steps import StartStepWatch
from .starter_nudge import StarterNudge

logger = logging.getLogger(__name__)

PREFIX = "SWITCH_HOSTED_WORKERS_"
ENV_CORE_URL = PREFIX + "CORE_URL"
ENV_CORE_TOKEN_FILE = PREFIX + "CORE_TOKEN_FILE"
ENV_OPERATOR_TOKEN_FILE = PREFIX + "OPERATOR_TOKEN_FILE"
ENV_CORE_CA = PREFIX + "CORE_CA"
ENV_BOX_MAP = PREFIX + "BOX_MAP"
ENV_INTERVAL = PREFIX + "INTERVAL_SECONDS"
SWITCHES = ("SCALER", "EVICTIONS", "CLUSTER_REPORT", "RESTART")
ENV_REPORT_EVICTIONS = "SWITCH_SCALER_REPORT_EVICTIONS"
DEFAULT_INTERVAL_S = 10.0
MIN_INTERVAL_S, MAX_INTERVAL_S = 5.0, 300.0
CHECK_S = 5.0  # between full rounds: one read of Core's machine list
# A call to Core or Kubernetes taking this long is logged, by its client and
# method only, so a slow round names what it waited on.
SLOW_CALL_S = 5.0
# A full round or a fast pass taking this long is logged as a warning, with
# each step's time; a quicker one keeps its one line at info.
SLOW_ROUND_S = 30.0
FAST_S = 2.0  # while a box is starting or waking: a pass for those boxes


class WorkersConfigError(ValueError):
    """A setting or mount is missing or malformed. The message never carries its value."""


def check_core_url(url: str) -> str:
    """Core is reached over https only, and its URL may carry no credentials or extras."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on a malformed port
    except ValueError:
        raise WorkersConfigError("the Core URL is malformed") from None
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise WorkersConfigError("the Core URL must not carry a user, password, query or fragment")
    if parts.scheme != "https" or not parts.hostname:
        raise WorkersConfigError("the Core URL must be https://")
    return url


def in_cluster_server(env: Mapping[str, str]) -> str:
    """The Kubernetes API's address inside the cluster, from the variables every pod gets."""
    host = env.get("KUBERNETES_SERVICE_HOST", "").strip()
    port = env.get("KUBERNETES_SERVICE_PORT", "443").strip() or "443"
    if not host or not port.isdigit():
        raise WorkersConfigError("not running in a cluster (KUBERNETES_SERVICE_HOST is not set)")
    return f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"


def switches_from_env(env: Mapping[str, str]) -> dict[str, bool]:
    """Each worker's switch, `1` or `0`; unset is off. Anything else refuses to start."""
    found: dict[str, bool] = {}
    for name in SWITCHES:
        value = env.get(PREFIX + name, "0").strip() or "0"
        if value not in ("0", "1"):
            raise WorkersConfigError(f"{PREFIX + name} must be 1 or 0")
        found[name.lower()] = value == "1"
    return found


def interval_from_env(env: Mapping[str, str]) -> float:
    raw = env.get(ENV_INTERVAL, "").strip()
    if not raw:
        return DEFAULT_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        raise WorkersConfigError(f"{ENV_INTERVAL} must be a number of seconds") from None
    if not MIN_INTERVAL_S <= value <= MAX_INTERVAL_S:
        raise WorkersConfigError(
            f"{ENV_INTERVAL} must be between {MIN_INTERVAL_S:g} and {MAX_INTERVAL_S:g}"
        )
    return value


class InClusterKubeApi(KubeApi):
    """The scaler's (and eviction watch's, and cluster report's) Kubernetes client, on the
    pod's service account, with the token read fresh on every call."""

    def __init__(self, server: str, token_file: Path, ca_file: str):
        super().__init__(server, "", ca_file)
        self._token_file = token_file

    def _call(
        self, method: str, path: str, body: dict | None = None, timeout: float = KUBE_CALL_TIMEOUT_S
    ) -> dict:
        self._token = read_token(self._token_file)
        return super()._call(method, path, body, timeout)

    def open_list(self, path: str, timeout: float) -> AbstractContextManager[IO[bytes]]:
        self._token = read_token(self._token_file)
        return super().open_list(path, timeout)

    def _list(self, base: str, decode: Callable[[Any], dict[str, str]]) -> ShardedList:
        """One of the add-only lists, every shard by name (`list_shards`): the account's `get` on those names,
        never a list. Any error but a later shard's 404 is raised as it is."""
        return list_shards.read_list(
            base,
            lambda shard: self._call("GET", f"/api/v1/namespaces/{HOME_NAMESPACE}/secrets/{shard}"),
            decode,
        )

    def box_map(self) -> BoxMapRead:
        """`box-map`, every shard read by name, and only whole (`list_shards.require_complete`): past its base's
        seal, a map whose shards this account may not read isn't used. A machine id in two shards with different
        namespaces is left out, so it's served by nobody, and named `unsure`, so it's never reported missing; a
        namespace listed twice refuses the map, as within one shard."""
        read = list_shards.require_complete(self._list(BOX_MAP_SECRET, boxes_from_secret))
        boxes = BoxMapRead(read.entries, frozenset(read.conflicts))
        if len(set(boxes.values())) != len(boxes):
            raise ScalerConfigError("a namespace is listed more than once")
        return boxes

    def box_removals(self) -> set[str]:
        """`box-removals`, every shard read by name: the retired namespaces, one in two shards (whatever their
        machine ids) included. A list not made yet is empty."""
        try:
            read = self._list(REMOVALS_SECRET, removals_from_secret)
        except HTTPError as error:
            if error.code == 404:
                return set()
            raise
        return list_shards.require_complete(read).keys_anywhere()

    def write_egress_held(self, namespaces: set[str]) -> bool:
        """`egress-held`, by name: its keys become exactly `namespaces` (box namespaces, empty values). Read first, so
        it's written only when it changes and keeps its labels and annotations; replaced at the version read. True when
        it wrote."""
        if not all(NAMESPACE_RE.fullmatch(ns) for ns in namespaces):
            raise ValueError("not a box namespace")
        path = f"/api/v1/namespaces/{HOME_NAMESPACE}/configmaps/{EGRESS_HELD_CONFIGMAP}"
        current = self._call("GET", path)
        if set(current.get("data") or {}) == namespaces:
            return False
        meta = current.get("metadata") or {}
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": EGRESS_HELD_CONFIGMAP,
                "namespace": HOME_NAMESPACE,
                "resourceVersion": meta.get("resourceVersion"),
                **{k: meta[k] for k in ("labels", "annotations") if isinstance(meta.get(k), dict)},
            },
            "data": {ns: "" for ns in sorted(namespaces)},
        }
        self._call("PUT", path, body)
        return True


class InClusterRestartKubeApi(RestartKubeApi):
    """The restart worker's own two calls, on the same account, the token read fresh each call."""

    def __init__(self, server: str, token_file: Path, ca_file: str):
        super().__init__(server, "", ca_file)
        self._token_file = token_file

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        self._token = read_token(self._token_file)
        return super()._call(method, path, body)


class FreshCore:
    """Core's routes on the controller token, read from its Secret file on every call so a
    renewed one is picked up. `make` is the existing client: `CoreApi` for the scaler and the
    cluster report, `RestartCoreApi` for the restart worker. `context`, when given, is the TLS
    context every call to Core uses (`core_tls_context`)."""

    def __init__(
        self,
        url: str,
        token_file: Path,
        make: Callable[..., Any],
        context: ssl.SSLContext | None = None,
    ):
        self._url = check_core_url(url)
        self._token_file = token_file
        self._make = make
        self._context = context

    def _api(self) -> Any:
        token = read_token(self._token_file)
        if self._context is None:
            return self._make(self._url, token)
        return self._make(self._url, token, context=self._context)

    def machines(self) -> list[dict[str, Any]]:
        return self._api().machines()

    def pool(self) -> list[dict[str, Any]]:
        return self._api().pool()

    def prepare(self, machine_id: str) -> dict[str, Any]:
        return self._api().prepare(machine_id)  # carries a code: never logged

    def observe(self, *args: Any, **kwargs: Any) -> None:
        self._api().observe(*args, **kwargs)

    def report_cluster(self, report: dict[str, Any]) -> None:
        self._api().report_cluster(report)

    def open_actions(self) -> list[dict[str, Any]]:
        return self._api().open_actions()

    def step(self, action_id: str, step: str, state: str) -> None:
        self._api().step(action_id, step, state)


class RoundWatch(EvictionWatch):
    """The eviction watch, remembering which boxes it looked at this round."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.looked: set[str] = set()
        self.found = 0  # new evictions this round

    def check(self, machine_id: str, namespace: str) -> list[Eviction]:
        self.looked.add(machine_id)
        fresh = super().check(machine_id, namespace)
        self.found += len(fresh)
        return fresh


class GuardedRestartCounter(RestartCounter):
    """The restart counter, never stopping the scaler's pass over odd pod data."""

    def see(self, machine_id: str, pods: list[Mapping[str, Any]]) -> None:
        try:
            super().see(machine_id, pods)
        except Exception as exc:
            logger.warning(
                "Machine %s: restart count skipped (%s).", machine_id, type(exc).__name__
            )


class Timed:
    """A client whose public calls are timed: each one at or over `SLOW_CALL_S`
    is logged by the client's name and the method's (`core.prepare`), never its
    arguments or answer. Anything else passes straight through."""

    def __init__(self, inner: Any, name: str, clock: Callable[[], float] = time.monotonic):
        self._inner = inner
        self._name = name
        self._clock = clock

    @property
    def inner(self) -> Any:
        """The client itself."""
        return self._inner

    def __getattr__(self, attr: str) -> Any:
        value = getattr(self._inner, attr)
        if attr.startswith("_") or not callable(value):
            return value
        name, clock = f"{self._name}.{attr}", self._clock

        def timed(*args: Any, **kwargs: Any) -> Any:
            started = clock()
            try:
                return value(*args, **kwargs)
            finally:
                took = clock() - started
                if took >= SLOW_CALL_S:
                    logger.warning("Slow call: %s took %.1fs.", name, took)

        return timed


def _why(exc: BaseException) -> str:
    status = getattr(exc, "code", None)
    return type(exc).__name__ + (f" {status}" if isinstance(status, int) else "")


class Workers:
    """The four workers, one round at a time."""

    def __init__(
        self,
        core: Any,
        kube: Any,
        box_map: Path | Callable[[], dict[str, str]],
        env: Mapping[str, str],
        restart_core: Any = None,
        restart_kube: Any = None,
        load: Callable[[Path], dict[str, str]] = load_boxes,
    ):
        on = switches_from_env(env)
        self.core = Timed(core, "core")
        self.kube = Timed(kube, "kube")
        self._box_map = box_map
        self._load = load
        self.boxes: dict[str, str] = {}
        self._waiting: dict[str, float] = {}
        # Boxes being stopped whose pod isn't gone yet, and since when: the fast passes look at them too.
        self._stopping: dict[str, float] = {}
        self._scaled = 0
        # What Core last listed for each machine (the fast passes), what Core took for each box last (every pass:
        # an unchanged box isn't reported again), and when the next check is due (backing off after a failed one).
        self._seen: dict[str, tuple[Any, Any]] = {}
        self._observed: dict[str, str] = {}
        self._map_read = False  # whether this round's box map read succeeded (box_missing needs it)
        self._reported_missing: dict[str, int] = {}
        # Waiting for room: since when each box's pod has been unschedulable, and whether Core takes the field.
        self._room_since: dict[str, float] = {}
        self._room = RoomSignal()
        self._no_room = RoomSignal()  # whether Core takes the `no_room` code
        # The boxes seen starting, for their cluster steps (`start_steps.py`), and whether Core takes the field.
        self._start_steps = StartStepWatch()
        self._steps_signal = RoomSignal()
        # Sets a waiting box's nudge annotation, so its Secrets show at once (`starter_nudge.py`). Off unless
        # SWITCH_SCALER_NUDGE=1, since it needs the patch grant and napoleon's fence on the cluster first.
        self._nudge = StarterNudge(kube) if env.get("SWITCH_SCALER_NUDGE") == "1" else None
        self._check_wait = CHECK_S
        self._next_check = 0.0
        # How long each worker's step took in the current round or fast pass.
        self._took: dict[str, float] = {}
        self._interval = MAX_INTERVAL_S
        self.scaler = on["scaler"]
        # The same map object, updated in place each round, so the codes see the current boxes.
        self.codes = RegistrationCodes(core, kube, self.boxes) if self.scaler else None
        self.watch: RoundWatch | None = None
        self.box_facts: GuardedRestartCounter | None = None
        if on["evictions"]:
            self.watch = RoundWatch(kube, report_to_core=env.get(ENV_REPORT_EVICTIONS) == "1")
            if env.get(ENV_BOX_FACTS) == "1":
                self.box_facts = GuardedRestartCounter()
        elif env.get(ENV_BOX_FACTS) == "1":
            logger.warning("Box facts need the eviction watch; not counting restarts.")
        self.cluster: ClusterWatch | None = None
        if on["cluster_report"]:
            # The cluster report's own checks: its namespaces must be set, or it refuses to start.
            self.cluster = cluster_watch_from_env(
                kube._call, core, {**env, ENV_SWITCH: "on"}, box_pods=self._box_pods
            )
        self.restart: RestartWorker | None = None
        if on["restart"]:
            if restart_core is None or restart_kube is None:
                raise WorkersConfigError("the restart worker needs its Core and Kubernetes clients")
            self.restart = RestartWorker(kube=restart_kube, core=restart_core, boxes=self.boxes)

    def _box_pods(self) -> list[dict[str, Any]]:
        if self.watch is None:
            return []
        return [p for pods in self.watch.last_pods.values() for p in pods]

    def _guard(self, name: str, step: Callable[[], Any]) -> str:
        started = time.monotonic()
        try:
            step()
            return "ok"
        except Exception as exc:  # one worker failing never stops the others
            logger.warning("Worker %s failed this round (%s).", name, _why(exc))
            return "failed"
        finally:
            self._took[name] = time.monotonic() - started

    def _reload(self) -> None:
        self._map_read = False
        try:
            boxes = self._box_map() if callable(self._box_map) else self._load(self._box_map)
        except Exception as exc:  # an API error, OSError, or ScalerConfigError (a ValueError)
            # Its text can name a namespace, never a credential; logged by type all the same.
            logger.warning(
                "Box map unreadable (%s); keeping the last good one (%d boxes).",
                _why(exc),
                len(self.boxes),
            )
            raise WorkersConfigError("box map unreadable") from None
        if hasattr(self.kube, "box_removals"):
            try:
                boxes = live_boxes(boxes, self.kube.box_removals())
            except Exception as exc:  # retired boxes stay in this round; the map itself was read
                logger.warning("box-removals unreadable (%s); using the whole box map.", _why(exc))
        self._replace(self.boxes, boxes)
        self._map_read = True

    @staticmethod
    def _replace(target: MutableMapping[str, str], boxes: Mapping[str, str]) -> None:
        # In place, so the restart worker, holding the same map, sees it too.
        target.clear()
        target.update(boxes)

    def _scale(self) -> None:
        with full_round(self.kube):
            self._scale_every_box()

    def _scale_every_box(self) -> None:
        held: set[str] = set()
        steps = reconcile_once(
            self.core,
            self.kube,
            self.boxes,
            self._waiting,
            stopping=self._stopping,
            codes=self.codes,
            watch=self.watch,
            box_facts=self.box_facts,
            map_read=self._map_read,
            reported_missing=self._reported_missing,
            still_unmapped=self._still_unmapped_once_per_pass(),
            room_since=self._room_since,
            room=self._room,
            no_room=self._no_room,
            start_steps=self._start_steps,
            steps_signal=self._steps_signal,
            nudge=self._nudge,
            held=held,
            last_observed=self._observed,
        )
        if self._map_read and hasattr(self.kube, "write_egress_held"):
            try:
                if self.kube.write_egress_held(held):
                    logger.info("Boxes held without a proxy login: %d.", len(held))
            except Exception as exc:  # the scaling above already happened; tried again next round
                logger.warning("egress-held not written (%s).", _why(exc))
        self._scaled = sum(1 for step in steps if step.action)
        self._scaled += scale_pool_boxes(self.core, self.kube)

    def _look_at_the_rest(self) -> None:
        assert self.watch is not None
        for machine_id, namespace in sorted(self.boxes.items()):
            if machine_id in self.watch.looked:
                continue
            self.watch.check(machine_id, namespace)  # never raises
            if self.box_facts is not None and machine_id in self.watch.last_pods:
                self.box_facts.see(machine_id, self.watch.last_pods[machine_id])

    def run_round(self) -> dict[str, str]:
        """One round: what each worker did, "ok", "failed" or "off"."""
        started = time.monotonic()
        self._took = {}
        outcome = {"box_map": self._guard("box map", self._reload)}
        self._scaled = 0
        if self.watch is not None:
            self.watch.looked.clear()
            self.watch.found = 0
            self.watch.new_pass()
        outcome["scaler"] = self._guard("scaler", self._scale) if self.scaler else "off"
        if self.watch is None:
            outcome["evictions"] = "off"
        else:
            outcome["evictions"] = self._guard("eviction watch", self._look_at_the_rest)
        outcome["box_facts"] = "off" if self.box_facts is None else outcome["evictions"]
        if self.cluster is None:
            outcome["cluster_report"] = "off"
        else:
            outcome["cluster_report"] = self._guard("cluster report", self.cluster.tick)
        if self.restart is None:
            outcome["restart"] = "off"
        else:
            outcome["restart"] = self._guard("restart", self.restart.tick)
        took = time.monotonic() - started
        # One line a round, so the pod's log shows it is alive: counts, fixed words and how long
        # each step took (a slow round says which step, and over SLOW_ROUND_S, it's a warning).
        logger.log(
            logging.WARNING if took >= SLOW_ROUND_S else logging.INFO,
            "Round: boxes=%d legacy_names=%d scaled=%d evicted=%d %s took=%.1fs (%s)",
            len(self.boxes),
            sum(
                1 for ns in self.boxes.values() if is_legacy(ns)
            ),  # a count only, never a name (`box_names`)
            self._scaled,
            0 if self.watch is None else self.watch.found,
            " ".join(f"{name}={state}" for name, state in outcome.items())
            # How the round read the boxes, where the client reads them in one LIST (`box_listing`).
            + (f" list={mode}" if (mode := getattr(self.kube, "list_mode", None)) else ""),
            took,
            " ".join(f"{name.replace(' ', '_')}={secs:.1f}s" for name, secs in self._took.items()),
        )
        return outcome

    # ---- the fast passes, between full rounds ----

    def starting(self, now: float) -> set[str]:
        """The boxes starting or waking, inside the start limit, and those stopping, inside the stop limit: the ones
        the 2 s passes look at, so Core hears each has come up or gone within one of them."""
        return {
            machine_id
            for machine_id, since in self._waiting.items()
            if machine_id in self.boxes and now - since <= START_LIMIT_S
        } | {
            machine_id
            for machine_id, since in self._stopping.items()
            if machine_id in self.boxes and now - since <= STOP_LIMIT_S
        }

    def _changed(self, listed: list[dict[str, Any]]) -> tuple[set[str], bool]:
        """Which of our boxes Core changed since it was last seen, and whether a machine not in the
        map changed (a box the provisioner may just have made). The first look only remembers."""
        first = not self._seen
        ours: set[str] = set()
        unknown = False
        listed_ids = {str(raw.get("machine_id", "")) for raw in listed}
        for gone in set(self._seen) - listed_ids:  # only what Core lists now is remembered
            del self._seen[gone]
        for raw in listed:
            machine_id = str(raw.get("machine_id", ""))
            now_seen = (raw.get("desired_state"), raw.get("revision"))
            before = self._seen.get(machine_id)
            self._seen[machine_id] = now_seen
            if first or before == now_seen:
                continue
            if machine_id in self.boxes:
                ours.add(machine_id)
            else:
                unknown = True
        return ours, unknown

    def fast_tick(self, now: float) -> float:
        """One quick look between full rounds; returns how long to wait before the next."""
        if not self.scaler:
            return self._interval
        starting = self.starting(now)
        if not starting and now < self._next_check:
            return self._next_check - now
        try:
            listed = self.core.machines()
        except Exception as exc:
            self._check_wait = min(self._check_wait * 2, self._interval)
            self._next_check = now + self._check_wait
            logger.warning("Fast check failed (%s); next in %gs.", _why(exc), self._check_wait)
            return self._check_wait
        self._check_wait = CHECK_S
        self._next_check = now + CHECK_S
        changed, unknown = self._changed(listed)
        if unknown:
            before = set(self.boxes)
            self._guard("box map", self._reload)
            changed |= {m for m in self.boxes if m not in before}
        targets = (changed | starting) & set(self.boxes)
        if targets:
            self._guard("fast scaler", lambda: self._fast_pass(listed, targets))
            took = self._took.get("fast scaler", 0.0)
            if took >= SLOW_ROUND_S:
                logger.warning("Fast pass took %.1fs for %d boxes.", took, len(targets))
        return FAST_S if self.starting(time.monotonic()) else CHECK_S

    def _still_unmapped_once_per_pass(self) -> Callable[[str], bool]:
        """For box_missing: the box map read again (one `get`), at most once per pass and only when a machine
        looks missing, after Core's list was read. A machine in it isn't missing (it was made since the round's
        read, and the map is updated in place); a failed read reports nothing."""
        fresh: dict[str, dict[str, str] | None] = {}

        def still_unmapped(machine_id: str) -> bool:
            if "map" not in fresh:
                try:
                    fresh["map"] = (
                        self._box_map() if callable(self._box_map) else self._load(self._box_map)
                    )
                except Exception as exc:
                    logger.warning("Box map re-read failed (%s); not reporting missing.", _why(exc))
                    fresh["map"] = None
                if fresh["map"] is not None:
                    self._replace(self.boxes, fresh["map"])
            found = fresh["map"]
            # An id the map can't say for (held in two shards) is never missing: its box may well be there.
            return (
                found is not None
                and machine_id not in found
                and machine_id not in getattr(found, "unsure", ())
            )

        return still_unmapped

    def _fast_pass(self, listed: list[dict[str, Any]], targets: set[str]) -> None:
        steps = reconcile_once(
            self.core,
            self.kube,
            self.boxes,
            self._waiting,
            stopping=self._stopping,
            codes=self.codes,
            listed=listed,
            only=targets,
            last_observed=self._observed,
            reported_missing=self._reported_missing,
            room_since=self._room_since,
            room=self._room,
            no_room=self._no_room,
            start_steps=self._start_steps,
            steps_signal=self._steps_signal,
            nudge=self._nudge,
        )
        acted = sum(1 for step in steps if step.action)
        if acted:
            logger.info("Fast pass: boxes=%d scaled=%d", len(steps), acted)

    def run(
        self,
        stop: threading.Event,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval
        next_round = clock()
        while not stop.is_set():
            now = clock()
            if now >= next_round:
                self.run_round()
                next_round = clock() + interval
                wait = FAST_S if self.starting(clock()) else CHECK_S
            else:
                wait = self.fast_tick(now)
            stop.wait(max(0.0, min(wait, next_round - clock())))


def operator_token_file(env: Mapping[str, str], controller_token: str) -> Path | None:
    """The operator bearer's file, for the restart worker's operator routes: required with the
    restart worker on (None with it off), readable, and not the controller's bearer."""
    if not switches_from_env(env)["restart"]:
        return None
    if not env.get(ENV_OPERATOR_TOKEN_FILE, "").strip():
        raise WorkersConfigError(f"{ENV_OPERATOR_TOKEN_FILE} is not set")
    path = Path(env[ENV_OPERATOR_TOKEN_FILE].strip())
    try:
        same = read_token(path) == controller_token
    except (OSError, ValueError) as exc:
        raise WorkersConfigError(
            f"the operator token could not be read ({type(exc).__name__})"
        ) from None
    if same:
        raise WorkersConfigError(
            f"{ENV_OPERATOR_TOKEN_FILE} must hold the operator's bearer, not the controller's"
        )
    return path


def build(env: Mapping[str, str], sa_dir: Path = SA_DIR) -> tuple[Workers, float]:
    """Everything from the environment and the mounts, refused whole if anything is wrong."""
    for key in (ENV_CORE_URL, ENV_CORE_TOKEN_FILE):
        if not env.get(key, "").strip():
            raise WorkersConfigError(f"{key} is not set")
    interval = interval_from_env(env)
    url, token_file = env[ENV_CORE_URL].strip(), Path(env[ENV_CORE_TOKEN_FILE])
    try:
        controller_token = read_token(token_file)
    except (OSError, ValueError) as exc:
        raise WorkersConfigError(
            f"the controller token could not be read ({type(exc).__name__})"
        ) from None
    operator_file = operator_token_file(env, controller_token)
    del controller_token
    core_context = core_tls_context(env)
    sa_token, sa_ca = sa_dir / "token", sa_dir / "ca.crt"
    try:
        read_token(sa_token)
    except (OSError, ValueError) as exc:
        raise WorkersConfigError(
            f"the service-account token could not be read ({type(exc).__name__})"
        ) from None
    if not sa_ca.is_file():
        raise WorkersConfigError("the service-account CA is not mounted")
    server = in_cluster_server(env)
    kube = InClusterKubeApi(server, sa_token, str(sa_ca))
    if env.get(ENV_BOX_MAP, "").strip():
        logger.warning("%s is no longer read: the box map is read through the API.", ENV_BOX_MAP)
    workers = Workers(
        FreshCore(url, token_file, CoreApi, core_context),
        kube,
        kube.box_map,
        env,
        restart_core=None
        if operator_file is None
        else FreshCore(url, operator_file, RestartCoreApi, core_context),
        restart_kube=InClusterRestartKubeApi(server, sa_token, str(sa_ca)),
    )
    return workers, interval


def core_tls_context(env: Mapping[str, str]) -> ssl.SSLContext | None:
    """The TLS context for every call to Core. With `SWITCH_HOSTED_WORKERS_CORE_CA` set, it
    trusts that file and nothing else: given `cafile`, Python loads only that file and not the
    system store, so the controller's bearer only ever goes to a server Core's own CA signed
    Nothing process-wide is changed. Unset, Core's clients keep the
    default system store, as before."""
    core_ca = env.get(ENV_CORE_CA, "").strip()
    if not core_ca:
        return None
    if not Path(core_ca).is_file():
        raise WorkersConfigError(f"{ENV_CORE_CA} is not a file")
    try:
        return ssl.create_default_context(cafile=core_ca)
    except (OSError, ssl.SSLError) as exc:
        raise WorkersConfigError(
            f"{ENV_CORE_CA} could not be read as a CA ({type(exc).__name__})"
        ) from None


def main(
    env: Mapping[str, str] | None = None,
    sa_dir: Path = SA_DIR,
    stop: threading.Event | None = None,
) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    env = dict(os.environ) if env is None else env
    try:
        workers, interval = build(env, sa_dir)
    except ValueError as exc:  # WorkersConfigError, and the cluster report's own refusals
        logger.error("Not starting: %s", exc)
        return 2
    if stop is None:
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    logger.info(
        "Workers on: interval=%gs scaler=%s evictions=%s box_facts=%s cluster_report=%s restart=%s",
        interval,
        workers.scaler,
        workers.watch is not None,
        workers.box_facts is not None,
        workers.cluster is not None,
        workers.restart is not None,
    )
    workers.run(stop, interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
