"""Core's own run of the hosted sweep, on a server with cloud machines.

The sweep (`hosted_controller.sweep_hosted_machines`) is the only place
Switch's own lifecycle changes to cloud machines are made. It runs here, as
owned work: one process holds it at a time, as with the other sweeps, so it
costs one pass every `HOSTED_SWEEP_EVERY_SECONDS` however many controllers
poll `GET /hosted-controller/machines` and however often, and it runs when
none does (with no box provisioner or controller service deployed, a claimed
box would otherwise wait for its box for ever). It's registered only on a
server with a hosted controller config or a box cluster, so any other server
starts no loop and takes no lease for it. Each pass is independent: one that
fails logs a fixed line and the next runs as usual.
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
# Often enough for the sweep's shortest clock, a warm pool bind's 30 seconds,
# and for a refill or a box a cap held back to be asked for promptly.
HOSTED_SWEEP_EVERY_SECONDS = 15.0

# More work for each pass, handed in by the wiring (agent management's sweep
# of login checks), after the machines'. It opens its own sessions: it spans
# tenants, so it binds each one it works in rather than sharing an unbound
# session, which row-level security refuses to write through.
AlsoSweep = Callable[[async_sessionmaker[AsyncSession], datetime], Awaitable[None]]
# And work that holds no session of its own while it runs (it opens its own,
# and may wait on a mail relay): the box image update sweep, then the owners'
# updates under way (`box_update_now`). Last in a pass.
AfterSweep = Callable[[datetime], Awaitable[object]]


async def sweep_once(
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
    update_now: AfterSweep | None = None,
) -> bool:
    """One pass, on a session with no tenant bound, then `also`, with a box
    cluster only, then `after`. Nothing without a hosted controller config.
    True when it ran.

    Each step stands alone: one that fails is logged with its name and the
    next still runs, so a broken login-check upkeep cannot hold back the box
    image update behind it."""
    from switch_core.gateway.hosted_controller import sweep_hosted_machines

    current = settings()
    if current is None:
        return False

    async def machines() -> None:
        async with session_factory() as session:
            await sweep_hosted_machines(
                session, session_factory, config, current, now()
            )
            await session.commit()

    steps: list[tuple[str, Callable[[], Awaitable[object]]]] = [("machines", machines)]
    if also is not None and box_cluster_on():
        steps.append(("login checks", lambda: also(session_factory, now())))
    if after is not None:
        steps.append(("box image update", lambda: after(now())))
    if update_now is not None:
        steps.append(("update now", lambda: update_now(now())))
    with no_tenant():
        for name, step in steps:
            try:
                await step()
            except Exception as exc:
                # A fixed line: no request, machine or error text.
                logger.error(
                    "Hosted sweep step %r failed (%s)", name, type(exc).__name__
                )
    return True


async def hosted_sweep_loop(
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    every_seconds: float = HOSTED_SWEEP_EVERY_SECONDS,
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
    update_now: AfterSweep | None = None,
) -> None:
    """The sweep about once a minute, for as long as this process holds it."""
    while True:
        await asyncio.sleep(every_seconds)
        try:
            await sweep_once(
                session_factory,
                config,
                settings,
                also=also,
                after=after,
                update_now=update_now,
            )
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
    update_now: AfterSweep | None = None,
) -> OwnedKind:
    """Register the sweep as owned work, wanted by this process; it runs here
    only while it holds it. Call only on a server with cloud machines."""
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(
            hosted_sweep_loop(
                session_factory,
                config,
                settings,
                also=also,
                after=after,
                update_now=update_now,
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
    hosted: bool,
    ownership: Ownership,
    session_factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: Callable[[], HostedControllerSettings | None],
    also: AlsoSweep | None = None,
    after: AfterSweep | None = None,
    update_now: AfterSweep | None = None,
) -> OwnedKind | None:
    """What boot calls: the sweep registered on a server with cloud machines (a
    hosted controller config, or a box cluster), and nothing at all (no loop,
    no kind, no lease) on any other."""
    if not hosted:
        return None
    return own_hosted_sweep(
        ownership,
        session_factory,
        config,
        settings,
        also=also,
        after=after,
        update_now=update_now,
    )
