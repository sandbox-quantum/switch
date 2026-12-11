"""A Hypothesis state machine for `hosted.state-fenced`.

Core bumps a machine's revision on every change it wants (a start, a stop, a
retry, a claim joining it) and the box scaler reports what it sees, tagged
with the revision it read. Reports can arrive late, out of order and more
than once: the scaler reads, the owner clicks, the report lands. Here the
scaler's reports are queued as it makes them, each with the revision it read
then, and delivered in any order, any number of times, between the owner's
clicks, the operator making the box, the sweep and time passing.

A report for an older revision than the machine's must never move it to
ready, stopped or deleted, nor change what Core wants of it. At most it
records the box as failed, and only for a box that was made and is not
queued, provisioning or deleted (`STALE_ERROR_IGNORED_STATES`). A report
from a revision Core has not reached is ignored. Every delivery is checked
against the machine as it was just before.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import invariant, precondition, rule
from sqlalchemy import select

from switch_core.db.models import CloudMachine, User
from switch_core.gateway.hosted_controller import STALE_ERROR_IGNORED_STATES
from tests.switch_core.properties.hosted_core import (
    CONTROLLER_TOKEN,
    HostedMachine,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

WORKSPACE = "ws-a"
OBSERVED = ("running", "running", "provisioning", "stopped", "stopped", "error")

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "a stale report is delivered",
    "a stale error marks a made box failed",
    "a stale error is ignored",
    "a report is delivered twice",
    "a current report stops the box",
    "a report from ahead of Core is ignored",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


@dataclass(frozen=True)
class Report:
    revision: int
    state: str
    error_code: str | None
    delivered: int = 0


class HostedFence(HostedMachine):
    def set_up(self) -> None:
        self.run(make_workspace(self.factory, WORKSPACE))
        self.person: User = self.run(make_member(self.factory, "owner", [WORKSPACE]))
        self.enter(hosted_config(hosted_pool_size=0), [WORKSPACE])
        self.reports: list[Report] = []
        self.highest_revision = 0
        answer = self.run(self.core.ensure(self.person, WORKSPACE))
        assert answer.status_code == 200, answer.text
        self.machine_id: str = answer.json()["machine_id"]

    async def _machine(self) -> CloudMachine:
        (machine,) = await scalars(
            self.factory, select(CloudMachine).where(CloudMachine.id == self.machine_id)
        )
        return machine

    # ── Steps ─────────────────────────────────────────────────────────────

    @rule()
    def owner_clicks_start(self) -> None:
        self.run(self.core.ensure(self.person, WORKSPACE))

    @rule(action=st.sampled_from(["stop", "start", "retry"]))
    def owner_acts(self, action: str) -> None:
        async def go() -> None:
            machine = await self._machine()
            with self.core.as_person(self.person, WORKSPACE):
                answer = await self.core.client.post(
                    f"/hosted-machines/{self.machine_id}/lifecycle",
                    json={"action": action, "revision": machine.revision},
                )
            assert answer.status_code in (200, 409, 503), answer.text

        self.run(go())

    @rule(fail=st.booleans())
    def operator_works(self, fail: bool) -> None:
        """The operator makes (or fails to make) the box Core asked for."""

        async def go() -> None:
            held = await self.core.claim_action()
            if held is not None:
                await self.core.report(
                    held,
                    "failed" if fail else "done",
                    "object_refused" if fail else None,
                )

        self.run(go())

    @rule(
        state=st.sampled_from(OBSERVED),
        error_code=st.sampled_from([None, None, "no_room", "box_missing"]),
        ahead=st.sampled_from([False, False, False, True]),
        at_once=st.booleans(),
    )
    def scaler_reads(
        self, state: str, error_code: str | None, ahead: bool, at_once: bool
    ) -> None:
        """The scaler reads the machine's revision and makes its report, which
        lands at once or travels for a while (`deliver`). Now and then it
        carries a revision Core hasn't reached, as a scaler that read a
        replica ahead would."""
        machine = self.run(self._machine())
        revision = machine.revision + (1 if ahead else 0)
        self.reports.append(
            Report(revision, state, error_code if state == "error" else None)
        )
        if at_once:
            self.deliver(pick=len(self.reports) - 1, keep=False)

    @rule(
        state=st.sampled_from(OBSERVED),
        error_code=st.sampled_from([None, None, "no_room", "box_missing"]),
        action=st.sampled_from(["stop", "start", "retry", "click"]),
    )
    def overtaken(self, state: str, error_code: str | None, action: str) -> None:
        """The scaler reads, the owner acts before its report lands, then it
        lands: the race the fence is for, in one step."""
        self.scaler_reads(
            state=state, error_code=error_code, ahead=False, at_once=False
        )
        if action == "click":
            self.owner_clicks_start()
        else:
            self.owner_acts(action=action)
        self.deliver(pick=len(self.reports) - 1, keep=False)

    @precondition(lambda self: self.reports)
    @rule(pick=st.integers(min_value=0), keep=st.booleans())
    def deliver(self, pick: int, keep: bool) -> None:
        """A report lands. Kept, it may land again later."""
        index = pick % len(self.reports)
        report = self.reports[index]
        if keep:
            self.reports[index] = Report(
                report.revision, report.state, report.error_code, report.delivered + 1
            )
        else:
            del self.reports[index]
        if report.delivered:
            note("a report is delivered twice")

        async def go() -> None:
            before = await self._machine()
            body: dict[str, object] = {
                "state": report.state,
                "revision": report.revision,
            }
            if report.error_code is not None:
                body["error_code"] = report.error_code
            answer = await self.core.client.post(
                f"/hosted-controller/machines/{self.machine_id}/observation",
                headers={"Authorization": "Bearer " + CONTROLLER_TOKEN},
                json=body,
            )
            assert answer.status_code == 200, answer.text
            after = await self._machine()
            self._judge(report, before, after)

        self.run(go())

    def _judge(self, report: Report, before: CloudMachine, after: CloudMachine) -> None:
        if report.revision == before.revision:
            if before.state != "stopped" and after.state == "stopped":
                note("a current report stops the box")
            return
        assert (after.revision, after.desired_state) == (
            before.revision,
            before.desired_state,
        ), (
            f"a report for revision {report.revision} changed what Core wants: "
            f"{before.revision}/{before.desired_state} to {after.revision}/{after.desired_state}"
        )
        if report.revision > before.revision:
            note("a report from ahead of Core is ignored")
            assert after.state == before.state, (
                f"a report from revision {report.revision}, ahead of Core's "
                f"{before.revision}, moved the machine from {before.state} to {after.state}"
            )
            return
        note("a stale report is delivered")
        assert after.state in (before.state, "error"), (
            f"a stale report ({report.state} at revision {report.revision}, Core at "
            f"{before.revision}) moved the machine from {before.state} to {after.state}"
        )
        if after.state == "error" and before.state != "error":
            assert report.state == "error" and report.error_code != "box_missing", (
                f"a stale {report.state} report marked the machine failed"
            )
            assert before.state not in STALE_ERROR_IGNORED_STATES, (
                f"a stale error report marked a {before.state} machine failed"
            )
            note("a stale error marks a made box failed")
        elif report.state == "error" and after.state == before.state:
            note("a stale error is ignored")

    @rule()
    def sweep(self) -> None:
        self.run(self.core.sweep())

    @rule(seconds=st.sampled_from([30, 200, 700]))
    def time_passes(self, seconds: int) -> None:
        self.run(self.core.age(timedelta(seconds=seconds)))

    # ── Invariants ────────────────────────────────────────────────────────

    @invariant()
    def revision_only_grows(self) -> None:
        machine = self.run(self._machine())
        assert machine.revision >= self.highest_revision, (
            f"the revision went back from {self.highest_revision} to {machine.revision}"
        )
        self.highest_revision = machine.revision


def machine_on(url: str) -> type[HostedFence]:
    """The machine, on the database at `url`."""
    return type("HostedFenceOn", (HostedFence,), {"url": url})
