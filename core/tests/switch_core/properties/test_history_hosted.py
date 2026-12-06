"""The history checks in `properties/history/hosted.py`: a consistent end state passes them, and each fails on the
same state with one bug planted. The cluster half is read through `read_cluster`, from what `kubectl get
namespaces,secrets,networkpolicies -A -o json` prints, so the parsing is checked too."""

from __future__ import annotations

import base64
import copy
import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind

_PATH = Path(__file__).parents[4] / "properties" / "history" / "hosted.py"
_SPEC = importlib.util.spec_from_file_location("history_hosted", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
history_hosted = importlib.util.module_from_spec(_SPEC)
sys.modules["history_hosted"] = history_hosted
_SPEC.loader.exec_module(history_hosted)

KEY = KeyedIdKey(b"k" * 32, "k1")
ADA, BOB = "user-ada", "user-bob"
WS_A, WS_B = "ws-a", "ws-b"
BOX_ADA = "agents-box-k1-00000000000000a1"
BOX_BOB = "agents-box-k1-00000000000000b1"
POOL = "agents-box-k1-00000000000000c1"
RETIRED = "agents-box-k1-00000000000000d1"


def _owner(user_id: str) -> str:
    return KEY.keyed_id(KeyedIdKind.USER, user_id)


def _secret(namespace: str, name: str, data: dict[str, str]) -> dict[str, Any]:
    return {
        "kind": "Secret",
        "metadata": {"namespace": namespace, "name": name},
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
    }


def _box(namespace: str, machine: str | None, *, owned: bool) -> list[dict[str, Any]]:
    """A box namespace as the operator leaves it: bound (a code, a login, its way out) or a pool box (none)."""
    annotations = {"switch.dev/machine-id": machine} if machine else {}
    items: list[dict[str, Any]] = [
        {
            "kind": "Namespace",
            "metadata": {"name": namespace, "annotations": annotations},
        },
        _secret(namespace, "switch-enrol", {"code": "a-code"} if owned else {}),
        _secret(
            namespace,
            "switch-proxy-login",
            {"https_proxy": "http://u:p@proxy:3128"} if owned else {},
        ),
        {
            "kind": "NetworkPolicy",
            "metadata": {"namespace": namespace, "name": "default-deny"},
        },
    ]
    if owned:
        items.append(
            {
                "kind": "NetworkPolicy",
                "metadata": {"namespace": namespace, "name": "agent-egress"},
            }
        )
    return items


def _cluster() -> dict[str, Any]:
    return {
        "items": [
            _secret(
                "switch-hosted",
                "box-map",
                {"m-ada": BOX_ADA, "m-bob": BOX_BOB, "m-old": RETIRED},
            ),
            _secret(
                "switch-hosted",
                "box-owners",
                {BOX_ADA: _owner(ADA), BOX_BOB: _owner(BOB)},
            ),
            _secret("switch-hosted", "box-removals", {RETIRED: "m-old"}),
            *_box(BOX_ADA, "m-ada", owned=True),
            *_box(BOX_BOB, "m-bob", owned=True),
            *_box(POOL, None, owned=False),
            {"kind": "Namespace", "metadata": {"name": "switch-hosted"}},
        ]
    }


def _history(cluster: dict[str, Any]) -> Any:
    history = history_hosted.History(owner_of=_owner)
    history_hosted.read_cluster(cluster, history)
    Machine, Controller = history_hosted.Machine, history_hosted.Controller
    history.machines = {
        "m-ada": Machine("m-ada", ADA, WS_A, "ready", "running"),
        "m-bob": Machine("m-bob", BOB, WS_B, "ready", "running"),
        "m-old": Machine("m-old", ADA, WS_B, "deleted", "deleted"),
    }
    history.pool_namespaces = {"pool-1": POOL, "pool-0": BOX_ADA}
    history.controllers = [
        Controller("m-ada", WS_A, ADA, "c-ada", ADA, WS_A),
        Controller("m-bob", WS_B, BOB, "c-bob", BOB, WS_B),
    ]
    history.asks = [("m-ada", _owner(ADA)), ("m-bob", _owner(BOB))]
    return history


def _secret_in(cluster: dict[str, Any], namespace: str, name: str) -> dict[str, Any]:
    return next(
        i
        for i in cluster["items"]
        if i["kind"] == "Secret"
        and i["metadata"] == {"namespace": namespace, "name": name}
    )


def _set(
    cluster: dict[str, Any], namespace: str, name: str, key: str, value: str
) -> None:
    _secret_in(cluster, namespace, name)["data"][key] = base64.b64encode(
        value.encode()
    ).decode()


def _plant_cluster(change: Callable[[dict[str, Any]], None]) -> Callable[[], Any]:
    def build() -> Any:
        cluster = copy.deepcopy(_cluster())
        change(cluster)
        return _history(cluster)

    return build


def _plant_core(change: Callable[[Any], None]) -> Callable[[], Any]:
    def build() -> Any:
        history = _history(_cluster())
        change(history)
        return history

    return build


def _second_live_box(h: Any) -> None:
    h.machines["m-ada2"] = history_hosted.Machine(
        "m-ada2", ADA, WS_A, "provisioning", "running"
    )


def _other_owner(h: Any) -> None:
    h.controllers[0] = history_hosted.Controller("m-ada", WS_A, ADA, "c-ada", BOB, WS_A)


def _other_workspace(h: Any) -> None:
    h.controllers[0] = history_hosted.Controller("m-ada", WS_B, ADA, "c-ada", ADA, WS_B)


def _pool_box_shared(h: Any) -> None:
    h.pool_namespaces["pool-2"] = POOL


def _ask_names_bob(h: Any) -> None:
    h.asks.append(("m-ada", _owner(BOB)))


PLANTED = {
    "two live boxes for one person in one workspace": (
        "hosted.one-live-box",
        _plant_core(_second_live_box),
    ),
    "a namespace mapped to two machines": (
        "hosted.one-live-box",
        _plant_cluster(
            lambda c: _set(c, "switch-hosted", "box-map", "m-ada2", BOX_ADA)
        ),
    ),
    "a retired name given to another box": (
        "hosted.one-live-box",
        _plant_cluster(lambda c: _set(c, "switch-hosted", "box-map", "m-new", RETIRED)),
    ),
    "one namespace for two pool boxes": (
        "hosted.one-live-box",
        _plant_core(_pool_box_shared),
    ),
    "a live box naming another owner": (
        "hosted.box-serves-its-owner",
        _plant_cluster(
            lambda c: _set(c, "switch-hosted", "box-owners", BOX_ADA, _owner(BOB))
        ),
    ),
    "a pool box with a proxy login": (
        "hosted.box-serves-its-owner",
        _plant_cluster(
            lambda c: _set(
                c, POOL, "switch-proxy-login", "https_proxy", "http://u:p@proxy:3128"
            )
        ),
    ),
    "a pool box with a code": (
        "hosted.box-serves-its-owner",
        _plant_cluster(lambda c: _set(c, POOL, "switch-enrol", "code", "a-code")),
    ),
    "a code before the owner is recorded": (
        "hosted.box-serves-its-owner",
        _plant_cluster(
            lambda c: _secret_in(c, "switch-hosted", "box-owners")["data"].pop(BOX_BOB)
        ),
    ),
    "a controller of another person": (
        "hosted.box-serves-its-owner",
        _plant_core(_other_owner),
    ),
    "a controller for another workspace": (
        "hosted.box-serves-its-owner",
        _plant_core(_other_workspace),
    ),
    "a box asked for naming another person": (
        "hosted.box-serves-its-owner",
        _plant_core(_ask_names_bob),
    ),
}


def test_a_consistent_end_state_passes() -> None:
    assert history_hosted.violations(_history(_cluster())) == []


@pytest.mark.parametrize("planted", sorted(PLANTED))
def test_each_check_fails_on_its_bug(planted: str) -> None:
    property_id, build = PLANTED[planted]
    found = history_hosted.violations(build())
    assert found, f"{planted}: nothing found"
    assert all(line.startswith(f"{property_id}: ") for line in found), found


def test_no_secret_value_reaches_a_violation() -> None:
    cluster = copy.deepcopy(_cluster())
    _set(cluster, POOL, "switch-enrol", "code", "a-secret-code")
    _set(
        cluster,
        POOL,
        "switch-proxy-login",
        "https_proxy",
        "http://u:a-secret-password@proxy:3128",
    )
    found = "\n".join(history_hosted.violations(_history(cluster)))
    assert found and "a-secret" not in found
