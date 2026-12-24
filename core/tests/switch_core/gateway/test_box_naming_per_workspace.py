"""A person with a box in each workspace: only one of their boxes can ever be
named by the person (`agents-user-<person>`); every other is named by the box
(`agents-box-<box>`), so two of one person's boxes never share a namespace,
whatever operator claims them. Against Postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from switch_core.db.models import CloudMachine, ServerAuditEvent, TenantMember
from switch_core.tenant_context import tenant_scope
from switch_core.visibility.box_provision import (
    box_namespace_for,
    claim_provision,
    namespace_for,
    person_name_holder,
)
from switch_core.visibility.box_removal import removal_namespace
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    KEY,
    _ask,
    provisioner_app,
)
from tests.switch_core.hosted_machine_helpers import add_tenant, seed_machine

OTHER = "t-other-workspace"
BOX_KEYED = frozenset({"box_keyed_names"})


def _person_keyed(app) -> str:  # type: ignore[no-untyped-def]
    return namespace_for(KEY.keyed_id(KeyedIdKind.USER, app.owner.id))


def _box_keyed(machine_id: str) -> str:
    return box_namespace_for(KEY.keyed_id(KeyedIdKind.BOX, machine_id))


async def _second_box(app) -> str:  # type: ignore[no-untyped-def]
    """The person's box in another workspace, made after their first."""
    async with app.factory() as session:
        await add_tenant(session, OTHER)
        await session.commit()
    with tenant_scope(OTHER):
        async with app.factory() as session:
            session.add(
                TenantMember(tenant_id=OTHER, user_id=app.owner.id, role="member")
            )
            machine = await seed_machine(
                session,
                owner_id=app.owner.id,
                state="provisioning",
                desired_state="running",
                stop_reason=None,
                revision=1,
            )
            machine.backend = "box"
            machine.tenant_id = OTHER
            machine.created_at = datetime.now(UTC) + timedelta(seconds=1)
            await session.commit()
            return machine.id


async def _handed(app, capabilities: frozenset[str] = frozenset()):  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        claimed = await claim_provision(
            session, datetime.now(UTC), capabilities=capabilities
        )
        await session.commit()
        return claimed


async def test_the_first_box_keeps_the_person_keyed_name_for_an_older_operator(
    provisioner_app,  # noqa: F811
) -> None:
    """Unchanged: a person's one box, claimed by an operator that can't make
    box-keyed names, is named by the person, as before."""
    app = provisioner_app
    await _ask(app.factory, app.machine_id)
    handed = await _handed(app)
    assert handed is not None and handed.namespace == _person_keyed(app)


async def test_a_second_box_is_never_handed_the_person_keyed_name(
    provisioner_app,  # noqa: F811
) -> None:
    """A box in another workspace: an operator that can't make box-keyed
    names is handed nothing for it; one that can makes it box-keyed."""
    app = provisioner_app
    second = await _second_box(app)
    await _ask(app.factory, second)

    assert await _handed(app) is None
    handed = await _handed(app, BOX_KEYED)
    assert handed is not None and handed.machine_id == second
    assert handed.namespace == _box_keyed(second)
    assert handed.namespace != _person_keyed(app)


async def test_each_of_two_boxes_gets_a_name_of_its_own(provisioner_app) -> None:  # noqa: F811
    app = provisioner_app
    second = await _second_box(app)
    await _ask(app.factory, app.machine_id)
    await _ask(app.factory, second)
    first_handed = await _handed(app)  # an older operator: only the first box
    second_handed = await _handed(app, BOX_KEYED)
    assert first_handed is not None and second_handed is not None
    assert {first_handed.machine_id, second_handed.machine_id} == {
        app.machine_id,
        second,
    }
    assert first_handed.namespace != second_handed.namespace
    assert _person_keyed(app) in {first_handed.namespace, second_handed.namespace}


async def test_a_second_box_with_nothing_recorded_is_removed_under_its_own_name(
    provisioner_app,  # noqa: F811
) -> None:
    """The removal and the migration's rollback read a box's namespace: one
    in another workspace, never provisioned, is its own box-keyed name, never
    the person's first box's."""
    app = provisioner_app
    second = await _second_box(app)
    async with app.factory() as session:
        first = await session.get(CloudMachine, app.machine_id)
        other = await session.get(CloudMachine, second)
        assert first is not None and other is not None
        assert await removal_namespace(session, first) == _person_keyed(app)
        assert await removal_namespace(session, other) == _box_keyed(second)


async def test_the_holder_is_the_box_that_was_handed_the_name(
    provisioner_app,  # noqa: F811
) -> None:
    """If a newer box was ever handed the person-keyed name (recorded by an
    earlier claim), that box holds it, and the person's older box, with
    nothing recorded, is box-keyed."""
    app = provisioner_app
    second = await _second_box(app)
    async with app.factory() as session:
        assert await person_name_holder(session, KEY, app.owner.id) == app.machine_id
    await _ask(app.factory, second)
    handed = await _handed(app, BOX_KEYED)
    assert handed is not None and handed.machine_id == second
    async with app.factory() as session:
        # As a claim from before this change could have recorded it.
        for event in await session.scalars(
            select(ServerAuditEvent).where(
                ServerAuditEvent.details["step"].astext == "claimed"
            )
        ):
            event.details = {**(event.details or {}), "namespace": _person_keyed(app)}
        await session.commit()
    async with app.factory() as session:
        assert await person_name_holder(session, KEY, app.owner.id) == second
        first = await session.get(CloudMachine, app.machine_id)
        assert first is not None
        assert await removal_namespace(session, first) == _box_keyed(app.machine_id)
