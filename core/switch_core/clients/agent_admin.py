"""The agent rename and delete the in-room commands run, and the requests
agents make that a person confirms with one.

The admin client is registered before AgentCore exists, since AgentCore is
built with the agent bridge app that needs the client factory. This holder is
passed in at registration and bound once AgentCore is made, so the commands
reach the very same rename and delete the gateway and the agent tool use.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import PendingAgentRequest, require_tenant_id
from switch_core.db.session_scope import tenant_session

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_core import AgentCore

logger = logging.getLogger(__name__)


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


# How long an agent's request to delete an agent waits for a person to confirm it.
CONFIRM_SECONDS = 120.0
# How long a change an agent asks for waits for its owner, and how long it
# waits again once the owner reopens it.
CHANGE_CONFIRM_SECONDS = 600.0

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


# What a held change records since its notice kept its state, which a row held
# by an earlier version of Switch lacks.
_FIELDS_SINCE_LAPSES = ("requested_by_label", "owner_name", "asks_to", "before")


class OutdatedChangeRequest(ValueError):
    """A held change written by a version of Switch from before its notice
    kept its state: it lacks what the notice needs, so it can be neither
    shown again nor reopened."""

    def __init__(self, agent_name: str) -> None:
        super().__init__(
            f"The change to {agent_name} was held by an older version of Switch"
        )
        self.agent_name = agent_name


@dataclass(frozen=True)
class ChangeRequest:
    """A change to one of its owner's agents an agent asked for, or an agent it
    asked to create, held until the owner confirms it.

    `agent_id` is None for an agent to create. `fields` names what it changes
    and `summary` says it, a line per change, as the owner is shown it.
    `requested_by_label` is how the asking agent is named on the notice,
    `asks_to` what it asks ("change **builder**"), `owner_name` who may
    answer, and `before` the target's values the change replaces, as they
    were when it was held: shown as "(was: …)" while it waits, and compared
    again before a lapsed request is reopened.
    `action` is the JSON-serializable payload stored in Postgres so any pod can
    apply the change when confirmed; `apply` is an optional in-memory callback
    used by unit tests that construct a `ChangeRequest` without a database.
    `nonce` is minted when it is held and rides on the buttons of the notice
    asking the owner, so a press can only decide the request it was drawn
    for; `notice_event_id` is that notice, once posted, and `thread_root_id`
    the thread it was posted in, None at the room's root: what follows it
    is posted in that thread, or under the notice."""

    requested_by_id: str
    requested_by: str
    requested_by_label: str
    owner_id: str
    owner_name: str
    agent_name: str
    agent_id: str | None
    asks_to: str
    fields: tuple[str, ...]
    summary: tuple[str, ...]
    before: dict[str, Any]
    apply: Callable[[], Awaitable[None]] | None = None
    action: dict[str, Any] | None = None
    nonce: str = ""
    notice_event_id: str | None = None
    thread_root_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "requested_by_id": self.requested_by_id,
            "requested_by": self.requested_by,
            "requested_by_label": self.requested_by_label,
            "owner_id": self.owner_id,
            "owner_name": self.owner_name,
            "agent_name": self.agent_name,
            "agent_id": self.agent_id,
            "asks_to": self.asks_to,
            "fields": list(self.fields),
            "summary": list(self.summary),
            "before": self.before,
            "action": self.action,
            "nonce": self.nonce,
            "notice_event_id": self.notice_event_id,
            "thread_root_id": self.thread_root_id,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ChangeRequest:
        """Raises `OutdatedChangeRequest` for a row an earlier version held."""
        if any(field not in payload for field in _FIELDS_SINCE_LAPSES):
            raise OutdatedChangeRequest(str(payload.get("agent_name", "an agent")))
        return cls(
            requested_by_id=str(payload["requested_by_id"]),
            requested_by=str(payload["requested_by"]),
            requested_by_label=str(payload["requested_by_label"]),
            owner_id=str(payload["owner_id"]),
            owner_name=str(payload["owner_name"]),
            agent_name=str(payload["agent_name"]),
            agent_id=payload.get("agent_id"),
            asks_to=str(payload["asks_to"]),
            fields=tuple(payload.get("fields", ())),
            summary=tuple(payload.get("summary", ())),
            before=dict(payload["before"]),
            apply=None,
            action=payload.get("action"),
            nonce=str(payload.get("nonce") or ""),
            notice_event_id=payload.get("notice_event_id"),
            thread_root_id=payload.get("thread_root_id"),
        )


class HeldChange(NamedTuple):
    """A change just held: when it lapses, and the lapsed request for the same
    agent in the room it replaced, whose notice says so."""

    expires_at: datetime
    replaced: ChangeRequest | None


class ReopenedChange(NamedTuple):
    request: ChangeRequest
    expires_at: datetime


@dataclass
class _ChangeInMemory:
    request: ChangeRequest
    expires_at: datetime
    lapsed: bool = False


def _wall_now() -> datetime:
    return datetime.now(UTC)


def _already_waiting(payload: dict[str, Any]) -> ValueError:
    """The refusal of a second hold while the change `payload` waits."""
    try:
        return ChangeAlreadyWaiting(ChangeRequest.from_payload(payload))
    except OutdatedChangeRequest as outdated:
        return ValueError(
            f"A change to {outdated.agent_name} that an older version of Switch "
            "held is already waiting for its owner to confirm it in this room. "
            "Nothing was changed; ask again once it is confirmed, dropped or "
            "expired."
        )


def _readable(payload: dict[str, Any], room_id: str) -> ChangeRequest | None:
    """The change `payload` records, or None, logged, for one an earlier
    version of Switch held, which expired and is left as it was."""
    try:
        return ChangeRequest.from_payload(payload)
    except OutdatedChangeRequest as outdated:
        logger.warning(
            "An agent change to %s in room %s from before this release expired; "
            "its notice is left as it was",
            outdated.agent_name,
            room_id,
        )
        return None


class ChangeAlreadyWaiting(ValueError):
    """Another change to the same agent is already waiting in that room."""

    def __init__(self, waiting: ChangeRequest) -> None:
        super().__init__(
            f"A change to {waiting.agent_name} that {waiting.requested_by} asked "
            "for is already waiting for its owner to confirm it in this room. "
            "Nothing was changed; ask again once it is confirmed, dropped or "
            "expired."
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
    (`agent_change_requests` says which). A change nobody answered in time
    is claimed by the lapse sweep, which says so in the room, and stays
    (`lapsed_at`) for its owner to reopen until another request for the same
    agent replaces it.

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
        # (room id, agent name lowered) -> the change, when it lapses, and
        # whether the lapse sweep has claimed it.
        self._changes: dict[tuple[str, str], _ChangeInMemory] = {}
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

    def hold_change(self, room_id: str, request: ChangeRequest) -> HeldChange:
        """Keep `request` until it is confirmed, dropped or lapses. Refused
        while another change to the same agent waits in the room, so what the
        owner confirms is always what they were shown; one that lapsed is
        replaced, and returned."""
        key = (room_id, request.agent_name.lower())
        held = self._changes.get(key)
        if held is not None and held.expires_at > _wall_now():
            raise ChangeAlreadyWaiting(held.request)
        expires_at = _wall_now() + timedelta(seconds=CHANGE_CONFIRM_SECONDS)
        self._changes[key] = _ChangeInMemory(request, expires_at)
        return HeldChange(expires_at, held.request if held is not None else None)

    def _live(self, room_id: str, agent_name: str) -> _ChangeInMemory | None:
        held = self._changes.get((room_id, agent_name.lower()))
        return held if held is not None and held.expires_at > _wall_now() else None

    def waiting_change(self, room_id: str, agent_name: str) -> ChangeRequest | None:
        """The change to the agent named `agent_name` waiting in this room."""
        held = self._live(room_id, agent_name)
        return held.request if held is not None else None

    def take_change(
        self, room_id: str, agent_name: str, *, nonce: str | None = None
    ) -> ChangeRequest | None:
        """The change waiting in this room, if any, and only the one `nonce`
        names when given; what it returns is used up."""
        held = self._live(room_id, agent_name)
        if held is None or (nonce is not None and held.request.nonce != nonce):
            return None
        del self._changes[(room_id, agent_name.lower())]
        return held.request

    def note_notice(
        self, room_id: str, agent_name: str, nonce: str, event_id: str
    ) -> None:
        """Record the notice posted for the waiting change `nonce` names."""
        held = self._changes.get((room_id, agent_name.lower()))
        if held is not None and held.request.nonce == nonce:
            held.request = replace(held.request, notice_event_id=event_id)

    def _held_by_nonce(
        self, room_id: str, agent_name: str, nonce: str
    ) -> _ChangeInMemory | None:
        held = self._changes.get((room_id, agent_name.lower()))
        return held if held is not None and held.request.nonce == nonce else None

    def _prune(self) -> None:
        now = time.monotonic()
        for key, request in list(self._pending.items()):
            if request.expires <= now:
                del self._pending[key]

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

    async def hold_change_async(
        self, room_id: str, request: ChangeRequest
    ) -> HeldChange:
        if self._session_factory is None:
            return self.hold_change(room_id, request)
        tenant_id = require_tenant_id()
        target_key = request.agent_name.lower()
        async with tenant_session(self._session_factory, tenant_id) as session:
            # A lapsed request for this agent, claimed by the sweep or not
            # yet, gives way to the new one.
            replaced = (
                await session.execute(
                    delete(PendingAgentRequest)
                    .where(
                        PendingAgentRequest.tenant_id == tenant_id,
                        PendingAgentRequest.room_id == room_id,
                        PendingAgentRequest.kind == _KIND_CHANGE,
                        PendingAgentRequest.target_key == target_key,
                        PendingAgentRequest.expires_at <= func.now(),
                    )
                    .returning(PendingAgentRequest.payload)
                )
            ).scalar_one_or_none()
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
                raise _already_waiting(existing)
            try:
                expires_at = (
                    await session.execute(
                        pg_insert(PendingAgentRequest)
                        .values(
                            tenant_id=tenant_id,
                            room_id=room_id,
                            kind=_KIND_CHANGE,
                            target_key=target_key,
                            payload=request.to_payload(),
                            expires_at=func.now()
                            + timedelta(seconds=CHANGE_CONFIRM_SECONDS),
                        )
                        .returning(PendingAgentRequest.expires_at)
                    )
                ).scalar_one()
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
                    raise _already_waiting(raced) from None
                raise
        return HeldChange(
            expires_at,
            _readable(replaced, room_id) if replaced is not None else None,
        )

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

    def _change_where(self, tenant_id: str, room_id: str, agent_name: str) -> tuple:
        return (
            PendingAgentRequest.tenant_id == tenant_id,
            PendingAgentRequest.room_id == room_id,
            PendingAgentRequest.kind == _KIND_CHANGE,
            PendingAgentRequest.target_key == agent_name.lower(),
        )

    async def claim_lapsed_async(self) -> list[tuple[str, ChangeRequest]]:
        """Every change in the bound tenant that went unanswered and nobody
        has claimed yet, with the room it waits in, claimed for the caller to
        say so there. Each is claimed once, by whichever process gets it."""
        if self._session_factory is None:
            now = _wall_now()
            claimed = []
            for (room_id, _name), held in self._changes.items():
                if not held.lapsed and held.expires_at <= now:
                    held.lapsed = True
                    claimed.append((room_id, held.request))
            return claimed
        tenant_id = require_tenant_id()
        stmt = (
            update(PendingAgentRequest)
            .where(
                PendingAgentRequest.tenant_id == tenant_id,
                PendingAgentRequest.kind == _KIND_CHANGE,
                PendingAgentRequest.lapsed_at.is_(None),
                PendingAgentRequest.expires_at <= func.now(),
            )
            .values(lapsed_at=func.now())
            .returning(PendingAgentRequest.room_id, PendingAgentRequest.payload)
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            rows = (await session.execute(stmt)).all()
            await session.commit()
        claimed = []
        for room_id, payload in rows:
            request = _readable(payload, room_id)
            if request is not None:
                claimed.append((room_id, request))
        return claimed

    async def unclaim_lapsed_async(
        self, room_id: str, agent_name: str, nonce: str
    ) -> None:
        """Hand back a lapsed change `claim_lapsed_async` claimed and could
        not announce, for the next pass to try again."""
        if self._session_factory is None:
            held = self._held_by_nonce(room_id, agent_name, nonce)
            if held is not None:
                held.lapsed = False
            return
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(
                update(PendingAgentRequest)
                .where(
                    *self._change_where(tenant_id, room_id, agent_name),
                    PendingAgentRequest.payload["nonce"].astext == nonce,
                )
                .values(lapsed_at=None)
            )
            await session.commit()

    async def lapsed_change_async(
        self, room_id: str, agent_name: str
    ) -> ChangeRequest | None:
        """The change to `agent_name` in this room that went unanswered and
        was announced as expired, for its owner to reopen."""
        if self._session_factory is None:
            held = self._changes.get((room_id, agent_name.lower()))
            return held.request if held is not None and held.lapsed else None
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            payload = (
                await session.execute(
                    select(PendingAgentRequest.payload).where(
                        *self._change_where(tenant_id, room_id, agent_name),
                        PendingAgentRequest.lapsed_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
        return ChangeRequest.from_payload(payload) if payload is not None else None

    async def reopen_change_async(
        self, room_id: str, agent_name: str, nonce: str
    ) -> ReopenedChange | None:
        """Put the lapsed change `nonce` names back, as it was, for another
        `CHANGE_CONFIRM_SECONDS`; None when it is not lapsed (reopened,
        decided or replaced meanwhile)."""
        if self._session_factory is None:
            held = self._held_by_nonce(room_id, agent_name, nonce)
            if held is None or not held.lapsed:
                return None
            held.lapsed = False
            held.expires_at = _wall_now() + timedelta(seconds=CHANGE_CONFIRM_SECONDS)
            return ReopenedChange(held.request, held.expires_at)
        tenant_id = require_tenant_id()
        stmt = (
            update(PendingAgentRequest)
            .where(
                *self._change_where(tenant_id, room_id, agent_name),
                PendingAgentRequest.lapsed_at.is_not(None),
                PendingAgentRequest.payload["nonce"].astext == nonce,
            )
            .values(
                expires_at=func.now() + timedelta(seconds=CHANGE_CONFIRM_SECONDS),
                lapsed_at=None,
            )
            .returning(PendingAgentRequest.payload, PendingAgentRequest.expires_at)
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            row = (await session.execute(stmt)).first()
            await session.commit()
        if row is None:
            return None
        payload, expires_at = row
        return ReopenedChange(ChangeRequest.from_payload(payload), expires_at)

    async def delete_change_async(
        self, room_id: str, agent_name: str, nonce: str
    ) -> None:
        """Forget the change `nonce` names, whatever state it is in."""
        if self._session_factory is None:
            if self._held_by_nonce(room_id, agent_name, nonce) is not None:
                del self._changes[(room_id, agent_name.lower())]
            return
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(
                delete(PendingAgentRequest).where(
                    *self._change_where(tenant_id, room_id, agent_name),
                    PendingAgentRequest.payload["nonce"].astext == nonce,
                )
            )
            await session.commit()
