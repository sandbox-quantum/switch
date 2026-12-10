"""Workspaces left out of product telemetry, by name.

A load test on a live deployment makes thousands of agents and messages that
are nobody's usage, and the message events carry no identifier to take them
out by afterwards. `TELEMETRY_EXCLUDED_WORKSPACES` names the workspaces whose
events are never sent: a JSON list of shell-style patterns matched against a
workspace's name, whatever its case (`["prod-loadtest-*"]`). Empty, as it is
by default, nothing is left out and nothing here runs.

A workspace's name is read once, on its first event, and kept for
`NAME_TTL_SECONDS`, so a workspace renamed to or from a pattern is taken up
within that long. While the first read is under way the workspace's events
are held, not sent and not dropped, and go or are discarded once it answers.
A read that fails sends them: a database in trouble must not cost every
workspace its events.

Anyone who can rename a workspace can name it to match, so set a pattern only
customers would not pick.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from fnmatch import fnmatchcase

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Tenant
from switch_core.db.session_scope import tenant_session

logger = logging.getLogger(__name__)

# How long a workspace's answer is kept before its name is read again.
NAME_TTL_SECONDS = 300.0
# After a read that failed, how long before the next: its events are sent
# meanwhile.
FAILED_READ_BACKOFF_SECONDS = 60.0
# Most events held, over every workspace, while names are being read. Past
# it they are sent: a first read takes milliseconds, so this is only reached
# when the database is not answering.
MAX_HELD = 2000

# A workspace's name by its id, or None when there is no such workspace.
NameOf = Callable[[str], Awaitable[str | None]]


async def workspace_name(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> str | None:
    """`tenant_id`'s name, read bound to it, as row-level security needs."""
    async with tenant_session(session_factory, tenant_id) as session:
        name: str | None = await session.scalar(
            select(Tenant.name).where(Tenant.id == tenant_id)
        )
        return name


class ExcludedWorkspaces:
    """Which workspaces' events are not sent (`TELEMETRY_EXCLUDED_WORKSPACES`)."""

    def __init__(
        self,
        patterns: Sequence[str],
        name_of: NameOf,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._patterns = tuple(p.strip().lower() for p in patterns if p.strip())
        self._name_of = name_of
        self._clock = clock
        # Workspace id to (excluded, when the answer goes stale).
        self._known: dict[str, tuple[bool, float]] = {}
        self._reading: set[str] = set()
        self._held: dict[str, list[Callable[[], None]]] = {}
        self._held_count = 0
        # Kept so a read is not collected before it finishes.
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def on(self) -> bool:
        """Whether any pattern is set. Off, nothing is read or held."""
        return bool(self._patterns)

    def matches(self, name: str | None) -> bool:
        """Whether a workspace called `name` is left out."""
        if not name:
            return False
        lowered = name.strip().lower()
        return any(fnmatchcase(lowered, pattern) for pattern in self._patterns)

    async def excluded(self, workspace_id: str) -> bool:
        """Whether `workspace_id` is left out, reading its name if it is not
        known or has gone stale. A read that fails raises: the caller decides
        what a workspace it could not read counts as."""
        if not self.on:
            return False
        known = self._known.get(workspace_id)
        if known is not None and self._clock() < known[1]:
            return known[0]
        answer = self.matches(await self._name_of(workspace_id))
        self._known[workspace_id] = (answer, self._clock() + NAME_TTL_SECONDS)
        return answer

    def send_unless_excluded(
        self, workspace_id: str | None, send: Callable[[], None]
    ) -> None:
        """Call `send` now for a workspace known not to be left out (or for
        an event of no workspace), never for one that is, and once its name
        has been read for one not yet known. Never blocks."""
        if not self.on or workspace_id is None:
            send()
            return
        known = self._known.get(workspace_id)
        if known is not None:
            excluded, stale_at = known
            if self._clock() >= stale_at:
                # The last answer stands while the name is read again.
                self._read(workspace_id)
            if not excluded:
                send()
            return
        if self._held_count >= MAX_HELD or not self._read(workspace_id):
            send()
            return
        self._held.setdefault(workspace_id, []).append(send)
        self._held_count += 1

    def _read(self, workspace_id: str) -> bool:
        """Start reading `workspace_id`'s name unless a read is under way.
        False where there is no event loop to read it on."""
        if workspace_id in self._reading:
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._reading.add(workspace_id)
        task = loop.create_task(self._settle(workspace_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _settle(self, workspace_id: str) -> None:
        try:
            answer = self.matches(await self._name_of(workspace_id))
            stale_at = self._clock() + NAME_TTL_SECONDS
        except Exception:
            # Sent rather than lost; whatever was known before stands.
            previous = self._known.get(workspace_id)
            answer = previous[0] if previous is not None else False
            stale_at = self._clock() + FAILED_READ_BACKOFF_SECONDS
            logger.warning(
                "Could not read a workspace's name to tell whether its telemetry "
                "is left out (TELEMETRY_EXCLUDED_WORKSPACES); its events are %s "
                "meanwhile.",
                "left out, as before" if answer else "sent",
                exc_info=True,
            )
        finally:
            self._reading.discard(workspace_id)
        self._known[workspace_id] = (answer, stale_at)
        held = self._held.pop(workspace_id, [])
        self._held_count -= len(held)
        if answer:
            return
        for send in held:
            send()
