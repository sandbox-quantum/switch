"""One LIST of every box's StatefulSet per pass (`box_listing`), for the scaler's full round and the update pass, with
the box-by-box reads kept for a cluster that doesn't grant the `list` yet."""

from __future__ import annotations

import logging
import math
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from switch_hosted_controller import box_listing
from switch_hosted_controller.box_image_rollout import Rollout, RolloutSettings, rollout_pass
from switch_hosted_controller.box_image_update import BoxImageKubeApi
from switch_hosted_controller.box_listing import BoxLister
from switch_hosted_controller.box_scaler import KubeApi, full_round, reconcile_once

IMAGE_A = "registry.example/box@sha256:" + "a" * 64
IMAGE_B = "registry.example/box@sha256:" + "b" * 64


def ns(n: int) -> str:
    return f"agents-box-k1-{n:016x}"


def mid(n: int) -> str:
    return f"m-{n}"


def sts(
    namespace: str, replicas: int = 0, ready: int = 0, image: str = IMAGE_A, version: int = 1
) -> dict:
    return {
        "metadata": {
            "name": "box",
            "namespace": namespace,
            "labels": {"app": "switch-box"},
            "resourceVersion": str(version),
        },
        "spec": {"replicas": replicas, "template": {"spec": {"containers": [{"image": image}]}}},
        "status": {"readyReplicas": ready},
    }


class Cluster:
    """The API server, as the clients call it: box StatefulSets by name and their scale, a paged LIST across every
    namespace, and the scale and image writes. `grant_list` off answers the LIST 403, as today's cluster does."""

    def __init__(self, count: int, grant_list: bool = True) -> None:
        self.objects = {ns(n): sts(ns(n)) for n in range(count)}
        self.grant_list = grant_list
        self.calls: list[tuple[str, str]] = []
        self.expire_once = False

    def by_name(self) -> int:
        return sum(1 for m, p in self.calls if m == "GET" and "/namespaces/" in p)

    def lists(self) -> int:
        return sum(
            1 for m, p in self.calls if m == "GET" and p.startswith("/apis/apps/v1/statefulsets?")
        )

    def __call__(
        self, method: str, path: str, body: dict | None = None, timeout: float | None = None
    ):
        self.calls.append((method, path))
        if path.startswith("/apis/apps/v1/statefulsets?"):
            if not self.grant_list:
                raise HTTPError(path, 403, "forbidden", {}, None)  # type: ignore[arg-type]
            query = parse_qs(urlsplit(path).query)
            assert query["labelSelector"] == ["app=switch-box"]
            start = int((query.get("continue") or ["0"])[0])
            if start and self.expire_once:
                self.expire_once = False
                raise HTTPError(path, 410, "expired", {}, None)  # type: ignore[arg-type]
            limit = int(query["limit"][0])
            items = [self.objects[k] for k in sorted(self.objects)]
            # Something that isn't a box's: never answered for one.
            items.append(
                {"metadata": {"name": "other", "namespace": ns(0), "labels": {"app": "switch-box"}}}
            )
            items.append(
                {
                    "metadata": {
                        "name": "box",
                        "namespace": "kube-system",
                        "labels": {"app": "switch-box"},
                    }
                }
            )
            page = items[start : start + limit]
            more = start + limit < len(items)
            return {"items": page, "metadata": {"continue": str(start + limit) if more else ""}}
        parts = path.split("/")
        namespace = parts[5]
        found = self.objects.get(namespace)
        if found is None:
            raise HTTPError(path, 404, "not found", {}, None)  # type: ignore[arg-type]
        if method == "GET" and path.endswith("/scale"):
            return {"spec": {"replicas": found["spec"]["replicas"]}}
        if method == "GET":
            return found
        if method == "PATCH" and path.endswith("/scale"):
            found["spec"]["replicas"] = body["spec"]["replicas"]
            return {}
        if method == "PATCH":
            assert body["metadata"]["resourceVersion"] == found["metadata"]["resourceVersion"]
            for container in found["spec"]["template"]["spec"]["containers"]:
                container["image"] = body["spec"]["template"]["spec"]["containers"][0]["image"]
            found["metadata"]["resourceVersion"] = str(
                int(found["metadata"]["resourceVersion"]) + 1
            )
            return found
        raise AssertionError((method, path))


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


# --- The lister ---------------------------------------------------------------------------------------------------


def test_twenty_thousand_boxes_in_one_paged_list():
    cluster = Cluster(20_000)
    listed = BoxLister(cluster).list()
    assert listed is not None and len(listed) == 20_000
    assert set(listed) == {
        ns(n) for n in range(20_000)
    }  # not the other name, not the other namespace
    assert cluster.lists() == math.ceil((20_000 + 2) / box_listing.PAGE)
    assert cluster.by_name() == 0


def test_a_refused_list_falls_back_and_is_asked_again_later(caplog):
    caplog.set_level(logging.INFO, logger="switch_hosted_controller.box_listing")
    cluster, clock = Cluster(3, grant_list=False), Clock()
    lister = BoxLister(cluster, clock)
    assert lister.list() is None
    assert lister.list() is None
    assert cluster.lists() == 1  # not asked again within the wait
    clock.t += box_listing.RETRY_REFUSED_S + 1
    cluster.grant_list = True
    assert lister.list() is not None
    assert cluster.lists() == 2
    assert sum("can't be listed" in r.getMessage() for r in caplog.records) == 1


def test_an_expired_page_token_starts_the_list_again_once():
    cluster = Cluster(600)
    cluster.expire_once = True
    listed = BoxLister(cluster).list()
    assert listed is not None and len(listed) == 600


@pytest.mark.parametrize("code", [500, 429])
def test_any_other_failure_falls_back_for_that_pass_only(code):
    calls = {"n": 0}

    def failing(method, path, body=None):
        calls["n"] += 1
        raise HTTPError(path, code, "no", {}, None)  # type: ignore[arg-type]

    lister = BoxLister(failing)
    assert lister.list() is None
    assert lister.list() is None
    assert calls["n"] == 2  # asked again at the next pass


def test_a_reply_out_of_shape_falls_back():
    assert BoxLister(lambda method, path, **_: {"kind": "Status"}).list() is None


# --- The scaler's full round ----------------------------------------------------------------------------------------


class Core:
    def __init__(self, wanted: dict[str, str]) -> None:
        self.wanted = wanted
        self.observed: list[tuple[str, str]] = []

    def machines(self):
        return [
            {"machine_id": m, "desired_state": d, "revision": 1, "box_expected": True}
            for m, d in self.wanted.items()
        ]

    def observe(self, machine_id, state, revision, error=None, **_):
        self.observed.append((machine_id, state))


def scaler(cluster: Cluster) -> KubeApi:
    kube = KubeApi.__new__(KubeApi)
    kube._call = cluster  # type: ignore[method-assign]
    kube._template_images = {}
    return kube


def test_a_full_round_over_ten_thousand_boxes_reads_them_in_one_list():
    count = 10_000
    cluster = Cluster(count)
    # Every box asleep and wanted asleep, except two: one to start, one to stop.
    cluster.objects[ns(7)] = sts(ns(7), replicas=1, ready=1)
    wanted = {mid(n): "stopped" for n in range(count)}
    wanted[mid(3)] = "running"
    core = Core(wanted)
    kube = scaler(cluster)
    with full_round(kube):
        steps = reconcile_once(core, kube, {mid(n): ns(n) for n in range(count)})
    assert cluster.lists() == math.ceil((count + 2) / box_listing.PAGE)
    # Read by name only before the two writes: the scale and the box, for each.
    assert cluster.by_name() == 4
    assert {s.machine_id: s.action for s in steps if s.action} == {
        mid(3): "scale_up",
        mid(7): "scale_down",
    }
    assert cluster.objects[ns(3)]["spec"]["replicas"] == 1
    assert cluster.objects[ns(7)]["spec"]["replicas"] == 0
    assert kube.from_listing(ns(3)) is False  # the round is over: the fast passes read by name


def test_a_box_changed_since_the_list_is_decided_on_its_fresh_read():
    cluster = Cluster(2)
    core = Core({mid(0): "running", mid(1): "stopped"})
    kube = scaler(cluster)
    with full_round(kube):
        # Started by someone else after the LIST: the fresh read sees it, and nothing is written.
        cluster.objects[ns(0)]["spec"]["replicas"] = 1
        steps = reconcile_once(core, kube, {mid(0): ns(0), mid(1): ns(1)})
    assert not [s for s in steps if s.action]
    assert not [c for c in cluster.calls if c[0] == "PATCH"]


def test_without_the_list_grant_the_round_reads_box_by_box_as_before():
    count = 50
    cluster = Cluster(count, grant_list=False)
    core = Core({mid(n): "stopped" for n in range(count)})
    kube = scaler(cluster)
    with full_round(kube):
        reconcile_once(core, kube, {mid(n): ns(n) for n in range(count)})
    assert cluster.by_name() == 2 * count  # the scale and the box, per box: today's reads
    assert len(core.observed) == count


def test_a_box_made_after_the_list_is_read_by_name():
    cluster = Cluster(1)
    kube = scaler(cluster)
    with full_round(kube):
        cluster.objects[ns(5)] = sts(ns(5), replicas=1, ready=1)
        reconcile_once(Core({mid(5): "running"}), kube, {mid(5): ns(5)})
    assert cluster.by_name() == 2


def test_a_missing_box_is_still_reported_missing():
    cluster = Cluster(1)
    core = Core({mid(9): "running"})
    kube = scaler(cluster)
    with full_round(kube):
        reconcile_once(core, kube, {mid(9): ns(9)})
    assert core.observed == [(mid(9), "error")]


def test_the_round_drops_its_list_whatever_happens():
    kube = scaler(Cluster(1))
    with pytest.raises(RuntimeError), full_round(kube):
        assert kube.from_listing(ns(0))
        raise RuntimeError
    assert not kube.from_listing(ns(0))


# --- The update pass ----------------------------------------------------------------------------------------------


def test_the_update_pass_over_ten_thousand_boxes_reads_them_in_one_list():
    count = 10_000
    cluster = Cluster(count)
    kube = BoxImageKubeApi(cluster)
    settings = RolloutSettings(
        image=IMAGE_B, allowed=frozenset({IMAGE_A, IMAGE_B}), canary=frozenset({ns(1)})
    )
    state = rollout_pass(kube, [ns(n) for n in range(count)], settings, Rollout(), 0.0)
    assert cluster.lists() == math.ceil((count + 2) / box_listing.PAGE)
    # The canary box is moved: read again by name first, then patched at that version.
    assert cluster.by_name() == 1
    assert set(state.moved) == {ns(1)}
    assert cluster.objects[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE_B


def test_without_the_list_grant_the_update_pass_reads_box_by_box_as_before():
    count = 30
    cluster = Cluster(count, grant_list=False)
    settings = RolloutSettings(
        image=IMAGE_B, allowed=frozenset({IMAGE_A, IMAGE_B}), canary=frozenset({ns(1)})
    )
    state = rollout_pass(
        BoxImageKubeApi(cluster), [ns(n) for n in range(count)], settings, Rollout(), 0.0
    )
    assert cluster.by_name() == count + 1
    assert set(state.moved) == {ns(1)}


def test_a_box_woken_after_the_list_is_never_patched():
    cluster = Cluster(3)
    kube = BoxImageKubeApi(cluster)
    listed = kube.statefulsets

    def list_then_wake():
        found = listed()
        cluster.objects[ns(1)]["spec"]["replicas"] = 1  # woken between the LIST and the write
        return found

    kube.statefulsets = list_then_wake  # type: ignore[method-assign]
    settings = RolloutSettings(
        image=IMAGE_B, allowed=frozenset({IMAGE_A, IMAGE_B}), canary=frozenset({ns(1)})
    )
    state = rollout_pass(kube, [ns(n) for n in range(3)], settings, Rollout(), 0.0)
    assert not state.moved
    assert not [c for c in cluster.calls if c[0] == "PATCH"]
