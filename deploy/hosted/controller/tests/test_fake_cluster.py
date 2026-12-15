"""The fake cluster answers as the deployment's cluster would: the contract's samples, replayed against it, are
admitted or refused as the contract says, and the services' real clients run on it."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from fake_cluster import (
    ADMIN,
    CONTRACT,
    MODELED_POLICIES,
    OPERATOR,
    REAPER,
    REMOVER,
    SCALER,
    FakeCluster,
    image_kube,
    operator_kube,
    reaper_kube,
    remover_kube,
    scaler_kube,
)
from test_box_operator import POOL_ID, POOL_NS, USER, PoolCore, bind_action, cfg, pool_action

from switch_hosted_controller.box_image_update import BoxChanged
from switch_hosted_controller.box_operator import BoxMapConflict, BoxOperator
from switch_hosted_controller.reaper import reap_once
from switch_hosted_controller.remover import remove_once

ACCOUNTS = (OPERATOR, REAPER, REMOVER)
OTHER_POOL_ID, OTHER_POOL_NS = (
    "55555555-5555-4555-8555-555555555555",
    "agents-box-k1-00000000000000c5",
)


def _samples(kind: str) -> list[Path]:
    return [
        path
        for path in sorted((CONTRACT / "admission" / kind).glob("*.json"))
        if json.loads(path.read_text())["as"] in ACCOUNTS
    ]


def _modelled(sample: dict) -> bool:
    return sample.get("refused_by") == "rbac" or bool(set(sample["policies"]) & MODELED_POLICIES)


def _replay(sample: dict, enforce: bool = True) -> FakeCluster:
    cluster = FakeCluster(enforce_policies=enforce)
    for made in sample["setup"]:
        cluster.admin_put(made["path"], made["object"])
    request = sample["request"]
    version = ((request.get("body") or {}).get("metadata") or {}).get("resourceVersion")
    if version is not None:  # the version the client read, as a replay reads it first
        cluster.objects[request["path"]]["metadata"]["resourceVersion"] = version
    cluster.handle(sample["as"], request["method"], request["path"], request.get("body"))
    return cluster


@pytest.mark.parametrize("path", _samples("good"), ids=lambda p: p.stem)
def test_every_good_sample_is_admitted(path: Path) -> None:
    cluster = _replay(json.loads(path.read_text()))
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


@pytest.mark.parametrize(
    "path",
    [p for p in _samples("bad") if _modelled(json.loads(p.read_text()))],
    ids=lambda p: p.stem,
)
def test_every_bad_sample_of_a_modelled_rule_is_refused_with_its_message(path: Path) -> None:
    sample = json.loads(path.read_text())
    with pytest.raises(HTTPError) as refused:
        _replay(sample)
    assert refused.value.code == 403
    if sample["refused_by"] == "admission":
        assert sample["message"] in refused.value.reason


def test_every_modelled_policy_has_a_bad_sample() -> None:
    covered = {
        policy for path in _samples("bad") for policy in json.loads(path.read_text())["policies"]
    }
    assert MODELED_POLICIES <= covered


def test_without_enforcement_a_refusal_is_kept_and_the_request_goes_through() -> None:
    (path,) = [p for p in _samples("bad") if p.stem == "reaper-an-owned-box"]
    sample = json.loads(path.read_text())
    cluster = _replay(sample, enforce=False)
    (refusal,) = cluster.policy_refusals
    assert refusal.messages == ("never a box that has an owner",)
    assert cluster.terminating(sample["name"])


def test_a_call_outside_the_accounts_contract_is_refused() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    with pytest.raises(HTTPError) as refused:
        cluster.handle(REMOVER, "GET", "/api/v1/namespaces/switch-hosted/secrets/box-owners")
    assert refused.value.code == 403 and len(cluster.contract_refusals) == 1


def test_a_put_at_an_old_version_conflicts() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    kube = operator_kube(cluster)
    _, version = kube.read_list("pool-map")
    kube.write_list("pool-map", {POOL_ID: POOL_NS}, version)
    with pytest.raises(BoxMapConflict):
        kube.write_list("pool-map", {POOL_ID: POOL_NS}, version)


def test_a_stale_put_is_a_conflict_before_admission_judges_it() -> None:
    """Another writer added an entry since this one read the list: its PUT, which would drop that entry, is a 409
    for it to read again, as the API server's store answers before validating admission, never a refusal."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    kube = operator_kube(cluster)
    _, version = kube.read_list("pool-map")
    kube.write_list("pool-map", {POOL_ID: POOL_NS}, version)
    with pytest.raises(BoxMapConflict):
        kube.write_list("pool-map", {OTHER_POOL_ID: OTHER_POOL_NS}, version)
    assert cluster.policy_refusals == []


def test_a_deleted_namespace_terminates_refuses_new_objects_then_goes_and_its_volumes_after() -> (
    None
):
    cluster = FakeCluster.deployed(enforce_policies=True)
    BoxOperator(PoolCore(), operator_kube(cluster), cfg()).pool(pool_action())
    assert POOL_NS in cluster.box_namespaces() and cluster.volumes
    cluster.handle(ADMIN, "DELETE", f"/api/v1/namespaces/{POOL_NS}")
    assert cluster.terminating(POOL_NS)
    with pytest.raises(HTTPError) as refused:
        cluster.handle(
            OPERATOR,
            "POST",
            f"/api/v1/namespaces/{POOL_NS}/configmaps",
            {"kind": "ConfigMap", "metadata": {"name": "switch-ca", "namespace": POOL_NS}},
        )
    assert refused.value.code == 403
    assert cluster.finish_terminating() == [POOL_NS]
    assert not any(f"/namespaces/{POOL_NS}" in path for path in cluster.objects)
    assert reaper_kube(cluster).volumes_left(POOL_NS) > 0
    cluster.release_volumes()
    assert reaper_kube(cluster).volumes_left(POOL_NS) == 0


def test_an_interjection_runs_once_before_the_first_call_it_matches() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    seen: list[str] = []
    cluster.interject(lambda call: call.verb == "delete", lambda: seen.append("ran"))
    cluster.handle(ADMIN, "GET", "/api/v1/namespaces/switch-hosted")
    assert seen == []
    for _ in range(2):
        with pytest.raises(HTTPError):
            cluster.handle(ADMIN, "DELETE", f"/api/v1/namespaces/{POOL_NS}")
    assert seen == ["ran"]


def test_an_interjection_s_own_calls_may_run_the_next_one() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    seen: list[str] = []

    def first() -> None:
        seen.append("first")
        cluster.handle(ADMIN, "GET", "/api/v1/namespaces/switch-hosted")

    cluster.interject(lambda call: call.verb == "get", first)
    cluster.interject(lambda call: call.verb == "get", lambda: seen.append("second"))
    cluster.handle(ADMIN, "GET", "/api/v1/namespaces/switch-hosted")
    cluster.handle(ADMIN, "GET", "/api/v1/namespaces/switch-hosted")
    assert seen == ["first", "second"]


def test_the_services_run_on_it_pool_bind_then_neither_cleaner_touches_the_owned_box() -> None:
    cluster = FakeCluster.deployed(enforce_policies=False)
    BoxOperator(PoolCore(), operator_kube(cluster), cfg()).pool(pool_action())
    BoxOperator(PoolCore(), operator_kube(cluster), cfg()).bind(bind_action())
    assert cluster.list_entries("box-owners") == {POOL_NS: USER}
    assert cluster.list_entries("box-map") == {POOL_ID: POOL_NS}

    class Retiring:
        def retiring(self):  # type: ignore[no-untyped-def]
            return [{"pool_box_id": POOL_ID, "namespace": POOL_NS}]

        def gone(self, pool_box_id):  # type: ignore[no-untyped-def]
            return True

    class Removable:
        def removable(self, machine_id, namespace):  # type: ignore[no-untyped-def]
            return True

        def listed(self, entries):  # type: ignore[no-untyped-def]
            pass

    assert reap_once(Retiring(), reaper_kube(cluster))["refused"] == 1
    assert remove_once(Removable(), remover_kube(cluster)) == {
        "deleted": 0,
        "gone": 0,
        "waiting": 0,
        "refused": 0,
        "failed": 0,
    }
    assert not cluster.terminating(POOL_NS)
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


BOX_NS = "agents-box-k1-0000000000000021"
OLD_IMAGE = "registry.example/hosted-agents-box@sha256:" + "1" * 64
NEW_IMAGE = "registry.example/hosted-agents-box@sha256:" + "2" * 64


def _box(replicas: int) -> FakeCluster:
    cluster = FakeCluster.deployed(enforce_policies=True)
    cluster.admin_put(
        f"/api/v1/namespaces/{BOX_NS}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": BOX_NS}},
    )
    cluster.admin_put(
        f"/apis/apps/v1/namespaces/{BOX_NS}/statefulsets/box",
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {"name": "box", "namespace": BOX_NS},
            "spec": {
                "replicas": replicas,
                "template": {"spec": {"containers": [{"name": "box", "image": OLD_IMAGE}]}},
            },
            "status": {},
        },
    )
    cluster.kubelet(BOX_NS)
    return cluster


@pytest.mark.parametrize(
    "name",
    [
        "scaler-a-box-started-patch-statefulset-scale-box",
        "scaler-a-box-stopped-patch-statefulset-scale-box",
    ],
)
def test_the_scaler_s_scale_samples_are_admitted(name: str) -> None:
    cluster = _replay(json.loads((CONTRACT / "admission" / "good" / f"{name}.json").read_text()))
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


def test_a_scale_is_a_write_to_the_statefulset_and_its_pod_follows_at_the_kubelet() -> None:
    cluster = _box(replicas=0)
    kube = scaler_kube(cluster)
    assert kube.scale(BOX_NS) == (0, 0)
    before = cluster.statefulset(BOX_NS)["metadata"]["resourceVersion"]
    kube.set_replicas(BOX_NS, 1)
    assert cluster.statefulset(BOX_NS)["metadata"]["resourceVersion"] != before
    assert kube.scale(BOX_NS) == (1, 0)
    assert cluster.kubelet(BOX_NS) and not cluster.kubelet(BOX_NS)
    assert kube.scale(BOX_NS) == (1, 1)
    assert kube.last_template_image(BOX_NS) == "sha256:" + "1" * 64


def test_the_scaler_may_scale_a_box_but_not_write_its_statefulset() -> None:
    cluster = _box(replicas=0)
    with pytest.raises(HTTPError) as refused:
        cluster.handle(
            SCALER,
            "PATCH",
            f"/apis/apps/v1/namespaces/{BOX_NS}/statefulsets/box",
            {"spec": {"replicas": 1}},
        )
    assert refused.value.code == 403
    assert [call.subresource for call in cluster.contract_refusals] == [""]


def test_an_image_patch_read_before_a_wake_conflicts_and_changes_nothing() -> None:
    cluster = _box(replicas=0)
    images = image_kube(cluster)
    read = images.statefulset(BOX_NS)
    scaler_kube(cluster).set_replicas(BOX_NS, 1)
    with pytest.raises(BoxChanged):
        images.update_image(BOX_NS, NEW_IMAGE, read)
    assert cluster.template_changes == []
    cluster.kubelet(BOX_NS)
    scaler_kube(cluster).set_replicas(BOX_NS, 0)  # its pod still up until the kubelet runs
    images.update_image(BOX_NS, NEW_IMAGE, images.statefulset(BOX_NS))
    [change] = cluster.template_changes
    assert (change.namespace, change.before, change.after) == (BOX_NS, (OLD_IMAGE,), (NEW_IMAGE,))
    assert (change.replicas_before, change.ready_before, change.replicas_after) == (0, 1, 0)
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []
