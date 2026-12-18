"""Looking after Signal links on every server that offers Signal, and the
server's own Signal daemon where it runs one: one process, every few minutes.

Owned work (`ownership.py`), so one replica runs it however many there are.
What a pass needs from the last one is in the database
(`messaging_daemon_store.py`), not in memory, so a pass on a process that
just took the work over, or took it back, carries on where the last left off.
Each pass:

1. **Ends abandoned links**, on any server. A link whose process died stops
   renewing its heartbeat; past its expiry it is ended as expired, and a
   lease past its expiry is removed. (A lapsed lease is already free to
   take; removing it only tidies.) An official link the phone finished that
   never named a connection after `UNBRIDGED_FOR` lost its process while
   making one: it is given the connection its account's install has, or
   failed. One whose connection was made and since disconnected is left as
   it is. Where the server runs no daemon of its own, the pass then prunes
   ended links (step 7) and stops.
2. **Checks the installed accounts are on the daemon.** An installed account
   the daemon does not list may only have failed its check as the daemon
   started, so the first miss is the operator's: an error in the log and a
   metric. Still missing on the next pass, the workspace is told to link it
   again (`RELINK_NEEDED_SINCE` on the install, which the bridge's attention
   reads). The install stays active, so linking the same account again finds
   it and refreshes it. An account this upkeep deleted as unconfirmed (step
   5) is not missing: it is gone on purpose. An unreachable daemon is the
   operator's alone.
3. **Notes the listing**: an account not on the last listing showed up
   between the two, which is what traces it to a link (step 4). An account
   gone from it is forgotten only once it has been gone for
   `KEPT_MISSING`: an account that failed its check as the daemon started
   is still on the volume, and back once the daemon restarts, neither new
   nor forgotten. One no workspace installed is the operator's when it
   first goes (step 2 tells them of installed ones): a warning naming it,
   since the record that a link of Switch's made it is what lets step 4
   delete it once it is back. Not one Switch deleted (a disconnect, a link
   it stopped waiting on, steps 4 to 6), which counts as missing from then
   on. One Switch ended that the daemon could not load to delete is never
   forgotten: step 4 deletes it whenever the daemon lists it again, and
   step 6 asks the daemon again while it does not.
4. **Deletes what Switch linked and nothing uses**, holding the daemon's link
   lease throughout, so no link starts while it decides and deletes, and
   under the security model's rules:
   - only an account a link of the official app made, so never one Switch
     did not create. Each such link records its account apart from its flow
     and workspace (`messaging_daemon_accounts.linked_at`), so a workspace
     deleted meanwhile does not hide it. A phone can still finish a link
     after Switch stopped waiting on it (the process stopped, and
     signal-cli kept the code), which leaves an account no link recorded:
     one that showed up on the daemon when exactly one official link with
     no account could have made it, and no link still waiting could have,
     is recorded then, and deleted under these same rules once its grace
     passes;
   - only with no active install anywhere: every workspace is read in turn,
     because a read with none bound sees nothing and would delete everything;
   - only once every flow that linked it ended, and it was recorded, more
     than `ORPHAN_GRACE` ago;
   - never while any link holds the daemon: a pass that finds the lease
     taken waits for that link to let go, for up to `SWEEP_WAIT`, and no
     new link starts meanwhile;
   - never on a pass whose reads look partial: the daemon listing an entry
     with no ACI, or a workspace that could not be read;
   - and never more than `MAX_DELETIONS_PER_PASS` in a pass, counting steps
     5 and 6 too: more due than that deletes the longest due and logs an
     error, and later passes delete the rest.
5. **Deletes accounts never confirmed from their phone** (the adapter's
   `CONFIRMATION_DEADLINE`): someone may have linked a personal Signal, and
   our copy of it is what receives their messages. Only where the account's
   install belongs to that connection, in its workspace, and only while the
   connection is still unconfirmed when it is deleted. The install is marked
   (`UNCONFIRMED_DELETED_AT`) and the connection stays, telling its admin to
   disconnect and start over; linking the same account again into it is
   refused, since its code would still be overdue.
6. **Asks again to delete accounts Switch ended that the daemon could not
   delete**, while the daemon leaves them out, under step 4's lease, its
   check that no workspace installed the account, and its cap: each at most
   once every `ASK_AGAIN_AFTER`. signal-cli deletes the account's files once
   it can open them, and where they are gone (an operator moved them off
   the volume) makes an empty account and deletes that, so either way the
   account is deleted and forgotten like any other Switch deleted.
7. **Prunes ended links** after `ENDED_FLOW_RETENTION`, except an official
   one whose account is still on the daemon.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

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
    UNCONFIRMED_DELETED_AT,
    overdue_unconfirmed_account,
)
from switch_core.db.models import CollaborationBridge, MessagingLinkFlow
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_daemon_store import MessagingDaemonStore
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

#: The most accounts one pass deletes, of both kinds together, and asks
#: again to delete. More due at once is not what abandoned links and
#: forgotten confirmations look like, so the pass deletes the longest due,
#: logs an error, and leaves the rest to later passes.
MAX_DELETIONS_PER_PASS = 3

#: How long an official link may stay linked naming no connection before its
#: process counts as gone. Making the connection takes seconds.
UNBRIDGED_FOR = timedelta(minutes=5)

#: The error a link left that way ends with.
UNBRIDGED_ERROR = (
    "Switch stopped while setting up this connection, so it wasn't made. Try again."
)

#: How long after a link's code was made the phone can still finish it: until
#: signal-cli gives up on the code.
LINK_FINISHES_WITHIN = timedelta(seconds=FINISH_LINK_TIMEOUT + 5)

#: Listings further apart than this say too little of when an account showed
#: up to trace it to one link: the process running the upkeep was gone for
#: longer than a restart takes.
TRACEABLE_GAP = timedelta(minutes=15)

#: How long an account that showed up is tried against the links: the link
#: the phone finished may still be waiting when it shows up.
ATTRIBUTE_FOR = timedelta(minutes=15)

#: How long Switch keeps what it knows of an account on the daemon, that a
#: link of its made it included, while no listing names the account: as long
#: as an ended link is. Not of one marked to delete on sight, which is kept
#: until it is deleted.
KEPT_MISSING = ENDED_FLOW_RETENTION

#: How long after Switch last asked the daemon to delete an account it could
#: not that a pass asks again, while the daemon leaves the account out.
ASK_AGAIN_AFTER = timedelta(hours=1)

#: How long a pass holds the daemon's link lease while it deletes.
SWEEP_LEASE_TTL = timedelta(minutes=2)

#: How long a pass that finds a link holding the daemon waits for it to let
#: go, holding new links off meanwhile: a link holds it until signal-cli
#: gives up on its code. And how often it asks while it waits.
SWEEP_WAIT = timedelta(seconds=FINISH_LINK_TIMEOUT + 30)
SWEEP_POLL_SECONDS = 5.0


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
    left_out: list[str] = field(default_factory=list)
    attributed: list[str] = field(default_factory=list)
    daemon_busy: bool = False
    deleted_abandoned: list[str] = field(default_factory=list)
    deleted_unconfirmed: list[str] = field(default_factory=list)
    deleted_unlisted: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    pruned_links: int = 0


@dataclass(frozen=True)
class _Install:
    tenant_id: str
    id: str
    aci: str
    bridge_id: str | None
    platform_data: Mapping[str, object]


_Reason = Literal["abandoned_link", "unconfirmed", "delete_on_sight"]


@dataclass(frozen=True)
class _Deletion:
    """An account to delete, why, and since when it has been due. An
    unconfirmed one names the workspace whose install must hold it, and the
    install and connection, re-read as it is deleted; an abandoned one names
    none of them."""

    aci: str
    reason: _Reason
    due_at: datetime
    holder: _Install | None


class SignalUpkeep:
    def __init__(
        self,
        *,
        daemon: SignalDaemon | None,
        session_factory: async_sessionmaker[AsyncSession],
        installs: MessagingInstallStore,
        flows: MessagingLinkFlowStore,
        leases: MessagingLinkLeaseStore,
        accounts: MessagingDaemonStore,
    ) -> None:
        """`daemon` is the server's own Signal daemon; None on a server that
        runs none, where a pass only tidies links."""
        self._daemon = daemon
        self._session_factory = session_factory
        self._installs = installs
        self._flows = flows
        self._leases = leases
        self._accounts = accounts
        self._running = False
        self._reachable: bool | None = None
        self._missing = 0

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
        the next one runs on time. Each run starts afresh: what the last run
        on this process saw may be stale by the time it runs here again."""
        self._running = True
        self._reachable = None
        self._missing = 0
        try:
            with no_tenant():
                while True:
                    try:
                        await self.run_once()
                    except Exception:
                        logger.exception("Signal upkeep pass failed")
                    await asyncio.sleep(INTERVAL_SECONDS)
        finally:
            self._running = False
            self._reachable = None

    async def run_once(self) -> UpkeepPass:
        done = UpkeepPass()
        await self._end_abandoned_links(done)
        if self._daemon is None:
            await self._prune(None, done)
            return done
        async with self._session_factory() as session:
            listed_at = await self._accounts.now(session)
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
        installs, complete = await self._active_installs()
        await self._check_health(listing, installs, done)
        if listing.unreadable:
            logger.error(
                "The server's Signal daemon listed %d account(s) with no ACI; "
                "deleting nothing this pass",
                listing.unreadable,
            )
            return done
        await self._note_listing(listing, listed_at, installs, done)
        if not complete:
            logger.error(
                "Not every workspace's Signal install could be read; deleting "
                "nothing this pass"
            )
            return done
        await self._prune(listing, done)
        await self._sweep(self._daemon, listing, installs, done)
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
        and whether every one could be. Each workspace keeps only its own
        rows: a connection row-level security does not apply to would hand
        every workspace's back for each."""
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
                if row.tenant_id == tenant_id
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
            if install.platform_data.get(UNCONFIRMED_DELETED_AT):
                continue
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
                    "workspace %s installed. Find its line in the daemon's log "
                    "(the Signal docs' operator runbook, 'An account missing from "
                    "the daemon'), and restart the daemon only if the account "
                    "failed to load as the daemon started: a restart takes Signal "
                    "down for every workspace, and an account Signal no longer "
                    "accepts has to be linked again instead. The log won't show "
                    "this ACI, since it masks numbers and ids to their last two "
                    "characters (--scrub-log) and names an account by its number: "
                    "find the ACI in the daemon's data/accounts.json for the "
                    "number to look for. The workspace is told to link it again "
                    "if it is still missing on the next check.",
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

    async def _prune(self, listing: AccountListing | None, done: UpkeepPass) -> None:
        """Ended links past their retention. Where the daemon's accounts are
        not known (`listing` None: the server runs no daemon), an official
        link that linked an account is kept."""
        on_daemon = (
            None
            if listing is None
            else frozenset(account.aci for account in listing.accounts)
        )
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

    async def _note_listing(
        self,
        listing: AccountListing,
        listed_at: datetime,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        """Note the listing, and warn of the accounts no workspace installed
        that it is the first to leave out: installed ones are the health
        check's."""
        async with self._session_factory() as session:
            left_out = await self._accounts.note_listing(
                session,
                daemon=SERVER_DAEMON,
                accounts=frozenset(account.aci for account in listing.accounts),
                listed_at=listed_at,
                traceable_within=TRACEABLE_GAP,
                forget_missing_after=KEPT_MISSING,
            )
            await session.commit()
        installed = {normalize_aci(install.aci) for install in installs}
        done.left_out = sorted(aci for aci in left_out if aci not in installed)
        if done.left_out:
            logger.warning(
                "The server's Signal daemon no longer lists account(s) %s, which "
                "no workspace has installed. Find each one's line in the "
                "daemon's log (the Signal docs' operator runbook, 'An account "
                "missing from the daemon'), and if one failed to load as the "
                "daemon started, restart the daemon within %s: Switch forgets "
                "an account the daemon has left out for that long, and no "
                "longer deletes one its links made if it comes back.",
                ", ".join(done.left_out),
                KEPT_MISSING,
            )

    async def _sweep(
        self,
        daemon: SignalDaemon,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        """Every deletion of the pass, holding the daemon's link lease, so no
        link starts, and makes an account, between deciding and deleting. A
        pass that had to wait for the lease reads the daemon and the installs
        again once it holds it."""
        sweep_id = f"upkeep-{uuid.uuid4()}"
        taken = await self._take_lease(sweep_id)
        if not taken:
            done.daemon_busy = True
            taken = await self._wait_for_lease(sweep_id)
            if not taken:
                logger.warning(
                    "A link held the server's Signal daemon for all of %s; "
                    "deleting no accounts this pass",
                    SWEEP_WAIT,
                )
                return
        try:
            if done.daemon_busy:
                listing = await daemon.account_listing()
                installs, complete = await self._active_installs()
                if listing.unreadable or not complete:
                    logger.error(
                        "The second read of the Signal daemon and the installs "
                        "looked partial; deleting nothing this pass"
                    )
                    return
            candidates = [
                *await self._abandoned(listing, installs, done),
                *await self._unconfirmed(listing, installs),
            ]
            await self._delete(daemon, candidates, done)
            await self._ask_again(
                daemon,
                listing,
                MAX_DELETIONS_PER_PASS - min(len(candidates), MAX_DELETIONS_PER_PASS),
                done,
            )
        finally:
            async with self._session_factory() as session:
                await self._leases.release(
                    session,
                    daemon=SERVER_DAEMON,
                    flow_id=sweep_id,
                    holder=UPKEEP_HOLDER,
                )
                await session.commit()

    async def _take_lease(self, sweep_id: str) -> bool:
        async with self._session_factory() as session:
            taken = await self._leases.try_acquire(
                session,
                daemon=SERVER_DAEMON,
                flow_id=sweep_id,
                holder=UPKEEP_HOLDER,
                tenant_id=None,
                ttl=SWEEP_LEASE_TTL,
            )
            await session.commit()
        return taken

    async def _wait_for_lease(self, sweep_id: str) -> bool:
        """Wait for the link holding the daemon to let go, for up to
        `SWEEP_WAIT`, holding new links off meanwhile; whether the lease was
        taken. Links start again once it is, or once the wait is over."""
        async with self._session_factory() as session:
            await self._accounts.want_sweep(
                session, daemon=SERVER_DAEMON, wait=SWEEP_WAIT
            )
            await session.commit()
        logger.info(
            "A link holds the server's Signal daemon; holding new links off "
            "until it lets go, to delete what is due"
        )
        taken = False
        try:
            deadline = asyncio.get_running_loop().time() + SWEEP_WAIT.total_seconds()
            while not taken and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(SWEEP_POLL_SECONDS)
                taken = await self._take_lease(sweep_id)
        finally:
            async with self._session_factory() as session:
                await self._accounts.sweep_started(session, daemon=SERVER_DAEMON)
                await session.commit()
        return taken

    async def _abandoned(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> list[_Deletion]:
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
        async with self._session_factory() as session:
            linked = await self._accounts.linked(session, daemon=SERVER_DAEMON)

        def made_here(aci: str) -> bool:
            return aci in linked or any(
                flow.mode == "official" for flow in recorded.get(aci, [])
            )

        unrecorded = [
            account
            for account in listing.accounts
            if account.aci not in installed and not made_here(account.aci)
        ]
        attributed = await self._attribute(unrecorded, done)
        grace_from = datetime.now(UTC) - ORPHAN_GRACE
        candidates: list[_Deletion] = []
        for account in listing.accounts:
            if account.aci in installed or not made_here(account.aci):
                continue
            flows = recorded.get(account.aci, [])
            changed = [flow.updated_at for flow in flows]
            if account.aci in linked:
                changed.append(linked[account.aci])
            if any(flow.status == LINK_WAITING for flow in flows) or any(
                at > grace_from for at in changed
            ):
                continue
            candidates.append(
                _Deletion(
                    aci=account.aci,
                    reason="abandoned_link",
                    due_at=max(changed) + ORPHAN_GRACE,
                    holder=None,
                )
            )
        unknown = len(unrecorded) - len(attributed)
        if unknown:
            logger.warning(
                "The server's Signal daemon has %d account(s) with no install "
                "that no link of Switch's is known to have made; leaving them "
                "alone",
                unknown,
            )
        return candidates

    async def _attribute(
        self, unrecorded: list[SignalAccount], done: UpkeepPass
    ) -> set[str]:
        """Record each account no link recorded as made by Switch when it can
        only have come from one official link: one with no account that it
        could have finished between the two listings the account showed up
        between. While a link that could have made it still waits, it is
        left for a later pass, since that link may yet record it or end;
        when more than one could have, it is left alone for good. Only the
        account is recorded, never on another workspace's link. The ACIs
        recorded."""
        if not unrecorded:
            return set()
        async with self._session_factory() as session:
            appeared = {
                row.aci: row
                for row in await self._accounts.appeared(
                    session, daemon=SERVER_DAEMON, within=ATTRIBUTE_FOR
                )
            }
        showed_up = [
            (account.aci, appeared[account.aci])
            for account in unrecorded
            if account.aci in appeared
        ]
        if not showed_up:
            return set()
        links = await self._flows.without_account_across_workspaces(
            self._session_factory,
            platform=PLATFORM,
            since=ATTRIBUTE_FOR + TRACEABLE_GAP + LINK_FINISHES_WITHIN,
        )
        matches: dict[str, list[MessagingLinkFlow]] = {}
        for aci, row in showed_up:
            assert row.listed_since is not None and row.appeared_after is not None
            matches[aci] = [
                flow
                for flow in links
                if flow.created_at < row.listed_since
                and flow.created_at + LINK_FINISHES_WITHIN > row.appeared_after
            ]
        claims: dict[str, int] = {}
        for flows in matches.values():
            for flow in flows:
                claims[flow.id] = claims.get(flow.id, 0) + 1
        attributed: set[str] = set()
        for aci, _ in showed_up:
            flows = matches[aci]
            if not flows or any(flow.status == LINK_WAITING for flow in flows):
                continue
            async with self._session_factory() as session:
                if len(flows) > 1 or claims[flows[0].id] > 1:
                    await self._accounts.give_up_tracing(
                        session, daemon=SERVER_DAEMON, aci=aci
                    )
                    await session.commit()
                    logger.warning(
                        "Signal account %s showed up on the server's daemon when "
                        "more than one link could have made it; leaving it alone",
                        aci,
                    )
                    continue
                await self._accounts.record_linked(
                    session, daemon=SERVER_DAEMON, aci=aci
                )
                await session.commit()
            (flow,) = flows
            attributed.add(aci)
            done.attributed.append(aci)
            logger.warning(
                "Signal account %s showed up on the server's daemon after link "
                "%s of workspace %s stopped waiting on the phone; recorded it as "
                "Switch's, so it is deleted once nothing holds it",
                aci,
                flow.id,
                flow.tenant_id,
            )
        return attributed

    async def _unconfirmed(
        self, listing: AccountListing, installs: list[_Install]
    ) -> list[_Deletion]:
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
                candidates.append(
                    _Deletion(
                        aci=aci,
                        reason="unconfirmed",
                        due_at=_issued_at(bridge) + CONFIRMATION_DEADLINE,
                        holder=install,
                    )
                )
        return candidates

    async def _delete(
        self, daemon: SignalDaemon, candidates: list[_Deletion], done: UpkeepPass
    ) -> None:
        due = sorted(candidates, key=lambda candidate: candidate.due_at)
        this_pass = due[:MAX_DELETIONS_PER_PASS]
        later = due[MAX_DELETIONS_PER_PASS:]
        if later:
            done.deferred.extend(candidate.aci for candidate in later)
            logger.error(
                "The Signal daemon upkeep has %d accounts to delete, more than "
                "the %d one pass may; deleting the %d longest due now and the "
                "rest on later passes. If that many is not expected, check the "
                "daemon and the install records. Left for later: %s",
                len(due),
                MAX_DELETIONS_PER_PASS,
                len(this_pass),
                ", ".join(f"{c.aci} ({c.reason})" for c in later),
            )
        for candidate in this_pass:
            if not await self._still_due(candidate):
                continue
            try:
                deletion = await daemon.delete_local_account_data(candidate.aci)
            except (SignalDaemonError, httpx.HTTPError):
                logger.exception(
                    "Could not delete Signal account %s (%s)",
                    candidate.aci,
                    candidate.reason,
                )
                continue
            if deletion == "not_held":
                async with self._session_factory() as session:
                    await self._accounts.mark_delete_on_sight(
                        session, daemon=SERVER_DAEMON, aci=candidate.aci
                    )
                    await session.commit()
                logger.warning(
                    "The server's Signal daemon deleted nothing of Signal account "
                    "%s (%s): it could not open the account's files, so its keys "
                    "may still be on the daemon's volume, and its next restart "
                    "may fail on them for every workspace. Remove them by hand "
                    "as in the Signal docs' operator runbook, 'A corrupt account "
                    "stops the daemon', and see 'An account missing from the "
                    "daemon' there; a restart is enough only if the failure was "
                    "transient. Switch keeps asking the daemon to delete the "
                    "account until it does.",
                    candidate.aci,
                    candidate.reason,
                )
                continue
            async with self._session_factory() as session:
                await self._accounts.note_deleted(
                    session, daemon=SERVER_DAEMON, aci=candidate.aci
                )
                await session.commit()
            if candidate.holder is not None:
                await self._remember(
                    candidate.holder,
                    {UNCONFIRMED_DELETED_AT: datetime.now(UTC).isoformat()},
                )
                done.deleted_unconfirmed.append(candidate.aci)
            else:
                done.deleted_abandoned.append(candidate.aci)
            metrics().increment(SIGNAL_ACCOUNTS_DELETED, {"reason": candidate.reason})
            logger.warning(
                "Deleted Signal account %s from the server's daemon (%s)",
                candidate.aci,
                candidate.reason,
            )

    async def _ask_again(
        self,
        daemon: SignalDaemon,
        listing: AccountListing,
        room: int,
        done: UpkeepPass,
    ) -> None:
        """Ask the daemon again to delete each account Switch ended that it
        could not delete then and that the listing leaves out, at most once
        every `ASK_AGAIN_AFTER` each and `room` in all, the longest unasked
        first. Each is marked again as it is asked, so a pass that stops
        midway, or finds it installed, leaves it for later. Deleted, it is
        forgotten like any other Switch deleted. The daemon still deleting
        nothing is not news: the operator was warned when it first did."""
        if room <= 0:
            return
        present = {account.aci for account in listing.accounts}
        async with self._session_factory() as session:
            marked = await self._accounts.marked_to_delete(
                session, daemon=SERVER_DAEMON, unasked_for=ASK_AGAIN_AFTER
            )
        for aci in [aci for aci in marked if aci not in present][:room]:
            async with self._session_factory() as session:
                await self._accounts.mark_delete_on_sight(
                    session, daemon=SERVER_DAEMON, aci=aci
                )
                await session.commit()
            installed = await tenant_of_messaging_install(
                self._session_factory, PLATFORM, aci
            )
            if installed is not None:
                logger.info(
                    "Not asking the server's Signal daemon again to delete "
                    "Signal account %s while workspace %s's install holds it",
                    aci,
                    installed,
                )
                continue
            candidate = _Deletion(
                aci=aci, reason="delete_on_sight", due_at=datetime.now(UTC), holder=None
            )
            if not await self._still_due(candidate):
                continue
            try:
                deletion = await daemon.delete_local_account_data(aci)
            except (SignalDaemonError, httpx.HTTPError):
                logger.exception(
                    "Could not ask the server's Signal daemon again to delete "
                    "Signal account %s, which Switch ended; asking again in %s",
                    aci,
                    ASK_AGAIN_AFTER,
                )
                continue
            if deletion == "not_held":
                logger.info(
                    "The server's Signal daemon still deleted nothing of Signal "
                    "account %s, which Switch ended; asking again in %s",
                    aci,
                    ASK_AGAIN_AFTER,
                )
                continue
            async with self._session_factory() as session:
                await self._accounts.note_deleted(
                    session, daemon=SERVER_DAEMON, aci=aci
                )
                await session.commit()
            done.deleted_unlisted.append(aci)
            metrics().increment(SIGNAL_ACCOUNTS_DELETED, {"reason": candidate.reason})
            logger.warning(
                "The server's Signal daemon deleted what it had of Signal "
                "account %s, which Switch ended when the daemon could not "
                "delete it. If its files were moved aside by hand, delete "
                "them too: they hold its keys",
                aci,
            )

    async def _still_due(self, candidate: _Deletion) -> bool:
        """Whether the account is still to be deleted, read again just before
        it is: its install has not changed hands, and an unconfirmed one's
        connection still waits on its phone."""
        holder = await tenant_of_messaging_install(
            self._session_factory, PLATFORM, candidate.aci
        )
        expected = None if candidate.holder is None else candidate.holder.tenant_id
        if holder != expected:
            logger.warning(
                "Not deleting Signal account %s (%s): its install changed "
                "hands during this pass (now workspace %s)",
                candidate.aci,
                candidate.reason,
                holder,
            )
            return False
        if candidate.holder is None or candidate.holder.bridge_id is None:
            return True
        async with tenant_session(
            self._session_factory, candidate.holder.tenant_id
        ) as session:
            bridge = await session.get(
                CollaborationBridge,
                candidate.holder.bridge_id,
                populate_existing=True,
            )
        if (
            bridge is None
            or overdue_unconfirmed_account(
                bridge, datetime.now(UTC) - CONFIRMATION_DEADLINE
            )
            != candidate.aci
        ):
            logger.info(
                "Not deleting Signal account %s: its connection was confirmed, "
                "or is gone, since this pass read it",
                candidate.aci,
            )
            return False
        return True


def _issued_at(bridge: CollaborationBridge) -> datetime:
    """When the connection's confirmation code was made, as
    `overdue_unconfirmed_account` read it."""
    stored = (bridge.adapter_state or {})["confirmation"]
    return datetime.fromisoformat(str(stored["issued_at"]))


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
