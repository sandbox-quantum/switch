"""Messages waiting for the decision service (`pending_decisions`).

The router adds a row in the transaction that writes the message; the
decision worker (`MessageRouter.decide_pending`) claims, expires and finishes
them. Every query runs in the caller's tenant-bound session.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from switch_core.db.models import PendingDecision


@dataclass(frozen=True)
class Pending:
    """One claimed or expired row."""

    room_id: str
    room_seq: int
    message_key: str
    # For a post of several files: its group and the room row its files are
    # counted from; None for a message or a post of one file.
    group_id: str | None
    from_seq: int | None
    # How long the message had waited when the row was read, on the database's
    # clock, which stamped it; and when it was read, on this process's
    # monotonic clock. A settled message's wait (`switch.decision.wait`) adds
    # the two, so it never mixes the two clocks.
    age_seconds: float
    read_at: float

    def waited_seconds(self) -> float:
        """How long the message has waited, as of now."""
        return self.age_seconds + (time.monotonic() - self.read_at)


@dataclass(frozen=True)
class PendingSummary:
    """How many of a tenant's messages wait for a decision, and how long the
    oldest has waited, on the database's clock. `oldest_age_seconds` is None
    when none waits."""

    count: int
    oldest_age_seconds: float | None


class PendingDecisionStore:
    async def summary(self, session: AsyncSession, *, tenant_id: str) -> PendingSummary:
        """The tenant's waiting queue, claimed rows included: a message being
        decided right now is still one a person is waiting on."""
        row = (
            await session.execute(
                select(
                    func.count(),
                    func.extract(
                        "epoch", func.now() - func.min(PendingDecision.created_at)
                    ),
                ).where(PendingDecision.tenant_id == tenant_id)
            )
        ).one()
        count, age = row
        return PendingSummary(
            count=int(count), oldest_age_seconds=None if age is None else float(age)
        )

    async def add(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        room_id: str,
        room_seq: int,
        message_key: str,
        group_id: str | None,
        from_seq: int | None,
    ) -> None:
        session.add(
            PendingDecision(
                tenant_id=tenant_id,
                room_id=room_id,
                room_seq=room_seq,
                message_key=message_key,
                group_id=group_id,
                from_seq=from_seq,
            )
        )
        await session.flush()

    async def expire(
        self, session: AsyncSession, *, tenant_id: str, max_age_seconds: float
    ) -> list[Pending]:
        """Delete and return the rows older than `max_age_seconds`, on the
        database's clock, the one that stamped them."""
        rows = await session.execute(
            delete(PendingDecision)
            .where(
                PendingDecision.tenant_id == tenant_id,
                PendingDecision.created_at
                < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, max_age_seconds),
            )
            .returning(
                PendingDecision.room_id,
                PendingDecision.room_seq,
                PendingDecision.message_key,
                PendingDecision.group_id,
                PendingDecision.from_seq,
                func.extract("epoch", func.now() - PendingDecision.created_at),
            )
        )
        read_at = time.monotonic()
        return [
            Pending(
                room_id,
                room_seq,
                message_key,
                group_id,
                from_seq,
                max(0.0, float(age)),
                read_at,
            )
            for room_id, room_seq, message_key, group_id, from_seq, age in rows.all()
        ]

    async def claim(
        self, session: AsyncSession, *, tenant_id: str, lease_seconds: float, limit: int
    ) -> list[Pending]:
        """Lease the oldest row of up to `limit` rooms whose oldest row is
        not leased already, and return them.

        One row per room at a time keeps a room's decisions in the order of
        its messages. `SKIP LOCKED` lets every process claim at once without
        any two taking the same row; the lease outlives this transaction, so
        nothing is held open across the call to the service, and a row whose
        process stopped mid-decision is claimed again once it lapses.
        """
        earlier = aliased(PendingDecision)
        due = (
            select(PendingDecision.room_id, PendingDecision.room_seq)
            .where(
                PendingDecision.tenant_id == tenant_id,
                (PendingDecision.claimed_until.is_(None))
                | (PendingDecision.claimed_until < func.now()),
                ~exists().where(
                    earlier.tenant_id == PendingDecision.tenant_id,
                    earlier.room_id == PendingDecision.room_id,
                    earlier.room_seq < PendingDecision.room_seq,
                ),
            )
            .order_by(PendingDecision.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True, of=PendingDecision)
            .subquery()
        )
        rows = await session.execute(
            update(PendingDecision)
            .where(
                PendingDecision.tenant_id == tenant_id,
                PendingDecision.room_id == due.c.room_id,
                PendingDecision.room_seq == due.c.room_seq,
            )
            .values(
                claimed_until=func.now()
                + func.make_interval(0, 0, 0, 0, 0, 0, lease_seconds)
            )
            .returning(
                PendingDecision.room_id,
                PendingDecision.room_seq,
                PendingDecision.message_key,
                PendingDecision.group_id,
                PendingDecision.from_seq,
                func.extract("epoch", func.now() - PendingDecision.created_at),
            )
            .execution_options(synchronize_session=False)
        )
        read_at = time.monotonic()
        return [
            Pending(
                room_id,
                room_seq,
                message_key,
                group_id,
                from_seq,
                max(0.0, float(age)),
                read_at,
            )
            for room_id, room_seq, message_key, group_id, from_seq, age in rows.all()
        ]

    async def finish(
        self, session: AsyncSession, *, tenant_id: str, pending: Pending
    ) -> bool:
        """Delete the row, and say whether it was still there: False when
        another process finished it after this one's lease lapsed, so this
        one must not deliver it again."""
        deleted = await session.scalar(
            delete(PendingDecision)
            .where(
                PendingDecision.tenant_id == tenant_id,
                PendingDecision.room_id == pending.room_id,
                PendingDecision.room_seq == pending.room_seq,
            )
            .returning(PendingDecision.room_seq)
        )
        return deleted is not None
