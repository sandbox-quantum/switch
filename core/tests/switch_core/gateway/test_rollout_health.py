"""Core's word on how boxes on the operator's target are doing: ready, every
controller connected since the last start, and no restart since. Against
Postgres for the route; the rule itself without."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from switch_core.db.models import CloudMachine
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.box_updates import runs_healthy
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.switch_core.gateway.test_hosted_controller import TOKEN
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    KEY,
    PROVISIONER,
    _bearer,
    provisioner_app,
)

SHORT = "b" * 12
ON_TARGET = "sha256:" + "b" * 64
NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
STARTED = NOW - timedelta(minutes=10)


def _machine(
    *,
    state: str = "ready",
    image: str = ON_TARGET,
    reported: datetime | None = NOW - timedelta(seconds=30),
    restarts: tuple[datetime, ...] = (),
) -> CloudMachine:
    controllers = {} if reported is None else {"w": {"at": reported.isoformat()}}
    return CloudMachine(
        state=state,
        desired_state="running",
        running_observed_at=STARTED,
        heartbeat={
            "box": {"image": image, "restart_times": [t.isoformat() for t in restarts]},
            "controllers": controllers,
        },
    )


def test_a_box_ready_on_the_target_with_its_controller_connected_is_healthy() -> None:
    assert runs_healthy(_machine(), SHORT, NOW)


def test_anything_short_of_that_is_not() -> None:
    assert not runs_healthy(_machine(state="provisioning"), SHORT, NOW)
    assert not runs_healthy(_machine(image="sha256:" + "a" * 64), SHORT, NOW)
    assert not runs_healthy(_machine(reported=None), SHORT, NOW)
    # Its controller last reported before this start, or not lately.
    assert not runs_healthy(
        _machine(reported=STARTED - timedelta(seconds=1)), SHORT, NOW
    )
    assert not runs_healthy(_machine(reported=NOW - timedelta(minutes=6)), SHORT, NOW)
    # A container restart since it started: a crash loop between restarts.
    assert not runs_healthy(
        _machine(restarts=(NOW - timedelta(minutes=2),)), SHORT, NOW
    )
    # One before this start doesn't count.
    assert runs_healthy(
        _machine(restarts=(STARTED - timedelta(minutes=1),)), SHORT, NOW
    )
    broken = _machine()
    broken.heartbeat["controllers"]["w"]["at"] = "not a time"  # type: ignore[index]
    assert not runs_healthy(broken, SHORT, NOW)


def _namespace(machine_id: str) -> str:
    return box_namespace_for(box_keyed_id_at(KEY, machine_id, 0))


async def _set(app, **fields) -> None:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        for name, value in fields.items():
            setattr(machine, name, value)
        await session.commit()


async def _ask(app, check: list[str], bearer: str = PROVISIONER):  # type: ignore[no-untyped-def]
    return await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": check},
        headers=_bearer(bearer),
    )


async def test_the_operator_hears_which_boxes_are_healthy_on_its_target(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    mine, stranger = _namespace(app.machine_id), "agents-box-k1-00000000000000ff"
    await _set(
        app,
        state="ready",
        first_ready_at=now - timedelta(days=1),
        running_observed_at=now - timedelta(minutes=5),
        heartbeat={
            "box": {"image": ON_TARGET},
            "controllers": {"w": {"at": now.isoformat()}},
        },
    )
    answer = await _ask(app, [mine, stranger])
    assert answer.status_code == 200, answer.text
    # A namespace with no machine of its own is in neither list: Core can't say.
    assert answer.json() == {
        "image": SHORT,
        "healthy": [mine],
        "not_healthy": [],
        "woken": [],
        "ran_before": [],
        "never_ran": [],
        "owners": {mine: KEY.keyed_id(KeyedIdKind.USER, app.owner.id)},
        "customer_canaries": [],
        "generation": None,
        "move_first": [],
    }

    await _set(
        app,
        heartbeat={
            "box": {"image": ON_TARGET, "restart_times": [now.isoformat()]},
            "controllers": {"w": {"at": now.isoformat()}},
        },
    )
    answer = await _ask(app, [mine])
    assert answer.json()["not_healthy"] == [mine] and answer.json()["healthy"] == []


async def test_only_the_provisioner_may_ask(provisioner_app) -> None:  # noqa: F811
    refused = await _ask(provisioner_app, [], bearer=TOKEN)
    assert refused.status_code == 401
    bad = await provisioner_app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": ["not-a-namespace"]},
        headers=_bearer(PROVISIONER),
    )
    assert bad.status_code == 422


async def _wake(app, wake: list[str]):  # type: ignore[no-untyped-def]
    return await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": [], "wake": wake},
        headers=_bearer(PROVISIONER),
    )


async def test_a_canary_asleep_on_the_target_is_woken_so_it_can_prove_it(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    mine = _namespace(app.machine_id)
    await _set(
        app,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": ON_TARGET}},
    )
    answer = await _wake(app, [mine])
    assert answer.status_code == 200, answer.text
    assert answer.json()["woken"] == [mine]
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("running", None)


async def test_a_canary_held_asleep_or_not_on_the_target_is_left_be(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    mine = _namespace(app.machine_id)
    for reason, image in (("paused", ON_TARGET), ("idle", "sha256:" + "a" * 64)):
        await _set(
            app,
            state="stopped",
            desired_state="stopped",
            stop_reason=reason,
            heartbeat={"box": {"image": image}},
        )
        answer = await _wake(app, [mine])
        assert answer.json()["woken"] == [], reason
        async with app.factory() as session:
            machine = await session.get(CloudMachine, app.machine_id)
            assert machine.desired_state == "stopped"


async def test_an_operator_from_before_asks_nothing_to_be_woken(
    provisioner_app,  # noqa: F811
) -> None:
    answer = await _ask(provisioner_app, [])
    assert answer.json() == {
        "image": SHORT,
        "healthy": [],
        "not_healthy": [],
        "woken": [],
        "ran_before": [],
        "never_ran": [],
        "owners": {},
        "customer_canaries": [],
        "generation": None,
        "move_first": [],
    }


def test_a_box_never_ran_before_if_it_never_came_up_before_this_start() -> None:
    from switch_core.visibility.box_updates import never_ran_before

    assert never_ran_before(
        CloudMachine(first_ready_at=None, running_observed_at=STARTED)
    )
    assert not never_ran_before(
        CloudMachine(
            first_ready_at=STARTED - timedelta(days=1), running_observed_at=STARTED
        )
    )
    # Its first ready was this very start: it never ran before.
    assert never_ran_before(
        CloudMachine(
            first_ready_at=STARTED + timedelta(minutes=1), running_observed_at=STARTED
        )
    )
    assert not never_ran_before(
        CloudMachine(first_ready_at=STARTED, running_observed_at=None)
    )


async def test_core_says_which_boxes_ran_well_just_before_their_move_and_which_never_ran(
    provisioner_app,  # noqa: F811
) -> None:
    """Ran well before: Core stopped it for this update while it was quiet.
    Never ran: it never came up before this start. Anything else is unknown
    (a box that came up once long ago, or a namespace Core doesn't know), and
    its failure counts."""
    from switch_core.db.stores.box_update_store import record_stopped

    app = provisioner_app
    mine, stranger = _namespace(app.machine_id), "agents-box-k1-00000000000000ff"
    now = datetime.now(UTC)
    await _set(app, first_ready_at=now - timedelta(days=2), running_observed_at=now)
    answer = (await _ask(app, [mine, stranger])).json()
    assert (answer["ran_before"], answer["never_ran"]) == ([], [])  # unknown
    async with app.factory() as session:
        await record_stopped(session, app.machine_id, f"sha256:{SHORT}", "low", now)
        await session.commit()
    assert (await _ask(app, [mine])).json()["ran_before"] == [mine]
    await _set(app, first_ready_at=None)
    assert (await _ask(app, [mine])).json()["never_ran"] == [mine]


async def test_core_names_a_canary_that_is_a_customer_s_box(provisioner_app) -> None:  # noqa: F811
    """The app's machine belongs to an ordinary member: a customer. The
    deployment's administrator's box would be the team's."""
    from switch_core.db.models import User

    app = provisioner_app
    mine = _namespace(app.machine_id)

    async def ask() -> list[str]:
        answer = await app.client.post(
            "/hosted-provisioner/rollout/health",
            json={"image": SHORT, "check": [], "canaries": [mine]},
            headers=_bearer(PROVISIONER),
        )
        assert answer.status_code == 200, answer.text
        return answer.json()["customer_canaries"]

    assert await ask() == [mine]
    async with app.factory() as session:
        owner = await session.get(User, app.owner.id)
        owner.role = "admin"
        await session.commit()
    assert await ask() == []


async def test_core_names_each_box_s_owner_by_keyed_id_only(provisioner_app) -> None:  # noqa: F811
    from switch_core.visibility.keyed_id import KeyedIdKind

    app = provisioner_app
    mine = _namespace(app.machine_id)
    owners = (await _ask(app, [mine, "agents-box-k1-00000000000000ff"])).json()[
        "owners"
    ]
    assert owners == {mine: KEY.keyed_id(KeyedIdKind.USER, app.owner.id)}
    assert app.owner.id not in str(owners) and "@" not in str(owners)


async def test_core_keeps_the_operator_s_rollout_generation(provisioner_app) -> None:  # noqa: F811
    from switch_core.db.stores.hosted_pool_store import operator, record_operator

    app = provisioner_app
    async with app.factory() as session:
        await record_operator(
            session, template_revision=None, capabilities=[], now=datetime.now(UTC)
        )
        await session.commit()
    answer = await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": [], "generation": 3},
        headers=_bearer(PROVISIONER),
    )
    assert answer.json()["generation"] == 3
    async with app.factory() as session:
        row = await operator(session)
    assert row is not None and (
        row.rollout_generation,
        row.rollout_generation_image,
    ) == (3, SHORT)


async def test_the_operator_s_urgency_is_kept_with_its_target(provisioner_app) -> None:  # noqa: F811
    from switch_core.db.stores.box_update_store import seen_targets

    app = provisioner_app
    answer = await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": [], "urgency": "critical"},
        headers=_bearer(PROVISIONER),
    )
    assert answer.status_code == 200, answer.text
    async with app.factory() as session:
        seen = await seen_targets(session)
    assert [(t.digest, t.severity) for t in seen] == [(f"sha256:{SHORT}", "critical")]


async def test_core_asks_the_operator_to_move_a_held_box_first(provisioner_app) -> None:  # noqa: F811
    app = provisioner_app
    mine = _namespace(app.machine_id)
    await _set(
        app, wake_held_at=datetime.now(UTC), desired_state="stopped", stop_reason="idle"
    )
    answer = await _ask(app, [])
    assert answer.json()["move_first"] == [mine]


def test_a_controller_that_reported_at_this_revision_before_the_scaler_saw_it_running_counts() -> (
    None
):
    """As the ready check does: a box's controller nearly always reports before the scaler sees the box running,
    so a report at the machine's current revision counts though it's older than `running_observed_at`."""
    early = _machine(reported=NOW - timedelta(seconds=80))
    early.running_observed_at = NOW - timedelta(
        seconds=60
    )  # seen running after the report
    early.revision = 4
    early.heartbeat["controllers"]["w"]["revision"] = 4  # type: ignore[index]
    assert runs_healthy(early, SHORT, NOW)
    early.heartbeat["controllers"]["w"]["revision"] = 3  # type: ignore[index]
    assert not runs_healthy(early, SHORT, NOW)


def test_a_box_never_seen_running_isn_t_healthy() -> None:
    unseen = _machine()
    unseen.running_observed_at = None
    assert not runs_healthy(unseen, SHORT, NOW)


async def test_core_answers_the_count_it_keeps_when_an_operator_sends_a_lower_one(
    provisioner_app,  # noqa: F811
) -> None:
    from switch_core.db.stores.hosted_pool_store import record_operator

    app = provisioner_app
    async with app.factory() as session:
        await record_operator(
            session, template_revision=None, capabilities=[], now=datetime.now(UTC)
        )
        await session.commit()
    for sent, answered in ((3, 3), (1, 3)):
        answer = await app.client.post(
            "/hosted-provisioner/rollout/health",
            json={"image": SHORT, "check": [], "generation": sent},
            headers=_bearer(PROVISIONER),
        )
        assert answer.json()["generation"] == answered


async def test_no_namespaces_asked_about_reads_no_box() -> None:
    from switch_core.visibility.box_updates import box_namespaces

    class NoReads:
        async def scalars(self, *_a, **_k):  # type: ignore[no-untyped-def]
            raise AssertionError("read the fleet for nothing")

    assert await box_namespaces(NoReads(), KEY, frozenset()) == {}  # type: ignore[arg-type]


def test_a_wake_is_held_only_for_a_box_known_to_be_behind_a_critical_target() -> None:
    """No hold for a box whose image isn't known (nothing to move it from), one on an image Core hasn't kept yet
    (a newer one, say), or one on the target after a roll back to an earlier image."""
    from switch_core.db.stores.box_update_store import SeenTarget
    from switch_core.visibility.critical_wake import behind_on_critical

    u0 = SeenTarget("sha256:" + "0" * 12, "img@sha256:" + "0" * 64, "low", NOW)
    u1 = SeenTarget("sha256:" + "1" * 12, "img@sha256:" + "1" * 64, "low", NOW)
    u2 = SeenTarget("sha256:" + "2" * 12, "img@sha256:" + "2" * 64, "critical", NOW)
    seen = [u0, u1, u2]
    on = lambda t: "sha256:" + t.digest[7] * 64  # noqa: E731
    assert behind_on_critical(seen, on(u0), u2.digest)
    assert not behind_on_critical(seen, on(u2), u2.digest)
    assert not behind_on_critical(seen, None, u2.digest)
    assert not behind_on_critical(
        seen, "sha256:" + "9" * 64, u2.digest
    )  # an image Core hasn't kept
    # Rolled back to U1 after the critical U2: a box on U1 (or U0) isn't behind a critical target.
    assert not behind_on_critical(seen, on(u1), u1.digest)
    assert not behind_on_critical(seen, on(u0), u1.digest)
