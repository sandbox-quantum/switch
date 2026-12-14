"""Looking after the server's Signal daemon: one process, every few minutes.

Owned work (`ownership.py`), so one replica runs it however many there are.
Each pass:

1. **Ends abandoned links.** A link whose process died stops renewing its
   heartbeat; past its expiry it is ended as expired, and a lease past its
   expiry is removed. (A lapsed lease is already free to take; removing it
   only tidies.)
2. **Checks the installed accounts are on the daemon.** An installed account
   the daemon does not list may only have failed its check as the daemon
   started, so the first miss is the operator's: an error in the log and a
   metric. Still missing on the next pass, the workspace is told to link it
   again (`RELINK_NEEDED_SINCE` on the install, which the bridge's attention
   reads). The install stays active, so linking the same account again finds
   it and refreshes it. An unreachable daemon is the operator's alone.
3. **Deletes what Switch linked and nothing uses**, under the security
   model's rules:
   - only an account a link flow of the official app recorded, so never one
     Switch did not create;
   - only with no active install anywhere: every workspace is read in turn,
     because a read with none bound sees nothing and would delete everything;
   - only once its flow ended more than `ORPHAN_GRACE` ago, never while any
     link holds the daemon, and never while a flow for that account is in
     progress;
   - never on a pass whose reads look partial: the daemon listing an entry
     with no ACI, or a workspace that could not be read;
   - and never more than `MAX_DELETIONS_PER_PASS` in a pass: a pass that
     would delete more deletes none and says so.
4. **Deletes accounts never confirmed from their phone** (the adapter's
   `CONFIRMATION_DEADLINE`): someone may have linked a personal Signal, and
   our copy of it is what receives their messages. The connection stays, and
   tells its admin to start over; the next passes find the account gone and
   ask for it to be linked again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.signal.adapter import CONFIRMATION_DEADLINE
from switch_core.bridges.collaboration.signal.daemon import (
    AccountListing,
    SignalDaemon,
    SignalDaemonError,
    normalize_aci,
)
from switch_core.bridges.collaboration.signal.install import (
    ACCOUNT_MISSING_SINCE,
    PLATFORM,
    RELINK_NEEDED_SINCE,
)
from switch_core.db.models import CollaborationBridge
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.messaging_link_flow_store import (
    LINK_WAITING,
    MessagingLinkFlowStore,
)
from switch_core.db.stores.messaging_link_lease_store import (
    SERVER_DAEMON,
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


@dataclass
class UpkeepPass:
    """What one pass did, for the log and for tests."""

    reachable: bool = False
    expired_links: list[str] = field(default_factory=list)
    lapsed_leases: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    relink_needed: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    deleted_abandoned: list[str] = field(default_factory=list)
    deleted_unconfirmed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Install:
    tenant_id: str
    id: str
    aci: str
    platform_data: Mapping[str, object]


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
        await self._delete_abandoned(listing, installs, done)
        await self._delete_unconfirmed(listing, done)
        return done

    # ── Links ────────────────────────────────────────────────────────────────

    async def _end_abandoned_links(self, done: UpkeepPass) -> None:
        stale_before = datetime.now(UTC) - HEARTBEAT_STALE
        for flow in await self._flows.expired_across_workspaces(
            self._session_factory, platform=PLATFORM
        ):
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

    # ── Deleting ─────────────────────────────────────────────────────────────

    async def _delete_abandoned(
        self,
        listing: AccountListing,
        installs: list[_Install],
        done: UpkeepPass,
    ) -> None:
        async with self._session_factory() as session:
            linking = await self._leases.held_for(session, SERVER_DAEMON)
        if linking is not None:
            logger.info(
                "A link holds the server's Signal daemon; deleting no abandoned "
                "accounts this pass"
            )
            return
        installed = {normalize_aci(install.aci) for install in installs}
        recorded: dict[str, list[tuple[str, datetime]]] = {}
        for flow in await self._flows.expired_across_workspaces(
            self._session_factory, platform=PLATFORM
        ):
            aci = normalize_aci(flow.account_aci or "")
            if flow.mode != "official" or aci is None:
                continue
            recorded.setdefault(aci, []).append((flow.status, flow.updated_at))
        grace_from = datetime.now(UTC) - ORPHAN_GRACE
        candidates: list[str] = []
        unknown = 0
        for account in listing.accounts:
            if account.aci in installed:
                continue
            flows = recorded.get(account.aci)
            if not flows:
                unknown += 1
                continue
            if any(
                status == LINK_WAITING or updated_at > grace_from
                for status, updated_at in flows
            ):
                continue
            candidates.append(account.aci)
        if unknown:
            logger.warning(
                "The server's Signal daemon has %d account(s) with no install "
                "that no link of Switch's made; leaving them alone",
                unknown,
            )
        await self._delete(candidates, "abandoned_link", done.deleted_abandoned, done)

    async def _delete_unconfirmed(
        self, listing: AccountListing, done: UpkeepPass
    ) -> None:
        present = {account.aci for account in listing.accounts}
        overdue_before = datetime.now(UTC) - CONFIRMATION_DEADLINE
        candidates: list[str] = []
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
                aci = _unconfirmed_account(bridge, overdue_before)
                if aci is not None and aci in present:
                    candidates.append(aci)
        await self._delete(candidates, "unconfirmed", done.deleted_unconfirmed, done)

    async def _delete(
        self,
        candidates: list[str],
        reason: str,
        deleted: list[str],
        done: UpkeepPass,
    ) -> None:
        if not candidates:
            return
        if len(candidates) > MAX_DELETIONS_PER_PASS:
            done.refused.extend(candidates)
            logger.error(
                "The Signal daemon upkeep would delete %d accounts (%s) in one "
                "pass, more than the %d it may; deleting none. Check the "
                "daemon and the install records: %s",
                len(candidates),
                reason,
                MAX_DELETIONS_PER_PASS,
                ", ".join(candidates),
            )
            return
        for aci in candidates:
            holder = await tenant_of_messaging_install(
                self._session_factory, PLATFORM, aci
            )
            if reason == "abandoned_link" and holder is not None:
                logger.warning(
                    "Not deleting Signal account %s: workspace %s installed it "
                    "during this pass",
                    aci,
                    holder,
                )
                continue
            try:
                await self._daemon.delete_local_account_data(aci)
            except (SignalDaemonError, httpx.HTTPError):
                logger.exception("Could not delete Signal account %s (%s)", aci, reason)
                continue
            deleted.append(aci)
            metrics().increment(SIGNAL_ACCOUNTS_DELETED, {"reason": reason})
            logger.warning(
                "Deleted Signal account %s from the server's daemon (%s)", aci, reason
            )


def _unconfirmed_account(
    bridge: CollaborationBridge, overdue_before: datetime
) -> str | None:
    """The ACI of a connection on the official app whose phone never
    confirmed it, once its code is older than `overdue_before`."""
    config = bridge.connection_config or {}
    if config.get("event_delivery") != "shared":
        return None
    aci = normalize_aci(str(config.get("account") or ""))
    stored = (bridge.adapter_state or {}).get("confirmation")
    if aci is None or not isinstance(stored, dict) or stored.get("confirmed_at"):
        return None
    if normalize_aci(str(stored.get("account") or "")) != aci:
        return None
    try:
        issued_at = datetime.fromisoformat(str(stored.get("issued_at")))
    except ValueError:
        return None
    return aci if issued_at < overdue_before else None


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
