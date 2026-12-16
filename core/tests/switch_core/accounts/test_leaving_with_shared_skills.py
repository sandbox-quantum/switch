"""Someone who shares skills leaves: removed from the workspace, or their
account deleted.

Other people's agents that use one of their skills keep a copy and carry on
as they were. Nothing of theirs stays shared, since nobody is left who could
change it.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skill_delivery
from switch_core.accounts.deletion import Workspace
from switch_core.db.models import TENANT_ZERO_ID, Agent, Skill, TenantMember, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillSummary,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
    get_skill,
    list_agent_skills,
    share_skill,
    update_skill,
)
from tests.switch_core.accounts.test_account_deletion import (
    _agent,
    _deletion,
    _member,
    _user,
)
from tests.switch_core.gateway.test_tenant_api_routes import (
    TENANT_A,
    _app,
    _client,
    _make_member,
    _make_tenant,
    _token,
)

_STORE = SkillStore()
_AGENTS = AgentStore()


async def _shared(session: AsyncSession, owner: User, slug: str) -> str:
    skill = await create_skill(
        SkillCreateRequest(slug=slug, content="# Steps\n"), owner, session, _STORE
    )
    await share_skill(skill.id, owner, session, _STORE)
    return skill.id


async def _attach(
    session: AsyncSession, agent: Agent, skill_id: str, user: User
) -> None:
    await attach_skill_to_agent(agent.id, skill_id, user, session, _AGENTS, _STORE)


async def _on_agent(session: AsyncSession, agent: Agent, user: User) -> SkillSummary:
    [skill] = await list_agent_skills(agent.id, user, session, _AGENTS, _STORE)
    return skill


async def _delivered(session: AsyncSession, agent: Agent) -> dict[str, str]:
    """Each skill the agent is sent, by short name, without the header
    delivery writes for a skill someone else wrote: the text it pins."""
    bundles = await _STORE.list_bundles_for_agents(session, [agent.id], sharing_on=True)
    return {b.skill.slug: _body(b.content) for b in bundles.get(agent.id, [])}


def _body(content: str) -> str:
    if not content.startswith("---\n"):
        return content
    return content.split("\n---\n", 1)[1].lstrip("\n")


async def test_a_removed_members_skill_stops_being_shared_and_its_users_keep_a_copy(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _make_tenant(session_factory, TENANT_A)
    admin_id = await _make_member(
        session_factory, name="remover", tenant_id=TENANT_A, role="admin"
    )
    ada_id = await _make_member(
        session_factory, name="ada", tenant_id=TENANT_A, role="member"
    )
    grace_id = await _make_member(
        session_factory, name="grace", tenant_id=TENANT_A, role="member"
    )
    async with tenant_session(session_factory, TENANT_A) as session:
        ada = await session.get_one(User, ada_id)
        grace = await session.get_one(User, grace_id)
        grace_bot = await _agent(session, TENANT_A, grace, "grace-bot")
        await session.commit()
        skill_id = await _shared(session, ada, "postmortem")
        await _attach(session, grace_bot, skill_id, grace)
        running = await _delivered(session, grace_bot)

    token = _token(admin_id, "remover@example.invalid", TENANT_A)
    async with _client(_app(session_factory), token) as client:
        removed = await client.delete(f"/tenants/{TENANT_A}/members/{ada_id}")
    assert removed.status_code == 200, removed.text

    async with tenant_session(session_factory, TENANT_A) as session:
        kept = await _on_agent(session, grace_bot, grace)
        assert kept.id != skill_id
        assert kept.kept is not None
        assert (kept.kept.reason, kept.kept.owner_name) == ("owner_left", "ada")
        assert kept.kept.owner_in_workspace is False

        # Back in the workspace, the skill is still hers, and private: what
        # she changes now reaches nobody else.
        session.add(TenantMember(tenant_id=TENANT_A, user_id=ada_id, role="member"))
        await session.commit()
        assert (await get_skill(skill_id, ada, session, _STORE)).read_visibility == (
            "private"
        )
        await update_skill(
            skill_id, SkillUpdateRequest(content="# New steps\n"), ada, session, _STORE
        )
        assert await _delivered(session, grace_bot) == running
        with pytest.raises(HTTPException) as refused:
            await _attach(session, grace_bot, skill_id, grace)
        assert refused.value.status_code == 404


class _Machines:
    """Records what the machines that run agents would be told."""

    def __init__(self) -> None:
        self.restarted: list[list[str]] = []
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        self.restarted.append(agent_ids)
        return dict.fromkeys(agent_ids, 1)

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        self.nudged.append(revisions)


async def test_a_deleted_accounts_skills_leave_their_users_a_copy(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machines = _Machines()
    monkeypatch.setattr(skill_delivery, "_notifier", machines)
    deletion, _protocol, _rooms = _deletion(session_factory)
    async with session_factory() as session:
        ada = await _user(session, "ada")
        grace = await _user(session, "grace")
        await _member(session, TENANT_ZERO_ID, ada, "member")
        await _member(session, TENANT_ZERO_ID, grace, "member")
        grace_bot = await _agent(session, TENANT_ZERO_ID, grace, "grace-bot")
        other_bot = await _agent(session, TENANT_ZERO_ID, grace, "grace-other")
        await session.commit()
        postmortem = await _shared(session, ada, "postmortem")
        await _attach(session, grace_bot, postmortem, grace)
        # Grace has a skill of her own called "checklist", so her copy of
        # Ada's needs another name, and the agent using it a restart.
        checklist = await _shared(session, ada, "checklist")
        await _attach(session, other_bot, checklist, grace)
        await create_skill(
            SkillCreateRequest(slug="checklist", content="# Mine\n"),
            grace,
            session,
            _STORE,
        )
        running = await _delivered(session, grace_bot)
        renamed = (await _delivered(session, other_bot))["checklist"]
        machines.restarted.clear()
        machines.nudged.clear()

        workspaces = [Workspace(TENANT_ZERO_ID, "Default", "member")]
        assert await deletion.refusal(session, ada, workspaces) is None
        await deletion.delete(session, ada, workspaces, actor_id=ada.id)

    async with session_factory() as session:
        kept = await _on_agent(session, grace_bot, grace)
        assert kept.kept is not None
        assert (kept.slug, kept.kept.reason) == ("postmortem", "deleted")
        # The copy outlives the account: its owner reads as a former member.
        assert (kept.kept.owner_name, kept.kept.owner_in_workspace) == (None, False)
        assert await _delivered(session, grace_bot) == running
        assert await _delivered(session, other_bot) == {"checklist-2": renamed}
        gone = await session.scalars(
            select(Skill.id).where(Skill.id.in_([postmortem, checklist]))
        )
        assert gone.all() == []
    assert machines.restarted == [[other_bot.id]]
    assert machines.nudged == [{other_bot.id: 1}]
