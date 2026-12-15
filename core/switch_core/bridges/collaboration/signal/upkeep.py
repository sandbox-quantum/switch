"""Looking after the server's Signal daemon: one process, every few minutes.

Owned work (`ownership.py`), so one replica runs it however many there are.
Each pass:

1. **Ends abandoned links.** A link whose process died stops renewing its
   heartbeat; past its expiry it is ended as expired, and a lease past its
   expiry is removed. (A lapsed lease is already free to take; removing it
   only tidies.) An official link the phone finished that still names no
   connection after `UNBRIDGED_FOR` lost its process while making one: it is
   given the connection its account's install has, or failed.
2. **Checks the installed accounts are on the daemon.** An installed account
   the daemon does not list may only have failed its check as the daemon
   started, so the first miss is the operator's: an error in the log and a
   metric. Still missing on the next pass, the workspace is told to link it
   again (`RELINK_NEEDED_SINCE` on the install, which the bridge's attention
   reads). The install stays active, so linking the same account again finds
   it and refreshes it. An unreachable daemon is the operator's alone.
3. **Deletes what Switch linked and nothing uses**, holding the daemon's link
   lease throughout, so no link starts while it deletes, and under the
   security model's rules:
   - only an account a link flow of the official app recorded, so never one
     Switch did not create. A phone can still finish a link after Switch
     stopped waiting on it (the process stopped, and signal-cli kept the
     code), which leaves an account no flow recorded: one that first shows up
     on the daemon within `ATTRIBUTION_WINDOW` of exactly one official link
     that ended with no account is recorded on that link, and is deleted
     under these same rules once its grace passes;
   - only with no active install anywhere: every workspace is read in turn,
     because a read with none bound sees nothing and would delete everything;
   - only once every flow that linked it ended more than `ORPHAN_GRACE`
     ago, and never while any link holds the daemon (a pass that finds the
     lease taken deletes nothing);
   - never on a pass whose reads look partial: the daemon listing an entry
     with no ACI, or a workspace that could not be read;
   - and never more than `MAX_DELETIONS_PER_PASS` in a pass: a pass that
     would delete more deletes none and says so.
4. **Deletes accounts never confirmed from their phone** (the adapter's
   `CONFIRMATION_DEADLINE`): someone may have linked a personal Signal, and
   our copy of it is what receives their messages. Only where the account's
   install belongs to that connection, in its workspace. The connection
   stays, and tells its admin to disconnect and start over; linking the same
   account again into it is refused, since its code would still be overdue.
5. **Prunes ended links** after `ENDED_FLOW_RETENTION`, except an official
   one whose account is still on the daemon: that row is what lets step 3
   delete it once nothing holds it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.signal.adapter import CONFIRMATION_DEADLINE
from switch_core.bridges.collaboration.signal.daemon import (
    FINISH_LINK_TIMEOUT,
    AccountListing,
    SignalAccount,
    SignalDaemon,
    SignalDaemonError,
    normalize_aci,
)
from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    PLATFORM,
    RELINK_NEEDED_SINCE,
    overdue_unconfirmed_account,
)
from switch_core.db.models import CollaborationBridge, MessagingLinkFlow
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.messaging_link_flow_store import (
    ENDED_FLOW_RETENTION,
    LINK_LINKED,
    LINK_WAITING,
    MessagingLinkFlowStore,
)
from switch_core.db.stores.messaging_link_lease_store import (
    SERVER_DAEMON,
    UPKEEP_HOLDER,
    MessagingLinkLeaseStore,
)
from switch_core.db.tenant_lookup import all_tenant_ids, tenant_of_messaging_install
from switch_core.observability.catalogue import (
    SIGNAL_ACCOUNTS_DELETED,
    SIGNAL_ACCOUNTS_MISSING,
    SIGNAL_DAEMON_REACHABLE,
)
from switch_core.observability.metrics import GaugeReading, metrics
from switch_core.ownership import Fence, OwnedKind, Ownership
from switch_core.tenant_context import no_tenant

logger = logging.getLogger(__name__)

UPKEEP_KIND = "signal_upkeep"
UPKEEP_KEY = "server"

#: How often a pass runs.
INTERVAL_SECONDS = 180.0

#: How long a link waiting for its phone may go without a heartbeat before
#: its process counts as gone. The waiting task beats every ten seconds.
HEARTBEAT_STALE = timedelta(seconds=60)

#: How long after its link ended an account nothing uses is left alone.
ORPHAN_GRACE = timedelta(hours=1)

#: The most accounts one pass deletes. More than this at once is not what
#: abandoned links look like, so the pass deletes none.
MAX_DELETIONS_PER_PASS = 3

#: How long an official link may stay linked naming no connection before its
#: process counts as gone. Making the connection takes seconds.
UNBRIDGED_FOR = timedelta(minutes=5)

#: The error a link left that way ends with.
UNBRIDGED_ERROR = (
    "Switch stopped while setting up this connection, so it wasn't made. Try again."
)

#: When an account the daemon gained can be the phone finishing a link Switch
#: stopped waiting on: from its code being made until signal-cli gives up on
#: it, plus one pass, since a pass is when the account is first seen.
ATTRIBUTION_WINDOW = timedelta(seconds=FINISH_LINK_TIMEOUT + INTERVAL_SECONDS)

#: How long an account first seen is tried against the links that ended: the
#: link the phone finished may not be ended yet when it shows up.
ATTRIBUTE_FOR = timedelta(minutes=15)

#: How long a pass holds the daemon's link lease while it deletes.
SWEEP_LEASE_TTL = timedelta(minutes=2)


@dataclass
class UpkeepPass:
    """What one pass did, for the log and for tests."""

    reachable: bool = False
    expired_links: list[str] = field(default_factory=list)
    bridged_links: list[str] = field(default_factory=list)
    failed_links: list[str] = field(default_factory=list)
    lapsed_leases: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    relink_needed: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    attributed: list[str] = field(default_factory=list)
    daemon_busy: bool = False
    deleted_abandoned: list[str] = field(default_factory=list)
    deleted_unconfirmed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    pruned_links: int = 0


@dataclass(frozen=True)
class _Install:
    tenant_id: str
    id: str
    aci: str
    bridge_id: str | None
    platform_data: Mapping[str, object]


@dataclass(frozen=True)
class _Deletion:
    """An account to delete, and the workspace whose install must hold it
    when it is deleted: none for an abandoned one."""

    aci: str
    holder: str | None


class SignalUpkeep:
    def __init__(
        self,
        *,
        daemon: SignalDaemon,
        session_factory: async_sessionmaker[AsyncSession],
        installs: MessagingInstallStore,
        flows: MessagingLinkFlowStore,
        leases: MessagingLinkLeaseStore,
    ) -> None:
        self._daemon = daemon
        self._session_factory = session_factory
        self._installs = installs
        self._flows = flows
        self._leases = leases
        self._running = False
        self._reachable: bool | None = None
        self._missing = 0
        #: The ACIs the last listing named; None before this process read one.
        self._listed: set[str] | None = None
        #: When each account not on the listing before it first showed up.
        self._appeared: dict[str, datetime] = {}

    def readings(self) -> Iterator[GaugeReading]:
        """Whether the daemon answered the last pass, and how many installed
        accounts it was missing; only while this process runs the upkeep,
        and once a pass has run."""
        if not self._running or self._reachable is None:
            return
        yield GaugeReading(SIGNAL_DAEMON_REACHABLE, 1.0 if self._reachable else 0.0, {})
        if self._reachable:
            yield GaugeReading(SIGNAL_ACCOUNTS_MISSING, float(self._missing), {})

    async def run(self) -> None:
        """Pass after pass until cancelled. One pass failing is logged and
        the next one runs on time."""
        self._running = True
        try:
            with no_tenant():
                while True:
                    try:
                        await self.run_once()
                    except Exception:
                        logger.exception("Signal daemon upkeep pass failed")
                    await asyncio.sleep(INTERVAL_SECONDS)
        finally:
            self._running = False
            self._reachable = None

    async def run_once(self) -> UpkeepPass:
        done = UpkeepPass()
        await self._end_abandoned_links(done)
        try:
            listing = await self._daemon.account_listing()
        except (SignalDaemonError, httpx.HTTPError) as exc:
            self._reachable = False
            logger.error(
                "The server's Signal daemon did not answer its health check "
                "(%r): no workspace on the official Signal app sends or "
                "receives until it does",
                exc,
            )
            return done
        self._reachable = done.reachable = True
        self._note_appearances(listing)
        installs, complete = await self._active_installs()
        await self._check_health(listing, installs, done)
        if listing.unreadable:
            logger.error(
                "The server's Signal daemon listed %d account(s) with no ACI; "
                "deleting nothing this pass",
                listing.unreadable,
            )
            return done
        if not complete:
            logger.error(
                "Not every workspace's Signal install could be read; deleting "
                "nothing this pass"
            )
            return done
        await self._prune(listing, done)
        await self._sweep(listing, installs, done)
        return done

    # ── Links ────────────────────────────────────────────────────────────────

    async def _end_abandoned_links(self, done: UpkeepPass) -> None:
        now = datetime.now(UTC)
        stale_before = now - HEARTBEAT_STALE
        unbridged_before = now - UNBRIDGED_FOR
        for flow in await self._flows.expired_across_workspaces(
            self._session_factory, platform=PLATFORM
        ):
            if flow.status == LINK_LINKED:
                if flow.mode == "official" and flow.updated_at <= unbridged_before:
                    await self._settle_unbridged(flow, done)
                continue
            last_seen = flow.heartbeat_at or flow.created_at
            if flow.status != LINK_WAITING or last_seen > stale_before:
                continue
            async with tenant_session(self._session_factory, flow.tenant_id) as session:
                ended = await self._flows.expire(session, flow.id)
                await session.commit()
            if ended is not None:
                done.expired_links.append(flow.id)
                logger.warning(
                    "Ended Signal link %s in workspace %s as expired: the process "
                    "waiting on its phone stopped",
                    flow.id,
                    flow.tenant_id,
                )
        async with self._session_factory() as session:
            done.lapsed_leases = await self._leases.delete_lapsed(session)
            await session.commit()
        for daemon in done.lapsed_leases:
            logger.info("Removed the lapsed link lease on Signal daemon %s", daemon)

    async def _settle_unbridged(
        self, flow: MessagingLinkFlow, done: UpkeepPass
    ) -> None:
        """An official link the phone finished that names no connection: the
        process making it stopped. It is given the connection its account's
        install has, where one was made; otherwise it fails, and the account
        is deleted once nothing holds it."""
        async with tenant_session(self._session_factory, flow.tenant_id) as session:
            install = (
                None
                if flow.account_aci is None
                else await self._installs.get_for_workspace(
                    session, platform=PLATFORM, external_workspace_id=flow.account_aci
                )
            )
            if install is not None and install.bridge_id is not None:
                settled = await self._flows.set_bridge(
                    session, flow.id, install.bridge_id
                )
                into, outcome = done.bridged_links, f"given bridge {install.bridge_id}"
            else:
                settled = await self._flows.fail_unbridged(
                    session, flow.id, error=UNBRIDGED_ERROR
                )
                into, outcome = done.failed_links, "failed"
            await session.commit()
        if settled is None:
            return
        into.append(flow.id)
        logger.warning(
            "Signal link %s of workspace %s linked the phone and named no "
            "connection for %s; its process stopped while making one. It was %s",
            flow.id,
            flow.tenant_id,
            UNBRIDGED_FOR,
            outcome,
        )

    # ── Health ───────────────────────────────────────────────────────────────

    async def _active_installs(self) -> tuple[list[_Install], bool]:
        """Every workspace's live Signal install, each workspace read in turn,
        and whether every one could be."""
        found: list[_Install] = []
        complete = True
        for tenant_id in sorted(await all_tenant_ids(self._session_factory)):
            try:
                async with tenant_session(self._session_factory, tenant_id) as session:
                    rows = await self._installs.list_active(session, platform=PLATFORM)
            except Exception:
                complete = False
                logger.exception(
                    "Could not read workspace %s's Signal install", tenant_id
                )
                continue
            found.extend(
                _Install(
                    tenant_id=tenant_id,
                    id=row.id,
                    aci=row.external_workspace_id,
                    bridge_id=row.bridge_id,
                    platform_data=dict(row.platform_data),
                )
                for row in rows
            )
        return found, complete

    async def _check_health(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        present = {account.aci for account in listing.accounts}
        now = datetime.now(UTC).isoformat()
        for install in installs:
            missed = install.platform_data.get(ACCOUNT_MISSING_SINCE)
            told = install.platform_data.get(RELINK_NEEDED_SINCE)
            if normalize_aci(install.aci) in present:
                if missed or told:
                    await self._remember(
                        install,
                        {ACCOUNT_MISSING_SINCE: None, RELINK_NEEDED_SINCE: None},
                    )
                    done.recovered.append(install.aci)
                    logger.warning(
                        "Signal account %s of workspace %s is back on the "
                        "server's daemon",
                        install.aci,
                        install.tenant_id,
                    )
                continue
            done.missing.append(install.aci)
            if not missed:
                await self._remember(install, {ACCOUNT_MISSING_SINCE: now})
                logger.error(
                    "The server's Signal daemon does not have account %s, which "
                    "workspace %s installed. It may have failed its check as the "
                    "daemon started: check the daemon's log, and restart it. The "
                    "workspace is told to link it again if it is still missing "
                    "on the next check.",
                    install.aci,
                    install.tenant_id,
                )
            elif not told:
                await self._remember(install, {RELINK_NEEDED_SINCE: now})
                done.relink_needed.append(install.aci)
                logger.error(
                    "Signal account %s of workspace %s is still missing from the "
                    "server's daemon (since %s); the workspace is told to link "
                    "it again",
                    install.aci,
                    install.tenant_id,
                    missed,
                )
        self._missing = len(done.missing)

    async def _remember(self, install: _Install, facts: Mapping[str, object]) -> None:
        async with tenant_session(self._session_factory, install.tenant_id) as session:
            await self._installs.remember(
                session, install_id=install.id, platform_data=facts
            )
            await session.commit()

    # ── Pruning ──────────────────────────────────────────────────────────────

    async def _prune(self, listing: AccountListing, done: UpkeepPass) -> None:
        on_daemon = frozenset(account.aci for account in listing.accounts)
        for tenant_id in sorted(await all_tenant_ids(self._session_factory)):
            async with tenant_session(self._session_factory, tenant_id) as session:
                done.pruned_links += await self._flows.prune_ended(
                    session,
                    platform=PLATFORM,
                    older_than=ENDED_FLOW_RETENTION,
                    daemon_accounts=on_daemon,
                )
                await session.commit()

    # ── Deleting ─────────────────────────────────────────────────────────────

    def _note_appearances(self, listing: AccountListing) -> None:
        """Note when each account first shows up on the daemon, from the
        second listing this process reads: what the first names may have been
        there for any length of time."""
        now = datetime.now(UTC)
        listed = {account.aci for account in listing.accounts}
        if self._listed is not None:
            for aci in listed - self._listed:
                self._appeared.setdefault(aci, now)
        self._appeared = {
            aci: at
            for aci, at in self._appeared.items()
            if aci in listed and now - at <= ATTRIBUTE_FOR
        }
        self._listed = listed

    async def _sweep(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        """Every deletion of the pass, holding the daemon's link lease, so no
        link starts, and makes an account, between deciding and deleting."""
        sweep_id = f"upkeep-{uuid.uuid4()}"
        async with self._session_factory() as session:
            taken = await self._leases.try_acquire(
                session,
                daemon=SERVER_DAEMON,
                flow_id=sweep_id,
                holder=UPKEEP_HOLDER,
                ttl=SWEEP_LEASE_TTL,
            )
            await session.commit()
        if not taken:
            done.daemon_busy = True
            logger.info(
                "A link holds the server's Signal daemon; deleting no accounts "
                "this pass"
            )
            return
        try:
            await self._delete_abandoned(listing, installs, done)
            await self._delete_unconfirmed(listing, installs, done)
        finally:
            async with self._session_factory() as session:
                await self._leases.release(
                    session,
                    daemon=SERVER_DAEMON,
                    flow_id=sweep_id,
                    holder=UPKEEP_HOLDER,
                )
                await session.commit()

    async def _delete_abandoned(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        installed = {normalize_aci(install.aci) for install in installs}
        # Every flow that linked each account, own ones included: an own
        # daemon's account is never on this one, but a flow touching the
        # account at all, recently or still waiting, keeps it.
        recorded: dict[str, list[MessagingLinkFlow]] = {}
        for flow in await self._flows.with_accounts_across_workspaces(
            self._session_factory, platform=PLATFORM
        ):
            aci = normalize_aci(flow.account_aci or "")
            if aci is not None:
                recorded.setdefault(aci, []).append(flow)
        unrecorded = [
            account
            for account in listing.accounts
            if account.aci not in installed
            and not any(
                flow.mode == "official" for flow in recorded.get(account.aci, [])
            )
        ]
        attributed = await self._attribute(unrecorded, done)
        grace_from = datetime.now(UTC) - ORPHAN_GRACE
        candidates: list[_Deletion] = []
        for account in listing.accounts:
            if account.aci in installed or account.aci in attributed:
                continue
            flows = recorded.get(account.aci, [])
            if not any(flow.mode == "official" for flow in flows):
                continue
            if any(
                flow.status == LINK_WAITING or flow.updated_at > grace_from
                for flow in flows
            ):
                continue
            candidates.append(_Deletion(aci=account.aci, holder=None))
        unknown = len(unrecorded) - len(attributed)
        if unknown:
            logger.warning(
                "The server's Signal daemon has %d account(s) with no install "
                "that no link of Switch's made; leaving them alone",
                unknown,
            )
        await self._delete(candidates, "abandoned_link", done.deleted_abandoned, done)

    async def _attribute(
        self, unrecorded: list[SignalAccount], done: UpkeepPass
    ) -> set[str]:
        """Record each account no link recorded on the official link it can
        only have come from: one that ended with no account, whose window
        covers when the account first showed up, and that no other such
        account could have come from. The ACIs recorded."""
        appeared = [
            (account, self._appeared[account.aci])
            for account in unrecorded
            if account.aci in self._appeared
        ]
        if not appeared:
            return set()
        ended = await self._flows.ended_without_account_across_workspaces(
            self._session_factory,
            platform=PLATFORM,
            since=ATTRIBUTE_FOR + ATTRIBUTION_WINDOW,
        )
        matches = {
            account.aci: [
                flow
                for flow in ended
                if flow.created_at <= seen_at <= flow.created_at + ATTRIBUTION_WINDOW
            ]
            for account, seen_at in appeared
        }
        claims: dict[str, int] = {}
        for flows in matches.values():
            for flow in flows:
                claims[flow.id] = claims.get(flow.id, 0) + 1
        attributed: set[str] = set()
        for account, _ in appeared:
            flows = matches[account.aci]
            if not flows:
                continue
            del self._appeared[account.aci]
            if len(flows) > 1 or claims[flows[0].id] > 1:
                logger.warning(
                    "Signal account %s showed up on the server's daemon when "
                    "more than one link could have made it; leaving it alone",
                    account.aci,
                )
                continue
            (flow,) = flows
            async with tenant_session(self._session_factory, flow.tenant_id) as session:
                await self._flows.set_account(
                    session,
                    flow.id,
                    account_aci=account.aci,
                    account_number=account.number,
                )
                await session.commit()
            attributed.add(account.aci)
            done.attributed.append(account.aci)
            logger.warning(
                "Signal account %s showed up on the server's daemon after link "
                "%s of workspace %s stopped waiting on the phone; recorded it on "
                "that link, so it is deleted once nothing holds it",
                account.aci,
                flow.id,
                flow.tenant_id,
            )
        return attributed

    async def _delete_unconfirmed(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        present = {account.aci for account in listing.accounts}
        holders = {normalize_aci(install.aci): install for install in installs}
        overdue_before = datetime.now(UTC) - CONFIRMATION_DEADLINE
        candidates: list[_Deletion] = []
        for tenant_id in sorted(await all_tenant_ids(self._session_factory)):
            async with tenant_session(self._session_factory, tenant_id) as session:
                bridges = list(
                    await session.scalars(
                        select(CollaborationBridge).where(
                            CollaborationBridge.tenant_id == tenant_id,
                            CollaborationBridge.type == PLATFORM,
                        )
                    )
                )
            for bridge in bridges:
                aci = overdue_unconfirmed_account(bridge, overdue_before)
                if aci is None or aci not in present:
                    continue
                install = holders.get(aci)
                if (
                    install is None
                    or install.tenant_id != tenant_id
                    or install.bridge_id != bridge.id
                ):
                    logger.warning(
                        "Signal connection %s of workspace %s was never "
                        "confirmed, but account %s is not its install's; "
                        "leaving the account alone",
                        bridge.id,
                        tenant_id,
                        aci,
                    )
                    continue
                candidates.append(_Deletion(aci=aci, holder=tenant_id))
        await self._delete(candidates, "unconfirmed", done.deleted_unconfirmed, done)

    async def _delete(
        self,
        candidates: list[_Deletion],
        reason: str,
        deleted: list[str],
        done: UpkeepPass,
    ) -> None:
        if not candidates:
            return
        acis = [candidate.aci for candidate in candidates]
        if len(candidates) > MAX_DELETIONS_PER_PASS:
            done.refused.extend(acis)
            logger.error(
                "The Signal daemon upkeep would delete %d accounts (%s) in one "
                "pass, more than the %d it may; deleting none. Check the "
                "daemon and the install records: %s",
                len(candidates),
                reason,
                MAX_DELETIONS_PER_PASS,
                ", ".join(acis),
            )
            return
        for candidate in candidates:
            holder = await tenant_of_messaging_install(
                self._session_factory, PLATFORM, candidate.aci
            )
            if holder != candidate.holder:
                logger.warning(
                    "Not deleting Signal account %s (%s): its install changed "
                    "hands during this pass (now workspace %s)",
                    candidate.aci,
                    reason,
                    holder,
                )
                continue
            try:
                await self._daemon.delete_local_account_data(candidate.aci)
            except (SignalDaemonError, httpx.HTTPError):
                logger.exception(
                    "Could not delete Signal account %s (%s)", candidate.aci, reason
                )
                continue
            deleted.append(candidate.aci)
            metrics().increment(SIGNAL_ACCOUNTS_DELETED, {"reason": reason})
            logger.warning(
                "Deleted Signal account %s from the server's daemon (%s)",
                candidate.aci,
                reason,
            )


def own_signal_upkeep(ownership: Ownership, upkeep: SignalUpkeep) -> OwnedKind:
    """Register the upkeep as owned work, wanted by this process; it runs
    here only while it holds it."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(upkeep.run(), name="signal-upkeep")
        running[key] = task
        task.add_done_callback(lambda done: ended(key, done))

    def ended(key: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        logger.error(
            "Signal daemon upkeep stopped unexpectedly; restarting",
            exc_info=task.exception(),
        )
        launch(key)

    async def start(key: str, fence: Fence) -> None:
        launch(key)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(UPKEEP_KIND, start=start, stop=stop)
    kind.want(UPKEEP_KEY)
    return kind
