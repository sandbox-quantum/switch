"""Which decision service a workspace's rooms use, and whether auto-route is
available there.

The model behind auto-route is the operator's choice, made in the server's
configuration: the decision service at `DECISION_ENDPOINT_URL`, with its key
and timeout, and whatever backends and fallback that service is configured
with. A workspace cannot pick among models. What a workspace admin may save in
Switch Console (`gateway/decision_settings.py`, stored in `decision_settings`):

- `server_default`: the server's decision service (also what a workspace with
  no row uses), optionally with the confidence threshold it needs.
- `endpoint`: the workspace's own decision service, with an optional bearer
  key. Only on a self-hosted server: on Switch Cloud (the `switch_cloud`
  feature flag) it is neither offered nor accepted, and a row saved before
  the flag was turned on is read as the server default, with a warning.

Rows written by an older release that let a workspace pick a model
(`haiku_anthropic`, `haiku_bedrock`, `self_hosted`, `gemini`) are read as the
server default; migration `5f2c8e1a9d47` rewrites them. A row with `none` (an
older release's "auto-route off", also rewritten by that migration into the
workspace's default routing) keeps auto-route off until then. A value this
release does not know at all (a newer release wrote it during a rolling deploy
or before a rollback) turns auto-route off in the workspace, with a warning,
rather than sending the workspace's rooms anywhere it did not choose.

Auto-route is available in a workspace when the `decision_routing` flag is
on and the workspace resolves to a decision service. The room detail, the
room toggle and `!auto-route` all ask `DecisionAvailability`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, get_args

from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.room_store import auto_route_on_in
from switch_core.feature_flags import SWITCH_CLOUD

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from switch_core.config import SwitchConfig
    from switch_core.db.models import DecisionSettings

logger = logging.getLogger(__name__)

# What a workspace may save (`decision_settings.backend`).
Choice = Literal["server_default", "endpoint"]
CHOICES: frozenset[str] = frozenset(get_args(Choice))
# What a workspace's decisions resolve to: a decision service (the server's
# or the workspace's own, told apart by `ResolvedSettings.source`), or none.
Backend = Literal["none", "endpoint"]
Source = Literal["workspace", "server_default"]

# Saved by a release that let a workspace pick a model; read as the server
# default (`resolve`).
LEGACY_MODEL_CHOICES: frozenset[str] = frozenset(
    {"haiku_anthropic", "haiku_bedrock", "self_hosted", "gemini"}
)
# Saved by a release that turned auto-route off per workspace this way.
LEGACY_OFF = "none"

FLAG_OFF_REASON = (
    "Auto-route isn't switched on here. Whoever runs Switch turns it on "
    "with the decision_routing feature flag."
)
#: Where in Switch Console a workspace admin sets up message routing.
DECISION_ROUTING_PAGE = "Switch Console → Settings → Message routing"

NO_BACKEND_REASON = (
    "Auto-route needs a decision service. Whoever runs Switch can set one up, "
    f"or a workspace admin can use the workspace's own in {DECISION_ROUTING_PAGE}."
)
NO_BACKEND_CLOUD_REASON = (
    "Auto-route needs a decision service, and whoever runs Switch hasn't set "
    "one up here."
)
UNKNOWN_CHOICE_REASON = (
    "This workspace's saved decision service is one this version of Switch "
    "doesn't know, so auto-route is off here until it is updated or a "
    f"workspace admin saves again in {DECISION_ROUTING_PAGE}."
)
WORKSPACE_OFF_REASON = (
    "This workspace's admins turned auto-route off. A workspace admin can "
    f"change that in {DECISION_ROUTING_PAGE}."
)


@dataclass(frozen=True)
class ServerDefault:
    """The decision service in the server's configuration, which every
    workspace uses unless it has its own endpoint, and whether a workspace may
    have its own endpoint at all: not on Switch Cloud (`switch_cloud`)."""

    endpoint_url: str | None
    api_key: str | None
    endpoint_allowed: bool

    @classmethod
    def from_config(cls, config: SwitchConfig) -> ServerDefault:
        return cls(
            endpoint_url=config.decision_endpoint_url,
            api_key=config.decision_api_key,
            endpoint_allowed=not config.feature_flags[SWITCH_CLOUD],
        )

    @property
    def configured(self) -> bool:
        return self.endpoint_url is not None


@dataclass(frozen=True)
class ResolvedSettings:
    """The decision service a workspace's decisions go to, and where it comes
    from.

    `api_key_encrypted` is the workspace's stored key for its own endpoint,
    still encrypted; the server default's key is the server's own
    (`ServerDefault.api_key`). `backend` is `none` when nothing applies,
    whether chosen (an older release's `none`) or for want of a server
    default; `reason` then says which.
    """

    source: Source
    backend: Backend
    endpoint: str | None
    api_key_encrypted: str | None
    threshold: float | None
    reason: str | None

    @property
    def has_backend(self) -> bool:
        return self.backend != "none"


def _server_default(server: ServerDefault, threshold: float | None) -> ResolvedSettings:
    if not server.configured:
        return ResolvedSettings(
            source="server_default",
            backend="none",
            endpoint=None,
            api_key_encrypted=None,
            threshold=threshold,
            reason=(
                NO_BACKEND_REASON
                if server.endpoint_allowed
                else NO_BACKEND_CLOUD_REASON
            ),
        )
    return ResolvedSettings(
        source="server_default",
        backend="endpoint",
        endpoint=server.endpoint_url,
        api_key_encrypted=None,
        threshold=threshold,
        reason=None,
    )


def _off(row: DecisionSettings, reason: str) -> ResolvedSettings:
    return ResolvedSettings(
        source="workspace",
        backend="none",
        endpoint=None,
        api_key_encrypted=None,
        threshold=row.threshold,
        reason=reason,
    )


def resolve(row: DecisionSettings | None, server: ServerDefault) -> ResolvedSettings:
    """What applies to a workspace whose row is `row` (None: no row)."""
    if row is None:
        return _server_default(server, None)
    backend = row.backend
    if backend == "server_default":
        return _server_default(server, row.threshold)
    if backend in LEGACY_MODEL_CHOICES:
        logger.warning(
            "Workspace %s saved the decision model %r, which workspaces can no "
            "longer choose; it uses the server's decision service until the "
            "migration that rewrites it runs",
            row.tenant_id,
            backend,
        )
        return _server_default(server, row.threshold)
    if backend == "endpoint":
        if not server.endpoint_allowed:
            logger.warning(
                "Workspace %s saved its own decision endpoint, which this server "
                "(Switch Cloud) does not allow; it uses the server's decision "
                "service instead",
                row.tenant_id,
            )
            return _server_default(server, row.threshold)
        return ResolvedSettings(
            source="workspace",
            backend="endpoint",
            endpoint=row.endpoint,
            api_key_encrypted=row.api_key_encrypted,
            threshold=row.threshold,
            reason=None,
        )
    if backend == LEGACY_OFF:
        return _off(row, WORKSPACE_OFF_REASON)
    logger.warning(
        "Workspace %s saved the decision backend %r, which this release does "
        "not know (a newer release wrote it); auto-route is off there until "
        "this release is replaced or an admin saves again",
        row.tenant_id,
        backend[:40],
    )
    return _off(row, UNKNOWN_CHOICE_REASON)


@dataclass(frozen=True)
class Availability:
    """Whether auto-route can act in a workspace's rooms, and if not, why and
    who can fix it."""

    available: bool
    reason: str | None


def availability(enabled: bool, settings: ResolvedSettings) -> Availability:
    if not enabled:
        return Availability(available=False, reason=FLAG_OFF_REASON)
    if not settings.has_backend:
        return Availability(available=False, reason=settings.reason)
    return Availability(available=True, reason=None)


@dataclass(frozen=True)
class DecisionAvailability:
    """The one availability check, for the room detail, the room toggle and
    `!auto-route`: the server's flag and default, and the workspace's row.
    `rooms_on_by_default` is whether auto-route is on in a room that has not
    chosen (`DECISION_AUTO_ROUTE_DEFAULT_ON`)."""

    enabled: bool
    server: ServerDefault
    store: DecisionSettingsStore
    rooms_on_by_default: bool

    @classmethod
    def from_config(cls, config: SwitchConfig) -> DecisionAvailability:
        return cls(
            enabled=config.decision_routing_enabled,
            server=ServerDefault.from_config(config),
            store=DecisionSettingsStore(),
            rooms_on_by_default=config.decision_auto_route_default_on,
        )

    def room_on(self, metadata: dict | None) -> bool:
        """Whether a room with this metadata has auto-route on: its own
        choice, or the server's default while it has none."""
        return auto_route_on_in(metadata, self.rooms_on_by_default)

    async def settings(self, session: AsyncSession, tenant_id: str) -> ResolvedSettings:
        return resolve(await self.store.get(session, tenant_id), self.server)

    async def check(self, session: AsyncSession, tenant_id: str) -> Availability:
        return availability(self.enabled, await self.settings(session, tenant_id))
