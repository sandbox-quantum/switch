"""The add-only lists as numbered shards (`list_shards.py`): a base that isn't sealed is read and written exactly as
before, every reader reads every shard, a conflict between shards fails closed, and a shard that can't be read
stops anything that deletes."""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest
from fake_cluster import (
    HOME,
    LIST_LABELS,
    REAPER,
    SCALER,
    FakeCluster,
    operator_kube,
    reaper_kube,
    remover_kube,
)
from test_box_operator import PoolCore, cfg, pool_action, result

from switch_hosted_controller import list_shards
from switch_hosted_controller.box_operator import BoxOperator
from switch_hosted_controller.box_scaler import load_box_map
from switch_hosted_controller.egress_lists import EgressKubeApi
from switch_hosted_controller.list_shards import (
    BASE_SEAL_BYTES,
    SHARD_SEAL_BYTES,
    ListConflict,
    ListFull,
    entries_bytes,
    plan_write,
    seal_bytes,
)
from switch_hosted_controller.reaper import reap_once
from switch_hosted_controller.remover import remove_once
from switch_hosted_controller.workers_main import InClusterKubeApi

EGRESS = "system:serviceaccount:egress-lists:egress-lists"


def _id(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def _box(n: int) -> str:
    return f"agents-box-k1-{n:016x}"


def _secret(name: str, entries: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": HOME, "labels": dict(LIST_LABELS)},
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in entries.items()},
    }


def _path(name: str) -> str:
    return f"/api/v1/namespaces/{HOME}/secrets/{name}"


def _packed(base: str, entries: list[tuple[str, str]]) -> list[dict[str, str]]:
    """The shards the writers leave, entry by entry: each added to the newest shard while it's under its seal, the
    next shard begun once it's at or over. (`test_the_writer_packs_shards_as_this_test_does` holds the operator's
    own writes to this.)"""
    shards: list[dict[str, str]] = [{}]
    size = 0
    for key, value in entries:
        if size >= seal_bytes(len(shards) - 1):
            shards.append({})
            size = 0
        shards[-1][key] = value
        size += entries_bytes({key: value})
    return shards


def _lay_in(cluster: FakeCluster, base: str, shards: list[dict[str, str]]) -> None:
    for index, entries in enumerate(shards):
        name = list_shards.shard_name(base, index)
        cluster.admin_put(_path(name), _secret(name, entries))


def _egress(cluster: FakeCluster) -> EgressKubeApi:
    return EgressKubeApi(
        lambda method, path, body=None, **_: cluster.handle(EGRESS, method, path, body)
    )


def _scaler(cluster: FakeCluster) -> InClusterKubeApi:
    api = object.__new__(InClusterKubeApi)
    api._call = lambda method, path, body=None, timeout=0.0: cluster.handle(  # type: ignore[method-assign]
        SCALER, method, path, body
    )
    return api


class _Retiring:
    def __init__(self, boxes: list[tuple[str, str]]) -> None:
        self.boxes, self.gone_calls = boxes, []

    def retiring(self) -> list[dict[str, str]]:
        return [{"pool_box_id": i, "namespace": ns} for i, ns in self.boxes]

    def gone(self, pool_box_id: str) -> bool:
        return True


class _Removable:
    def removable(self, machine_id: str, namespace: str) -> bool:
        return True

    def listed(self, entries: list[dict[str, str]]) -> None:
        return None


def _gets(cluster: FakeCluster, account: str) -> list[str]:
    return [c.name for c in cluster.calls if c.account == account and c.verb == "get"]


@pytest.fixture
def small_seals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seals small enough that a base of a few entries is sealed, so these stay quick."""
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 300)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 300)


# ---- the seals ----


def test_the_seals_leave_room_under_the_secret_limit() -> None:
    limit = 1024 * 1024
    assert SHARD_SEAL_BYTES < BASE_SEAL_BYTES < list_shards.HARD_MAX_BYTES < limit
    assert list_shards.HARD_MAX_BYTES >= BASE_SEAL_BYTES + list_shards.MAX_ENTRY_BYTES
    pool_entry = entries_bytes({_id(1): _box(1)})
    assert pool_entry == 66
    assert 7_900 <= SHARD_SEAL_BYTES // pool_entry <= 8_000  # about 8,000 pool-map entries a shard
    assert list_shards.shard_names("pool-map")[-1] == "pool-map-15"


@pytest.mark.parametrize("value", ["", "a", "ab", "abc", "agents-box-k1-0000000000000001", "é"])
def test_a_secrets_size_is_counted_the_same_from_its_base64(value: str) -> None:
    entries = {"key": value}
    data = _secret("pool-map", entries)["data"]
    assert list_shards._data_bytes(data) == entries_bytes(entries)


# ---- today's cluster: one base, not sealed ----


def test_a_base_not_sealed_is_read_and_written_exactly_as_before() -> None:
    """The operator's calls and the body it writes, for a list whose base isn't sealed, are the ones it made before
    shards: one GET of the base, then one PUT of the base at the version read, keeping its labels and annotations.
    Nothing else is asked for."""
    calls: list[tuple[str, str, Any]] = []
    stored = {
        "metadata": {
            "name": "pool-map",
            "resourceVersion": "7",
            "labels": {"app.kubernetes.io/managed-by": "switch-hosted"},
            "annotations": {"example.com/note": "kept"},
        },
        "data": {_id(1): base64.b64encode(_box(1).encode()).decode()},
    }
    answers: list[Any] = [stored, {}]
    api = operator_kube(FakeCluster(enforce_policies=True))
    api._call = lambda method, path, body=None: calls.append((method, path, body)) or answers.pop(0)  # type: ignore[method-assign]

    entries, read = api.read_list("pool-map")
    api.write_list("pool-map", {**entries, _id(2): _box(2)}, read)

    assert calls == [
        ("GET", _path("pool-map"), None),
        (
            "PUT",
            _path("pool-map"),
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": "pool-map",
                    "namespace": HOME,
                    "resourceVersion": "7",
                    "labels": {"app.kubernetes.io/managed-by": "switch-hosted"},
                    "annotations": {"example.com/note": "kept"},
                },
                "type": "Opaque",
                "data": {
                    _id(1): base64.b64encode(_box(1).encode()).decode(),
                    _id(2): base64.b64encode(_box(2).encode()).decode(),
                },
            },
        ),
    ]


def test_with_one_base_each_every_reader_makes_only_the_calls_it_made_before() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    _lay_in(cluster, "pool-map", [{_id(1): _box(1)}])
    _lay_in(cluster, "box-map", [{_id(2): _box(2)}])
    _lay_in(cluster, "box-owners", [{_box(2): "k1-2222222222222222"}])
    _lay_in(cluster, "box-removals", [{_box(3): _id(3)}])

    reap_once(_Retiring([(_id(1), _box(1))]), reaper_kube(cluster))
    remove_once(_Removable(), remover_kube(cluster))
    egress = _egress(cluster)
    egress.box_map(), egress.box_owners(), egress.box_removals()
    scaler = _scaler(cluster)
    scaler.box_map(), scaler.box_removals()

    secrets = [c.name for c in cluster.calls if c.resource == "secrets"]
    assert set(secrets) == {"pool-map", "box-map", "box-owners", "box-removals"}
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


def test_a_pool_box_made_on_an_unsealed_base_writes_only_the_base() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    op = BoxOperator(PoolCore(), operator_kube(cluster), cfg(), sleep=lambda _s: None)
    op.pool(pool_action())
    writes = [
        (c.verb, c.name) for c in cluster.calls if c.resource == "secrets" and c.namespace == HOME
    ]
    assert ("update", "pool-map") in writes
    assert all(name in list_shards.LISTS for _, name in writes)
    assert not any(verb == "create" for verb, _ in writes)


def test_a_missing_later_shard_is_normal_and_a_missing_base_is_each_readers_own(
    small_seals: None,
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    full = _packed("box-removals", [(_box(n), _id(n)) for n in range(1, 20)])[:1]
    _lay_in(cluster, "box-removals", full)
    assert remover_kube(cluster).removals().shards[0].sealed
    assert len(remover_kube(cluster).removals().entries) == len(
        full[0]
    )  # box-removals-1 isn't there: fine
    del cluster.objects[_path("box-removals")]
    assert remover_kube(cluster).removals().entries == {}  # the list not made yet: empty, as before
    del cluster.objects[_path("pool-map")]
    with pytest.raises(HTTPError):
        reaper_kube(cluster).read_list("pool-map")


# ---- 40,000 pool boxes ----


def test_forty_thousand_pool_boxes_across_shards_are_read_by_every_reader_and_reaped() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    pool = [(_id(n), _box(n)) for n in range(1, 40_001)]
    shards = _packed("pool-map", pool)
    assert len(shards) == 5 and sum(map(len, shards)) == 40_000
    _lay_in(cluster, "pool-map", shards)

    read = reaper_kube(cluster).read_list("pool-map")
    assert len(read.entries) == 40_000 and read.conflicts == {}
    assert [s.name for s in read.shards] == ["pool-map", *(f"pool-map-{i}" for i in range(1, 5))]

    first, last = pool[0], pool[-1]
    for _, ns in (first, last):
        cluster.admin_put(
            f"/api/v1/namespaces/{ns}",
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}},
        )
    counts = reap_once(_Retiring([first, last]), reaper_kube(cluster))
    assert counts["deleted"] == 2 and cluster.terminating(first[1]) and cluster.terminating(last[1])
    # Every shard read on each pass; the newest isn't sealed, so nothing past it is asked for.
    reads = _gets(cluster, REAPER)
    assert all(reads.count(s.name) == 2 for s in read.shards) and "pool-map-5" not in reads

    # The operator adds the next pool box to the newest shard, not a new one, under the cluster's own rules.
    kube = operator_kube(cluster)
    entries, read = kube.read_list("pool-map")
    kube.write_list("pool-map", {**entries, _id(40_001): _box(40_001)}, read)
    assert cluster.list_entries("pool-map-4")[_id(40_001)] == _box(40_001)
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


def test_the_writer_packs_shards_as_this_test_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's own writes, one entry at a time, under small seals: each shard is made by the operator when the
    newest is sealed, and the layout is `_packed`'s."""
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 200)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 140)
    cluster = FakeCluster.deployed(enforce_policies=True)
    kube = operator_kube(cluster)
    pool = [(_id(n), _box(n)) for n in range(1, 21)]
    for key, value in pool:
        entries, read = kube.read_list("pool-map")
        kube.write_list("pool-map", {**entries, key: value}, read)
    shards = _packed("pool-map", pool)
    assert len(shards) > 3
    for index, expected in enumerate(shards):
        assert cluster.list_entries(list_shards.shard_name("pool-map", index)) == expected
    assert kube.read_list("pool-map")[0] == dict(pool)
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


def test_the_egress_generator_and_the_workers_read_every_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 300)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 300)
    cluster = FakeCluster.deployed(enforce_policies=True)
    boxes = {_id(n): _box(n) for n in range(1, 41)}
    owners = {_box(n): f"k1-{n:016x}" for n in range(1, 41)}
    retired = {_box(n): _id(n) for n in range(30, 41)}
    for base, entries in (("box-map", boxes), ("box-owners", owners), ("box-removals", retired)):
        shards = _packed(base, list(entries.items()))
        assert len(shards) >= 2
        _lay_in(cluster, base, shards)

    egress = _egress(cluster)
    assert egress.box_map() == boxes
    assert egress.box_owners() == owners
    assert egress.box_removals() == set(retired)
    assert egress.live_box_map() == {m: ns for m, ns in boxes.items() if ns not in retired}
    scaler = _scaler(cluster)
    assert scaler.box_map() == boxes and scaler.box_removals() == set(retired)
    assert cluster.contract_refusals == []


def test_the_drain_reads_every_mounted_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 100)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 100)
    boxes = {_id(n): _box(n) for n in range(1, 10)}
    shards = _packed("box-map", list(boxes.items()))
    assert len(shards) >= 3
    for index, entries in enumerate(shards):
        folder = tmp_path / ("box-map" if index == 0 else f"box-map-{index}")
        folder.mkdir()
        for key, value in entries.items():
            (folder / key).write_text(value)
            (folder / key).chmod(0o400)
    (tmp_path / f"box-map-{len(shards)}").mkdir()  # an optional shard not made yet: an empty folder
    assert load_box_map(tmp_path / "box-map") == boxes
    # A shard the drain needs that the deployment didn't mount: the map can't be read whole, so it isn't used.
    (tmp_path / "box-map-1").rename(tmp_path / "not-mounted")
    with pytest.raises(FileNotFoundError):
        load_box_map(tmp_path / "box-map")


# ---- conflicts fail closed ----


def test_an_id_in_two_shards_with_different_values_is_never_reaped(
    small_seals: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [base, {_id(1): _box(99_999)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(1)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(1)}},
    )
    with caplog.at_level(logging.ERROR):
        counts = reap_once(_Retiring([(_id(1), _box(1))]), reaper_kube(cluster))
    assert counts["refused"] == 1 and counts["deleted"] == 0
    assert not cluster.terminating(_box(1))
    assert "List shards ALERT" in caplog.text and "Reaper ALERT" in caplog.text


def test_a_conflicting_owner_still_stops_the_reaper_and_gives_no_egress(small_seals: None) -> None:
    cluster = FakeCluster.deployed(enforce_policies=False)
    owners = _packed("box-owners", [(_box(n), f"k1-{n:016x}") for n in range(1, 20)])[0]
    _lay_in(cluster, "box-owners", [owners, {_box(1): "k1-ffffffffffffffff"}])
    _lay_in(cluster, "pool-map", [{_id(1): _box(1)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(1)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(1)}},
    )
    assert reap_once(_Retiring([(_id(1), _box(1))]), reaper_kube(cluster))["refused"] == 1
    assert not cluster.terminating(_box(1))
    assert _box(1) not in _egress(cluster).box_owners()  # no owner, so no login


def test_a_conflicting_box_map_entry_is_served_by_nobody_and_a_conflicting_removal_is_retired(
    small_seals: None,
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    boxes = _packed("box-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-map", [boxes, {_id(1): _box(77_777)}])
    removals = _packed("box-removals", [(_box(n), _id(n)) for n in range(100_000, 100_020)])[0]
    _lay_in(cluster, "box-removals", [removals, {_box(100_000): _id(5)}])
    for api in (_egress(cluster), _scaler(cluster)):
        served = api.box_map()
        assert _id(1) not in served and _box(77_777) not in served.values()
        assert _box(100_000) in api.box_removals()


def test_a_conflicting_removal_is_never_deleted(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    removals = _packed("box-removals", [(_box(n), _id(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-removals", [removals, {_box(1): _id(5)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(1)}",
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": _box(1), "annotations": {"switch.dev/machine-id": _id(1)}},
        },
    )
    with caplog.at_level(logging.ERROR):
        counts = remove_once(_Removable(), remover_kube(cluster))
    assert counts["refused"] == 1 and not cluster.terminating(_box(1))
    assert "Remover ALERT" in caplog.text


def test_the_operator_writes_nothing_to_a_list_holding_a_conflict(small_seals: None) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    pool = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [pool, {_id(1): _box(99_999)}])
    with pytest.raises(ListConflict):
        operator_kube(cluster).read_list("pool-map")
    core = PoolCore()
    BoxOperator(core, operator_kube(cluster), cfg(), sleep=lambda _s: None).pool(pool_action())
    assert result(core)[2] == "failed" and result(core)[-1] == "box_map_failed"
    assert not any(
        c.verb in ("update", "create") and c.resource == "secrets" and c.namespace == HOME
        for c in cluster.calls
    )


# ---- a shard that can't be read, and a cluster whose rules don't name shards yet ----


@pytest.mark.parametrize("status", [403, 500])
def test_a_shard_that_cant_be_read_stops_the_reaper(
    small_seals: None, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("box-owners", [(_box(n), f"k1-{n:016x}") for n in range(1, 20)])[0]
    _lay_in(cluster, "box-owners", [base])
    _lay_in(cluster, "pool-map", [{_id(1): _box(99_001)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(99_001)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(99_001)}},
    )
    kube = reaper_kube(cluster)
    real = kube._call

    def failing(method: str, path: str, body: Any = None) -> Any:
        if path.endswith("/box-owners-1"):
            raise HTTPError(path, status, "refused", None, None)  # type: ignore[arg-type]
        return real(method, path, body)

    kube._call = failing  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR), pytest.raises(HTTPError):
        reap_once(_Retiring([(_id(1), _box(99_001))]), kube)
    assert not cluster.terminating(_box(99_001))
    assert ("List shards ALERT" in caplog.text) == (status == 403)


@pytest.mark.parametrize("refused", ["read", "made"])
def test_before_the_cluster_names_shards_a_full_base_is_kept_and_alerted(
    small_seals: None,
    refused: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """New code on a cluster whose rules don't name the shards yet: with the base sealed, the next shard can't be
    read, or can be looked for but not made (403). The operator's pool box fails with `box_map_failed`, the base stays
    exactly as it was, nothing is made in the home namespace, and the refusal is an alert."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [base])
    before = cluster.objects[_path("pool-map")]
    kube = operator_kube(cluster)
    real = kube._call

    def old_rules(method: str, path: str, body: Any = None) -> Any:
        if (refused == "read" and path.endswith("/pool-map-1")) or (
            method == "POST" and path == f"/api/v1/namespaces/{HOME}/secrets"
        ):
            raise HTTPError(path, 403, "forbidden", None, None)  # type: ignore[arg-type]
        return real(method, path, body)

    kube._call = old_rules  # type: ignore[method-assign]
    core = PoolCore()
    with caplog.at_level(logging.ERROR):
        BoxOperator(core, kube, cfg(), sleep=lambda _s: None).pool(pool_action())
    assert result(core)[2] == "failed" and result(core)[-1] == "box_map_failed"
    assert cluster.objects[_path("pool-map")] == before
    assert "pool-map-1" not in {c.name for c in cluster.calls if c.verb != "get"}
    assert "List shards ALERT" in caplog.text and "pool-map-1" in caplog.text


def test_a_list_whose_last_shard_is_sealed_takes_nothing_more(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 66)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 66)
    cluster = FakeCluster.deployed(enforce_policies=True)
    _lay_in(cluster, "pool-map", [{_id(n): _box(n)} for n in range(16)])
    kube = operator_kube(cluster)
    entries, read = kube.read_list("pool-map")
    assert len(read.shards) == 16 and len(entries) == 16
    with caplog.at_level(logging.ERROR), pytest.raises(ListFull):
        kube.write_list("pool-map", {**entries, _id(99): _box(99)}, read)
    assert "List shards ALERT" in caplog.text


# ---- where a write goes ----


def _two_shards() -> list_shards.ShardedList:
    first = {_id(n): _box(n) for n in range(1, 14_000)}
    return list_shards.merged(
        "box-map",
        [
            list_shards.Shard("box-map", 0, first, entries_bytes(first), "1", {}),
            list_shards.Shard("box-map-1", 1, {_id(0): _box(0)}, 66, "2", {}),
        ],
    )


def test_a_changed_entry_stays_in_its_shard_and_a_new_one_goes_to_the_newest() -> None:
    lists = _two_shards()
    remap = plan_write(lists, {**lists.entries, _id(5): "agents-user-k1-0000000000000005"})
    assert remap.name == "box-map" and remap.replaces is lists.shards[0]
    added = plan_write(lists, {**lists.entries, _id(30_000): _box(30_000)})
    assert added.name == "box-map-1" and set(added.entries) == {_id(0), _id(30_000)}


def test_a_write_that_would_lose_an_entry_or_change_two_is_refused() -> None:
    lists = _two_shards()
    entries = dict(lists.entries)
    entries.pop(_id(0))
    with pytest.raises(ValueError):
        plan_write(lists, entries)
    with pytest.raises(ValueError):
        plan_write(lists, {**lists.entries, _id(30_000): _box(30_000), _id(30_001): _box(30_001)})
    with pytest.raises(ValueError):
        plan_write(lists, dict(lists.entries))


def test_a_sealed_shard_is_never_taken_back_under_its_seal() -> None:
    entries = {f"k{n:05d}": "x" * 60 for n in range(16_000)}
    size = entries_bytes(entries)
    assert size >= BASE_SEAL_BYTES
    while size - 66 >= BASE_SEAL_BYTES:
        entries.popitem()
        size -= 66
    key = next(iter(entries))
    lists = list_shards.merged("box-map", [list_shards.Shard("box-map", 0, entries, size, "1", {})])
    shrinking = "x" * (60 - (size - BASE_SEAL_BYTES) - 1)
    with pytest.raises(ValueError):
        plan_write(lists, {**entries, key: shrinking})
