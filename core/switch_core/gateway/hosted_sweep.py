"""Core's own run of the hosted sweep, on a server with a box cluster.

The sweep (`hosted_controller.sweep_hosted_machines`) also runs on every poll
of `GET /hosted-controller/machines`, but nothing guarantees a poll: with no
box provisioner or controller service deployed, a claimed box would wait for
its box for ever. So Core runs it itself, about once a minute, as owned work:
one process holds it at a time, as with the other sweeps. It's registered only
with a box cluster, so any other server starts no loop and takes no lease for it. Each pass
is independent: one that fails logs a fixed line and the next runs as usual.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import box_cluster_on
from switch_core.config import SwitchConfig
from switch_core.ownership import Fence, OwnedKind, Ownership
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import no_tenant

logger = logging.getLogger(__name__)

HOSTED_SWEEP_KIND = "hosted_sweep"
HOSTED_SWEEP_KEY = "all"
HOSTED_SWEEP_EVERY_SECONDS = 60.0

# More work for each pass, handed in by the wiring (agent management's sweep
# of login checks): run in a transaction of its own, after the machines'.
AlsoSweep = Callable[[AsyncSession, datetime], Awaitable[None]]
# And work that holds no session of its own while it runs (it opens its own,
# and may wait on a mail relay): the box image update sweep. Last in a pass.
AfterSweep = Callable[[datetime], Awaitable[object]]


async def sweep_once(
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
) -> bool:
    """One pass, on a session with no tenant bound, as the controller's poll
    runs it, then `also` in a transaction of its own. Nothing without a box
    cluster (then no box can be claimed). True when it ran."""
    from switch_core.gateway.hosted_controller import sweep_hosted_machines

    current = settings()
    if not box_cluster_on() or current is None:
        return False
    with no_tenant():
        async with session_factory() as session:
            await sweep_hosted_machines(
                session, session_factory, config, current, now()
            )
            await session.commit()
        if also is not None:
            # Its own transaction: a failure here leaves the machines' pass done.
            async with session_factory() as session:
                await also(session, now())
                await session.commit()
        if after is not None:
            await after(now())
    return True


async def hosted_sweep_loop(
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    every_seconds: float = HOSTED_SWEEP_EVERY_SECONDS,
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
) -> None:
    """The sweep about once a minute, for as long as this process holds it."""
    while True:
        await asyncio.sleep(every_seconds)
        try:
            await sweep_once(session_factory, config, settings, also=also, after=after)
        except Exception as exc:
            # A fixed line: no request, machine or error text.
            logger.error("Hosted sweep pass failed (%s)", type(exc).__name__)


def own_hosted_sweep(
    ownership: Ownership,
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
) -> OwnedKind:
    """Register the sweep as owned work, wanted by this process; it runs here
    only while it holds it. Call only with a box cluster."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(
            hosted_sweep_loop(
                session_factory, config, settings, also=also, after=after
            ),
            name="hosted-sweep",
        )
        running[key] = task
        task.add_done_callback(lambda done: ended(key, done))

    def ended(key: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        logger.error("Hosted sweep stopped unexpectedly; restarting")
        launch(key)

    async def start(key: str, fence: Fence) -> None:
        launch(key)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(HOSTED_SWEEP_KIND, start=start, stop=stop)
    kind.want(HOSTED_SWEEP_KEY)
    return kind


def start_hosted_sweep(
    box_cluster: bool,
    ownership: Ownership,
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
) -> OwnedKind | None:
    """What boot calls: the sweep registered with a box cluster, and nothing at
    all (no loop, no kind, no lease) without one."""
    if not box_cluster:
        return None
    return own_hosted_sweep(
        ownership, session_factory, config, settings, also=also, after=after
    )
