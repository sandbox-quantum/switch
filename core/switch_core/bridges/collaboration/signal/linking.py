"""Linking a Signal account to Switch as a linked device of its phone.

Two uses, one flow (`device_links.DeviceLinks`):

- **The official app.** Linked on the server's own daemon, the account becomes
  the workspace's install the moment the phone finishes: the install row,
  keyed by the ACI, then the bridge on it. The bridge holds itself paused
  until the phone confirms it by sending a code to Note to Self (the adapter's
  `adapter_state["confirmation"]`), which `read` shows.
- **Own mode.** Linked on the workspace's own daemon, the flow only records
  the account; the guided form then makes the connection with it the usual
  way. Linking an own connection again runs on the daemon it already uses,
  read from the connection, and must link the account it uses; its bridge
  then restarts to read the account afresh.

Own links run on any server that offers Signal; official ones only where the
server runs its own daemon. Nothing here deletes an account from a
workspace's own daemon: that daemon and what is on it are the workspace's.

How one link runs, and why in this order:

1. The hourly caps, then this workspace's pending link, all before anything
   asks the daemon for a code. A workspace's cap is lower for the server's
   daemon, which every workspace shares, and there one person also has a
   cap across all their workspaces, so nobody keeps the daemon to
   themselves by starting links from several. A sweep of the server's
   daemon waiting for it holds new links there off until it has run.
2. The daemon's lease. signal-cli keeps the links it has started in a map that
   is not safe for two at once, so one link holds the daemon from asking for
   a code until the daemon lets go of it, whatever happens to the flow.
3. `startLink`, then the flow row, committed, and the lease held until
   signal-cli gives up on the code. A process that stops waiting, or dies,
   leaves the lease to lapse then. The address the code shows stays in the
   memory of the process waiting on it, never in the row.
4. In the background, `finishLink`, which blocks while the phone scans, up to
   two minutes; the phone accepts the code for about ninety seconds, which is
   the flow's expiry. While it waits, the task renews the lease and the
   flow's heartbeat, so a sweep can tell a flow whose process died from one
   still waiting. A renewal that fails is logged and the wait goes on: the
   daemon may still link the phone, and the lease already holds until it
   gives up. Once `finishLink` returns, the lease goes.

An own link is refused before the daemon is asked anything when another
connection, in this workspace or any other, already claims that daemon: the
connection linked again is the one exception.

Cancelling ends the flow at once, but signal-cli still holds the pending link
and the phone can still finish it, so the task keeps the lease until
`finishLink` returns and deletes whatever account it made then. The flow row
is how every process sees a link: `read` works from any of them.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
import segno
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.device_links import (
    LinkBusy,
    LinkConfirmation,
    LinkedAccount,
    LinkNotFound,
    LinkRateLimited,
    LinkRefused,
    LinkStarted,
    LinkStatus,
    LinkTarget,
    LinkUnreachable,
    LinkView,
    OwnConnection,
    OwnDaemon,
)
from switch_core.bridges.collaboration.lifecycle_service import (
    BridgeClaimConflict,
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.signal.adapter import CONFIRMATION_DEADLINE
from switch_core.bridges.collaboration.signal.config import (
    SignalConnectionConfig,
    check_own_daemon,
    clean_daemon_url,
    daemon_claim,
    find_account,
)
from switch_core.bridges.collaboration.signal.daemon import (
    FINISH_LINK_TIMEOUT,
    IO_ERROR,
    USER_ERROR,
    SignalAccount,
    SignalDaemon,
    SignalDaemonError,
    daemon_origin,
    normalize_aci,
)
from switch_core.bridges.collaboration.signal.install import (
    HEALTH_CLEARED,
    PLATFORM,
    SignalInstaller,
    account_grant,
    bridge_for_unpointed_install,
    overdue_unconfirmed_account,
)
from switch_core.bridges.collaboration.signal.sends import redact_numbers
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import CollaborationBridge, MessagingLinkFlow
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.messaging_daemon_store import MessagingDaemonStore
from switch_core.db.stores.messaging_install_store import (
    INSTALL_DISCONNECTED,
    MessagingInstallClaimedError,
    MessagingInstallStore,
)
from switch_core.db.stores.messaging_link_flow_store import (
    ENDED_FLOW_RETENTION,
    LINK_CANCELLED,
    LINK_LINKED,
    LinkFlowNotFound,
    LinkFlowPending,
    LinkMode,
    MessagingLinkFlowStore,
)
from switch_core.db.stores.messaging_link_lease_store import (
    SERVER_DAEMON,
    UPKEEP_HOLDER,
    MessagingLinkLeaseStore,
)
from switch_core.db.tenant_lookup import (
    tenant_of_messaging_install,
    tenants_bindable_by_user,
)
from switch_core.outbound import OutboundPolicy
from switch_core.shielded import finish_shielded
from switch_core.tenant_context import tenant_scope

logger = logging.getLogger(__name__)

#: How many links one workspace may start in an hour, to the server's own
#: app and to a daemon of its own. A link that fails or runs out counts too:
#: each one is a code shown and a device the phone may add. Each link to the
#: server's app holds the one daemon every workspace shares for up to two
#: minutes, so its cap is the lower, and one person may start only so many
#: there in an hour across every workspace they can link in.
OFFICIAL_LINKS_PER_HOUR = 4
OFFICIAL_LINKS_PER_PERSON_PER_HOUR = 6
OWN_LINKS_PER_HOUR = 10
_HOUR = timedelta(hours=1)

#: How long the phone accepts a code. signal-cli's `finishLink` waits longer
#: (up to two minutes) before it gives up.
LINK_WINDOW = timedelta(seconds=90)

#: The name the phone lists the linked device under.
DEVICE_NAME = "Switch"

#: How often the waiting task renews the daemon's lease and the flow's
#: heartbeat, and how long each renewal holds. The first hold covers asking
#: for the code, which may take signal-cli 30 s.
HEARTBEAT_SECONDS = 10.0
LEASE_TTL = timedelta(seconds=45)
START_LEASE_TTL = timedelta(seconds=60)

#: How signal-cli 0.14.11's `finishLink` words what is told apart here
#: (`FinishLinkCommand`, `ProvisioningManagerImpl`). Its words are never
#: shown as they come: they can carry the account's number and a path on
#: the daemon's disk. An account it already has, named by its number or ACI
#: (-1); no phone scanned the code in its ninety seconds (-3), or in
#: signal-cli's own two minutes (-1); and what Signal's servers refused
#: once the phone had scanned it (-3).
_ALREADY_EXISTS = re.compile(r"The user \S+ already exists\b")
_NO_SCAN = "Failed to receive provisioning message"
_TIMED_OUT = "Link request timed out"
_DEVICE_LIMIT = "Account has reached its linked device limit"
_RATE_LIMITED = "Device linking rate limited"
#: signal-cli's wrapping of a reason: `Link request error: <reason>
#: (<exception>)`.
_WRAPPED = re.compile(r"^Link request error: (?P<reason>.*?)(?: \(\w+\))?$")
_QUOTED = re.compile(r'"[^"]*"')
#: An absolute path, as Java's file errors give one (`<file>: <reason>`) or a
#: JDBC or file URL holds one (`jdbc:sqlite:<file>`, `file:<file>`,
#: `file://<file>`), but not the `//` of a URL or the path after its host.
_PATH = re.compile(r"(?<![\w./])/(?!/)[^\s:\"'()]+|(?<=://)/[^\s:\"'()]+")

#: How long after a link's code was made its daemon may still be waiting on
#: the phone, and so still holds its lease: `finishLink` starts as the flow
#: is recorded, and the lease goes once it returns.
_FINISHING_FOR = timedelta(seconds=FINISH_LINK_TIMEOUT + 5)

_Outcome = Literal["linked", "expired", "failed"]

#: What becomes of the account a refused official link made on the server's
#: daemon: kept; deleted unless a workspace holds it; or deleted though
#: another workspace holds it, because signal-cli only links an account it
#: has when that account's device was removed from the phone, so what this
#: link made replaced that workspace's copy and is not theirs to read.
_Discard = Literal["keep", "unless_held", "replaced"]

#: Why a link that linked the phone was refused, for the server's log, which
#: never gets the admin's sentence: that can name the account's number.
_Refusal = Literal[
    "held_by_another_workspace",
    "workspace_has_another_account",
    "never_confirmed",
    "restart_failed",
    "creator_gone",
    "bridge_not_registered",
    "install_not_pointed",
    "another_account",
]

_TAKEN = (
    "That Signal account is already connected to another Switch workspace on "
    "this server."
)
#: Said wherever Switch deletes an account the phone linked, which it asks
#: the daemon to do until it is done: deleting it on the daemon leaves the
#: phone listing a device that will never be back.
_REMOVE_DEVICE = (
    "Switch deletes what this link made from its daemon, so remove the new "
    "“Switch” device under Linked devices on the phone."
)
_LINKED_LATE = f"The phone finished linking after this link ended. {_REMOVE_DEVICE}"


@dataclass(frozen=True)
class _Relink:
    """The own connection a link is linking again, and the account it uses
    (a number or an ACI, as configured)."""

    bridge_id: str
    account: str


@dataclass(frozen=True)
class _Link:
    """One link this process is waiting on."""

    id: str
    tenant_id: str
    mode: LinkMode
    daemon: SignalDaemon
    lease: str
    link_uri: str
    relink: _Relink | None


class _NotInstalled(Exception):
    """A link that linked the phone and could not become what it was for, in
    words for the workspace's admin. `reason` says why for the log, and
    `discard` what becomes of the account it made."""

    def __init__(self, message: str, *, reason: _Refusal, discard: _Discard) -> None:
        super().__init__(message)
        self.reason = reason
        self.discard = discard


def qr_svg(link_uri: str) -> str:
    """The link address as a QR code: one self-contained SVG, with no
    stylesheet, script or external reference."""
    out = io.BytesIO()
    segno.make(link_uri, error="m").save(
        out, kind="svg", scale=6, border=2, xmldecl=False, svgns=True, nl=False
    )
    return out.getvalue().decode()


class SignalLinks:
    """The link flow of the Signal app, official and own, on every process."""

    def __init__(
        self,
        *,
        installer: SignalInstaller | None,
        session_factory: async_sessionmaker[AsyncSession],
        flows: MessagingLinkFlowStore,
        leases: MessagingLinkLeaseStore,
        daemon_accounts: MessagingDaemonStore,
        installs: MessagingInstallStore,
        bridges: CollaborationBridgeStore,
        lifecycle: CollaborationBridgeLifecycleService,
        outbound_policy: OutboundPolicy,
        holder: str,
    ) -> None:
        self._installer = installer
        self._session_factory = session_factory
        self._flows = flows
        self._leases = leases
        self._daemon_accounts = daemon_accounts
        self._installs = installs
        self._bridges = bridges
        self._lifecycle = lifecycle
        self._policy = outbound_policy
        self._holder = holder
        self._tasks: set[asyncio.Task[None]] = set()

    async def aclose(self) -> None:
        """Stop waiting on every link here. A link whose daemon is still
        waiting on the phone keeps its lease, which lapses when the daemon
        gives up on the code; a flow left waiting is expired by the sweep once
        its heartbeat stops."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ── Starting ─────────────────────────────────────────────────────────────

    async def start(
        self, *, tenant_id: str, user_id: str, target: LinkTarget
    ) -> LinkStarted:
        relink: _Relink | None = None
        if target is None:
            daemon = self._official().daemon
            lease = SERVER_DAEMON
            mode: LinkMode = "official"
        else:
            if isinstance(target, OwnConnection):
                target, relink = await self._own_connection(tenant_id, target)
            daemon, lease = await self._own_daemon(tenant_id, target, relink)
            mode = "own"
        flow_id = str(uuid.uuid4())
        try:
            started = await self._start(
                tenant_id=tenant_id,
                user_id=user_id,
                flow_id=flow_id,
                mode=mode,
                daemon=daemon,
                lease=lease,
            )
        except BaseException:
            if mode == "own":
                await daemon.aclose()
            raise
        link = _Link(
            id=flow_id,
            tenant_id=tenant_id,
            mode=mode,
            daemon=daemon,
            lease=lease,
            link_uri=started[1],
            relink=relink,
        )
        task = asyncio.create_task(self._wait(link), name=f"signal-link-{flow_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return started[0]

    def _official(self) -> SignalInstaller:
        """The server's own app, which only a server running its own daemon
        has."""
        if self._installer is None:
            raise LinkRefused(
                "This server doesn't run a Signal daemon of its own, so it can't "
                "link a phone to Switch's Signal app. Link the phone to your "
                "team's own signal-cli daemon instead."
            )
        return self._installer

    async def _own_connection(
        self, tenant_id: str, target: OwnConnection
    ) -> tuple[OwnDaemon, _Relink]:
        """The daemon an own connection of this workspace uses, as stored on
        it, and the account it is to link again."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            bridge = await self._bridges.get(session, target.bridge_id)
        if bridge is None:
            raise LinkNotFound(
                f"No messaging app {target.bridge_id} in this workspace."
            )
        if bridge.type != PLATFORM:
            raise LinkRefused(
                f"{bridge.display_name} isn't a Signal connection, so there is no "
                "phone to link to it again."
            )
        config = SignalConnectionConfig.model_validate(bridge.connection_config or {})
        if config.shared or config.daemon_url is None:
            raise LinkRefused(
                f"{bridge.display_name} uses this server's Signal app, not a "
                "daemon of your own. Link it again without naming a connection, "
                "and the phone is linked to the server's app."
            )
        return (
            OwnDaemon(daemon_url=config.daemon_url, daemon_secret=config.daemon_secret),
            _Relink(bridge_id=bridge.id, account=config.account),
        )

    async def _own_daemon(
        self, tenant_id: str, own: OwnDaemon, relink: _Relink | None
    ) -> tuple[SignalDaemon, str]:
        """A client for the workspace's daemon as entered, trimmed, once no
        connection but the one `relink` links again claims it, refused as
        registering a connection to it would be, and it is checked as a
        connection to it would be (allowed, reachable, recent and
        multi-account); and the name of its lease: its origin, so two
        spellings of one daemon share one."""
        try:
            url = clean_daemon_url(own.daemon_url)
            if url is None:
                raise ValueError("enter the address your signal-cli daemon is at")
            lease = daemon_origin(url)
            with tenant_scope(tenant_id):
                await self._lifecycle.reject_held_claims(
                    PLATFORM,
                    wanted_resource=None,
                    wanted_workspace=daemon_claim(url),
                    exclude_bridge_id=None if relink is None else relink.bridge_id,
                )
            await check_own_daemon(url, own.daemon_secret, self._policy)
            daemon = SignalDaemon.for_workspace(url, own.daemon_secret, self._policy)
        except (BridgeClaimConflict, BridgeCredentialError, ValueError) as exc:
            raise LinkRefused(str(exc)) from exc
        return daemon, lease

    async def _start(
        self,
        *,
        tenant_id: str,
        user_id: str,
        flow_id: str,
        mode: LinkMode,
        daemon: SignalDaemon,
        lease: str,
    ) -> tuple[LinkStarted, str]:
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._flows.prune_ended(
                session,
                platform=PLATFORM,
                older_than=ENDED_FLOW_RETENTION,
                daemon_accounts=None,
            )
            await self._refuse_over_cap(session, mode, user_id)
            await self._refuse_pending(session)
            await self._refuse_while_sweep_waits(session, lease)
            taken = await self._leases.try_acquire(
                session,
                daemon=lease,
                flow_id=flow_id,
                holder=self._holder,
                tenant_id=tenant_id,
                ttl=START_LEASE_TTL,
            )
            if not taken:
                raise await self._daemon_busy(session, lease, tenant_id)
            await session.commit()

        try:
            link_uri = await self._ask_for_code(daemon, mode)
            async with tenant_session(self._session_factory, tenant_id) as session:
                try:
                    flow = await self._flows.create_pending(
                        session,
                        flow_id=flow_id,
                        platform=PLATFORM,
                        mode=mode,
                        created_by_user_id=user_id,
                        ttl=LINK_WINDOW,
                    )
                except LinkFlowPending as pending:
                    raise LinkBusy(
                        str(pending),
                        reason="workspace",
                        retry_after_seconds=_seconds_until(pending.flow.expires_at),
                    ) from pending
                if mode == "official":
                    await record_audit_event(
                        session,
                        tenant_id=tenant_id,
                        actor_user_id=user_id,
                        action=AuditAction.MESSAGING_INSTALL_STARTED,
                        target_type="messaging_install",
                        target_id=None,
                        details={"platform": PLATFORM, "link_flow_id": flow_id},
                    )
                # signal-cli holds the code until `finishLink` gives up on it,
                # whatever becomes of this process.
                await self._leases.renew(
                    session,
                    daemon=lease,
                    flow_id=flow_id,
                    holder=self._holder,
                    ttl=_FINISHING_FOR,
                )
                expires_at = flow.expires_at
                await session.commit()
        except BaseException:
            await self._release(lease, flow_id)
            raise
        logger.info(
            "Started a %s Signal link %s for workspace %s", mode, flow_id, tenant_id
        )
        return (
            LinkStarted(
                id=flow_id,
                status="waiting_for_scan",
                qr_svg=qr_svg(link_uri),
                expires_at=expires_at,
            ),
            link_uri,
        )

    async def _daemon_busy(
        self, session: AsyncSession, lease: str, tenant_id: str
    ) -> LinkBusy:
        """Why the daemon's lease could not be taken, and when it frees. A
        link holds it until signal-cli stops waiting on its code, cancelled or
        not, which is up to `FINISH_LINK_TIMEOUT` after it was made; the
        lease says when. Another workspace's link is only called that when
        the lease names another workspace."""
        held = await self._leases.held_for(session, lease)
        row = await self._leases.get(session, lease)
        daemon = (
            "The server's Signal daemon"
            if lease == SERVER_DAEMON
            else "That Signal daemon"
        )
        if row is not None and held is not None and row.holder == UPKEEP_HOLDER:
            return LinkBusy(
                "Switch is tidying up the server's Signal daemon. Try again in "
                "a moment.",
                reason="daemon",
                retry_after_seconds=_seconds(held),
            )
        if row is None or held is None:
            return LinkBusy(
                f"{daemon} is busy just now, and links one phone at a time. "
                "Try again in a moment.",
                reason="daemon",
                retry_after_seconds=_seconds(held),
            )
        if row.flow_tenant_id != tenant_id:
            return LinkBusy(
                f"{daemon} is linking a phone for another workspace, and links "
                "one phone at a time. A new code can be made as soon as it's "
                "done.",
                reason="daemon",
                retry_after_seconds=_seconds(held),
            )
        ours = await self._flows.get(session, row.flow_id)
        if ours is None:
            return LinkBusy(
                "Someone in this workspace is starting a Signal link just now. "
                "Try again in a moment.",
                reason="workspace",
                retry_after_seconds=_seconds(held),
            )
        if ours.status == LINK_LINKED:
            return LinkBusy(
                "Switch is still finishing this workspace's last link on that "
                "daemon. Try again in a moment.",
                reason="daemon",
                retry_after_seconds=_seconds(held),
            )
        frees = max(_seconds(held), _seconds_until(ours.created_at + _FINISHING_FOR))
        which = (
            "the code you cancelled"
            if ours.status == LINK_CANCELLED
            else "this workspace's last code"
        )
        return LinkBusy(
            f"Signal is still waiting for a phone to scan {which}, and keeps "
            "waiting for up to two minutes after a code is made. A new code "
            "can be made as soon as it stops.",
            reason="daemon",
            retry_after_seconds=frees,
        )

    async def _refuse_over_cap(
        self, session: AsyncSession, mode: LinkMode, user_id: str
    ) -> None:
        started = await self._flows.count_started_since(
            session, platform=PLATFORM, mode=mode, since=_HOUR
        )
        to = "to Switch's Signal app" if mode == "official" else "to your own daemon"
        if started >= (
            OFFICIAL_LINKS_PER_HOUR if mode == "official" else OWN_LINKS_PER_HOUR
        ):
            frees = await self._flows.until_one_frees(
                session, platform=PLATFORM, mode=mode, since=_HOUR
            )
            raise LinkRateLimited(
                f"This workspace started {started} Signal links {to} in the last "
                "hour, which is as many as it may. Try again later.",
                retry_after_seconds=_seconds(frees),
            )
        if mode != "official":
            return
        theirs = await self._started_by(user_id)
        if len(theirs) < OFFICIAL_LINKS_PER_PERSON_PER_HOUR:
            return
        raise LinkRateLimited(
            f"You started {len(theirs)} Signal links {to} in the last hour, "
            "across your workspaces, which is as many as one person may. Try "
            "again later.",
            retry_after_seconds=_seconds_until(min(theirs) + _HOUR),
        )

    async def _started_by(self, user_id: str) -> list[datetime]:
        """When each official link `user_id` started in the last hour was
        started, in every workspace they can link in, each read with it
        bound."""
        started: list[datetime] = []
        for tenant_id in await tenants_bindable_by_user(self._session_factory, user_id):
            async with tenant_session(self._session_factory, tenant_id) as session:
                started.extend(
                    await self._flows.started_by_since(
                        session,
                        platform=PLATFORM,
                        mode="official",
                        user_id=user_id,
                        since=_HOUR,
                    )
                )
        return started

    async def _refuse_while_sweep_waits(
        self, session: AsyncSession, lease: str
    ) -> None:
        """A sweep of the server's daemon waiting for the link holding it to
        let go: no new link starts there until it has run, so links cannot
        keep it off the daemon."""
        if lease != SERVER_DAEMON:
            return
        waits = await self._daemon_accounts.sweep_wanted_for(session, lease)
        if waits is None:
            return
        held = await self._leases.held_for(session, lease)
        raise LinkBusy(
            "Switch is about to tidy up the server's Signal daemon, once the "
            "link it is busy with is done. Try again in a few minutes.",
            reason="daemon",
            retry_after_seconds=min(_seconds(waits), _seconds(held) + 15),
        )

    async def _refuse_pending(self, session: AsyncSession) -> None:
        """Another link of this workspace whose code the phone still accepts.
        One past that is left to the lease: a process still waiting on the
        daemon holds it, and one that is gone left it to lapse."""
        pending = await self._flows.waiting(session, platform=PLATFORM)
        if pending is None or pending.expires_at <= datetime.now(UTC):
            return
        raise LinkBusy(
            "Another Signal link is already waiting for its code to be scanned "
            "in this workspace. Finish or cancel it first.",
            reason="workspace",
            retry_after_seconds=_seconds_until(pending.expires_at),
        )

    async def _ask_for_code(self, daemon: SignalDaemon, mode: LinkMode) -> str:
        whose = "The server's Signal daemon" if mode == "official" else "Your daemon"
        try:
            return await daemon.start_link()
        except SignalDaemonError as exc:
            raise LinkRefused(
                f"{whose} would not start a link: {exc.message}."
            ) from exc
        except httpx.HTTPError as exc:
            raise LinkUnreachable(
                f"{whose} could not be reached to start a link ({exc!r})."
            ) from exc

    # ── Waiting on the phone ─────────────────────────────────────────────────

    async def _wait(self, link: _Link) -> None:
        """Wait for `finishLink`, keeping the lease and heartbeat, then end
        the flow. Background work: a failure is logged, never raised. One
        renewal that fails does not end the wait: the daemon still holds the
        code and may link the phone, and only this task can record what it
        links."""
        finishing = asyncio.create_task(
            link.daemon.finish_link(link.link_uri, DEVICE_NAME)
        )
        try:
            noticed = False
            while True:
                done, _ = await asyncio.wait({finishing}, timeout=HEARTBEAT_SECONDS)
                if finishing in done:
                    break
                try:
                    waiting = await self._beat(link)
                except Exception:
                    logger.warning(
                        "Could not renew the lease and heartbeat of Signal link "
                        "%s; still waiting for the daemon",
                        link.id,
                        exc_info=True,
                    )
                    continue
                if not waiting and not noticed:
                    noticed = True
                    logger.info(
                        "Signal link %s ended while the daemon still holds it; "
                        "waiting for the daemon to let go",
                        link.id,
                    )
            await self._finished(link, finishing)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Signal link %s failed unexpectedly", link.id)
            await self._fail_quietly(
                link, "Switch failed while finishing the link. Try again."
            )
        finally:
            if finishing.done():
                await self._release(link.lease, link.id)
            else:
                finishing.cancel()
                logger.warning(
                    "Stopped waiting on Signal link %s while the daemon still "
                    "holds its code; the lease on daemon %s lapses when the "
                    "daemon gives up on it",
                    link.id,
                    link.lease,
                )
            if link.mode == "own":
                await link.daemon.aclose()

    async def _beat(self, link: _Link) -> bool:
        """Renew the lease and the heartbeat; whether the flow still waits."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            waiting = await self._flows.heartbeat(session, link.id)
            renewed = await self._leases.renew(
                session,
                daemon=link.lease,
                flow_id=link.id,
                holder=self._holder,
                ttl=LEASE_TTL,
            )
            await session.commit()
        if not renewed:
            logger.error(
                "Signal link %s lost its lease on daemon %s while the daemon was "
                "still finishing it; another link may run beside it",
                link.id,
                link.lease,
            )
        return waiting

    async def _finished(
        self, link: _Link, finishing: asyncio.Task[SignalAccount]
    ) -> None:
        try:
            account = finishing.result()
        except SignalDaemonError as exc:
            await self._refused(link, exc)
            return
        except httpx.TimeoutException:
            await self._end(link, "expired", error=None)
            return
        except httpx.HTTPError as exc:
            await self._end(
                link,
                "failed",
                error=(
                    "Switch lost contact with the Signal daemon while waiting for "
                    f"the phone ({exc!r}). Try again."
                ),
            )
            return
        await self._linked(link, account)

    async def _refused(self, link: _Link, exc: SignalDaemonError) -> None:
        if _no_scan(exc):
            await self._end(link, "expired", error=None)
            return
        if exc.code == USER_ERROR and _ALREADY_EXISTS.match(exc.message):
            if link.mode == "official":
                error = (
                    "That Signal account is already connected to Switch on this server."
                )
            elif link.relink is not None:
                error = (
                    "Your daemon already has the Signal account that phone holds, "
                    "so it doesn't need linking again. Restart this connection to "
                    "pick it up."
                )
            else:
                error = (
                    "Your daemon already has that Signal account. Pick it from "
                    "the daemon's accounts instead of linking it again."
                )
        elif exc.code == IO_ERROR and _DEVICE_LIMIT in exc.message:
            error = (
                "That phone already has as many linked devices as Signal "
                "allows. Remove one under Signal → Settings → Linked devices, "
                "then get a new code."
            )
        elif exc.code == IO_ERROR and _RATE_LIMITED in exc.message:
            error = (
                "Signal is limiting how often that phone can link devices. "
                "Wait a while, then get a new code."
            )
        else:
            error = (
                f"Signal couldn't finish linking the phone: {_said(exc)}. Get a "
                "new code and try again."
            )
        await self._end(link, "failed", error=error)

    async def _end(self, link: _Link, outcome: _Outcome, *, error: str | None) -> None:
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            if outcome == "expired":
                ended = await self._flows.expire(session, link.id)
            else:
                ended = await self._flows.fail(session, link.id, error=error or "")
            await session.commit()
        logger.log(
            logging.WARNING if outcome == "failed" else logging.INFO,
            "Signal link %s ended %s%s",
            link.id,
            outcome if ended is not None else f"{outcome} (it had already ended)",
            f": {error}" if error else "",
        )

    async def _fail_quietly(self, link: _Link, error: str) -> None:
        try:
            async with tenant_session(self._session_factory, link.tenant_id) as session:
                await self._flows.fail(session, link.id, error=error)
                await self._flows.fail_unbridged(session, link.id, error=error)
                await session.commit()
        except Exception:
            logger.exception("Could not record Signal link %s as failed", link.id)

    # ── The phone linked ─────────────────────────────────────────────────────

    async def _linked(self, link: _Link, account: SignalAccount) -> None:
        """Record the account at once, whatever happens next; refuse what an
        official link may not become before the flow counts as linked; then
        make the install and bridge. An account on the server's daemon is
        also recorded apart from the flow, which its workspace may delete."""
        if link.mode == "official":
            async with self._session_factory() as session:
                await self._daemon_accounts.record_linked(
                    session, daemon=SERVER_DAEMON, aci=account.aci
                )
                await session.commit()
        try:
            async with tenant_session(self._session_factory, link.tenant_id) as session:
                await self._flows.set_account(
                    session,
                    link.id,
                    account_aci=account.aci,
                    account_number=account.number,
                )
                await session.commit()
        except LinkFlowNotFound:
            logger.warning(
                "Signal link %s linked account %s after its flow was deleted "
                "with workspace %s; deleting what it made",
                link.id,
                account.aci,
                link.tenant_id,
            )
            if await self._goes(link, account, "unless_held"):
                await self._delete(link, account)
            return

        try:
            if link.mode == "official":
                await self._refuse_install(link, account)
            elif link.relink is not None:
                _refuse_other_account(link.relink, account)
        except _NotInstalled as refused:
            await self._refuse_linked(link, account, refused, linked=False)
            return

        async with tenant_session(self._session_factory, link.tenant_id) as session:
            marked = await self._flows.mark_linked(session, link.id)
            await session.commit()
        if marked is None:
            logger.info(
                "Signal link %s was cancelled or ran out before the phone "
                "finished it; deleting the account it made",
                link.id,
            )
            if await self._goes(link, account, "unless_held"):
                await self._delete(link, account)
                async with tenant_session(
                    self._session_factory, link.tenant_id
                ) as session:
                    await self._flows.explain_unlinked(
                        session, link.id, error=_LINKED_LATE
                    )
                    await session.commit()
            return
        if link.relink is not None:
            try:
                await self._relinked(link, link.relink.bridge_id)
            except _NotInstalled as refused:
                await self._refuse_linked(link, account, refused, linked=True)
                return
            logger.info(
                "Linked own Signal connection %s of workspace %s again",
                link.relink.bridge_id,
                link.tenant_id,
            )
            return
        if link.mode == "own":
            logger.info("Linked a phone to workspace %s's own daemon", link.tenant_id)
            return
        created_by = marked.created_by_user_id
        try:
            with tenant_scope(link.tenant_id):
                bridge_id = await self._install(link, account, created_by)
        except _NotInstalled as refused:
            await self._refuse_linked(link, account, refused, linked=True)
            return
        logger.info(
            "Linked Signal account %s to workspace %s as bridge %s",
            account.aci,
            link.tenant_id,
            bridge_id,
        )

    async def _refuse_install(self, link: _Link, account: SignalAccount) -> None:
        """What an official link may not become: an account another workspace
        holds, or a second account for a workspace that has one."""
        holder = await tenant_of_messaging_install(
            self._session_factory, PLATFORM, account.aci
        )
        if holder is not None and holder != link.tenant_id:
            raise _NotInstalled(
                _TAKEN, reason="held_by_another_workspace", discard="replaced"
            )
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            live = await self._installs.list_active(session, platform=PLATFORM)
        if live and live[0].external_workspace_id != account.aci:
            raise _NotInstalled(
                "This workspace's Signal connection uses a different account. "
                "Disconnect Signal first to switch accounts.",
                reason="workspace_has_another_account",
                discard="unless_held",
            )

    async def _refuse_linked(
        self,
        link: _Link,
        account: SignalAccount,
        refused: _NotInstalled,
        *,
        linked: bool,
    ) -> None:
        goes = refused.discard != "keep" and await self._goes(
            link, account, refused.discard
        )
        error = f"{refused} {_REMOVE_DEVICE}" if goes else str(refused)
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            if linked:
                await self._flows.fail_unbridged(session, link.id, error=error)
            elif await self._flows.fail(session, link.id, error=error) is None and goes:
                await self._flows.explain_unlinked(session, link.id, error=error)
            await session.commit()
        logger.warning(
            "Signal link %s linked account %s and was refused (%s)",
            link.id,
            account.aci,
            refused.reason,
        )
        if goes:
            await self._delete(link, account)

    async def _install(
        self, link: _Link, account: SignalAccount, created_by: str | None
    ) -> str:
        """The workspace's install of the account and its bridge, or a
        relink of the install it already has. Returns the bridge's id."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            live = await self._installs.get_for_workspace(
                session, platform=PLATFORM, external_workspace_id=account.aci
            )
            if live is not None:
                await self._installs.refresh(
                    session,
                    install_id=live.id,
                    scopes="",
                    platform_data=HEALTH_CLEARED,
                )
                await session.commit()
                install_id, bridge_id = live.id, live.bridge_id
            else:
                install_id, bridge_id = None, None
        if install_id is not None and bridge_id is not None:
            await self._refuse_overdue(link, bridge_id)
            await self._relinked(link, bridge_id)
            return bridge_id
        if created_by is None:
            raise _NotInstalled(
                "The admin who started this link no longer has an account, so "
                "Switch can't record who connected Signal. Start again.",
                reason="creator_gone",
                discard="unless_held" if install_id is None else "keep",
            )
        # Run to the end even when this process stops meanwhile: stopped
        # halfway, the install would hold the account with no connection, or
        # a connection would run that no install points at.
        return await finish_shielded(
            self._connect(link, account, install_id, created_by)
        )

    async def _connect(
        self,
        link: _Link,
        account: SignalAccount,
        install_id: str | None,
        created_by: str,
    ) -> str:
        """Build the install's bridge. A live install that points at none may
        already have one on the account, registered by a link that stopped
        before pointing the install at it; that one is taken, never a second
        made beside it, which would read the same account. The flow records
        it only once it has restarted, so a restart that fails fails the
        flow."""
        if install_id is None:
            install_id = await self._record_install(link, account, created_by)
        else:
            unpointed = await self._unpointed_bridge(link, install_id)
            if unpointed is not None:
                await self._refuse_overdue(link, unpointed)
                logger.warning(
                    "Signal install %s points at no bridge, but bridge %s already "
                    "runs on account %s; pointing the install at it",
                    install_id,
                    unpointed,
                    account.aci,
                )
                async with tenant_session(
                    self._session_factory, link.tenant_id
                ) as session:
                    await self._point_install(
                        session, link, account, install_id, unpointed, created_by
                    )
                    await session.commit()
                await self._relinked(link, unpointed)
                return unpointed
        return await self._build_bridge(link, account, install_id, created_by)

    async def _unpointed_bridge(self, link: _Link, install_id: str) -> str | None:
        """The connection the install is to point at, if a link before this
        one registered it (`bridge_for_unpointed_install`)."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            install = await self._installs.get(session, install_id=install_id)
            bridges = await self._bridges.get_all(session)
        return bridge_for_unpointed_install(bridges, install)

    async def _refuse_overdue(self, link: _Link, bridge_id: str) -> None:
        """A connection whose phone never confirmed it in time keeps its old
        code, which is overdue, so the account linked into it again would be
        deleted by the next sweep. It is started over instead."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            bridge = await self._bridges.get(session, bridge_id)
        if bridge is not None and overdue_unconfirmed_account(
            bridge, datetime.now(UTC) - CONFIRMATION_DEADLINE
        ):
            raise _NotInstalled(
                "This Signal connection was never confirmed from its phone, so "
                "linking it again won't help. Disconnect Signal and connect it "
                "again to start over.",
                reason="never_confirmed",
                discard="unless_held",
            )

    async def _relinked(self, link: _Link, bridge_id: str) -> None:
        """The same account linked again after it was lost: its bridge reads
        it afresh."""
        try:
            await self._lifecycle.restart(bridge_id)
        except Exception as exc:
            logger.exception(
                "Bridge %s did not restart after its Signal account was linked again",
                bridge_id,
            )
            raise _NotInstalled(
                "Switch linked the account again, but the connection could not "
                f"restart to use it ({exc}). Restart it, or try again.",
                reason="restart_failed",
                discard="keep",
            ) from exc
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            await self._flows.set_bridge(session, link.id, bridge_id)
            await session.commit()

    async def _record_install(
        self, link: _Link, account: SignalAccount, created_by: str
    ) -> str:
        """Claim the account for the workspace. The unique indexes decide:
        one workspace per account, one Signal install per workspace."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            try:
                install = await self._installs.record_install(
                    session,
                    platform=PLATFORM,
                    external_workspace_id=account.aci,
                    encrypted_bot_token=None,
                    scopes="",
                    platform_data={},
                    user_id=created_by,
                )
            except MessagingInstallClaimedError as exc:
                raise _NotInstalled(
                    _TAKEN, reason="held_by_another_workspace", discard="replaced"
                ) from exc
            except IntegrityError as exc:
                raise _NotInstalled(
                    "This workspace connected a different Signal account while "
                    "this one was linking. Disconnect Signal first to switch "
                    "accounts.",
                    reason="workspace_has_another_account",
                    discard="unless_held",
                ) from exc
            install_id = install.id
            await session.commit()
        return install_id

    async def _build_bridge(
        self, link: _Link, account: SignalAccount, install_id: str, created_by: str
    ) -> str:
        """Register the bridge on the install, and point both the install and
        the flow at it. A bridge that cannot be registered ends the install,
        so it holds the account for nothing no longer; one registered that
        the install can't be pointed at is removed with it, so it doesn't run
        on with no install pointing at it."""
        grant = account_grant(account)
        try:
            bridge = await self._lifecycle.register(
                bridge_type=PLATFORM,
                display_name=grant.workspace_name,
                connection_config=self._official().connection_config(grant),
                channel_creation_enabled=False,
                preconfigured=False,
            )
        except Exception as exc:
            logger.exception(
                "The bridge for Signal account %s could not be registered",
                account.aci,
            )
            async with tenant_session(self._session_factory, link.tenant_id) as session:
                await self._installs.end(
                    session, install_id=install_id, status=INSTALL_DISCONNECTED
                )
                await session.commit()
            raise _NotInstalled(
                f"Switch linked the phone but could not set up the connection "
                f"({exc}). Try again.",
                reason="bridge_not_registered",
                discard="unless_held",
            ) from exc
        try:
            await self._point_at(link, account, install_id, bridge.id, created_by)
        except Exception as exc:
            logger.exception(
                "Bridge %s for Signal account %s was registered but its install "
                "could not be pointed at it; ending the install and removing it",
                bridge.id,
                account.aci,
            )
            await self._undo_install(link, install_id, bridge.id)
            raise _NotInstalled(
                f"Switch linked the phone but could not finish setting up the "
                f"connection ({exc}). Try again.",
                reason="install_not_pointed",
                discard="unless_held",
            ) from exc
        return bridge.id

    async def _undo_install(self, link: _Link, install_id: str, bridge_id: str) -> None:
        """End the install, then remove its bridge: with the install ended
        first, the bridge deletes the account as it goes. Each failure is
        logged and the other still tried. A bridge left behind reads nothing
        once the install has ended, and a link again takes it if the install
        stays."""
        try:
            async with tenant_session(self._session_factory, link.tenant_id) as session:
                await self._installs.end(
                    session, install_id=install_id, status=INSTALL_DISCONNECTED
                )
                await session.commit()
        except Exception:
            logger.exception(
                "Could not end Signal install %s, whose bridge %s could not be "
                "pointed at",
                install_id,
                bridge_id,
            )
        try:
            await self._lifecycle.remove(bridge_id)
        except Exception:
            logger.exception(
                "Could not remove bridge %s, registered for Signal install %s "
                "and never pointed at; delete it under Messaging apps",
                bridge_id,
                install_id,
            )

    async def _point_at(
        self,
        link: _Link,
        account: SignalAccount,
        install_id: str,
        bridge_id: str,
        created_by: str,
    ) -> None:
        """Point the install and the flow at the bridge, and record that the
        workspace connected the account."""
        async with tenant_session(self._session_factory, link.tenant_id) as session:
            await self._point_install(
                session, link, account, install_id, bridge_id, created_by
            )
            await self._flows.set_bridge(session, link.id, bridge_id)
            await session.commit()

    async def _point_install(
        self,
        session: AsyncSession,
        link: _Link,
        account: SignalAccount,
        install_id: str,
        bridge_id: str,
        created_by: str,
    ) -> None:
        """Point the install at the bridge, and record that the workspace
        connected the account, in the caller's transaction."""
        await self._installs.attach_bridge(
            session, install_id=install_id, bridge_id=bridge_id
        )
        await record_audit_event(
            session,
            tenant_id=link.tenant_id,
            actor_user_id=created_by,
            action=AuditAction.MESSAGING_INSTALL_CONNECTED,
            target_type="messaging_install",
            target_id=install_id,
            details={
                "platform": PLATFORM,
                "external_workspace_id": account.aci,
                "workspace_name": f"Signal account {account.aci[:8]}",
                "bridge_id": bridge_id,
                "scopes": "",
                "link_flow_id": link.id,
            },
        )

    async def _goes(
        self, link: _Link, account: SignalAccount, discard: _Discard
    ) -> bool:
        """Whether an account a link made on the server's daemon is to be
        deleted. Never one this workspace's install holds, and never one
        another workspace's holds unless this link `replaced` that copy: then
        that install is left to find its account gone and ask to be linked
        again. Never one on a workspace's own daemon, which is theirs to keep
        or remove."""
        if link.mode == "own":
            logger.warning(
                "Left Signal account %s that link %s made on workspace %s's own "
                "daemon: Switch deletes nothing there",
                account.aci,
                link.id,
                link.tenant_id,
            )
            return False
        holder = await tenant_of_messaging_install(
            self._session_factory, PLATFORM, account.aci
        )
        if holder is not None and (discard != "replaced" or holder == link.tenant_id):
            logger.warning(
                "Left Signal account %s on the server's daemon: workspace %s holds it",
                account.aci,
                holder,
            )
            return False
        if holder is not None:
            logger.warning(
                "Signal link %s of workspace %s linked account %s, which "
                "workspace %s installed and whose device was removed from the "
                "phone; deleting what the link made, so that install asks to "
                "be linked again",
                link.id,
                link.tenant_id,
                account.aci,
                holder,
            )
        return True

    async def _delete(self, link: _Link, account: SignalAccount) -> None:
        """Delete the server daemon's copy of an account a link made. A
        failure is left to the sweep, which finds the account in Switch's
        record of the accounts its links made. A daemon that could not open
        the account's files deleted nothing: the account is marked for the
        sweep to delete (`mark_delete_on_sight`), and the operator warned."""
        try:
            deletion = await link.daemon.delete_local_account_data(account.aci)
        except (SignalDaemonError, httpx.HTTPError):
            logger.exception(
                "Could not delete Signal account %s that link %s made; the sweep "
                "tries again",
                account.aci,
                link.id,
            )
            return
        if deletion == "not_held":
            async with self._session_factory() as session:
                await self._daemon_accounts.mark_delete_on_sight(
                    session, daemon=SERVER_DAEMON, aci=account.aci
                )
                await session.commit()
            logger.warning(
                "The server's Signal daemon deleted nothing of Signal account %s "
                "that link %s made: it could not open the account's files, so "
                "its keys may still be on the daemon's volume, and its next "
                "restart may fail on them for every workspace. Remove them by "
                "hand as in the Signal docs' operator runbook, 'A corrupt "
                "account stops the daemon', and see 'An account missing from "
                "the daemon' there; a restart is enough only if the failure was "
                "transient. Switch keeps asking the daemon to delete the "
                "account until it does.",
                account.aci,
                link.id,
            )
            return
        async with self._session_factory() as session:
            await self._daemon_accounts.note_deleted(
                session, daemon=SERVER_DAEMON, aci=account.aci
            )
            await session.commit()
        logger.info("Deleted Signal account %s that link %s made", account.aci, link.id)

    async def _release(self, lease: str, flow_id: str) -> None:
        try:
            async with self._session_factory() as session:
                await self._leases.release(
                    session, daemon=lease, flow_id=flow_id, holder=self._holder
                )
                await session.commit()
        except Exception:
            logger.exception(
                "Could not let go of the lease on Signal daemon %s for link %s; "
                "it lapses on its own",
                lease,
                flow_id,
            )

    # ── Reading and cancelling ───────────────────────────────────────────────

    async def read(self, *, tenant_id: str, flow_id: str) -> LinkView:
        async with tenant_session(self._session_factory, tenant_id) as session:
            flow = await self._flow(session, flow_id)
            bridge = (
                None
                if flow.bridge_id is None
                else await self._bridges.get(session, flow.bridge_id)
            )
            return _view(flow, bridge)

    async def cancel(self, *, tenant_id: str, flow_id: str) -> None:
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._flow(session, flow_id)
            cancelled = await self._flows.cancel(session, flow_id)
            await session.commit()
        if cancelled is not None:
            logger.info("Cancelled Signal link %s in workspace %s", flow_id, tenant_id)

    async def _flow(self, session: AsyncSession, flow_id: str) -> MessagingLinkFlow:
        flow = await self._flows.get(session, flow_id)
        if flow is None or flow.platform != PLATFORM:
            raise LinkNotFound(f"No Signal link {flow_id} in this workspace.")
        return flow


def _refuse_other_account(relink: _Relink, account: SignalAccount) -> None:
    """A connection linked again must get its own account back: another
    would leave it pointing at an account its daemon still lacks."""
    if find_account([account], relink.account) is not None:
        return
    linked = account.number or account.aci
    raise _NotInstalled(
        f"That phone linked Signal account {linked}, but this connection uses "
        f"{relink.account}. Switch left {linked} on your daemon; remove it "
        f"there if you don't need it, and link again from the phone that holds "
        f"{relink.account}.",
        reason="another_account",
        discard="keep",
    )


def _no_scan(exc: SignalDaemonError) -> bool:
    """Whether signal-cli gave up on a code no phone scanned."""
    if exc.code == IO_ERROR:
        return _NO_SCAN in exc.message
    return exc.code == USER_ERROR and exc.message.startswith(_TIMED_OUT)


def _said(exc: SignalDaemonError) -> str:
    """What signal-cli said, fit to show an admin: its first line, without
    its wrapping, paths or anything like a phone number."""
    lines = exc.message.strip().splitlines()
    said = lines[0] if lines else ""
    wrapped = _WRAPPED.match(said)
    if wrapped is not None:
        said = wrapped["reason"]
    said = _PATH.sub("[path]", _QUOTED.sub("[path]", said))
    said = redact_numbers(said).strip().rstrip(".")
    return said or f"no reason given (code {exc.code})"


def _view(flow: MessagingLinkFlow, bridge: CollaborationBridge | None) -> LinkView:
    status: LinkStatus = flow.status  # type: ignore[assignment]
    account = (
        None
        if flow.account_aci is None
        else LinkedAccount(number=flow.account_number, aci=flow.account_aci)
    )
    return LinkView(
        id=flow.id,
        status=status,
        expires_at=flow.expires_at,
        error=flow.error,
        account=account,
        bridge_id=flow.bridge_id,
        confirmation=_confirmation(bridge, flow.account_aci),
    )


def _confirmation(
    bridge: CollaborationBridge | None, aci: str | None
) -> LinkConfirmation | None:
    """The code the bridge asked its phone to send, once it has made one for
    this account."""
    if bridge is None or aci is None:
        return None
    stored = (bridge.adapter_state or {}).get("confirmation")
    if not isinstance(stored, dict) or not isinstance(stored.get("code"), str):
        return None
    if normalize_aci(str(stored.get("account") or "")) != normalize_aci(aci):
        return None
    return LinkConfirmation(
        code=stored["code"], confirmed=bool(stored.get("confirmed_at"))
    )


def _seconds(remaining: timedelta | None) -> int:
    if remaining is None:
        return 1
    return max(1, math.ceil(remaining.total_seconds()))


def _seconds_until(moment: datetime) -> int:
    return _seconds(moment - datetime.now(UTC))
