"""A Hypothesis state machine for `hosted.deleted-account-leaves-no-box`.

A person with boxes in two workspaces is deleted (`AccountDeletion.
tear_down_machines`, the path a deletion and a reset share) while they click
start, alone or at the same moment the deletion begins, the box operator
makes and binds boxes, each box enrols its controller, the box scaler takes a
box wanted deleted to 0 and reports it stopped, the removal step confirms a
deleted box's disk gone, the sweep runs and time passes. The deletion is
asked again and again, as the caller retries `AccountDeletionWaiting`, and
the process asking may fail to revoke a controller, or die after the commit
that wanted a box deleted and before revoking anything.

Checked:

- once the deletion has begun, no claim for the person succeeds;
- once a teardown has run to the end, every box of theirs is wanted deleted;
- when the deletion finishes, every box of theirs is deleted with its disk
  confirmed gone, and every controller any of them enrolled is revoked.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import invariant, precondition, rule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.accounts.deletion import (
    AccountDeletion,
    AccountDeletionRefused,
    AccountDeletionWaiting,
    Workspace,
)
from switch_core.accounts.organization_purge import OrganizationPurge
from switch_core.bridges.collaboration.install import MessagingInstallerRegistry
from switch_core.db.models import CloudMachine, MachineWorkspace, User
from switch_core.db.session_scope import tenant_session
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_removal import claim_removal, record_removal_gone
from tests.conftest import TEST_KEYRING
from tests.switch_core.hosted_machine_helpers import link_controller
from tests.switch_core.properties.hosted_core import (
    CONTROLLER_TOKEN,
    Held,
    HostedMachine,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

WORKSPACES = ("ws-a", "ws-b")

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a claim is refused while the account is deleted",
    "a click races the deletion's start",
    "a revoke fails",
    "the process dies before revoking",
    "a deleted box's disk is removed",
    "the deletion finishes with controllers to revoke",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


class ProcessDied(BaseException):
    """The process tearing the account down died: nothing after it runs."""


class _Signals:
    async def publish(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("tearing machines down publishes nothing")


class HostedDeletion(HostedMachine):
    def set_up(self) -> None:
        for workspace in WORKSPACES:
            self.run(make_workspace(self.factory, workspace))
        self.person: User = self.run(
            make_member(self.factory, "leaving", list(WORKSPACES))
        )
        self.enter(hosted_config(hosted_pool_size=1), list(WORKSPACES))
        # How the next revoke goes: "ok", "fails" or "dies".
        self.revoke_goes = "ok"
        self.held: list[Held] = []
        self.enrolled: dict[str, str] = {}
        self.removed: list[str] = []
        self.deleting = False
        self.finished = False
        # The person's boxes before the deletion began: none is added after.
        self.known: set[str] = set()
        self.deletion = self._deletion()

    def _deletion(self) -> AccountDeletion:
        """The account deletion, with what its machine teardown uses. The
        rest (agents, rooms, sign-ins) belongs to deleting the account's
        other rows, which comes after and is not driven here."""
        purge = OrganizationPurge(
            session_factory=self.factory,
            broker=None,  # type: ignore[arg-type]
            installers=MessagingInstallerRegistry(),
            keyring=TEST_KEYRING,
            signals=_Signals(),  # type: ignore[arg-type]
            controller_removed=self.removed.append,
            admin_email="admin@example.com",
            sign_in_issuer=None,
            revoke_box_controller=self._revoke,
        )
        return AccountDeletion(
            session_factory=self.factory,
            protocol=None,  # type: ignore[arg-type]
            management=None,
            broker=None,  # type: ignore[arg-type]
            resources=None,  # type: ignore[arg-type]
            rooms=None,  # type: ignore[arg-type]
            sign_in_flows=None,  # type: ignore[arg-type]
            users=None,  # type: ignore[arg-type]
            organizations=None,  # type: ignore[arg-type]
            agents=None,  # type: ignore[arg-type]
            api_keys=None,  # type: ignore[arg-type]
            templates=None,  # type: ignore[arg-type]
            clients=None,  # type: ignore[arg-type]
            admin_email="admin@example.com",
            admin_notices=None,  # type: ignore[arg-type]
            machines=purge,
        )

    async def _revoke(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        if self.revoke_goes == "fails":
            raise RuntimeError("agent management is unreachable")
        if self.revoke_goes == "dies":
            raise ProcessDied
        await self.core.enrollment.revoke_machine_controller(
            session, tenant_id, controller_id
        )

    async def _machines(self) -> list[CloudMachine]:
        return await scalars(
            self.factory,
            select(CloudMachine)
            .where(CloudMachine.owner_id == self.person.id)
            .order_by(CloudMachine.created_at, CloudMachine.id),
        )

    # ── The person ────────────────────────────────────────────────────────

    async def _click(self, workspace: str) -> int:
        answer = await self.core.ensure(self.person, workspace)
        assert answer.status_code in (200, 409, 503), answer.text
        return answer.status_code

    @rule(workspace=st.sampled_from(WORKSPACES), enrol=st.booleans())
    def click(self, workspace: str, enrol: bool = False) -> None:
        status = self.run(self._click(workspace))
        if self.deleting:
            assert status != 200, (
                f"a claim in {workspace} succeeded for an account being deleted"
            )
            note("a claim is refused while the account is deleted")
        elif enrol:
            self.boxes_enrol()

    @precondition(lambda self: not self.deleting)
    @rule(workspace=st.sampled_from(WORKSPACES))
    def click_as_deletion_begins(self, workspace: str) -> None:
        """A click and the first ask to delete, at once: whichever takes the
        claims lock first, the teardown finds the box the click made."""
        note("a click races the deletion's start")

        async def go() -> None:
            await asyncio.gather(self._click(workspace), self._tear_down())

        self.run(go())
        self.known = {machine.id for machine in self.run(self._machines())}
        self._all_wanted_deleted()
        if self.finished:
            self._judge_finished()

    # ── The deletion ──────────────────────────────────────────────────────

    async def _tear_down(self) -> None:
        self.deleting = True
        try:
            await self.deletion.tear_down_machines(
                self.person,
                [Workspace(id=w, name=w, role="member") for w in WORKSPACES],
                self.person.id,
                reset=False,
            )
        except AccountDeletionWaiting:
            return
        except AccountDeletionRefused as refused:
            raise AssertionError(f"the deletion was refused: {refused}") from None
        self.finished = True

    @rule(revoke=st.sampled_from(["ok", "fails", "dies", "dies"]))
    def deletion_asks(self, revoke: str) -> None:
        """The deletion is asked (again): the caller retries until it stops
        waiting, and asking once it has finished finishes again. The revoke
        it makes may fail, or the process may die. Never a precondition on
        whether it has finished: a click racing its start decides that, and
        a race can't be replayed."""
        self.revoke_goes = revoke
        try:
            self.run(self._tear_down())
        except ProcessDied:
            note("the process dies before revoking")
            return
        finally:
            self.revoke_goes = "ok"
        if revoke == "fails":
            note("a revoke fails")
        self._all_wanted_deleted()
        if self.finished:
            self._judge_finished()

    def _all_wanted_deleted(self) -> None:
        for machine in self.run(self._machines()):
            assert machine.desired_state == "deleted" or machine.state == "deleted", (
                f"box {machine.id} is wanted {machine.desired_state} after a "
                "teardown ran to the end"
            )

    def _judge_finished(self) -> None:
        machines = self.run(self._machines())
        for machine in machines:
            assert machine.state == "deleted", (
                f"the deletion finished with box {machine.id} {machine.state}"
            )
        if self.enrolled:
            note("the deletion finishes with controllers to revoke")
        unrevoked = sorted(set(self.enrolled) - set(self.core.enrollment.revoked))
        assert not unrevoked, (
            f"the deletion finished with controllers {unrevoked} of boxes "
            f"{sorted({self.enrolled[c] for c in unrevoked})} never revoked"
        )

    # ── The operator, the boxes and the scaler ────────────────────────────

    @rule(how=st.sampled_from(["done", "owner_then_done", "owner_then_die", "fail"]))
    def operator_works(self, how: str) -> None:
        async def go() -> None:
            held = await self.core.claim_action()
            if held is None:
                return
            if held.kind == "bind" and how.startswith("owner_then"):
                if await self.core.owner_writing(held) != 204:
                    return
            if how == "owner_then_die":
                return
            if how == "fail":
                failed_at = (
                    "box_map_failed"
                    if held.owner_reported
                    else ("bind_closed" if held.kind == "bind" else "object_refused")
                )
                await self.core.report(held, "failed", failed_at)
            else:
                await self.core.report(held, "done", None)

        self.run(go())

    @rule()
    def boxes_enrol(self) -> None:
        """Each box still wanted running enrols its controller in every
        workspace it serves that has none yet."""

        async def go() -> None:
            for machine in await self._machines():
                if machine.backend != "box" or machine.desired_state == "deleted":
                    continue
                rows = await scalars(
                    self.factory,
                    select(MachineWorkspace).where(
                        MachineWorkspace.machine_id == machine.id,
                        MachineWorkspace.controller_id.is_(None),
                    ),
                )
                for row in rows:
                    async with tenant_session(self.factory, row.tenant_id) as session:
                        locked = await session.get(CloudMachine, machine.id)
                        assert locked is not None
                        controller = await link_controller(session, locked)
                        await session.commit()
                    self.enrolled[controller.id] = machine.id

        self.run(go())

    @rule()
    def scaler_reports_stopped(self) -> None:
        """The box scaler takes each box wanted deleted to 0 and reports it
        stopped, at the revision it read."""

        async def go() -> None:
            for machine in await self._machines():
                if machine.desired_state != "deleted" or machine.state == "deleted":
                    continue
                answer = await self.core.client.post(
                    f"/hosted-controller/machines/{machine.id}/observation",
                    headers={"Authorization": "Bearer " + CONTROLLER_TOKEN},
                    json={"state": "stopped", "revision": machine.revision},
                )
                assert answer.status_code == 200, answer.text

        self.run(go())

    @rule()
    def removal_runs(self) -> None:
        """The removal step claims each box named for removal and confirms
        its disk gone."""

        async def go() -> None:
            while True:
                with no_tenant():
                    async with self.factory() as session:
                        claimed = await claim_removal(session, datetime.now(UTC))
                        await session.commit()
                if claimed is None:
                    return
                with no_tenant():
                    async with self.factory() as session:
                        await record_removal_gone(
                            session,
                            claimed.machine_id,
                            claimed.claim_token,
                            datetime.now(UTC),
                        )
                        await session.commit()
                note("a deleted box's disk is removed")

        self.run(go())

    @rule()
    def sweep(self) -> None:
        self.run(self.core.sweep())

    @rule(seconds=st.sampled_from([30, 200, 700]))
    def time_passes(self, seconds: int) -> None:
        self.run(self.core.age(timedelta(seconds=seconds)))

    # ── Invariants ────────────────────────────────────────────────────────

    @invariant()
    def no_box_added_once_deleting(self) -> None:
        ids = {machine.id for machine in self.run(self._machines())}
        if self.deleting:
            assert ids <= self.known, (
                f"boxes {sorted(ids - self.known)} were claimed for an account "
                "being deleted"
            )
        else:
            self.known = ids


def machine_on(url: str) -> type[HostedDeletion]:
    """The machine, on the database at `url`."""
    return type("HostedDeletionOn", (HostedDeletion,), {"url": url})
