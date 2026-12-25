"""The secrets an agent's owner gave it, and asking for one: names only,
never values."""

from __future__ import annotations

from typing import Any

from switch_core.agent_display_name import agent_label_with_identifier
from switch_core.agent_secrets.requests import (
    ask_request,
    note_thread,
    post_notice,
    requested_text,
)
from switch_core.agent_secrets.schemas import (
    MAX_NOTE_LENGTH,
    SECRETS_OFF,
    secret_name_problem,
)
from switch_core.approver_mention import approver_in
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.bridges.agent.turn_asker import turn_thread
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_secret_store import AgentSecretStore
from switch_core.feature_flags import agent_secrets_enabled
from switch_core.room_read_only import require_postable

_SECRETS = AgentSecretStore()


def _require_agent_secrets_enabled(protocol: Any) -> None:
    if not agent_secrets_enabled(protocol.config.feature_flags):
        raise ValueError(SECRETS_OFF)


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
    You use the value in your own code and commands; never post, print or
    copy it.

    Returns:
        {secrets: [{name, delivery, expires_at}]}. `expires_at` is ISO-8601,
        or null for a secret that does not expire.
    """
    protocol = get_protocol()
    _require_agent_secrets_enabled(protocol)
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
async def request_secret(name: str, purpose: str) -> dict[str, Any]:
    """Ask your owner for a secret (an API key, a password) you need. This
    only asks: no Switch tool takes, reads or returns a value.

    The room you are connected to (connect to one first) is told that you
    asked your owner for a secret, with no name and no purpose; only your
    owner sees those, and only your owner can answer, in the chat itself: in
    Switch Console they get a form under the request notice, and on Slack and
    Discord the notice has an Answer button that opens one. Tell your owner to
    fill in that form, and never to paste the key into the chat.
    Switch makes it a file when the value has several lines, a key block or
    JSON, and an environment variable otherwise. The Slack
    and Discord form is weaker than Console: the value passes through the
    chat platform and Switch's server before it is sealed. When
    they answer, you get a message addressed to you naming the request id;
    then call `list_my_secrets`. A secret given while a session runs reaches
    it without a restart, as the file $SWITCH_SECRETS_DIR/<NAME> (one given
    as a variable is a variable only in later sessions); never ask your
    owner to !reset for it. Asking again for the same name while a request waits
    returns that request, and moves it to the room you ask in now, which is
    told of it; one nobody answers lapses after a week.

    Args:
        name: The variable name you want it as, e.g. EXAMPLE_API_KEY
            (letters, digits and _, not starting with a digit; not SWITCH_*).
        purpose: What you need it for, in a sentence, for your owner.

    Returns:
        {status: "pending", request_id, tell_owner}, where `tell_owner` is
        what to say to your owner, or {status: "granted", name, delivery}
        when you already hold a secret by that name (`delivery` as
        `list_my_secrets` gives it).
    """
    _require_agent_secrets_enabled(get_protocol())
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
        request, asked_here = await ask_request(
            session,
            room_id=room_id,
            agent_id=agent.id,
            owner_id=owner.id,
            name=name,
            purpose=purpose,
        )
        if not asked_here:
            return _pending(request.request_id)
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
                "room_id": room_id,
            },
        )
        thread_root_id = await turn_thread(session, agent, room_id)
        approver = await approver_in(
            session, owner.id, owner.name, room.bridge_id, room_id=room.id
        )
        body = requested_text(
            agent_label_with_identifier(agent.display_name, agent.name),
            approver.tagged,
        )
        # Posted before the commit, so a request the room was never told of is not kept.
        notice_id = await post_notice(
            protocol.client_lifecycle,
            room.transport_room_id,
            body,
            thread_root_id=thread_root_id,
            addressed_to=None,
            asking=request.request_id,
            state=request.state("asked"),
            extra_content=approver.content(body),
        )
        await note_thread(session, request, thread_root_id or notice_id)
        await session.commit()
    return _pending(request.request_id)


# What the agent says, so its owner answers in the form and pastes nothing.
TELL_OWNER = (
    "Ask your owner to fill in the request's form: press Answer under the "
    "notice in this chat where it has that button, or answer it in Switch "
    "Console. Ask them not to paste the key into the chat. You get it "
    "without a restart."
)


def _pending(request_id: str) -> dict[str, Any]:
    return {"status": "pending", "request_id": request_id, "tell_owner": TELL_OWNER}
