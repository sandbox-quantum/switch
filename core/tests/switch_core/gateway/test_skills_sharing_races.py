"""An unshare of a skill at the same moment as an attach of it, or as a
transfer of an agent that uses it.

They take their locks in different orders: an attach or a transfer locks the
agent and then the skill, an unshare locks the skill and then moves other
people's attachments. Each test holds one of them part-way, with its locks
taken, lets the other run into it from a second database session, and then
lets go. Whichever lands first, neither may deadlock, and no agent may be left
using someone else's private skill.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.transfer import transfer_ownership
from switch_core.authz import Principal
from switch_core.db.models import (
    Agent,
    AuditEvent,
    Skill,
    User,
    agent_user_skills,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.stores.skill_store import (
    KeptCopies,
    KeptReason,
    Removed,
    SkillStore,
)
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillDetail,
    SkillSharingSetting,
    SkillSummary,
    attach_skill_to_agent,
    create_skill,
    delete_skill,
    put_skill_sharing_setting,
    remove_skill_from_workspace,
    share_skill,
    unshare_skill,
)
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from tests.conftest import TEST_KEYRING
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.test_skills_sharing_routes import _member

_STORE = SkillStore()
_AGENTS = AgentStore()


@pytest.fixture(autouse=True, params=["database", "s3"])
def _skill_storage_mode(request: pytest.FixtureRequest) -> object:
    if request.param == "s3":
        set_skill_blob_store(
            DefaultSkillBlobStore(
                write_mode="s3",
                object_client=InMemoryObjectClient(),
                key_prefix="test-races",
                cache_max_bytes=4 * 1024 * 1024,
            )
        )
    else:
        reset_skill_blob_store()
    try:
        yield request.param
    finally:
        reset_skill_blob_store()


class _HeldStore(SkillStore):
    """Stops just before one step, which each route reaches with its locks
    taken, until the test lets it go on."""

    def __init__(self, step: str) -> None:
        super().__init__()
        self._step = step
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def _hold(self, step: str) -> None:
        if step == self._step:
            self.reached.set()
            await self.go.wait()

    async def attach_to_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        await self._hold("attach")
        return await super().attach_to_agent(session, agent_id, skill_id)

    async def _leave_removal_notices(
        self, session: AsyncSession, skill_id: str, removed: Removed
    ) -> None:
        # A removal reaches this with the skill and its kept copies locked.
        await self._hold("remove")
        await super()._leave_removal_notices(session, skill_id, removed)

    async def lock_kept_copies(self, session: AsyncSession, agent_id: str) -> list[str]:
        # An attach reaches this with its agent and skill locked.
        await self._hold("lock copies")
        return await super().lock_kept_copies(session, agent_id)

    async def rejoin_kept_copies(
        self, session: AsyncSession, skill: Skill
    ) -> list[str]:
        moved = await super().rejoin_kept_copies(session, skill)
        await self._hold("rejoined")
        return moved

    async def keep_copies_for_others(
        self, session: AsyncSession, skill: Skill, reason: KeptReason
    ) -> KeptCopies:
        await self._hold("unshare")
        kept = await super().keep_copies_for_others(session, skill, reason)
        await self._hold("unshared")
        return kept


async def _waiting_for_a_lock(
    session_factory: async_sessionmaker[AsyncSession], sessions: int = 1
) -> None:
    """Return once that many database sessions are waiting for a row lock."""
    async with session_factory() as session:
        for _ in range(200):
            waiting = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock'"
                )
            )
            await session.rollback()
            if waiting == sessions:
                return
            await asyncio.sleep(0.05)
    raise AssertionError(f"{sessions} sessions never waited for a lock")


def _request[T](
    session_factory: async_sessionmaker[AsyncSession],
    route: Callable[[AsyncSession], Awaitable[T]],
) -> asyncio.Task[T]:
    """Run a route as a request does: in a database session of its own, which
    is closed, and its locks dropped, when the route returns or raises."""

    async def run() -> T:
        async with session_factory() as session:
            return await route(session)

    return asyncio.create_task(run())


def _attach(
    agent_id: str, skill_id: str, user: User, store: SkillStore = _STORE
) -> Callable[[AsyncSession], Awaitable[SkillSummary]]:
    return lambda session: attach_skill_to_agent(
        agent_id, skill_id, user, session, _AGENTS, store
    )


def _unshare(
    skill_id: str, user: User, store: SkillStore = _STORE
) -> Callable[[AsyncSession], Awaitable[SkillDetail]]:
    return lambda session: unshare_skill(skill_id, user, session, store)


async def _setup(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[User, User, Agent, str]:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()
        skill = await create_skill(
            SkillCreateRequest(slug="postmortem", content="# Steps\n"),
            ada,
            session,
            _STORE,
        )
        await share_skill(skill.id, ada, session, _STORE)
    return ada, grace, grace_bot, skill.id


async def _on_agent(
    session_factory: async_sessionmaker[AsyncSession], agent: Agent
) -> list[Skill]:
    async with session_factory() as session:
        # Nobody's agent uses a private skill of someone else's.
        strays = await session.scalar(
            select(func.count())
            .select_from(agent_user_skills)
            .join(Skill, Skill.id == agent_user_skills.c.skill_id)
            .join(Agent, Agent.id == agent_user_skills.c.agent_id)
            .where(
                Skill.read_visibility == "private",
                Skill.owner_id.is_distinct_from(Agent.owner_id),
            )
        )
        assert strays == 0
        return await _STORE.list_agent_skills(session, agent.id, sharing_on=True)


async def test_an_attach_that_lands_before_the_unshare_is_given_a_kept_copy(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    held = _HeldStore("attach")
    attach = _request(session_factory, _attach(grace_bot.id, skill_id, grace, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    unshare = _request(session_factory, _unshare(skill_id, ada))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    attached, unshared = await asyncio.wait_for(asyncio.gather(attach, unshare), 10)

    assert attached.id == skill_id
    assert unshared.read_visibility == "private"
    [kept] = await _on_agent(session_factory, grace_bot)
    assert (kept.kept_from_skill_id, kept.kept_reason) == (skill_id, "unshared")
    assert kept.owner_id == grace.id


async def test_an_attach_that_runs_into_an_unshare_finds_the_skill_gone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        other_bot = await add_agent(session, name="grace-other", owner_id=grace.id)
        await session.commit()
        await _attach(grace_bot.id, skill_id, grace)(session)
    held = _HeldStore("unshare")
    unshare = _request(session_factory, _unshare(skill_id, ada, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    # Each attach holds its agent's row and waits for the skill. The unshare
    # has to move the first agent's attachment without needing that row.
    attaches = [
        _request(session_factory, _attach(agent.id, skill_id, grace))
        for agent in (grace_bot, other_bot)
    ]
    await _waiting_for_a_lock(session_factory, sessions=2)
    held.go.set()
    unshared, *refused = await asyncio.wait_for(
        asyncio.gather(unshare, *attaches, return_exceptions=True), 10
    )

    assert not isinstance(unshared, BaseException), unshared
    for refusal in refused:
        assert isinstance(refusal, HTTPException), refusal
        assert (refusal.status_code, refusal.detail) == (404, "Skill not found")
    [kept] = await _on_agent(session_factory, grace_bot)
    assert kept.kept_from_skill_id == skill_id
    assert await _on_agent(session_factory, other_bot) == []


async def test_a_transfer_that_runs_into_an_unshare_takes_no_kept_copy_with_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The unshare cannot see the agent's new owner yet, so it leaves the
    previous one a kept copy on the agent. The transfer has to find it."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        bob = await _member(session, "bob")
        await session.commit()
        await _attach(grace_bot.id, skill_id, grace)(session)

    async def transfer(session: AsyncSession) -> None:
        await transfer_ownership(
            session,
            tenant_id=require_tenant_id(),
            kind="agent",
            resource_id=grace_bot.id,
            new_owner_id=bob.id,
            caller=Principal(grace.id, is_admin=False, is_operator=False),
            keyring=TEST_KEYRING,
        )
        await session.commit()

    held = _HeldStore("unshare")
    unshare = _request(session_factory, _unshare(skill_id, ada, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    moved = _request(session_factory, transfer)
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    await asyncio.wait_for(asyncio.gather(unshare, moved), 10)

    assert await _on_agent(session_factory, grace_bot) == []
    async with session_factory() as session:
        assert (await session.get_one(Agent, grace_bot.id)).owner_id == bob.id
        # The copy was kept for that one agent, so nothing is left of it.
        kept = await session.scalars(
            select(Skill).where(Skill.kept_from_skill_id == skill_id)
        )
        assert kept.all() == []


async def test_deleting_an_agent_during_an_unshare_leaves_no_kept_copy_behind(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The unshare has moved the agent's attachment onto a kept copy and not
    yet committed. Nobody could reach that copy once the agent is gone."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        await _attach(grace_bot.id, skill_id, grace)(session)

    async def delete_agent(session: AsyncSession) -> None:
        await _AGENTS.delete(session, grace_bot.id)
        await session.commit()

    held = _HeldStore("unshared")
    unshare = _request(session_factory, _unshare(skill_id, ada, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    deleted = _request(session_factory, delete_agent)
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    await asyncio.wait_for(asyncio.gather(unshare, deleted), 10)

    async with session_factory() as session:
        assert await session.get(Agent, grace_bot.id) is None
        owners = await session.scalars(select(Skill.owner_id))
        assert owners.all() == [ada.id]


async def test_switching_sharing_off_waits_for_an_attach_in_flight_and_resyncs_its_agent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The attach holds the workspace row (FOR SHARE) with its agent and skill
    locked. The switch has to wait for it, then count its agent among the ones
    to re-sync: otherwise the agent's device would keep Ada's skill."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    held = _HeldStore("attach")
    attach = _request(session_factory, _attach(grace_bot.id, skill_id, grace, held))
    await asyncio.wait_for(held.reached.wait(), 10)

    async def switch_off(session: AsyncSession) -> SkillSharingSetting:
        return await put_skill_sharing_setting(
            SkillSharingSetting(members_can_share_skills=False), ada, session, _STORE
        )

    switched = _request(session_factory, switch_off)
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    await asyncio.wait_for(asyncio.gather(attach, switched), 10)

    async with session_factory() as session:
        [details] = (
            await session.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.action == "skill_sharing.disabled"
                )
            )
        ).all()
    assert details == {"agents_resynced": 1}


def _remove(
    skill_id: str, admin: User, store: SkillStore = _STORE
) -> Callable[[AsyncSession], Awaitable[object]]:
    return lambda session: remove_skill_from_workspace(skill_id, admin, session, store)


async def test_a_removal_that_runs_into_an_unshare_takes_only_the_kept_copies(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The owner made it private a moment before: their skill stays theirs,
    and what other people's agents had of it still goes."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        admin = await _member(session, "admin")
        await session.commit()
        await _attach(grace_bot.id, skill_id, grace)(session)
    held = _HeldStore("unshared")
    unshare = _request(session_factory, _unshare(skill_id, ada, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    remove = _request(session_factory, _remove(skill_id, admin))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    _, removed = await asyncio.wait_for(asyncio.gather(unshare, remove), 10)

    # The answer says the owner still has it, and whose it is.
    assert removed.model_dump() == {  # type: ignore[attr-defined]
        "agents_count": 1,
        "people_count": 1,
        "source_deleted": False,
        "owner_kept": True,
        "owner_name": "ada",
    }
    assert await _on_agent(session_factory, grace_bot) == []
    async with session_factory() as session:
        source = await session.get_one(Skill, skill_id)
        assert (source.owner_id, source.read_visibility) == (ada.id, "private")
        kept = await session.scalars(
            select(Skill).where(Skill.kept_from_skill_id == skill_id)
        )
        assert kept.all() == []
        [details] = (
            await session.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.action == "skill.removed_by_admin"
                )
            )
        ).all()
    # The audit log records the same: Ada's skill stayed, Grace's copy went.
    assert {
        key: details[key]
        for key in (
            "owner_user_id",
            "source_deleted",
            "owner_kept",
            "kept_copies_deleted",
            "agents_detached",
            "people_affected",
        )
    } == {
        "owner_user_id": ada.id,
        "source_deleted": False,
        "owner_kept": True,
        "kept_copies_deleted": 1,
        "agents_detached": 1,
        "people_affected": 1,
    }


async def test_an_attach_that_runs_into_a_removal_finds_the_skill_gone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        admin = await _member(session, "admin")
        await session.commit()
    held = _HeldStore("remove")
    remove = _request(session_factory, _remove(skill_id, admin, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    attach = _request(session_factory, _attach(grace_bot.id, skill_id, grace))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    _, refused = await asyncio.wait_for(
        asyncio.gather(remove, attach, return_exceptions=True), 10
    )

    assert isinstance(refused, HTTPException), refused
    assert (refused.status_code, refused.detail) == (404, "Skill not found")
    assert await _on_agent(session_factory, grace_bot) == []


async def test_a_removal_that_runs_into_the_owners_delete_says_the_skill_is_gone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The owner deleted it a moment before (or an admin's list was stale):
    the copies other people kept still go, and nobody is told the owner
    still has it."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        admin = await _member(session, "admin")
        await session.commit()
        await _attach(grace_bot.id, skill_id, grace)(session)
    held = _HeldStore("unshared")
    deleted = _request(
        session_factory, lambda session: delete_skill(skill_id, ada, session, held)
    )
    await asyncio.wait_for(held.reached.wait(), 10)
    remove = _request(session_factory, _remove(skill_id, admin))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    _, removed = await asyncio.wait_for(asyncio.gather(deleted, remove), 10)

    assert removed.model_dump() == {  # type: ignore[attr-defined]
        "agents_count": 1,
        "people_count": 1,
        "source_deleted": False,
        "owner_kept": False,
        "owner_name": "ada",
    }
    assert await _on_agent(session_factory, grace_bot) == []
    async with session_factory() as session:
        assert await session.get(Skill, skill_id) is None
        kept = await session.scalars(
            select(Skill).where(Skill.kept_from_skill_id == skill_id)
        )
        assert kept.all() == []
        [details] = (
            await session.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.action == "skill.removed_by_admin"
                )
            )
        ).all()
    assert (details["source_deleted"], details["owner_kept"]) == (False, False)
    assert details["kept_copies_deleted"] == 1


def _share(
    skill_id: str, user: User, store: SkillStore = _STORE
) -> Callable[[AsyncSession], Awaitable[SkillDetail]]:
    return lambda session: share_skill(skill_id, user, session, store)


async def test_an_attach_and_a_share_again_never_leave_two_skills_of_one_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace keeps Ada's `postmortem` as `postmortem-2`, since she has a
    `postmortem` of her own. She attaches hers to the agent just as Ada shares
    hers again: the share must not move the agent onto Ada's `postmortem`
    beside Grace's."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        own = await create_skill(
            SkillCreateRequest(slug="postmortem", content="# Mine\n"),
            grace,
            session,
            _STORE,
        )
        await _attach(grace_bot.id, skill_id, grace)(session)
        await _unshare(skill_id, ada)(session)
    [kept] = await _on_agent(session_factory, grace_bot)
    assert kept.slug == "postmortem-2"

    held = _HeldStore("attach")
    attach = _request(session_factory, _attach(grace_bot.id, own.id, grace, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    shared = _request(session_factory, _share(skill_id, ada))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    await asyncio.wait_for(asyncio.gather(attach, shared), 10)

    on_agent = await _on_agent(session_factory, grace_bot)
    assert sorted((s.slug, s.id == own.id) for s in on_agent) == [
        ("postmortem", True),
        ("postmortem-2", False),
    ]


async def test_a_transfer_waiting_on_a_copy_a_share_again_deletes_still_finds_the_live_skill(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada shares again while Grace's agent, holding her kept copy, is being
    transferred to Bob. The transfer was waiting on the copy, which the share
    deletes; it has to find the live skill the agent is now on and lock it,
    or an unshare before the transfer commits leaves Bob's agent on a copy
    kept for Grace."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        bob = await _member(session, "bob")
        await session.commit()
        await _attach(grace_bot.id, skill_id, grace)(session)
        await _unshare(skill_id, ada)(session)

    # Hold the transfer once it has decided what to detach, before it commits.
    checked, finish = asyncio.Event(), asyncio.Event()
    detach = SkillStore.detach_unreadable_from_agent

    async def detach_then_wait(
        self: SkillStore, session: AsyncSession, agent_id: str, owner_id: str
    ) -> list[str]:
        dropped = await detach(self, session, agent_id, owner_id)
        checked.set()
        await finish.wait()
        return dropped

    monkeypatch.setattr(SkillStore, "detach_unreadable_from_agent", detach_then_wait)

    async def transfer(session: AsyncSession) -> None:
        await transfer_ownership(
            session,
            tenant_id=require_tenant_id(),
            kind="agent",
            resource_id=grace_bot.id,
            new_owner_id=bob.id,
            caller=Principal(grace.id, is_admin=False, is_operator=False),
            keyring=TEST_KEYRING,
        )
        await session.commit()

    held = _HeldStore("rejoined")
    shared = _request(session_factory, _share(skill_id, ada, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    moved = _request(session_factory, transfer)
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    await asyncio.wait_for(shared, 10)
    await asyncio.wait_for(checked.wait(), 10)
    # The transfer holds the live skill now, so the unshare waits for it.
    unshared = _request(session_factory, _unshare(skill_id, ada))
    await _waiting_for_a_lock(session_factory)
    finish.set()
    await asyncio.wait_for(asyncio.gather(moved, unshared), 10)

    # `_on_agent` also checks no agent holds someone else's private skill.
    on_agent = await _on_agent(session_factory, grace_bot)
    async with session_factory() as session:
        assert (await session.get_one(Agent, grace_bot.id)).owner_id == bob.id
    assert [s.owner_id for s in on_agent] == [bob.id]


async def test_a_transfer_and_an_attach_to_another_agent_of_the_owner_dont_deadlock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace's two agents share one kept copy. One is transferred to Bob while
    Grace attaches to the other a skill the first already has. The attach
    holds that skill and then wants the copy; the transfer must take the
    skill before the copy too, or each waits for the other. The skill's id
    sorts after the copy's, which is when the old order deadlocked."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    async with session_factory() as session:
        bob = await _member(session, "bob")
        other_bot = await add_agent(session, name="grace-other", owner_id=grace.id)
        own = await _STORE.create_with_files(
            session,
            Skill(
                id="zz-grace-own", owner_id=grace.id, slug="runbook", title="Runbook"
            ),
            content="# Mine\n",
        )
        await session.commit()
        for agent in (grace_bot, other_bot):
            await _attach(agent.id, skill_id, grace)(session)
        await _attach(grace_bot.id, own.skill.id, grace)(session)
        await _unshare(skill_id, ada)(session)
    [kept] = [s for s in await _on_agent(session_factory, other_bot)]
    assert kept.id < own.skill.id

    async def transfer(session: AsyncSession) -> None:
        await transfer_ownership(
            session,
            tenant_id=require_tenant_id(),
            kind="agent",
            resource_id=grace_bot.id,
            new_owner_id=bob.id,
            caller=Principal(grace.id, is_admin=False, is_operator=False),
            keyring=TEST_KEYRING,
        )
        await session.commit()

    held = _HeldStore("lock copies")
    attach = _request(session_factory, _attach(other_bot.id, own.skill.id, grace, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    moved = _request(session_factory, transfer)
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    attached, transferred = await asyncio.wait_for(
        asyncio.gather(attach, moved, return_exceptions=True), 15
    )

    assert not isinstance(attached, BaseException), attached
    assert not isinstance(transferred, BaseException), transferred
    assert {s.id for s in await _on_agent(session_factory, other_bot)} == {
        kept.id,
        own.skill.id,
    }


async def test_an_unshare_locks_the_kept_copies_it_may_reuse_in_id_order(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two holders each have an older kept copy of the skill, and the holder
    who sorts first owns the copy whose id sorts last. An unshare that locked
    holder by holder would take that copy first; every other path takes kept
    copies in id order, so the two could deadlock."""
    ada, grace, grace_bot, skill_id = await _setup(session_factory)
    lower_id, higher_id = sorted([str(uuid4()), str(uuid4())])
    async with session_factory() as session:
        heidi = await _member(session, "heidi")
        heidi_bot = await add_agent(session, name="heidi-bot", owner_id=heidi.id)
        await _STORE.attach_to_agent(session, grace_bot.id, skill_id)
        await _STORE.attach_to_agent(session, heidi_bot.id, skill_id)
        first_holder, second_holder = sorted([grace.id, heidi.id])
        for copy_id, holder_id in (
            (higher_id, first_holder),
            (lower_id, second_holder),
        ):
            session.add(
                Skill(
                    id=copy_id,
                    tenant_id=require_tenant_id(),
                    owner_id=holder_id,
                    slug=f"older-{copy_id[:8]}",
                    title="Older",
                    read_visibility="private",
                    kept_from_skill_id=skill_id,
                    kept_from_owner_id=ada.id,
                    kept_at=datetime.now(UTC),
                    kept_reason="unshared",
                )
            )
        await session.commit()

    async with session_factory() as blocker:
        await blocker.execute(
            select(Skill.id).where(Skill.id == lower_id).with_for_update()
        )
        unshare = _request(session_factory, _unshare(skill_id, ada))
        await _waiting_for_a_lock(session_factory)
        # The unshare is now waiting for the lower copy. It must not already
        # hold the higher one.
        async with session_factory() as probe:
            try:
                await probe.execute(
                    select(Skill.id)
                    .where(Skill.id == higher_id)
                    .with_for_update(nowait=True)
                )
                holds_higher = False
            except DBAPIError:
                holds_higher = True
            await probe.rollback()
        await blocker.rollback()
    await asyncio.wait_for(unshare, 10)

    assert not holds_higher
