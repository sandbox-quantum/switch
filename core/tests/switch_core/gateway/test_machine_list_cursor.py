"""The hosted controller machine list's cursor (`gateway/machine_cursor.py`).

Without `since`, the list is exactly what it was before cursors: a controller
that never sends it (every one released before this) reads what it always
read. With `since=start` it gets the same list and a cursor; with a cursor,
only the machines written since, the ones deleted since, and the next cursor.
Against Postgres, since the cursor is Postgres's own transaction ids."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import update

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import CloudMachine, User
from switch_core.db.stores.hosted_machine_store import lock_machine
from switch_core.gateway.cloud_controllers import LATE_GRACE
from switch_core.gateway.machine_cursor import Cursor, parse_cursor
from switch_core.visibility.box_provision import record_box_missing
from tests.switch_core.gateway.test_hosted_controller import (  # noqa: F401
    HEADERS,
    controller_app,
    machine_of,
)
from tests.switch_core.hosted_machine_helpers import seed_machine

ROUTE = "/hosted-controller/machines"


async def _get(client, since: str | None = None) -> dict:
    params = {} if since is None else {"since": since}
    response = await client.get(ROUTE, headers=HEADERS, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _box(app, **values) -> str:
    """A box of its own owner's: a person has one live box per workspace."""
    async with app.factory() as session:
        owner = User(
            name="box owner",
            email=f"owner-{uuid4().hex[:12]}@example.com",
            role="user",
            password_hash="x",
        )
        session.add(owner)
        await session.flush()
        machine = await seed_machine(
            session,
            owner_id=owner.id,
            state=values.pop("state", "stopped"),
            desired_state=values.pop("desired_state", "stopped"),
            stop_reason=None,
            revision=1,
            backend="box",
        )
        for key, value in values.items():
            setattr(machine, key, value)
        await session.commit()
        return machine.id


async def _set(app, machine_id: str, **values) -> None:
    async with app.factory() as session:
        await session.execute(
            update(CloudMachine).where(CloudMachine.id == machine_id).values(**values)
        )
        await session.commit()


def _ids(body: dict) -> set[str]:
    return {item["machine_id"] for item in body["machines"]}


async def test_without_since_the_answer_is_exactly_as_before_cursors(controller_app):  # noqa: F811
    app = controller_app
    await _box(app)
    body = await _get(app.client)
    # The keys a controller from before cursors reads, and nothing more.
    assert set(body) <= {"machines", "open_to_all"}
    assert "cursor" not in body and "delta" not in body and "removed" not in body
    started = await _get(app.client, "start")
    assert set(started) == set(body) | {"cursor"}
    assert {k: v for k, v in started.items() if k != "cursor"} == body


async def test_a_cursor_gets_only_what_changed_and_the_deleted(controller_app):  # noqa: F811
    app = controller_app
    kept = await _box(app)
    changed = await _box(app)
    removed = await _box(app)
    first = await _get(app.client, "start")
    assert {kept, changed, removed, app.machine_id} <= _ids(first)

    quiet = await _get(app.client, first["cursor"])
    assert quiet["delta"] is True and quiet["machines"] == [] and quiet["removed"] == []

    await _set(app, changed, desired_state="running", revision=2)
    await _set(app, removed, state="deleted", desired_state="deleted")
    added = await _box(app)
    delta = await _get(app.client, quiet["cursor"])
    assert delta["delta"] is True
    assert _ids(delta) == {changed, added}
    assert delta["removed"] == [removed]
    [item] = [m for m in delta["machines"] if m["machine_id"] == changed]
    assert item["desired_state"] == "running" and item["revision"] == 2
    # Each entry is the same as the whole list's.
    whole = {m["machine_id"]: m for m in (await _get(app.client))["machines"]}
    for item in delta["machines"]:
        assert item == whole[item["machine_id"]]

    after = await _get(app.client, delta["cursor"])
    assert after["machines"] == [] and after["removed"] == []


async def test_a_write_still_open_when_the_cursor_was_given_is_sent_after_it(
    controller_app,  # noqa: F811
):  # noqa: F811
    """The race a timestamp cursor loses: a transaction writes the machine,
    the list is read (the write not yet visible) and its cursor given, then
    the transaction commits. The next read must send the machine."""
    app = controller_app
    machine_id = await _box(app)
    async with app.factory() as writer:
        await writer.execute(
            update(CloudMachine)
            .where(CloudMachine.id == machine_id)
            .values(desired_state="running", revision=5)
        )
        await writer.flush()
        # A later transaction that finishes first, as on a busy server: the
        # newest finished transaction is then past the open write.
        await _box(app)
        during = await _get(app.client, "start")
        [seen] = [m for m in during["machines"] if m["machine_id"] == machine_id]
        assert seen["desired_state"] == "stopped"  # not committed yet
        await writer.commit()
    delta = await _get(app.client, during["cursor"])
    [sent] = [m for m in delta["machines"] if m["machine_id"] == machine_id]
    assert sent["desired_state"] == "running" and sent["revision"] == 5


async def test_every_write_is_stamped_even_one_that_names_no_column(controller_app):  # noqa: F811
    app = controller_app
    machine_id = await _box(app)
    before = (await machine_of(app.factory, machine_id)).change_xid
    cursor = (await _get(app.client, "start"))["cursor"]
    await _set(app, machine_id, error=None)  # a write that changes nothing visible
    assert (await machine_of(app.factory, machine_id)).change_xid > before
    assert machine_id in _ids(await _get(app.client, cursor))


async def test_a_cursor_that_cant_be_used_gets_the_whole_list_and_a_new_cursor(
    controller_app,  # noqa: F811
):  # noqa: F811
    app = controller_app
    whole = await _get(app.client)
    first = await _get(app.client, "start")
    for bad in ("nonsense", "c1.1", "c2.5.5"):
        body = await _get(app.client, bad)
        assert "delta" not in body and "removed" not in body
        assert _ids(body) == _ids(whole) and parse_cursor(body["cursor"]) is not None
    ahead = parse_cursor(first["cursor"])
    assert ahead is not None
    restored = Cursor(ahead.xmin + 1_000_000, ahead.at).encode()
    body = await _get(app.client, restored)  # from ahead of this database: a restore
    assert "delta" not in body and _ids(body) == _ids(whole)
    too_long = await app.client.get(
        ROUTE, headers=HEADERS, params={"since": "c1." + "9" * 80}
    )
    assert too_long.status_code == 422


async def test_a_given_up_box_is_sent_again_when_its_grace_ends(controller_app):  # noqa: F811
    """A given-up box's `egress` turns false once `LATE_GRACE` has passed,
    with no write to its row: it is sent again to a cursor from before."""
    app = controller_app
    now = datetime.now(UTC)
    ending = await _box(
        app,
        state="error",
        desired_state="running",
        error_code="machine_connect_timeout",
        updated_at=now - LATE_GRACE - timedelta(seconds=30),
    )
    long_over = await _box(
        app,
        state="error",
        desired_state="running",
        error_code="machine_connect_timeout",
        updated_at=now - LATE_GRACE - timedelta(hours=1),
    )
    current = parse_cursor((await _get(app.client, "start"))["cursor"])
    assert current is not None
    # A cursor given two minutes ago, when the first box was still in its grace.
    earlier = Cursor(current.xmin, now - timedelta(minutes=2)).encode()
    delta = await _get(app.client, earlier)
    [item] = [m for m in delta["machines"] if m["machine_id"] == ending]
    assert item["egress"] is False
    assert long_over not in _ids(delta)


async def test_a_box_reported_missing_is_sent_again_with_box_expected_false(
    controller_app,  # noqa: F811
):  # noqa: F811
    app = controller_app
    machine_id = await _box(app, state="ready", desired_state="running")
    async with app.factory() as session:
        await record_server_audit_event(
            session,
            actor_user_id=None,
            action=ServerAuditAction.HOSTED_BOX_PROVISION,
            target_type="box",
            target_id="box-k1-0000000000000001",
            details={
                "phase": "result",
                "result": "done",
                "machine_id": machine_id,
                "linked_to": None,
            },
        )
        await session.commit()
    first = await _get(app.client, "start")
    [item] = [m for m in first["machines"] if m["machine_id"] == machine_id]
    assert item["box_expected"] is True
    async with app.factory() as session:
        await lock_machine(session, machine_id)
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        assert await record_box_missing(session, machine)
        await session.commit()
    delta = await _get(app.client, first["cursor"])
    [item] = [m for m in delta["machines"] if m["machine_id"] == machine_id]
    assert item["box_expected"] is False
