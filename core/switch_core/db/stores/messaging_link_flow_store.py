"""Links of a messaging account to Switch as a linked device of the phone that
holds it (Signal): one row per attempt, in the workspace that made it.

A flow is started by an admin's request and ends a minute or two later on
whichever process is waiting on the phone, so every step that ends it is a
conditional update from `waiting_for_scan`: of two processes racing to end
one, exactly one does, and the other is told it lost. The address the code
shows and an own daemon's address and secret are keyring-encrypted, and both
are cleared as the flow ends. Ended flows are pruned after a few days
(`prune_ended`), except an official link's whose account may still be on the
server's daemon. Which accounts Switch's links made is also recorded for the
whole server (`MessagingDaemonStore`), which outlives the flow's workspace.

Every method but the `…_across_workspaces` ones runs on the caller's
session, bound to the workspace, and leaves the commit to the caller.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import Interval, Update, delete, func, select, text, type_coerce, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import MessagingLinkFlow, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.keys import Keyring

LINK_WAITING = "waiting_for_scan"
LINK_LINKED = "linked"
LINK_FAILED = "failed"
LINK_EXPIRED = "expired"
LINK_CANCELLED = "cancelled"

#: How long an ended flow is kept before `prune_ended` may delete it.
ENDED_FLOW_RETENTION = timedelta(days=3)

LinkMode = Literal["official", "own"]


@dataclass(frozen=True)
class OwnDaemon:
    """A workspace's own daemon, as an own link reaches it."""

    daemon_url: str
    daemon_secret: str | None


class LinkFlowPending(RuntimeError):
    """Another link is waiting for a scan in this workspace, on this platform.
    `flow` is that link, so the caller can say when it ends."""

    def __init__(self, flow: MessagingLinkFlow) -> None:
        super().__init__(
            f"Another {flow.platform} link is already waiting for its code to be "
            "scanned in this workspace. Finish or cancel it, or wait for it to "
            "expire, before starting another."
        )
        self.flow = flow


class LinkFlowNotFound(RuntimeError):
    """No link flow of that id is visible to the workspace bound on this
    session. Not visible and not there are the same answer."""


class LinkFlowAccountMismatch(RuntimeError):
    """The flow already recorded a different account than the one given."""


class MessagingLinkFlowStore:
    def __init__(self, keyring: Keyring) -> None:
        self._keyring = keyring

    async def create_pending(
        self,
        session: AsyncSession,
        *,
        flow_id: str,
        platform: str,
        mode: LinkMode,
        created_by_user_id: str,
        link_uri: str,
        own_daemon: OwnDaemon | None,
        ttl: timedelta,
    ) -> MessagingLinkFlow:
        """Record a link waiting for its code to be scanned, expiring `ttl`
        from now by the database's clock, in the workspace bound to the
        session. `flow_id` is the caller's, so it can take the daemon's lease
        under it before the daemon hands out the code.

        One flow waits per workspace and platform: raises `LinkFlowPending`,
        naming it, when another does. A flow still waiting past its expiry is
        expired first, since whatever waited on it is gone.
        """
        if (mode == "own") != (own_daemon is not None):
            raise ValueError("an own link names its daemon, and an official one none")
        await session.execute(
            _ending(LINK_EXPIRED, error=None).where(
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.platform == platform,
                MessagingLinkFlow.expires_at <= func.now(),
            )
        )
        created = await session.execute(
            insert(MessagingLinkFlow)
            .values(
                id=flow_id,
                tenant_id=require_tenant_id(),
                platform=platform,
                mode=mode,
                created_by_user_id=created_by_user_id,
                status=LINK_WAITING,
                encrypted_link_uri=self._keyring.encrypt(link_uri),
                encrypted_own_daemon=(
                    None
                    if own_daemon is None
                    else self._keyring.encrypt(
                        json.dumps(
                            {
                                "daemon_url": own_daemon.daemon_url,
                                "daemon_secret": own_daemon.daemon_secret,
                            }
                        )
                    )
                ),
                expires_at=func.now() + ttl,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "platform"],
                index_where=text("status = 'waiting_for_scan'"),
            )
            .returning(MessagingLinkFlow.id)
        )
        if created.scalar_one_or_none() is None:
            pending = await session.scalar(
                select(MessagingLinkFlow).where(
                    MessagingLinkFlow.tenant_id == require_tenant_id(),
                    MessagingLinkFlow.platform == platform,
                    MessagingLinkFlow.status == LINK_WAITING,
                )
            )
            if pending is None:
                raise RuntimeError(
                    f"A {platform} link was refused as another was waiting, and "
                    "none is waiting now: it ended meanwhile. Try again."
                )
            raise LinkFlowPending(pending)
        flow = await self.get(session, flow_id)
        if flow is None:
            raise LinkFlowNotFound(f"link flow {flow_id} vanished as it was made")
        return flow

    async def get(
        self, session: AsyncSession, flow_id: str
    ) -> MessagingLinkFlow | None:
        flow: MessagingLinkFlow | None = await session.scalar(
            select(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
            )
            .execution_options(populate_existing=True)
        )
        return flow

    def link_uri(self, flow: MessagingLinkFlow) -> str | None:
        """The address the flow's code shows, or None once the flow ended."""
        if flow.encrypted_link_uri is None:
            return None
        return self._keyring.decrypt(flow.encrypted_link_uri)

    def own_daemon(self, flow: MessagingLinkFlow) -> OwnDaemon | None:
        """The workspace daemon an own link runs against; None for an
        official link."""
        if flow.encrypted_own_daemon is None:
            return None
        stored: dict[str, Any] = json.loads(
            self._keyring.decrypt(flow.encrypted_own_daemon)
        )
        return OwnDaemon(
            daemon_url=stored["daemon_url"], daemon_secret=stored["daemon_secret"]
        )

    async def heartbeat(self, session: AsyncSession, flow_id: str) -> bool:
        """Note that the process waiting on the phone is still there; whether
        the flow is still waiting."""
        result = await session.execute(
            update(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.status == LINK_WAITING,
            )
            .values(heartbeat_at=func.now())
            .returning(MessagingLinkFlow.id)
        )
        return result.scalar_one_or_none() is not None

    async def set_account(
        self,
        session: AsyncSession,
        flow_id: str,
        *,
        account_aci: str,
        account_number: str | None,
    ) -> MessagingLinkFlow:
        """Record the account the link made, whatever the flow's status: a
        flow cancelled or expired while the phone was linking still made it,
        and a sweep finds it here. Raises `LinkFlowAccountMismatch` when the
        flow already recorded a different account."""
        updated = await session.scalar(
            update(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                (MessagingLinkFlow.account_aci.is_(None))
                | (MessagingLinkFlow.account_aci == account_aci),
            )
            .values(
                account_aci=account_aci,
                account_number=account_number,
                updated_at=func.now(),
            )
            .returning(MessagingLinkFlow)
            .execution_options(populate_existing=True)
        )
        if updated is not None:
            return updated
        if await self.get(session, flow_id) is None:
            raise LinkFlowNotFound(f"no link flow {flow_id} in this workspace")
        raise LinkFlowAccountMismatch(
            f"link flow {flow_id} already recorded a different account"
        )

    async def mark_linked(
        self, session: AsyncSession, flow_id: str
    ) -> MessagingLinkFlow | None:
        """End a waiting flow as linked; None when it was no longer waiting."""
        return await self._end(session, flow_id, LINK_LINKED, error=None)

    async def fail(
        self, session: AsyncSession, flow_id: str, *, error: str
    ) -> MessagingLinkFlow | None:
        """End a waiting flow as failed, saying why in words an admin reads;
        None when it was no longer waiting."""
        return await self._end(session, flow_id, LINK_FAILED, error=error)

    async def expire(
        self, session: AsyncSession, flow_id: str
    ) -> MessagingLinkFlow | None:
        """End a waiting flow as expired; None when it was no longer waiting."""
        return await self._end(session, flow_id, LINK_EXPIRED, error=None)

    async def cancel(
        self, session: AsyncSession, flow_id: str
    ) -> MessagingLinkFlow | None:
        """End a waiting flow as cancelled; None when it was no longer waiting."""
        return await self._end(session, flow_id, LINK_CANCELLED, error=None)

    async def _end(
        self,
        session: AsyncSession,
        flow_id: str,
        status: str,
        *,
        error: str | None,
    ) -> MessagingLinkFlow | None:
        ended: MessagingLinkFlow | None = await session.scalar(
            _ending(status, error=error)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
            )
            .returning(MessagingLinkFlow)
            .execution_options(populate_existing=True)
        )
        return ended

    async def set_bridge(
        self, session: AsyncSession, flow_id: str, bridge_id: str
    ) -> MessagingLinkFlow | None:
        """Record the bridge a linked flow became, and when; None unless the
        flow is linked and holds no bridge yet."""
        bridged: MessagingLinkFlow | None = await session.scalar(
            update(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.status == LINK_LINKED,
                MessagingLinkFlow.bridge_id.is_(None),
            )
            .values(bridge_id=bridge_id, bridged_at=func.now(), updated_at=func.now())
            .returning(MessagingLinkFlow)
            .execution_options(populate_existing=True)
        )
        return bridged

    async def fail_unbridged(
        self, session: AsyncSession, flow_id: str, *, error: str
    ) -> MessagingLinkFlow | None:
        """End a linked flow that could not become a bridge as failed, saying
        why; None unless the flow is linked and holds no bridge. The phone did
        link, so the flow left waiting already; what failed was Switch's half."""
        failed: MessagingLinkFlow | None = await session.scalar(
            update(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.status == LINK_LINKED,
                MessagingLinkFlow.bridge_id.is_(None),
            )
            .values(status=LINK_FAILED, error=error, updated_at=func.now())
            .returning(MessagingLinkFlow)
            .execution_options(populate_existing=True)
        )
        return failed

    async def waiting(
        self, session: AsyncSession, *, platform: str
    ) -> MessagingLinkFlow | None:
        """The bound workspace's flow of `platform` waiting for a scan, past
        its expiry or not."""
        flow: MessagingLinkFlow | None = await session.scalar(
            select(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.platform == platform,
                MessagingLinkFlow.status == LINK_WAITING,
            )
            .execution_options(populate_existing=True)
        )
        return flow

    async def until_one_frees(
        self, session: AsyncSession, *, platform: str, mode: LinkMode, since: timedelta
    ) -> timedelta | None:
        """How long until the oldest `mode` link of `platform` the bound
        workspace started in the last `since` falls out of that window, by the
        database's clock; None when it started none."""
        remaining: timedelta | None = await session.scalar(
            select(
                type_coerce(
                    func.min(MessagingLinkFlow.created_at) + since - func.now(),
                    Interval,
                )
            ).where(
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.platform == platform,
                MessagingLinkFlow.mode == mode,
                MessagingLinkFlow.created_at > func.now() - since,
            )
        )
        return remaining

    async def started_by_since(
        self,
        session: AsyncSession,
        *,
        platform: str,
        mode: LinkMode,
        user_id: str,
        since: timedelta,
    ) -> list[datetime]:
        """When each `mode` link of `platform` that `user_id` started in the
        bound workspace in the last `since` was started, for a cap on one
        person across their workspaces."""
        return list(
            await session.scalars(
                select(MessagingLinkFlow.created_at).where(
                    MessagingLinkFlow.tenant_id == require_tenant_id(),
                    MessagingLinkFlow.platform == platform,
                    MessagingLinkFlow.mode == mode,
                    MessagingLinkFlow.created_by_user_id == user_id,
                    MessagingLinkFlow.created_at > func.now() - since,
                )
            )
        )

    async def count_started_since(
        self, session: AsyncSession, *, platform: str, mode: LinkMode, since: timedelta
    ) -> int:
        """How many `mode` links of `platform` the bound workspace started in
        the last `since`, for its cap."""
        return int(
            await session.scalar(
                select(func.count())
                .select_from(MessagingLinkFlow)
                .where(
                    MessagingLinkFlow.tenant_id == require_tenant_id(),
                    MessagingLinkFlow.platform == platform,
                    MessagingLinkFlow.mode == mode,
                    MessagingLinkFlow.created_at > func.now() - since,
                )
            )
            or 0
        )

    async def prune_ended(
        self,
        session: AsyncSession,
        *,
        platform: str,
        older_than: timedelta,
        daemon_accounts: frozenset[str] | None,
    ) -> int:
        """Delete the bound workspace's flows of `platform` that ended more
        than `older_than` ago; how many. An official flow that linked an
        account is kept while that account may still be on the server's
        daemon: unless it is missing from `daemon_accounts`, the ACIs the
        daemon listed, and always where they are not known (None)."""
        kept_official = (MessagingLinkFlow.mode == "official") & (
            MessagingLinkFlow.account_aci.is_not(None)
        )
        if daemon_accounts is not None:
            kept_official &= MessagingLinkFlow.account_aci.in_(sorted(daemon_accounts))
        pruned = await session.scalars(
            delete(MessagingLinkFlow)
            .where(
                MessagingLinkFlow.tenant_id == require_tenant_id(),
                MessagingLinkFlow.platform == platform,
                MessagingLinkFlow.status != LINK_WAITING,
                MessagingLinkFlow.updated_at < func.now() - older_than,
                ~kept_official,
            )
            .returning(MessagingLinkFlow.id)
        )
        return len(list(pruned))

    async def delete(self, session: AsyncSession, flow_id: str) -> None:
        await session.execute(
            delete(MessagingLinkFlow).where(
                MessagingLinkFlow.id == flow_id,
                MessagingLinkFlow.tenant_id == require_tenant_id(),
            )
        )

    async def expired_across_workspaces(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        platform: str,
    ) -> list[MessagingLinkFlow]:
        """Every flow of `platform`, in every workspace, past its expiry that
        never became a bridge: one still waiting, whose process is gone, and
        one that ended, with an account it linked or none. One whose bridge
        was made and since deleted is not among them.

        Reads each workspace by binding it in turn (`all_tenant_ids`), never
        through a session with none bound: under row-level security that
        reads nothing, and a sweep acting on "nothing is left" would act on
        everything. Each row comes back detached, its tenant on it.
        """
        found: list[MessagingLinkFlow] = []
        for tenant_id in sorted(await all_tenant_ids(session_factory)):
            async with tenant_session(session_factory, tenant_id) as session:
                found.extend(
                    await session.scalars(
                        select(MessagingLinkFlow)
                        .where(
                            MessagingLinkFlow.tenant_id == tenant_id,
                            MessagingLinkFlow.platform == platform,
                            MessagingLinkFlow.expires_at <= func.now(),
                            MessagingLinkFlow.bridge_id.is_(None),
                            MessagingLinkFlow.bridged_at.is_(None),
                        )
                        .order_by(MessagingLinkFlow.created_at)
                    )
                )
        return found

    async def with_accounts_across_workspaces(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        platform: str,
    ) -> list[MessagingLinkFlow]:
        """Every flow of `platform`, in every workspace, that linked an
        account: each account Switch made, and every flow touching it,
        whatever its state, so a sweep can tell one still in use from one
        long abandoned. Read as `expired_across_workspaces` is, each
        workspace bound in turn; each row comes back detached."""
        found: list[MessagingLinkFlow] = []
        for tenant_id in sorted(await all_tenant_ids(session_factory)):
            async with tenant_session(session_factory, tenant_id) as session:
                found.extend(
                    await session.scalars(
                        select(MessagingLinkFlow)
                        .where(
                            MessagingLinkFlow.tenant_id == tenant_id,
                            MessagingLinkFlow.platform == platform,
                            MessagingLinkFlow.account_aci.is_not(None),
                        )
                        .order_by(MessagingLinkFlow.created_at)
                    )
                )
        return found

    async def without_account_across_workspaces(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        platform: str,
        since: timedelta,
    ) -> list[MessagingLinkFlow]:
        """Every official flow of `platform`, in every workspace, started in
        the last `since`, that has recorded no account, still waiting or
        ended: the links a phone may have finished after Switch stopped
        waiting, and those it may yet. Read as `expired_across_workspaces`
        is, each workspace bound in turn; each row comes back detached."""
        found: list[MessagingLinkFlow] = []
        for tenant_id in sorted(await all_tenant_ids(session_factory)):
            async with tenant_session(session_factory, tenant_id) as session:
                found.extend(
                    await session.scalars(
                        select(MessagingLinkFlow)
                        .where(
                            MessagingLinkFlow.tenant_id == tenant_id,
                            MessagingLinkFlow.platform == platform,
                            MessagingLinkFlow.mode == "official",
                            MessagingLinkFlow.account_aci.is_(None),
                            MessagingLinkFlow.created_at > func.now() - since,
                        )
                        .order_by(MessagingLinkFlow.created_at)
                    )
                )
        return found


def _ending(status: str, *, error: str | None) -> Update:
    """The update that ends a flow still waiting: its status, why, its code's
    address cleared, since that links the account to whoever holds it, and an
    own daemon's address and secret, which nothing needs once it ends."""
    return (
        update(MessagingLinkFlow)
        .where(MessagingLinkFlow.status == LINK_WAITING)
        .values(
            status=status,
            error=error,
            encrypted_link_uri=None,
            encrypted_own_daemon=None,
            updated_at=func.now(),
        )
    )
