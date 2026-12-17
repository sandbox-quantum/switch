"""Shared skills and the copies other people keep, against real Postgres.

A person's agent uses someone else's shared skill by reference. When the owner
stops sharing or deletes it, that person keeps a copy whose files name the same
stored content, so their agent goes on running exactly what it ran before.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Agent,
    AgentDefinition,
    Skill,
    SkillBlob,
    User,
    require_tenant_id,
)
from switch_core.db.stores import skill_store as skill_store_module
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    SkillBundle,
    SkillStore,
)
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_sharing_races import _waiting_for_a_lock

_STORE = SkillStore()


@pytest.fixture(autouse=True, params=["database", "s3"])
def _skill_storage_mode(request: pytest.FixtureRequest) -> object:
    if request.param == "s3":
        set_skill_blob_store(
            DefaultSkillBlobStore(
                write_mode="s3",
                object_client=InMemoryObjectClient(),
                key_prefix="test-sharing",
                cache_max_bytes=4 * 1024 * 1024,
            )
        )
    else:
        reset_skill_blob_store()
    try:
        yield request.param
    finally:
        reset_skill_blob_store()


_TEXT_V1 = "# Postmortem\n\nWrite down what happened.\n"
_SCRIPT_V1 = "#!/bin/sh\necho v1\n"
_TEXT_V2 = "# Postmortem\n\nBlame nobody.\n"
_SCRIPT_V2 = "#!/bin/sh\necho v2\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _people(session: AsyncSession) -> tuple[User, User, Agent, Agent]:
    ada = await add_user(session, name="ada")
    grace = await add_user(session, name="grace")
    ada_bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
    grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
    return ada, grace, ada_bot, grace_bot


async def _shared_skill(
    session: AsyncSession, owner: User, *agents: Agent, slug: str = "postmortem"
) -> Skill:
    bundle = await _STORE.create_with_files(
        session,
        Skill(owner_id=owner.id, slug=slug, title="Postmortem"),
        content=_TEXT_V1,
        files={"scripts/collect.sh": _SCRIPT_V1},
    )
    await _STORE.set_read_visibility(session, bundle.skill, "public")
    for agent in agents:
        await _STORE.attach_to_agent(session, agent.id, bundle.skill.id)
    return bundle.skill


async def _unshare(session: AsyncSession, skill_id: str) -> list[str]:
    skill = await _STORE.get(session, skill_id, for_update=True)
    assert skill is not None
    kept = await _STORE.keep_copies_for_others(session, skill, "unshared")
    await _STORE.set_read_visibility(session, skill, "private")
    return kept.restart_agent_ids


async def _delivered(session: AsyncSession, agent: Agent) -> list[SkillBundle]:
    """What the agent is sent, with the header delivery writes for a skill
    someone else wrote (`frontmatter_for_others`) taken off: these compare
    the pinned text itself."""
    return [
        dataclasses.replace(bundle, content=_body(bundle.content))
        for bundle in (
            await _STORE.list_bundles_for_agents(session, [agent.id], sharing_on=True)
        ).get(agent.id, [])
    ]


def _body(content: str) -> str:
    if not content.startswith("---\n"):
        return content
    return content.split("\n---\n", 1)[1].lstrip("\n")


async def _stored_blobs(session: AsyncSession) -> set[str]:
    return set((await session.execute(select(SkillBlob.content_sha256))).scalars())


async def test_unsharing_pins_the_version_other_people_use(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, ada_bot, grace_bot = await _people(session)
        created = await _STORE.create_with_files(
            session,
            Skill(owner_id=ada.id, slug="postmortem", title="Postmortem"),
            content=_TEXT_V1,
            files={"scripts/collect.sh": _SCRIPT_V1},
        )
        skill = created.skill
        await session.commit()
        written_at = skill.updated_at

        # Sharing is not an edit: "updated" keeps meaning the content changed.
        await _STORE.set_read_visibility(session, skill, "public")
        await session.commit()
        assert skill.read_visibility == "public"
        assert skill.updated_at == written_at

        await _STORE.attach_to_agent(session, ada_bot.id, skill.id)
        await _STORE.attach_to_agent(session, grace_bot.id, skill.id)
        assert [s.id for s in await _STORE.list_readable(session, grace.id)] == [
            skill.id
        ]

        # The owner is told how widely it is used, never by whom.
        usage = (await _STORE.usage_counts(session, [skill.id], ada.id))[skill.id]
        assert (usage.own_agents, usage.others_agents, usage.others_people) == (1, 1, 1)
        own = await _STORE.list_skill_agents_of_owner(session, skill.id, ada.id)
        assert [a.id for a in own] == [ada_bot.id]

        # Nothing Grace's agent runs changes, so it is not restarted.
        assert await _unshare(session, skill.id) == []
        await session.commit()
        assert skill.read_visibility == "private"
        assert skill.updated_at == written_at

        [kept] = await _delivered(session, grace_bot)
        assert kept.skill.id != skill.id
        assert kept.skill.owner_id == grace.id
        assert kept.skill.read_visibility == "private"
        assert kept.skill.kept_from_skill_id == skill.id
        assert kept.skill.kept_from_owner_id == ada.id
        assert kept.skill.kept_reason == "unshared"
        assert kept.skill.kept_at is not None
        assert kept.skill.updated_at == written_at
        assert (kept.skill.slug, kept.content) == ("postmortem", _TEXT_V1)
        assert kept.files == {"scripts/collect.sh": _SCRIPT_V1}
        # A kept copy is reached from the agent, never from the Library.
        assert await _STORE.list_readable(session, grace.id) == []
        assert await _STORE.list_readable(session, grace.id, include_shared=False) == []

        # The owner's later edits reach the owner's agents only.
        await _STORE.update_fields(
            session,
            skill.id,
            content=_TEXT_V2,
            files={"scripts/collect.sh": _SCRIPT_V2},
        )
        await session.commit()
        [mine] = await _delivered(session, ada_bot)
        assert (mine.content, mine.files) == (
            _TEXT_V2,
            {"scripts/collect.sh": _SCRIPT_V2},
        )
        [still] = await _delivered(session, grace_bot)
        assert (still.content, still.files) == (
            _TEXT_V1,
            {"scripts/collect.sh": _SCRIPT_V1},
        )

        # Deleting the skill takes nothing from the copy either.
        assert await _STORE.delete(session, skill.id) == [ada_bot.id]
        await session.commit()
        assert await _delivered(session, ada_bot) == []
        [after_delete] = await _delivered(session, grace_bot)
        assert after_delete.content == _TEXT_V1
        assert await _stored_blobs(session) == {_sha(_TEXT_V1), _sha(_SCRIPT_V1)}

        # Duplicating gives Grace an ordinary skill of her own; the agent
        # stays on the kept copy.
        source = await _STORE.get(session, kept.skill.id, for_update=True)
        assert source is not None
        renamed = "---\nname: postmortem-2\n---\n\n" + _TEXT_V1
        copy = await _STORE.duplicate(
            session, source, owner_id=grace.id, slug="postmortem-2", content=renamed
        )
        await session.commit()
        assert copy.skill.kept_from_skill_id is None
        assert (copy.content, copy.files) == (renamed, kept.files)
        assert [s.id for s in await _STORE.list_readable(session, grace.id)] == [
            copy.skill.id
        ]
        assert [b.skill.id for b in await _delivered(session, grace_bot)] == [
            kept.skill.id
        ]


async def test_deleting_a_shared_skill_leaves_other_people_a_copy_until_they_detach(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, ada_bot, grace_bot = await _people(session)
        skill = await _shared_skill(session, ada, ada_bot, grace_bot)
        await session.commit()

        assert await _STORE.delete(session, skill.id) == [ada_bot.id]
        await session.commit()

        assert await _STORE.get(session, skill.id) is None
        assert await _delivered(session, ada_bot) == []
        [kept] = await _delivered(session, grace_bot)
        assert kept.skill.kept_reason == "deleted"
        assert kept.skill.owner_id == grace.id
        assert (kept.content, kept.files) == (
            _TEXT_V1,
            {"scripts/collect.sh": _SCRIPT_V1},
        )

        # The copy is for the agent it was left on, and no other.
        other_bot = await add_agent(session, name="grace-other", owner_id=grace.id)
        with pytest.raises(KeptCopyNotAttachable):
            await _STORE.attach_to_agent(session, other_bot.id, kept.skill.id)
        assert not await _STORE.attach_to_agent(session, grace_bot.id, kept.skill.id)
        assert await _delivered(session, other_bot) == []

        # A copy in use is not cleaned up.
        assert await _STORE.delete_unused_kept_copies(session) == []

        # Detaching is final: the copy and the content only it named are gone.
        assert await _STORE.detach_from_agent(session, grace_bot.id, kept.skill.id)
        await session.commit()
        assert await _STORE.get(session, kept.skill.id) is None
        assert await _stored_blobs(session) == set()


async def test_a_kept_copy_takes_a_free_short_name_when_its_holder_has_one_already(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, _ada_bot, grace_bot = await _people(session)
        other_bot = await add_agent(session, name="grace-other", owner_id=grace.id)
        own = await _STORE.create_with_files(
            session,
            Skill(owner_id=grace.id, slug="postmortem", title="Grace's own"),
            content="# Mine\n",
        )
        await _STORE.attach_to_agent(session, other_bot.id, own.skill.id)
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()

        # The delivered name changes on that agent, so it has to restart.
        assert await _unshare(session, skill.id) == [grace_bot.id]
        await session.commit()

        [kept] = await _delivered(session, grace_bot)
        assert (kept.skill.slug, kept.content) == ("postmortem-2", _TEXT_V1)
        [untouched] = await _delivered(session, other_bot)
        assert untouched.skill.id == own.skill.id


async def test_unsharing_again_reuses_an_identical_kept_copy(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, _ada_bot, grace_bot = await _people(session)
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()
        assert await _unshare(session, skill.id) == []
        await session.commit()
        [first] = await _delivered(session, grace_bot)

        # Made public at the store alone, without the rejoin the share route
        # does: the kept copy stays kept, and Grace attaches the live skill to
        # another agent.
        await _STORE.set_read_visibility(session, skill, "public")
        await _STORE.attach_to_agent(session, second_bot.id, skill.id)
        await session.commit()
        assert [b.skill.id for b in await _delivered(session, grace_bot)] == [
            first.skill.id
        ]

        assert await _unshare(session, skill.id) == []
        await session.commit()
        [second] = await _delivered(session, second_bot)
        assert second.skill.id == first.skill.id

        # After an edit the next copy is a different version, under a name of
        # its own, and the agent it lands on restarts.
        third_bot = await add_agent(session, name="grace-third", owner_id=grace.id)
        await _STORE.set_read_visibility(session, skill, "public")
        await _STORE.update_fields(session, skill.id, content=_TEXT_V2)
        await _STORE.attach_to_agent(session, third_bot.id, skill.id)
        await session.commit()
        assert await _unshare(session, skill.id) == [third_bot.id]
        await session.commit()
        [third] = await _delivered(session, third_bot)
        assert (third.skill.slug, third.content) == ("postmortem-2", _TEXT_V2)
        assert [b.content for b in await _delivered(session, grace_bot)] == [_TEXT_V1]


async def test_a_kept_copy_is_not_reused_where_its_short_name_is_taken(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, _ada_bot, grace_bot = await _people(session)
        carol = await add_user(session, name="carol")
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        # Grace has a `postmortem` of her own, so her copy of Ada's is
        # `postmortem-2`.
        await _STORE.create_with_files(
            session,
            Skill(owner_id=grace.id, slug="postmortem", title="Grace's own"),
            content="# Mine\n",
        )
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()
        assert await _unshare(session, skill.id) == [grace_bot.id]
        await session.commit()
        [first] = await _delivered(session, grace_bot)
        assert first.skill.slug == "postmortem-2"

        # Made public at the store alone (no rejoin). Grace's second agent
        # takes it, next to a skill of Carol's that is called `postmortem-2`.
        from_carol = await _shared_skill(
            session, carol, second_bot, slug="postmortem-2"
        )
        await _STORE.set_read_visibility(session, skill, "public")
        await _STORE.attach_to_agent(session, second_bot.id, skill.id)
        await session.commit()

        # The first copy is the same version, but its name is taken on that
        # agent: the agent gets a copy under a free one.
        assert await _unshare(session, skill.id) == [second_bot.id]
        await session.commit()
        delivered = await _delivered(session, second_bot)
        assert sorted(
            (b.skill.slug, b.skill.kept_from_skill_id) for b in delivered
        ) == [
            ("postmortem-2", None),
            ("postmortem-3", skill.id),
        ]
        assert from_carol.id in {b.skill.id for b in delivered}
        assert [b.skill.id for b in await _delivered(session, grace_bot)] == [
            first.skill.id
        ]


async def test_a_copy_kept_for_another_reason_is_not_reused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada, grace, _ada_bot, grace_bot = await _people(session)
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()
        assert await _unshare(session, skill.id) == []
        await session.commit()
        [unshared] = await _delivered(session, grace_bot)
        kept_at = unshared.skill.kept_at

        await _STORE.set_read_visibility(session, skill, "public")
        await _STORE.attach_to_agent(session, second_bot.id, skill.id)
        await session.commit()

        # Same files, but this agent lost the skill to a delete: its copy says
        # so, and the first copy goes on saying when sharing stopped.
        assert await _STORE.delete(session, skill.id) == [second_bot.id]
        await session.commit()
        [deleted] = await _delivered(session, second_bot)
        assert deleted.skill.id != unshared.skill.id
        assert (deleted.skill.slug, deleted.skill.kept_reason) == (
            "postmortem-2",
            "deleted",
        )
        [first] = await _delivered(session, grace_bot)
        assert (first.skill.id, first.skill.kept_reason, first.skill.kept_at) == (
            unshared.skill.id,
            "unshared",
            kept_at,
        )


async def test_two_copies_kept_at_once_for_one_person_take_different_short_names(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Ada and Bob each stop sharing a skill called `postmortem` at the same
    moment, and Grace uses both. Neither sees the other's copy when it picks
    a name, so both pick `postmortem`; the second one in takes the next name
    rather than failing Bob's request."""
    async with session_factory() as setup:
        ada, grace, _ada_bot, grace_bot = await _people(setup)
        bob = await add_user(setup, name="bob")
        other_bot = await add_agent(setup, name="grace-other", owner_id=grace.id)
        from_ada = await _shared_skill(setup, ada, grace_bot)
        from_bob = await _shared_skill(setup, bob, other_bot)
        await setup.commit()

    async def _bob_unshares() -> list[str]:
        async with session_factory() as two:
            restarted = await _unshare(two, from_bob.id)
            await two.commit()
            return restarted

    async with session_factory() as one:
        assert await _unshare(one, from_ada.id) == []
        racing = asyncio.create_task(_bob_unshares())
        # Bob's copy is held up by Ada's uncommitted one of the same name.
        await _waiting_for_a_lock(session_factory)
        assert not racing.done()
        await one.commit()
        # The name it is delivered under changed, so that agent restarts.
        assert await racing == [other_bot.id]

    async with session_factory() as session:
        [first] = await _delivered(session, grace_bot)
        [second] = await _delivered(session, other_bot)
        assert (first.skill.slug, first.skill.kept_from_skill_id) == (
            "postmortem",
            from_ada.id,
        )
        assert (second.skill.slug, second.skill.kept_from_skill_id) == (
            "postmortem-2",
            from_bob.id,
        )
        assert second.content == _TEXT_V1
        assert second.files == {"scripts/collect.sh": _SCRIPT_V1}


async def test_sharing_again_leaves_a_copy_where_a_built_in_skill_has_the_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace's copy is `postmortem-2`, since she has a `postmortem` of her own.
    Her agent's template has since brought a built-in `postmortem`: the agent
    can't take Ada's back under that name, so it keeps its copy."""
    async with session_factory() as session:
        ada, grace, _ada_bot, grace_bot = await _people(session)
        await _STORE.create_with_files(
            session,
            Skill(owner_id=grace.id, slug="postmortem", title="Grace's own"),
            content="# Mine\n",
        )
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()
        await _unshare(session, skill.id)
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=grace_bot.id,
                owner_id=grace.id,
                controller_id=None,
                revision=1,
                desired_state="running",
                definition={
                    "skills": [{"name": "postmortem", "content": "# Built in\n"}]
                },
            )
        )
        await session.commit()

        locked = await _STORE.get(session, skill.id, for_update=True)
        assert locked is not None
        await _STORE.set_read_visibility(session, locked, "public")
        assert await _STORE.rejoin_kept_copies(session, locked) == []
        await session.commit()
        [kept] = await _delivered(session, grace_bot)
        assert (kept.skill.slug, kept.skill.kept_from_skill_id) == (
            "postmortem-2",
            skill.id,
        )


async def test_a_skill_whose_header_cant_be_rewritten_is_skipped_not_the_others(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One shared skill whose header can't be written for someone else's agent
    is left out of what that agent is sent; its other skills still go."""
    async with session_factory() as session:
        ada, _grace, _ada_bot, grace_bot = await _people(session)
        await _shared_skill(session, ada, grace_bot, slug="broken")
        await _shared_skill(session, ada, grace_bot, slug="fine")
        await session.commit()

        real = skill_store_module.frontmatter_for_others

        def failing(content: str, *, name: str, description: str) -> str:
            if name == "broken":
                raise ValueError("can't write this header")
            return real(content, name=name, description=description)

        monkeypatch.setattr(skill_store_module, "frontmatter_for_others", failing)
        assert [b.skill.slug for b in await _delivered(session, grace_bot)] == ["fine"]
        with pytest.raises(ValueError):
            await _STORE.list_bundles_for_agents(
                session, [grace_bot.id], sharing_on=True, skip_invalid=False
            )


async def test_the_database_refuses_a_shared_kept_copy(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A kept copy is someone else's content, held for the agents that had it:
    the database itself won't let it be shared."""
    async with session_factory() as session:
        ada, _grace, _ada_bot, grace_bot = await _people(session)
        skill = await _shared_skill(session, ada, grace_bot)
        await session.commit()
        await _unshare(session, skill.id)
        await session.commit()
        [kept] = await _delivered(session, grace_bot)
        copy = await _STORE.get(session, kept.skill.id)
        assert copy is not None
        copy.read_visibility = "public"
        with pytest.raises(IntegrityError, match="ck_user_skills_kept_private"):
            await session.flush()
