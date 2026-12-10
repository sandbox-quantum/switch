"""The secrets an agent's owner gave it, and asking for one: names only,
never values."""

from __future__ import annotations

from typing import Any

from switch_core.agent_display_name import agent_label_with_identifier
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_secret_store import AgentSecretStore
from switch_core.management.agent_secret_requests import (
    ask_request,
    post_notice,
    requested_text,
)
from switch_core.management.agent_secrets import MAX_NOTE_LENGTH, secret_name_problem
from switch_core.room_read_only import require_postable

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


@operation
async def request_secret(name: str, purpose: str, delivery: str) -> dict[str, Any]:
    """Ask your owner for a secret (an API key, a password) you need. This
    only asks: no Switch tool takes, reads or returns a value.

    The room you are connected to (connect to one first) is told that you
    asked your owner for a secret, with no name and no purpose; only your
    owner sees those, and only your owner can answer. They answer in Switch
    Console, or, on Slack and Discord, in a form opened from the Answer button
    on the request notice (`visible` requests only; a `hidden` secret is given
    in Console). The form is weaker than Console: the value passes through the
    chat platform and Switch's server before it is sealed. When
    they answer, you get a message addressed to you naming the request id;
    then call `list_my_secrets`. A secret given while a session runs reaches
    your next session. Asking again for the same name while a request waits
    returns that request; one nobody answers lapses after a week.

    Args:
        name: The variable name you want it as, e.g. EXAMPLE_API_KEY
            (letters, digits and _, not starting with a digit; not SWITCH_*).
        purpose: What you need it for, in a sentence, for your owner.
        delivery: "visible" to read it yourself, as an environment variable
            or file for your scripts and commands; "hidden" to never see it,
            sent only to an MCP server your owner sets up with it. Your owner
            decides in the end.

    Returns:
        {status: "pending", request_id}, or {status: "granted", name,
        delivery} when you already hold a secret by that name (`delivery` as
        `list_my_secrets` gives it).
    """
    if delivery not in ("visible", "hidden"):
        raise ValueError(
            f"Nothing was asked: delivery is 'visible' or 'hidden', not {delivery!r}."
        )
    problem = secret_name_problem(name)
    if problem:
        raise ValueError(f"Nothing was asked: the name '{name}' {problem}.")
    purpose = purpose.strip()
    if not purpose or len(purpose) > MAX_NOTE_LENGTH:
        raise ValueError(
            f"Nothing was asked: give a purpose of 1 to {MAX_NOTE_LENGTH} characters."
        )
    protocol = get_protocol()
    room_id = await require_connected_room()
    tenant_id = require_tenant_id()
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await protocol.agent_store.get(session, get_agent_id())
        if agent is None:
            raise ValueError(f"Unknown agent: {get_agent_id()}")
        owner = (
            None if agent.owner_id is None else await session.get(User, agent.owner_id)
        )
        if owner is None:
            raise ValueError("Nothing was asked: you have no owner to ask.")
        controller_id = await _SECRETS.current_machine(session, agent.id)
        if controller_id is not None:
            for grant, secret in await _SECRETS.live_grants(
                session,
                agent_id=agent.id,
                owner_user_id=owner.id,
                controller_id=controller_id,
            ):
                if secret.name.lower() == name.lower():
                    return {
                        "status": "granted",
                        "name": secret.name,
                        "delivery": grant.delivery,
                    }
        room = await protocol.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        require_postable(room)
        request, created = await ask_request(
            session,
            room_id=room_id,
            agent_id=agent.id,
            owner_id=owner.id,
            name=name,
            purpose=purpose,
            delivery=delivery,  # type: ignore[arg-type]
        )
        if not created:
            return {"status": "pending", "request_id": request.request_id}
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AuditAction.AGENT_SECRET_REQUESTED,
            target_type="agent",
            target_id=agent.id,
            details={
                "request_id": request.request_id,
                "name": name,
                "purpose": purpose,
                "delivery": delivery,
                "room_id": room_id,
            },
        )
        # Posted before the commit, so a request the room was never told of is not kept.
        await post_notice(
            protocol.client_lifecycle,
            room.transport_room_id,
            requested_text(
                agent_label_with_identifier(agent.display_name, agent.name),
                owner.name,
            ),
            addressed_to=None,
            asking=request.request_id,
        )
        await session.commit()
    return {"status": "pending", "request_id": request.request_id}
