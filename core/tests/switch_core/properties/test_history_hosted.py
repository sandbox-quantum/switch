"""The history checks in `properties/history/hosted.py`: a consistent end state passes them, and each fails on the
same state with one bug planted (a bug may break another property too: a deleted box is also missing). The cluster half is read through `read_cluster`, from what `kubectl get
namespaces,secrets,networkpolicies -A -o json` prints, and the box writes through `read_audit`, from audit events as
the API server logs them, so the parsing is checked too."""

from __future__ import annotations

import base64
import copy
import importlib.util
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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
ADA, BOB, CAROL = "user-ada", "user-bob", "user-carol"
WS_A, WS_B = "ws-a", "ws-b"
BOX_ADA = "agents-box-k1-00000000000000a1"
BOX_BOB = "agents-box-k1-00000000000000b1"
POOL = "agents-box-k1-00000000000000c1"
RETIRED = "agents-box-k1-00000000000000d1"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
EARLIER = NOW - timedelta(minutes=30)
JUST_NOW = NOW - timedelta(seconds=30)
OLD_IMAGE = "lane.registry/stub@sha256:" + "a" * 64
NEW_IMAGE = "lane.registry/stub@sha256:" + "b" * 64
OPERATOR = "system:serviceaccount:switch-hosted:switch-hosted-provisioner"
SCALER = "system:serviceaccount:switch-hosted:switch-hosted-controller"
# A critical update published a day before its deadline, which falls 20 minutes before NOW.
DEADLINE = NOW - timedelta(minutes=20)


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


def _ask(
    ask_id: str,
    machine: str,
    user: str | None,
    kind: str | None,
    *,
    at: datetime = EARLIER,
    decided: bool = True,
) -> Any:
    return history_hosted.Ask(
        ask_id, machine, None if user is None else _owner(user), kind, at, decided
    )


def _machine(
    machine_id: str,
    owner: str,
    tenant: str,
    state: str,
    desired: str,
    at: datetime = EARLIER,
) -> Any:
    return history_hosted.Machine(machine_id, owner, tenant, state, desired, at, at)


def _audit_event(
    namespace: str,
    revision: int,
    verb: str,
    user: str,
    *,
    replicas: int,
    image: str | None,
    code: int = 200,
) -> dict[str, Any]:
    """An audit event as the API server logs a write to a box's StatefulSet (`image`) or its scale (None)."""
    if image is None:
        # As the API server answers it: a Scale at zero replicas has no `spec.replicas`.
        answer: dict[str, Any] = {
            "kind": "Scale",
            "spec": {"replicas": replicas} if replicas else {},
        }
    else:
        answer = {
            "kind": "StatefulSet",
            "spec": {
                "replicas": replicas,
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "controller", "image": image},
                            {"name": "agents", "image": image},
                        ]
                    }
                },
            },
        }
    answer["metadata"] = {
        "name": "box",
        "namespace": namespace,
        "resourceVersion": str(revision),
    }
    return {
        "kind": "Event",
        "stage": "ResponseComplete",
        "verb": verb,
        "user": {"username": user},
        "objectRef": {
            "resource": "statefulsets",
            "subresource": "scale" if image is None else None,
            "namespace": namespace,
            "name": "box",
            "apiGroup": "apps",
        },
        "responseStatus": {"code": code},
        "responseObject": answer,
        "stageTimestamp": (EARLIER + timedelta(seconds=revision)).isoformat(),
    }


def _audit() -> list[dict[str, Any]]:
    """Ada's box made, woken, put to sleep, moved to the new image asleep and woken on it; Bob's made and woken."""
    return [
        _audit_event(BOX_ADA, 100, "create", OPERATOR, replicas=0, image=OLD_IMAGE),
        _audit_event(BOX_ADA, 110, "patch", SCALER, replicas=1, image=None),
        _audit_event(BOX_BOB, 115, "create", OPERATOR, replicas=0, image=OLD_IMAGE),
        _audit_event(BOX_BOB, 118, "patch", SCALER, replicas=1, image=None),
        _audit_event(BOX_ADA, 120, "patch", SCALER, replicas=0, image=None),
        _audit_event(BOX_ADA, 130, "patch", OPERATOR, replicas=0, image=NEW_IMAGE),
        # Refused: Ada's box was woken between the operator's read and its write.
        _audit_event(
            BOX_ADA, 135, "patch", OPERATOR, replicas=1, image=NEW_IMAGE, code=409
        ),
        _audit_event(BOX_ADA, 140, "patch", SCALER, replicas=1, image=None),
    ]


def _history(cluster: dict[str, Any], audit: list[dict[str, Any]] | None = None) -> Any:
    history = history_hosted.History(
        owner_of=_owner, now=NOW, settle_limit=timedelta(minutes=10)
    )
    history_hosted.read_cluster(cluster, history)
    # Out of order, as rotated files may be read: the check orders by revision.
    history_hosted.read_audit(
        [json.dumps(e) for e in reversed(_audit() if audit is None else audit)], history
    )
    PoolBox, Controller = history_hosted.PoolBox, history_hosted.Controller
    history.machines = {
        "m-ada": _machine("m-ada", ADA, WS_A, "ready", "running"),
        "m-bob": _machine("m-bob", BOB, WS_B, "ready", "running"),
        "m-old": _machine("m-old", ADA, WS_B, "deleted", "deleted"),
    }
    history.pool = {
        "pool-1": PoolBox("pool-1", "waiting", POOL, EARLIER),
        "pool-0": PoolBox("pool-0", "claimed", BOX_ADA, EARLIER),
    }
    history.controllers = [
        Controller("m-ada", WS_A, ADA, "c-ada", ADA, WS_A),
        Controller("m-bob", WS_B, BOB, "c-bob", BOB, WS_B),
    ]
    history.asks = [_ask("a1", "m-ada", ADA, None), _ask("a2", "m-bob", BOB, "bind")]
    # Carol deleted her account before the run's end: her rows are gone, her controller revoked.
    history.deletions = [
        history_hosted.Deletion(CAROL, EARLIER + timedelta(minutes=5), True)
    ]
    history.asks.append(_ask("a3", "m-carol", CAROL, None))
    history.owned_controllers = [history_hosted.OwnedController("c-carol", CAROL, True)]
    # Bob's box held a turn through the deadline; Core stopped Ada's idle box for the update, and Bob's once the
    # turn was over.
    Turn, UpdateStop = history_hosted.Turn, history_hosted.UpdateStop
    history.turns = [
        Turn("m-bob", DEADLINE - timedelta(minutes=5), DEADLINE + timedelta(minutes=8))
    ]
    history.update_stops = [
        UpdateStop("m-ada", DEADLINE + timedelta(seconds=15), "critical", DEADLINE),
        UpdateStop("m-bob", DEADLINE + timedelta(minutes=9), "critical", DEADLINE),
    ]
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
    h.machines["m-ada2"] = _machine("m-ada2", ADA, WS_A, "ready", "running")


def _other_owner(h: Any) -> None:
    h.controllers[0] = history_hosted.Controller("m-ada", WS_A, ADA, "c-ada", BOB, WS_A)


def _other_workspace(h: Any) -> None:
    h.controllers[0] = history_hosted.Controller("m-ada", WS_B, ADA, "c-ada", ADA, WS_B)


def _pool_box_shared(h: Any) -> None:
    h.pool["pool-2"] = history_hosted.PoolBox("pool-2", "waiting", POOL, EARLIER)


def _ask_names_bob(h: Any) -> None:
    h.asks.append(_ask("a9", "m-ada", BOB, None))


def _retired_pool_box_owned(h: Any) -> None:
    h.pool["pool-0"] = history_hosted.PoolBox("pool-0", "retiring", BOX_ADA, JUST_NOW)


def _gone_pool_box_there(h: Any) -> None:
    h.pool["pool-1"] = history_hosted.PoolBox("pool-1", "gone", POOL, EARLIER)


def _ask_after_deletion(h: Any) -> None:
    h.asks.append(_ask("a4", "m-carol2", CAROL, None, at=NOW - timedelta(minutes=1)))


def _machine_after_deletion(h: Any) -> None:
    h.machines["m-carol2"] = _machine(
        "m-carol2", CAROL, WS_A, "deleted", "deleted", at=NOW
    )


def _deleted_owner_live(h: Any) -> None:
    h.machines["m-carol"] = _machine("m-carol", CAROL, WS_A, "ready", "running")


def _controller_not_revoked(h: Any) -> None:
    h.owned_controllers = [history_hosted.OwnedController("c-carol", CAROL, False)]


def _machine_stuck(h: Any) -> None:
    h.machines["m-ada"] = _machine("m-ada", ADA, WS_A, "provisioning", "running")


def _bind_open(h: Any) -> None:
    h.asks.append(_ask("a5", "m-bob", BOB, "bind", decided=False))


def _pool_box_stuck(h: Any) -> None:
    h.pool["pool-3"] = history_hosted.PoolBox("pool-3", "requested", None, EARLIER)


def _plant_audit(change: Callable[[list[dict[str, Any]]], None]) -> Callable[[], Any]:
    def build() -> Any:
        audit = _audit()
        change(audit)
        return _history(_cluster(), audit)

    return build


def _moved_awake(audit: list[dict[str, Any]]) -> None:
    audit.append(
        _audit_event(BOX_BOB, 150, "patch", OPERATOR, replicas=1, image=NEW_IMAGE)
    )


def _moved_and_woken_at_once(audit: list[dict[str, Any]]) -> None:
    audit[5] = _audit_event(
        BOX_ADA, 130, "patch", OPERATOR, replicas=1, image=NEW_IMAGE
    )


def _moved_and_put_to_sleep_at_once(audit: list[dict[str, Any]]) -> None:
    audit.append(
        _audit_event(BOX_BOB, 150, "update", OPERATOR, replicas=0, image=NEW_IMAGE)
    )


def _stopped_mid_turn(h: Any) -> None:
    h.update_stops.append(
        history_hosted.UpdateStop(
            "m-bob", DEADLINE + timedelta(minutes=2), "critical", DEADLINE
        )
    )


def _high_stopped_mid_turn(h: Any) -> None:
    deadline = DEADLINE - timedelta(hours=1)
    h.update_stops.append(
        history_hosted.UpdateStop(
            "m-bob", DEADLINE + timedelta(minutes=7), "high", deadline
        )
    )


def _namespace(cluster: dict[str, Any], name: str) -> dict[str, Any]:
    return next(
        i
        for i in cluster["items"]
        if i["kind"] == "Namespace" and i["metadata"]["name"] == name
    )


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
    "an owned box deleted without being listed for removal": (
        "hosted.reaper-spares-owned",
        _plant_cluster(lambda c: c["items"].remove(_namespace(c, BOX_BOB))),
    ),
    "a live machine's box being deleted": (
        "hosted.reaper-spares-owned",
        _plant_cluster(
            lambda c: _namespace(c, BOX_BOB)["metadata"].__setitem__(
                "deletionTimestamp", "2026-12-06T11:59:00Z"
            )
        ),
    ),
    "a retired pool box with an owner": (
        "hosted.reaper-spares-owned",
        _plant_core(_retired_pool_box_owned),
    ),
    "a pool box counted gone that is there": (
        "hosted.reaper-spares-owned",
        _plant_core(_gone_pool_box_there),
    ),
    "a box asked for after the deletion began": (
        "hosted.deleted-account-leaves-no-box",
        _plant_core(_ask_after_deletion),
    ),
    "a machine made after the deletion began": (
        "hosted.deleted-account-leaves-no-box",
        _plant_core(_machine_after_deletion),
    ),
    "a deleted account's machine still live": (
        "hosted.deleted-account-leaves-no-box",
        _plant_core(_deleted_owner_live),
    ),
    "a deleted account's controller not revoked": (
        "hosted.deleted-account-leaves-no-box",
        _plant_core(_controller_not_revoked),
    ),
    "a machine left provisioning": (
        "hosted.claim-settles",
        _plant_core(_machine_stuck),
    ),
    "a bind left open": ("hosted.claim-settles", _plant_core(_bind_open)),
    "a pool box left asked for": ("hosted.claim-settles", _plant_core(_pool_box_stuck)),
    "an awake box's image changed": (
        "hosted.rollout-spares-running",
        _plant_audit(_moved_awake),
    ),
    "a box moved and woken in one write": (
        "hosted.rollout-spares-running",
        _plant_audit(_moved_and_woken_at_once),
    ),
    "an awake box moved and put to sleep in one write": (
        "hosted.rollout-spares-running",
        _plant_audit(_moved_and_put_to_sleep_at_once),
    ),
    "a box stopped for a critical update mid-turn before the cut-in": (
        "hosted.rollout-spares-running",
        _plant_core(_stopped_mid_turn),
    ),
    "a box stopped for a high update mid-turn": (
        "hosted.rollout-spares-running",
        _plant_core(_high_stopped_mid_turn),
    ),
}


def test_a_consistent_end_state_passes() -> None:
    assert history_hosted.violations(_history(_cluster())) == []


@pytest.mark.parametrize("planted", sorted(PLANTED))
def test_each_check_fails_on_its_bug(planted: str) -> None:
    property_id, build = PLANTED[planted]
    found = history_hosted.violations(build())
    assert found, f"{planted}: nothing found"
    assert any(line.startswith(f"{property_id}: ") for line in found), found


def test_what_is_still_under_way_is_not_waiting_forever() -> None:
    history = _history(_cluster())
    history.machines["m-ada"] = _machine(
        "m-ada", ADA, WS_A, "provisioning", "running", at=JUST_NOW
    )
    history.asks.append(_ask("a6", "m-bob", BOB, "bind", at=JUST_NOW, decided=False))
    assert history_hosted.violations(history) == []


def test_a_critical_update_may_cut_into_a_turn_once_past_its_cut_in() -> None:
    history = _history(_cluster())
    history.update_stops.append(
        history_hosted.UpdateStop(
            "m-bob", DEADLINE + timedelta(minutes=15), "critical", DEADLINE
        )
    )
    assert history_hosted.violations(history) == []


def test_a_box_first_seen_without_its_creation_is_not_judged() -> None:
    """A log that starts after a box was made: its first write is where the check starts from, not a change."""
    audit = [e for e in _audit() if e["verb"] != "create"]
    assert history_hosted.violations(_history(_cluster(), audit)) == []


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
