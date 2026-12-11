"""The directory mirror under `ORGANIZATION_DIRECTORY=workos`: changes made
in WorkOS to a linked organization's members, applied in Switch
(`organization_mirror.apply_from_directory`).

- **Events.** WorkOS's Events API, polled every `POLL_INTERVAL_SECONDS` from
  the cursor in `directory_event_cursors`, rather than webhooks: ordered,
  resumable, and with no public endpoint or signing secret. An event is only
  a prompt: applying it re-reads the person's current membership from
  WorkOS, so events read out of order, twice, or after a later change all
  end in the same state.
- **Failures.** An event that fails to apply stops the pass, and the next
  pass tries it again, up to `MAX_EVENT_ATTEMPTS` times. Then it is passed
  over and its organization is re-checked in full on every pass until that
  succeeds, so a removal waits on the failure, not on the next daily check.
  An event Switch can't read is logged and passed over.
- **The daily check.** Every `CHECK_INTERVAL_SECONDS`, and when the mirror
  starts, each linked organization's members in WorkOS are compared with
  Switch's and the differences applied: the backstop for events missed or
  from before the mirror ran. One member or organization failing doesn't
  stop the rest; an organization with a failure is re-checked on every pass.
  A Switch member with no WorkOS identity can't be compared, and is logged
  and left. Then every member is added to any of the organization's
  workspaces they are missing from
  (`organization_mirror.ensure_workspace_memberships`).
- **The name.** On `organization.updated` and in the daily check, Switch
  reads the WorkOS organization. If the name changed, Switch stores it and
  writes an audit entry. Switch logs and skips a name that breaks its own
  rules. If `external_id` no longer matches the customer recorded at the
  link, Switch skips the name and records one directory conflict.
- **A deleted WorkOS organization.** Removes nobody: that is too much to take
  away on one event. It is recorded as a directory conflict, which shows the
  organization's admins a notice and counts
  `switch.workos.organization_deleted`, and the mirror stops following the
  organization: no more checks against what WorkOS no longer has. The link
  stays, since the notice reads it; an operator removes the organization.
- **What it reports.** While a process runs it, three gauges, read when the
  metrics are collected so a pass stuck on WorkOS keeps them growing: how
  long since a pass last read the events through (`switch.workos.cursor_age`),
  how long the oldest organization has waited in the recheck
  (`switch.workos.recheck.oldest_age`), and how long since every linked
  organization was last checked in full (`switch.workos.full_check.age`). A
  process that doesn't run it reports none of them, so their absence means
  nobody does.
- **Where the events are read from.** Until the first event, from when the
  mirror started, moved forward on every empty pass so it stays inside what
  WorkOS keeps (90 days). If WorkOS refuses the cursor anyway (the mirror
  was stopped for longer), the mirror starts again from now, says so in the
  log and the server's audit log, and checks every organization in full.

People are matched to WorkOS users by the sign-in identity linking them
(`oidc_identities`, the gateway's issuer and their WorkOS user id). Someone
WorkOS lists who has never signed in to Switch has no account to add, and is
brought in when they first sign in.

One process runs it (`ownership.py`, kind `workos_mirror`), under the fence
it was started with: each change and each move of the cursor is made only
while that hold is still this process's, so a holder taken over without
knowing it stops rather than writing beside the new one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import exists, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import (
    OrganizationAuditAction,
    OrganizationIssueKind,
    ServerAuditAction,
    record_organization_audit_event,
    record_server_audit_event,
)
from switch_core.db.models import (
    DirectoryEventCursor,
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    OwnershipLease,
)
from switch_core.db.session_scope import organization_session
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.db.tenant_lookup import directory_organizations
from switch_core.names import OneLineName
from switch_core.observability.catalogue import (
    WORKOS_CURSOR_AGE,
    WORKOS_FULL_CHECK_AGE,
    WORKOS_ORGANIZATION_DELETED,
    WORKOS_RECHECK_OLDEST_AGE,
    WORKOS_WORKSPACE_SETUP_FAILED,
)
from switch_core.observability.metrics import GaugeReading, metrics
from switch_core.organization_issues import workos_organization_deleted
from switch_core.organization_mirror import (
    MirrorDependencies,
    apply_from_directory,
    ensure_workspace_memberships,
)
from switch_core.ownership import Fence, OwnedKind, Ownership
from switch_core.tenant_context import no_tenant
from switch_core.workos_directory import EventCursorRejected, WorkOSDirectory

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30.0
CHECK_INTERVAL_SECONDS = 24 * 3600.0
MAX_EVENT_ATTEMPTS = 5
# How far back an empty pass leaves where the events are read from, so an
# event WorkOS records a little after the time it carries is not missed.
# Reading one twice changes nothing.
_START_OVERLAP = timedelta(minutes=5)
CURSOR_SOURCE = "workos"
EVENT_TYPES = (
    "organization_membership.created",
    "organization_membership.updated",
    "organization_membership.deleted",
    "organization.updated",
    "organization.deleted",
)
# Events about the organization itself carry its id in `data.id`.
_ORGANIZATION_EVENTS = frozenset({"organization.updated", "organization.deleted"})
FROM_EVENT = "directory_event"
FROM_CHECK = "daily_check"
# `details.kind` of the conflict when `external_id` stops matching the customer.
CUSTOMER_CHANGED = "directory_customer_changed"

_ORGANIZATION_NAME: TypeAdapter[str] = TypeAdapter(OneLineName)

MIRROR_KIND = "workos_mirror"
MIRROR_KEY = "all"


class TakenOver(Exception):
    """The fence the mirror runs under is no longer this process's."""


class WorkOSMirror:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        directory: WorkOSDirectory,
        dependencies: MirrorDependencies,
        leases: OwnershipLeaseStore,
        issuer: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._directory = directory
        self._dependencies = dependencies
        self._leases = leases
        self._issuer = issuer
        self._clock = clock
        self._attempts: dict[str, int] = {}
        # Organizations to check in full on every pass until that succeeds,
        # each with when it started waiting.
        self._recheck: dict[str, float] = {}
        # While this process runs the mirror: since when, and when a pass last
        # read the events through and a full check last finished.
        self._running_since: float | None = None
        self._last_read_through: float | None = None
        self._last_full_check: float | None = None
        # The ids of the organizations linked as of the last pass, read again
        # only when they change, and the WorkOS organization of each one still
        # followed: not one whose WorkOS organization was deleted.
        self._linked_now: dict[str, str] | None = None
        self._linked_ids: set[str] = set()

    async def poll_once(self, fence: Fence) -> int:
        """Re-check what is due, then apply the events since the cursor, page
        by page, moving the cursor past each one. Returns how many events
        were read."""
        cursor = await self._cursor()
        linked = await self._linked()
        if self._recheck:
            await self._check_all(fence, linked, only=set(self._recheck))
        polled_at = datetime.now(UTC)
        try:
            events = await self._directory.events(
                EVENT_TYPES,
                after=cursor.after,
                range_start=cursor.started_at,
            )
        except EventCursorRejected as error:
            await self._restart(fence, cursor, error.message)
            return 0
        read = await self._apply_events(fence, cursor, linked, events, polled_at)
        self._last_read_through = self._clock()
        return read

    async def _apply_events(
        self,
        fence: Fence,
        cursor: DirectoryEventCursor,
        linked: dict[str, str],
        events: list[dict[str, Any]],
        polled_at: datetime,
    ) -> int:
        if not events:
            if cursor.after is None:
                await self._write_cursor(
                    fence, started_at=polled_at - _START_OVERLAP, after=None
                )
            return 0
        following = {workos: own for own, workos in linked.items()}
        read = 0
        after = cursor.after
        while events:
            page_from = after
            for event in events:
                event_id = event.get("id")
                if not isinstance(event_id, str):
                    logger.error(
                        "WorkOS sent an event with no id; passed over: %r", event
                    )
                    continue
                await self._apply_event_or_pass_over(fence, event_id, event, following)
                await self._write_cursor(fence, started_at=None, after=event_id)
                after = event_id
                read += 1
            # A page with no event to move past would be asked for again,
            # and again: leave it to the next pass.
            if after is None or after == page_from:
                return read
            events = await self._directory.events(
                EVENT_TYPES, after=after, range_start=cursor.started_at
            )
        return read

    async def check_once(self, fence: Fence) -> None:
        """Compare every linked organization's members with WorkOS's, and
        apply the differences."""
        await self._check_all(fence, await self._linked(), only=None)
        self._last_full_check = self._clock()

    async def run(self, fence: Fence) -> None:
        """Poll the events every `POLL_INTERVAL_SECONDS`, and check every
        organization when starting and every `CHECK_INTERVAL_SECONDS`, until
        the fence is lost."""
        # What this process knew from an earlier hold may be stale by now;
        # the full check `_run` starts with rebuilds it.
        self._attempts = {}
        self._recheck = {}
        self._linked_now = None
        self._linked_ids = set()
        self._running_since = self._clock()
        self._last_read_through = None
        self._last_full_check = None
        try:
            await self._run(fence)
        finally:
            self._running_since = None

    def readings(self) -> Iterator[GaugeReading]:
        """The mirror's gauges, while this process runs it."""
        since = self._running_since
        if since is None:
            return
        now = self._clock()
        read_through = self._last_read_through
        full_check = self._last_full_check
        yield GaugeReading(
            WORKOS_CURSOR_AGE,
            now - (since if read_through is None else read_through),
            {},
        )
        yield GaugeReading(
            WORKOS_RECHECK_OLDEST_AGE,
            now - min(self._recheck.values()) if self._recheck else 0.0,
            {},
        )
        yield GaugeReading(
            WORKOS_FULL_CHECK_AGE,
            now - (since if full_check is None else full_check),
            {},
        )

    async def _run(self, fence: Fence) -> None:
        with no_tenant():
            since_check = CHECK_INTERVAL_SECONDS
            while True:
                try:
                    if since_check >= CHECK_INTERVAL_SECONDS:
                        since_check = 0.0
                        await self._logged(self.check_once(fence), "daily check")
                    await self._logged(self.poll_once(fence), "events")
                except TakenOver:
                    logger.warning(
                        "WorkOS mirror stopped: another process holds it now"
                    )
                    return
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                since_check += POLL_INTERVAL_SECONDS

    @staticmethod
    async def _logged(work: Awaitable[Any], what: str) -> None:
        try:
            await work
        except TakenOver:
            raise
        except Exception:
            logger.exception("WorkOS mirror %s failed; trying again later", what)

    async def _apply_event_or_pass_over(
        self,
        fence: Fence,
        event_id: str,
        event: dict[str, Any],
        following: dict[str, str],
    ) -> None:
        try:
            await self._apply_event(fence, event, following)
        except TakenOver:
            raise
        except Exception:
            attempts = self._attempts.get(event_id, 0) + 1
            if attempts < MAX_EVENT_ATTEMPTS:
                self._attempts[event_id] = attempts
                raise
            self._attempts.pop(event_id, None)
            organization_id = following.get(_organization_named(event) or "")
            logger.exception(
                "WorkOS event %s failed %d times; passed over, and organization "
                "%s is checked in full until that succeeds",
                event_id,
                attempts,
                organization_id,
            )
            if organization_id is not None:
                self._to_recheck([organization_id])
        else:
            self._attempts.pop(event_id, None)

    async def _apply_event(
        self, fence: Fence, event: dict[str, Any], following: dict[str, str]
    ) -> None:
        data = event.get("data")
        kind = event.get("event")
        workos_organization_id = _organization_named(event)
        if not isinstance(data, dict) or not isinstance(kind, str):
            logger.error(
                "WorkOS sent an event Switch can't read; passed over: %r", event
            )
            return
        organization_id = following.get(workos_organization_id or "")
        if organization_id is None or workos_organization_id is None:
            return
        if kind == "organization.deleted":
            await self._organization_deleted(
                fence, organization_id, workos_organization_id
            )
            following.pop(workos_organization_id, None)
            return
        if kind == "organization.updated":
            await self._copy_name(
                fence, organization_id, workos_organization_id, FROM_EVENT
            )
            return
        subject = data.get("user_id")
        if not isinstance(subject, str):
            logger.error("WorkOS sent a membership event with no user; passed over")
            return
        user_id = (await self._users_of([subject])).get(subject)
        if user_id is None:
            return
        wanted = await self._directory.membership_role(subject, workos_organization_id)
        await self._ensure_held(fence)
        await apply_from_directory(
            self._session_factory,
            self._dependencies,
            organization_id=organization_id,
            workos_organization_id=workos_organization_id,
            user_id=user_id,
            wanted=wanted,
            source=FROM_EVENT,
        )

    async def _check_all(
        self, fence: Fence, linked: dict[str, str], only: set[str] | None
    ) -> None:
        for organization_id, workos_organization_id in linked.items():
            if only is not None and organization_id not in only:
                continue
            try:
                complete = await self._check(
                    fence, organization_id, workos_organization_id
                )
            except TakenOver:
                raise
            except Exception:
                logger.exception(
                    "Checking organization %s against WorkOS failed; checked "
                    "again on the next pass",
                    organization_id,
                )
                complete = False
            if complete:
                self._recheck.pop(organization_id, None)
            else:
                self._to_recheck([organization_id])
        # One unlinked since has nothing left to check.
        for organization_id in set(self._recheck) - set(linked):
            del self._recheck[organization_id]

    async def _check(
        self, fence: Fence, organization_id: str, workos_organization_id: str
    ) -> bool:
        """Apply WorkOS's members and name to the organization. Return True if
        every member difference was applied. A failed difference is logged,
        and the rest still run."""
        in_workos = await self._directory.organization_members(workos_organization_id)
        async with organization_session(
            self._session_factory, organization_id
        ) as session:
            rows = await session.execute(
                select(OrganizationMember.user_id, OrganizationMember.role).where(
                    OrganizationMember.organization_id == organization_id
                )
            )
            in_switch = {user_id: role for user_id, role in rows}
        users = await self._users_of(list(in_workos))
        subjects = await self._subjects_of(list(in_switch))
        wanted: dict[str, str | None] = {
            user_id: in_workos[subject] for subject, user_id in users.items()
        }
        for user_id in in_switch:
            subject = subjects.get(user_id)
            if subject is None:
                logger.error(
                    "User %s is in organization %s but has no WorkOS identity "
                    "to compare; left as they are",
                    user_id,
                    organization_id,
                )
                continue
            wanted.setdefault(user_id, in_workos.get(subject))
        complete = True
        for user_id, role in sorted(wanted.items()):
            if in_switch.get(user_id) == role:
                continue
            await self._ensure_held(fence)
            try:
                await apply_from_directory(
                    self._session_factory,
                    self._dependencies,
                    organization_id=organization_id,
                    workos_organization_id=workos_organization_id,
                    user_id=user_id,
                    wanted=role,
                    source=FROM_CHECK,
                )
            except Exception:
                logger.exception(
                    "Applying WorkOS's membership of user %s in organization %s failed",
                    user_id,
                    organization_id,
                )
                complete = False
        await self._ensure_held(fence)
        try:
            await ensure_workspace_memberships(
                self._session_factory,
                self._dependencies.user_store,
                organization_id,
                user_ids=None,
                source=FROM_CHECK,
            )
        except Exception:
            logger.exception(
                "Adding organization %s's members to its workspaces failed",
                organization_id,
            )
            metrics().increment(WORKOS_WORKSPACE_SETUP_FAILED, {"stage": "daily_check"})
            complete = False
        await self._copy_name(
            fence, organization_id, workos_organization_id, FROM_CHECK
        )
        return complete

    async def _copy_name(
        self,
        fence: Fence,
        organization_id: str,
        workos_organization_id: str,
        source: str,
    ) -> None:
        """Copy the WorkOS name to the organization and write an audit entry.

        If `external_id` no longer matches the organization's customer, record
        one conflict and skip the name. Log and skip a name that breaks
        Switch's name rules.
        """
        in_workos = await self._directory.organization(workos_organization_id)
        external_id = in_workos.get("external_id")
        if not isinstance(external_id, str):
            external_id = None
        await self._ensure_held(fence)
        async with organization_session(
            self._session_factory, organization_id
        ) as session:
            # Lock as the rename route does, so its rename is not audited twice.
            organization = await session.get(
                Organization, organization_id, with_for_update={"key_share": True}
            )
            if organization is None:
                raise RuntimeError(f"Organization {organization_id} is not visible")
            if organization.customer_id is not None and (
                external_id is None
                or external_id.lower() != organization.customer_id.lower()
            ):
                logger.error(
                    "WorkOS organization %s, which organization %s follows, names "
                    "another customer (%s, not %s); its name is not taken",
                    workos_organization_id,
                    organization_id,
                    external_id,
                    organization.customer_id,
                )
                await _report_customer_changed(
                    session,
                    organization_id,
                    workos_organization_id,
                    external_id,
                    source,
                )
                await session.commit()
                return
            try:
                name = _ORGANIZATION_NAME.validate_python(in_workos.get("name"))
            except ValidationError:
                logger.error(
                    "WorkOS organization %s, which organization %s follows, has a "
                    "name Switch refuses; it is not taken",
                    workos_organization_id,
                    organization_id,
                )
                return
            if name == organization.name:
                return
            await record_organization_audit_event(
                session,
                organization_id=organization_id,
                actor_user_id=None,
                action=OrganizationAuditAction.ORGANIZATION_RENAMED,
                target_type="organization",
                target_id=organization_id,
                details={
                    "name": name,
                    "previous_name": organization.name,
                    "source": source,
                },
            )
            organization.name = name
            await session.commit()

    async def _organization_deleted(
        self, fence: Fence, organization_id: str, workos_organization_id: str
    ) -> None:
        """Deleting a linked organization in WorkOS removes nobody here: that
        is too much to take away on one event. It is reported for an operator
        to remove, and no longer followed."""
        logger.error(
            "WorkOS organization %s, which organization %s follows, was deleted; "
            "its members are left as they are",
            workos_organization_id,
            organization_id,
        )
        await self._ensure_held(fence)
        async with organization_session(
            self._session_factory, organization_id
        ) as session:
            await record_organization_audit_event(
                session,
                organization_id=organization_id,
                actor_user_id=None,
                action=OrganizationAuditAction.DIRECTORY_CONFLICT,
                target_type="organization",
                target_id=organization_id,
                details={
                    "source": FROM_EVENT,
                    "kind": OrganizationIssueKind.DIRECTORY_ORGANIZATION_DELETED,
                    "workos_organization_id": workos_organization_id,
                },
            )
            await session.commit()
        metrics().increment(WORKOS_ORGANIZATION_DELETED, {})
        self._recheck.pop(organization_id, None)
        if self._linked_now is not None:
            self._linked_now.pop(organization_id, None)

    async def _restart(
        self, fence: Fence, cursor: DirectoryEventCursor, reason: str
    ) -> None:
        """Start the events again from now, and check every organization in
        full for what fell between."""
        logger.warning(
            "WorkOS refused the mirror's place in its events (after %s, from %s): "
            "%s; starting again from now and checking every organization",
            cursor.after,
            cursor.started_at.isoformat(),
            reason,
        )
        await self._write_cursor(fence, started_at=datetime.now(UTC), after=None)
        with no_tenant():
            async with self._session_factory() as session:
                await record_server_audit_event(
                    session,
                    actor_user_id=None,
                    action=ServerAuditAction.DIRECTORY_EVENTS_RESTARTED,
                    target_type="directory",
                    target_id=CURSOR_SOURCE,
                    details={
                        "after": cursor.after,
                        "started_at": cursor.started_at.isoformat(),
                        "reason": reason,
                    },
                )
                await session.commit()
        self._to_recheck(await self._linked())

    async def _linked(self) -> dict[str, str]:
        """Each linked organization's WorkOS organization, by its id. Which
        organizations are linked is read on every pass, in one lookup; each
        one's WorkOS organization only when that list changes, one short
        session each, since an organization is readable only bound to it (a
        link is never changed in place: `workos_linking.py` refuses). An
        organization linked since the last pass is checked in full: an
        operator links it from another process, and its members would
        otherwise wait for the daily check. One whose WorkOS organization was
        deleted is not followed."""
        ids = await directory_organizations(self._session_factory)
        if self._linked_now is not None and set(ids) == self._linked_ids:
            return self._linked_now
        linked: dict[str, str] = {}
        for organization_id in ids:
            async with organization_session(
                self._session_factory, organization_id
            ) as session:
                workos_organization_id = await session.scalar(
                    select(Organization.workos_organization_id).where(
                        Organization.id == organization_id
                    )
                )
                if workos_organization_id is None or await workos_organization_deleted(
                    session, organization_id, workos_organization_id
                ):
                    continue
            linked[organization_id] = workos_organization_id
        if self._linked_now is not None:
            self._to_recheck(set(linked) - self._linked_ids)
        self._linked_now = linked
        self._linked_ids = set(ids)
        return linked

    def _to_recheck(self, organization_ids: Iterable[str]) -> None:
        """Check `organization_ids` in full on every pass; one already waiting
        keeps the time it started."""
        now = self._clock()
        for organization_id in organization_ids:
            self._recheck.setdefault(organization_id, now)

    async def _users_of(self, subjects: list[str]) -> dict[str, str]:
        """The Switch account linked to each of WorkOS users `subjects` that
        has one."""
        if not subjects:
            return {}
        with no_tenant():
            async with self._session_factory() as session:
                rows = await session.execute(
                    select(OidcIdentity.sub, OidcIdentity.user_id).where(
                        OidcIdentity.iss == self._issuer,
                        OidcIdentity.sub.in_(subjects),
                    )
                )
                return {sub: user_id for sub, user_id in rows}

    async def _subjects_of(self, user_ids: list[str]) -> dict[str, str]:
        """The WorkOS user each of `user_ids` signs in as, where linked."""
        if not user_ids:
            return {}
        with no_tenant():
            async with self._session_factory() as session:
                rows = await session.execute(
                    select(OidcIdentity.user_id, OidcIdentity.sub).where(
                        OidcIdentity.iss == self._issuer,
                        OidcIdentity.user_id.in_(user_ids),
                    )
                )
                return {user_id: sub for user_id, sub in rows}

    async def _cursor(self) -> DirectoryEventCursor:
        """The cursor, made on the mirror's first run: events are read from
        then on, and the daily check covers what came before."""
        with no_tenant():
            async with self._session_factory() as session:
                await session.execute(
                    insert(DirectoryEventCursor)
                    .values(
                        source=CURSOR_SOURCE,
                        after=None,
                        started_at=datetime.now(UTC),
                    )
                    .on_conflict_do_nothing(index_elements=["source"])
                )
                await session.commit()
                cursor = await session.get(DirectoryEventCursor, CURSOR_SOURCE)
                assert cursor is not None
                session.expunge(cursor)
                return cursor

    async def _write_cursor(
        self, fence: Fence, *, started_at: datetime | None, after: str | None
    ) -> None:
        """Set the cursor to `after` (and `started_at`, when given), in one
        statement that writes only while `fence` holds."""
        values: dict[str, Any] = {"after": after, "updated_at": datetime.now(UTC)}
        if started_at is not None:
            values["started_at"] = started_at
        with no_tenant():
            async with self._session_factory() as session:
                written = await session.execute(
                    update(DirectoryEventCursor)
                    .where(DirectoryEventCursor.source == CURSOR_SOURCE, _holds(fence))
                    .values(**values)
                    .returning(DirectoryEventCursor.source)
                )
                if written.first() is None:
                    raise TakenOver()
                await session.commit()

    async def _ensure_held(self, fence: Fence) -> None:
        """Raise `TakenOver` unless `fence` is still this process's, before a
        change it must not make beside a new holder."""
        with no_tenant():
            async with self._session_factory() as session:
                held = await self._leases.held(
                    session,
                    kind=fence.kind,
                    tokens={fence.key: fence.token},
                    process_id=fence.process_id,
                )
        if fence.key not in held:
            raise TakenOver()


def _holds(fence: Fence) -> Any:
    return exists().where(
        OwnershipLease.kind == fence.kind,
        OwnershipLease.key == fence.key,
        OwnershipLease.token == fence.token,
        OwnershipLease.process_id == fence.process_id,
    )


def _organization_named(event: dict[str, Any]) -> str | None:
    """The WorkOS organization an event is about."""
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    key = "id" if event.get("event") in _ORGANIZATION_EVENTS else "organization_id"
    value = data.get(key)
    return value if isinstance(value, str) else None


async def _report_customer_changed(
    session: AsyncSession,
    organization_id: str,
    workos_organization_id: str,
    external_id: str | None,
    source: str,
) -> None:
    """Record the customer conflict in the caller's transaction.

    Record it once for each `external_id`. Every event and daily check finds
    the conflict again until WorkOS is corrected.
    """
    reported = OrganizationAuditEvent.details["external_id"].astext
    already = await session.scalar(
        select(OrganizationAuditEvent.id)
        .where(
            OrganizationAuditEvent.organization_id == organization_id,
            OrganizationAuditEvent.action == OrganizationAuditAction.DIRECTORY_CONFLICT,
            OrganizationAuditEvent.details["kind"].astext == CUSTOMER_CHANGED,
            reported.is_(None) if external_id is None else reported == external_id,
        )
        .limit(1)
    )
    if already is not None:
        return
    await record_organization_audit_event(
        session,
        organization_id=organization_id,
        actor_user_id=None,
        action=OrganizationAuditAction.DIRECTORY_CONFLICT,
        target_type="organization",
        target_id=organization_id,
        details={
            "source": source,
            "kind": CUSTOMER_CHANGED,
            "workos_organization_id": workos_organization_id,
            "external_id": external_id,
        },
    )


def own_workos_mirror(ownership: Ownership, mirror: WorkOSMirror) -> OwnedKind:
    """Register the mirror as owned work, wanted by this process; it runs here
    only while it holds it."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str, fence: Fence) -> None:
        task = asyncio.create_task(mirror.run(fence), name="workos-mirror")
        running[key] = task
        task.add_done_callback(lambda done: ended(key, fence, done))

    def ended(key: str, fence: Fence, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        error = task.exception()
        if error is None:
            # Returned on its own: taken over, which the next balance settles.
            running.pop(key, None)
            return
        logger.error("WorkOS mirror stopped unexpectedly; restarting", exc_info=error)
        launch(key, fence)

    async def start(key: str, fence: Fence) -> None:
        launch(key, fence)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(MIRROR_KIND, start=start, stop=stop)
    kind.want(MIRROR_KEY)
    return kind
