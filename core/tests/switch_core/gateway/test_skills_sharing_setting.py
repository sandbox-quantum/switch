"""The workspace's "Members can share skills" switch, through the real gateway app.

Ada shares a skill and Grace uses it. With sharing off, Grace is left with her
own skills only: Ada's is not listed, not readable, not attachable, and a copy
Grace kept of another of Ada's is hidden too. Nothing is deleted, so turning
sharing back on puts it all back. A workspace admin may still look at the
skills the switch hides, to remove them, and do nothing else with them.
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.transfer import transfer_ownership
from switch_core.authz import Principal
from switch_core.db.models import (
    AuditEvent,
    Skill,
    TenantMember,
    User,
    agent_user_skills,
    require_tenant_id,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_limits import SkillLimits, set_skill_limits
from tests.conftest import TEST_KEYRING
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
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

_STORE = SkillStore()
_OFF = "Your workspace admin has turned off skill sharing."


async def _admin(session: AsyncSession, name: str) -> User:
    user = await add_user(session, name=name)
    session.add(
        TenantMember(tenant_id=require_tenant_id(), user_id=user.id, role="admin")
    )
    await session.flush()
    return user


async def _set_sharing(client: httpx.AsyncClient, on: bool) -> httpx.Response:
    return await client.put(
        "/gateway/skills/sharing-setting", json={"members_can_share_skills": on}
    )


async def _all(client: httpx.AsyncClient) -> list[str]:
    listed: list[dict[str, Any]] = (
        await client.get("/gateway/skills", params={"scope": "all"})
    ).json()
    return [row["id"] for row in listed]


async def _on_agent(client: httpx.AsyncClient, agent_id: str) -> list[str]:
    rows: list[dict[str, Any]] = (
        await client.get(f"/gateway/agents/{agent_id}/skills")
    ).json()
    return [row["id"] for row in rows]


async def _row_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[int, int]:
    async with session_factory() as session:
        skills = await session.scalar(select(func.count()).select_from(Skill))
        attached = await session.scalar(
            select(func.count()).select_from(agent_user_skills)
        )
        return int(skills or 0), int(attached or 0)


async def test_sharing_off_leaves_each_person_their_own_skills_and_on_restores_the_rest(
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
        withdrawn = (await _create(client, "checklist"))["id"]
        assert (await _share(client, withdrawn)).status_code == 200
        private = (await _create(client, "drafts"))["id"]

        who[0] = grace
        own = (await _create(client, "runbook"))["id"]
        for skill_id in (shared, withdrawn, own):
            assert (await _attach(client, grace_bot.id, skill_id)).status_code == 201
        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{withdrawn}/unshare")
        ).status_code == 200
        who[0] = grace
        [kept] = [
            s for s in await _on_agent(client, grace_bot.id) if s not in (shared, own)
        ]
        before = sorted(await _on_agent(client, grace_bot.id))
        counts = await _row_counts(session_factory)

        # Only an admin turns it off.
        assert _answer(await _set_sharing(client, False)) == (
            403,
            {"detail": "Workspace admin access required"},
        )
        impact = {"impact": "true"}
        setting = "/gateway/skills/sharing-setting"
        # How many agents it would affect is the admin's to know.
        assert (await client.get(setting, params=impact)).json() == {
            "members_can_share_skills": True,
            "agents_affected": None,
        }
        who[0] = admin
        assert (await client.get(setting, params=impact)).json() == {
            "members_can_share_skills": True,
            "agents_affected": 1,
        }
        turned = await _set_sharing(client, False)
        assert turned.json() == {"members_can_share_skills": False}
        assert (await client.get(setting)).json() == {
            "members_can_share_skills": False,
            "agents_affected": None,
        }

        # Grace has her own skill, and nothing of Ada's: not the shared one,
        # and not the copy she kept of the other.
        who[0] = grace
        assert await _all(client) == [own]
        assert await _on_agent(client, grace_bot.id) == [own]
        for skill_id in (shared, kept):
            assert (
                _answer(await client.get(f"/gateway/skills/{skill_id}")) == _NOT_FOUND
            )
            assert _answer(await _duplicate(client, skill_id)) == _NOT_FOUND
        assert _answer(await _attach(client, grace_bot.id, shared)) == _NOT_FOUND
        # The hidden list is an admin's.
        assert (
            await client.get("/gateway/skills", params={"scope": "hidden"})
        ).status_code == 403

        # Ada's own skills are untouched, and she can't share another.
        who[0] = ada
        assert sorted(await _all(client)) == sorted([shared, withdrawn, private])
        assert _answer(await _share(client, private)) == (403, {"detail": _OFF})

        # An admin sees what the switch hides, to remove it, and that is all:
        # never a private skill, never someone's kept copy, and nothing it
        # could attach or copy.
        who[0] = admin
        hidden = (
            await client.get("/gateway/skills", params={"scope": "hidden"})
        ).json()
        assert [
            (row["id"], row["hidden_by_sharing_off"], row["can_edit"]) for row in hidden
        ] == [(shared, True, False)]
        page = await client.get(f"/gateway/skills/{shared}")
        assert (page.status_code, page.json()["hidden_by_sharing_off"]) == (200, True)
        admin_bot = await _make_agent(session_factory, admin)
        assert _answer(await _attach(client, admin_bot, shared)) == _NOT_FOUND
        assert _answer(await _duplicate(client, shared)) == _NOT_FOUND
        assert _answer(await client.get(f"/gateway/skills/{kept}")) == _NOT_FOUND
        assert await _all(client) == []

        # Nothing was deleted, and on puts every row back where it was.
        assert await _row_counts(session_factory) == counts
        assert (await _set_sharing(client, True)).status_code == 200
        assert (
            await client.get("/gateway/skills", params={"scope": "hidden"})
        ).json() == []
        who[0] = grace
        assert sorted(await _on_agent(client, grace_bot.id)) == before
        assert shared in await _all(client)


async def _make_agent(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> str:
    async with session_factory() as session:
        agent = await add_agent(session, name=f"{owner.name}-bot", owner_id=owner.id)
        await session.commit()
        return agent.id


async def test_the_switch_is_audited_once_per_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await add_agent(session, name="grace-own-only", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        shared = (await _create(client))["id"]
        assert (await _share(client, shared)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, shared)).status_code == 201

        who[0] = admin
        for on in (False, False, True, True):
            assert (await _set_sharing(client, on)).status_code == 200

    async with session_factory() as session:
        events = (
            await session.execute(
                select(AuditEvent.action, AuditEvent.details)
                .where(AuditEvent.action.like("skill_sharing.%"))
                .order_by(AuditEvent.occurred_at.asc(), AuditEvent.id.asc())
            )
        ).all()
    # A second "off" changes nothing, and is not recorded. Only the one agent
    # with a hidden skill is re-synced each way.
    assert [(action, details) for action, details in events] == [
        ("skill_sharing.disabled", {"agents_resynced": 1}),
        ("skill_sharing.enabled", {"agents_resynced": 1}),
    ]


async def test_hidden_skills_still_count_for_the_limit_and_the_short_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Turning sharing back on must not leave an agent over its limit, or with
    two skills of one name."""
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        from_ada = (await _create(client))["id"]
        assert (await _share(client, from_ada)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, from_ada)).status_code == 201
        same_name = (await _create(client))["id"]
        runbook = (await _create(client, "runbook"))["id"]
        who[0] = admin
        assert (await _set_sharing(client, False)).status_code == 200

        who[0] = grace
        assert _answer(await _attach(client, grace_bot.id, same_name)) == (
            409,
            {"detail": "This agent already has a skill called 'postmortem'."},
        )
        set_skill_limits(SkillLimits(max_skills_per_agent=1))
        try:
            full = await _attach(client, grace_bot.id, runbook)
        finally:
            set_skill_limits(SkillLimits())
        assert full.status_code == 422, full.text
        assert "at most 1 skill total" in full.json()["detail"]


async def test_with_sharing_off_a_transfer_keeps_a_shared_skill_and_on_shows_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await _admin(session, "admin")
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        bob = await _member(session, "bob")
        grace_bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        await session.commit()

    who = [ada]
    async with _gateway_client(session_factory, user_ref=who) as client:
        shared = (await _create(client))["id"]
        assert (await _share(client, shared)).status_code == 200
        who[0] = grace
        assert (await _attach(client, grace_bot.id, shared)).status_code == 201
        who[0] = admin
        assert (await _set_sharing(client, False)).status_code == 200

        async with session_factory() as session:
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

        who[0] = bob
        assert await _on_agent(client, grace_bot.id) == []
        who[0] = admin
        assert (await _set_sharing(client, True)).status_code == 200
        who[0] = bob
        assert await _on_agent(client, grace_bot.id) == [shared]


async def test_with_sharing_off_an_unshare_still_keeps_copies_and_on_shows_them(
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
        who[0] = grace
        assert (await _attach(client, grace_bot.id, shared)).status_code == 201
        who[0] = admin
        assert (await _set_sharing(client, False)).status_code == 200

        who[0] = ada
        assert (
            await client.post(f"/gateway/skills/{shared}/unshare")
        ).status_code == 200
        who[0] = grace
        assert await _on_agent(client, grace_bot.id) == []

        who[0] = admin
        assert (await _set_sharing(client, True)).status_code == 200
        who[0] = grace
        [kept] = (await client.get(f"/gateway/agents/{grace_bot.id}/skills")).json()
        assert (kept["kept"]["reason"], kept["owner_id"]) == ("unshared", grace.id)
