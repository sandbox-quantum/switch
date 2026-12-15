"""One LIST of every box's StatefulSet per pass (`box_listing`), for the scaler's full round and the update pass.

Against an in-memory API server at the HTTP-path level that copies what it answers, as a real one does: a pass over
10,000 boxes makes one paged list and no per-box reads; a box is read again by name just before any write, and a
change made after the list (`after_list`) is seen by that read; objects that aren't a box's are never used; and a
cluster refusing the list (403) gets exactly today's per-box reads, call for call, with the list asked again only
every ten minutes.
"""

from __future__ import annotations

import copy
import logging
import math
import re
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from switch_hosted_controller import box_listing
from switch_hosted_controller.box_image_rollout import Rollout, RolloutSettings, rollout_pass
from switch_hosted_controller.box_image_update import BoxImageKubeApi
from switch_hosted_controller.box_listing import BOX_SELECTOR, PAGE, RETRY_REFUSED_S, BoxLister
from switch_hosted_controller.box_scaler import KubeApi, full_round, reconcile_once
from switch_hosted_controller.workers_main import Workers

OLD = "registry.example/box@sha256:" + "1" * 64
NEW = "registry.example/box@sha256:" + "2" * 64
SCALER = {"SWITCH_HOSTED_WORKERS_SCALER": "1"}
STS_PATH = re.compile(r"/apis/apps/v1/namespaces/([^/]+)/statefulsets/([^/]+)(/scale)?")
SECRET_IN_ENV = "plain-text-credential-never-logged"


def ns(i: int) -> str:
    return f"agents-box-k1-{i:016x}"


def machine(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012x}"


def sts(
    namespace: str, replicas: int, ready: int, image: str = OLD, name: str = "box"
) -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app": "switch-box"},
            "resourceVersion": "1",
        },
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"name": "box", "image": image}]}},
        },
        "status": {"readyReplicas": ready},
    }


def not_a_box(namespace: str, name: str) -> dict[str, Any]:
    """Another app's StatefulSet that carries the box label, with a credential written into its env."""
    found = sts(namespace, 0, 0, OLD, name)
    found["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "PASSWORD", "value": SECRET_IN_ENV}
    ]
    return found


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ApiServer:
    """The Kubernetes API, as far as StatefulSets go: the list across namespaces (paged, by label) and each one and
    its scale by name, keyed by (namespace, name). Every answer is a copy, as from a real server. Every call is logged
    as (kind, namespace)."""

    def __init__(self, objects: dict[str, dict[str, Any]], list_allowed: bool = True):
        self.objects = {
            (o["metadata"]["namespace"], o["metadata"]["name"]): o for o in objects.values()
        }
        self.list_allowed = list_allowed
        self.calls: list[tuple[str, str]] = []
        self.after_list: Any = (
            None  # run once the last page is served: a change between the list and a write
        )
        self.expire_next_page = False

    def box(self, namespace: str) -> dict[str, Any]:
        return self.objects[(namespace, "box")]

    def count(self, kind: str) -> int:
        return sum(1 for k, _ in self.calls if k == kind)

    def call(self, method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        parts = urlsplit(path)
        if method == "GET" and parts.path == "/apis/apps/v1/statefulsets":
            self.calls.append(("list", ""))
            if not self.list_allowed:
                raise HTTPError(path, 403, "Forbidden", {}, None)  # type: ignore[arg-type]
            query = parse_qs(parts.query)
            assert query["labelSelector"] == [BOX_SELECTOR]
            start = int(query.get("continue", ["0"])[0])
            if start and self.expire_next_page:
                self.expire_next_page = False
                raise HTTPError(path, 410, "Gone", {}, None)  # type: ignore[arg-type]
            limit = int(query["limit"][0])
            labelled = [
                o
                for _, o in sorted(self.objects.items())
                if (o["metadata"].get("labels") or {}).get("app") == "switch-box"
            ]
            more = start + limit < len(labelled)
            answer = {
                "items": copy.deepcopy(labelled[start : start + limit]),
                "metadata": {"continue": str(start + limit)} if more else {},
            }
            if not more and self.after_list is not None:
                self.after_list()
                self.after_list = None
            return answer
        found = STS_PATH.fullmatch(parts.path)
        if found is None:
            return {}  # a box's other objects (its enrolment Secret): nothing there
        namespace, name, scale = found.group(1), found.group(2), found.group(3)
        kind = ("get" if method == "GET" else method.lower()) + ("_scale" if scale else "")
        self.calls.append((kind, namespace))
        current = self.objects.get((namespace, name))
        if current is None:
            raise HTTPError(path, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        if method == "GET":
            if scale:
                return {"spec": {"replicas": current["spec"]["replicas"]}}
            return copy.deepcopy(current)
        if method == "PATCH" and scale:
            current["spec"]["replicas"] = body["spec"]["replicas"]
            return {}
        if method == "PATCH":
            if body["metadata"]["resourceVersion"] != current["metadata"]["resourceVersion"]:
                raise HTTPError(path, 409, "Conflict", {}, None)  # type: ignore[arg-type]
            for container in current["spec"]["template"]["spec"]["containers"]:
                container["image"] = body["spec"]["template"]["spec"]["containers"][0]["image"]
            current["metadata"]["resourceVersion"] = str(
                int(current["metadata"]["resourceVersion"]) + 1
            )
            return copy.deepcopy(current)
        raise AssertionError(f"unexpected {method} {path}")


class ScalerKube(KubeApi):
    """The scaler's real client, on the in-memory API server."""

    def __init__(self, server: ApiServer, clock: Clock | None = None):
        self._fake = server
        self._template_images = {}
        if clock is not None:
            self._lister = BoxLister(self._call, clock)

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 0.0) -> dict:
        return self._fake.call(method, path, body)

    def enrol_code(self, namespace: str) -> str | None:
        return None

    def set_enrol_code(self, namespace: str, code: str | None) -> None:
        pass


class PerBoxKube(ScalerKube):
    """The scaler's client as it was: no list."""

    def __getattribute__(self, name: str) -> Any:
        if name in ("begin_round", "end_round", "from_listing"):
            raise AttributeError(name)
        return super().__getattribute__(name)


class Core:
    def __init__(self, machines: list[dict[str, Any]]):
        self.listed = machines
        self.observed: list[tuple[str, str]] = []

    def machines(self) -> list[dict[str, Any]]:
        return self.listed

    def pool(self) -> list[dict[str, Any]]:
        return []

    def prepare(self, machine_id: str) -> dict[str, Any]:
        return {"controllers": [{}]}

    def observe(self, machine_id: str, state: str, revision: int, error=None, **extra) -> None:  # type: ignore[no-untyped-def]
        self.observed.append((machine_id, state))


def fleet(n: int, asleep: frozenset[int] = frozenset()) -> tuple[dict, dict[str, str], Core]:
    boxes = {ns(i): sts(ns(i), 0 if i in asleep else 1, 0 if i in asleep else 1) for i in range(n)}
    box_map = {machine(i): ns(i) for i in range(n)}
    core = Core(
        [{"machine_id": machine(i), "desired_state": "running", "revision": 1} for i in range(n)]
    )
    return boxes, box_map, core


def pages(objects: int) -> int:
    return math.ceil(objects / PAGE)


# ---- the list itself ----


def test_twenty_thousand_boxes_in_one_paged_list_and_nothing_that_isnt_a_box():
    boxes = {ns(i): sts(ns(i), 0, 0) for i in range(20_000)}
    boxes["other"] = not_a_box(ns(0), "other")  # another name in a box namespace
    boxes["system"] = not_a_box("kube-system", "box")  # the name, outside any box namespace
    server = ApiServer(boxes)
    listed = BoxLister(server.call).read()
    assert listed is not None and set(listed) == {ns(i) for i in range(20_000)}
    assert all(o["metadata"]["name"] == "box" for o in listed.values())
    assert server.count("list") == pages(20_002)
    assert len(server.calls) == server.count("list")


def test_an_expired_page_token_starts_the_list_again_once():
    server = ApiServer({ns(i): sts(ns(i), 0, 0) for i in range(600)})
    server.expire_next_page = True
    listed = BoxLister(server.call).read()
    assert listed is not None and len(listed) == 600
    assert server.count("list") == 2 + pages(
        600
    )  # the first page, the expired one, then the whole list again


def test_a_list_that_fails_for_another_reason_falls_back_for_that_pass_only():
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    real = server.call
    failures = iter([HTTPError("x", 500, "Server Error", {}, None)])  # type: ignore[arg-type]

    def flaky(method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        if path.startswith("/apis/apps/v1/statefulsets?"):
            failure = next(failures, None)
            if failure is not None:
                raise failure
        return real(method, path, body)

    lister = BoxLister(flaky)
    assert lister.read() is None
    assert lister.read() is not None  # asked again at once: only a refusal waits


def test_a_reply_out_of_shape_falls_back():
    assert BoxLister(lambda method, path, **_: {"kind": "Status"}).read() is None


def test_no_statefulset_contents_are_logged_on_success_or_failure(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    boxes = {ns(0): sts(ns(0), 0, 0), "other": not_a_box(ns(0), "other")}
    BoxLister(ApiServer(boxes).call).read()
    BoxLister(ApiServer(boxes, list_allowed=False).call).read()

    def leaky(method: str, path: str, **_: Any) -> Any:
        raise HTTPError(path, 500, f"error with {SECRET_IN_ENV}", {}, None)  # type: ignore[arg-type]

    BoxLister(leaky).read()
    BoxLister(
        lambda method, path, **_: {"items": [not_a_box(ns(0), "x")], "metadata": {"continue": 7}}
    ).read()
    assert caplog.records  # the failures were logged
    assert not [
        r for r in caplog.records if SECRET_IN_ENV in r.getMessage() or ns(0) in r.getMessage()
    ]


# ---- the scaler's full round ----


def test_a_full_round_over_10000_boxes_reads_them_in_one_paged_list():
    boxes, box_map, core = fleet(10_000)
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server), lambda: box_map, SCALER)
    for _ in range(2):
        server.calls.clear()
        assert workers.run_round()["scaler"] == "ok"
        # One list a round, in pages, and not one read or write of a single box.
        assert server.count("list") == pages(10_000)
        assert len(server.calls) == server.count("list")


def test_only_a_box_being_scaled_is_read_by_name_and_just_before_its_write():
    boxes, box_map, core = fleet(10_000, asleep=frozenset({7, 4242, 9999}))
    server = ApiServer(boxes)
    Workers(core, ScalerKube(server), lambda: box_map, SCALER).run_round()
    expected: list[tuple[str, str]] = []
    for i in (7, 4242, 9999):
        expected += [("get_scale", ns(i)), ("get", ns(i)), ("patch_scale", ns(i))]
    assert [c for c in server.calls if c[0] != "list"] == expected
    assert all(server.box(ns(i))["spec"]["replicas"] == 1 for i in (7, 4242, 9999))


def test_a_box_started_between_the_list_and_the_write_is_not_scaled_again():
    boxes, box_map, core = fleet(50, asleep=frozenset({3}))
    core.listed[4]["desired_state"] = "stopped"
    server = ApiServer(boxes)

    def someone_changed_them() -> None:
        server.box(ns(3))["spec"]["replicas"] = 1  # started elsewhere
        server.box(ns(4))["spec"]["replicas"] = 0  # stopped elsewhere

    server.after_list = someone_changed_them
    Workers(core, ScalerKube(server), lambda: box_map, SCALER).run_round()
    assert ("get_scale", ns(3)) in server.calls and ("get_scale", ns(4)) in server.calls
    assert not [c for c in server.calls if c[0] == "patch_scale"]


def test_a_box_the_list_lacks_is_read_by_name_so_a_missing_box_is_still_reported():
    boxes, box_map, core = fleet(5)
    boxes[ns(1)]["metadata"]["labels"] = {}  # made by hand before the operator: no label
    del boxes[ns(2)]  # gone from the cluster
    core.listed[2]["box_expected"] = True
    server = ApiServer(boxes)
    kube = ScalerKube(server)
    with full_round(kube):
        steps = reconcile_once(core, kube, box_map)
    assert [c for c in server.calls if c[0] != "list"] == [
        ("get_scale", ns(1)),
        ("get", ns(1)),
        ("get_scale", ns(2)),
    ]
    assert {s.machine_id for s in steps} == {machine(i) for i in (0, 1, 3, 4)}
    assert (machine(2), "error") in core.observed


def test_a_cluster_without_the_list_grant_gets_exactly_todays_reads(
    caplog: pytest.LogCaptureFixture,
):
    boxes, box_map, core = fleet(40, asleep=frozenset({5}))
    today = ApiServer(copy.deepcopy(boxes))
    Workers(
        Core(copy.deepcopy(core.listed)), PerBoxKube(today), lambda: box_map, SCALER
    ).run_round()

    server = ApiServer(boxes, list_allowed=False)
    clock = Clock()
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    with caplog.at_level(logging.INFO, logger=box_listing.__name__):
        workers.run_round()
    assert server.calls[0] == ("list", "")  # refused once
    assert server.calls[1:] == today.calls  # then today's round, call for call
    assert sum("can't be listed" in r.getMessage() for r in caplog.records) == 1

    # Within ten minutes the list isn't asked again: every round is today's.
    for _ in range(3):
        clock.now += 60
        server.calls.clear()
        workers.run_round()
        assert server.count("list") == 0
        assert server.count("get_scale") == 40 and server.count("get") == 40

    # Then it's asked again, still refused, with no second line.
    clock.now += RETRY_REFUSED_S
    server.calls.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=box_listing.__name__):
        workers.run_round()
    assert server.count("list") == 1
    assert not [r for r in caplog.records if "can't be listed" in r.getMessage()]

    # Once granted, the next try lists, and the round reads no box by name.
    server.list_allowed = True
    clock.now += RETRY_REFUSED_S
    server.calls.clear()
    workers.run_round()
    assert server.calls == [("list", "")]


class Codes:
    """A box running but never registered, its code gone dead: the restart branch."""

    def before_start(self, machine_id: str, namespace: str) -> None:
        pass

    def stuck(self, machine_id: str, namespace: str, waited_s: float) -> bool:
        return True

    def registered(self, machine_id: str, namespace: str) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: None


def test_the_dead_code_restart_reads_the_box_again_first():
    boxes, box_map, core = fleet(3)
    for i in range(3):
        boxes[ns(i)]["status"]["readyReplicas"] = 0  # up, not ready: waiting on its code
    server = ApiServer(boxes)

    def came_ready_meanwhile() -> None:
        server.box(ns(1))["status"]["readyReplicas"] = 1
        server.box(ns(2))["spec"]["replicas"] = 0  # stopped meanwhile

    server.after_list = came_ready_meanwhile
    kube = ScalerKube(server)
    clock = iter(range(0, 10_000, 1000))
    with full_round(kube):
        reconcile_once(core, kube, box_map, codes=Codes(), now=lambda: float(next(clock)))  # type: ignore[arg-type]
    # Only the box still up and not ready is restarted; each was read by name before deciding.
    assert [c for c in server.calls if c[0] == "patch_scale"] == [("patch_scale", ns(0))]
    assert {n for k, n in server.calls if k == "get_scale"} == {ns(0), ns(1), ns(2)}


# ---- the operator's update pass ----


def settings_for(canary: int) -> RolloutSettings:
    return RolloutSettings(image=NEW, allowed=frozenset({OLD}), canary=frozenset({ns(canary)}))


def test_an_update_pass_over_10000_boxes_reads_them_in_one_paged_list():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(10_000)}
    boxes[ns(1)] = sts(ns(1), 0, 0, OLD)  # the canary, asleep on the old image
    server = ApiServer(boxes)
    state = rollout_pass(
        BoxImageKubeApi(server.call), sorted(boxes), settings_for(1), Rollout(), 0.0
    )
    assert server.count("list") == pages(10_000)
    # The one box moved is read again by name just before its write; no other box is read by name.
    assert [c for c in server.calls if c[0] != "list"] == [("get", ns(1)), ("patch", ns(1))]
    assert set(state.moved) == {ns(1)}


def test_an_update_pass_without_the_list_grant_reads_each_box_as_today():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(30)}
    boxes[ns(1)] = sts(ns(1), 0, 0, OLD)

    class PerBoxImages(BoxImageKubeApi):
        def __getattribute__(self, name: str) -> Any:
            if name == "statefulsets":
                raise AttributeError(name)
            return super().__getattribute__(name)

    today = ApiServer(copy.deepcopy(boxes))
    rollout_pass(PerBoxImages(today.call), sorted(boxes), settings_for(1), Rollout(), 0.0)

    server = ApiServer(boxes, list_allowed=False)
    api = BoxImageKubeApi(server.call)
    clock = Clock()
    api._lister = BoxLister(server.call, clock)
    first = rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 0.0)
    assert server.calls[0] == ("list", "")
    assert server.calls[1:] == today.calls
    assert set(first.moved) == {ns(1)}

    clock.now += 60
    server.calls.clear()
    rollout_pass(api, sorted(boxes), settings_for(1), first, 60.0)
    assert server.count("list") == 0 and server.count("get") == 30


def test_a_box_woken_between_the_list_and_the_write_is_never_patched():
    boxes = {ns(i): sts(ns(i), 0, 0, OLD) for i in range(3)}
    server = ApiServer(boxes)

    def woken() -> None:
        server.box(ns(1))["spec"]["replicas"] = 1

    server.after_list = woken
    state = rollout_pass(
        BoxImageKubeApi(server.call), sorted(boxes), settings_for(1), Rollout(), 0.0
    )
    assert ("get", ns(1)) in server.calls  # read again by name, and found awake
    assert not state.moved
    assert not [c for c in server.calls if c[0] == "patch"]


def test_a_box_the_update_list_lacks_is_read_by_name_and_non_boxes_are_never_touched():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(3)}
    boxes[ns(2)]["metadata"]["labels"] = {}
    boxes["other"] = not_a_box(ns(0), "other")
    boxes["system"] = not_a_box("kube-system", "box")
    server = ApiServer(boxes)
    rollout_pass(
        BoxImageKubeApi(server.call),
        [ns(0), ns(1), ns(2), ns(9)],
        RolloutSettings(image=NEW, allowed=frozenset({OLD})),
        Rollout(),
        0.0,
    )
    assert [c for c in server.calls if c[0] != "list"] == [("get", ns(2)), ("get", ns(9))]
    assert (
        server.objects[(ns(0), "other")]["spec"]["template"]["spec"]["containers"][0]["image"]
        == OLD
    )
    assert (
        server.objects[("kube-system", "box")]["spec"]["template"]["spec"]["containers"][0]["image"]
        == OLD
    )
