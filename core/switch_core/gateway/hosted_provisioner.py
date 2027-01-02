"""The box provisioner's two routes, on its own credential.

The provisioner is a separate pod on its own cluster account (one of three
identities: controller, provisioner, drain). On Core's side it has its own
bearer, `provisioner_token` in the hosted controller settings, accepted on
these two routes and nowhere else; the controller's `token` is refused here,
and the provisioner's is refused on every controller route (they're compared
to different secrets).

- `POST /hosted-provisioner/claim`: 204, or the oldest open provision with
  `{action_id, machine_id, user_keyed_id, size, lease_seconds, claim_token}`.
  Ids and a size only; the provisioner names the namespace from the keyed id.
  The gates are checked again here: a request whose owner was paused, turned
  off or taken off the lists since Core asked ends `failed` at `blocked`.
- `POST /hosted-provisioner/actions/{action_id}/result`:
  `{result, namespace, failed_at, claim_token}`, codes only, checked against
  the request. Accepted after the lease if the token is still the current
  claim's and the request hasn't expired (15 minutes).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi import Path as PathParam
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import box_cluster_on
from switch_core.config import SwitchConfig
from switch_core.db.models import CloudMachine
from switch_core.db.stores import hosted_pool_store
from switch_core.db.stores.box_update_store import record_target
from switch_core.gateway.dependencies import get_config, get_session_factory
from switch_core.gateway.hosted_controller import _refuse, revoke_owned_box_controllers
from switch_core.gateway.hosted_machines import controller_settings
from switch_core.gateway.hosted_refusals import refusal
from switch_core.observability.hosted import record_box_removal
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_provision import (
    ProvisionRefused,
    action_is_open,
    box_allowed,
    claim_provision,
    record_pool_box_gone,
    record_provision_result,
    record_provision_step,
    refill_pool,
)
from switch_core.visibility.box_removal import (
    RemovalRefused,
    claim_removal,
    confirmed_gone_among,
    named_box_ids,
    record_removal_gone,
    removal_verdict,
    unjustified_entries,
)
from switch_core.visibility.box_rollback import (
    RollbackReport,
    apply_rollback_report,
    rollback_alerts,
)
from switch_core.visibility.box_rollback import no_room as box_no_room
from switch_core.visibility.box_update_now import (
    claim_update,
    is_update_action,
    record_update_result,
)
from switch_core.visibility.box_updates import (
    box_health,
    box_namespaces,
)
from switch_core.visibility.critical_wake import held_namespaces
from switch_core.visibility.dependencies import process_keyed_id_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hosted-provisioner")


async def provisioner_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate the provisioner, on a session with no tenant bound. With
    no `provisioner_token` configured, every call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.provisioner_token
    if token is None or not secrets.compare_digest(
        supplied, "Bearer " + token.get_secret_value()
    ):
        _refuse(request, supplied, route="hosted_provisioner")
    with no_tenant():
        async with factory() as session:
            yield session


class ProvisionClaim(BaseModel):
    action_id: str
    machine_id: str
    # None for a `pool` action: a pool box has no person.
    user_keyed_id: str | None
    size: str | None
    lease_seconds: int
    # Sent back with the result; a result with an older claim's token is
    # refused, so a worker whose lease passed can't report over a new one.
    claim_token: str
    # `provision` (today's), `pool` or `bind`; an operator that reported no
    # `capabilities` only ever gets `provision`.
    kind: str
    # Core's keyed id for the box, and the exact namespace the result must
    # name: the operator never derives either.
    box_keyed_id: str
    namespace: str
    # For an `update` action only (`box_update_now`): `forward` to the
    # operator's own rollout target, or `back` to `image_digest`, the box's
    # previous image, which the operator must still allow. Absent on every
    # other kind, so their answer is as it was.
    direction: Literal["forward", "back"] | None = None
    image_digest: str | None = None
    # `forward` only: the version the owner pressed for (`sha256:` and 12 hex
    # characters). The operator moves the box to it only while it is its
    # target, or an image it still allows.
    target_image: str | None = None

    @model_serializer(mode="wrap")
    def _without_update_fields(self, handler: SerializerFunctionWrapHandler) -> dict:
        dumped: dict = handler(self)
        if self.kind != "update":
            for name in ("direction", "image_digest", "target_image"):
                dumped.pop(name, None)
        return dumped


_NAMESPACE_RE = r"^agents-(user|box)-k[0-9]{1,3}-[0-9a-f]{16}$"

# The rollout summary's fixed words: `observability.hosted.ROLLOUT_*`.
# `ten_percent` is an older operator's batch between the canaries and the
# rest: still taken from one, and counted as `rest`.
RolloutStage = Literal[
    "dropped", "canary", "ten_percent", "rest", "critical", "done", "idle"
]
RolloutMovingStage = Literal["dropped", "canary", "ten_percent", "rest", "critical"]
RolloutBlocked = Literal[
    "paused", "stopped_box_not_ready", "no_boxes_asleep", "waiting_on_canaries"
]
# The most boxes a rollout count may say: well above any ceiling.
MAX_ROLLOUT_BOXES = 100_000
# The most box namespaces a claim's `boxes` or `rollout_movable` lists: the box
# ceiling's limit (`hosted_box_ceiling`, 50,000) with a tenth more. Both lists
# full are about 3.8 MB, under the 4 MiB every request is held to
# (`request_max_bytes`).
MAX_REPORTED_BOXES = 55_000
# The most entries the remover's report lists. `box-removals` is sharded
# (`list_shards`: the base Secret, then up to 15 smaller ones), so a
# report can pass this. Past it Core refuses the report (422): the remover logs
# that the pass wasn't reported and goes on deleting under its own check of
# each entry, but Core's audit of the list (an alert for each entry it doesn't
# back) and its `confirmed_gone` answer stop until the list is compacted below
# it. Raise it, or send the report in parts, before the list nears it.
MAX_LISTED_REMOVALS = 20_000


def _rollout_count() -> int:
    return Field(default=0, ge=0, le=MAX_ROLLOUT_BOXES, strict=True)


class RolloutCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    moved: int = _rollout_count()
    waiting_to_wake: int = _rollout_count()
    ready: int = _rollout_count()


class RolloutSummary(BaseModel):
    """The operator's image update, for the `switch.hosted.rollout_*` gauges:
    only fixed words, a short digest and small counts, so nothing about a
    person or a box can reach a tag."""

    model_config = ConfigDict(extra="forbid")

    # The target's digest, first 12 hex characters; None if it has none.
    image: str | None = Field(default=None, pattern=r"^[0-9a-f]{12}$")
    stage: RolloutStage
    boxes: dict[RolloutMovingStage, RolloutCounts] = Field(default_factory=dict)
    blocked: list[RolloutBlocked] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _fold_old_stage(self) -> RolloutSummary:
        """An older operator's `ten_percent` batch, counted as `rest`."""
        if self.stage == "ten_percent":
            self.stage = "rest"
        old = self.boxes.pop("ten_percent", None)
        if old is not None:
            rest = self.boxes.get("rest", RolloutCounts())
            self.boxes["rest"] = RolloutCounts(
                moved=min(MAX_ROLLOUT_BOXES, rest.moved + old.moved),
                waiting_to_wake=min(
                    MAX_ROLLOUT_BOXES, rest.waiting_to_wake + old.waiting_to_wake
                ),
                ready=min(MAX_ROLLOUT_BOXES, rest.ready + old.ready),
            )
        return self


class ClaimRequest(BaseModel):
    """What the operator says about itself with each claim. Optional: an
    operator from before sends no body, and is treated as one with no
    capabilities."""

    model_config = ConfigDict(extra="forbid")

    template_revision: str | None = Field(
        default=None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$"
    )
    # Fixed words (`box_keyed_names`, `pool`, `bind`); any other is ignored.
    capabilities: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list, max_length=8
    )
    # The operator's live boxes (box map entries not in `box-removals`) and
    # the ceiling it refuses new boxes at, for the near-ceiling alert.
    boxes_live: int | None = Field(default=None, ge=0, le=1_000_000)
    ceiling: int | None = Field(default=None, ge=1, le=1_000_000)
    # The box namespaces in its box map (sorted), for the orphan check: a box
    # on the cluster that Core has no live machine for. Optional: a box map it
    # couldn't read is left out.
    boxes: list[Annotated[str, Field(max_length=63)]] | None = Field(
        default=None, max_length=MAX_REPORTED_BOXES
    )
    # Its image update rollout, for the metrics. Optional: an operator from
    # before sends none, and then nothing is recorded for it.
    rollout: RolloutSummary | None = None
    # The box namespaces its rollout would move now if they were asleep, so
    # Core only puts those to sleep for the update (`box_updates`). Kept with
    # the rollout, never in a metric. Optional: an operator from before
    # doesn't say, and then every box behind is put to sleep.
    rollout_movable: list[Annotated[str, Field(max_length=63)]] | None = Field(
        default=None, max_length=MAX_REPORTED_BOXES
    )
    # Whether it takes an owner's press now (a name from when canaries had to
    # prove the target first): an owner's Update is offered only then
    # (`box_update_now`). Optional: an operator from before doesn't say, and
    # then Update is never offered.
    rollout_canaries_passed: bool | None = None
    # Whether its rollout has canary boxes configured: taken from an operator
    # from before, kept, and no longer read (Update needs no canary boxes).
    rollout_canaries_configured: bool | None = None
    # How many boxes a press moved back the operator holds off its target
    # (they didn't start on it), for the dashboards. Optional, as the others.
    rollout_press_held: int | None = Field(default=None, ge=0, le=20_000)
    # How many boxes its rollout to this target has stuck, moved back, failed
    # to move back, left for a person, and waiting for room, for the
    # dashboards (`switch.hosted.rollout_recovery`). Optional, as the others.
    rollout_recovery: (
        dict[
            Literal[
                "stuck",
                "rolled_back",
                "rollback_failed",
                "left_for_a_person",
                "waiting_for_room",
            ],
            Annotated[int, Field(ge=0, le=100_000)],
        ]
        | None
    ) = None
    # The release name of each image it may run, by its full digest
    # (`sha256:` and 64 hex characters), as its configuration names them, for
    # the device list. Optional: unnamed images show a short digest.
    image_names: (
        dict[
            Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")],
            Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")],
        ]
        | None
    ) = Field(default=None, max_length=32)


def _stored_rollout(report: ClaimRequest) -> dict | None:
    """The rollout summary as kept with the operator's report, with the boxes
    it would move now (`movable`) when it says."""
    if report.rollout is None:
        return None
    stored = report.rollout.model_dump()
    if report.rollout_movable is not None:
        stored["movable"] = sorted(set(report.rollout_movable))
    if report.rollout_canaries_passed is not None:
        stored["canaries_passed"] = report.rollout_canaries_passed
    if report.rollout_canaries_configured is not None:
        stored["canaries_configured"] = report.rollout_canaries_configured
    if report.rollout_press_held is not None:
        stored["press_held"] = report.rollout_press_held
    if report.rollout_recovery is not None:
        stored["recovery"] = dict(sorted(report.rollout_recovery.items()))
    if report.image_names is not None:
        stored["image_names"] = dict(sorted(report.image_names.items()))
    return stored


class RolloutHealthRequest(BaseModel):
    """The operator's question with each update pass: how are these boxes,
    whose wake on its target it is checking, doing on it? Box namespaces
    and a short digest only."""

    model_config = ConfigDict(extra="forbid")

    image: str = Field(pattern=r"^[0-9a-f]{12}$")
    check: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=20_000
    )
    # Canaries to wake, from an operator that still had them: taken and
    # ignored (there are no canary boxes now).
    wake: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=50
    )
    # How many times its rollout to this target has been held and resumed:
    # Core keeps it, and a new one starts every box's turn and notice again.
    generation: int | None = Field(default=None, ge=0, le=1_000_000)
    # Its target's urgency (`rollout.urgency`): Core keeps it with the target,
    # unless `HOSTED_BOX_UPDATE` names that target's urgency itself.
    urgency: Literal["critical", "high", "low"] | None = None
    # Its configured canaries, from an operator that still had them: taken
    # and ignored.
    canaries: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=50
    )
    # The automatic rollback (`box_rollback`), sent only once Core's answer
    # says it takes them (`rollback`): boxes stuck on the target (never came
    # ready there), to be moved back (their wakes are held; one still awake
    # is put to sleep); boxes moved back since; boxes moved back that didn't
    # come ready on the old image either; boxes stuck but left for a person;
    # and whether the rollout is paused for room.
    stuck: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=20_000
    )
    rolled_back: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=20_000
    )
    rollback_failed: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=20_000
    )
    left_for_a_person: list[Annotated[str, Field(pattern=_NAMESPACE_RE)]] = Field(
        default_factory=list, max_length=20_000
    )
    capacity_pause: bool | None = None


class RolloutHealthAnswer(BaseModel):
    image: str
    # The generation Core now holds for this target, echoed.
    generation: int | None = None
    # Ready on the image, its controllers connected since its last start,
    # and no container restart since (`box_updates.runs_healthy`).
    healthy: list[str]
    # Boxes Core knows that aren't. One in neither list Core can't say for.
    not_healthy: list[str]
    # Those whose last run before the move went well (Core stopped them for
    # this update while healthy). None when Core can't say (no keyed-id
    # key): then every failure counts, as with a Core from before.
    ran_before: list[str] | None = None
    # Those that never came up before this start: their failed wakes don't
    # count. A box in neither list is unknown, and its failure counts.
    never_ran: list[str] | None = None
    # Each known box asked about's owner, by keyed id: at most one failed
    # wake per owner counts towards a stop. None when Core can't say.
    owners: dict[str, str] | None = None
    # Boxes whose wake Core holds because they're behind on a critical
    # update: the operator moves these first, then Core wakes them.
    move_first: list[str] = []
    # This Core takes the automatic rollback's fields (`stuck` and the rest).
    rollback: bool = True
    # Of the boxes asked about, those the cluster had no room to start: not a
    # bad image, so their failures are a capacity pause, not a stop or a
    # rollback.
    no_room: list[str] = []


class StepReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A bind's write-ahead step, sent before the operator writes the box's
    # owner (B2): from then on Core treats the box as the person's. The claim
    # token travels in `X-Claim-Token`, as on the re-check.
    step: Literal["owner_writing"]


class ActionState(BaseModel):
    # True only while this claim is current, the action has no result and
    # hasn't expired, and Core hasn't failed it.
    open: bool


class ProvisionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: Literal["done", "failed"]
    namespace: str = Field(min_length=1, max_length=63)
    failed_at: str | None = Field(default=None, max_length=32)
    claim_token: str = Field(min_length=1, max_length=64)


# The longest a claim waits for an action before answering 204.
MAX_WAIT_S = 25
# How often a waiting claim looks again.
_POLL_S = 0.5
_DEADLOCK_DETECTED = "40P01"


def _refusal_reason(status: int) -> str:
    """A provisioner refusal's word: a stale or closed claim is Core's 409."""
    return {404: "not_found", 409: "stale_claim"}.get(status, "other")


@router.post("/claim", response_model=None)
async def claim(
    session: Annotated[AsyncSession, Depends(provisioner_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    body: ClaimRequest | None = None,
    wait_s: Annotated[int, Query(ge=0, le=MAX_WAIT_S)] = 0,
) -> ProvisionClaim | Response:
    """The next action this operator can carry out, or 204. With `wait_s`,
    it answers as soon as one is open, or 204 at the timeout (a long-poll).
    The operator's revision and capabilities are recorded on each call."""
    report = body or ClaimRequest()
    capabilities = hosted_pool_store.known_capabilities(report.capabilities)
    await hosted_pool_store.record_operator(
        session,
        template_revision=report.template_revision,
        capabilities=capabilities,
        now=datetime.now(UTC),
        boxes_live=report.boxes_live,
        box_ceiling=report.ceiling,
        rollout=_stored_rollout(report),
    )
    await session.commit()
    if report.boxes_live is not None and report.ceiling is not None:
        await near_ceiling_alerts(factory, report.boxes_live, report.ceiling)
    deadline = time.monotonic() + wait_s
    while True:
        found = await _claim_once(
            session, factory, config, settings, capabilities, report.template_revision
        )
        if found is not None or time.monotonic() >= deadline:
            return found if found is not None else Response(status_code=204)
        await asyncio.sleep(_POLL_S)


@router.post("/rollout/health")
async def rollout_health(
    session: Annotated[AsyncSession, Depends(provisioner_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    body: RolloutHealthRequest,
) -> RolloutHealthAnswer:
    """How the boxes the operator's update pass is checking are doing on its
    target (`box_updates.box_health`). Without the keyed-id key Core can't
    name a box's namespace, and says nothing of any (the operator then goes
    on the boxes' readiness alone, as with a Core from before)."""
    key = process_keyed_id_key()
    if key is None:
        return RolloutHealthAnswer(image=body.image, healthy=[], not_healthy=[])
    now = datetime.now(UTC)
    kept: int | None = body.generation
    if body.generation is not None:
        kept = await hosted_pool_store.record_rollout_generation(
            session, body.image, body.generation
        )
    if body.urgency is not None:
        await record_target(
            session,
            image=f"sha256:{body.image}",
            severity=body.urgency,
            published_at=now,
            source="operator",
            now=now,
        )
    report = RollbackReport(
        image=body.image,
        stuck=frozenset(body.stuck),
        rolled_back=frozenset(body.rolled_back),
        rollback_failed=frozenset(body.rollback_failed),
        left_for_a_person=frozenset(body.left_for_a_person),
        capacity_pause=body.capacity_pause,
        says_stuck="stuck" in body.model_fields_set,
        says_left="left_for_a_person" in body.model_fields_set,
    )
    check = frozenset(body.check)
    # One read of the fleet for every namespace asked about.
    machines = await box_namespaces(
        session,
        key,
        check
        | report.stuck
        | report.rolled_back
        | report.rollback_failed
        | report.left_for_a_person,
    )
    checked = {ns: m for ns, m in machines.items() if ns in check}
    health = await box_health(session, key, body.image, checked, now)
    await apply_rollback_report(session, key, report, machines, now)
    no_room_found = sorted(ns for ns, m in checked.items() if box_no_room(m))
    first = await held_namespaces(session, key)
    await session.commit()
    await rollback_alerts(factory, key, report, machines, now)
    return RolloutHealthAnswer(
        image=body.image,
        healthy=health.healthy,
        not_healthy=health.not_healthy,
        ran_before=health.ran_before,
        never_ran=health.never_ran,
        owners=health.owners,
        generation=kept if kept is not None else body.generation,
        move_first=first,
        no_room=no_room_found,
    )


# The near-ceiling alert's two levels, as a share of the operator's ceiling.
NEAR_CEILING = (("box_map_80", 80.0), ("box_map_95", 95.0))


async def near_ceiling_alerts(
    factory: async_sessionmaker[AsyncSession], boxes_live: int, ceiling: int
) -> None:
    """Raise A14 at each level the operator's live boxes have reached, and
    clear it below. Only a change writes a row (`apply_alert`); an alert that
    fails is logged and the claim goes on."""
    from switch_core.visibility.alerts import Condition, Verdict, apply_alert

    used = round(100.0 * boxes_live / ceiling, 1)
    for target, level in NEAR_CEILING:
        try:
            await apply_alert(
                factory,
                Verdict(Condition.BOX_MAP_NEAR_CEILING, target, used >= level, used),
            )
        except Exception:  # noqa: BLE001 -- the claim goes on without it
            logger.exception("Could not update the near-ceiling alert")


async def _claim_once(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: HostedControllerSettings,
    capabilities: frozenset[str],
    template_revision: str | None,
) -> ProvisionClaim | None:
    async def is_blocked(machine_id: str) -> bool:
        # The gates again, at claim: provisioning turned off, or
        # the owner paused, turned off or off the lists since Core asked.
        if not box_cluster_on():
            return True
        machine = await session.get(CloudMachine, machine_id)
        return machine is None or not await box_allowed(
            factory, config, settings, machine
        )

    async def pool_blocked(pool_box_id: str) -> bool:
        # A pool box has no person: only the server's switches gate it, and
        # it must still be the `requested` row this action is for.
        if not box_cluster_on() or getattr(config, "hosted_pool_size", 0) <= 0:
            return True
        row = await hosted_pool_store.get(session, pool_box_id)
        return row is None or row.state != "requested"

    # An owner's update first: its box is asleep with a message perhaps held
    # (at most 2 minutes) and a 10-minute limit on the move, so a burst of new
    # boxes must never starve it. It is one quick write, and rare.
    update_action = await _claim_update(session, capabilities)
    if update_action is not None:
        return update_action
    for attempt in range(2):
        try:
            claimed = await claim_provision(
                session,
                datetime.now(UTC),
                is_blocked,
                capabilities=capabilities,
                pool_blocked=pool_blocked,
                template_revision=template_revision,
            )
            await session.commit()
            break
        except DBAPIError as error:
            # A deadlock rolled the whole claim back, so it is safe to run once more.
            if attempt or getattr(error.orig, "sqlstate", None) != _DEADLOCK_DETECTED:
                raise
            await session.rollback()
    if claimed is None:
        return None
    return ProvisionClaim(
        action_id=claimed.action_id,
        machine_id=claimed.machine_id,
        user_keyed_id=claimed.user_keyed_id,
        size=claimed.size,
        lease_seconds=claimed.lease_seconds,
        claim_token=claimed.claim_token,
        kind=claimed.kind,
        box_keyed_id=claimed.box_keyed_id,
        namespace=claimed.namespace,
    )


async def _claim_update(
    session: AsyncSession, capabilities: frozenset[str]
) -> ProvisionClaim | None:
    """An owner's `update` action (`box_update_now`), for an operator that
    can carry one out, once no provision is waiting."""
    key = process_keyed_id_key()
    if "update" not in capabilities or key is None or not box_cluster_on():
        return None
    claimed = await claim_update(session, key, datetime.now(UTC))
    await session.commit()
    if claimed is None:
        return None
    return ProvisionClaim(
        action_id=claimed.action_id,
        machine_id=claimed.machine_id,
        user_keyed_id=None,
        size=None,
        lease_seconds=claimed.lease_seconds,
        claim_token=claimed.claim_token,
        kind="update",
        box_keyed_id=claimed.box_keyed_id,
        namespace=claimed.namespace,
        direction=claimed.direction,
        image_digest=claimed.image_digest,
        target_image=claimed.target_image,
    )


@router.post("/actions/{action_id}/result", status_code=204)
async def result(
    action_id: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9-]{1,64}$")],
    body: ProvisionResult,
    session: Annotated[AsyncSession, Depends(provisioner_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> Response:
    key = process_keyed_id_key()
    if key is not None and await is_update_action(session, action_id):
        try:
            await record_update_result(
                session,
                key,
                action_id=action_id,
                result=body.result,
                namespace=body.namespace,
                failed_at=body.failed_at,
                claim_token=body.claim_token,
                now=datetime.now(UTC),
            )
        except ProvisionRefused as refused:
            await session.rollback()
            raise refusal(
                "provisioner_result",
                _refusal_reason(refused.status),
                refused.status,
                str(refused),
            ) from None
        await session.commit()
        return Response(status_code=204)
    try:
        owned = await record_provision_result(
            session,
            action_id=action_id,
            result=body.result,
            namespace=body.namespace,
            failed_at=body.failed_at,
            claim_token=body.claim_token,
            now=datetime.now(UTC),
        )
    except ProvisionRefused as refused:
        await session.rollback()
        raise refusal(
            "provisioner_result",
            _refusal_reason(refused.status),
            refused.status,
            str(refused),
        ) from None
    await session.commit()
    if owned is not None:
        # A bind that failed after its owner was written: the box is the
        # person's, removed through the normal path, controllers revoked.
        await revoke_owned_box_controllers(factory, [owned])
    if body.result == "done":
        # A bind done frees its box's place in the pool: its replacement is
        # asked for now, never before (`refill_pool` counts open binds).
        await refill_pool(factory, config, datetime.now(UTC))
    return Response(status_code=204)


_ACTION_ID = PathParam(pattern=r"^[A-Za-z0-9-]{1,64}$")


@router.get("/actions/{action_id}")
async def action_state(
    action_id: Annotated[str, _ACTION_ID],
    request: Request,
    session: Annotated[AsyncSession, Depends(provisioner_session)],
) -> ActionState:
    """The re-check before a bind's last step (B4): whether this claim of the
    action is still open. The claim token comes in `X-Claim-Token`, read here
    only and never logged."""
    token = request.headers.get("x-claim-token", "")
    is_open = await action_is_open(session, action_id, token, datetime.now(UTC))
    await session.commit()
    return ActionState(open=is_open)


@router.post("/actions/{action_id}/steps", status_code=204)
async def step(
    action_id: Annotated[str, _ACTION_ID],
    body: StepReport,
    request: Request,
    session: Annotated[AsyncSession, Depends(provisioner_session)],
) -> Response:
    """A bind's write-ahead step, `owner_writing`, before the operator writes
    the box's owner, with the claim token in `X-Claim-Token` (read here only,
    never logged). Refused (409) unless the bind is still open: the operator
    then writes nothing, and the box stays reapable."""
    try:
        await record_provision_step(
            session,
            action_id=action_id,
            step=body.step,
            claim_token=request.headers.get("x-claim-token", ""),
            now=datetime.now(UTC),
        )
    except ProvisionRefused as refused:
        await session.rollback()
        raise refusal(
            "provisioner_step",
            _refusal_reason(refused.status),
            refused.status,
            str(refused),
        ) from None
    await session.commit()
    return Response(status_code=204)


# ── the reaper's two routes, on its own bearer ──


async def reaper_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate the warm pool's reaper, on a session with no tenant bound.
    With no `reaper_token` configured, every call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.reaper_token
    if token is None or not secrets.compare_digest(
        supplied, "Bearer " + token.get_secret_value()
    ):
        _refuse(request, supplied, route="hosted_reaper")
    with no_tenant():
        async with factory() as session:
            yield session


async def remover_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate box removal's remover, on a session with no tenant bound.
    Its own bearer, never the reaper's, so a leak of either pod's credential
    gives only that pod's power. With no `remover_token` configured, every
    call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.remover_token
    if token is None or not secrets.compare_digest(
        supplied, "Bearer " + token.get_secret_value()
    ):
        _refuse(request, supplied, route="hosted_remover")
    with no_tenant():
        async with factory() as session:
            yield session


class RetiringBox(BaseModel):
    pool_box_id: str
    namespace: str | None


class RetiringList(BaseModel):
    boxes: list[RetiringBox]


@router.get("/pool/retiring")
async def pool_retiring(
    session: Annotated[AsyncSession, Depends(reaper_session)],
) -> RetiringList:
    """The pool boxes the reaper may destroy: `retiring`, with a reason that
    means nothing of a person's ever reached them. Ids and namespaces only."""
    rows = await hosted_pool_store.retiring(session)
    await session.commit()
    return RetiringList(
        boxes=[RetiringBox(pool_box_id=row.id, namespace=row.namespace) for row in rows]
    )


@router.post("/pool/{pool_box_id}/gone", status_code=204)
async def pool_gone(
    pool_box_id: Annotated[str, PathParam(pattern=r"^[0-9a-f-]{36}$")],
    session: Annotated[AsyncSession, Depends(reaper_session)],
) -> Response:
    """The reaper destroyed a retiring pool box. Refused (409), with an
    alert, for any box that isn't retiring with a reapable reason, or whose
    bind reached `owner_writing`; Core writes the `retired` audit entry."""
    try:
        await record_pool_box_gone(session, pool_box_id, datetime.now(UTC))
    except ProvisionRefused as refused:
        await session.rollback()
        raise refusal(
            "pool_gone", _refusal_reason(refused.status), refused.status, str(refused)
        ) from None
    await session.commit()
    return Response(status_code=204)


# ── box removal: the provisioner claims and confirms, the remover checks ──

_MACHINE_ID = PathParam(pattern=r"^[0-9a-f-]{36}$")
# A box namespace of either shape: person-keyed or box-keyed, each a keyed id.
_NAMESPACE = _NAMESPACE_RE


class RemovalClaim(BaseModel):
    machine_id: str
    # The namespace to list in `box-removals`, and the one the remover's check
    # and the confirmation are held to.
    namespace: str
    box_keyed_id: str
    lease_seconds: int
    claim_token: str


class RemovalGone(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_token: str = Field(min_length=1, max_length=64)


class RemovalCheck(BaseModel):
    removable: bool
    # For the remover's log: none, pending, claimed, cancelled or gone.
    state: str


class ListedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(pattern=_NAMESPACE)
    machine_id: str = Field(pattern=r"^[0-9a-f-]{36}$")


class ListedReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[ListedEntry] = Field(max_length=MAX_LISTED_REMOVALS)


class ListedAnswer(BaseModel):
    # How many reported entries Core doesn't back (each raised an alert).
    unjustified: int
    # The reported namespaces Core has confirmed gone: the only entries the
    # admin compaction runbook may remove from the lists.
    confirmed_gone: list[str]


async def _box_generations(
    factory: async_sessionmaker[AsyncSession], machine_ids: list[str]
) -> dict[str, int]:
    """Each machine's current box generation, for those Core has a row for."""
    if not machine_ids:
        return {}
    with no_tenant():
        async with factory() as session:
            rows = await session.execute(
                select(CloudMachine.id, CloudMachine.box_generation).where(
                    CloudMachine.id.in_(machine_ids)
                )
            )
            return {machine_id: generation for machine_id, generation in rows.all()}


async def _alert_unjustified(
    factory: async_sessionmaker[AsyncSession],
    entries: list[tuple[str | None, str]],
) -> None:
    """A12 for each box Core doesn't back, after the caller's commit, named
    by the box its namespace was recorded for where there is one, else the
    machine's current box. `entries` are (namespace or None, machine id). An
    alert that fails is logged; the answer stands."""
    from switch_core.visibility.alerts import Condition, Verdict, apply_alert
    from switch_core.visibility.box_identity import box_keyed_id_at
    from switch_core.visibility.dependencies import process_keyed_id_key

    key = process_keyed_id_key()
    if key is None:
        return
    machine_ids = [machine_id for _, machine_id in entries]
    generations = await _box_generations(factory, machine_ids)
    named = await _named_boxes(factory, entries)
    for namespace, machine_id in entries:
        box = named.get((namespace, machine_id)) if namespace is not None else None
        if box is None:
            # A machine Core has no row for is named as a first box.
            box = box_keyed_id_at(key, machine_id, generations.get(machine_id, 0))
        try:
            await apply_alert(
                factory,
                Verdict(Condition.BOX_REMOVAL_UNJUSTIFIED, box, True, None),
            )
        except Exception:  # noqa: BLE001 -- the refusal stands without it
            logger.exception("Could not raise a box removal alert")


async def _named_boxes(
    factory: async_sessionmaker[AsyncSession],
    entries: list[tuple[str | None, str]],
) -> dict[tuple[str, str], str]:
    pairs = [(ns, mid) for ns, mid in entries if ns is not None]
    if not pairs:
        return {}
    with no_tenant():
        async with factory() as session:
            return await named_box_ids(session, pairs)


@router.post("/removals/claim", response_model=None)
async def removal_claim(
    session: Annotated[AsyncSession, Depends(provisioner_session)],
) -> RemovalClaim | Response:
    """The next box named for removal, claimed for a lease, or 204."""
    claimed = await claim_removal(session, datetime.now(UTC))
    await session.commit()
    if claimed is None:
        return Response(status_code=204)
    record_box_removal("claimed")
    return RemovalClaim(
        machine_id=claimed.machine_id,
        namespace=claimed.namespace,
        box_keyed_id=claimed.box_keyed_id,
        lease_seconds=claimed.lease_seconds,
        claim_token=claimed.claim_token,
    )


@router.post("/removals/{machine_id}/gone", status_code=204)
async def removal_gone(
    machine_id: Annotated[str, _MACHINE_ID],
    body: RemovalGone,
    session: Annotated[AsyncSession, Depends(provisioner_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> Response:
    """The provisioner's confirmation that the box's namespace and volumes are
    gone. Refused (409), with an alert, unless it's the removal's current
    claim of a machine still deleted and named for removal."""
    try:
        wrote = await record_removal_gone(
            session, machine_id, body.claim_token, datetime.now(UTC)
        )
    except RemovalRefused as refused:
        await session.rollback()
        logger.error("A box removal confirmation was refused: %s", refused)
        record_box_removal("refused")
        await _alert_unjustified(factory, [(None, machine_id)])
        raise refusal(
            "removal_gone",
            _refusal_reason(refused.status),
            refused.status,
            str(refused),
        ) from None
    await session.commit()
    if wrote:
        record_box_removal("removed")
    return Response(status_code=204)


@router.get("/removals/{machine_id}")
async def removal_check(
    machine_id: Annotated[str, _MACHINE_ID],
    namespace: Annotated[str, Query(pattern=_NAMESPACE)],
    session: Annotated[AsyncSession, Depends(remover_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> RemovalCheck:
    """The remover's check before deleting a listed namespace: `removable` only
    for a claimed, uncancelled removal of a deleted machine, under the
    namespace Core recorded. Anything else is false, logged and alerted; the
    remover never deletes on false."""
    verdict = await removal_verdict(session, machine_id, namespace)
    await session.commit()
    if not verdict.removable and verdict.state != "gone":
        logger.error(
            "The remover asked to remove a box Core doesn't back (state %s).",
            verdict.state,
        )
        record_box_removal("refused")
        await _alert_unjustified(factory, [(namespace, machine_id)])
    return RemovalCheck(removable=verdict.removable, state=verdict.state)


@router.post("/removals/listed")
async def removals_listed(
    body: ListedReport,
    session: Annotated[AsyncSession, Depends(remover_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> ListedAnswer:
    """The `box-removals` entries the remover read this pass. Core alerts on
    each one it doesn't back: a wrong entry is permanent (the list is
    add-only), so it must never go unseen."""
    reported = [(entry.namespace, entry.machine_id) for entry in body.entries]
    unbacked = await unjustified_entries(session, reported)
    gone = await confirmed_gone_among(session, reported)
    await session.commit()
    if unbacked:
        logger.error("%d box-removals entries have no claim from Core.", len(unbacked))
        record_box_removal("unjustified", len(unbacked))
        await _alert_unjustified(factory, list(unbacked))
    return ListedAnswer(unjustified=len(unbacked), confirmed_gone=gone)
