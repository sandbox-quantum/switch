"""The secrets an agent's owner gave it: names only, never values."""

from __future__ import annotations

from typing import Any

from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.db.models import require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_secret_store import AgentSecretStore

_SECRETS = AgentSecretStore()


@operation
async def list_my_secrets() -> dict[str, Any]:
    """List the secrets your owner gave you: each one's name, how it is
    delivered and when it expires. Never a value.

    Your owner adds a secret in Switch Console and gives it to you there;
    nothing here reads or sets one. Only secrets given to you on the machine
    that runs you now are listed, and an expired one is not.

    Each delivery mode:
    - "env": an environment variable of that name in sessions started after
      it was given.
    - "file": a file of that name, in a private folder for the session; the
      session is told its path.
    - "hidden": you never see the value. It is sent only to the MCP server
      your owner set up with it, whose tools you call as usual.

    Returns:
        {secrets: [{name, delivery, expires_at}]}. `expires_at` is ISO-8601,
        or null for a secret that does not expire.
    """
    protocol = get_protocol()
    async with tenant_session(protocol.session_factory, require_tenant_id()) as session:
        agent = await protocol.agent_store.get(session, get_agent_id())
        if agent is None:
            raise ValueError(f"Unknown agent: {get_agent_id()}")
        controller_id = await _SECRETS.current_machine(session, agent.id)
        if controller_id is None or agent.owner_id is None:
            return {"secrets": []}
        grants = await _SECRETS.live_grants(
            session,
            agent_id=agent.id,
            owner_user_id=agent.owner_id,
            controller_id=controller_id,
        )
    return {
        "secrets": [
            {
                "name": secret.name,
                "delivery": grant.delivery,
                "expires_at": None
                if secret.expires_at is None
                else secret.expires_at.isoformat(),
            }
            for grant, secret in grants
        ]
    }
