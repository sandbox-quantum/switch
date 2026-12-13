"""A person's milestones on their way into Switch, each reported once.

`person_milestone` says, for one person, that they reached a step for the
first time, how (`route`) and how long after their account was made. Once
per person per milestone, across restarts and processes: the claim is a row
in `telemetry_milestones`, named by the person's pseudonym (never their
account id, so the table holds nothing to erase) and the milestone.

Reported off the path of whatever reached it: the claim and the account's
age are read in a task of its own, and a failure there costs the milestone,
never the work.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.telemetry.attribution import Attribution
from switch_core.telemetry.deployment import claim_milestone
from switch_core.telemetry.service import TelemetryService, emit_safely_as

logger = logging.getLogger(__name__)

CLAIM_PREFIX = "person_milestone:"

# Each process remembers the claims it has seen taken, so a milestone asked
# about on every message costs a query once per person, not once per message.
# The oldest are forgotten past the bound; one forgotten is only asked again.
_SEEN_MAX = 100_000
_seen: OrderedDict[str, None] = OrderedDict()
# Tasks kept alive until they finish.
_running: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class TemplateRun:
    """The template run this task is making agents for: its template's id,
    or None for a document run without being saved."""

    template_id: str | None


_template_run: ContextVar[TemplateRun | None] = ContextVar(
    "telemetry_template_run", default=None
)


@contextmanager
def making_from_template(template_id: str | None) -> Iterator[None]:
    """Mark the agents registered inside the block as a template run's, for
    `own_agent_created`'s route."""
    token = _template_run.set(TemplateRun(template_id))
    try:
        yield
    finally:
        _template_run.reset(token)


def current_template_run() -> TemplateRun | None:
    return _template_run.get()


def reach(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    person: str | None,
    milestone: str,
    route: str | Callable[[], Awaitable[str]],
    source: str,
) -> None:
    """Report that `person` reached `milestone`, if they have not before.

    `route` is the route, or a coroutine function that works it out, which is
    only called when the milestone is new. `source` is what the work came
    through. Never raises and never waits."""
    if telemetry is None or not telemetry.enabled or person is None:
        return
    ids = telemetry.person_ids(person)
    if ids is None:
        return
    claim = f"{CLAIM_PREFIX}{ids.user_id}:{milestone}"
    if claim in _seen:
        _seen.move_to_end(claim)
        return
    try:
        task = asyncio.get_running_loop().create_task(
            _claim_and_report(
                telemetry, session_factory, person, milestone, route, source, claim
            )
        )
    except RuntimeError:
        return
    _running.add(task)
    task.add_done_callback(_running.discard)


async def _claim_and_report(
    telemetry: TelemetryService,
    session_factory: async_sessionmaker[AsyncSession],
    person: str,
    milestone: str,
    route: str | Callable[[], Awaitable[str]],
    source: str,
    claim: str,
) -> None:
    try:
        taken = await claim_milestone(session_factory, claim)
        _remember(claim)
        if not taken:
            return
        resolved = route if isinstance(route, str) else await route()
        emit_safely_as(
            telemetry,
            "person_milestone",
            # A fact about the person, often reached by someone else's doing
            # (their buddy answering, a teammate posting): never them active.
            Attribution(source=source, person=person, on_behalf=True),  # type: ignore[arg-type]
            {
                "milestone": milestone,
                "route": resolved,
                "seconds_since_signup": await _seconds_since_signup(
                    session_factory, person
                ),
            },
        )
    except Exception:
        logger.warning(
            "Could not report the %s milestone; it is not reported.",
            milestone,
            exc_info=True,
        )


async def _seconds_since_signup(
    session_factory: async_sessionmaker[AsyncSession], person: str
) -> float | None:
    async with session_factory() as session:
        created = (
            await session.execute(select(User.created_at).where(User.id == person))
        ).scalar_one_or_none()
    if not isinstance(created, datetime):
        return None
    at = created if created.tzinfo else created.replace(tzinfo=UTC)
    return max(0.0, round((datetime.now(UTC) - at).total_seconds(), 1))


def _remember(claim: str) -> None:
    _seen[claim] = None
    _seen.move_to_end(claim)
    while len(_seen) > _SEEN_MAX:
        _seen.popitem(last=False)


def forget_seen_for_tests() -> None:
    _seen.clear()
