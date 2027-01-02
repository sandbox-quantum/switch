"""One LIST of every box's StatefulSet (`box_listing`), for the scaler's full round and the update pass.

Against an in-memory API server at the HTTP-path level that copies what it answers, as a real one does:
- a pass over 10,000 boxes makes one list, from the API server's cache, and no per-box reads;
- a server that ignores `limit` sends 50,000 boxes in one reply, which is read as it streams and kept small;
- the scaler lists once a minute and reuses the list in between, re-reading by name any box it writes or that waits;
- a failed list backs off, with the last list used while young enough, and never turns into a read per box;
- a cluster refusing the list (403) gets exactly today's per-box reads, call for call;
- a box is read again by name just before any write (`after_list` changes boxes after the list is served);
- objects that aren't a box's are never used, and nothing of a StatefulSet's contents is logged.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import logging
import math
import re
import threading
import time
import tracemalloc
from collections.abc import Iterator
from email.message import Message
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from switch_hosted_controller import box_listing, workers_main
from switch_hosted_controller.box_image_rollout import Rollout, RolloutSettings, rollout_pass
from switch_hosted_controller.box_image_update import BoxImageKubeApi
from switch_hosted_controller.box_listing import (
    BACKOFF_FIRST_S,
    BACKOFF_MAX_S,
    BOX_SELECTOR,
    PAGE,
    RETRY_REFUSED_S,
    BoxLister,
    ListUnavailable,
    open_from_call,
    slim,
)
from switch_hosted_controller.box_scaler import (
    LIST_EVERY_S,
    LIST_STALE_S,
    START_LIMIT_S,
    KubeApi,
    full_round,
    reconcile_once,
)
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
            "template": {
                "spec": {
                    "initContainers": [{"name": "starter", "image": image}],
                    "containers": [{"name": "box", "image": image}],
                }
            },
        },
        "status": {"readyReplicas": ready, "replicas": replicas},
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


def http_error(code: int, headers: dict[str, str] | None = None) -> HTTPError:
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return HTTPError("https://cluster/x", code, "status", message, io.BytesIO(b""))


class ApiServer:
    """The Kubernetes API, as far as StatefulSets go: the list across namespaces (by label, paged unless
    `ignore_limit`, as a cache without paging), and each one and its scale by name, keyed by (namespace, name). Every
    answer is a copy, as from a real server. Every call is logged as (kind, namespace), each list's query in
    `list_queries`. `list_fails` is a queue of statuses the next lists answer."""

    def __init__(
        self,
        objects: dict[str, dict[str, Any]],
        list_allowed: bool = True,
        ignore_limit: bool = False,
    ):
        self.objects = {
            (o["metadata"]["namespace"], o["metadata"]["name"]): o for o in objects.values()
        }
        self.list_allowed = list_allowed
        self.ignore_limit = ignore_limit
        self.calls: list[tuple[str, str]] = []
        self.list_queries: list[dict[str, list[str]]] = []
        self.list_fails: list[HTTPError] = []
        self.after_list: Any = (
            None  # run once the last page is served: a change between the list and a write
        )
        self.expire_next_page = False

    def box(self, namespace: str) -> dict[str, Any]:
        return self.objects[(namespace, "box")]

    def count(self, kind: str) -> int:
        return sum(1 for k, _ in self.calls if k == kind)

    def by_name(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "list"]

    def open_list(self, path: str, timeout: float = 0.0) -> io.BytesIO:
        return io.BytesIO(json.dumps(self.call("GET", path)).encode())

    def call(self, method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        parts = urlsplit(path)
        if method == "GET" and parts.path == "/apis/apps/v1/statefulsets":
            self.calls.append(("list", ""))
            query = parse_qs(parts.query)
            self.list_queries.append(query)
            if not self.list_allowed:
                raise http_error(403)
            if self.list_fails:
                raise self.list_fails.pop(0)
            assert query["labelSelector"] == [BOX_SELECTOR]
            # The API server refuses a resourceVersion beside a page token.
            assert not ("continue" in query and "resourceVersion" in query)
            start = int(query.get("continue", ["0"])[0])
            if start and self.expire_next_page:
                self.expire_next_page = False
                raise http_error(410)
            labelled = [
                o
                for _, o in sorted(self.objects.items())
                if (o["metadata"].get("labels") or {}).get("app") == "switch-box"
            ]
            limit = len(labelled) + 1 if self.ignore_limit else int(query["limit"][0])
            more = start + limit < len(labelled)
            answer = {
                "kind": "StatefulSetList",
                "metadata": {
                    "resourceVersion": "9",
                    **({"continue": str(start + limit)} if more else {}),
                },
                "items": copy.deepcopy(labelled[start : start + limit]),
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
            raise http_error(404)
        if method == "GET":
            if scale:
                return {"spec": {"replicas": current["spec"]["replicas"]}}
            return copy.deepcopy(current)
        if method == "PATCH" and scale:
            current["spec"]["replicas"] = body["spec"]["replicas"]
            return {}
        if method == "PATCH":
            if body["metadata"]["resourceVersion"] != current["metadata"]["resourceVersion"]:
                raise http_error(409)
            for group in ("initContainers", "containers"):
                for container in current["spec"]["template"]["spec"][group]:
                    container["image"] = body["spec"]["template"]["spec"][group][0]["image"]
            current["metadata"]["resourceVersion"] = str(
                int(current["metadata"]["resourceVersion"]) + 1
            )
            return copy.deepcopy(current)
        raise AssertionError(f"unexpected {method} {path}")


class ScalerKube(KubeApi):
    """The scaler's real client, on the in-memory API server, its LIST on the test's clock."""

    def __init__(self, server: ApiServer, clock: Clock | None = None):
        self._fake = server
        self._template_images = {}
        if clock is not None:
            self._lister = BoxLister(
                self.open_list, clock, every_s=LIST_EVERY_S, stale_s=LIST_STALE_S
            )

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 0.0) -> dict:
        return self._fake.call(method, path, body)

    def open_list(self, path: str, timeout: float = 0.0) -> io.BytesIO:  # type: ignore[override]
        return self._fake.open_list(path, timeout)

    def enrol_code(self, namespace: str) -> str | None:
        return None

    def set_enrol_code(self, namespace: str, code: str | None) -> None:
        pass


class PerBoxKube(ScalerKube):
    """The scaler's client as it was: no list."""

    def __getattribute__(self, name: str) -> Any:
        if name in ("begin_round", "end_round", "from_listing", "list_mode"):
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


def lister(server: ApiServer, clock: Clock | None = None, **kwargs: float) -> BoxLister:
    return BoxLister(server.open_list, clock or Clock(), **kwargs)


# ---- the list itself ----


def test_twenty_thousand_boxes_from_the_cache_in_pages_and_nothing_that_isnt_a_box():
    boxes = {ns(i): sts(ns(i), 0, 0) for i in range(20_000)}
    boxes["other"] = not_a_box(ns(0), "other")  # another name in a box namespace
    boxes["system"] = not_a_box("kube-system", "box")  # the name, outside any box namespace
    server = ApiServer(boxes)
    listed = lister(server).read()
    assert listed is not None and set(listed) == {ns(i) for i in range(20_000)}
    assert server.count("list") == pages(20_002)
    assert len(server.calls) == server.count("list")
    # The first page from the API server's cache; each continued page by its token alone.
    first, *rest = server.list_queries
    assert first["resourceVersion"] == ["0"] and "continue" not in first
    assert rest and all("continue" in q and "resourceVersion" not in q for q in rest)


def test_a_server_that_ignores_the_page_size_sends_every_box_in_one_reply():
    server = ApiServer({ns(i): sts(ns(i), 0, 0) for i in range(3_000)}, ignore_limit=True)
    listed = lister(server).read()
    assert listed is not None and len(listed) == 3_000
    assert server.count("list") == 1


def test_each_box_keeps_only_its_replicas_ready_pods_and_images_frozen_and_shared():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(4)}
    boxes[ns(9)] = sts(ns(9), 0, 0, OLD)
    for box in boxes.values():
        box["metadata"]["annotations"] = {"big": "x" * 5000}
        box["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": "A", "value": "b"}]
        box["spec"]["template"]["spec"]["volumes"] = [{"name": "data"}]
    listed = lister(ApiServer(boxes)).read()
    assert listed is not None
    one = listed[ns(0)]
    as_json = json.loads(
        json.dumps(one, default=lambda o: dict(o) if hasattr(o, "keys") else list(o))
    )
    assert as_json == {
        "spec": {
            "replicas": 1,
            "template": {
                "spec": {
                    "containers": [{"name": "box", "image": NEW}],
                    "initContainers": [{"name": "starter", "image": NEW}],
                }
            },
        },
        "status": {"readyReplicas": 1, "replicas": 1},
    }
    assert all(listed[ns(i)] is one for i in range(4))  # one object for boxes in the same state
    assert listed[ns(9)] is not one
    with pytest.raises(TypeError):
        one["spec"] = {}  # type: ignore[index]


def test_fifty_thousand_full_size_boxes_in_one_reply_stay_small():
    """The worst case: a server that ignores `limit` sends all 50,000 boxes, about 10 KB each (half a gigabyte), in
    one reply. Read as it streams, the lister's memory stays a few MB, and so does what it keeps."""
    count = 50_000
    template = sts("NAMESPACE", 0, 0, OLD)
    template["metadata"]["annotations"] = {"pad": "p" * 7000}
    template["metadata"]["managedFields"] = [
        {"manager": "kube-controller-manager", "fieldsV1": {"f:x": {}}}
    ]
    template["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": f"E{i}", "value": "v" * 40} for i in range(30)
    ]
    item = json.dumps(template)
    head, tail = item.split('"NAMESPACE"')
    size = len(item) * count

    class Reply(io.RawIOBase):
        """The reply, made as it's read: never all in memory, here either."""

        def __init__(self) -> None:
            self.parts = self._parts()
            self.left = b""

        def _parts(self) -> Iterator[bytes]:
            yield b'{"kind":"StatefulSetList","metadata":{"resourceVersion":"9"},"items":['
            for i in range(count):
                yield ((", " if i else "") + head + f'"{ns(i)}"' + tail).encode()
            yield b"]}"

        def readable(self) -> bool:
            return True

        def read(self, n: int = -1) -> bytes:
            while len(self.left) < n:
                part = next(self.parts, None)
                if part is None:
                    break
                self.left += part
            out, self.left = self.left[:n], self.left[n:]
            return out

    started = time.monotonic()
    tracemalloc.start()
    try:
        listed = BoxLister(lambda path, timeout: Reply()).read()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    took = time.monotonic() - started
    assert listed is not None and len(listed) == count
    assert size > 450_000_000
    assert peak < 24 * 1024 * 1024, (
        f"peak {peak / 1e6:.1f} MB"
    )  # the namespaces themselves are about 5 MB
    print(f"50k boxes, {size / 1e6:.0f} MB reply: peak {peak / 1e6:.1f} MB, {took:.1f}s")


@pytest.mark.parametrize("chunk", [1, 7, 4096])
def test_the_reply_is_read_right_across_any_chunk_boundary(monkeypatch, chunk):
    monkeypatch.setattr(box_listing, "CHUNK", chunk)
    boxes = {ns(i): sts(ns(i), i % 2, 0) for i in range(5)}
    boxes[ns(1)]["metadata"]["annotations"] = {"note": 'é ☃ "quoted" \\ ]}'}
    reply = json.dumps(
        {"items": list(boxes.values()), "metadata": {"continue": ""}, "kind": "L"}, indent=1
    )
    listed = BoxLister(lambda path, timeout: io.BytesIO(reply.encode())).read()
    assert listed is not None and sorted(listed) == sorted(boxes)
    assert [listed[ns(i)]["spec"]["replicas"] for i in range(5)] == [0, 1, 0, 1, 0]


@pytest.mark.parametrize(
    "reply",
    [
        b'{"items":null,"metadata":{}}',
        b'{"items":[]}',
        b"{}",
    ],
)
def test_an_empty_list_reads_as_no_boxes(reply):
    assert BoxLister(lambda path, timeout: io.BytesIO(reply)).read() == {}


@pytest.mark.parametrize(
    "reply",
    [b'{"items":[{"metadata":', b"[1,2]", b"not json", b'{"items":[{}] "x"', b""],
)
def test_a_reply_cut_short_or_out_of_shape_backs_off(reply):
    with pytest.raises(ListUnavailable):
        BoxLister(lambda path, timeout: io.BytesIO(reply)).read()


def test_an_expired_page_token_starts_the_list_again_once():
    server = ApiServer({ns(i): sts(ns(i), 0, 0) for i in range(600)})
    server.expire_next_page = True
    listed = lister(server).read()
    assert listed is not None and len(listed) == 600
    assert server.count("list") == 2 + pages(
        600
    )  # the first page, the expired one, then the whole list again


def test_a_failed_list_backs_off_doubling_and_uses_its_last_list_meanwhile():
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    reader = lister(server, clock, every_s=60, stale_s=600)
    first = reader.read()
    assert reader.mode == "list"
    server.list_fails = [http_error(500), http_error(429), http_error(503)]
    clock.now += 60
    assert reader.read() is first and reader.mode == "stale"  # failed: asked again in 30 s
    lists = server.count("list")
    clock.now += BACKOFF_FIRST_S - 1
    assert reader.read() is first and server.count("list") == lists  # not asked again yet
    clock.now += 1
    assert reader.read() is first and server.count("list") == lists + 1  # failed again: now 60 s
    clock.now += 2 * BACKOFF_FIRST_S - 1
    reader.read()
    assert server.count("list") == lists + 1
    clock.now += 1
    reader.read()
    assert server.count("list") == lists + 2  # failed a third time: 120 s
    clock.now += 4 * BACKOFF_FIRST_S
    fresh = reader.read()
    assert reader.mode == "list" and fresh is not first  # listed again: the wait starts over
    assert len(server.by_name()) == 0  # never a read per box


def test_past_its_age_limit_the_last_list_isnt_used_and_the_pass_waits():
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    reader = lister(server, clock, every_s=60, stale_s=600)
    reader.read()
    server.list_fails = [http_error(500)] * 20
    clock.now += 601
    with pytest.raises(ListUnavailable):
        reader.read()
    assert reader.mode == "off"
    assert len(server.by_name()) == 0


def test_a_retry_after_is_honoured_up_to_the_longest_wait():
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    server.list_fails = [http_error(429, {"Retry-After": "120"})]
    reader = lister(server, clock, stale_s=600)
    with pytest.raises(ListUnavailable):
        reader.read()
    clock.now += 119
    with pytest.raises(ListUnavailable):
        reader.read()
    assert server.count("list") == 1
    clock.now += 1
    assert reader.read() is not None


def test_a_refused_list_reads_box_by_box_and_is_asked_again_later(caplog):
    caplog.set_level(logging.INFO, logger=box_listing.__name__)
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)}, list_allowed=False)
    reader = lister(server, clock, every_s=60, stale_s=600)
    assert reader.read() is None and reader.mode == "get"
    clock.now += RETRY_REFUSED_S - 1
    assert reader.read() is None
    assert server.count("list") == 1
    clock.now += 1
    server.list_allowed = True
    assert reader.read() is not None
    assert sum("can't be listed" in r.getMessage() for r in caplog.records) == 1


def test_no_statefulset_contents_are_logged_on_success_or_failure(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    boxes = {ns(0): sts(ns(0), 0, 0), "other": not_a_box(ns(0), "other")}
    lister(ApiServer(boxes)).read()
    lister(ApiServer(boxes, list_allowed=False)).read()
    failing = ApiServer(boxes)
    failing.list_fails = [http_error(500)]
    with pytest.raises(ListUnavailable):
        lister(failing).read()
    leaky = json.dumps({"items": [not_a_box(ns(0), "x")], "metadata": {"continue": 7}})
    with pytest.raises(ListUnavailable):
        BoxLister(lambda path, timeout: io.BytesIO(leaky[:-30].encode())).read()
    assert caplog.records  # the failures were logged
    assert not [
        r for r in caplog.records if SECRET_IN_ENV in r.getMessage() or ns(0) in r.getMessage()
    ]


def test_slim_leaves_out_anything_that_isnt_a_box():
    assert slim(not_a_box(ns(0), "other")) is None
    assert slim(not_a_box("kube-system", "box")) is None
    assert (
        slim({"metadata": {"name": "box", "namespace": ns(0)}, "spec": {"replicas": True}})[1][
            "spec"
        ]["replicas"]
        == 0
    )  # not a count: none


# ---- the scaler's full round ----


def test_a_full_round_over_10000_boxes_reads_them_in_one_list():
    boxes, box_map, core = fleet(10_000)
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server), lambda: box_map, SCALER)
    assert workers.run_round()["scaler"] == "ok"
    # One list, in pages, and not one read or write of a single box.
    assert server.count("list") == pages(10_000)
    assert len(server.calls) == server.count("list")


def test_rounds_within_a_minute_reuse_the_list(caplog):
    caplog.set_level(logging.INFO, logger="switch_hosted_controller.workers_main")
    boxes, box_map, core = fleet(100)
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    workers.run_round()
    for _ in range(5):
        clock.now += 10
        server.calls.clear()
        assert workers.run_round()["scaler"] == "ok"
        assert server.calls == []  # nothing read: the list is reused, and every box is as wanted
    clock.now += 10
    workers.run_round()
    assert server.count("list") == 1
    rounds = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Round:")]
    assert "list=list" in rounds[0] and "list=cached" in rounds[1]


def test_only_a_box_being_scaled_is_read_by_name_and_just_before_its_write():
    boxes, box_map, core = fleet(10_000, asleep=frozenset({7, 4242, 9999}))
    server = ApiServer(boxes)
    Workers(core, ScalerKube(server), lambda: box_map, SCALER).run_round()
    expected: list[tuple[str, str]] = []
    for i in (7, 4242, 9999):
        expected += [("get_scale", ns(i)), ("get", ns(i)), ("patch_scale", ns(i))]
    assert server.by_name() == expected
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


def test_a_box_that_came_up_after_the_list_is_never_reported_failed_from_it():
    """A box waiting to come up past the start limit is reported failed: from a list a minute old, it's read again by
    name first, and a box that has since come up is reported running instead."""
    boxes, box_map, core = fleet(3)
    for i in range(3):
        boxes[ns(i)]["status"]["readyReplicas"] = 0
    server = ApiServer(boxes)
    kube = ScalerKube(server, Clock())
    with full_round(kube):
        pass  # the list, taken now
    server.box(ns(1))["status"]["readyReplicas"] = 1  # came up since
    started = 0.0
    waiting = {machine(i): started for i in range(3)}
    with full_round(kube):  # reused
        reconcile_once(core, kube, box_map, waiting, now=lambda: started + START_LIMIT_S + 1)
    assert (machine(1), "running") in core.observed
    assert (machine(1), "error") not in core.observed
    assert {n for k, n in server.calls if k == "get_scale"} == {ns(0), ns(1), ns(2)}


def test_while_the_list_backs_off_rounds_use_the_last_one_then_wait_and_starts_go_on():
    boxes, box_map, core = fleet(200)
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    workers.run_round()
    server.list_fails = [http_error(500)] * 100
    for _ in range(
        6
    ):  # ten minutes of failing lists: the last list is used, and no box is read by name
        clock.now += 100
        server.calls.clear()
        assert workers.run_round()["scaler"] == "ok"
        assert server.by_name() == []
    clock.now += 100
    server.calls.clear()
    assert workers.run_round()["scaler"] == "failed"  # too old now: the round's box steps wait
    assert server.by_name() == []
    # A box Core wants started still is, by the fast pass, which reads only it, by name.
    server.box(ns(5))["spec"]["replicas"] = 0
    server.calls.clear()
    workers._fast_pass(core.listed, {machine(5)})
    assert server.by_name()[-1] == ("patch_scale", ns(5))
    assert {n for _, n in server.by_name()} == {ns(5)}


def test_a_box_the_list_lacks_is_read_by_name_so_a_missing_box_is_still_reported():
    boxes, box_map, core = fleet(5)
    boxes[ns(1)]["metadata"]["labels"] = {}  # made by hand before the operator: no label
    del boxes[ns(2)]  # gone from the cluster
    core.listed[2]["box_expected"] = True
    server = ApiServer(boxes)
    kube = ScalerKube(server)
    with full_round(kube):
        steps = reconcile_once(core, kube, box_map)
    assert server.by_name() == [("get_scale", ns(1)), ("get", ns(1)), ("get_scale", ns(2))]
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

    for _ in range(3):  # within ten minutes it isn't asked again: every round is today's
        clock.now += 60
        server.calls.clear()
        workers.run_round()
        assert server.count("list") == 0
        assert server.count("get_scale") == 40 and server.count("get") == 40

    server.list_allowed = (
        True  # once granted, the next try lists, and the round reads no steady box by name
    )
    server.box(ns(5))["status"]["readyReplicas"] = 1  # the box started above has come up
    clock.now += RETRY_REFUSED_S
    server.calls.clear()
    workers.run_round()
    # Only the box that came up, last reported provisioning, is confirmed by name before it's reported running.
    assert server.calls[0] == ("list", "") and {n for _, n in server.by_name()} == {ns(5)}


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
    # Each was read by name before deciding: only the box still up and not ready is restarted (scaled to 0), the one
    # that came up is left alone, and the one stopped meanwhile is started, as Core wants.
    assert {n for k, n in server.calls if k == "get_scale"} == {ns(0), ns(1), ns(2)}
    assert [c for c in server.calls if c[0] == "patch_scale"] == [
        ("patch_scale", ns(0)),
        ("patch_scale", ns(2)),
    ]
    assert [server.box(ns(i))["spec"]["replicas"] for i in range(3)] == [0, 1, 1]


# ---- the operator's update pass ----


def settings_for(asleep: int) -> RolloutSettings:
    """The update to NEW. No canary stage (#2775): `asleep` names the box the test leaves asleep on OLD, the one
    the pass moves."""
    del asleep
    return RolloutSettings(image=NEW, allowed=frozenset({OLD}))


def images(server: ApiServer) -> BoxImageKubeApi:
    return BoxImageKubeApi(server.call, server.open_list)


def test_an_update_pass_over_10000_boxes_reads_them_in_one_list():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(10_000)}
    boxes[ns(1)] = sts(ns(1), 0, 0, OLD)  # the canary, asleep on the old image
    server = ApiServer(boxes)
    state = rollout_pass(images(server), sorted(boxes), settings_for(1), Rollout(), 0.0)
    assert server.count("list") == pages(10_000)
    assert server.list_queries[0]["resourceVersion"] == ["0"]
    # The one box moved is read again by name just before its write; no other box is read by name.
    assert server.by_name() == [("get", ns(1)), ("patch", ns(1))]
    assert set(state.moved) == {ns(1)}


def test_each_update_pass_lists_afresh():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(10)}
    server = ApiServer(boxes)
    api = images(server)
    rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 0.0)
    rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 60.0)
    assert server.count("list") == 2


def test_an_update_pass_while_the_list_backs_off_waits_rather_than_read_each_box():
    boxes = {ns(i): sts(ns(i), 0, 0, OLD) for i in range(30)}
    server = ApiServer(boxes)
    server.list_fails = [http_error(503)]
    with pytest.raises(ListUnavailable):
        rollout_pass(images(server), sorted(boxes), settings_for(1), Rollout(), 0.0)
    assert server.by_name() == []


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
    api = images(server)
    clock = Clock()
    api._lister = BoxLister(server.open_list, clock)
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
    state = rollout_pass(images(server), sorted(boxes), settings_for(1), Rollout(), 0.0)
    assert ("get", ns(1)) in server.calls  # read again by name, and found awake
    # No canary stage: the other two asleep boxes move; the woken one is never patched.
    assert set(state.moved) == {ns(0), ns(2)}
    assert ("patch", ns(1)) not in server.calls


def test_a_box_the_update_list_lacks_is_read_by_name_and_non_boxes_are_never_touched():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(3)}
    boxes[ns(2)]["metadata"]["labels"] = {}
    boxes["other"] = not_a_box(ns(0), "other")
    boxes["system"] = not_a_box("kube-system", "box")
    server = ApiServer(boxes)
    rollout_pass(
        images(server),
        [ns(0), ns(1), ns(2), ns(9)],
        RolloutSettings(image=NEW, allowed=frozenset({OLD})),
        Rollout(),
        0.0,
    )
    assert server.by_name() == [("get", ns(2)), ("get", ns(9))]
    for key in ((ns(0), "other"), ("kube-system", "box")):
        assert server.objects[key]["spec"]["template"]["spec"]["containers"][0]["image"] == OLD


def test_a_client_without_a_streaming_read_still_lists():
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    assert BoxLister(open_from_call(server.call)).read() is not None


# ---- off the loop, and the alert ----


class SlowServer(ApiServer):
    """Its list waits until `go` is set, as 50,000 boxes take seconds to send."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.go = threading.Event()
        self.go.set()
        self.listing = threading.Event()

    def open_list(self, path: str, timeout: float = 0.0) -> io.BytesIO:
        self.listing.set()
        assert self.go.wait(10)
        return super().open_list(path, timeout)


def test_a_wake_during_a_slow_list_isnt_delayed():
    boxes, box_map, core = fleet(100)
    clock = Clock()
    server = SlowServer(boxes)
    kube = ScalerKube(server)
    kube._lister = BoxLister(
        kube.open_list, clock, every_s=LIST_EVERY_S, stale_s=LIST_STALE_S, background=True
    )
    workers = Workers(core, kube, lambda: box_map, SCALER)
    assert (
        workers.run_round()["scaler"] == "ok"
    )  # the first round since starting waits for the first list
    assert server.by_name() == []
    # A minute on, the next list is slow: the round goes on with the last one, without waiting.
    clock.now += LIST_EVERY_S
    server.go.clear()
    server.listing.clear()
    started = time.monotonic()
    assert workers.run_round()["scaler"] == "ok"
    assert server.listing.wait(5)  # the list is running, and the round didn't wait for it
    server.box(ns(5))["spec"]["replicas"] = 0
    server.calls.clear()
    workers._fast_pass(core.listed, {machine(5)})  # a wake, while the list still runs
    assert time.monotonic() - started < 2
    assert server.by_name()[-1] == ("patch_scale", ns(5))
    server.go.set()
    kube._lister.wait(10)
    assert kube._lister.read() is not None and kube._lister.mode == "list"


class _LateFirstList(SlowServer):
    """A list that answers after `delay` seconds, as a big first list does."""

    def __init__(self, *args: Any, delay: float, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.delay = delay

    def open_list(self, path: str, timeout: float = 0.0) -> io.BytesIO:
        time.sleep(self.delay)
        return super().open_list(path, timeout)


def test_the_first_update_pass_after_a_restart_waits_for_its_list_and_isnt_skipped():
    """After a restart the operator's list runs in the background: its first update pass waits for it (up to
    `FIRST_WAIT_S`) rather than being skipped, and still reads no box by name. Later passes never wait."""
    boxes = {ns(i): sts(ns(i), 0, 0, OLD) for i in range(5)}
    server = _LateFirstList(boxes, delay=0.3)
    api = BoxImageKubeApi(server.call, server.open_list, every_s=60, stale_s=180, background=True)
    rollout = Rollout()
    rollout_pass(api, sorted(boxes), settings_for(1), rollout, 0.0)  # no ListUnavailable
    assert any(
        server.box(ns(i))["spec"]["template"]["spec"]["containers"][0]["image"] == NEW
        for i in range(5)
    )
    # Each box it moved (all five are asleep: no canary stage) read again before its write, and nothing else.
    gets = [n for k, n in server.by_name() if k == "get"]
    assert gets == [n for k, n in server.by_name() if k == "patch"]


def test_a_first_list_slower_than_the_bound_skips_only_that_pass_and_later_passes_never_wait():
    boxes = {ns(i): sts(ns(i), 1, 1, NEW) for i in range(5)}
    server = SlowServer(boxes)
    server.go.clear()
    api = BoxImageKubeApi(server.call, server.open_list, every_s=60, stale_s=180, background=True)
    api._lister._first_wait_s = 0.2
    started = time.monotonic()
    with pytest.raises(
        ListUnavailable
    ):  # still on its way past the bound: the pass waits for the next
        rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 0.0)
    assert time.monotonic() - started < 2
    server.go.set()
    api._lister.wait(10)
    rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 60.0)
    assert server.by_name() == []
    server.go.clear()  # the next list is slow: the pass goes on with the last one, without waiting
    started = time.monotonic()
    rollout_pass(api, sorted(boxes), settings_for(1), Rollout(), 200.0)
    assert time.monotonic() - started < 2
    server.go.set()
    api._lister.wait(10)


def test_a_list_failing_for_ten_minutes_alerts_once(caplog):
    caplog.set_level(logging.WARNING, logger=box_listing.__name__)
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    reader = lister(server, clock, every_s=60, stale_s=600)
    reader.read()
    server.list_fails = [http_error(500)] * 100

    def alerts() -> int:
        return sum("Box StatefulSets ALERT" in r.getMessage() for r in caplog.records)

    for _ in range(9):
        clock.now += 60
        reader.read()
    assert alerts() == 0
    for _ in range(10):
        clock.now += 120
        with contextlib.suppress(ListUnavailable):
            reader.read()
    assert alerts() == 1
    server.list_fails = []
    clock.now += BACKOFF_MAX_S
    assert reader.read() is not None and alerts() == 1


# ---- boxes changing state: read by name every fast pass, stopped only once the pod is gone ----


def _wants(core: Core, i: int, state: str) -> None:
    core.listed[i] = {
        **core.listed[i],
        "desired_state": state,
        "revision": core.listed[i]["revision"] + 1,
    }


def _reports(core: Core, i: int) -> list[str]:
    return [state for m, state in core.observed if m == machine(i)]


class _Ticks:
    """The workers' fast-pass clock: each tick just past the check interval, as the loop would call it."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        self.now += workers_main.CHECK_S + 0.1
        return self.now


def test_a_box_put_to_sleep_is_stopped_within_one_fast_pass_of_its_pod_going_and_never_before():
    """On main every round read each box by name, so Core heard a box had stopped within a round. With the round's
    LIST reused for a minute, a box going down could be reported a minute late, or `stopped` while its pod was still
    shutting down. A box stopping is read by name every fast pass, and is `stopped` only once its pod is gone."""
    boxes, box_map, core = fleet(50)
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()  # the list taken: box 3 running
    workers.fast_tick(tick())  # the first look only remembers Core's list
    _wants(core, 3, "stopped")
    workers.fast_tick(tick())
    box = server.box(ns(3))
    assert box["spec"]["replicas"] == 0 and _reports(core, 3)[-1] == "stopping"
    box["status"] = {"readyReplicas": 0, "replicas": 1}  # not ready, its pod still shutting down
    for _ in range(3):  # fast passes, and a full round on the (now stale) list in between
        clock.now += 2
        workers.fast_tick(tick())
        workers.run_round()
        assert "stopped" not in _reports(core, 3)
    assert workers.starting(tick.now) == {machine(3)}  # still looked at by every fast pass
    box["status"] = {"readyReplicas": 0, "replicas": 0}  # the pod is gone
    server.calls.clear()
    clock.now += 2
    workers.fast_tick(tick())
    assert _reports(core, 3)[-1] == "stopped"
    assert {n for _, n in server.by_name()} == {ns(3)}  # read by name, and no other box
    assert workers.starting(tick.now) == set()  # stopped: back to full rounds only


def test_a_full_round_on_a_list_from_before_the_scale_down_never_reports_stopped_early():
    boxes, box_map, core = fleet(5)
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    workers.run_round()  # the list: box 2 running
    _wants(core, 2, "stopped")
    clock.now += 10
    workers.run_round()  # scaled down from the cached list, read by name first
    server.box(ns(2))["status"] = {"readyReplicas": 0, "replicas": 1}
    clock.now += 10
    workers.run_round()  # the list still says running; read by name: not ready, pod still there
    assert _reports(core, 2) == ["running", "stopping"]
    server.box(ns(2))["status"] = {"readyReplicas": 0, "replicas": 0}
    clock.now += 10
    workers.run_round()  # a box stopping is read by name, not taken from the list
    assert _reports(core, 2) == ["running", "stopping", "stopped"]


def test_a_woken_box_is_running_within_one_fast_pass_of_coming_ready():
    boxes, box_map, core = fleet(50, asleep=frozenset({4}))
    for i, raw in enumerate(core.listed):
        if i == 4:
            raw["desired_state"] = "stopped"
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()
    workers.fast_tick(tick())
    _wants(core, 4, "running")
    workers.fast_tick(tick())
    box = server.box(ns(4))
    assert box["spec"]["replicas"] == 1 and _reports(core, 4)[-1] == "provisioning"
    clock.now += 2
    workers.run_round()  # the cached list says asleep: read by name, still not ready
    assert "running" not in _reports(core, 4)
    box["status"] = {"readyReplicas": 1, "replicas": 1}
    clock.now += 2
    workers.fast_tick(tick())
    assert _reports(core, 4)[-1] == "running"


# ---- a box woken after the list was taken, then put back to sleep within the minute ----


def _scale_writes(server: ApiServer, i: int) -> int:
    return sum(1 for kind, n in server.calls if kind == "patch_scale" and n == ns(i))


@pytest.mark.parametrize("woken_by", ["round", "fast pass"])
def test_a_box_woken_since_the_list_then_put_to_sleep_is_never_stopped_from_the_list(woken_by):
    """The lane: the list is taken while box 4 sleeps; it's woken (by a full round or a fast pass); within the minute
    Core asks it to sleep again. The list still says asleep, so deciding on it reported `stopped` at once, with the pod
    running, and wrote the scale-down a minute later. Any state that differs from the last one reported is confirmed
    by name; a box written since the list is read by name; and the scale-down is written in the next fast pass."""
    boxes, box_map, core = fleet(20, asleep=frozenset({4}))
    core.listed[4]["desired_state"] = "stopped"
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()  # the list: box 4 asleep
    workers.fast_tick(tick())
    _wants(core, 4, "running")
    if woken_by == "round":
        clock.now += 10
        workers.run_round()
    else:
        workers.fast_tick(tick())
    box = server.box(ns(4))
    assert box["spec"]["replicas"] == 1
    box["status"] = {"readyReplicas": 1, "replicas": 1}  # up and running
    clock.now += 2
    workers.fast_tick(tick())
    workers.run_round()
    assert _reports(core, 4)[-1] == "running"
    # Core asks it to sleep, inside the list's minute. A full round may come before the fast pass sees it.
    _wants(core, 4, "stopped")
    server.calls.clear()
    clock.now += 10
    workers.run_round()
    assert "stopped" not in _reports(core, 4)[-1:]
    workers.fast_tick(tick())
    assert box["spec"]["replicas"] == 0 and _scale_writes(server, 4) == 1
    assert _reports(core, 4)[-1] == "stopping"
    for _ in range(3):
        clock.now += 2
        workers.fast_tick(tick())
        workers.run_round()
        assert _reports(core, 4)[-1] == "stopping"  # its pod is still there
    box["status"] = {"readyReplicas": 0, "replicas": 0}
    workers.fast_tick(tick())
    assert _reports(core, 4)[-1] == "stopped"


def test_a_round_on_a_list_from_before_a_scale_down_written_in_a_fast_pass_reads_by_name():
    boxes, box_map, core = fleet(20)
    clock = Clock()
    server = ApiServer(boxes)
    workers = Workers(core, ScalerKube(server, clock), lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()
    workers.fast_tick(tick())
    _wants(core, 6, "stopped")
    workers.fast_tick(tick())  # scaled down by the fast pass
    server.box(ns(6))["status"] = {"readyReplicas": 0, "replicas": 1}
    server.calls.clear()
    clock.now += 10
    workers.run_round()  # the list still says running: box 6 is read by name, and only it
    assert {n for _, n in server.by_name()} == {ns(6)}
    assert _reports(core, 6)[-1] == "stopping"


def test_a_list_begun_before_a_wake_and_handed_over_after_it_never_reports_the_box_stopped():
    """As on the lane, with the list in the background: a LIST begins while box 4 sleeps, the box is woken while it
    runs, and the list is handed over after, still saying asleep. Core then asks the box to sleep: it's confirmed by
    name, scaled down in that round, and `stopped` only once its pod is gone."""
    boxes, box_map, core = fleet(20, asleep=frozenset({4}))
    core.listed[4]["desired_state"] = "stopped"
    clock = Clock()
    server = SlowServer(boxes)
    kube = ScalerKube(server)
    kube._lister = BoxLister(
        kube.open_list, clock, every_s=LIST_EVERY_S, stale_s=LIST_STALE_S, background=True
    )
    workers = Workers(core, kube, lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()
    workers.fast_tick(tick())
    clock.now += LIST_EVERY_S
    server.go.clear()
    server.listing.clear()
    workers.run_round()  # the next list begins, box 4 asleep
    assert server.listing.wait(5)
    snapshot_of_4 = copy.deepcopy(server.box(ns(4)))
    _wants(core, 4, "running")
    workers.fast_tick(tick())  # woken while the list runs
    box = server.box(ns(4))
    assert box["spec"]["replicas"] == 1
    box["status"] = {"readyReplicas": 1, "replicas": 1}
    # The list answers as of when it began: box 4 asleep.
    server.objects[(ns(4), "box")] = snapshot_of_4
    server.go.set()
    kube._lister.wait(10)
    server.objects[(ns(4), "box")] = box
    workers.fast_tick(tick())
    assert _reports(core, 4)[-1] == "running"
    _wants(core, 4, "stopped")
    clock.now += 10
    workers.run_round()  # on the list from before the wake
    assert _reports(core, 4)[-1] != "stopped"
    assert box["spec"]["replicas"] == 0  # scaled down now, not a minute later
    clock.now += 10
    workers.run_round()
    assert _reports(core, 4)[-1] == "stopping"
    box["status"] = {"readyReplicas": 0, "replicas": 0}
    workers.fast_tick(tick())
    assert _reports(core, 4)[-1] == "stopped"


def test_a_box_written_since_the_list_began_is_read_by_name_even_with_no_report_to_compare():
    """Core didn't take the box's last report (so there's nothing to compare the list with): a box this scaler wrote
    after the list began is still never decided on the list."""
    boxes, box_map, core = fleet(20, asleep=frozenset({4}))
    core.listed[4]["desired_state"] = "stopped"
    clock = Clock()
    server = SlowServer(boxes)
    kube = ScalerKube(server)
    kube._lister = BoxLister(
        kube.open_list, clock, every_s=LIST_EVERY_S, stale_s=LIST_STALE_S, background=True
    )
    workers = Workers(core, kube, lambda: box_map, SCALER)
    tick = _Ticks()
    workers.run_round()
    workers.fast_tick(tick())
    clock.now += LIST_EVERY_S
    server.go.clear()
    server.listing.clear()
    workers.run_round()
    assert server.listing.wait(5)
    asleep = copy.deepcopy(server.box(ns(4)))
    _wants(core, 4, "running")
    workers.fast_tick(tick())  # woken while the list runs
    box = server.box(ns(4))
    box["status"] = {"readyReplicas": 1, "replicas": 1}
    server.objects[(ns(4), "box")] = asleep
    server.go.set()
    kube._lister.wait(10)
    server.objects[(ns(4), "box")] = box
    _wants(core, 4, "stopped")
    workers._observed.clear()  # no report taken to compare with
    clock.now += 10
    workers.run_round()
    assert _reports(core, 4)[-1] == "stopping" and box["spec"]["replicas"] == 0


# ---- in the background, the next list begins just before the pass that wants it ----


class Planned:
    """The lister's timer, run by hand: each planned LIST and how far ahead."""

    def __init__(self) -> None:
        self.jobs: list[tuple[float, Any]] = []

    def __call__(self, delay: float, job: Any) -> None:
        self.jobs.append((delay, job))


def test_an_update_pass_a_minute_apart_gets_a_list_seconds_old_not_one_from_the_pass_before():
    """The operator's update pass reads every minute with the list in the background. Without planning, each pass got
    the list begun at the pass before it (a minute old), so a box that changed was seen a pass late. The next LIST now
    begins just before the next pass (by the last LIST's duration and a margin), and the pass never waits for it."""
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    planned = Planned()
    reader = BoxLister(
        server.open_list, clock, every_s=60, stale_s=180, background=True, schedule=planned
    )
    assert reader.read() is not None  # the first pass waits for the first list
    first = reader.listed_at
    ((delay, job),) = planned.jobs
    lead = box_listing.PREFETCH_MIN_LEAD_S
    assert delay == pytest.approx(60 - lead)
    planned.jobs.clear()
    server.box(ns(0))["spec"]["replicas"] = 1  # changes after the first list
    clock.now += delay
    job()  # the planned list begins, ahead of the pass
    reader.wait(5)
    clock.now += lead
    server.calls.clear()
    listed = reader.read()  # the next pass, a minute on
    assert listed is not None and listed[ns(0)]["spec"]["replicas"] == 1
    assert reader.listed_at == pytest.approx(first + 60 - lead)  # seconds old, not a minute
    assert server.count("list") == 0  # nothing more listed for this pass, and nothing waited on
    assert len(planned.jobs) == 1  # the one after it planned


def test_the_planned_list_waits_while_the_list_backs_off_or_is_refused():
    clock = Clock()
    server = ApiServer({ns(0): sts(ns(0), 0, 0)})
    planned = Planned()
    reader = BoxLister(
        server.open_list, clock, every_s=60, stale_s=600, background=True, schedule=planned
    )
    reader.read()
    server.list_fails = [http_error(500)]
    clock.now += 60
    reader.read()  # due: a list begins in the background, and fails
    reader.wait(5)
    server.calls.clear()
    for _, job in planned.jobs:
        job()  # within the back-off: no list
    reader.wait(5)
    assert server.count("list") == 0
