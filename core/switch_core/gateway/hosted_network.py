"""Where each hosted agents v2 box connects, as security events.

The box cluster's squid logs one line per request a box makes. The network
reporter beside it (`switch-network-report`, the hosted controller image) sums
them per box every minute and posts one report for the whole cluster here, on
its own bearer (`network_report_token`, accepted on this route alone). This writes one
log-only security event per box per report (`security.hosted.box_network`),
with the machine and its owner: the box's totals, how many distinct hosts it
reached, and its busiest hosts by id (at most `MAX_HOSTS`, the rest summed). The log
pipeline alerts per box on upload volume, fan-out to many hosts or refusals, as
it does for agents in rooms. A host is named only by the reporter's random id,
never by its name. So Core gets one small request a minute per squid replica,
however many boxes there are, and the log a line per box per replica a minute.

Nothing is stored for a report. Squid names a box by its proxy login, which is derived from
the box's namespace: `box-k1-…` for a box-keyed box (the box's keyed id) and
`k1-…` for an older person-keyed one (the owner's keyed id). Core alone holds
the key that turns a machine or person into those ids, so it resolves them
here. A box it can't resolve (gone, or a pool box with no owner yet) is still
logged, by its squid id.

A threat-list hit is the exception, and the only place a host name reaches
Core: a request squid refused because its host is on a list whose host category
has the policy `halt` (the box cluster's threat lists: a feed of malicious
domains in squid itself, and the DNS Firewall's managed lists, whose answers
squid recognises by address). The reporter posts each such hit at once to
`/hosted-network/threat`, on a second bearer of its own
(`egress_threat_token`, accepted on that route alone). Core then, for the box's
owner, does what `switch-suspend user` does: an operator's suspension, which no
workspace or organization admin can lift, so their sessions end, their agents
are suspended and their box stops at once; and it stops the box that asked, if
that is another one of theirs. Each hit writes one server audit event,
`hosted.box_egress_threat`, naming the box, its owner, the host and the list,
and what came of it; its security line pages. An operator reviews and lifts the
suspension with `switch-suspend user EMAIL --lift`.

A halt is idempotent: a hit for an owner the operator has already suspended
runs the suspension again, which finishes one that failed part-way (agents in
a workspace not yet reached, the effects, the box) and suspends nothing new,
and stops the box. It is bounded too: at most `MAX_HALTS_PER_HOUR` owners
halted this way across the server in an hour. A new halt first takes a slot,
a `halting` audit event, in a short transaction under an advisory lock, and
the slots of the last hour are counted by distinct owner whatever came of
each halt, so a stolen bearer can't shut everyone out, even when halts keep
failing after the account is suspended. Past that, the hit is still recorded
(and pages) and the call is refused with a 429 for a person to act on. A box
Core can't name is recorded and refused with a 404, which pages too.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import secrets
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.suspension import Suspender, suspend_user
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import CloudMachine, ServerAuditEvent, User
from switch_core.db.stores.hosted_machine_store import stop_box_as_suspended
from switch_core.gateway.dependencies import get_session_factory
from switch_core.gateway.hosted_controller import _refuse
from switch_core.gateway.hosted_machines import controller_settings
from switch_core.gateway.suspension import installed_suspension_effects
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hosted-network")

# A box's squid id: `box-k1-<16 hex>` (box-keyed) or `k1-<16 hex>` (person-keyed).
BOX_ID = r"^(box-)?k1-[0-9a-f]{16}$"
# A host as the reporter names it: a random id it keeps in memory (it never sends a hostname).
HOST_MAX_LENGTH = 32
# The busiest hosts a box's line names; the reporter sums the rest.
MAX_HOSTS = 10
# Boxes per post. The reporter splits a window with more across several posts
# (`network_report.POST_MAX_BOXES`), so a large one is never one huge body.
MAX_BOXES = 2000
COUNT = Field(ge=0, le=1 << 50)


# Requests by the box cluster's host category, each with the policy squid applied to it: `block` (refused, counted
# in `denied` too), `halt` (a threat list: refused like `block`, and each hit also posted to `/threat`), `watch` (let
# through, alerted on) or `allow` (let through). squid takes at most 32 categories. Empty from a reporter that
# doesn't count them.
class CategoryCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: int = COUNT
    policy: Literal["block", "halt", "watch", "allow"]


Categories = Annotated[
    dict[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")],
        CategoryCount,
    ],
    Field(max_length=32),
]


def _total(categories: dict[str, CategoryCount], policy: str) -> int:
    return sum(c.requests for c in categories.values() if c.policy == policy)


class HostTotals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1, max_length=HOST_MAX_LENGTH)
    requests: int = COUNT
    denied: int = COUNT
    bytes_up: int = COUNT
    bytes_down: int = COUNT
    categories: Categories = Field(default_factory=dict)


class BoxNetwork(BaseModel):
    model_config = ConfigDict(extra="forbid")

    box: str = Field(pattern=BOX_ID)
    requests: int = COUNT
    denied: int = COUNT
    bytes_up: int = COUNT
    bytes_down: int = COUNT
    categories: Categories = Field(default_factory=dict)
    # Every host the box reached in the window, the controller's login and
    # the agents' together; `hosts` names the busiest of them.
    distinct_hosts: int = COUNT
    hosts: list[HostTotals] = Field(max_length=MAX_HOSTS)


class NetworkReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_seconds: int = Field(ge=1, le=3600)
    boxes: list[BoxNetwork] = Field(max_length=MAX_BOXES)
    # Requests squid logged without a box's login (refused before any box's
    # rule): counted, so a gap is visible rather than silent.
    unattributed_requests: int = COUNT
    # Windows the reporter couldn't send and dropped (Core unreachable).
    dropped_windows: int = Field(default=0, ge=0, le=1_000_000)


async def network_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate the network reporter, on a session with no tenant bound.
    With no `network_report_token` configured, every call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.network_report_token
    if token is None or not secrets.compare_digest(
        supplied, "Bearer " + token.get_secret_value()
    ):
        _refuse(request, supplied, route="hosted_network")
    with no_tenant():
        async with factory() as session:
            yield session


async def _all_box_names(
    session: AsyncSession, key: KeyedIdKey
) -> dict[str, tuple[str, str]]:
    """Every live box's squid ids, to (machine id, owner id): a box-keyed box by its current generation's keyed id
    (`box_identity`, so a box made again after a migration retry is still found), a person-keyed one by its
    owner's."""
    rows = (
        await session.execute(
            select(
                CloudMachine.id, CloudMachine.owner_id, CloudMachine.box_generation
            ).where(CloudMachine.backend == "box", CloudMachine.state != "deleted")
        )
    ).all()
    names: dict[str, tuple[str, str]] = {}
    for machine_id, owner_id, generation in rows:
        names["box-" + box_keyed_id_at(key, machine_id, generation)] = (
            machine_id,
            owner_id,
        )
        names[key.keyed_id(KeyedIdKind.USER, owner_id)] = (machine_id, owner_id)
    return names


#: How long the squid ids built for one report are used for the next: a window's report comes in many posts (up to
#: 2,000 boxes each), and each would otherwise read every box and work out two keyed ids for each.
BOX_NAMES_TTL_S = 60.0
#: A box a post names that isn't in them (made since) builds them again, at most this often.
BOX_NAMES_MISS_S = 10.0


class BoxNames:
    """The squid ids of every live box, built once and used for the posts of a window (`BOX_NAMES_TTL_S`). Kept on the
    app, so each app (and test) has its own."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self._key: KeyedIdKey | None = None
        self._names: dict[str, tuple[str, str]] = {}
        self._built_at = -math.inf
        self.builds = 0

    def _usable(self, key: KeyedIdKey, boxes: set[str], now: float) -> bool:
        age = now - self._built_at
        if key is not self._key or age >= BOX_NAMES_TTL_S:
            return False
        return age < BOX_NAMES_MISS_S or boxes <= self._names.keys()

    async def resolve(
        self, session: AsyncSession, key: KeyedIdKey, boxes: set[str]
    ) -> dict[str, tuple[str, str]]:
        if not self._usable(key, boxes, self._clock()):
            async with self._lock:
                now = self._clock()
                if not self._usable(
                    key, boxes, now
                ):  # another post may have built them meanwhile
                    self._names = await _all_box_names(session, key)
                    self._key, self._built_at = key, now
                    self.builds += 1
        return {box: self._names[box] for box in boxes if box in self._names}


async def resolve_boxes(
    session: AsyncSession, boxes: set[str], names: BoxNames | None = None
) -> dict[str, tuple[str, str]]:
    """Squid id to (machine id, owner id), for the boxes Core can name (`_all_box_names`), from `names` when given
    (the app's, built once a window), else read now."""
    key = process_keyed_id_key()
    if key is None or not boxes:
        return {}
    if names is None:
        found = await _all_box_names(session, key)
        return {box: found[box] for box in boxes if box in found}
    return await names.resolve(session, key, boxes)


def box_names_of(request: Request) -> BoxNames:
    names = getattr(request.app.state, "hosted_network_box_names", None)
    if names is None:
        names = request.app.state.hosted_network_box_names = BoxNames()
    return names


@router.post("/report", status_code=204)
async def report(
    body: NetworkReport,
    request: Request,
    session: Annotated[AsyncSession, Depends(network_session)],
) -> Response:
    owners = await resolve_boxes(
        session, {box.box for box in body.boxes}, box_names_of(request)
    )
    for box in body.boxes:
        machine_id, owner_id = owners.get(box.box, (None, None))
        named = box.hosts
        log_security_event(
            SecuritySignal.HOSTED_BOX_NETWORK,
            tenant_id=None,
            actor_user_id=owner_id,
            target_type="cloud_machine",
            target_id=machine_id,
            agent_id=None,
            room_id=None,
            details={
                "box": box.box,
                "window_seconds": body.window_seconds,
                "requests": box.requests,
                "denied": box.denied,
                "categories": json.dumps(
                    {name: c.model_dump() for name, c in box.categories.items()},
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                # What the monitors sum: requests refused by a category (threat lists' included), and in watch
                # categories. Threat-list hits are also `halted_total`; each one was posted to `/threat` on its own.
                "blocked_total": _total(box.categories, "block")
                + _total(box.categories, "halt"),
                "halted_total": _total(box.categories, "halt"),
                "watched_total": _total(box.categories, "watch"),
                "bytes_up": box.bytes_up,
                "bytes_down": box.bytes_down,
                "distinct_hosts": box.distinct_hosts,
                "other_hosts": max(box.distinct_hosts - len(named), 0),
                "hosts": json.dumps(
                    [h.model_dump() for h in named], separators=(",", ":")
                ),
            },
        )
    if body.unattributed_requests or body.dropped_windows:
        log_security_event(
            SecuritySignal.HOSTED_BOX_NETWORK_UNATTRIBUTED,
            tenant_id=None,
            actor_user_id=None,
            target_type="egress_proxy",
            target_id=None,
            agent_id=None,
            room_id=None,
            details={
                "requests": body.unattributed_requests,
                "dropped_windows": body.dropped_windows,
                "window_seconds": body.window_seconds,
            },
        )
    return Response(status_code=204)


# ── Threat-list hits ─────────────────────────────────────────────────────────

# Owners this route may suspend across the server in an hour. A real outbreak
# past it is a person's to handle: every hit still pages.
MAX_HALTS_PER_HOUR = 10
HALT_WINDOW = timedelta(hours=1)
HALT_LOCK = "switch.hosted_network:egress_threat_halts"
HALT_LOCK_TIMEOUT_S = 15
# What the suspension says to whoever reads it (the person's workspace admins
# among them); the host and the list are in the audit event only.
HALT_REASON = (
    "Automatic halt: this person's hosted box asked for a host on a threat "
    "list. The server's operator reviews it and lifts the suspension."
)
OPERATOR = Suspender(user_id=None, role="operator")
# A host as squid logs it for a CONNECT or a GET, never a URL: a name (or an
# IPv4 address, which reads as one), or an IP literal, IPv6 bracketed or not.
# The reporter checks a hit's host the same way before sending it
# (`network_report.threat_host`).
THREAT_NAME = re.compile(
    r"^[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62}))*\.?$"
)


def threat_host(value: str) -> str:
    if THREAT_NAME.fullmatch(value):
        return value
    bracketed = value.startswith("[") and value.endswith("]")
    literal = value[1:-1] if bracketed else value
    try:
        address = ipaddress.ip_address(literal)
    except ValueError:
        raise ValueError("not a host name or an IP address") from None
    if (
        "%" in literal
        or literal != literal.lower()
        or (bracketed and address.version != 6)
    ):
        raise ValueError("not a host name or an IP address")
    return value


class ThreatHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    box: str = Field(pattern=BOX_ID)
    host: Annotated[str, Field(max_length=253), AfterValidator(threat_host)]
    # The host category squid tagged the request with, under policy `halt`:
    # which threat list matched.
    list: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")


class ThreatOutcome(BaseModel):
    machine_id: str
    outcome: Literal["halted", "already_suspended"]
    box_stopped: bool


async def threat_factory(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> async_sessionmaker[AsyncSession]:
    """Authenticate the reporter's threat bearer. With no
    `egress_threat_token` configured, every call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.egress_threat_token
    if token is None or not secrets.compare_digest(
        supplied, "Bearer " + token.get_secret_value()
    ):
        _refuse(request, supplied, route="hosted_network")
    return factory


async def _record_hit(
    session: AsyncSession,
    hit: ThreatHit,
    machine_id: str | None,
    owner_id: str | None,
    outcome: str,
    **more: object,
) -> None:
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=ServerAuditAction.HOSTED_BOX_EGRESS_THREAT,
        target_type="cloud_machine",
        target_id=machine_id,
        details={
            "box": hit.box,
            "owner_id": owner_id,
            "host": hit.host,
            "list": hit.list,
            "outcome": outcome,
            **more,
        },
    )


async def _owners_halted_since(session: AsyncSession, since: datetime) -> set[str]:
    """The owners this route took a halt slot for since `since`: every one it
    set out to suspend, whether or not the halt then finished."""
    return set(
        await session.scalars(
            select(ServerAuditEvent.details["owner_id"].astext)
            .where(
                ServerAuditEvent.action
                == ServerAuditAction.HOSTED_BOX_EGRESS_THREAT.value,
                ServerAuditEvent.occurred_at >= since,
                ServerAuditEvent.details["halt_slot"].as_boolean().is_(True),
            )
            .distinct()
        )
    )


async def _operator_suspended(session: AsyncSession, owner_id: str) -> bool:
    row = (
        await session.execute(
            select(User.suspended_at, User.suspended_by_role).where(User.id == owner_id)
        )
    ).one_or_none()
    return row is not None and row[0] is not None and row[1] == "operator"


async def _stop(factory: async_sessionmaker[AsyncSession], machine_id: str) -> bool:
    async with factory() as session:
        stopped = await stop_box_as_suspended(session, machine_id, datetime.now(UTC))
        await session.commit()
    return stopped


@router.post("/threat")
async def threat(
    hit: ThreatHit,
    request: Request,
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(threat_factory)],
) -> ThreatOutcome:
    """A box asked for a host on a threat list: operator-suspend its owner and
    stop the box, recording the hit. Idempotent, and at most
    `MAX_HALTS_PER_HOUR` owners halted an hour across the server."""
    if process_keyed_id_key() is None:
        logger.error(
            "Egress threat from box %s on list %s, and no keyed-id key to name "
            "the box: nothing halted.",
            hit.box,
            hit.list,
        )
        raise HTTPException(503, "Core can't name boxes: no keyed-id key.")
    with no_tenant():
        machine_id, owner_id, halting = await _take_halt_slot(factory, hit)
        outcome: Literal["halted", "already_suspended"] = (
            "halted" if halting else "already_suspended"
        )
        # Run again for an owner already suspended, so a halt that failed
        # part-way (some workspace's agents, the effects, the box) is finished.
        try:
            done = await suspend_user(
                factory, user_id=owner_id, by=OPERATOR, reason=HALT_REASON
            )
            await installed_suspension_effects(request).committed(done.changes)
            stopped = await _stop(factory, machine_id)
        except Exception as error:
            async with factory() as session:
                suspended = halting and await _operator_suspended(session, owner_id)
                await _record_hit(
                    session,
                    hit,
                    machine_id,
                    owner_id,
                    "failed",
                    owner_suspended=suspended,
                    error=type(error).__name__,
                )
                await session.commit()
            logger.exception(
                "Egress threat from box %s (machine %s) on list %s: halting "
                "its owner %s failed (suspended: %s)",
                hit.box,
                machine_id,
                hit.list,
                owner_id,
                suspended,
            )
            raise
        async with factory() as session:
            await _record_hit(
                session,
                hit,
                machine_id,
                owner_id,
                outcome,
                owner_suspended=done.changed,
                box_stopped=stopped,
            )
            await session.commit()
    logger.warning(
        "Egress threat from box %s (machine %s) on list %s: owner %s suspended by "
        "the operator (%s), box stopped: %s",
        hit.box,
        machine_id,
        hit.list,
        owner_id,
        outcome,
        stopped,
    )
    return ThreatOutcome(machine_id=machine_id, outcome=outcome, box_stopped=stopped)


async def _take_halt_slot(
    factory: async_sessionmaker[AsyncSession], hit: ThreatHit
) -> tuple[str, str, bool]:
    """Name the hit's box and owner and, unless the operator has already
    suspended the owner, take one of the hour's halt slots for them, in one
    short transaction under the advisory lock: so two hits at once can't both
    take the last slot, and no connection is held while the halt runs.
    Returns the machine, the owner, and whether a slot was taken (a new halt).
    Refuses an unknown box (404) or a full hour (429), recording the hit."""
    async with factory() as session:
        machine_id, owner_id = (await resolve_boxes(session, {hit.box})).get(
            hit.box, (None, None)
        )
        if machine_id is None or owner_id is None:  # a pool box has no row yet
            await _record_hit(session, hit, None, None, "box_unknown")
            await session.commit()
            logger.error(
                "Egress threat from box %s on list %s, which names no live "
                "box: nothing halted.",
                hit.box,
                hit.list,
            )
            raise HTTPException(404, "No live box has that id.")
        await session.execute(
            text(f"SET LOCAL lock_timeout = '{HALT_LOCK_TIMEOUT_S}s'")
        )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": HALT_LOCK},
        )
        if await _operator_suspended(session, owner_id):
            await session.commit()
            return machine_id, owner_id, False
        halted = await _owners_halted_since(session, datetime.now(UTC) - HALT_WINDOW)
        if owner_id not in halted and len(halted) >= MAX_HALTS_PER_HOUR:
            await _record_hit(session, hit, machine_id, owner_id, "rate_limited")
            await session.commit()
            logger.error(
                "Egress threat from box %s (machine %s) on list %s: not halted, "
                "%d owners already halted this hour. Suspend the owner %s and "
                "stop the box by hand.",
                hit.box,
                machine_id,
                hit.list,
                MAX_HALTS_PER_HOUR,
                owner_id,
            )
            raise HTTPException(
                429,
                "Too many automatic halts this hour; a person must act.",
                headers={"Retry-After": str(int(HALT_WINDOW.total_seconds()))},
            )
        # The slot: counted for the hour whatever then comes of the halt.
        await _record_hit(session, hit, machine_id, owner_id, "halting", halt_slot=True)
        await session.commit()
        return machine_id, owner_id, True
