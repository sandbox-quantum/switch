"""The add-only lists as numbered shards (`list_shards.py`): a base that isn't sealed is read and written exactly as
before, every reader reads every shard, a conflict between shards fails closed, and a shard that can't be read
stops anything that deletes."""

from __future__ import annotations

import base64
import logging
from email.message import Message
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
from switch_hosted_controller.box_operator import BoxMapConflict, BoxOperator
from switch_hosted_controller.box_scaler import load_box_map
from switch_hosted_controller.egress_lists import PASSWD_SHARDS, EgressKubeApi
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


def _http(path: str, status: int) -> HTTPError:
    return HTTPError(path, status, "status", None, None)  # type: ignore[arg-type]


@pytest.mark.parametrize("todays_rules", [True, False])
def test_a_base_not_sealed_is_read_and_written_exactly_as_before(todays_rules: bool) -> None:
    """The operator's write, for a list whose base isn't sealed, is the one it made before shards: one PUT of the
    base at the version read, keeping its labels and annotations. The read is the base's GET as before, then a look
    for `<list>-1`: on today's cluster refused (403), and the list is its base; on one that allows shards, not
    there (404), and the one after it isn't either."""
    calls: list[tuple[str, str, Any]] = []
    stored = {
        "metadata": {
            "name": "pool-map",
            "resourceVersion": "7",
            "labels": {"app.kubernetes.io/managed-by": "switch-hosted"},
            "annotations": {"example.com/note": "kept"},
        },
        "type": "Opaque",
        "data": {_id(1): base64.b64encode(_box(1).encode()).decode()},
    }
    shards = (
        [_http(_path("pool-map-1"), 403)]
        if todays_rules
        else [
            _http(_path("pool-map-1"), 404),
            _http(_path("pool-map-2"), 404),
        ]
    )
    answers: list[Any] = [stored, *shards, {}]

    def answer(method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path, body))
        found = answers.pop(0)
        if isinstance(found, HTTPError):
            raise found
        return found

    api = operator_kube(FakeCluster(enforce_policies=True))
    api._call = answer  # type: ignore[method-assign]

    entries, read = api.read_list("pool-map")
    assert read.shards_allowed is not todays_rules and read.complete
    api.write_list("pool-map", {**entries, _id(2): _box(2)}, read)

    looked = [("GET", _path("pool-map-1"), None)]
    if not todays_rules:
        looked.append(("GET", _path("pool-map-2"), None))
    assert calls == [
        ("GET", _path("pool-map"), None),
        *looked,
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


@pytest.mark.parametrize("todays_rules", [True, False])
def test_with_one_base_each_every_reader_reads_its_base_and_looks_for_shards_only(
    todays_rules: bool,
) -> None:
    """Every reader, on today's cluster and on one that allows shards: the base, and a look for `<list>-1` (and,
    where that's allowed and missing, `<list>-2`), nothing else. On today's cluster each look is refused, and that's
    the only refusal."""
    cluster = FakeCluster.deployed(enforce_policies=True, todays_rules=todays_rules)
    _lay_in(cluster, "pool-map", [{_id(1): _box(1)}])
    _lay_in(cluster, "box-map", [{_id(2): _box(2)}])
    _lay_in(cluster, "box-owners", [{_box(2): "k1-2222222222222222"}])
    _lay_in(cluster, "box-removals", [{_box(3): _id(3)}])

    reap_once(_Retiring([(_id(1), _box(1))]), reaper_kube(cluster))
    remove_once(_Removable(), remover_kube(cluster))
    egress = _egress(cluster)
    assert egress.live_box_map() == {_id(2): _box(2)} and egress.box_owners()
    scaler = _scaler(cluster)
    scaler.box_map(), scaler.box_removals()

    secrets = {c.name for c in cluster.calls if c.resource == "secrets"}
    shards = {f"{base}-1" for base in list_shards.LISTS}
    if not todays_rules:
        shards |= {f"{base}-2" for base in list_shards.LISTS}
    assert secrets == set(list_shards.LISTS) | shards
    assert cluster.policy_refusals == []
    if todays_rules:
        assert {c.name for c in cluster.contract_refusals} <= {
            f"{base}-1" for base in list_shards.LISTS
        }
    else:
        assert cluster.contract_refusals == []


def test_a_pool_box_made_on_an_unsealed_base_writes_only_the_base() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    op = BoxOperator(PoolCore(), operator_kube(cluster), cfg(), sleep=lambda _s: None)
    op.pool(pool_action())
    writes = [
        (c.verb, c.name)
        for c in cluster.calls
        if c.resource == "secrets" and c.namespace == HOME and c.verb != "get"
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
    # Every shard read on each pass, then the first missing one and the one after it looked for, nothing further.
    reads = _gets(cluster, REAPER)
    assert all(reads.count(s.name) == 2 for s in read.shards)
    assert "pool-map-5" in reads and "pool-map-6" in reads and "pool-map-7" not in reads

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
    for index in range(len(shards), list_shards.MAX_SHARDS):
        (tmp_path / f"box-map-{index}").mkdir()  # optional shards not made yet: empty folders
    assert load_box_map(tmp_path / "box-map") == boxes
    # An empty shard before one with entries (a gap, or a folder the kubelet hasn't filled): not ready.
    (tmp_path / "box-map-1").rename(tmp_path / "kept")
    (tmp_path / "box-map-1").mkdir()
    with pytest.raises(list_shards.ShardNotReady):
        load_box_map(tmp_path / "box-map")
    # A shard the deployment didn't mount while others are: the map can't be read whole, so it isn't used.
    (tmp_path / "box-map-1").rmdir()
    with pytest.raises(list_shards.ShardNotReady):
        load_box_map(tmp_path / "box-map")


def test_a_drain_from_before_shards_reads_its_base_until_it_is_sealed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Deployment that mounts the base alone (from before shards): the map is the base, as before, while it's under
    its seal; past it, not ready (a shard may exist that it can't see), with an alert."""
    folder = tmp_path / "box-map"
    folder.mkdir()
    for n in range(1, 4):
        (folder / _id(n)).write_text(_box(n))
        (folder / _id(n)).chmod(0o400)
    assert load_box_map(folder) == {_id(n): _box(n) for n in range(1, 4)}
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 100)
    with pytest.raises(list_shards.ShardNotReady):
        load_box_map(folder)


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


def test_a_conflict_stops_only_its_own_id_and_names_no_value(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    """One id in two shards with different values: the operator leaves it out, never writes it (or a value it
    holds), and goes on making and writing every other. The alert names the id and its shards, never a value."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    pool = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [pool, {_id(1): _box(99_999)}])
    kube = operator_kube(cluster)
    with caplog.at_level(logging.ERROR):
        entries, read = kube.read_list("pool-map")
    assert _id(1) not in entries and _id(1) in read.conflicts
    assert f"{_id(1)} in pool-map, pool-map-1" in caplog.text
    assert _box(99_999) not in caplog.text and _box(1) not in caplog.text
    for wanted in ({**entries, _id(1): _box(1)}, {**entries, _id(500): _box(99_999)}):
        with pytest.raises(ListConflict):
            kube.write_list("pool-map", wanted, read)

    core = PoolCore()
    BoxOperator(core, kube, cfg(), sleep=lambda _s: None).pool(pool_action())
    assert result(core)[2] == "done"
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


def test_a_conflicting_removal_still_retires_its_namespace_for_the_operator(
    small_seals: None,
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    removals = _packed("box-removals", [(_box(n), _id(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-removals", [removals, {_box(1): _id(5)}])
    entries, read = operator_kube(cluster).read_list("box-removals")
    assert _box(1) in entries and _box(1) in read.conflicts


# ---- a shard that can't be read, and a cluster whose rules don't name shards yet ----


@pytest.mark.parametrize("shard", ["box-owners-1", "box-owners-2"])
@pytest.mark.parametrize("status", [403, 500])
def test_a_shard_that_cant_be_read_stops_the_reaper(
    small_seals: None, shard: str, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A later shard that can't be read stops the pass before anything is deleted: any error on a shard after the
    first; on the first, anything but a 403 (today's cluster), and a 403 too once the base is past its seal, since
    the shard may hold an owner the reaper can't see."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    shards = _packed("box-owners", [(_box(n), f"k1-{n:016x}") for n in range(1, 40)])
    _lay_in(cluster, "box-owners", shards[:2])
    _lay_in(cluster, "pool-map", [{_id(1): _box(99_001)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(99_001)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(99_001)}},
    )
    kube = reaper_kube(cluster)
    real = kube._call

    def failing(method: str, path: str, body: Any = None) -> Any:
        if path.endswith(f"/{shard}"):
            raise _http(path, status)
        return real(method, path, body)

    kube._call = failing  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        if shard == "box-owners-1" and status == 403:
            counts = reap_once(_Retiring([(_id(1), _box(99_001))]), kube)
            assert counts["deleted"] == 0 and counts["refused"] == 1
            assert "nothing reaped this pass" in caplog.text
        else:
            with pytest.raises(HTTPError):
                reap_once(_Retiring([(_id(1), _box(99_001))]), kube)
    assert not cluster.terminating(_box(99_001))


@pytest.mark.parametrize("todays_rules", [True, False])
def test_on_todays_cluster_a_sealed_base_takes_entries_as_before(
    small_seals: None,
    todays_rules: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New code on today's cluster (its rules don't name shards): every reader reads the base as before, and the
    operator adds the next entry to the base past its seal, as before shards, never trying `<list>-1`. On a cluster
    that allows them, the same entry makes `<list>-1`."""
    monkeypatch.setattr(list_shards, "_NOT_ALLOWED_LOGGED", set())
    cluster = FakeCluster.deployed(enforce_policies=True, todays_rules=todays_rules)
    base = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [base])
    core = PoolCore()
    with caplog.at_level(logging.INFO):
        BoxOperator(core, operator_kube(cluster), cfg(), sleep=lambda _s: None).pool(pool_action())
    assert result(core)[2] == "done"
    made = [
        c
        for c in cluster.calls
        if c.verb == "create" and c.resource == "secrets" and c.namespace == HOME
    ]
    if todays_rules:
        assert made == [] and len(cluster.list_entries("pool-map")) == len(base) + 1
        assert "the list is its base alone" in caplog.text
        refused = {c.name for c in cluster.contract_refusals}
        assert "pool-map-1" in refused <= {f"{base}-1" for base in list_shards.LISTS}
    else:
        assert len(made) == 1 and len(cluster.list_entries("pool-map-1")) == 1
        assert cluster.list_entries("pool-map") == base
        assert cluster.contract_refusals == []
    assert cluster.policy_refusals == []
    read = reaper_kube(cluster).read_list("pool-map")
    assert len(read.entries) == len(base) + 1


def test_a_shard_the_cluster_refuses_to_make_puts_the_entry_in_the_base(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A cluster that lets the operator look for `<list>-1` but refuses making it (its admission not updated yet):
    an alert, and the entry goes into the base past its seal, as before shards."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [base])
    kube = operator_kube(cluster)
    real = kube._call

    def no_shards_made(method: str, path: str, body: Any = None) -> Any:
        if method == "POST" and path == f"/api/v1/namespaces/{HOME}/secrets":
            raise _http(path, 403)
        return real(method, path, body)

    kube._call = no_shards_made  # type: ignore[method-assign]
    core = PoolCore()
    with caplog.at_level(logging.ERROR):
        BoxOperator(core, kube, cfg(), sleep=lambda _s: None).pool(pool_action())
    assert result(core)[2] == "done"
    assert len(cluster.list_entries("pool-map")) == len(base) + 1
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


def test_a_remap_may_shrink_a_sealed_shard_that_isnt_the_newest(
    small_seals: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A box-map re-map to a shorter namespace, in a sealed shard with shards after it: written in its shard, which
    goes under its seal, and every reader still reads the shards after it (they read to the first missing one)."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("box-map", [(_id(n), f"agents-user-k1-{n:016x}") for n in range(1, 20)])[0]
    _lay_in(cluster, "box-map", [base, {_id(900): _box(900)}])
    monkeypatch.setattr(
        list_shards, "BASE_SEAL_BYTES", entries_bytes(base)
    )  # sealed by exactly its size
    removed = f"agents-user-k1-{1:016x}"
    cluster.admin_put(_path("box-removals"), _secret("box-removals", {removed: _id(1)}))
    kube = operator_kube(cluster)
    entries, read = kube.read_list("box-map")
    assert read.shards[0].sealed and len(read.shards) == 2
    shorter = "agents-box-k1-00000000000000ab"
    assert len(shorter) < len(removed)
    kube.write_list("box-map", {**entries, _id(1): shorter}, read)
    after = reaper_kube(cluster).read_list("box-map")
    assert not after.shards[0].sealed and after.entries[_id(1)] == shorter
    assert after.entries[_id(900)] == _box(900)  # the shard after it still read
    assert cluster.policy_refusals == []


# ---- reading to the first missing shard ----


def test_a_shard_past_a_missing_one_fails_the_read(caplog: pytest.LogCaptureFixture) -> None:
    """Shards are made in order, so one past a gap means the list can't be trusted whole: every reader refuses it,
    and nothing deletes on it."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    _lay_in(cluster, "box-owners", [{_box(1): "k1-0000000000000001"}])
    cluster.admin_put(
        _path("box-owners-2"), _secret("box-owners-2", {_box(2): "k1-0000000000000002"})
    )
    _lay_in(cluster, "pool-map", [{_id(2): _box(2)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(2)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(2)}},
    )
    with caplog.at_level(logging.ERROR), pytest.raises(list_shards.ListGap):
        reap_once(_Retiring([(_id(2), _box(2))]), reaper_kube(cluster))
    assert not cluster.terminating(_box(2))
    assert "box-owners-2 exists but box-owners-1 doesn't" in caplog.text
    with pytest.raises(list_shards.ListGap):
        _egress(cluster).box_owners()


def test_a_shard_under_its_seal_in_the_middle_is_read_past() -> None:
    """Readers never stop at a shard that isn't full (a seal changed between versions, or a writer from before):
    every shard to the first missing one is read."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    _lay_in(cluster, "pool-map", [{_id(1): _box(1)}, {_id(2): _box(2)}, {_id(3): _box(3)}])
    read = reaper_kube(cluster).read_list("pool-map")
    assert not read.shards[0].sealed and not read.shards[1].sealed
    assert read.entries == {_id(n): _box(n) for n in (1, 2, 3)}
    assert [s.name for s in read.shards] == ["pool-map", "pool-map-1", "pool-map-2"]


def test_all_sixteen_shards_are_read_and_the_one_past_the_last_is_only_asked_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every shard there, the name past the last is asked for once, to check it isn't there: today's rules
    don't name it, so the cluster refuses it (403), which is none."""
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 66)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 66)
    cluster = FakeCluster.deployed(enforce_policies=True)
    _lay_in(cluster, "pool-map", [{_id(n): _box(n)} for n in range(16)])
    read = reaper_kube(cluster).read_list("pool-map")
    assert len(read.shards) == 16 and read.entries[_id(15)] == _box(15)
    assert _gets(cluster, REAPER).count("pool-map-16") == 1
    with pytest.raises(ValueError):
        list_shards.shard_name("pool-map", 16)


def _fetching(present: dict[str, dict], refused: frozenset[str] = frozenset()):  # type: ignore[no-untyped-def]
    def fetch(name: str) -> dict:
        if name in refused:
            raise HTTPError(name, 403, "forbidden", Message(), None)
        if name not in present:
            raise HTTPError(name, 404, "not found", Message(), None)
        return present[name]

    return fetch


def _list_secret(name: str, entries: dict[str, str]) -> dict:
    return {
        "type": "Opaque",
        "metadata": {"name": name, "resourceVersion": "1"},
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in entries.items()},
    }


@pytest.mark.parametrize("last", [15, 14])
def test_a_shard_past_the_last_this_release_reads_fails_the_read(
    last: int, caplog: pytest.LogCaptureFixture
) -> None:
    """`pool-map-16` is made only by a newer release with more shards. Read without it, the list isn't whole, so
    the read fails with an alert, whether every shard is there (`last` 15) or the newest is missing first (14)."""
    names = ["pool-map", *(f"pool-map-{n}" for n in range(1, last + 1)), "pool-map-16"]
    present = {name: _list_secret(name, {_id(i): _box(i)}) for i, name in enumerate(names)}
    with caplog.at_level(logging.ERROR), pytest.raises(list_shards.ListGap):
        list_shards.read_list("pool-map", _fetching(present), list_shards.decode_lenient)
    assert "pool-map-16 exists, past the last shard" in caplog.text


@pytest.mark.parametrize("code", [403, 404])
def test_the_name_past_the_last_refused_or_missing_is_none(code: int) -> None:
    names = ["pool-map", *(f"pool-map-{n}" for n in range(1, 16))]
    present = {name: _list_secret(name, {_id(i): _box(i)}) for i, name in enumerate(names)}
    refused = frozenset({"pool-map-16"}) if code == 403 else frozenset()
    read = list_shards.read_list(
        "pool-map", _fetching(present, refused), list_shards.decode_lenient
    )
    assert len(read.shards) == 16


def test_two_operators_making_the_same_shard_one_wins_and_the_other_adds_to_it(
    small_seals: None,
) -> None:
    """Both read the base sealed and make `<list>-1` at once: the second is a conflict (409), reads again, and adds
    its entry to the shard the first made. Neither entry is lost, and no id is in two shards."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [base])
    first, second = operator_kube(cluster), operator_kube(cluster)
    entries_a, read_a = first.read_list("pool-map")
    entries_b, read_b = second.read_list("pool-map")
    first.write_list("pool-map", {**entries_a, _id(100): _box(100)}, read_a)
    with pytest.raises(BoxMapConflict):
        second.write_list("pool-map", {**entries_b, _id(101): _box(101)}, read_b)
    entries_b, read_b = second.read_list("pool-map")
    second.write_list("pool-map", {**entries_b, _id(101): _box(101)}, read_b)
    assert cluster.list_entries("pool-map-1") == {_id(100): _box(100), _id(101): _box(101)}
    assert cluster.list_entries("pool-map") == base
    assert cluster.policy_refusals == [] and cluster.contract_refusals == []


@pytest.mark.parametrize(
    "change",
    [
        {"type": "kubernetes.io/service-account-token"},
        {
            "metadata": {
                "annotations": {"kubernetes.io/service-account.name": "switch-hosted-provisioner"}
            }
        },
    ],
    ids=["token-type", "account-annotation"],
)
def test_a_shard_that_isnt_an_opaque_list_shard_is_never_read(
    change: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A Secret with a shard's name that the cluster would fill with a token: refused whole, an alert, and none of its
    data used, by every reader."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    shard = _secret("box-owners-1", {_box(5): "k1-0000000000000005"})
    shard.update({k: v for k, v in change.items() if k != "metadata"})
    shard["metadata"].update(change.get("metadata", {}))
    cluster.admin_put(_path("box-owners-1"), shard)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(list_shards.ShardRefused):
            reaper_kube(cluster).read_list("box-owners")
        with pytest.raises(list_shards.ShardRefused):
            _egress(cluster).box_owners()
        with pytest.raises(list_shards.ShardRefused):
            operator_kube(cluster).read_list("box-owners")
    assert "box-owners-1 isn't an Opaque list shard" in caplog.text


def test_a_shard_made_new_is_opaque_with_the_bases_labels_and_no_annotation(
    small_seals: None,
) -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _secret("pool-map", _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0])
    base["metadata"]["annotations"] = {"example.com/note": "the base's own"}
    cluster.admin_put(_path("pool-map"), base)
    kube = operator_kube(cluster)
    entries, read = kube.read_list("pool-map")
    kube.write_list("pool-map", {**entries, _id(100): _box(100)}, read)
    made = cluster.objects[_path("pool-map-1")]
    assert made["type"] == "Opaque" and made["metadata"]["labels"] == LIST_LABELS
    assert "annotations" not in made["metadata"]
    assert cluster.policy_refusals == []


# ---- egress and the workers at 40,000 ----


def test_the_egress_generator_and_the_workers_read_forty_thousand_boxes_across_shards() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True)
    boxes = [(_id(n), _box(n)) for n in range(1, 40_001)]
    owners = [(ns, f"k1-{n:016x}") for n, (_, ns) in enumerate(boxes, start=1)]
    retired = [(ns, machine) for machine, ns in boxes[-2_000:]]
    for base, entries in (("box-map", boxes), ("box-owners", owners), ("box-removals", retired)):
        _lay_in(cluster, base, _packed(base, entries))
    assert len(_packed("box-map", boxes)) >= 3

    egress = _egress(cluster)
    live = egress.live_box_map()
    assert len(live) == 38_000 and boxes[0][0] in live and boxes[-1][0] not in live
    assert len(egress.box_owners()) == 40_000
    scaler = _scaler(cluster)
    assert len(scaler.box_map()) == 40_000 and len(scaler.box_removals()) == 2_000
    assert cluster.contract_refusals == [] and cluster.policy_refusals == []


def test_a_namespace_held_only_in_a_box_map_conflict_is_never_reaped(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A pool box's namespace that the box map names only through a conflict (one machine id, two namespaces in two
    shards): left out of the entries, but still a person's box, so the reaper never deletes it."""
    cluster = FakeCluster.deployed(enforce_policies=False)
    boxes = _packed("box-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-map", [boxes, {_id(1): _box(99_002)}])
    _lay_in(cluster, "pool-map", [{_id(500): _box(99_002)}])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(99_002)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(99_002)}},
    )
    read = reaper_kube(cluster).read_list("box-map")
    assert _box(99_002) not in read.entries.values() and _box(99_002) in read.values_anywhere()
    with caplog.at_level(logging.ERROR):
        counts = reap_once(_Retiring([(_id(500), _box(99_002))]), reaper_kube(cluster))
    assert counts["deleted"] == 0 and counts["refused"] == 1
    assert not cluster.terminating(_box(99_002)) and "in the box map" in caplog.text


def test_on_todays_cluster_a_base_past_its_hard_limit_takes_nothing_more(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Today's cluster, the base written past its seal: once the next entry would take it past `HARD_MAX_BYTES`,
    it's refused (an alert), never written."""
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 132)
    monkeypatch.setattr(list_shards, "HARD_MAX_BYTES", 264)
    cluster = FakeCluster.deployed(enforce_policies=True, todays_rules=True)
    _lay_in(
        cluster, "pool-map", [{_id(n): _box(n) for n in range(1, 4)}]
    )  # 198 bytes: past the seal
    kube = operator_kube(cluster)
    entries, read = kube.read_list("pool-map")
    assert not read.shards_allowed and read.shards[0].sealed
    kube.write_list("pool-map", {**entries, _id(4): _box(4)}, read)  # 264: at the limit, written
    entries, read = kube.read_list("pool-map")
    before = dict(cluster.list_entries("pool-map"))
    with caplog.at_level(logging.ERROR), pytest.raises(ListFull):
        kube.write_list("pool-map", {**entries, _id(5): _box(5)}, read)
    assert cluster.list_entries("pool-map") == before and len(before) == 4
    assert "hard limit" in caplog.text


# ---- F1: the scaler never reports a box missing on a map it can't read whole ----


def _expected_running(machine_id: str) -> dict[str, Any]:
    return {
        "machine_id": machine_id,
        "desired_state": "running",
        "revision": 3,
        "box_expected": True,
    }


def test_f1_a_box_map_whose_shards_the_scaler_cant_read_reports_nobody_missing(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The workers refused `box-map-1` (403) after it exists, the base past its seal: a box listed only in `-1`
    must never be reported missing (Core would error it and ask for it again). The map isn't used, with an
    alert."""
    from test_workers_main import SCALER as SCALER_ENV
    from test_workers_main import FakeCore as WorkersCore
    from test_workers_main import MissingKube

    from switch_hosted_controller.workers_main import Workers

    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("box-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-map", [base, {_id(500): _box(500)}])
    scaler = _scaler(cluster)
    real = scaler._call

    def refused(method: str, path: str, body: Any = None, timeout: float = 0.0) -> Any:
        if path.endswith("/box-map-1"):
            raise _http(path, 403)
        return real(method, path, body, timeout)

    scaler._call = refused  # type: ignore[method-assign]
    with pytest.raises(list_shards.ListIncomplete):
        scaler.box_map()
    core = WorkersCore([_expected_running(_id(500))])
    with caplog.at_level(logging.ERROR):
        Workers(core, MissingKube(), scaler.box_map, SCALER_ENV).run_round()
    assert [m for m, o in core.observed if o.get("error_code") == "box_missing"] == []
    assert "box-map is past its seal and the cluster refused reading its shards" in caplog.text


def test_f1_a_machine_id_held_in_two_shards_is_never_reported_missing(small_seals: None) -> None:
    from test_workers_main import SCALER as SCALER_ENV
    from test_workers_main import FakeCore as WorkersCore
    from test_workers_main import MissingKube

    from switch_hosted_controller.workers_main import Workers

    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _packed("box-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "box-map", [base, {_id(1): _box(77_777)}])
    scaler = _scaler(cluster)
    read = scaler.box_map()
    assert _id(1) not in read and read.unsure == {_id(1)}
    core = WorkersCore([_expected_running(_id(1)), _expected_running(_id(600))])
    Workers(core, MissingKube(), scaler.box_map, SCALER_ENV).run_round()
    # The id the map can't say for is never missing; one in no shard at all still is.
    assert [m for m, o in core.observed if o.get("error_code") == "box_missing"] == [_id(600)]


# ---- F2 and every other reader: past the base's seal, a list read in part decides nothing ----


def _sealed_todays_cluster() -> FakeCluster:
    """QA's probe as a cluster: every list's base past its 896 KiB seal (14,000 entries, the real seal), and no
    account allowed to read `<list>-1` (403), so each list may well have a shard its readers can't see."""
    cluster = FakeCluster.deployed(enforce_policies=True, todays_rules=True)
    n = 14_000
    _lay_in(cluster, "box-map", [{_id(i): _box(i) for i in range(n)}])
    _lay_in(
        cluster, "box-owners", [{_box(i): f"k1-{i:016x}" for i in range(19_000)}]
    )  # shorter entries
    _lay_in(cluster, "box-removals", [{_box(i): _id(i) for i in range(n)}])
    _lay_in(cluster, "pool-map", [{_id(i): _box(i) for i in range(n)}])
    return cluster


READERS = {
    "egress box-map": lambda c: _egress(c).box_map(),
    "egress box-owners": lambda c: _egress(c).box_owners(),
    "egress box-removals": lambda c: _egress(c).box_removals(),
    "workers box-map": lambda c: _scaler(c).box_map(),
    "workers box-removals": lambda c: _scaler(c).box_removals(),
    "remover box-removals": lambda c: remover_kube(c).removals(),
}


@pytest.mark.parametrize("reader", sorted(READERS))
def test_every_reader_refuses_a_sealed_base_whose_shards_it_cant_read(
    reader: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_shards, "_INCOMPLETE_ALERTED", set())
    cluster = _sealed_todays_cluster()
    with caplog.at_level(logging.ERROR), pytest.raises(list_shards.ListIncomplete):
        READERS[reader](cluster)
    assert "is past its seal and the cluster refused reading its shards" in caplog.text


def test_egress_changes_nothing_and_the_remover_and_reaper_delete_nothing_on_a_list_read_in_part() -> (
    None
):
    cluster = _sealed_todays_cluster()
    with pytest.raises(ValueError):  # the generator's loop changes nothing on squid for it
        _egress(cluster).live_box_map()
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(1)}",
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": _box(1), "annotations": {"switch.dev/machine-id": _id(1)}},
        },
    )
    with pytest.raises(list_shards.ListIncomplete):
        remove_once(_Removable(), remover_kube(cluster))
    counts = reap_once(_Retiring([(_id(1), _box(1))]), reaper_kube(cluster))
    assert counts["deleted"] == 0 and counts["refused"] == 1
    assert not cluster.terminating(_box(1))


def test_under_its_seal_today_every_reader_reads_the_base_as_before() -> None:
    cluster = FakeCluster.deployed(enforce_policies=True, todays_rules=True)
    _lay_in(cluster, "box-map", [{_id(1): _box(1)}])
    _lay_in(cluster, "box-owners", [{_box(1): "k1-0000000000000001"}])
    _lay_in(cluster, "box-removals", [{_box(2): _id(2)}])
    for reader in READERS.values():
        reader(cluster)  # nothing raised


def test_the_reaper_reaps_nothing_from_a_pool_map_it_cant_read_whole(
    small_seals: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Only `pool-map` past its seal, `pool-map-1` refused: the reaper decides nothing from it (box-map and
    box-owners are whole), as every reader holds to."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    pool = _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0]
    _lay_in(cluster, "pool-map", [pool])
    cluster.admin_put(
        f"/api/v1/namespaces/{_box(1)}",
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _box(1)}},
    )
    kube = reaper_kube(cluster)
    real = kube._call

    def refused(method: str, path: str, body: Any = None) -> Any:
        if path.endswith("/pool-map-1"):
            raise _http(path, 403)
        return real(method, path, body)

    kube._call = refused  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        counts = reap_once(_Retiring([(_id(1), _box(1))]), kube)
    assert counts["deleted"] == 0 and counts["refused"] == 1
    assert not cluster.terminating(_box(1)) and "pool-map past its seal" in caplog.text


@pytest.mark.parametrize(
    "base_labels",
    [
        {
            **LIST_LABELS,
            "argocd.argoproj.io/instance": "switch-hosted",
            "app.kubernetes.io/instance": "switch-hosted",
        },
        {},  # a base made by hand without the label
    ],
    ids=["argo-tracked-base", "unlabelled-base"],
)
def test_c2_a_new_shard_gets_only_the_fixed_labels_never_the_bases(
    small_seals: None, base_labels: dict[str, str]
) -> None:
    """A base another tool tracks (Argo CD's labels and annotation): a shard copied from it would look like that
    tool's own and could be pruned, leaving a list short. A new shard gets exactly `SHARD_LABELS`."""
    cluster = FakeCluster.deployed(enforce_policies=True)
    base = _secret("pool-map", _packed("pool-map", [(_id(n), _box(n)) for n in range(1, 20)])[0])
    base["metadata"]["labels"] = dict(base_labels)
    base["metadata"]["annotations"] = {
        "argocd.argoproj.io/tracking-id": "switch-hosted:/Secret:x/pool-map"
    }
    cluster.admin_put(_path("pool-map"), base)
    kube = operator_kube(cluster)
    entries, read = kube.read_list("pool-map")
    kube.write_list("pool-map", {**entries, _id(100): _box(100)}, read)
    made = cluster.objects[_path("pool-map-1")]["metadata"]
    assert made["labels"] == list_shards.SHARD_LABELS == LIST_LABELS
    assert "annotations" not in made
    assert cluster.policy_refusals == []


# ---- the probes past the last shard are granted, so on a real cluster they see ----


def test_every_reader_is_granted_the_name_past_the_last_and_refuses_a_list_with_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The fake cluster refuses (403) any call the contract doesn't record, as a real cluster's RBAC does. A probe
    past the last shard that isn't granted would read every 403 as "not there" and see nothing. Each reader is
    granted `<list>-16`, so the probe sees a stray shard there and refuses the list."""
    monkeypatch.setattr(list_shards, "BASE_SEAL_BYTES", 66)
    monkeypatch.setattr(list_shards, "SHARD_SEAL_BYTES", 66)
    cluster = FakeCluster.deployed(enforce_policies=False)
    _lay_in(cluster, "box-owners", [{_box(n): f"k1-{n:016x}"} for n in range(16)])
    cluster.admin_put(
        _path("box-owners-16"), _secret("box-owners-16", {_box(99): "k1-0000000000000099"})
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(list_shards.ListGap):
            reaper_kube(cluster).read_list("box-owners")
        with pytest.raises(list_shards.ListGap):
            _egress(cluster).box_owners()
        with pytest.raises(list_shards.ListGap):
            operator_kube(cluster).read_list("box-owners")
    assert "box-owners-16 exists, past the last shard" in caplog.text
    assert cluster.contract_refusals == []


def test_the_egress_probe_past_the_last_login_shard_is_granted() -> None:
    cluster = FakeCluster.deployed(enforce_policies=False)
    egress = _egress(cluster)
    egress.passwd_shard_or_none(PASSWD_SHARDS)  # not there: a 404, never a refusal
    assert cluster.contract_refusals == []
    with pytest.raises(HTTPError) as refused:  # a name nobody is granted is refused, as RBAC would
        egress._secret_data("egress-proxy", f"squid-passwd-{PASSWD_SHARDS + 1}")
    assert refused.value.code == 403 and cluster.contract_refusals != []
