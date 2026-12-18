"""What Switch keeps about a shared daemon apart from any workspace: when
each account on it showed up and which a link of Switch's made, kept through
listings that leave the account out for a while, and a sweep waiting for it.
Read and written on the restricted role with no workspace bound, as the
deployment-wide tables they are."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

from switch_core.db.models import MessagingDaemonAccount
from switch_core.db.stores.messaging_daemon_store import MessagingDaemonStore
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant

_GAP = timedelta(minutes=15)
_FORGET = timedelta(days=3)


def _daemon() -> str:
    return f"https://daemon-{uuid.uuid4().hex[:8]}.example.test"


async def _now(harness: RLSHarness) -> datetime:
    async with harness.restricted() as session:
        return await MessagingDaemonStore().now(session)


async def _note(
    harness: RLSHarness, daemon: str, accounts: set[str], listed_at: datetime
) -> frozenset[str]:
    """Note the listing; the accounts it is the first to leave out."""
    async with harness.restricted() as session:
        left_out = await MessagingDaemonStore().note_listing(
            session,
            daemon=daemon,
            accounts=frozenset(accounts),
            listed_at=listed_at,
            traceable_within=_GAP,
            forget_missing_after=_FORGET,
        )
        await session.commit()
    return left_out


async def _rows(harness: RLSHarness, daemon: str) -> dict[str, MessagingDaemonAccount]:
    async with harness.restricted() as session:
        rows = await session.scalars(
            select(MessagingDaemonAccount).where(
                MessagingDaemonAccount.daemon == daemon
            )
        )
        return {row.aci: row for row in rows}


async def test_an_account_shows_up_between_two_listings(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    first = await _now(rls_harness)
    await _note(rls_harness, daemon, {"aci-old"}, first)
    second = await _now(rls_harness)
    await _note(rls_harness, daemon, {"aci-old", "aci-new"}, second)

    rows = await _rows(rls_harness, daemon)
    assert rows["aci-old"].appeared_after is None, "there at the first listing"
    assert rows["aci-old"].listed_since == first
    assert (rows["aci-new"].appeared_after, rows["aci-new"].listed_since) == (
        first,
        second,
    )
    async with rls_harness.restricted() as session:
        appeared = await MessagingDaemonStore().appeared(
            session, daemon=daemon, within=timedelta(minutes=5)
        )
    assert [row.aci for row in appeared] == ["aci-new"]


async def test_listings_too_far_apart_trace_nothing(rls_harness: RLSHarness) -> None:
    daemon = _daemon()
    now = await _now(rls_harness)
    await _note(rls_harness, daemon, set(), now - _GAP - timedelta(minutes=1))
    await _note(rls_harness, daemon, {"aci-new"}, now)
    assert (await _rows(rls_harness, daemon))["aci-new"].appeared_after is None


async def test_an_account_gone_from_the_daemon_is_forgotten_after_a_while(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    await _note(rls_harness, daemon, {"aci-1"}, await _now(rls_harness))

    missed = await _now(rls_harness)
    assert await _note(rls_harness, daemon, set(), missed) == {"aci-1"}
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since == missed
    assert (
        await _note(rls_harness, daemon, set(), missed + _FORGET - timedelta(minutes=1))
        == frozenset()
    ), "only the first listing to leave it out says so"

    await _note(rls_harness, daemon, set(), missed + _FORGET)
    assert await _rows(rls_harness, daemon) == {}


async def test_back_from_a_miss_an_account_keeps_when_it_showed_up(
    rls_harness: RLSHarness,
) -> None:
    """A daemon that failed to load an account as it started lists it again
    once restarted: it did not just show up, so it is not traced to a link
    again, whether it was there from the start, given up on, or still being
    traced."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    first = await _now(rls_harness)
    await _note(rls_harness, daemon, {"aci-old"}, first)
    second = await _now(rls_harness)
    await _note(rls_harness, daemon, {"aci-old", "aci-given-up", "aci-new"}, second)
    async with rls_harness.restricted() as session:
        await store.give_up_tracing(session, daemon=daemon, aci="aci-given-up")
        await session.commit()
    before = {
        aci: (row.listed_since, row.appeared_after)
        for aci, row in (await _rows(rls_harness, daemon)).items()
    }

    await _note(rls_harness, daemon, set(), await _now(rls_harness))
    await _note(
        rls_harness,
        daemon,
        {"aci-old", "aci-given-up", "aci-new"},
        await _now(rls_harness),
    )

    rows = await _rows(rls_harness, daemon)
    assert {
        aci: (row.listed_since, row.appeared_after) for aci, row in rows.items()
    } == before
    assert {row.missing_since for row in rows.values()} == {None}
    async with rls_harness.restricted() as session:
        appeared = await store.appeared(
            session, daemon=daemon, within=timedelta(minutes=5)
        )
    assert [row.aci for row in appeared] == ["aci-new"]


async def test_one_a_link_made_outlives_listings_that_leave_it_out_for_a_while(
    rls_harness: RLSHarness,
) -> None:
    """A daemon leaves out an account that failed its check as it started,
    whose files are still on its volume: the record that Switch made it is
    what lets the sweep delete it once it is listed again."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    await _note(rls_harness, daemon, {"aci-1"}, await _now(rls_harness))
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await session.commit()

    missed = await _now(rls_harness)
    assert await _note(rls_harness, daemon, set(), missed) == {"aci-1"}
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since == missed
    await _note(rls_harness, daemon, set(), missed + _FORGET - timedelta(minutes=1))
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since == missed
    async with rls_harness.restricted() as session:
        assert set(await store.linked(session, daemon=daemon)) == {"aci-1"}

    await _note(rls_harness, daemon, set(), missed + _FORGET)
    assert await _rows(rls_harness, daemon) == {}


async def test_listed_or_linked_again_it_is_no_longer_missing(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    store = MessagingDaemonStore()
    await _note(rls_harness, daemon, {"aci-1", "aci-2"}, await _now(rls_harness))
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await store.record_linked(session, daemon=daemon, aci="aci-2")
        await session.commit()
    missed = await _now(rls_harness)
    await _note(rls_harness, daemon, set(), missed)

    await _note(rls_harness, daemon, {"aci-1"}, await _now(rls_harness))
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-2")
        await session.commit()

    rows = await _rows(rls_harness, daemon)
    assert (rows["aci-1"].missing_since, rows["aci-2"].missing_since) == (None, None)
    await _note(rls_harness, daemon, {"aci-1"}, missed + _FORGET)
    assert set(await _rows(rls_harness, daemon)) == {"aci-1", "aci-2"}, (
        "linked again, aci-2 counts as missing only from this listing on"
    )


async def test_one_switch_deleted_is_missing_from_then_on(
    rls_harness: RLSHarness,
) -> None:
    """No listing leaving it out is news, and one asked for before the
    deletion, which still named it, does not bring it back. One asked for
    after that names it does: the daemon held it unloaded, so the deletion
    found nothing."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    before = await _now(rls_harness)
    await _note(rls_harness, daemon, {"aci-1"}, before)
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await store.note_deleted(session, daemon=daemon, aci="aci-1")
        await session.commit()
    deleted_at = (await _rows(rls_harness, daemon))["aci-1"].missing_since
    assert deleted_at is not None

    await _note(rls_harness, daemon, {"aci-1"}, before)
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since == deleted_at
    assert await _note(rls_harness, daemon, set(), await _now(rls_harness)) == (
        frozenset()
    )
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since == deleted_at

    await _note(rls_harness, daemon, {"aci-1"}, await _now(rls_harness))
    assert (await _rows(rls_harness, daemon))["aci-1"].missing_since is None


async def test_deleted_after_a_listing_left_it_out_it_is_missing_from_the_deletion(
    rls_harness: RLSHarness,
) -> None:
    """The daemon had left it out before Switch deleted it: it is forgotten
    `forget_missing_after` from the deletion, not from that first miss."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await session.commit()
    missed = await _now(rls_harness)
    assert await _note(rls_harness, daemon, set(), missed) == {"aci-1"}

    async with rls_harness.restricted() as session:
        await store.note_deleted(session, daemon=daemon, aci="aci-1")
        await session.commit()
    deleted_at = (await _rows(rls_harness, daemon))["aci-1"].missing_since
    assert deleted_at is not None and deleted_at > missed

    await _note(rls_harness, daemon, set(), missed + _FORGET)
    assert set(await _rows(rls_harness, daemon)) == {"aci-1"}
    await _note(rls_harness, daemon, set(), deleted_at + _FORGET)
    assert await _rows(rls_harness, daemon) == {}


async def test_one_switch_ended_and_the_daemon_could_not_delete_is_kept_until_it_is(
    rls_harness: RLSHarness,
) -> None:
    """The daemon could not load it to delete it, so its files may still be
    on the volume: kept however long listings leave it out, as one a link
    of Switch's made, for the sweep to delete once a listing names it.
    Deleted then, it is forgotten as any other."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await session.commit()
    missed = await _now(rls_harness)
    assert await _note(rls_harness, daemon, set(), missed) == {"aci-1"}
    async with rls_harness.restricted() as session:
        await store.mark_delete_on_sight(session, daemon=daemon, aci="aci-1")
        await session.commit()

    assert await _note(rls_harness, daemon, set(), missed + 10 * _FORGET) == (
        frozenset()
    )
    async with rls_harness.restricted() as session:
        assert set(await store.linked(session, daemon=daemon)) == {"aci-1"}

    await _note(rls_harness, daemon, {"aci-1"}, missed + 11 * _FORGET)
    async with rls_harness.restricted() as session:
        await store.note_deleted(session, daemon=daemon, aci="aci-1")
        await session.commit()
    row = (await _rows(rls_harness, daemon))["aci-1"]
    assert row.delete_on_sight_since is None
    assert row.missing_since is not None
    await _note(rls_harness, daemon, set(), row.missing_since + _FORGET)
    assert await _rows(rls_harness, daemon) == {}


async def test_a_marked_one_is_asked_again_once_unasked_for_long_enough(
    rls_harness: RLSHarness,
) -> None:
    """The longest unasked first. Marked again as Switch asks again, it waits
    its turn anew; deleted, or linked again, it is not asked again."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    wait = timedelta(hours=1)
    for aci in ("aci-1", "aci-2", "aci-3"):
        async with rls_harness.restricted() as session:
            await store.mark_delete_on_sight(session, daemon=daemon, aci=aci)
            await session.commit()

    async def marked() -> list[str]:
        async with rls_harness.restricted() as session:
            return await store.marked_to_delete(
                session, daemon=daemon, unasked_for=wait
            )

    async def date(aci: str, ago: timedelta) -> None:
        async with rls_harness.owner() as session:
            await session.execute(
                update(MessagingDaemonAccount)
                .where(
                    MessagingDaemonAccount.daemon == daemon,
                    MessagingDaemonAccount.aci == aci,
                )
                .values(
                    delete_on_sight_since=MessagingDaemonAccount.delete_on_sight_since
                    - ago
                )
            )
            await session.commit()

    assert await marked() == []
    await date("aci-1", wait)
    await date("aci-2", 2 * wait)
    await date("aci-3", wait - timedelta(minutes=1))
    assert await marked() == ["aci-2", "aci-1"]

    async with rls_harness.restricted() as session:
        await store.mark_delete_on_sight(session, daemon=daemon, aci="aci-2")
        await store.note_deleted(session, daemon=daemon, aci="aci-1")
        await session.commit()
    await date("aci-3", timedelta(minutes=1))
    assert await marked() == ["aci-3"]
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-3")
        await session.commit()
    assert await marked() == []
    await date("aci-2", wait)
    assert await marked() == ["aci-2"]


async def test_one_marked_with_nothing_known_of_it_is_recorded_as_switchs(
    rls_harness: RLSHarness,
) -> None:
    """Listings had left it out long enough that it was forgotten before
    Switch ended it. Linked again, the files are the new link's, and the
    mark goes."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    async with rls_harness.restricted() as session:
        await store.mark_delete_on_sight(session, daemon=daemon, aci="aci-1")
        await session.commit()
        assert set(await store.linked(session, daemon=daemon)) == {"aci-1"}
    later = await _now(rls_harness) + 10 * _FORGET
    assert await _note(rls_harness, daemon, set(), later) == frozenset()
    assert set(await _rows(rls_harness, daemon)) == {"aci-1"}

    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await session.commit()
    assert (await _rows(rls_harness, daemon))["aci-1"].delete_on_sight_since is None


async def test_one_a_link_recorded_after_the_listing_was_asked_for_is_kept(
    rls_harness: RLSHarness,
) -> None:
    """The listing was asked for before the link made its account, so it
    could not name it: noting it must not forget that Switch made it."""
    daemon = _daemon()
    store = MessagingDaemonStore()
    listed_at = await _now(rls_harness)
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-new")
        await session.commit()

    assert await _note(rls_harness, daemon, set(), listed_at) == frozenset()

    async with rls_harness.restricted() as session:
        assert set(await store.linked(session, daemon=daemon)) == {"aci-new"}


async def test_a_recorded_or_given_up_account_is_not_traced(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    store = MessagingDaemonStore()
    await _note(rls_harness, daemon, set(), await _now(rls_harness))
    await _note(
        rls_harness, daemon, {"aci-1", "aci-2", "aci-3"}, await _now(rls_harness)
    )
    async with rls_harness.restricted() as session:
        await store.record_linked(session, daemon=daemon, aci="aci-1")
        await store.give_up_tracing(session, daemon=daemon, aci="aci-2")
        await session.commit()
        appeared = await store.appeared(
            session, daemon=daemon, within=timedelta(minutes=5)
        )
    assert [row.aci for row in appeared] == ["aci-3"]


async def test_a_waiting_sweep_holds_links_off_until_it_starts(
    rls_harness: RLSHarness,
) -> None:
    daemon = _daemon()
    store = MessagingDaemonStore()
    async with rls_harness.restricted() as session:
        assert await store.sweep_wanted_for(session, daemon) is None
        await store.want_sweep(session, daemon=daemon, wait=timedelta(minutes=2))
        await session.commit()
        waits = await store.sweep_wanted_for(session, daemon)
        assert waits is not None and timedelta(0) < waits <= timedelta(minutes=2)
        await store.sweep_started(session, daemon=daemon)
        await session.commit()
        assert await store.sweep_wanted_for(session, daemon) is None
        await store.want_sweep(session, daemon=daemon, wait=timedelta(seconds=-1))
        await session.commit()
        assert await store.sweep_wanted_for(session, daemon) is None, "lapsed"
