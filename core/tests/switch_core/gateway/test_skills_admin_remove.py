"""A workspace admin's "Remove from workspace", through the real gateway app.

Ada shares a skill; Grace and Bob have it on their agents, Grace by way of a
copy she kept when Ada once stopped sharing it. An admin removes it: the skill
and every copy of it go, off every agent, the audit log names what went
without its content, and each person it touched is told.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    AuditEvent,
    Skill,
    SkillBlob,
    agent_user_skills,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.test_skills_routes import _gateway_client
from tests.switch_core.gateway.test_skills_sharing_routes import (
    _NOT_FOUND,
    _answer,
    _attach,
    _create,
    _duplicate,
    _member,
    _share,
)
from tests.switch_core.gateway.test_skills_sharing_setting import (
    _admin,
    _set_sharing,
)

_SKILL_MD = "# Postmortem\n\nWrite down what happened.\n"
_SCRIPT = "#!/bin/sh\necho collect\n"
_ADMIN_ONLY = (403, {"detail": "Workspace admin access required"})


def _remove_path(skill_id: str) -> str:
    return f"/gateway/skills/{skill_id}/remove-from-workspace"


def _preview_path(skill_id: str) -> str:
    return f"/gateway/skills/{skill_id}/removal-preview"


async def _skill_ids(session_factory: async_sessionmaker[AsyncSession]) -> set[str]:
    async with session_factory() as session:
        return set((await session.scalars(select(Skill.id))).all())


async def test_remove_takes_the_skill_and_every_copy_out_and_tells_who_had_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        bob = await _member(session, "bob")
        carol = await _member(session, "carol")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        bob_bot = await add_agent(session, name="bob-bot", owner_id=bob.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        created = await _create(
            client, content=_SKILL_MD, files={"scripts/collect.sh": _SCRIPT}
        )
        skill_id = created["id"]
        other = (await _create(client, "checklist", content="# Checklist\n"))["id"]
        for shared in (skill_id, other):
            assert (await _share(client, shared)).status_code == 200
        who[0] = grace
        # Grace has a `postmortem` of her own, not on that agent.
        own = (await _create(client, content="# Mine\n"))["id"]
        for shared in (skill_id, other):
            assert (await _attach(client, grace_bot.id, shared)).status_code == 201
        # Ada stops sharing both: Grace keeps a copy of each, hers of Ada's
        # `postmortem` as `postmortem-2`. Grace then puts her own on the
        # agent, so when Ada shares it again that agent keeps its copy, and
        # Bob attaches the live one.
        who[0] = ada
        for shared in (skill_id, other):
            unshared = await client.post(f"/gateway/skills/{shared}/unshare")
            assert unshared.status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, own)).status_code == 201
        who[0] = ada
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = bob
        assert (await _attach(client, bob_bot.id, skill_id)).status_code == 201
        async with session_factory() as session:
            [grace_copy, other_copy] = (
                await session.scalars(
                    select(Skill)
                    .where(Skill.kept_from_skill_id.is_not(None))
                    .order_by(Skill.kept_from_skill_id == other)
                )
            ).all()
        assert (grace_copy.kept_from_skill_id, other_copy.kept_from_skill_id) == (
            skill_id,
            other,
        )

        who[0] = admin
        preview = await client.get(_preview_path(skill_id))
        assert preview.json() == {
            "title": "Postmortem",
            "agents_count": 2,
            "people_count": 2,
            "rooms_count": 0,
        }
        removed = await client.post(_remove_path(skill_id))
        assert removed.json() == {
            "agents_count": 2,
            "people_count": 2,
            "source_deleted": True,
            "owner_kept": False,
            "owner_name": "ada",
        }

    # The skill and Grace's copy of it are gone, off every agent; her copy of
    # the other skill, and her own skill, stay.
    remaining = await _skill_ids(session_factory)
    assert skill_id not in remaining
    assert grace_copy.id not in remaining
    assert {other, other_copy.id, own} <= remaining
    async with session_factory() as session:
        still = await session.scalars(
            select(agent_user_skills.c.skill_id).where(
                agent_user_skills.c.skill_id.in_([skill_id, grace_copy.id])
            )
        )
        assert still.all() == []
        blobs = set((await session.scalars(select(SkillBlob.content_sha256))).all())
        [event] = (
            await session.scalars(
                select(AuditEvent).where(AuditEvent.action == "skill.removed_by_admin")
            )
        ).all()
    files = {f["path"]: f["sha256"] for f in event.details["files"]}
    assert set(files) == {"SKILL.md", "scripts/collect.sh"}
    # Content nobody else has is pruned with it.
    assert not set(files.values()) & blobs
    assert (event.actor_user_id, event.target_id) == (admin.id, skill_id)
    assert {
        key: event.details[key]
        for key in (
            "slug",
            "title",
            "owner_user_id",
            "source_deleted",
            "kept_copies_deleted",
            "agents_detached",
            "people_affected",
        )
    } == {
        "slug": "postmortem",
        "title": "Postmortem",
        "owner_user_id": ada.id,
        "source_deleted": True,
        "kept_copies_deleted": 1,
        "agents_detached": 2,
        "people_affected": 2,
    }
    assert len(event.details["content_sha256"]) == 64

    def values(node: Any) -> list[Any]:
        if isinstance(node, dict):
            return [v for item in node.values() for v in values(item)]
        if isinstance(node, list):
            return [v for item in node for v in values(item)]
        return [node]

    # The audit log names the files; it never holds what is in them.
    assert not {_SKILL_MD, _SCRIPT} & set(values(event.details))

    async with _gateway_client(session_factory, user_ref=who) as client:
        told: dict[str, list[dict[str, Any]]] = {}
        for person in (ada, grace, bob, carol):
            who[0] = person
            told[person.name] = (
                await client.get("/gateway/skills/removal-notices")
            ).json()
        assert [(n["skill_id"], n["was_owner"], n["agents"]) for n in told["ada"]] == [
            (skill_id, True, [])
        ]
        assert [(n["was_owner"], n["agents"]) for n in told["grace"]] == [
            (False, [{"id": grace_bot.id, "name": "grace-bot"}])
        ]
        assert [n["agents"] for n in told["bob"]] == [
            [{"id": bob_bot.id, "name": "bob-bot"}]
        ]
        assert told["carol"] == []

        # Each person's notice is theirs alone to dismiss.
        who[0] = grace
        bobs = told["bob"][0]["id"]
        assert (
            await client.delete(f"/gateway/skills/removal-notices/{bobs}")
        ).status_code == 404
        mine = told["grace"][0]["id"]
        assert (
            await client.delete(f"/gateway/skills/removal-notices/{mine}")
        ).status_code == 204
        assert (await client.get("/gateway/skills/removal-notices")).json() == []
        who[0] = bob
        assert len((await client.get("/gateway/skills/removal-notices")).json()) == 1


async def test_only_an_admin_removes_and_only_a_shared_skill_or_its_copies(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        shared = (await _create(client))["id"]
        assert (await _share(client, shared)).status_code == 200
        private = (await _create(client, "drafts"))["id"]
        withdrawn = (await _create(client, "checklist"))["id"]
        assert (await _share(client, withdrawn)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, withdrawn)).status_code == 201
        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{withdrawn}/unshare")
        ).status_code == 200
        async with session_factory() as session:
            kept = await session.scalar(
                select(Skill.id).where(Skill.kept_from_skill_id == withdrawn)
            )
        assert kept is not None

        # Not the owner, not anyone else: only an admin.
        for person in (ada, grace):
            who[0] = person
            assert _answer(await client.get(_preview_path(shared))) == _ADMIN_ONLY
            assert _answer(await client.post(_remove_path(shared))) == _ADMIN_ONLY

        # A private skill, and a kept copy's own id, are not there to remove.
        who[0] = admin
        for skill_id in (private, kept, "no-such-skill"):
            assert _answer(await client.get(_preview_path(skill_id))) == _NOT_FOUND
            assert _answer(await client.post(_remove_path(skill_id))) == _NOT_FOUND
        assert private in await _skill_ids(session_factory)


async def test_with_sharing_off_an_admin_can_still_find_and_remove_a_shared_skill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Switch off first, then clean up. The admin sees the hidden skill, and
    it counts the attachments the switch hides, the admin's own included."""
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        admin_bot = await add_agent(session, name="admin-bot", owner_id=admin.id)
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        shared = (await _create(client))["id"]
        assert (await _share(client, shared)).status_code == 200
        for person, agent in ((admin, admin_bot), (grace, grace_bot)):
            who[0] = person
            assert (await _attach(client, agent.id, shared)).status_code == 201
        who[0] = admin
        assert (await _set_sharing(client, False)).status_code == 200

        [hidden] = (
            await client.get("/gateway/skills", params={"scope": "hidden"})
        ).json()
        assert hidden["id"] == shared
        # It is on nobody's agent while sharing is off, the admin's included,
        # though the attachment stays for when it comes back on.
        assert hidden["attached_agents_count"] == 0
        page = (await client.get(f"/gateway/skills/{shared}")).json()
        assert (page["attached_agents_count"], page["attached_agents"]) == (0, [])
        # Looking is all: not on the admin's agent, not to copy.
        assert (await client.get(f"/gateway/agents/{admin_bot.id}/skills")).json() == []
        assert _answer(await _duplicate(client, shared)) == _NOT_FOUND

        preview = (await client.get(_preview_path(shared))).json()
        assert (preview["agents_count"], preview["people_count"]) == (2, 2)
        removed = await client.post(_remove_path(shared))
        assert removed.status_code == 200, removed.text
        assert (
            await client.get("/gateway/skills", params={"scope": "hidden"})
        ).json() == []

    assert shared not in await _skill_ids(session_factory)
