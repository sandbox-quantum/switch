"""The agent rename and delete the in-room commands run, and the requests
agents make that a person confirms with one.

The admin client is registered before AgentCore exists, since AgentCore is
built with the agent bridge app that needs the client factory. This holder is
passed in at registration and bound once AgentCore is made, so the commands
reach the very same rename and delete the gateway and the agent tool use.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import PendingAgentRequest, require_tenant_id
from switch_core.db.session_scope import tenant_session

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_core import AgentCore


class AgentAdministration:
    def __init__(self) -> None:
        self._core: AgentCore | None = None

    def bind(self, core: AgentCore) -> None:
        self._core = core

    @property
    def core(self) -> AgentCore:
        if self._core is None:
            raise RuntimeError(
                "Agent administration was used before AgentCore was bound to it; "
                "the process wiring binds it right after creating the agent "
                "bridge app"
            )
        return self._core


# How long a request an agent makes waits for a person to confirm it.
CONFIRM_SECONDS = 120.0

_KIND_DELETE = "delete"
_KIND_CHANGE = "change"
# A person's own `!delete-agent`, waiting for their `confirm`.
_KIND_PERSON_DELETE = "person_delete"


def _person_delete_key(sender: str, agent_id: str) -> str:
    return f"{agent_id}\n{sender}"


@dataclass(frozen=True)
class DeletionRequest:
    requested_by: str
    expires: float


@dataclass(frozen=True)
class ChangeRequest:
    """A change to one of its owner's agents an agent asked for, or an agent it
    asked to create, held until the owner confirms it.

    `agent_id` is None for an agent to create. `fields` names what it changes
    and `summary` says it, a line per change, as the owner is shown it.
    `action` is the JSON-serializable payload stored in Postgres so any pod can
    apply the change when confirmed; `apply` is an optional in-memory callback
    used by unit tests that construct a `ChangeRequest` without a database.
    `nonce` is minted when it is held and rides on the buttons of the notice
    asking the owner, so a press can only decide the request it was drawn
    for; `notice_event_id` is that notice, once posted."""

    requested_by_id: str
    requested_by: str
    owner_id: str
    agent_name: str
    agent_id: str | None
    fields: tuple[str, ...]
    summary: tuple[str, ...]
    apply: Callable[[], Awaitable[None]] | None = None
    action: dict[str, Any] | None = None
    nonce: str = ""
    notice_event_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "requested_by_id": self.requested_by_id,
            "requested_by": self.requested_by,
            "owner_id": self.owner_id,
            "agent_name": self.agent_name,
            "agent_id": self.agent_id,
            "fields": list(self.fields),
            "summary": list(self.summary),
            "action": self.action,
            "nonce": self.nonce,
            "notice_event_id": self.notice_event_id,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ChangeRequest:
        return cls(
            requested_by_id=str(payload["requested_by_id"]),
            requested_by=str(payload["requested_by"]),
            owner_id=str(payload["owner_id"]),
            agent_name=str(payload["agent_name"]),
            agent_id=payload.get("agent_id"),
            fields=tuple(payload.get("fields", ())),
            summary=tuple(payload.get("summary", ())),
            apply=None,
            action=payload.get("action"),
            nonce=str(payload.get("nonce") or ""),
            notice_event_id=payload.get("notice_event_id"),
        )


class ChangeAlreadyWaiting(ValueError):
    """Another change to the same agent is already waiting in that room."""

    def __init__(self, waiting: ChangeRequest) -> None:
        super().__init__(
            f"A change to {waiting.agent_name} that {waiting.requested_by} asked "
            "for is already waiting for its owner to confirm it in this room. "
            "Nothing was changed; ask again once it is confirmed, dropped or "
            "lapsed."
        )
        self.waiting = waiting


class AgentRequests:
    """Requests an agent has made that a person has to confirm.

    An agent may ask, never decide. A deletion waits until the agent's owner
    or a workspace admin confirms it with `!delete-agent <name> confirm` in
    the same room, which the admin client checks like any other delete. A
    change that widens what another agent may do on its own or who may reach
    it, or a new agent that may do more than usual, waits until the owner,
    and only the owner, confirms it with `!agent-change <name> confirm` there
    (`agent_change_requests` says which).

    Backed by Postgres (`pending_agent_requests`) when `session_factory` is
    provided so multi-pod deployments share pending requests across processes.
    Falls back to in-memory dicts when constructed with no `session_factory`
    (unit tests).
    """

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession] | None = None
    ) -> None:
        self._session_factory = session_factory
        self._pending: dict[tuple[str, str], DeletionRequest] = {}
        # (room id, agent name lowered) -> the change and when it lapses.
        self._changes: dict[tuple[str, str], tuple[ChangeRequest, float]] = {}
        # (room id, sender, agent id) -> when a person's `!delete-agent` lapses.
        self._person_deletes: dict[tuple[str, str, str], float] = {}

    # ── Sync in-memory helpers (kept for pure-unit tests) ────────────────────

    def add(self, room_id: str, agent_id: str, requested_by: str) -> None:
        self._prune()
        self._pending[(room_id, agent_id)] = DeletionRequest(
            requested_by=requested_by,
            expires=time.monotonic() + CONFIRM_SECONDS,
        )

    def take(self, room_id: str, agent_id: str) -> DeletionRequest | None:
        """The request to delete `agent_id` made in this room, if one is still
        waiting; used up either way."""
        self._prune()
        return self._pending.pop((room_id, agent_id), None)

    def hold_change(self, room_id: str, request: ChangeRequest) -> None:
        """Keep `request` until it is confirmed, dropped or lapses. Refused
        while another change to the same agent waits in the room, so what the
        owner confirms is always what they were shown."""
        self._prune()
        key = (room_id, request.agent_name.lower())
        waiting = self._changes.get(key)
        if waiting is not None:
            raise ChangeAlreadyWaiting(waiting[0])
        self._changes[key] = (request, time.monotonic() + CONFIRM_SECONDS)

    def waiting_change(self, room_id: str, agent_name: str) -> ChangeRequest | None:
        """The change to the agent named `agent_name` waiting in this room."""
        self._prune()
        waiting = self._changes.get((room_id, agent_name.lower()))
        return waiting[0] if waiting is not None else None

    def take_change(
        self, room_id: str, agent_name: str, *, nonce: str | None = None
    ) -> ChangeRequest | None:
        """The change waiting in this room, if any, and only the one `nonce`
        names when given; what it returns is used up."""
        self._prune()
        key = (room_id, agent_name.lower())
        waiting = self._changes.get(key)
        if waiting is None or (nonce is not None and waiting[0].nonce != nonce):
            return None
        del self._changes[key]
        return waiting[0]

    def note_notice(
        self, room_id: str, agent_name: str, nonce: str, event_id: str
    ) -> None:
        """Record the notice posted for the waiting change `nonce` names."""
        key = (room_id, agent_name.lower())
        waiting = self._changes.get(key)
        if waiting is not None and waiting[0].nonce == nonce:
            self._changes[key] = (
                replace(waiting[0], notice_event_id=event_id),
                waiting[1],
            )

    def _prune(self) -> None:
        now = time.monotonic()
        for key, request in list(self._pending.items()):
            if request.expires <= now:
                del self._pending[key]
        for change_key, (_change, expires) in list(self._changes.items()):
            if expires <= now:
                del self._changes[change_key]

    # ── Async Postgres-backed methods (multi-pod safe) ───────────────────────

    async def add_async(self, room_id: str, agent_id: str, requested_by: str) -> None:
        if self._session_factory is None:
            self.add(room_id, agent_id, requested_by)
            return
        expires_at = func.now() + timedelta(seconds=CONFIRM_SECONDS)
        tenant_id = require_tenant_id()
        stmt = (
            pg_insert(PendingAgentRequest)
            .values(
                tenant_id=tenant_id,
                room_id=room_id,
                kind=_KIND_DELETE,
                target_key=agent_id,
                payload={"requested_by": requested_by},
                expires_at=expires_at,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "room_id", "kind", "target_key"],
                set_={
                    "payload": {"requested_by": requested_by},
                    "expires_at": expires_at,
                },
            )
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(stmt)
            await session.commit()

    async def take_async(self, room_id: str, agent_id: str) -> DeletionRequest | None:
        if self._session_factory is None:
            return self.take(room_id, agent_id)
        tenant_id = require_tenant_id()
        stmt = (
            delete(PendingAgentRequest)
            .where(
                PendingAgentRequest.tenant_id == tenant_id,
                PendingAgentRequest.room_id == room_id,
                PendingAgentRequest.kind == _KIND_DELETE,
                PendingAgentRequest.target_key == agent_id,
                PendingAgentRequest.expires_at > func.now(),
            )
            .returning(PendingAgentRequest.payload, PendingAgentRequest.expires_at)
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            row = (await session.execute(stmt)).first()
            await session.commit()
        if row is None:
            return None
        payload, expires_at = row
        return DeletionRequest(
            requested_by=str(payload["requested_by"]),
            expires=expires_at.timestamp(),
        )

    async def request_person_delete_async(
        self, room_id: str, sender: str, agent_id: str
    ) -> None:
        """Note that `sender`, a person, asked to delete `agent_id` in the room
        `room_id`, for them to confirm there within the window; a second ask
        restarts it."""
        if self._session_factory is None:
            self._person_deletes[(room_id, sender, agent_id)] = (
                time.monotonic() + CONFIRM_SECONDS
            )
            return
        expires_at = func.now() + timedelta(seconds=CONFIRM_SECONDS)
        tenant_id = require_tenant_id()
        stmt = (
            pg_insert(PendingAgentRequest)
            .values(
                tenant_id=tenant_id,
                room_id=room_id,
                kind=_KIND_PERSON_DELETE,
                target_key=_person_delete_key(sender, agent_id),
                payload={"sender": sender, "agent_id": agent_id},
                expires_at=expires_at,
            )
            .on_conflict_do_update(
                index_elements=["tenant_id", "room_id", "kind", "target_key"],
                set_={"expires_at": expires_at},
            )
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(stmt)
            await session.commit()

    async def take_person_delete_async(
        self, room_id: str, sender: str, agent_id: str
    ) -> bool:
        """Whether `sender` asked to delete `agent_id` here recently enough;
        the request is used up either way, by whichever process takes it."""
        if self._session_factory is None:
            expires = self._person_deletes.pop((room_id, sender, agent_id), None)
            return expires is not None and expires > time.monotonic()
        tenant_id = require_tenant_id()
        stmt = (
            delete(PendingAgentRequest)
            .where(
                PendingAgentRequest.tenant_id == tenant_id,
                PendingAgentRequest.room_id == room_id,
                PendingAgentRequest.kind == _KIND_PERSON_DELETE,
                PendingAgentRequest.target_key == _person_delete_key(sender, agent_id),
            )
            .returning(PendingAgentRequest.expires_at > func.now())
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            live = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return bool(live)

    async def hold_change_async(self, room_id: str, request: ChangeRequest) -> None:
        if self._session_factory is None:
            self.hold_change(room_id, request)
            return
        expires_at = func.now() + timedelta(seconds=CONFIRM_SECONDS)
        tenant_id = require_tenant_id()
        target_key = request.agent_name.lower()
        async with tenant_session(self._session_factory, tenant_id) as session:
            # Drop any expired row for this target first so it doesn't block a new hold.
            await session.execute(
                delete(PendingAgentRequest).where(
                    PendingAgentRequest.tenant_id == tenant_id,
                    PendingAgentRequest.room_id == room_id,
                    PendingAgentRequest.kind == _KIND_CHANGE,
                    PendingAgentRequest.target_key == target_key,
                    PendingAgentRequest.expires_at <= func.now(),
                )
            )
            existing = (
                await session.execute(
                    select(PendingAgentRequest.payload).where(
                        PendingAgentRequest.tenant_id == tenant_id,
                        PendingAgentRequest.room_id == room_id,
                        PendingAgentRequest.kind == _KIND_CHANGE,
                        PendingAgentRequest.target_key == target_key,
                        PendingAgentRequest.expires_at > func.now(),
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                await session.commit()
                raise ChangeAlreadyWaiting(ChangeRequest.from_payload(existing))
            session.add(
                PendingAgentRequest(
                    tenant_id=tenant_id,
                    room_id=room_id,
                    kind=_KIND_CHANGE,
                    target_key=target_key,
                    payload=request.to_payload(),
                    expires_at=expires_at,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raced = (
                    await session.execute(
                        select(PendingAgentRequest.payload).where(
                            PendingAgentRequest.tenant_id == tenant_id,
                            PendingAgentRequest.room_id == room_id,
                            PendingAgentRequest.kind == _KIND_CHANGE,
                            PendingAgentRequest.target_key == target_key,
                        )
                    )
                ).scalar_one_or_none()
                if raced is not None:
                    raise ChangeAlreadyWaiting(
                        ChangeRequest.from_payload(raced)
                    ) from None
                raise

    async def waiting_change_async(
        self, room_id: str, agent_name: str
    ) -> ChangeRequest | None:
        if self._session_factory is None:
            return self.waiting_change(room_id, agent_name)
        tenant_id = require_tenant_id()
        target_key = agent_name.lower()
        async with tenant_session(self._session_factory, tenant_id) as session:
            payload = (
                await session.execute(
                    select(PendingAgentRequest.payload).where(
                        PendingAgentRequest.tenant_id == tenant_id,
                        PendingAgentRequest.room_id == room_id,
                        PendingAgentRequest.kind == _KIND_CHANGE,
                        PendingAgentRequest.target_key == target_key,
                        PendingAgentRequest.expires_at > func.now(),
                    )
                )
            ).scalar_one_or_none()
        return ChangeRequest.from_payload(payload) if payload is not None else None

    async def take_change_async(
        self, room_id: str, agent_name: str, *, nonce: str | None = None
    ) -> ChangeRequest | None:
        """`take_change`, atomically: with `nonce`, a change that replaced
        the one it names is left waiting."""
        if self._session_factory is None:
            return self.take_change(room_id, agent_name, nonce=nonce)
        tenant_id = require_tenant_id()
        target_key = agent_name.lower()
        stmt = (
            delete(PendingAgentRequest)
            .where(
                PendingAgentRequest.tenant_id == tenant_id,
                PendingAgentRequest.room_id == room_id,
                PendingAgentRequest.kind == _KIND_CHANGE,
                PendingAgentRequest.target_key == target_key,
                PendingAgentRequest.expires_at > func.now(),
                *(
                    ()
                    if nonce is None
                    else (PendingAgentRequest.payload["nonce"].astext == nonce,)
                ),
            )
            .returning(PendingAgentRequest.payload)
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            payload = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return ChangeRequest.from_payload(payload) if payload is not None else None

    async def note_notice_async(
        self, room_id: str, agent_name: str, nonce: str, event_id: str
    ) -> None:
        """Record `event_id` as the notice posted for the waiting change
        `nonce` names; a change that has since been taken or replaced is left
        alone."""
        if self._session_factory is None:
            self.note_notice(room_id, agent_name, nonce, event_id)
            return
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(
                update(PendingAgentRequest)
                .where(
                    PendingAgentRequest.tenant_id == tenant_id,
                    PendingAgentRequest.room_id == room_id,
                    PendingAgentRequest.kind == _KIND_CHANGE,
                    PendingAgentRequest.target_key == agent_name.lower(),
                    PendingAgentRequest.payload["nonce"].astext == nonce,
                )
                .values(
                    payload=PendingAgentRequest.payload.op("||")(
                        func.jsonb_build_object("notice_event_id", event_id)
                    )
                )
            )
            await session.commit()
