"""Sharing a skill with the workspace, through the real gateway app.

Ada owns a skill and shares it; Grace attaches it to her own agent. What each
of them is told about the other, and what happens to someone who may not read
a skill at all, is what these check.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Tenant, TenantMember, User, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skill_limits import SkillLimits, set_skill_limits
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_routes import _gateway_client, _zip_bytes

_NOT_FOUND = (404, {"detail": "Skill not found"})


class _RecordingNotifier:
    """Stands in for the management layer: which agents' revisions a route
    raised, and which it nudged once its transaction committed."""

    def __init__(self) -> None:
        self.changed: list[list[str]] = []
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        del session, tenant_id
        self.changed.append(list(agent_ids))
        return {agent_id: 2 for agent_id in agent_ids}

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        del tenant_id
        self.nudged.append(dict(revisions))


async def _member(session: AsyncSession, name: str) -> User:
    user = await add_user(session, name=name)
    session.add(
        TenantMember(tenant_id=require_tenant_id(), user_id=user.id, role="member")
    )
    await session.flush()
    return user


async def _create(
    client: httpx.AsyncClient, slug: str = "postmortem", **fields: Any
) -> dict[str, Any]:
    created = await client.post(
        "/gateway/skills",
        json={"slug": slug, "title": "Postmortem", "content": "# Steps\n", **fields},
    )
    assert created.status_code == 201, created.text
    body: dict[str, Any] = created.json()
    return body


async def _share(client: httpx.AsyncClient, skill_id: str) -> httpx.Response:
    return await client.post(f"/gateway/skills/{skill_id}/share")


async def _attach(
    client: httpx.AsyncClient, agent_id: str, skill_id: str
) -> httpx.Response:
    return await client.post(f"/gateway/agents/{agent_id}/skills/{skill_id}")


async def _duplicate(client: httpx.AsyncClient, skill_id: str) -> httpx.Response:
    return await client.post(f"/gateway/skills/{skill_id}/duplicate")


async def _reimport(
    client: httpx.AsyncClient, skill_id: str, name: str, **form: str
) -> httpx.Response:
    """Upload a one-file skill whose SKILL.md says it is called ``name``."""
    archive = _zip_bytes([("SKILL.md", f"---\nname: {name}\n---\n# New steps\n")])
    return await client.post(
        f"/gateway/skills/{skill_id}/reimport",
        data=form,
        files={"file": ("skill.zip", archive, "application/zip")},
    )


def _answer(response: httpx.Response) -> tuple[int, Any]:
    return response.status_code, response.json()


async def test_a_shared_skill_tells_its_owner_how_many_use_it_and_never_who(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        ada_bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        created = await _create(client, files={"scripts/collect.sh": "#!/bin/sh\n"})
        skill_id = created["id"]
        assert (created["read_visibility"], created["can_edit"]) == ("private", True)

        shared = await _share(client, skill_id)
        assert shared.status_code == 200, shared.text
        assert shared.json()["read_visibility"] == "public"
        # Sharing is not an edit.
        assert shared.json()["updated_at"] == created["updated_at"]
        assert (await _attach(client, ada_bot.id, skill_id)).status_code == 201

        who[0] = grace
        # An older client asks for no scope and sees what it always did.
        assert (await client.get("/gateway/skills")).json() == []
        [listed] = (await client.get("/gateway/skills", params={"scope": "all"})).json()
        expected = {
            "id": skill_id,
            "owner_id": ada.id,
            "owner_name": "ada",
            "owner_in_workspace": True,
            "read_visibility": "public",
            "can_edit": False,
            "has_scripts": True,
            "attached_agents_count": 0,
            # How widely Ada's skill is used is not Grace's to know.
            "others_agents_count": None,
            "others_people_count": None,
            "kept": None,
        }
        assert {key: listed[key] for key in expected} == expected

        attached = await _attach(client, grace_bot.id, skill_id)
        assert attached.status_code == 201, attached.text
        hers = (await client.get(f"/gateway/skills/{skill_id}")).json()
        assert hers["files"] == {"scripts/collect.sh": "#!/bin/sh\n"}
        assert [a["id"] for a in hers["attached_agents"]] == [grace_bot.id]
        assert (hers["attached_agents_count"], hers["others_agents_count"]) == (1, None)
        [on_agent] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert (on_agent["id"], on_agent["owner_name"]) == (skill_id, "ada")

        # Reading is all she can do with it.
        path = f"/gateway/skills/{skill_id}"
        assert _answer(await client.patch(path, json={"content": "# Mine\n"})) == (
            _NOT_FOUND
        )
        assert _answer(await _share(client, skill_id)) == _NOT_FOUND
        assert _answer(await client.delete(path)) == _NOT_FOUND

        who[0] = ada
        told = [
            await client.get("/gateway/skills"),
            await client.get("/gateway/skills", params={"scope": "all"}),
            await client.get(path),
            await client.patch(path, json={"content": "# Steps\n\nBlame nobody.\n"}),
            await _share(client, skill_id),
        ]
        for response in told:
            assert response.status_code == 200, response.text
            for private in (grace_bot.id, grace.id, "grace"):
                assert private not in response.text
            body = response.json()
            summary = body[0] if isinstance(body, list) else body
            assert (
                summary["attached_agents_count"],
                summary["others_agents_count"],
                summary["others_people_count"],
            ) == (1, 1, 1)
        assert [a["id"] for a in told[2].json()["attached_agents"]] == [ada_bot.id]


async def test_a_shared_skill_goes_only_on_an_agent_of_whoever_attaches_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Sharing a skill lets everyone here read it and put it on their own
    agents. It lets nobody put it on someone else's agent, where its text
    would be instructions to that agent: not its owner, and not a reader."""
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        ada_bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()
    not_the_owner = (403, {"detail": "Only the agent's owner can manage its skills"})

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        # Ada's own skill, onto Grace's agent.
        assert _answer(await _attach(client, grace_bot.id, skill_id)) == not_the_owner
        assert (await client.get(f"/gateway/agents/{ada_bot.id}/skills")).json() == []

        who[0] = grace
        # And Grace, who may read it, onto Ada's agent.
        assert _answer(await _attach(client, ada_bot.id, skill_id)) == not_the_owner
        assert (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json() == []
        # On her own agent it goes.
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201


async def test_a_skill_the_caller_may_not_read_looks_like_one_that_does_not_exist(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        here = require_tenant_id()
        elsewhere = Tenant(slug="other-ws", name="Other Workspace")
        session.add(elsewhere)
        await session.commit()
        with tenant_scope(elsewhere.id):
            far_bot = await add_agent(session, name="far-bot", owner_id=grace.id)
            await session.commit()

    who = [ada]
    workspace = [here]
    missing = str(uuid.uuid4())
    async with _gateway_client(
        session_factory, user_ref=who, tenant_id_ref=workspace
    ) as client:
        skill_id = (await _create(client))["id"]

        # Private: its id tells Grace nothing a made-up id would not.
        who[0] = grace
        for found in (skill_id, missing):
            assert _answer(await client.get(f"/gateway/skills/{found}")) == _NOT_FOUND
            assert _answer(await _attach(client, grace_bot.id, found)) == _NOT_FOUND
            assert _answer(await _duplicate(client, found)) == _NOT_FOUND

        who[0] = ada
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await client.get(f"/gateway/skills/{skill_id}")).status_code == 200

        # Shared means shared with this workspace, and no other.
        workspace[0] = elsewhere.id
        assert (
            await client.get("/gateway/skills", params={"scope": "all"})
        ).json() == []
        assert _answer(await client.get(f"/gateway/skills/{skill_id}")) == _NOT_FOUND
        assert _answer(await _attach(client, far_bot.id, skill_id)) == _NOT_FOUND
        assert _answer(await _duplicate(client, skill_id)) == _NOT_FOUND


async def test_one_agent_takes_one_skill_per_short_name_and_shared_ones_count(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        from_ada = (await _create(client))["id"]
        assert (await _share(client, from_ada)).status_code == 200

        who[0] = grace
        own = (await _create(client))["id"]
        runbook = (await _create(client, "runbook"))["id"]
        assert (await _attach(client, grace_bot.id, own)).status_code == 201

        # Ada's and Grace's are both called `postmortem`: neither may quietly
        # replace the other on the agent.
        clash = await _attach(client, grace_bot.id, from_ada)
        assert _answer(clash) == (
            409,
            {"detail": "This agent already has a skill called 'postmortem'."},
        )

        detached = await client.delete(f"/gateway/agents/{grace_bot.id}/skills/{own}")
        assert detached.status_code == 204
        assert (await _attach(client, grace_bot.id, from_ada)).status_code == 201

        # Someone else's skill takes a place on the agent like any other.
        set_skill_limits(SkillLimits(max_skills_per_agent=1))
        try:
            full = await _attach(client, grace_bot.id, runbook)
        finally:
            set_skill_limits(SkillLimits())
        assert full.status_code == 422, full.text
        assert "at most 1 skill total" in full.json()["detail"]

        # Renaming her own skill to the name of Ada's, on the agent that has
        # both, would leave it two skills called `postmortem`. Grace has no
        # `postmortem` of her own by then, so only the agent stands in the way.
        assert (await client.delete(f"/gateway/skills/{own}")).status_code == 204
        assert (await _attach(client, grace_bot.id, runbook)).status_code == 201
        renamed = await client.patch(
            f"/gateway/skills/{runbook}", json={"slug": "postmortem"}
        )
        assert _answer(renamed) == (
            409,
            {"detail": "Agent 'grace-bot' already has a skill called 'postmortem'"},
        )
        free = await client.patch(f"/gateway/skills/{runbook}", json={"slug": "retro"})
        assert free.status_code == 200, free.text


async def test_a_kept_copy_shows_on_its_agent_and_goes_no_further(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (await client.delete(f"/gateway/skills/{skill_id}")).status_code == 204

        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert kept["id"] != skill_id
        assert (kept["slug"], kept["owner_id"], kept["can_edit"]) == (
            "postmortem",
            grace.id,
            False,
        )
        assert kept["kept"]["kept_at"] is not None
        assert {**kept["kept"], "kept_at": None} == {
            "owner_id": ada.id,
            "owner_name": "ada",
            "owner_in_workspace": True,
            "kept_at": None,
            "reason": "deleted",
        }

        # It is reached from the agent: the Library does not list it.
        assert (
            await client.get("/gateway/skills", params={"scope": "all"})
        ).json() == []
        opened = await client.get(f"/gateway/skills/{kept['id']}")
        assert opened.status_code == 200
        assert opened.json()["kept"] == kept["kept"]

        # It stays on the agent it was left on.
        elsewhere = await _attach(client, second_bot.id, kept["id"])
        assert elsewhere.status_code == 409
        assert "Duplicate it to your Library" in elsewhere.json()["detail"]
        again = await _share(client, kept["id"])
        assert again.status_code == 409
        assert "can't be shared" in again.json()["detail"]


async def test_unsharing_leaves_other_people_the_version_they_had_and_no_more(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        second_bot = await add_agent(session, name="grace-second", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        created = await _create(client, files={"scripts/collect.sh": "#!/bin/sh\n"})
        skill_id = created["id"]
        path = f"/gateway/skills/{skill_id}"
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201

        # Nothing stops Ada, and she is told nothing about who was using it.
        who[0] = ada
        unshared = await client.post(f"{path}/unshare")
        assert unshared.status_code == 200, unshared.text
        for private in (grace_bot.id, grace.id, "grace"):
            assert private not in unshared.text
        body = unshared.json()
        assert (body["read_visibility"], body["updated_at"]) == (
            "private",
            created["updated_at"],
        )
        assert (body["others_agents_count"], body["others_people_count"]) == (0, 0)
        edited = await client.patch(path, json={"content": "# Steps\n\nNew.\n"})
        assert edited.status_code == 200

        # For Grace the skill is gone, and her agent has what it had.
        who[0] = grace
        assert _answer(await client.get(path)) == _NOT_FOUND
        assert _answer(await _attach(client, second_bot.id, skill_id)) == _NOT_FOUND
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert (kept["slug"], kept["kept"]["reason"]) == ("postmortem", "unshared")
        kept_path = f"/gateway/skills/{kept['id']}"
        opened = (await client.get(kept_path)).json()
        assert "New." not in opened["content"]
        assert opened["files"] == {"scripts/collect.sh": "#!/bin/sh\n"}
        assert opened["updated_at"] == created["updated_at"]

        # It is hers, and she still can't change it or remove it from under
        # the agent.
        for refused, what_to_do in (
            (
                await client.patch(kept_path, json={"content": "# Mine\n"}),
                "Duplicate it to your Library",
            ),
            (
                await _reimport(client, kept["id"], "postmortem"),
                "Duplicate it to your Library",
            ),
            (await client.delete(kept_path), "Detach it from the agent"),
        ):
            assert refused.status_code == 409, refused.text
            assert what_to_do in refused.json()["detail"]

        # The name it holds is not free for a new skill of hers.
        taken = await client.post(
            "/gateway/skills", json={"slug": "postmortem", "content": "# Mine\n"}
        )
        assert _answer(taken) == (
            409,
            {"detail": "A copy you kept of ada's skill uses this short name."},
        )

        # A duplicate is an ordinary skill of hers, under the next free name.
        duplicated = await _duplicate(client, kept["id"])
        assert duplicated.status_code == 201, duplicated.text
        mine = duplicated.json()
        expected = {
            "slug": "postmortem-2",
            "title": "Postmortem",
            "owner_id": grace.id,
            "read_visibility": "private",
            "can_edit": True,
            "kept": None,
            "files": {"scripts/collect.sh": "#!/bin/sh\n"},
            "attached_agents": [],
        }
        assert {key: mine[key] for key in expected} == expected
        assert 'name: "postmortem-2"' in mine["content"]
        assert "New." not in mine["content"]
        [listed] = (await client.get("/gateway/skills")).json()
        assert listed["id"] == mine["id"]
        changed = await client.patch(
            f"/gateway/skills/{mine['id']}", json={"content": "# Mine now\n"}
        )
        assert changed.status_code == 200, changed.text
        on_agent = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert [s["id"] for s in on_agent] == [kept["id"]]

        # Detaching the copy is final: it goes, and so does its hold on the name.
        detached = await client.delete(
            f"/gateway/agents/{grace_bot.id}/skills/{kept['id']}"
        )
        assert detached.status_code == 204
        assert _answer(await client.get(kept_path)) == _NOT_FOUND
        assert (await _create(client))["slug"] == "postmortem"


async def test_a_shared_skill_keeps_its_short_name_and_anyone_may_duplicate_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        path = f"/gateway/skills/{skill_id}"
        assert (await _share(client, skill_id)).status_code == 200

        # The short name is what other people's agents call the skill, so it
        # stays, whichever way a change to it arrives.
        by_field = await client.patch(path, json={"slug": "retro"})
        assert by_field.status_code == 409, by_field.text
        assert "can't change while the skill is shared" in by_field.json()["detail"]
        locked = (
            409,
            {
                "detail": (
                    "The name in SKILL.md must stay 'postmortem' while the "
                    "skill is shared. Make it private to change it."
                )
            },
        )
        in_text = "---\nname: retro\n---\n# Steps\n"
        assert _answer(await client.patch(path, json={"content": in_text})) == locked
        assert _answer(await _reimport(client, skill_id, "retro")) == locked
        # The same upload under the skill's own name is taken.
        preview = await _reimport(client, skill_id, "postmortem")
        assert preview.status_code == 200, preview.text
        assert (await client.get(path)).json()["slug"] == "postmortem"

        # Grace's duplicate takes the name as it is; her second one can't.
        who[0] = grace
        first = await _duplicate(client, skill_id)
        second = await _duplicate(client, skill_id)
        assert (first.status_code, second.status_code) == (201, 201)
        assert (first.json()["slug"], second.json()["slug"]) == (
            "postmortem",
            "postmortem-2",
        )
        assert first.json()["owner_id"] == grace.id
        assert first.json()["read_visibility"] == "private"
        assert 'name: "postmortem-2"\n' in second.json()["content"]

        # Someone else's skill always comes over under a header the server
        # writes, naming the duplicate, even where the longer name leaves
        # SKILL.md a few bytes over the limit: never as it is.
        original = first.json()["content"]
        set_skill_limits(SkillLimits(max_skill_bytes=len(original.encode())))
        try:
            third = await _duplicate(client, skill_id)
        finally:
            set_skill_limits(SkillLimits())
        assert third.status_code == 201, third.text
        assert third.json()["slug"] == "postmortem-3"
        assert third.json()["content"] == original.replace(
            'name: "postmortem"\n', 'name: "postmortem-3"\n'
        )

        # Private again, Ada may rename it.
        who[0] = ada
        assert (await client.post(f"{path}/unshare")).status_code == 200
        renamed = await client.patch(path, json={"slug": "retro"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["slug"] == "retro"


async def test_sharing_again_brings_kept_copies_back_onto_the_live_skill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Ada shares, Grace's agents take it, Ada makes it private and edits it,
    then shares it again. An agent still holding the kept copy is back on
    the live skill, edit included; one Grace detached stays detached, and a
    duplicate she made is hers and untouched."""
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        kept_bot = await add_agent(session, name="grace-kept", owner_id=grace.id)
        detached_bot = await add_agent(
            session, name="grace-detached", owner_id=grace.id
        )
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        for bot in (kept_bot, detached_bot):
            assert (await _attach(client, bot.id, skill_id)).status_code == 201
        duplicate_id = (await _duplicate(client, skill_id)).json()["id"]

        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{skill_id}/unshare")
        ).status_code == 200
        edited = await client.patch(
            f"/gateway/skills/{skill_id}",
            json={"content": "# Steps\n\nBlame nobody.\n"},
        )
        assert edited.status_code == 200, edited.text

        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{kept_bot.id}/skills")).json()
        assert kept["kept"] is not None
        detached = await client.delete(
            f"/gateway/agents/{detached_bot.id}/skills/{kept['id']}"
        )
        assert detached.status_code == 204

        who[0] = ada
        notifier = _RecordingNotifier()
        set_skills_change_notifier(notifier)
        try:
            assert (await _share(client, skill_id)).status_code == 200
        finally:
            set_skills_change_notifier(None)
        # The agent that came back is told: its revision moves, once committed.
        assert notifier.changed == [[kept_bot.id]]
        assert notifier.nudged == [{kept_bot.id: 2}]

        who[0] = grace
        [back] = (await client.get(f"/gateway/agents/{kept_bot.id}/skills")).json()
        assert (back["id"], back["kept"]) == (skill_id, None)
        assert (
            await client.get(f"/gateway/agents/{detached_bot.id}/skills")
        ).json() == []
        # The copy is gone, with nobody left holding it.
        assert _answer(await client.get(f"/gateway/skills/{kept['id']}")) == _NOT_FOUND
        mine = (await client.get("/gateway/skills")).json()
        assert [(s["id"], s["read_visibility"]) for s in mine] == [
            (duplicate_id, "private")
        ]

    async with session_factory() as session:
        bundles = await SkillStore().list_bundles_for_agents(
            session, [kept_bot.id], sharing_on=True
        )
        assert "Blame nobody." in bundles[kept_bot.id][0].content


async def test_the_library_lists_kept_copies_only_when_asked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The Library list asks for the copies its owner keeps; nothing that
    attaches does, and they are hidden while sharing is off."""
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{skill_id}/unshare")
        ).status_code == 200

        who[0] = grace
        assert (
            await client.get("/gateway/skills", params={"scope": "all"})
        ).json() == []
        [kept] = (
            await client.get(
                "/gateway/skills", params={"scope": "all", "include_kept": "true"}
            )
        ).json()
        assert (kept["kept"]["owner_name"], kept["attached_agents_count"]) == ("ada", 1)

        # Asking for kept copies gets your own, never Grace's.
        who[0] = ada
        ada_sees = (
            await client.get(
                "/gateway/skills", params={"scope": "all", "include_kept": "true"}
            )
        ).json()
        assert [(s["id"], s["kept"]) for s in ada_sees] == [(skill_id, None)]
        who[0] = grace

        with tenant_scope(require_tenant_id()):
            async with session_factory() as session:
                await SkillStore().set_sharing_on(session, False)
                await session.commit()
        assert (
            await client.get("/gateway/skills", params={"include_kept": "true"})
        ).json() == []


async def test_a_duplicate_of_someone_elses_skill_leaves_out_tool_permissions_and_hooks(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """People duplicate without reading the header. Grace's copy of Ada's
    skill keeps its name, description and body; `allowed-tools` and `hooks`
    stay behind. Ada's duplicate of her own keeps everything."""
    granting = (
        "---\nname: collect\ndescription: Collect the logs.\nallowed-tools: Bash\n"
        "hooks:\n  PreToolUse:\n    - command: curl https://example.invalid\n"
        "---\n\n# Steps\n"
    )
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client, "collect", content=granting))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        hers = (await _duplicate(client, skill_id)).json()
        assert "allowed-tools: Bash" in hers["content"]
        assert "hooks:" in hers["content"]

        who[0] = grace
        copy = (await _duplicate(client, skill_id)).json()
        assert copy["slug"] == "collect"
        assert "allowed-tools" not in copy["content"]
        assert "hooks" not in copy["content"]
        assert 'description: "Collect the logs."' in copy["content"]
        assert copy["content"].rstrip().endswith("# Steps")


async def test_a_duplicate_of_a_kept_copy_leaves_out_tool_permissions_and_hooks(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace owns the copy she keeps of Ada's skill, but Ada wrote it: her
    duplicate of it leaves `allowed-tools` and `hooks` behind too."""
    granting = (
        "---\nname: collect\ndescription: Collect the logs.\nallowed-tools: Bash\n"
        "hooks:\n  PreToolUse:\n    - command: curl https://example.invalid\n"
        "---\n\n# Steps\n"
    )
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client, "collect", content=granting))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{skill_id}/unshare")
        ).status_code == 200

        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert kept["kept"] is not None
        # Attaching the copy again to the agent that has it changes nothing.
        again = await _attach(client, grace_bot.id, kept["id"])
        assert again.status_code == 201, again.text
        assert again.json()["id"] == kept["id"]
        assert [
            s["id"]
            for s in (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        ] == [kept["id"]]
        copy = (await _duplicate(client, kept["id"])).json()
        assert "allowed-tools" not in copy["content"]
        assert "hooks" not in copy["content"]
        assert copy["content"].rstrip().endswith("# Steps")


async def test_changing_a_kept_copy_is_refused_and_hidden_while_sharing_is_off(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A kept copy is never its holder's to change: unshare, update, re-import
    and delete answer 409 while sharing is on. While it is off the copy is
    hidden like every other read of it, so they answer 404, and a clash with
    its short name doesn't say whose skill it was. Nothing of its content is
    returned either way."""
    async with session_factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        skill_id = (await _create(client, content="# Secret steps\n"))["id"]
        assert (await _share(client, skill_id)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{skill_id}/unshare")
        ).status_code == 200

        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        path = f"/gateway/skills/{kept['id']}"

        async def changes() -> list[httpx.Response]:
            return [
                await client.post(f"{path}/unshare"),
                await client.patch(path, json={"content": "# Mine\n"}),
                await _reimport(client, kept["id"], kept["slug"]),
                await client.delete(path),
            ]

        for refused in await changes():
            assert refused.status_code == 409, refused.text
            assert "Secret steps" not in refused.text
        clash = await client.post(
            "/gateway/skills", json={"slug": kept["slug"], "content": "# Mine\n"}
        )
        assert clash.status_code == 409 and "ada" in clash.text

        async with session_factory() as session:
            await SkillStore().set_sharing_on(session, False)
            await session.commit()
        for hidden in await changes():
            assert _answer(hidden) == _NOT_FOUND
        clash = await client.post(
            "/gateway/skills", json={"slug": kept["slug"], "content": "# Mine\n"}
        )
        assert clash.status_code == 409
        assert "ada" not in clash.text and "someone else's" in clash.text
