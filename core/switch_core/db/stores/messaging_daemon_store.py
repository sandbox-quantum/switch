"""What Switch keeps about a shared messaging daemon apart from any workspace:
the accounts on it, and its upkeep's state between passes.

The server's Signal daemon holds every workspace's account. Its upkeep runs
on one process at a time, and the process can change, so what one pass
needs from the last is here rather than in memory: when the daemon was last
listed, when each account on it first showed up, and which a link of
Switch's made. That last is also what lets the sweep delete an account a
link left behind after the link's flow, or its whole workspace, is gone.
Each outlives a listing or two that leave the account out, so an account
the daemon failed to load as it started is neither new nor forgotten when
it is back. One Switch ended while the daemon could not load it to delete
it is kept however long it is left out, until the sweep has deleted it: on
sight, or by asking the daemon again now and then while it is left out.

Both tables are deployment-wide (`db/rls_ddl.py`, GLOBAL_TABLES): the session
needs no workspace bound. Times are the database's, so every process agrees
on them. Each method leaves the commit to the caller.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import Interval, delete, func, select, type_coerce, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import MessagingDaemonAccount, MessagingDaemonUpkeep


class MessagingDaemonStore:
    async def now(self, session: AsyncSession) -> datetime:
        """The database's clock, which the times here are read against."""
        moment: datetime = (await session.execute(select(func.now()))).scalar_one()
        return moment

    async def note_listing(
        self,
        session: AsyncSession,
        *,
        daemon: str,
        accounts: frozenset[str],
        listed_at: datetime,
        traceable_within: timedelta,
        forget_missing_after: timedelta,
    ) -> frozenset[str]:
        """Note the daemon listing `accounts`, asked for at `listed_at` by the
        database's clock (`now`, read before asking); the accounts this is
        the first listing to leave out.

        An account not seen before showed up since the last listing: noted
        as appearing after it, unless there was none or it is further back
        than `traceable_within`, when nothing can be said of when it came.
        An account no longer listed is only noted as missing, and forgotten,
        with what was known of it, once no listing has named it for
        `forget_missing_after`: a daemon leaves out an account that failed
        its check as it started, whose files are still on its volume, and
        lists it again once restarted. Never one marked to delete on sight
        (`mark_delete_on_sight`). Named by a listing asked for after it
        went missing, it is no longer missing, and keeps when it first
        showed up. One a link recorded after `listed_at` the listing was too
        early to see, and is neither.

        Takes the daemon's row for update first, so two processes noting at
        once take turns.
        """
        await session.execute(
            insert(MessagingDaemonUpkeep)
            .values(daemon=daemon)
            .on_conflict_do_nothing(index_elements=["daemon"])
        )
        previous = await session.scalar(
            select(MessagingDaemonUpkeep.listed_at)
            .where(MessagingDaemonUpkeep.daemon == daemon)
            .with_for_update()
        )
        appeared_after = (
            previous
            if previous is not None and listed_at - previous <= traceable_within
            else None
        )
        if accounts:
            listed = insert(MessagingDaemonAccount).values(
                [
                    {
                        "daemon": daemon,
                        "aci": aci,
                        "listed_since": listed_at,
                        "appeared_after": appeared_after,
                    }
                    for aci in sorted(accounts)
                ]
            )
            await session.execute(
                listed.on_conflict_do_update(
                    index_elements=["daemon", "aci"],
                    set_={
                        "listed_since": listed.excluded.listed_since,
                        "appeared_after": listed.excluded.appeared_after,
                    },
                    where=MessagingDaemonAccount.listed_since.is_(None),
                )
            )
        await session.execute(
            update(MessagingDaemonAccount)
            .where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci.in_(sorted(accounts)),
                MessagingDaemonAccount.missing_since < listed_at,
            )
            .values(missing_since=None)
        )
        missed = await session.execute(
            update(MessagingDaemonAccount)
            .where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci.not_in(sorted(accounts)),
                MessagingDaemonAccount.linked_at.is_(None)
                | (MessagingDaemonAccount.linked_at < listed_at),
                MessagingDaemonAccount.missing_since.is_(None),
            )
            .values(missing_since=listed_at)
            .returning(MessagingDaemonAccount.aci)
        )
        left_out = frozenset(missed.scalars())
        await session.execute(
            delete(MessagingDaemonAccount).where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci.not_in(sorted(accounts)),
                MessagingDaemonAccount.missing_since
                <= listed_at - forget_missing_after,
                MessagingDaemonAccount.delete_on_sight_since.is_(None),
            )
        )
        await session.execute(
            update(MessagingDaemonUpkeep)
            .where(MessagingDaemonUpkeep.daemon == daemon)
            .values(listed_at=listed_at)
        )
        return left_out

    async def appeared(
        self, session: AsyncSession, *, daemon: str, within: timedelta
    ) -> list[MessagingDaemonAccount]:
        """The accounts that showed up on the daemon in the last `within`,
        that no link recorded and that are not traced yet: each with the two
        listings it showed up between."""
        return list(
            await session.scalars(
                select(MessagingDaemonAccount)
                .where(
                    MessagingDaemonAccount.daemon == daemon,
                    MessagingDaemonAccount.appeared_after.is_not(None),
                    MessagingDaemonAccount.linked_at.is_(None),
                    MessagingDaemonAccount.listed_since > func.now() - within,
                )
                .order_by(MessagingDaemonAccount.listed_since)
            )
        )

    async def give_up_tracing(
        self, session: AsyncSession, *, daemon: str, aci: str
    ) -> None:
        """Stop trying to trace the account to the link that made it."""
        await session.execute(
            update(MessagingDaemonAccount)
            .where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci == aci,
            )
            .values(appeared_after=None)
        )

    async def record_linked(
        self, session: AsyncSession, *, daemon: str, aci: str
    ) -> None:
        """Record that a link of Switch's made the account on the daemon,
        now: whether or not the daemon was listed since."""
        recorded = insert(MessagingDaemonAccount).values(
            daemon=daemon, aci=aci, linked_at=func.now()
        )
        await session.execute(
            recorded.on_conflict_do_update(
                index_elements=["daemon", "aci"],
                set_={
                    "linked_at": func.now(),
                    "appeared_after": None,
                    "missing_since": None,
                    "delete_on_sight_since": None,
                },
            )
        )

    async def note_deleted(
        self, session: AsyncSession, *, daemon: str, aci: str
    ) -> None:
        """Note that the daemon deleted the account as Switch asked, now: no
        listing that leaves it out is news from here on, and it is forgotten
        as one missing since now, however long a listing has left it out
        already. Any mark to delete it on sight goes."""
        await session.execute(
            update(MessagingDaemonAccount)
            .where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci == aci,
            )
            .values(missing_since=func.now(), delete_on_sight_since=None)
        )

    async def mark_delete_on_sight(
        self, session: AsyncSession, *, daemon: str, aci: str
    ) -> None:
        """Note that Switch ended the account, now, and the daemon deleted
        nothing: it could not load the account, and does not hold it loaded,
        so its files may still be on its volume. The account is recorded as
        one a link of Switch's made, which it is, and kept however long no
        listing names it, so the sweep deletes it once one does, or once
        asking again deletes it (`marked_to_delete`). No listing that leaves
        it out is news from here on. Marked again as Switch asks again, the
        mark is from then."""
        marked = insert(MessagingDaemonAccount).values(
            daemon=daemon,
            aci=aci,
            linked_at=func.now(),
            missing_since=func.now(),
            delete_on_sight_since=func.now(),
        )
        await session.execute(
            marked.on_conflict_do_update(
                index_elements=["daemon", "aci"],
                set_={
                    "linked_at": func.coalesce(
                        MessagingDaemonAccount.linked_at, func.now()
                    ),
                    "appeared_after": None,
                    "missing_since": func.now(),
                    "delete_on_sight_since": func.now(),
                },
            )
        )

    async def awaiting_deletion(
        self, session: AsyncSession, *, daemon: str, aci: str
    ) -> bool:
        """Whether Switch ended the account and the daemon has not deleted
        it yet (`mark_delete_on_sight`): its files may still be on the
        daemon's volume."""
        marked = await session.scalar(
            select(MessagingDaemonAccount.delete_on_sight_since).where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.aci == aci,
            )
        )
        return marked is not None

    async def marked_to_delete(
        self, session: AsyncSession, *, daemon: str, unasked_for: timedelta
    ) -> list[str]:
        """The accounts marked to delete on sight (`mark_delete_on_sight`)
        whose mark is older than `unasked_for` by the database's clock: the
        ones Switch has not asked the daemon to delete for that long. The
        longest unasked first."""
        return list(
            await session.scalars(
                select(MessagingDaemonAccount.aci)
                .where(
                    MessagingDaemonAccount.daemon == daemon,
                    MessagingDaemonAccount.delete_on_sight_since
                    <= func.now() - unasked_for,
                )
                .order_by(
                    MessagingDaemonAccount.delete_on_sight_since,
                    MessagingDaemonAccount.aci,
                )
            )
        )

    async def linked(
        self, session: AsyncSession, *, daemon: str
    ) -> dict[str, datetime]:
        """Every account on the daemon a link of Switch's made, by ACI, with
        when it was last recorded: missing from its listings lately or not."""
        rows = await session.execute(
            select(MessagingDaemonAccount.aci, MessagingDaemonAccount.linked_at).where(
                MessagingDaemonAccount.daemon == daemon,
                MessagingDaemonAccount.linked_at.is_not(None),
            )
        )
        return {
            aci: linked_at for aci, linked_at in rows.tuples() if linked_at is not None
        }

    async def want_sweep(
        self, session: AsyncSession, *, daemon: str, wait: timedelta
    ) -> None:
        """Hold new links off the daemon for up to `wait` from now, while a
        sweep waits for the link it is busy with to let go."""
        wanted = insert(MessagingDaemonUpkeep).values(
            daemon=daemon, sweep_wanted_until=func.now() + wait
        )
        await session.execute(
            wanted.on_conflict_do_update(
                index_elements=["daemon"],
                set_={"sweep_wanted_until": wanted.excluded.sweep_wanted_until},
            )
        )

    async def sweep_started(self, session: AsyncSession, *, daemon: str) -> None:
        """Let links start again: the sweep holds the daemon, or gave up."""
        await session.execute(
            update(MessagingDaemonUpkeep)
            .where(MessagingDaemonUpkeep.daemon == daemon)
            .values(sweep_wanted_until=None)
        )

    async def sweep_wanted_for(
        self, session: AsyncSession, daemon: str
    ) -> timedelta | None:
        """How much longer a sweep waiting for the daemon holds new links
        off it, by the database's clock; None when none waits."""
        remaining: timedelta | None = await session.scalar(
            select(
                type_coerce(
                    MessagingDaemonUpkeep.sweep_wanted_until - func.now(), Interval
                )
            ).where(
                MessagingDaemonUpkeep.daemon == daemon,
                MessagingDaemonUpkeep.sweep_wanted_until > func.now(),
            )
        )
        return remaining
