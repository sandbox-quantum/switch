"""Handing something a person owns to another member of the same workspace.

The current owner, or the operator, may hand an agent, room, package,
reference, reference type, library document or template to anyone who is a
member of the workspace now. Administering the workspace is not enough: that
would be taking someone else's things and giving them away. Everything else
about the thing stays as it was.

An agent carries more than an owner id, so it is refused where the owner id is
not the whole of what ties it to its owner, and the refusal says what to undo
first:

- service access (`service_grants`) is made with the owner's own connections,
  so keeping it would let the new owner's agent act with the previous owner's
  accounts;
- a managed agent runs on its owner's machine, with their provider sign-ins;
- an agent that may manage agents acts on its owner's machines;
- an agent with sub-agents, or a sub-agent, is one of a family registered
  together from one session;
- an agent that signs in with an OAuth client of its own holds a credential
  this module does not rotate.

What is left is the agent's API key, which its owner can reveal. It is
re-issued to the new owner, so a copy the previous owner holds stops working.
The agent's open connections authenticated with the old key, so their rows go
in the same transaction, and the caller ends them in every process once it has
committed (`AgentConnectionRegistry.agent_key_reissued`): the agent has to be
reconnected with the new key.

The thing's row is locked before anything is checked and held until the caller
commits, so two transfers of the same thing take turns, and the second is
judged on the owner the first left. The new owner's membership row is locked
too, as removing a member locks it (`gateway/tenants.py`), so a member being
removed cannot be handed an agent between the removal's check and its commit.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast, get_args

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from switch_core import room_policy
from switch_core.authz import Principal, can, can_manage, owns
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    ApiKey,
    Document,
    Package,
    Reference,
    ReferenceType,
    Room,
    ServiceGrant,
    Template,
    TenantMember,
    User,
)
from switch_core.db.stores.agent_connection_store import AgentConnectionStore
from switch_core.db.stores.room_store import RoomStore, readable_by
from switch_core.db.stores.skill_store import SkillStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.keys import Keyring

TransferKind = Literal[
    "agent",
    "room",
    "package",
    "reference",
    "reference_type",
    "document",
    "template",
]
TRANSFER_KINDS: tuple[str, ...] = get_args(TransferKind)

_LABELS: dict[str, str] = {
    "agent": "agent",
    "room": "room",
    "package": "package",
    "reference": "reference",
    "reference_type": "reference type",
    "document": "document",
    "template": "template",
}

HandedOver = Room | Package | Reference | ReferenceType | Document | Template
Owned = Agent | HandedOver


class TransferRefused(Exception):
    """The transfer cannot happen; `status` is the HTTP status that says why,
    and the message is for the person who asked."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Transferred:
    kind: str
    resource_id: str
    previous_owner_id: str | None
    new_owner_id: str
    # The hash of the agent key that stopped working, for the caller to drop
    # from its cache once this has committed. None for anything but an agent.
    retired_key_hash: str | None


async def _load(
    session: AsyncSession, tenant_id: str, kind: str, resource_id: str
) -> Owned | None:
    if kind == "reference_type":
        return await session.get(
            ReferenceType,
            (tenant_id, resource_id),
            with_for_update=True,
            populate_existing=True,
        )
    models: dict[str, type[Agent | Room | Package | Reference | Document | Template]]
    models = {
        "agent": Agent,
        "room": Room,
        "package": Package,
        "reference": Reference,
        "document": Document,
        "template": Template,
    }
    row = cast(
        Owned | None,
        await session.get(
            models[kind], resource_id, with_for_update=True, populate_existing=True
        ),
    )
    # The policy already hides another tenant's row; this says so in Python
    # too, for a connection the policy does not apply to.
    if row is None or row.tenant_id != tenant_id:
        return None
    return row


async def _seen_by(session: AsyncSession, caller: Principal, resource: Owned) -> bool:
    """Whether `caller` may see `resource` at all, so that refusing to transfer
    what they may not see answers as an unknown id does and confirms nothing.
    Every agent in the workspace is listed to its members; a room is seen as
    it is read (`readable_by`); a library item or template, by reading it."""
    if isinstance(resource, Agent):
        return True
    if isinstance(resource, Room):
        return (
            await session.scalar(
                select(Room.id).where(Room.id == resource.id, readable_by(caller))
            )
        ) is not None
    return can(caller, "read", resource)


@dataclass(frozen=True)
class AgentTransferFacts:
    """What decides whether an agent can change owner, read for many agents
    at once by `agent_transfer_facts`. Every one of these ties the agent to its
    owner by more than its owner id; see this module's docstring."""

    granted_services: tuple[str, ...]
    managed: bool
    may_manage_agents: bool
    # It is a sub-agent, or has sub-agents.
    in_family: bool
    has_oauth_client: bool


async def agent_transfer_facts(
    session: AsyncSession, tenant_id: str, agent_ids: Collection[str]
) -> dict[str, AgentTransferFacts]:
    """`AgentTransferFacts` for each of `agent_ids` found in the tenant, in one
    query per kind of fact rather than per agent."""
    if not agent_ids:
        return {}
    ids = list(agent_ids)
    rows = (
        await session.execute(
            select(
                Agent.id,
                Agent.can_manage_agents,
                Agent.parent_agent_id,
                Agent.oauth_client_id,
            ).where(Agent.tenant_id == tenant_id, Agent.id.in_(ids))
        )
    ).all()
    services: dict[str, list[str]] = {}
    for agent_id, service in await session.execute(
        select(ServiceGrant.agent_id, ServiceGrant.service).where(
            ServiceGrant.tenant_id == tenant_id, ServiceGrant.agent_id.in_(ids)
        )
    ):
        services.setdefault(agent_id, []).append(service)
    managed = set(
        await session.scalars(
            select(AgentDefinition.agent_id).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(ids),
            )
        )
    )
    parents = set(
        await session.scalars(
            select(Agent.parent_agent_id).where(
                Agent.tenant_id == tenant_id, Agent.parent_agent_id.in_(ids)
            )
        )
    )
    return {
        agent_id: AgentTransferFacts(
            granted_services=tuple(sorted(services.get(agent_id, ()))),
            managed=agent_id in managed,
            may_manage_agents=may_manage_agents,
            in_family=parent_agent_id is not None or agent_id in parents,
            has_oauth_client=oauth_client_id is not None,
        )
        for agent_id, may_manage_agents, parent_agent_id, oauth_client_id in rows
    }


def agent_transfer_refusal(facts: AgentTransferFacts, *, to_owner: bool) -> str | None:
    """Why the agent can't change owner, for the person asking; None when it
    can. Only its owner is told which services it is granted: the grants are
    made on the owner's own connections, which nobody else is shown."""
    if facts.granted_services:
        if to_owner:
            return (
                "This agent uses your own connectors for "
                f"{', '.join(facts.granted_services)}. Remove its service access "
                "first; the new owner can then grant their own."
            )
        return (
            "This agent uses its owner's own connectors. Its owner has to "
            "remove its service access first; the new owner can then grant "
            "their own."
        )
    if facts.managed:
        return (
            "This agent is managed on its owner's device, with their sign-ins, "
            "and can't be transferred."
        )
    if facts.may_manage_agents:
        return "This agent can manage its owner's agents. Turn that off first."
    if facts.in_family:
        return (
            "This agent is part of a family of sub-agents, which can't be transferred."
        )
    if facts.has_oauth_client:
        return (
            "This agent signs in with an OAuth client of its own and can't be "
            "transferred."
        )
    return None


async def _refuse_agent(
    session: AsyncSession, tenant_id: str, agent: Agent, *, to_owner: bool
) -> None:
    facts = (await agent_transfer_facts(session, tenant_id, [agent.id]))[agent.id]
    refusal = agent_transfer_refusal(facts, to_owner=to_owner)
    if refusal is not None:
        raise TransferRefused(409, refusal)


def kind_refusal(resource: Room | Document) -> str | None:
    """Why a room or a document can't change owner, whoever would receive it;
    None when it can. A chat stays with the people in it, and a room's own
    document with its room."""
    if isinstance(resource, Room) and "chat_operation_id" in (resource.metadata_ or {}):
        return "A chat can't be transferred."
    if isinstance(resource, Document) and resource.room_id is not None:
        return (
            "This document belongs to a room. Only library documents can be "
            "transferred."
        )
    return None


async def _refuse(
    session: AsyncSession,
    tenant_id: str,
    kind: str,
    resource: Owned,
    new_owner_id: str,
    caller: Principal,
) -> None:
    if isinstance(resource, Agent):
        await _refuse_agent(
            session, tenant_id, resource, to_owner=owns(caller, resource.owner_id)
        )
    elif isinstance(resource, Room | Document):
        refusal = kind_refusal(resource)
        if refusal is not None:
            raise TransferRefused(409, refusal)
    elif isinstance(resource, Template):
        clash = await session.scalar(
            select(Template.id).where(
                Template.owner_id == new_owner_id, Template.name == resource.name
            )
        )
        if clash is not None:
            raise TransferRefused(
                409,
                f"The new owner already has a template named {resource.name}. "
                "Rename one of them first.",
            )


@dataclass(frozen=True)
class ReissuedKey:
    """An agent's key given a new secret: its row, the retired secret's hash
    for the caller to drop from the key cache, and the new secret."""

    key: ApiKey
    retired_hash: str
    plaintext: str


async def reissue_agent_key(
    session: AsyncSession, agent: Agent, keyring: Keyring
) -> ReissuedKey:
    """Give the agent's key a new secret, on `session`. The row keeps its id,
    so everything naming the key still does; the old secret matches nothing
    once the caller commits. The caller also deletes the agent's connection
    rows and, once committed, ends its connections
    (`AgentConnectionRegistry.agent_key_reissued`)."""
    key = await session.get(ApiKey, agent.api_key_id, with_for_update=True)
    if key is None:
        raise RuntimeError(f"Agent {agent.id} has no API key row {agent.api_key_id}")
    retired = key.key_hash
    plaintext = secrets.token_urlsafe(32)
    key.key_hash = hashlib.sha256(plaintext.encode()).hexdigest()
    key.encrypted_key = keyring.encrypt(plaintext)
    return ReissuedKey(key=key, retired_hash=retired, plaintext=plaintext)


async def transfer_ownership(
    session: AsyncSession,
    *,
    tenant_id: str,
    kind: str,
    resource_id: str,
    new_owner_id: str,
    caller: Principal,
    keyring: Keyring,
) -> Transferred:
    """Make `new_owner_id` the owner, on `session`, with its audit event; the
    caller commits, and for an agent then ends its connections
    (`AgentConnectionRegistry.agent_key_reissued`). Raises `TransferRefused`
    and changes nothing otherwise."""
    if kind not in TRANSFER_KINDS:
        raise TransferRefused(
            400,
            f"Unknown kind {kind!r}; expected one of {', '.join(TRANSFER_KINDS)}.",
        )
    label = _LABELS[kind]
    resource = await _load(session, tenant_id, kind, resource_id)
    if resource is None:
        raise TransferRefused(404, f"No such {label} in this workspace.")
    previous = resource.owner_id
    if not can_manage(caller, previous):
        if not await _seen_by(session, caller, resource):
            raise TransferRefused(404, f"No such {label} in this workspace.")
        raise TransferRefused(
            403,
            f"Only the {label}'s owner can transfer it.",
        )
    membership = await session.get(
        TenantMember,
        (tenant_id, new_owner_id),
        with_for_update=True,
        populate_existing=True,
    )
    if membership is None:
        raise TransferRefused(
            400, "The new owner must be a current member of this workspace."
        )
    if previous == new_owner_id:
        raise TransferRefused(400, f"They already own this {label}.")
    new_owner = await session.get(User, new_owner_id)
    if new_owner is not None and new_owner.suspended_at is not None:
        raise TransferRefused(409, "The new owner's account is suspended.")
    if isinstance(resource, Agent) and resource.suspended_with_owner:
        # Lifted with its owner's suspension, which would no longer reach it.
        raise TransferRefused(
            409,
            "This agent is suspended because its owner is. Lift the owner's "
            "suspension first.",
        )
    if new_owner_id == caller.id:
        # The operator taking someone's agent would also take its key.
        raise TransferRefused(
            403,
            f"You can't transfer someone else's {label} to yourself. "
            "Ask its owner to transfer it to you.",
        )
    await _refuse(session, tenant_id, kind, resource, new_owner_id, caller)

    retired: str | None = None
    if isinstance(resource, Agent):
        reissued = await reissue_agent_key(session, resource, keyring)
        reissued.key.user_id = new_owner_id
        retired = reissued.retired_hash
        await AgentConnectionStore().delete_agent(
            session, tenant_id=tenant_id, agent_id=resource.id
        )
    resource.owner_id = new_owner_id
    await session.flush()
    if isinstance(resource, Room):
        # The new owner has every right a room admin has, and more.
        await RoomStore().remove_admin(session, resource.id, new_owner_id)
        # A previous owner who no longer takes part takes their private
        # skills off with them.
        await RoomStore().drop_private_skills_of_absent_owners(session, [resource.id])
    if isinstance(resource, Agent):
        # Skills shared with the workspace stay on the agent. The previous
        # owner's private skills and kept copies do not go with it.
        await SkillStore().detach_unreadable_from_agent(
            session, resource.id, new_owner_id
        )
        # Its previous owner may have taken part in its rooms only through it.
        rooms = await RoomStore().room_ids_by_agent(session, [resource.id])
        await RoomStore().drop_private_skills_of_absent_owners(
            session, rooms.get(resource.id, set())
        )
    await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=caller.id,
        action=AuditAction.OWNERSHIP_TRANSFERRED,
        target_type=kind,
        target_id=resource_id,
        details={
            "from": previous,
            "to": new_owner_id,
            "agent_key_reissued": retired is not None,
        },
    )
    return Transferred(
        kind=kind,
        resource_id=resource_id,
        previous_owner_id=previous,
        new_owner_id=new_owner_id,
        retired_key_hash=retired,
    )


async def claim_room_ownership(
    session: AsyncSession,
    *,
    tenant_id: str,
    room_id: str,
    caller: Principal,
) -> Transferred:
    """Make a workspace admin the owner of an ownerless room they can see.

    A room that already has an owner, or a private room the caller cannot see,
    is never claimable here: workspace admins cannot discover or take over
    someone else's room. Raises `TransferRefused` and changes nothing
    otherwise.
    """
    resource = await _load(session, tenant_id, "room", room_id)
    if resource is None or not isinstance(resource, Room):
        raise TransferRefused(404, "No such room in this workspace.")
    if not await _seen_by(session, caller, resource):
        raise TransferRefused(404, "No such room in this workspace.")
    if not caller.is_admin or caller.id is None:
        raise TransferRefused(
            403, "Only a workspace admin can claim an ownerless room."
        )
    refusal = kind_refusal(resource)
    if refusal is not None:
        raise TransferRefused(409, refusal)
    if resource.owner_id is not None:
        raise TransferRefused(409, "This room already has an owner.")

    resource.owner_id = caller.id
    await session.flush()
    await RoomStore().remove_admin(session, resource.id, caller.id)
    await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=caller.id,
        action=AuditAction.OWNERSHIP_TRANSFERRED,
        target_type="room",
        target_id=resource.id,
        details={
            "from": None,
            "to": caller.id,
            "reason": "claimed_ownerless_room",
            "agent_key_reissued": False,
        },
    )
    return Transferred(
        kind="room",
        resource_id=resource.id,
        previous_owner_id=None,
        new_owner_id=caller.id,
        retired_key_hash=None,
    )


# What passes to an heir when its owner leaves the workspace, in the order
# handed over. Agents are not here: removing a member who owns one is refused
# until it is transferred or deleted with it in front of an admin.
_HANDED_OVER: tuple[tuple[str, type[HandedOver]], ...] = (
    ("room", Room),
    ("package", Package),
    ("reference", Reference),
    ("reference_type", ReferenceType),
    ("document", Document),
    ("template", Template),
)


async def hand_over_everything(
    session: AsyncSession,
    *,
    tenant_id: str,
    previous_owner_id: str,
    heir_id: str | None,
    actor_id: str | None,
    reason: str,
) -> dict[str, int]:
    """Pass on what `previous_owner_id` owns in the workspace bound on
    `session`, each with its audit event, so nothing there is left owned by
    someone who can no longer reach it. Returns how many of each kind passed
    to `heir_id`.

    What everyone in the workspace may see passes to `heir_id`; with no heir
    it stays theirs. What they kept private never goes to the heir, who is an
    admin, since administering the workspace shows nobody what someone else
    keeps private: a private room passes to someone already in it, one of its
    room admins first (`_room_successor`), and with nobody there it stays
    theirs, for the operator to manage. A private library item stays theirs.

    What a transfer refuses stays with them too: a chat, which is one person's
    conversation; a room's own document, which goes with its room; and a
    template whose name the heir already uses. The caller commits."""
    handed: dict[str, int] = {}
    for kind, model in _HANDED_OVER:
        rows: list[HandedOver] = list(
            await session.scalars(
                select(model)
                .where(
                    model.tenant_id == tenant_id,
                    model.owner_id == previous_owner_id,
                )
                .with_for_update()
            )
        )
        for row in rows:
            if isinstance(row, (Room, Document)) and kind_refusal(row) is not None:
                continue
            to = await _receiver(session, row, previous_owner_id, heir_id)
            if to is None:
                continue
            if isinstance(row, Template):
                if not await _template_passes(session, row, to):
                    continue
            else:
                row.owner_id = to
            if isinstance(row, Room):
                await RoomStore().remove_admin(session, row.id, to)
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                action=AuditAction.OWNERSHIP_TRANSFERRED,
                target_type=kind,
                target_id=row.type if isinstance(row, ReferenceType) else row.id,
                details={
                    "from": previous_owner_id,
                    "to": to,
                    "reason": reason,
                    "agent_key_reissued": False,
                },
            )
            if to == heir_id:
                handed[kind] = handed.get(kind, 0) + 1
    await session.flush()
    return handed


async def count_handed_over(
    session: AsyncSession, *, tenant_id: str, owner_id: str
) -> dict[str, int]:
    """How many of each kind `hand_over_everything` would hand to the heir
    from `owner_id` in the workspace bound on `session` now, kinds with none
    left out. What they kept private is not counted: it never goes to the
    heir, and the admin removing them is not told it is there. A template
    whose name the heir already uses is counted too: only trying the
    hand-over finds those."""
    counts: dict[str, int] = {}
    for kind, model in _HANDED_OVER:
        rows: list[HandedOver] = list(
            await session.scalars(
                select(model).where(
                    model.tenant_id == tenant_id, model.owner_id == owner_id
                )
            )
        )
        passing = sum(
            1
            for row in rows
            if _passes_to_heir(row)
            and not (
                isinstance(row, (Room, Document)) and kind_refusal(row) is not None
            )
        )
        if passing:
            counts[kind] = passing
    return counts


async def _receiver(
    session: AsyncSession, row: HandedOver, previous_owner_id: str, heir_id: str | None
) -> str | None:
    """Who `row` passes to when its owner leaves (`hand_over_everything`), or
    None when it stays theirs."""
    if _passes_to_heir(row):
        return heir_id
    if isinstance(row, Room):
        return await _room_successor(session, row, previous_owner_id)
    return None


def _passes_to_heir(row: HandedOver) -> bool:
    """Whether `row` is the workspace's to see, and so passes to the heir when
    its owner leaves: a room open to the workspace, or a public item."""
    if isinstance(row, Room):
        return room_policy.open_to_workspace(row)
    return row.read_visibility == "public"


async def _room_successor(
    session: AsyncSession, room: Room, previous_owner_id: str
) -> str | None:
    """Who takes over a private room from its owner, who is leaving: the
    longest-standing of its room admins, otherwise the first by name of the
    workspace's members who take part in it. None when nobody else does.

    As `removal_heir` does for the heir, the one chosen has their membership
    locked until the caller commits, so a removal of them running at the same
    time waits for this one and then finds the room handed to them, rather
    than leaving it with someone already gone. Someone whose membership is
    gone by the time it is locked is passed over for the next."""
    store = RoomStore()
    candidates = [
        admin.user_id for admin in await store.list_admins(session, room.id)
    ] + [user_id for user_id, _name in await store.people_in_room(session, room.id)]
    for user_id in dict.fromkeys(candidates):
        if user_id == previous_owner_id:
            continue
        membership = await session.get(
            TenantMember,
            (room.tenant_id, user_id),
            with_for_update=True,
            populate_existing=True,
        )
        if membership is not None:
            return user_id
    return None


async def count_kept_rooms(
    session: AsyncSession, *, tenant_id: str, owner_id: str
) -> int:
    """How many rooms `owner_id` owns in the workspace bound on `session` that
    a hand-over leaves with them: chats, which stay with the people in them
    (`kind_refusal`)."""
    rooms = await session.scalars(
        select(Room).where(Room.tenant_id == tenant_id, Room.owner_id == owner_id)
    )
    return sum(1 for room in rooms if kind_refusal(room) is not None)


async def _template_passes(
    session: AsyncSession, template: Template, heir_id: str
) -> bool:
    """Make `heir_id` the owner of `template` unless they already have a
    template by its name. Template names are unique per owner across every
    workspace, and this session sees only its own, so the clash is found by
    trying: in a savepoint, which a clash rolls back alone."""
    try:
        async with session.begin_nested():
            template.owner_id = heir_id
            await session.flush()
    except IntegrityError:
        return False
    return True
