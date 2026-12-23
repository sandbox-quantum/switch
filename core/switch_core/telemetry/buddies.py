"""Which agents are someone's switch-buddy, for the buddy events.

switch-buddy is each person's own assistant, made from the official
switch-buddy template, and the way into Switch for a new person. Its events
(`buddy_created`, `buddy_message_sent`, `buddy_replied`, and `room_created` and
`agent_registered` with `created_by_buddy`) are reported as its owner's, whoever's request or agent
caused them, so that a person's way from meeting it to using Switch through
it is one funnel in Amplitude.

An agent is a buddy when the template install that created it is
switch-buddy's (`template_installs`). Nothing else marks one: a buddy renamed
is still a buddy, and an agent someone named `switch-buddy` by hand is not.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Agent, TemplateInstall, TemplateInstallResource
from switch_core.official_templates import OFFICIAL_PREFIX
from switch_core.providers.registry import agent_providers
from switch_core.telemetry.attribution import (
    Attribution,
    credited_to,
)
from switch_core.telemetry.catalogue import KNOWN_RUNTIMES

BUDDY_TEMPLATE_ID = f"{OFFICIAL_PREFIX}switch-buddy"
# The template's key for the buddy among what it creates.
BUDDY_KEY = "buddy"


@dataclass(frozen=True)
class Buddy:
    # Its owner, or None for a buddy whose owner has gone.
    owner: str | None


def _buddies_query(tenant_id: str) -> Select[tuple[str, str, str | None]]:
    return (
        select(Agent.id, Agent.client_id, Agent.owner_id)
        .join(
            TemplateInstallResource,
            (TemplateInstallResource.agent_id == Agent.id)
            & (TemplateInstallResource.tenant_id == Agent.tenant_id),
        )
        .join(
            TemplateInstall,
            (TemplateInstall.id == TemplateInstallResource.install_id)
            & (TemplateInstall.tenant_id == TemplateInstallResource.tenant_id),
        )
        .where(
            Agent.tenant_id == tenant_id,
            TemplateInstall.template_id == BUDDY_TEMPLATE_ID,
        )
    )


async def find_buddy(
    session: AsyncSession, tenant_id: str, agent_id: str
) -> Buddy | None:
    """`agent_id` as someone's switch-buddy, or None when it is not one."""
    row = (
        await session.execute(_buddies_query(tenant_id).where(Agent.id == agent_id))
    ).first()
    return None if row is None else Buddy(owner=row.owner_id)


@dataclass(frozen=True)
class PersonsBuddy:
    agent_id: str
    name: str


async def buddy_of(
    session: AsyncSession, tenant_id: str, owner_id: str
) -> PersonsBuddy | None:
    """`owner_id`'s switch-buddy in `tenant_id`, the first one made when they
    have several, or None when they have none."""
    row = (
        await session.execute(
            select(Agent.id, Agent.name)
            .join(
                TemplateInstallResource,
                (TemplateInstallResource.agent_id == Agent.id)
                & (TemplateInstallResource.tenant_id == Agent.tenant_id),
            )
            .join(
                TemplateInstall,
                (TemplateInstall.id == TemplateInstallResource.install_id)
                & (TemplateInstall.tenant_id == TemplateInstallResource.tenant_id),
            )
            .where(
                Agent.tenant_id == tenant_id,
                Agent.owner_id == owner_id,
                TemplateInstall.template_id == BUDDY_TEMPLATE_ID,
            )
            .order_by(Agent.created_at, Agent.id)
            .limit(1)
        )
    ).first()
    return None if row is None else PersonsBuddy(agent_id=row.id, name=row.name)


async def buddies_by_client(session: AsyncSession, tenant_id: str) -> dict[str, Buddy]:
    """Every switch-buddy of the tenant, by its client id."""
    rows = (await session.execute(_buddies_query(tenant_id))).all()
    return {row.client_id: Buddy(owner=row.owner_id) for row in rows}


def as_owners(owner: str | None) -> Attribution:
    """An event about `owner`'s buddy, reported as theirs, through whatever
    this task came through: on their behalf unless the request is theirs (a
    room or an agent the buddy made, rather than one they ran the template
    for themselves)."""
    return credited_to(owner)


def known_agent_type_of_provider(provider: str) -> str:
    """A provider id as `known_agent_type` reports it."""
    for each in agent_providers():
        if each.id == provider:
            return (
                each.known_agent_type
                if each.known_agent_type in KNOWN_RUNTIMES
                else "other"
            )
    return "other"
