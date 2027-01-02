"""The remover (`remover.py`): deletes a retired box's namespace only when the cluster and Core both back it."""

from __future__ import annotations

import base64
import io
import logging
from typing import Any
from urllib.error import HTTPError, URLError

import pytest
from fake_cluster import one_shard

from switch_hosted_controller.list_shards import ShardedList
from switch_hosted_controller.remover import remove_once

M1 = "11111111-1111-4111-8111-111111111111"
M2 = "22222222-2222-4222-8222-222222222222"
NS1 = "agents-box-k1-00000000000000a1"
NS2 = "agents-user-k1-00000000000000b2"


def _ns(machine: str, terminating: bool = False) -> dict[str, Any]:
    meta: dict[str, Any] = {"annotations": {"switch.dev/machine-id": machine}}
    if terminating:
        meta["deletionTimestamp"] = "2026-11-25T00:00:00Z"
    return {"metadata": meta, "status": {"phase": "Terminating" if terminating else "Active"}}


class Core:
    def __init__(self, removable: bool | Exception = True, listed_error: Exception | None = None):
        self._removable, self._listed_error = removable, listed_error
        self.asked: list[tuple[str, str]] = []
        self.reports: list[list[dict[str, str]]] = []

    def removable(self, machine_id: str, namespace: str) -> bool:
        self.asked.append((machine_id, namespace))
        if isinstance(self._removable, Exception):
            raise self._removable
        return self._removable

    def listed(self, entries: list[dict[str, str]]) -> None:
        self.reports.append(entries)
        if self._listed_error:
            raise self._listed_error


class Kube:
    def __init__(self, removals: Any, namespaces: dict[str, dict[str, Any]]):
        self._removals, self.namespaces = removals, namespaces
        self.deleted: list[str] = []

    def removals(self) -> ShardedList:
        if isinstance(self._removals, Exception):
            raise self._removals
        return one_shard("box-removals", self._removals)

    def get_namespace(self, name: str) -> dict[str, Any] | None:
        return self.namespaces.get(name)

    def delete_namespace(self, name: str) -> None:
        self.deleted.append(name)


def test_a_listed_box_backed_by_the_cluster_and_core_is_deleted():
    kube, core = Kube({NS1: M1}, {NS1: _ns(M1)}), Core()
    assert remove_once(core, kube)["deleted"] == 1
    assert kube.deleted == [NS1] and core.asked == [(M1, NS1)]
    assert core.reports == [[{"namespace": NS1, "machine_id": M1}]]


def test_a_namespace_of_another_machine_is_never_deleted_and_core_is_not_asked(caplog):
    kube, core = Kube({NS1: M1}, {NS1: _ns(M2)}), Core()
    with caplog.at_level(logging.ERROR):
        counts = remove_once(core, kube)
    assert counts["refused"] == 1 and kube.deleted == [] and core.asked == []
    assert "belongs to another machine" in caplog.text


def test_core_not_backing_a_removal_means_no_delete(caplog):
    kube, core = Kube({NS1: M1}, {NS1: _ns(M1)}), Core(removable=False)
    with caplog.at_level(logging.ERROR):
        assert remove_once(core, kube)["refused"] == 1
    assert kube.deleted == [] and "does not back" in caplog.text


def test_a_box_already_gone_or_going_is_left_alone_without_asking_core():
    kube = Kube({NS1: M1, NS2: M2}, {NS2: _ns(M2, terminating=True)})
    core = Core()
    counts = remove_once(core, kube)
    assert counts["gone"] == 1 and counts["waiting"] == 1
    assert kube.deleted == [] and core.asked == []


@pytest.mark.parametrize(
    "entry", [{"kube-system": M1}, {NS1: "not-a-machine"}, {"agents-box-k1-zz": M1}]
)
def test_an_entry_out_of_form_is_never_deleted(entry, caplog):
    kube, core = Kube(entry, {name: _ns(M1) for name in entry}), Core()
    with caplog.at_level(logging.ERROR):
        assert remove_once(core, kube)["refused"] == 1
    assert kube.deleted == [] and core.asked == []


def test_a_list_that_cant_be_read_deletes_nothing():
    kube, core = Kube(OSError(), {NS1: _ns(M1)}), Core()
    with pytest.raises(OSError):
        remove_once(core, kube)
    assert kube.deleted == [] and core.asked == []


def test_a_failed_report_or_one_failing_box_doesnt_stop_the_others():
    class FlakyCore(Core):
        def removable(self, machine_id: str, namespace: str) -> bool:
            if namespace == NS1:
                raise TimeoutError()
            return super().removable(machine_id, namespace)

    kube = Kube({NS1: M1, NS2: M2}, {NS1: _ns(M1), NS2: _ns(M2)})
    counts = remove_once(FlakyCore(listed_error=HTTPError("u", 500, "x", None, None)), kube)  # type: ignore[arg-type]
    assert counts["failed"] == 1 and counts["deleted"] == 1 and kube.deleted == [NS2]


def _paging(caplog) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and r.getMessage().startswith("Remover ALERT")
    ]


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_report_core_refuses_pages_at_once(status, caplog):
    """Past Core's cap on the report (422, 413) or refused outright, the next pass sends the same and is refused the
    same: that pages on the first pass, and deleting goes on under each entry's own check."""
    kube = Kube({NS1: M1}, {NS1: _ns(M1)})
    with caplog.at_level(logging.WARNING):
        counts = remove_once(Core(listed_error=HTTPError("u", status, "x", None, None)), kube)  # type: ignore[arg-type]
    (alert,) = _paging(caplog)
    assert "not reported to Core" in alert and str(status) in alert
    assert counts["deleted"] == 1 and kube.deleted == [NS1]


@pytest.mark.parametrize(
    "error",
    [
        URLError("refused"),
        TimeoutError(),
        HTTPError("u", 503, "x", None, None),
        HTTPError("u", 429, "x", None, None),
    ],  # type: ignore[arg-type]
)
def test_a_report_failing_while_core_restarts_warns_then_pages_after_three_passes(error, caplog):
    """A Core restart fails a call or two: a warning, as on main, and a page only once it has failed three passes
    in a row. A pass that reports resets it."""
    from switch_hosted_controller.remover import UnreportedRemovals

    kube = Kube({NS1: M1}, {NS1: _ns(M1)})
    unreported = UnreportedRemovals(lambda: 0.0)
    failing = Core(listed_error=error)
    with caplog.at_level(logging.WARNING):
        remove_once(failing, kube, unreported)
        remove_once(failing, kube, unreported)
        assert _paging(caplog) == []
        assert sum("not reported to Core" in r.getMessage() for r in caplog.records) == 2
        remove_once(Core(), kube, unreported)  # Core back: reported
        remove_once(failing, kube, unreported)
        remove_once(failing, kube, unreported)
        assert _paging(caplog) == []
        remove_once(failing, kube, unreported)
    (alert,) = _paging(caplog)
    assert "Failed 3 pass(es) in a row" in alert


def test_a_report_failing_for_ten_minutes_pages_however_few_the_passes():
    from switch_hosted_controller.remover import UnreportedRemovals

    now = {"t": 0.0}
    unreported = UnreportedRemovals(lambda: now["t"])
    kube = Kube({NS1: M1}, {NS1: _ns(M1)})
    failing = Core(listed_error=URLError("down"))
    remove_once(failing, kube, unreported)
    now["t"] = 600.0
    logs = logging.getLogger("switch_hosted_controller.remover")
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logs.addHandler(handler)
    try:
        remove_once(failing, kube, unreported)
    finally:
        logs.removeHandler(handler)
    assert any(r.levelno == logging.ERROR and "Remover ALERT" in r.getMessage() for r in records)


# ---- the clients ----


def test_the_core_client_asks_by_machine_and_namespace_and_reports_the_list(tmp_path):
    from switch_hosted_controller import remover_main

    token = tmp_path / "token"
    token.write_text("r" * 40)
    api = remover_main.RemoverCoreApi("https://core.example.invalid", token)
    calls: list[tuple[str, str, Any]] = []
    api._call = lambda method, path, body=None: (
        calls.append((method, path, body)),
        {"removable": True},
    )[1]  # type: ignore[method-assign]
    assert api.removable(M1, NS1) is True
    api.listed([{"namespace": NS1, "machine_id": M1}])
    assert calls[0][:2] == ("GET", f"/removals/{M1}?namespace={NS1}")
    assert calls[1] == (
        "POST",
        "/removals/listed",
        {"entries": [{"namespace": NS1, "machine_id": M1}]},
    )
    with pytest.raises(ValueError):
        api.removable(M1, "kube-system")


def test_the_kube_client_touches_only_box_namespaces_and_reads_the_list_by_name():
    from switch_hosted_controller import remover_main

    api = object.__new__(remover_main.RemoverKubeApi)
    calls: list[tuple[str, str]] = []

    def refused() -> HTTPError:  # today's cluster: no account may read a list's shards
        return HTTPError("u", 403, "x", None, io.BytesIO(b"{}"))  # type: ignore[arg-type]

    answers: list[Any] = [
        {"data": {NS1: base64.b64encode(M1.encode()).decode()}},
        refused(),
        HTTPError("u", 404, "x", None, io.BytesIO(b"{}")),  # type: ignore[arg-type]
    ]

    def call(method: str, path: str) -> Any:
        calls.append((method, path))
        answer = answers.pop(0) if answers else {}
        if isinstance(answer, Exception):
            raise answer
        return answer

    api._call = call  # type: ignore[method-assign]
    assert api.removals().entries == {NS1: M1}
    assert api.removals().entries == {}  # not made yet
    api.delete_namespace(NS1)
    assert calls == [
        ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-removals"),
        ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-removals-1"),
        ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-removals"),
        ("DELETE", f"/api/v1/namespaces/{NS1}"),
    ]
    for bad in ("kube-system", "switch-hosted", "agents-user-ada"):
        with pytest.raises(ValueError):
            api.delete_namespace(bad)


# ---- its account and the cluster's rule ----


@pytest.mark.parametrize("status", [403, 500])
def test_the_kube_client_raises_on_a_removals_read_it_cant_trust(status):
    """Only a list not made yet (404) reads as empty. Any other error raises, so the pass fails loudly (logged as a
    failed pass) and nothing is deleted, rather than quietly working from an empty list."""
    from switch_hosted_controller import remover_main

    api = object.__new__(remover_main.RemoverKubeApi)

    def call(method: str, path: str) -> Any:
        raise HTTPError("u", status, "x", None, io.BytesIO(b"{}"))  # type: ignore[arg-type]

    api._call = call  # type: ignore[method-assign]
    with pytest.raises(HTTPError):
        api.removals()
