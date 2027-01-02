"""Automated box removal, Core's half: the provisioner claims a box named for
removal and confirms it gone; the remover checks with Core before every delete
and reports the `box-removals` entries it reads. Each route on its one bearer.
Against Postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import CloudMachine, HostedMigration, ServerAuditEvent
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineStore,
    _box_removal_entry,
    box_deleted,
    lock_claims,
)
from switch_core.gateway.hosted_provisioner import MAX_REPORTED_BOXES
from switch_core.visibility.alerts import Condition, open_alerts
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import (
    box_namespace_for,
    claim_provision,
    namespace_for,
    removal_pending,
)
from switch_core.visibility.box_removal import (
    named_box_ids,
    removal_namespace,
    removal_state,
    stuck_removals,
)
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.switch_core.gateway.test_hosted_controller import TOKEN
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    KEY,
    PROVISIONER,
    _ask,
    _bearer,
    _owner_and_machine,
    provisioner_app,
)

REAPER = "SYNTHETIC-REMOVAL-REAPER-CREDENTIAL-0123456789"
REMOVER = "SYNTHETIC-REMOVAL-REMOVER-CREDENTIAL-012345678"
OPERATOR = "SYNTHETIC-REMOVAL-OPERATOR-CREDENTIAL-012345678"


@pytest.fixture(autouse=True)
def _fresh_refusal_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests send many refused bearers on purpose: each gets its own
    refusal budget, so none is locked out, and none spends another's."""
    from switch_core.bridges.agent import refusals

    monkeypatch.setattr(refusals, "_DEFAULT", None)


@pytest.fixture
def app(provisioner_app):  # noqa: F811
    provisioner_app.settings.reaper_token = SecretStr(REAPER)
    provisioner_app.settings.remover_token = SecretStr(REMOVER)
    provisioner_app.settings.operator_token = SecretStr(OPERATOR)
    return provisioner_app


def _person_keyed(app) -> str:
    return namespace_for(KEY.keyed_id(KeyedIdKind.USER, app.owner.id))


async def _delete(app, machine_id: str | None = None) -> None:
    """The machine wanted deleted and its box scaled to 0: `box_deleted` names
    it for removal, as in production."""
    async with app.factory() as session:
        machine = await CloudMachineStore().locked(
            session, machine_id or app.machine_id
        )
        assert machine is not None
        machine.desired_state = "deleted"
        await box_deleted(session, machine, datetime.now(UTC))
        await session.commit()


async def _claim(app) -> dict:
    answer = await app.client.post(
        "/hosted-provisioner/removals/claim", headers=_bearer(PROVISIONER)
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


async def _check(app, namespace: str, machine_id: str | None = None):
    return await app.client.get(
        f"/hosted-provisioner/removals/{machine_id or app.machine_id}",
        params={"namespace": namespace},
        headers=_bearer(REMOVER),
    )


async def _gone(app, token: str, machine_id: str | None = None):
    return await app.client.post(
        f"/hosted-provisioner/removals/{machine_id or app.machine_id}/gone",
        headers=_bearer(PROVISIONER),
        json={"claim_token": token},
    )


async def _removed(app) -> list[ServerAuditEvent]:
    async with app.factory() as session:
        rows = await session.scalars(
            select(ServerAuditEvent)
            .where(ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_REMOVED)
            .order_by(ServerAuditEvent.occurred_at, ServerAuditEvent.id)
        )
        return list(rows)


async def _alerted(app) -> set[str]:
    async with app.factory() as session:
        alerts = await open_alerts(session, (Condition.BOX_REMOVAL_UNJUSTIFIED,))
    return {alert.target_id for alert in alerts}


async def _revive(app):
    async with app.factory() as session:
        await lock_claims(session)

        async def revoke(*_args: object) -> None:
            return None

        claimed = await CloudMachineStore().claim(
            session,
            app.factory,
            owner_id=app.owner.id,
            capacity=5,
            now=datetime.now(UTC),
            revoke=revoke,  # type: ignore[arg-type]
            per_workspace=0,
            per_person=0,
            pool_pick=None,
        )
        await session.commit()
        return claimed.machine


# ── the loop ──


async def test_a_deleted_box_is_claimed_checked_and_confirmed_gone(app) -> None:
    await _delete(app)
    claimed = await _claim(app)
    assert claimed["machine_id"] == app.machine_id
    assert claimed["namespace"] == _person_keyed(app)
    assert claimed["box_keyed_id"] == KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)
    # Nothing else to claim while the lease runs.
    again = await app.client.post(
        "/hosted-provisioner/removals/claim", headers=_bearer(PROVISIONER)
    )
    assert again.status_code == 204

    check = await _check(app, claimed["namespace"])
    assert check.status_code == 200, check.text
    assert check.json() == {"removable": True, "state": "claimed"}

    gone = await _gone(app, claimed["claim_token"])
    assert gone.status_code == 204, gone.text
    [removed] = await _removed(app)
    assert removed.details["namespace"] == claimed["namespace"]
    assert removed.details["machine_id"] == app.machine_id
    # A repeat is harmless, and nothing more is claimed or removable.
    assert (await _gone(app, claimed["claim_token"])).status_code == 204
    assert len(await _removed(app)) == 1
    assert (await _check(app, claimed["namespace"])).json() == {
        "removable": False,
        "state": "gone",
    }
    assert await _alerted(app) == set()


async def test_the_recorded_namespace_is_the_one_claimed(app) -> None:
    """A box made with a box-keyed name is removed under that name."""
    await _ask(app.factory, app.machine_id)
    async with app.factory() as session:
        handed = await claim_provision(
            session, datetime.now(UTC), capabilities=frozenset({"box_keyed_names"})
        )
        await session.commit()
    assert handed is not None
    await _delete(app)
    claimed = await _claim(app)
    assert claimed["namespace"] == handed.namespace
    assert claimed["namespace"] == box_namespace_for(
        KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)
    )


async def test_a_lapsed_lease_is_claimed_again_under_the_same_namespace(app) -> None:
    await _delete(app)
    first = await _claim(app)
    async with app.factory() as session:
        rows = await session.scalars(
            select(ServerAuditEvent).where(
                ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_REMOVAL_CLAIMED
            )
        )
        for row in rows:
            row.details = {
                **(row.details or {}),
                "lease_until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            }
        await session.commit()
    second = await _claim(app)
    assert second["namespace"] == first["namespace"]
    assert second["claim_token"] != first["claim_token"]
    # Only the current claim confirms.
    stale = await _gone(app, first["claim_token"])
    assert stale.status_code == 409
    assert (await _gone(app, second["claim_token"])).status_code == 204


async def test_a_slow_removal_confirms_with_its_token_after_the_lease(app) -> None:
    """A removal that outlives its lease, with nobody claiming since, confirms
    with its own token and raises nothing; no claim is handed out while the
    lease is live."""
    await _delete(app)
    claimed = await _claim(app)
    assert claimed["lease_seconds"] == 15 * 60
    # The lease is live: nobody else gets it.
    assert (
        await app.client.post(
            "/hosted-provisioner/removals/claim", headers=_bearer(PROVISIONER)
        )
    ).status_code == 204
    # Past the lease, still nobody has claimed it: the holder's token stands.
    async with app.factory() as session:
        rows = await session.scalars(
            select(ServerAuditEvent).where(
                ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_REMOVAL_CLAIMED
            )
        )
        for row in rows:
            row.details = {
                **(row.details or {}),
                "lease_until": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            }
        await session.commit()
    assert (await _gone(app, claimed["claim_token"])).status_code == 204
    assert len(await _removed(app)) == 1
    assert await _alerted(app) == set()


async def _lapse_leases(app) -> None:
    """Every claim's lease run out, as when the provisioner let a stuck
    removal go and its lease lapsed."""
    async with app.factory() as session:
        rows = await session.scalars(
            select(ServerAuditEvent).where(
                ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_REMOVAL_CLAIMED
            )
        )
        for row in rows:
            row.details = {
                **(row.details or {}),
                "lease_until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            }
        await session.commit()


async def test_a_removal_claimed_before_waits_behind_those_never_claimed(app) -> None:
    """The provisioner lets go of a removal stuck on the cluster. Once its
    lease lapses, Core offers the removals nobody has claimed first, then the
    least recently claimed: the stuck one never holds up the others."""
    _, second = await _owner_and_machine(app.factory, email="second@example.com")
    _, third = await _owner_and_machine(app.factory, email="third@example.com")
    await _delete(app)
    await _delete(app, second)
    await _delete(app, third)
    stuck = await _claim(app)
    assert stuck["machine_id"] == app.machine_id  # the oldest named first
    await _lapse_leases(app)
    assert (await _claim(app))["machine_id"] == second
    await _lapse_leases(app)
    assert (await _claim(app))["machine_id"] == third
    await _lapse_leases(app)
    # All claimed once: the least recently claimed comes back first.
    again = await _claim(app)
    assert again["machine_id"] == app.machine_id
    assert again["namespace"] == stuck["namespace"]
    await _lapse_leases(app)
    assert (await _claim(app))["machine_id"] == second


# ── the remover's check: never a live box ──


async def test_a_live_box_or_a_wrong_namespace_is_never_removable(app) -> None:
    box = KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)
    live = await _check(app, _person_keyed(app))  # not deleted, never named
    assert live.json() == {"removable": False, "state": "none"}
    assert await _alerted(app) == {box}

    await _delete(app)
    named = await _check(app, _person_keyed(app))  # named, not yet claimed
    assert named.json() == {"removable": False, "state": "pending"}
    claimed = await _claim(app)
    other = box_namespace_for(KEY.keyed_id(KeyedIdKind.BOX, "another-machine"))
    wrong = await _check(app, other)
    assert wrong.json() == {"removable": False, "state": "claimed"}
    assert (await _check(app, claimed["namespace"])).json()["removable"] is True


async def test_a_claimed_removal_is_never_revived_and_a_revived_box_never_claimed(
    app,
) -> None:
    # Revived before any claim: the naming is withdrawn and nothing is claimed.
    await _delete(app)
    revived = await _revive(app)
    assert revived.id == app.machine_id
    async with app.factory() as session:
        assert not await removal_pending(session, app.machine_id)
    assert (
        await app.client.post(
            "/hosted-provisioner/removals/claim", headers=_bearer(PROVISIONER)
        )
    ).status_code == 204
    assert (await _check(app, _person_keyed(app))).json() == {
        "removable": False,
        "state": "cancelled",
    }

    # Deleted again and claimed: the person gets a new machine, not this one.
    await _delete(app)
    await _claim(app)
    fresh = await _revive(app)
    assert fresh.id != app.machine_id
    async with app.factory() as session:
        old = await session.get(CloudMachine, app.machine_id)
    assert old is not None and old.state == "deleted"


async def test_a_confirmation_for_a_machine_not_deleted_is_refused(app) -> None:
    await _delete(app)
    claimed = await _claim(app)
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        machine.state = "queued"  # as if brought back by hand
        await session.commit()
    refused = await _gone(app, claimed["claim_token"])
    assert refused.status_code == 409
    assert await _removed(app) == []
    assert await _alerted(app) == {KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)}


# ── every list entry justified ──


async def test_listed_entries_core_does_not_back_alert(app) -> None:
    await _delete(app)
    claimed = await _claim(app)
    stray = "11111111-2222-3333-4444-555555555555"
    report = await app.client.post(
        "/hosted-provisioner/removals/listed",
        headers=_bearer(REMOVER),
        json={
            "entries": [
                {"namespace": claimed["namespace"], "machine_id": app.machine_id},
                {
                    "namespace": box_namespace_for(
                        KEY.keyed_id(KeyedIdKind.BOX, stray)
                    ),
                    "machine_id": stray,
                },
            ]
        },
    )
    assert report.status_code == 200, report.text
    assert report.json() == {"unjustified": 1, "confirmed_gone": []}
    assert await _alerted(app) == {KEY.keyed_id(KeyedIdKind.BOX, stray)}
    # Still backed once confirmed gone.
    assert (await _gone(app, claimed["claim_token"])).status_code == 204
    again = await app.client.post(
        "/hosted-provisioner/removals/listed",
        headers=_bearer(REMOVER),
        json={
            "entries": [
                {"namespace": claimed["namespace"], "machine_id": app.machine_id}
            ]
        },
    )
    assert again.json() == {"unjustified": 0, "confirmed_gone": [claimed["namespace"]]}


# ── a retired person-keyed name is never issued again ──


async def test_a_retired_person_keyed_name_is_never_issued_again(app) -> None:
    await _delete(app)
    await _claim(app)
    fresh = await _revive(app)  # the person's next machine: a new id
    await _ask(app.factory, fresh.id)
    async with app.factory() as session:
        # An operator that can't make box-keyed names is handed nothing.
        nothing = await claim_provision(session, datetime.now(UTC))
        await session.commit()
    assert nothing is None
    async with app.factory() as session:
        handed = await claim_provision(
            session, datetime.now(UTC), capabilities=frozenset({"box_keyed_names"})
        )
        await session.commit()
    assert handed is not None and handed.machine_id == fresh.id
    assert handed.namespace == box_namespace_for(
        KEY.keyed_id(KeyedIdKind.BOX, fresh.id)
    )
    assert handed.namespace != _person_keyed(app)


# ── stuck removals ──


async def test_a_removal_pending_over_an_hour_is_stuck_until_confirmed(app) -> None:
    await _delete(app)
    async with app.factory() as session:
        assert await stuck_removals(session, datetime.now(UTC)) == []
        # Nobody waits on it: not yet stuck at the shorter bound.
        soon = datetime.now(UTC) + timedelta(minutes=30)
        assert await stuck_removals(session, soon) == []
        later = datetime.now(UTC) + timedelta(hours=1, minutes=1)
        assert await stuck_removals(session, later) == [app.machine_id]
    claimed = await _claim(app)
    await _gone(app, claimed["claim_token"])
    async with app.factory() as session:
        assert await stuck_removals(session, later) == []


# ── each route on its one bearer ──


@pytest.mark.parametrize(
    ("method", "path", "allowed"),
    [
        ("POST", "/hosted-provisioner/removals/claim", PROVISIONER),
        (
            "POST",
            "/hosted-provisioner/removals/00000000-0000-0000-0000-000000000000/gone",
            PROVISIONER,
        ),
        (
            "GET",
            "/hosted-provisioner/removals/00000000-0000-0000-0000-000000000000"
            "?namespace=agents-user-k1-0123456789abcdef",
            REMOVER,
        ),
        ("POST", "/hosted-provisioner/removals/listed", REMOVER),
    ],
)
async def test_each_route_refuses_every_other_credential(
    app, method: str, path: str, allowed: str
) -> None:
    body = (
        {"entries": []}
        if path.endswith("listed")
        else {"claim_token": "x"}
        if path.endswith("gone")
        else None
    )
    others = [
        b for b in (PROVISIONER, REAPER, REMOVER, TOKEN, OPERATOR) if b != allowed
    ]
    for bearer in others:
        refused = await app.client.request(
            method, path, headers=_bearer(bearer), json=body
        )
        assert refused.status_code == 401, (bearer[:12], refused.text)
    # A person's session carries a cookie, never this bearer.
    session = await app.client.request(
        method, path, headers={"Cookie": "switch_auth=a-session"}, json=body
    )
    assert session.status_code == 401
    accepted = await app.client.request(
        method, path, headers=_bearer(allowed), json=body
    )
    assert accepted.status_code != 401, accepted.text


async def test_the_sweep_raises_and_clears_the_stuck_removal_alert(app) -> None:
    from switch_core.gateway.hosted_controller import sweep_hosted_machines

    async def stuck_alerts() -> set[str]:
        async with app.factory() as session:
            alerts = await open_alerts(session, (Condition.BOX_REMOVAL_STUCK,))
        return {alert.target_id for alert in alerts}

    await _delete(app)
    later = datetime.now(UTC) + timedelta(hours=1, minutes=1)
    async with app.factory() as session:
        await sweep_hosted_machines(
            session, app.factory, app.config, app.settings, later
        )
        await session.commit()
    assert await stuck_alerts() == {KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)}
    claimed = await _claim(app)
    await _gone(app, claimed["claim_token"])
    async with app.factory() as session:
        await sweep_hosted_machines(
            session, app.factory, app.config, app.settings, later + timedelta(minutes=1)
        )
        await session.commit()
    assert await stuck_alerts() == set()


# ── the operator's live boxes against its ceiling ──


async def test_the_operators_report_is_kept_and_alerts_near_its_ceiling(app) -> None:
    from switch_core.db.stores import hosted_pool_store

    async def report(live: int, ceiling: int) -> None:
        answer = await app.client.post(
            "/hosted-provisioner/claim",
            headers=_bearer(PROVISIONER),
            json={"boxes_live": live, "ceiling": ceiling},
        )
        assert answer.status_code in (200, 204), answer.text

    async def near() -> set[str]:
        async with app.factory() as session:
            alerts = await open_alerts(session, (Condition.BOX_MAP_NEAR_CEILING,))
        return {alert.target_id for alert in alerts}

    await report(10, 40)
    # The box inventory is taken too (the orphan check reads it).
    inventory = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(PROVISIONER),
        json={
            "boxes_live": 10,
            "ceiling": 40,
            "boxes": ["agents-box-k1-0123456789abcdef"],
        },
    )
    assert inventory.status_code in (200, 204), inventory.text
    too_many = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(PROVISIONER),
        json={"boxes": ["agents-box-k1-0123456789abcdef"] * (MAX_REPORTED_BOXES + 1)},
    )
    assert too_many.status_code == 422
    async with app.factory() as session:
        row = await hosted_pool_store.operator(session)
    assert row is not None and (row.boxes_live, row.box_ceiling) == (10, 40)
    assert await near() == set()
    await report(33, 40)  # 82.5%
    assert await near() == {"box_map_80"}
    await report(39, 40)  # 97.5%
    assert await near() == {"box_map_80", "box_map_95"}
    await report(20, 40)
    assert await near() == set()
    # An operator from before sends neither: nothing changes, nothing raised.
    plain = await app.client.post(
        "/hosted-provisioner/claim", headers=_bearer(PROVISIONER)
    )
    assert plain.status_code in (200, 204)
    async with app.factory() as session:
        row = await hosted_pool_store.operator(session)
    assert row is not None and row.boxes_live is None


# ── the operator's image update rollout, for its metrics ──

ROLLOUT = {
    "image": "a" * 12,
    "stage": "ten_percent",
    "boxes": {
        "canary": {"moved": 1, "waiting_to_wake": 0, "ready": 1},
        "ten_percent": {"moved": 2, "waiting_to_wake": 2, "ready": 0},
    },
    "blocked": ["no_boxes_asleep"],
}


# ROLLOUT as Core keeps it: an older operator's `ten_percent` batch counted as `rest`.
STORED_ROLLOUT = {
    "image": "a" * 12,
    "stage": "rest",
    "boxes": {
        "canary": {"moved": 1, "waiting_to_wake": 0, "ready": 1},
        "rest": {"moved": 2, "waiting_to_wake": 2, "ready": 0},
    },
    "blocked": ["no_boxes_asleep"],
}


def _rollout_points(rollout) -> dict[str, list[tuple[dict, float]]]:
    from switch_core.observability.hosted import rollout_readings

    points: dict[str, list[tuple[dict, float]]] = {}
    for reading in rollout_readings(rollout):
        points.setdefault(reading.spec.name, []).append(
            (dict(reading.attributes), reading.value)
        )
    return points


async def test_the_operators_rollout_summary_is_kept_for_its_metrics(app) -> None:
    from switch_core.db.stores import hosted_pool_store

    async def claim(body: dict | None) -> int:
        answer = await app.client.post(
            "/hosted-provisioner/claim", headers=_bearer(PROVISIONER), json=body
        )
        return answer.status_code

    async def stored():  # type: ignore[no-untyped-def]
        async with app.factory() as session:
            row = await hosted_pool_store.operator(session)
        assert row is not None
        return row.rollout

    # An older operator's `ten_percent` batch is kept as `rest`.
    assert await claim({"rollout": ROLLOUT}) in (200, 204)
    points = _rollout_points(await stored())
    assert points["switch.hosted.rollout_target"] == [({"image": "a" * 12}, 1.0)]
    assert sorted(points["switch.hosted.rollout_stage"], key=str) == sorted(
        [
            ({"stage": s}, 1.0 if s == "rest" else 0.0)
            for s in ("dropped", "canary", "rest", "critical", "done", "idle")
        ],
        key=str,
    )
    boxes = {
        (a["stage"], a["state"]): v for a, v in points["switch.hosted.rollout_boxes"]
    }
    assert len(boxes) == 4 * 3
    assert boxes[("canary", "ready")] == 1.0
    assert boxes[("rest", "waiting_to_wake")] == 2.0
    assert boxes[("rest", "moved")] == 2.0
    assert "ten_percent" not in (await stored())["boxes"]
    assert dict(
        (a["reason"], v) for a, v in points["switch.hosted.rollout_blocked"]
    ) == {
        "paused": 0.0,
        "stopped_box_not_ready": 0.0,
        "no_boxes_asleep": 1.0,
        "waiting_on_canaries": 0.0,
    }
    # Every tag is one of the fixed words or the short digest, nothing else.
    for readings in points.values():
        for attributes, _ in readings:
            assert set(attributes) <= {"image", "stage", "state", "reason"}

    # Bad values are refused whole, and the summary kept is left alone.
    for bad in (
        {**ROLLOUT, "image": "registry.example/box@sha256:" + "a" * 64},
        {**ROLLOUT, "image": "A" * 12},
        {**ROLLOUT, "stage": "agents-box-k1-0123456789abcdef"},
        {**ROLLOUT, "blocked": ["someone@example.com"]},
        {**ROLLOUT, "boxes": {"agents-box-k1-0123456789abcdef": {"moved": 1}}},
        {**ROLLOUT, "boxes": {"canary": {"moved": -1}}},
        {**ROLLOUT, "boxes": {"canary": {"moved": 1_000_000}}},
        {**ROLLOUT, "boxes": {"canary": {"moved": "1"}}},
        {**ROLLOUT, "boxes": {"canary": {"moved": True}}},
        {**ROLLOUT, "boxes": {"canary": {"asleep": 1}}},
        {**ROLLOUT, "namespace": "agents-box-k1-0123456789abcdef"},
        {k: v for k, v in ROLLOUT.items() if k != "stage"},
    ):
        assert await claim({"rollout": bad}) == 422, bad
    assert await stored() == STORED_ROLLOUT

    # An operator from before sends none: nothing is recorded for the rollout.
    assert await claim(None) in (200, 204)
    assert await stored() is None
    assert _rollout_points(None) == {}


async def test_the_reaper_and_the_remover_hold_separate_powers(app) -> None:
    """A leaked reaper token can't check or report removals, and a leaked
    remover token can't list or report pool boxes."""
    reaper_on_removals = await app.client.post(
        "/hosted-provisioner/removals/listed",
        headers=_bearer(REAPER),
        json={"entries": []},
    )
    assert reaper_on_removals.status_code == 401
    remover_on_pool = await app.client.get(
        "/hosted-provisioner/pool/retiring", headers=_bearer(REMOVER)
    )
    assert remover_on_pool.status_code == 401
    with pytest.raises(ValueError, match="separate identity"):
        app.settings.__class__(
            allowed_tenant_ids=None,
            token=TOKEN,
            provisioner_token=PROVISIONER,
            reaper_token=REAPER,
            remover_token=REAPER,
            agent_api_endpoint="https://switch.example.com/api/agent",
        )


# ── a second box on the same machine: one removal round each ──


async def _rolled_back_naming(app, namespace: str) -> None:
    """The machine is the person's `vm` again after a move rolled back past
    its flip, and the box it had is named for removal under `namespace`, as
    `flip_back` names it."""
    now = datetime.now(UTC)
    async with app.factory() as session:
        machine = await CloudMachineStore().locked(session, app.machine_id)
        assert machine is not None
        machine.backend = "vm"
        record = await session.get(HostedMigration, app.owner.id)
        if record is None:
            record = HostedMigration(
                owner_id=app.owner.id,
                machine_id=app.machine_id,
                started_at=now,
                updated_at=now,
                step="rolled_back",
            )
            session.add(record)
        record.step = "rolled_back"
        await _box_removal_entry(
            session,
            machine,
            ServerAuditAction.HOSTED_BOX_TO_REMOVE,
            namespace=namespace,
        )
        await session.commit()


async def test_a_retried_moves_second_box_is_claimed_and_removed_too(app) -> None:
    """A move rolled back past its flip, retried under a fresh namespace and
    rolled back again names a second box on the same machine. The first
    removal's confirmation doesn't stand for it: the second is claimed under
    its own namespace, checked and confirmed gone, and both entries in
    `box-removals` stay backed."""
    first_namespace = box_namespace_for(KEY.keyed_id(KeyedIdKind.BOX, app.machine_id))
    second_namespace = box_namespace_for(
        KEY.keyed_id(KeyedIdKind.BOX, f"{app.machine_id}:migration-attempt:1")
    )
    await _rolled_back_naming(app, first_namespace)
    first = await _claim(app)
    assert first["namespace"] == first_namespace
    assert (await _gone(app, first["claim_token"])).status_code == 204
    async with app.factory() as session:
        assert await removal_state(session, app.machine_id) == "gone"

    await _rolled_back_naming(app, second_namespace)
    async with app.factory() as session:
        assert await removal_state(session, app.machine_id) == "pending"
    second = await _claim(app)
    assert second["machine_id"] == app.machine_id
    assert second["namespace"] == second_namespace
    assert (await _check(app, second_namespace)).json() == {
        "removable": True,
        "state": "claimed",
    }
    # The first box's name is never removable again under the second round.
    assert (await _check(app, first_namespace)).json()["removable"] is False
    assert (await _gone(app, second["claim_token"])).status_code == 204
    assert [r.details["namespace"] for r in await _removed(app)] == [
        first_namespace,
        second_namespace,
    ]
    async with app.factory() as session:
        assert await removal_state(session, app.machine_id) == "gone"
        assert (
            await stuck_removals(session, datetime.now(UTC) + timedelta(days=2)) == []
        )
    report = await app.client.post(
        "/hosted-provisioner/removals/listed",
        headers=_bearer(REMOVER),
        json={
            "entries": [
                {"namespace": first_namespace, "machine_id": app.machine_id},
                {"namespace": second_namespace, "machine_id": app.machine_id},
            ]
        },
    )
    assert report.json()["unjustified"] == 0
    # Nothing left to claim.
    again = await app.client.post(
        "/hosted-provisioner/removals/claim", headers=_bearer(PROVISIONER)
    )
    assert again.status_code == 204


async def test_an_earlier_boxs_name_is_alerted_as_that_box(app) -> None:
    """The remover asks about the first box's namespace while the machine's
    second box (generation 1) is named: the alert names the box that
    namespace was recorded for, not the machine's current one."""
    first_box = KEY.keyed_id(KeyedIdKind.BOX, app.machine_id)
    first_namespace = box_namespace_for(first_box)
    await _rolled_back_naming(app, first_namespace)
    first = await _claim(app)
    assert (await _gone(app, first["claim_token"])).status_code == 204
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        machine.box_generation = 1
        await session.commit()
    second_box = box_keyed_id_at(KEY, app.machine_id, 1)
    await _rolled_back_naming(app, box_namespace_for(second_box))

    # The first box's own name, asked about again in the second round.
    check = await _check(app, first_namespace)
    assert check.json()["removable"] is False
    assert await _alerted(app) == {first_box}
    async with app.factory() as session:
        entry = (first_namespace, app.machine_id)
        assert await named_box_ids(session, [entry]) == {entry: first_box}
    # A namespace never named for the machine: its current box.
    stale = box_namespace_for(KEY.keyed_id(KeyedIdKind.BOX, "never-named"))
    assert (await _check(app, stale)).json()["removable"] is False
    assert await _alerted(app) == {first_box, second_box}
    second = await _claim(app)
    assert second["box_keyed_id"] == second_box


async def test_a_retried_boxs_namespace_with_nothing_recorded_is_its_own(app) -> None:
    """With no provision recorded for the machine's current box, a first box
    is the person-keyed name made before names were recorded, and a retried
    move's box (generation 1) its own box-keyed one, never the person's."""
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        assert await removal_namespace(session, machine) == _person_keyed(app)
        machine.box_generation = 1
        assert await removal_namespace(session, machine) == box_namespace_for(
            box_keyed_id_at(KEY, app.machine_id, 1)
        )
        await session.rollback()


async def test_a_critical_rollout_and_the_boxes_it_would_move_are_kept(app) -> None:
    """The new `critical` stage is taken, and `rollout_movable` is kept with the
    rollout (for the update sweep), never in a metric."""
    from switch_core.db.stores import hosted_pool_store

    movable = ["agents-user-k1-fedcba9876543210", "agents-user-k1-0123456789abcdef"]
    answer = await app.client.post(
        "/hosted-provisioner/claim",
        headers=_bearer(PROVISIONER),
        json={
            "rollout": {
                "image": "a" * 12,
                "stage": "critical",
                "boxes": {"critical": {"moved": 3, "waiting_to_wake": 3, "ready": 0}},
                "blocked": [],
            },
            "rollout_movable": movable,
        },
    )
    assert answer.status_code in (200, 204)
    async with app.factory() as session:
        row = await hosted_pool_store.operator(session)
    assert row is not None and row.rollout is not None
    assert row.rollout["movable"] == sorted(movable)
    points = _rollout_points(row.rollout)
    assert ({"stage": "critical"}, 1.0) in points["switch.hosted.rollout_stage"]
    assert not any(ns in repr(points) for ns in movable), (
        "no box namespace reaches a metric"
    )
