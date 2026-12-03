"""The account that owns agents added with the old shared registration token.

Agents used to be registrable with ``AGENT_REGISTRATION_TOKEN``, a key shared
by everyone who needed to bring an agent up against a deployment. Those agents
were owned by one synthetic, non-admin account (:data:`BOOTSTRAP_OWNER_EMAIL`)
rather than by whoever held the token. Nothing registers agents that way any
more, but the account and the agents it owns can still be in the database, and
it still owns agents for people with nothing in common: it must never make
them each other's owner's agents, nor be given an admin role through which
every one of them would act.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Agent, User

BOOTSTRAP_OWNER_EMAIL = "agent-bootstrap@switch.local"

# Written to the account's metadata when it was created, or by the seeding of
# the shared key it served. An account at the address without either was put
# there by something else, and is a person.
BOOTSTRAP_OWNER_MARKER_META_KEY = "agent_bootstrap_owner"
BOOTSTRAP_LAST_SEEDED_HASH_META_KEY = "agent_bootstrap_key_last_hash"


SERVICE_ACCOUNT_ADMIN_REFUSAL = (
    "Agents added with the shared registration token act with this account's "
    "role, so it can't be made an admin."
)
"""Why the bootstrap owner is never made a workspace or organization admin.
The agents it owns act for nobody (`acting_owner_id`), so its role reaches
none of them through the acting identity; it stays a non-admin so that no
path reading an agent's owner of record, the gateway's included, finds an
admin behind every agent added with the shared token."""


def is_bootstrap_owner(owner: User) -> bool:
    """Whether `owner` is the account agents added with the shared
    registration token are owned by: a service account, not a person."""
    meta = owner.metadata_ or {}
    if meta.get(BOOTSTRAP_OWNER_MARKER_META_KEY):
        return True
    return BOOTSTRAP_LAST_SEEDED_HASH_META_KEY in meta


async def acting_owner_id(session: AsyncSession, agent: Agent) -> str | None:
    """The person `agent` acts for: its owner, or None when that is the
    bootstrap owner. That account owns agents for people with nothing in
    common, so it never makes them each other's owner's agents, nor lets one
    reach the rooms, agents or resources of another."""
    if agent.owner_id is None:
        return None
    owner = await session.get(User, agent.owner_id)
    if owner is not None and is_bootstrap_owner(owner):
        return None
    return agent.owner_id
