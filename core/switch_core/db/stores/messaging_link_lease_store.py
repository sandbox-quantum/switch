"""Which link holds a messaging daemon now: one link at a time per daemon.

signal-cli keeps the links it has started in a map that is not safe to use
from two requests at once, so a link takes its daemon's lease before asking
for a code, holds it until signal-cli stops waiting on that code, and lets it
go once `finishLink` returns. A lease past its expiry is free to take. The
server daemon's upkeep takes the same lease while it deletes accounts, so no
link starts beside it. Times are the database's, so every process agrees on
them.

The table is deployment-wide (`db/rls_ddl.py`, GLOBAL_TABLES): the session
needs no workspace bound. Each method leaves the commit to the caller.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import Interval, delete, func, select, text, type_coerce, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import MessagingLinkLease

#: The `daemon` of the server's own daemon. A workspace's own daemon is named
#: by its origin.
SERVER_DAEMON = "server"

#: The `holder` of the server daemon's lease while its upkeep deletes
#: accounts. A process holding it for a link names itself instead.
UPKEEP_HOLDER = "upkeep"


class MessagingLinkLeaseStore:
    async def try_acquire(
        self,
        session: AsyncSession,
        *,
        daemon: str,
        flow_id: str,
        holder: str,
        tenant_id: str | None,
        ttl: timedelta,
    ) -> bool:
        """Take `daemon`'s lease for `flow_id` of workspace `tenant_id` (none
        for the daemon's upkeep) until `ttl` from now, when it is free or its
        holder let it lapse; whether it was taken.

        Never waits on another link: a transaction taking the same daemon's
        lease right now, committed or not, makes this one answer False at
        once. The lease is held from the caller's commit, and until then the
        transaction keeps every other taker off it.
        """
        if not await session.scalar(
            select(
                func.pg_try_advisory_xact_lock(
                    func.hashtextextended(f"messaging_link_lease:{daemon}", 0)
                )
            )
        ):
            return False
        taken = await session.execute(
            insert(MessagingLinkLease)
            .values(
                daemon=daemon,
                flow_id=flow_id,
                holder=holder,
                flow_tenant_id=tenant_id,
                expires_at=func.now() + ttl,
            )
            .on_conflict_do_update(
                index_elements=["daemon"],
                set_={
                    "flow_id": flow_id,
                    "holder": holder,
                    "flow_tenant_id": tenant_id,
                    "expires_at": func.now() + ttl,
                },
                where=text("messaging_link_leases.expires_at <= now()"),
            )
            .returning(MessagingLinkLease.daemon)
        )
        return taken.scalar_one_or_none() is not None

    async def renew(
        self,
        session: AsyncSession,
        *,
        daemon: str,
        flow_id: str,
        holder: str,
        ttl: timedelta,
    ) -> bool:
        """Hold the lease until at least `ttl` from now, never shortening a
        longer hold; whether it is still this holder's for this flow. A lease
        that lapsed and was taken by another is not."""
        renewed = await session.execute(
            update(MessagingLinkLease)
            .where(
                MessagingLinkLease.daemon == daemon,
                MessagingLinkLease.flow_id == flow_id,
                MessagingLinkLease.holder == holder,
            )
            .values(
                expires_at=func.greatest(
                    MessagingLinkLease.expires_at, func.now() + ttl
                )
            )
            .returning(MessagingLinkLease.daemon)
        )
        return renewed.scalar_one_or_none() is not None

    async def release(
        self, session: AsyncSession, *, daemon: str, flow_id: str, holder: str
    ) -> bool:
        """Let the lease go; whether it was still this holder's to let go."""
        released = await session.execute(
            delete(MessagingLinkLease)
            .where(
                MessagingLinkLease.daemon == daemon,
                MessagingLinkLease.flow_id == flow_id,
                MessagingLinkLease.holder == holder,
            )
            .returning(MessagingLinkLease.daemon)
        )
        return released.scalar_one_or_none() is not None

    async def delete_lapsed(self, session: AsyncSession) -> list[str]:
        """Remove every lease past its expiry, whose holder stopped renewing
        it; the daemons they were for. A lapsed lease is free to take
        already, so this only tidies."""
        deleted = await session.scalars(
            delete(MessagingLinkLease)
            .where(MessagingLinkLease.expires_at <= func.now())
            .returning(MessagingLinkLease.daemon)
        )
        return list(deleted)

    async def get(
        self, session: AsyncSession, daemon: str
    ) -> MessagingLinkLease | None:
        """The daemon's lease row, lapsed or not: compare `expires_at` with
        the database's clock to tell (`held_for`)."""
        lease: MessagingLinkLease | None = await session.scalar(
            select(MessagingLinkLease)
            .where(MessagingLinkLease.daemon == daemon)
            .execution_options(populate_existing=True)
        )
        return lease

    async def held_for(self, session: AsyncSession, daemon: str) -> timedelta | None:
        """How much longer the daemon's lease is held, by the database's clock;
        None when it is free or lapsed. For telling a caller turned away when
        to try again."""
        remaining: timedelta | None = await session.scalar(
            select(
                type_coerce(MessagingLinkLease.expires_at - func.now(), Interval)
            ).where(
                MessagingLinkLease.daemon == daemon,
                MessagingLinkLease.expires_at > func.now(),
            )
        )
        return remaining
