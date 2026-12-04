"""Runs: the rooms agents create, kept as a tree a person can see and stop.

Every room an agent creates records the room it was working in and the root
of its run. Before anything is created, the server refuses what cannot work:
a second creation while one is in flight, a room in a paused or stopped run,
a kickoff a mentioned agent would ignore, and the same kickoff again on one
path, which pauses the run until someone lets it continue. A kickoff an
agent posts carries the run so far, so the agents it wakes can decline to
repeat a step.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel
from sqlalchemy import func, select

from switch_core.addressing import can_address, parse_policy
from switch_core.agent_refusals import AgentRefused
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import OnBehalfOf
from switch_core.clients.mentions import mention_regex, mentionable_text
from switch_core.db.models import require_tenant_id
from switch_core.db.tenant_session import CrossTenantIdentityMapError
from switch_core.tenant_context import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.clients.client_lifecycle_service import ClientLifecycleService
    from switch_core.db.models import Agent, Room
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.room_store import RoomStore

logger = logging.getLogger(__name__)

RunState = Literal["running", "paused", "stopped"]


class RunRefused(AgentRefused):
    """A room an agent asked for that was not created, and why. The message
    is written for the agent: it says what happened and what to do next."""


class RunControl(BaseModel):
    """The state kept on a run's root. Absent means running."""

    state: RunState
    reason: str | None = None
    # Who changed it last; None when the server paused the run itself.
    by_user_id: str | None = None
    by_name: str | None = None
    at: datetime
    # When a person last let a paused run continue. A repeat is only a repeat
    # of a room made after this, so each Continue allows one more round.
    resumed_at: datetime | None = None
    # The room the paused request would have repeated, and where the agent
    # that made it was working: Continue wakes that agent there to go on.
    repeat_of: str | None = None
    paused_in: str | None = None
    paused_agent_name: str | None = None


def run_control(room: Room) -> RunControl | None:
    return RunControl.model_validate(room.run_control) if room.run_control else None


@dataclass(frozen=True)
class AgentOrigin:
    """An agent creating rooms, and where they go in its run.

    ``parent_room_id`` is the room the agent is working in, and ``run_id`` the
    root of that room's run. Both are None for an agent working in no room:
    what it creates starts a run of its own. ``trace`` is the run so far, as
    the agents a kickoff wakes are shown it.
    """

    agent_id: str
    agent_name: str
    owner_id: str | None
    owner_name: str | None
    parent_room_id: str | None
    run_id: str | None
    trace: str | None = None

    @property
    def headline_name(self) -> str:
        """How a kickoff names who it speaks for: the agent, and whose it is,
        without an @ so the agent does not wake on its own kickoff."""
        if self.owner_name is None:
            return self.agent_name
        return f"{self.agent_name}, {self.owner_name}'s agent"

    @property
    def owner_label(self) -> str:
        return self.owner_name or "The agent's owner"


# How the run so far starts when it is appended to a kickoff (see `_trace`).
# People read the kickoff too, so it says who the history is for.
TRACE_OPENING = "Note for the agents: this room is part of a run that started in "


def kickoff_fingerprint(text: str) -> str:
    """The same request, however it is spaced or capitalised, and without the
    run history an agent may have copied from the kickoff it received."""
    request = text.split(TRACE_OPENING, 1)[0]
    normalised = " ".join(request.split()).casefold()
    return hashlib.sha256(normalised.encode()).hexdigest()


def mentioned(text: str, name: str, alias: str | None) -> bool:
    body = mentionable_text(text)
    if mention_regex(name).search(body):
        return True
    return alias is not None and mention_regex(alias).search(body) is not None


def _run_of(parent: Room) -> str | None:
    """The run a room created from inside ``parent`` joins: the parent's run,
    or the parent itself when it roots one (a template a person ran, or a room
    an agent created). None for an ordinary room a person made: the new room
    starts a run of its own."""
    if parent.run_id is not None:
        return parent.run_id
    if parent.template_name is not None or parent.created_by_agent_id is not None:
        return parent.id
    return None


class RunService:
    """Keeps runs: checks an agent's request against its run, records where
    the room goes, and lets a person pause, continue or stop a run."""

    def __init__(
        self,
        *,
        room_store: RoomStore,
        agent_store: AgentStore,
        session_factory: async_sessionmaker[AsyncSession],
        client_lifecycle: ClientLifecycleService | None = None,
    ) -> None:
        self._room_store = room_store
        self._agent_store = agent_store
        self._session_factory = session_factory
        self._client_lifecycle = client_lifecycle

    # ── An agent creating rooms ───────────────────────────────────────────

    @asynccontextmanager
    async def agent_creating(
        self,
        agent: Agent,
        *,
        owner_name: str | None,
        from_room_id: str | None,
        kickoffs: list[tuple[str, list[str], dict[str, str]]] | None = None,
        pending: dict[str, tuple[dict[str, Any] | None, str]] | None = None,
    ) -> AsyncIterator[AgentOrigin]:
        """Hold the agent's one creation slot while its rooms are made.

        Everything that can refuse the request is checked here, before the
        caller creates anything, so a request is made whole or not at all.
        ``kickoffs`` lists each kickoff the request would post, with the
        agents in its room and their aliases (agent name to alias).
        ``pending`` names the agents the request creates before its rooms,
        with the addressing policy each will have and its owner, so a kickoff
        is checked against them too.
        """
        async with self._one_at_a_time(agent.id):
            origin = await self._origin(agent, owner_name, from_room_id)
            tenant_id = (
                self._agent_tenant_id(agent)
                if origin.parent_room_id is not None or origin.run_id is not None
                else None
            )
            await self._check_open(origin, tenant_id=tenant_id)
            hashes = [kickoff_fingerprint(text) for text, _, _ in kickoffs or []]
            await self._check_repeat(origin, hashes, tenant_id=tenant_id)
            await self._check_audience(agent, kickoffs or [], pending or {})
            if kickoffs:
                origin = replace(
                    origin, trace=await self._trace(origin, tenant_id=tenant_id)
                )
            yield origin

    @asynccontextmanager
    async def _one_at_a_time(self, agent_id: str) -> AsyncIterator[None]:
        """At most one room creation per agent at once, across every server
        process. A session-level advisory lock, held on one connection for as
        long as the creation runs and released with it, or with the
        connection if the process dies."""
        key = func.hashtext(f"agent-room-create:{agent_id}")
        async with self._session_factory() as session:
            got = (
                await session.execute(select(func.pg_try_advisory_lock(key)))
            ).scalar()
            if not got:
                raise RunRefused(
                    "busy",
                    "You are already creating a room. Wait for it to finish, "
                    "then try again.",
                )
            try:
                yield
            finally:
                await session.execute(select(func.pg_advisory_unlock(key)))

    def _agent_tenant_id(self, agent: Agent) -> str | None:
        bound_tenant_id = current_tenant_id()
        agent_tenant_id = getattr(agent, "tenant_id", None)
        if not isinstance(agent_tenant_id, str):
            agent_tenant_id = None
        if (
            bound_tenant_id is not None
            and agent_tenant_id is not None
            and bound_tenant_id != agent_tenant_id
        ):
            return None
        if agent_tenant_id is not None:
            return agent_tenant_id
        return require_tenant_id()

    async def _get_room(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        tenant_id: str | None = None,
    ) -> Room | None:
        expected_tenant_id = (
            tenant_id if tenant_id is not None else require_tenant_id()
        )
        bound_tenant_id = current_tenant_id()
        if bound_tenant_id is not None and expected_tenant_id != bound_tenant_id:
            return None
        try:
            room = await self._room_store.get(session, room_id)
        except CrossTenantIdentityMapError:
            return None
        if room is None or getattr(room, "tenant_id", None) != expected_tenant_id:
            return None
        return room

    async def _path_to_root(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        tenant_id: str | None = None,
    ) -> list[Room]:
        expected_tenant_id = (
            tenant_id if tenant_id is not None else require_tenant_id()
        )
        bound_tenant_id = current_tenant_id()
        if bound_tenant_id is not None and expected_tenant_id != bound_tenant_id:
            return []
        if hasattr(self._room_store, "path_to_root"):
            try:
                raw_path = await self._room_store.path_to_root(session, room_id)
            except CrossTenantIdentityMapError:
                return []
            path: list[Room] = []
            for room in raw_path:
                if getattr(room, "tenant_id", None) != expected_tenant_id:
                    break
                path.append(room)
            return path
        path = []
        current: str | None = room_id
        while current is not None and len(path) < 1000:
            candidate = await self._get_room(
                session, current, tenant_id=expected_tenant_id
            )
            if candidate is None:
                break
            path.append(candidate)
            current = getattr(candidate, "parent_room_id", None)
        return path

    async def _origin(
        self, agent: Agent, owner_name: str | None, from_room_id: str | None
    ) -> AgentOrigin:
        parent = None
        run_id = None
        if from_room_id is not None:
            tenant_id = self._agent_tenant_id(agent)
            if tenant_id is not None:
                async with self._session_factory() as session:
                    parent = await self._get_room(
                        session, from_room_id, tenant_id=tenant_id
                    )
                    if parent is not None:
                        run_id = _run_of(parent)
                        if run_id is not None and run_id != parent.id:
                            try:
                                root = await self._room_store.get(session, run_id)
                            except CrossTenantIdentityMapError:
                                run_id = None
                            else:
                                if (
                                    root is not None
                                    and getattr(root, "tenant_id", None) != tenant_id
                                ):
                                    run_id = None
        return AgentOrigin(
            agent_id=agent.id,
            agent_name=agent.name,
            owner_id=agent.owner_id,
            owner_name=owner_name,
            parent_room_id=parent.id if parent else None,
            run_id=run_id,
        )

    async def _check_open(
        self, origin: AgentOrigin, *, tenant_id: str | None = None
    ) -> None:
        if origin.run_id is None:
            return
        async with self._session_factory() as session:
            root = await self._get_room(session, origin.run_id, tenant_id=tenant_id)
        control = run_control(root) if root is not None else None
        if control is None or control.state == "running":
            return
        if control.state == "paused":
            raise RunRefused(
                "run_paused",
                f"Nothing was created: this run is paused. {control.reason} "
                f"The owner can let it continue from Templates in Switch Console.",
            )
        raise RunRefused(
            "run_stopped",
            f"Nothing was created: this run was stopped by "
            f"{control.by_name or 'its owner'}. No more rooms can be created in it.",
        )

    async def _check_repeat(
        self,
        origin: AgentOrigin,
        hashes: list[str],
        *,
        tenant_id: str | None = None,
    ) -> None:
        if origin.parent_room_id is None or origin.run_id is None or not hashes:
            return
        async with self._session_factory() as session:
            path = await self._path_to_root(
                session, origin.parent_room_id, tenant_id=tenant_id
            )
            root = await self._get_room(session, origin.run_id, tenant_id=tenant_id)
            if not path or root is None:
                return
            control = run_control(root)
            resumed_at = control.resumed_at if control else None
            repeated = next(
                (
                    room
                    for room in path
                    if room.created_by_agent_id == origin.agent_id
                    and room.kickoff_hash in hashes
                    and (
                        resumed_at is None
                        or cast(datetime, room.created_at) > resumed_at
                    )
                ),
                None,
            )
            if repeated is None:
                return
            reason = (
                f"{origin.agent_name} asked for a room with the same kickoff as "
                f'"{repeated.name}", which it already created on this path.'
            )
            await self._room_store.set_run_control(
                session,
                origin.run_id,
                RunControl(
                    state="paused",
                    reason=reason,
                    at=(
                        await session.execute(select(func.clock_timestamp()))
                    ).scalar_one(),
                    resumed_at=resumed_at,
                    repeat_of=repeated.id,
                    paused_in=origin.parent_room_id,
                    paused_agent_name=origin.agent_name,
                ).model_dump(mode="json"),
            )
            await session.commit()
            parent = await self._get_room(
                session, origin.parent_room_id, tenant_id=tenant_id
            )
        if parent is not None:
            await self._notice(
                parent,
                f"Paused this run: {reason} {origin.owner_label} can let it "
                f"continue from Templates in Switch Console.",
            )
        raise RunRefused(
            "repeat",
            f"Nothing was created, and the run is paused: {reason} If this is a "
            f"new step, say how it differs and ask {origin.owner_name or 'your owner'} "
            f"to let the run continue from Templates in Switch Console.",
        )

    async def _check_audience(
        self,
        agent: Agent,
        kickoffs: list[tuple[str, list[str], dict[str, str]]],
        pending: dict[str, tuple[dict[str, Any] | None, str]],
    ) -> None:
        """Every agent a kickoff mentions must accept this agent, or the room
        would be made and nobody would start work in it."""
        refused: list[str] = []
        async with self._session_factory() as session:
            for text, names, aliases in kickoffs:
                for name in names:
                    if name == agent.name or not mentioned(
                        text, name, aliases.get(name)
                    ):
                        continue
                    target_owner_id: str | None
                    if name in pending:
                        stored, target_owner_id = pending[name]
                    else:
                        target = await self._agent_store.get_by_name(session, name)
                        if target is None:
                            continue
                        stored, target_owner_id = (
                            target.addressing_policy,
                            target.owner_id,
                        )
                    policy = parse_policy(stored)
                    if policy.is_open() or can_address(
                        policy,
                        # A rule scoped to a room or group cannot name a room
                        # that does not exist yet.
                        room_id="",
                        group_id=None,
                        sender_kind="agent",
                        sender_id=agent.id,
                        sender_user_ids=[],
                        sender_owner_user_id=await acting_owner_id(session, agent),
                        owner_user_id=target_owner_id,
                    ):
                        continue
                    if name not in refused:
                        refused.append(name)
        if not refused:
            return
        created = [name for name in refused if name in pending]
        existing = [name for name in refused if name not in pending]
        reasons: list[str] = []
        if existing:
            listed = ", ".join(existing)
            reasons.append(
                f"the kickoff mentions {listed}, and "
                f"{'it does' if len(existing) == 1 else 'they do'} not accept "
                f"messages from {agent.name}. Ask their owner to let {agent.name} "
                "address them (in Switch Console, the agent's 'Who can talk to "
                "your agent'), or leave them out of the kickoff"
            )
        if created:
            listed = ", ".join(created)
            reasons.append(
                f"the kickoff mentions {listed}, which this run creates answering "
                f"only its owner, so {agent.name}'s kickoff would not reach "
                f"{'it' if len(created) == 1 else 'them'}. Give "
                f"{'its entry' if len(created) == 1 else 'their entries'} "
                "`addressing: owner-agents` (or `anyone`) in the template, or "
                "leave them out of the kickoff"
            )
        raise RunRefused(
            "kickoff_ignored",
            "Nothing was created: "
            + "; ".join(reasons)
            + ". Nobody would start work in the room (kickoff_ignored).",
        )

    async def _trace(
        self, origin: AgentOrigin, *, tenant_id: str | None = None
    ) -> str | None:
        """The run so far, top down, as the woken agents are shown it."""
        if origin.parent_room_id is None:
            return None
        expected_tenant_id = (
            tenant_id if tenant_id is not None else require_tenant_id()
        )
        async with self._session_factory() as session:
            path = list(
                reversed(
                    await self._path_to_root(
                        session, origin.parent_room_id, tenant_id=expected_tenant_id
                    )
                )
            )
            if not path:
                return None
            agent_ids = {r.created_by_agent_id for r in path if r.created_by_agent_id}
            names = {
                a.id: a.name
                for a in [
                    await self._agent_store.get(session, i)
                    for i in agent_ids
                    if hasattr(self._agent_store, "get")
                ]
                if a is not None
                and getattr(a, "tenant_id", expected_tenant_id) == expected_tenant_id
            }
        lines = []
        for i, room in enumerate(path, start=1):
            who = (
                f"created by {names.get(room.created_by_agent_id, 'an agent')}"
                if room.created_by_agent_id
                else "a person's room"
            )
            about = f": {room.description}" if room.description else ""
            lines.append(f"{i}. {room.name} ({who}){about}")
        lines.append(f"{len(path) + 1}. this room (created by {origin.agent_name})")
        return (
            f"{TRACE_OPENING}{path[0].name}. So far:\n"
            + "\n".join(lines)
            + "\nIf you are asked to repeat a step that already ran, say so here "
            "and stop, rather than creating another room."
        )

    # ── A person controlling a run ────────────────────────────────────────

    async def may_control(
        self, session: AsyncSession, root_id: str, *, user_id: str, is_admin: bool
    ) -> bool:
        """Admins, the owner of an agent that created rooms in the run, and
        the person who ran the template that started it."""
        tenant_id = require_tenant_id()
        rooms = (
            await self._room_store.run_rooms(session, root_id)
            if hasattr(self._room_store, "run_rooms")
            else []
        )
        root = next((r for r in rooms if r.id == root_id), None)
        if root is None and hasattr(self._room_store, "get"):
            try:
                candidate = await self._room_store.get(session, root_id)
            except CrossTenantIdentityMapError:
                return False
            if candidate is not None and isinstance(
                getattr(candidate, "tenant_id", None), str
            ):
                root = candidate
        if root is None or root.tenant_id != tenant_id:
            return False
        if is_admin:
            return True
        return any(
            room.tenant_id == tenant_id
            and room.created_by == user_id
            and (room.created_by_agent_id is not None or room.template_name is not None)
            for room in rooms
        )

    async def set_state(
        self,
        root_id: str,
        state: Literal["running", "stopped"],
        *,
        user_id: str,
        user_name: str,
    ) -> None:
        """Continue a paused run, or stop a run. Stopping keeps its rooms."""
        tenant_id = require_tenant_id()
        async with self._session_factory() as session:
            root = await self._room_store.get(session, root_id)
            if root is None or root.tenant_id != tenant_id:
                raise LookupError(root_id)
            current = run_control(root)
            if current is not None and current.state == "stopped":
                raise RunRefused("run_stopped", "This run is already stopped.")
            # The database's clock, the one rooms are stamped with: a room made
            # after this Continue must compare as later, whatever the app
            # server's clock says.
            now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            control = RunControl(
                state=state,
                reason=None,
                by_user_id=user_id,
                by_name=user_name,
                at=now,
                resumed_at=now
                if state == "running"
                else (current.resumed_at if current else None),
            )
            await self._room_store.set_run_control(
                session, root_id, control.model_dump(mode="json")
            )
            await session.commit()
            rooms = await self._room_store.run_rooms(session, root_id)
        if state == "stopped":
            text = (
                f"{user_name} stopped this run. Agents can no longer create rooms "
                "in it; the rooms stay as they are."
            )
            for room in rooms:
                if room.archived_at is None:
                    await self._notice(room, text)
        elif current is not None and current.state == "paused":
            paused_in = next((r for r in rooms if r.id == current.paused_in), None)
            if paused_in is not None and current.paused_agent_name:
                await self._resume(
                    paused_in,
                    current.paused_agent_name,
                    user_id=user_id,
                    user_name=user_name,
                )

    async def _resume(
        self, room: Room, agent_name: str, *, user_id: str, user_name: str
    ) -> None:
        """Wake the agent whose request paused the run, in the room it was
        working in, so the sequence carries on without anyone asking it
        again. Said with the authority of the person who let it continue, so
        the agent's addressing judges them, not the platform."""
        text = (
            f"@{agent_name} {user_name} let this run continue. Go ahead with "
            "the room you asked for."
        )
        admin = self._admin(room)
        if admin is None:
            return
        try:
            await admin.send_platform_message(
                room.transport_room_id,
                text,
                on_behalf_of=OnBehalfOf(user_id, user_name),
            )
        except Exception:  # noqa: BLE001 - the run is running either way
            logger.warning("Could not wake the agent in %s", room.id, exc_info=True)

    def _admin(self, room: Room) -> SystemActor | None:
        if self._client_lifecycle is None:
            return None
        admins = self._client_lifecycle.get_by_type("admin", room.tenant_id)
        return next((c for c in admins if isinstance(c, SystemActor)), None)

    async def _notice(self, room: Room, text: str) -> None:
        """Best effort: the state has changed whether or not the note lands."""
        admin = self._admin(room)
        if admin is None:
            return
        try:
            await admin.send_notice(room.transport_room_id, text)
        except Exception:  # noqa: BLE001 - a note is not worth failing a stop
            logger.warning("Could not post a run notice in %s", room.id, exc_info=True)
