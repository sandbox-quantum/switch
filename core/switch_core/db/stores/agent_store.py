from collections.abc import Collection

from sqlalchemy import delete, func, literal, or_, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    Agent,
    LegacySkill,
    Model,
    Tool,
    agent_skills,
    require_tenant_id,
    room_agents,
    room_skills,
)
from switch_core.db.stores.skill_store import SkillStore


class AgentStore:
    # ── Agent CRUD ────────────────────────────────────────────────────────────

    async def lock_name(self, session: AsyncSession, name: str) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"agent-name:{require_tenant_id()}:{name}"},
        )

    async def create(self, session: AsyncSession, agent: Agent) -> None:
        session.add(agent)
        await session.flush()

    async def get(self, session: AsyncSession, agent_id: str) -> Agent | None:
        return await session.get(Agent, agent_id)

    async def get_many(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> list[Agent]:
        """`get` for many agents in one query; an id with no agent is left out.
        The ids go as one array, as in every list of ids here that grows with
        a workspace: one bind parameter each stops at 32,767 (`id_lists`)."""
        if not agent_ids:
            return []
        result = await session.execute(select(Agent).where(any_of(Agent.id, agent_ids)))
        return list(result.scalars().all())

    async def get_by_name(self, session: AsyncSession, name: str) -> Agent | None:
        """Resolve an agent by name within the bound tenant.

        Scoped explicitly rather than left to row-level security: `name` is
        unique per tenant (`uq_agents_tenant_name`), not globally, so the
        moment a second tenant has an agent of the same name, an unfiltered
        read here matches both rows and raises `MultipleResultsFound` out of
        every caller that resolves an agent by name — mention routing,
        registration, and the gateway's agent lookup among them.
        """
        result = await session.execute(
            select(Agent).where(
                Agent.tenant_id == require_tenant_id(), Agent.name == name
            )
        )
        return result.scalar_one_or_none()

    async def get_by_name_insensitive(
        self, session: AsyncSession, name: str
    ) -> Agent | None:
        """Resolve an agent by name, case-insensitively, within the bound tenant.

        Mirrors how `@name` mentions are matched (case-insensitive), so a tagged
        token resolves to the same agent the router would address. Scoped for
        the same reason as `get_by_name`.
        """
        result = await session.execute(
            select(Agent).where(
                Agent.tenant_id == require_tenant_id(),
                func.lower(Agent.name) == name.lower(),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_client_id(
        self, session: AsyncSession, client_id: str
    ) -> Agent | None:
        result = await session.execute(
            select(Agent).where(Agent.client_id == client_id)
        )
        return result.scalar_one_or_none()

    async def get_by_client_ids(
        self, session: AsyncSession, client_ids: list[str]
    ) -> list[Agent]:
        """`get_by_client_id` for many clients in one query. Core reads every
        agent client of a workspace this way as it starts, so the ids go as
        one array: with one bind parameter each, a workspace of more than
        32,767 clients failed the read and Core never came up."""
        if not client_ids:
            return []
        result = await session.execute(
            select(Agent).where(any_of(Agent.client_id, client_ids))
        )
        return list(result.scalars().all())

    async def get_by_api_key_id(
        self, session: AsyncSession, api_key_id: str
    ) -> Agent | None:
        result = await session.execute(
            select(Agent).where(Agent.api_key_id == api_key_id)
        )
        return result.scalar_one_or_none()

    async def get_by_oauth_client_id(
        self, session: AsyncSession, oauth_client_id: str
    ) -> Agent | None:
        result = await session.execute(
            select(Agent).where(Agent.oauth_client_id == oauth_client_id)
        )
        return result.scalar_one_or_none()

    async def get_by_names(
        self, session: AsyncSession, names: list[str]
    ) -> list[Agent]:
        result = await session.execute(
            select(Agent).where(
                Agent.tenant_id == require_tenant_id(), Agent.name.in_(names)
            )
        )
        return list(result.scalars().all())

    async def get_in_tenant(self, session: AsyncSession, tenant_id: str) -> list[Agent]:
        """Every agent in one tenant, by name."""
        result = await session.execute(
            select(Agent).where(Agent.tenant_id == tenant_id).order_by(Agent.name)
        )
        return list(result.scalars().all())

    async def get_all(self, session: AsyncSession) -> list[Agent]:
        result = await session.execute(
            select(Agent).where(Agent.tenant_id == require_tenant_id())
        )
        return list(result.scalars().all())

    async def page(
        self, session: AsyncSession, *, after: tuple[str, str] | None, limit: int
    ) -> list[Agent]:
        """`get_all` by name, past `after` (an agent's name and id): `limit`
        agents and one more, so the caller knows whether a page follows."""
        stmt = select(Agent).where(Agent.tenant_id == require_tenant_id())
        if after is not None:
            stmt = stmt.where(
                tuple_(Agent.name, Agent.id)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        result = await session.execute(
            stmt.order_by(Agent.name, Agent.id).limit(limit + 1)
        )
        return list(result.scalars().all())

    async def count(self, session: AsyncSession) -> int:
        """How many agents the bound tenant has, children included, as
        `get_all` lists them."""
        return (
            await session.scalar(
                select(func.count())
                .select_from(Agent)
                .where(Agent.tenant_id == require_tenant_id())
            )
        ) or 0

    async def count_owned_by(self, session: AsyncSession, owner_id: str) -> int:
        """How many agents `owner_id` owns in the bound tenant, children
        included: a member's agents, as their agent list shows them."""
        return (
            await session.scalar(
                select(func.count())
                .select_from(Agent)
                .where(
                    Agent.tenant_id == require_tenant_id(), Agent.owner_id == owner_id
                )
            )
        ) or 0

    async def holders_of_keys(
        self, session: AsyncSession, key_ids: Collection[str]
    ) -> dict[str, Agent]:
        """The agent whose row points at each of `key_ids`, by key id, whatever
        the key's type: an agent's own key, which it signs in with, or one
        retired while the agent stays. Either goes with its agent, and deleting
        it first would fail on the row's reference."""
        if not key_ids:
            return {}
        agents = await session.scalars(
            select(Agent).where(Agent.api_key_id.in_(list(key_ids)))
        )
        return {agent.api_key_id: agent for agent in agents}

    async def get_by_owner(self, session: AsyncSession, owner_id: str) -> list[Agent]:
        """Every agent `owner_id` owns in the bound tenant.

        Backs member removal: an owner's agents authenticate with a key that
        carries the same `user_id`, so this is what a removal cascade walks
        to find them.
        """
        result = await session.execute(
            select(Agent).where(
                Agent.tenant_id == require_tenant_id(), Agent.owner_id == owner_id
            )
        )
        return list(result.scalars().all())

    async def get_children(
        self, session: AsyncSession, parent_agent_ids: list[str]
    ) -> list[Agent]:
        """Return all agents whose `parent_agent_id` is in `parent_agent_ids`.

        Used to cascade an agent's subagents (e.g. Claude Code subagents) into
        a room. Returns an empty list when `parent_agent_ids` is empty.
        """
        if not parent_agent_ids:
            return []
        result = await session.execute(
            select(Agent).where(any_of(Agent.parent_agent_id, parent_agent_ids))
        )
        return list(result.scalars().all())

    async def update(
        self,
        session: AsyncSession,
        agent_id: str,
        **kwargs: object,
    ) -> None:
        agent = await session.get(Agent, agent_id)
        if agent is None:
            raise ValueError(f"Agent not found: {agent_id}")
        for key, value in kwargs.items():
            setattr(agent, key, value)
        await session.flush()

    async def delete(self, session: AsyncSession, agent_id: str) -> None:
        """Delete an agent and the rows that belong to it alone.

        Not the agent's client, and not that client's room memberships:
        `ClientStore.delete` owns both, and `delete_agent` calls it in this
        same transaction.
        """
        # Locked first, for the reason `ClientStore.delete` locks the client:
        # a room membership being added waits on it, so none lands between
        # clearing `room_agents` and deleting the row.
        agent = await session.get(Agent, agent_id, with_for_update=True)
        if not agent:
            return
        owned_skills = select(LegacySkill.id).where(
            LegacySkill.owner_agent_id == agent_id, LegacySkill.visibility == "private"
        )
        await session.execute(
            delete(agent_skills).where(
                or_(
                    agent_skills.c.agent_id == agent_id,
                    agent_skills.c.skill_id.in_(owned_skills),
                )
            )
        )
        await session.execute(
            delete(room_skills).where(room_skills.c.skill_id.in_(owned_skills))
        )
        await session.execute(
            delete(LegacySkill).where(LegacySkill.id.in_(owned_skills))
        )
        await session.execute(
            update(LegacySkill)
            .where(LegacySkill.owner_agent_id == agent_id)
            .values(owner_agent_id=None)
        )
        await SkillStore().detach_all_from_agent(session, agent_id)
        await session.execute(delete(Tool).where(Tool.agent_id == agent_id))
        await session.execute(delete(Model).where(Model.agent_id == agent_id))
        rooms = await session.execute(
            delete(room_agents)
            .where(room_agents.c.agent_id == agent_id)
            .returning(room_agents.c.room_id)
        )
        room_ids = set(rooms.scalars().all())
        await session.delete(agent)
        await session.flush()
        # An owner who took part in a room only through this agent has left
        # it: their private skills there come off.
        from switch_core.db.stores.room_store import RoomStore

        await RoomStore().drop_private_skills_of_absent_owners(session, room_ids)

    # ── Tool CRUD ─────────────────────────────────────────────────────────────

    async def add_tool(self, session: AsyncSession, tool: Tool) -> None:
        session.add(tool)
        await session.flush()

    async def get_tools(self, session: AsyncSession, agent_id: str) -> list[Tool]:
        result = await session.execute(select(Tool).where(Tool.agent_id == agent_id))
        return list(result.scalars().all())

    async def tool_counts(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> dict[str, int]:
        """How many tools each agent has, in one query. An agent with none
        has no key."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(Tool.agent_id, func.count())
            .where(any_of(Tool.agent_id, agent_ids))
            .group_by(Tool.agent_id)
        )
        return {agent_id: count for agent_id, count in result.all()}

    async def get_tool(self, session: AsyncSession, tool_id: str) -> Tool | None:
        return await session.get(Tool, tool_id)

    async def remove_tool(self, session: AsyncSession, tool_id: str) -> None:
        tool = await session.get(Tool, tool_id)
        if tool:
            await session.delete(tool)
            await session.flush()

    # ── Model CRUD ────────────────────────────────────────────────────────────

    async def add_model(self, session: AsyncSession, model: Model) -> None:
        session.add(model)
        await session.flush()

    async def get_models(self, session: AsyncSession, agent_id: str) -> list[Model]:
        result = await session.execute(select(Model).where(Model.agent_id == agent_id))
        return list(result.scalars().all())

    async def models_by_agent(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> dict[str, list[Model]]:
        """All advertised models for each agent in `agent_ids`, in one query.
        An agent with none has no key."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(Model).where(any_of(Model.agent_id, agent_ids))
        )
        grouped: dict[str, list[Model]] = {}
        for model in result.scalars().all():
            grouped.setdefault(model.agent_id, []).append(model)
        return grouped

    async def model_counts(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> dict[str, int]:
        """How many models each agent has, in one query. An agent with none
        has no key."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(Model.agent_id, func.count())
            .where(any_of(Model.agent_id, agent_ids))
            .group_by(Model.agent_id)
        )
        return {agent_id: count for agent_id, count in result.all()}

    async def get_model(self, session: AsyncSession, model_id: str) -> Model | None:
        return await session.get(Model, model_id)

    async def remove_model(self, session: AsyncSession, model_id: str) -> None:
        model = await session.get(Model, model_id)
        if model:
            await session.delete(model)
            await session.flush()
