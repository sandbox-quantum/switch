from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.bridges.resource.service import ResourceService
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.budget_store import BudgetStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.erasure_store import ErasureStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.join_domain_store import JoinDomainStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.usage_store import UsageStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.identity_sessions import (
    IdentitySessions,
    identity_sessions_of,
)
from switch_core.gateway.invite_mail import (
    EmailConfirmationMailer,
    InviteMailer,
    SupportMailer,
)
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.organization_directory import OrganizationDirectory
from switch_core.organization_invite_link_notices import InviteLinkJoinNotices
from switch_core.room_service import RoomService
from switch_core.rooms_yaml import RoomYamlService
from switch_core.telemetry import TelemetryService
from switch_core.telemetry.pseudonyms import PersonIds
from switch_core.trust.connection_check import TrustConnectionCheck
from switch_core.user_changes import LocalUserChanges

if TYPE_CHECKING:
    # The bridges import the gateway's routes, which import this module.
    from switch_core.bridges.collaboration.device_links import DeviceLinks
    from switch_core.bridges.collaboration.install_service import (
        MessagingInstallService,
    )
    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )
    from switch_core.plugins.urls import InstalledAppUrls

logger = logging.getLogger(__name__)

_state: dict[str, Any] = {}


def init_dependencies(
    *,
    agent_store: AgentStore,
    room_store: RoomStore,
    room_group_store: RoomGroupStore,
    room_service: RoomService,
    bridge_store: CollaborationBridgeStore,
    client_lifecycle: ClientLifecycleService,
    collab_lifecycle: CollaborationBridgeLifecycleService,
    event_buffer: EventBuffer,
    session_factory: Any,
    user_store: UserStore,
    external_user_store: ExternalUserStore,
    api_key_store: ApiKeyStore,
    invitation_store: InvitationStore,
    join_domain_store: JoinDomainStore,
    organization_store: OrganizationStore,
    organization_directory: OrganizationDirectory,
    template_store: TemplateStore,
    usage_store: UsageStore,
    budget_store: BudgetStore,
    resource_service: ResourceService,
    protocol: AgentCore,
    install_service: MessagingInstallService | None,
    device_links: Mapping[str, DeviceLinks],
    invite_mailer: InviteMailer | None,
    user_changes: LocalUserChanges,
    config: SwitchConfig,
    trust_connection_check: TrustConnectionCheck,
    trust_settings_changed: Callable[[str], None] | None = None,
) -> None:
    _state["agent_store"] = agent_store
    _state["room_store"] = room_store
    _state["room_group_store"] = room_group_store
    _state["room_service"] = room_service
    _state["bridge_store"] = bridge_store
    _state["client_lifecycle"] = client_lifecycle
    _state["collab_lifecycle"] = collab_lifecycle
    _state["event_buffer"] = event_buffer
    _state["session_factory"] = session_factory
    _state["user_store"] = user_store
    _state["external_user_store"] = external_user_store
    _state["api_key_store"] = api_key_store
    _state["invitation_store"] = invitation_store
    _state["join_domain_store"] = join_domain_store
    _state["organization_store"] = organization_store
    _state["organization_directory"] = organization_directory
    _state["template_store"] = template_store
    _state["usage_store"] = usage_store
    _state["budget_store"] = budget_store
    _state["resource_service"] = resource_service
    _state["protocol"] = protocol
    _state["install_service"] = install_service
    _state["device_links"] = device_links
    _state["invite_mailer"] = invite_mailer
    _state["user_changes"] = user_changes
    _state["config"] = config
    _state["trust_settings_changed"] = trust_settings_changed
    _state["trust_connection_check"] = trust_connection_check


async def get_session() -> AsyncIterator[AsyncSession]:
    """The tenant-scoped session for an authenticated endpoint handler.

    Opening it does no I/O: the transaction — and with it the `after_begin`
    hook that stamps `app.tenant_id` (`db/tenant_session.py`) — only begins on
    the first query someone issues on it. `get_current_user` takes *this*
    session (not one of its own) and binds the caller's tenant before its
    first query on it, so the transaction is stamped from the moment it opens,
    and the `User` an endpoint receives belongs to the session that endpoint
    commits.

    Resolution order is load-bearing, so do not read the paragraph above as
    "order doesn't matter". FastAPI resolves an endpoint's dependencies in
    declaration order, and a sibling dependency declared *before*
    `get_current_user` that queries this session during its own resolution
    would open the transaction with no tenant bound and keep it that way for
    the rest of the request. None does today — every other dependency is a
    plain accessor — and
    `tests/switch_core/gateway/test_session_requires_authentication.py` keeps
    the weaker, checkable half of that true: every route reaching this
    dependency also reaches `get_current_user`.

    A request with no authenticated caller must not use this — see
    `get_system_session`.
    """
    async with _state["session_factory"]() as session:
        yield session


async def get_system_session() -> AsyncIterator[AsyncSession]:
    """The session for a request with no tenant bound yet.

    Password login and the OIDC callback are the original two: both run
    before anyone is signed in, so neither can bind a tenant from a principal
    the way `get_current_user` does. `POST /tenants/{id}/switch`
    (`gateway/tenants.py`) is a third, for a different reason — the caller is
    authenticated (`get_authenticated_user_id`) but has, by construction, not
    yet selected the tenant this session opens for. `POST /tenants` is a
    fourth: it locks the caller's `users` row, which carries no tenant, for
    the length of a creation that has no tenant yet. Named separately from
    `get_session` so that reads as a deliberate, reviewable exception rather
    than an accidentally-unscoped session, and so the guard test above can
    hold for `get_session` without exemptions. Nothing about opening it
    differs from `get_session` today — it is the same session and the same
    hook, simply with nothing bound around it — so the two must stay
    interchangeable in behaviour only, never in name.

    "No tenant bound" is not the same as "writes land nowhere in particular":
    the OIDC callback provisions a user and picks its tenant explicitly (see
    `oidc_routes.py`).
    """
    async with _state["session_factory"]() as session:
        yield session


def get_session_factory() -> Any:
    return _state["session_factory"]


def set_app_urls(urls: InstalledAppUrls) -> None:
    _state["app_urls"] = urls


def get_app_urls() -> InstalledAppUrls:
    """Every URL an installed app is served at, in any workspace."""
    return _state["app_urls"]  # type: ignore[no-any-return]


def get_room_yaml_service() -> RoomYamlService:
    protocol: AgentCore = _state["protocol"]
    return protocol.room_yaml_service()


def get_agent_store() -> AgentStore:
    return _state["agent_store"]  # type: ignore[no-any-return]


def get_room_store() -> RoomStore:
    return _state["room_store"]  # type: ignore[no-any-return]


def get_room_group_store() -> RoomGroupStore:
    return _state["room_group_store"]  # type: ignore[no-any-return]


def get_room_service() -> RoomService:
    return _state["room_service"]  # type: ignore[no-any-return]


def get_bridge_store() -> CollaborationBridgeStore:
    return _state["bridge_store"]  # type: ignore[no-any-return]


def get_client_lifecycle() -> ClientLifecycleService:
    return _state["client_lifecycle"]  # type: ignore[no-any-return]


def get_collab_lifecycle() -> CollaborationBridgeLifecycleService:
    return _state["collab_lifecycle"]  # type: ignore[no-any-return]


def get_event_buffer() -> EventBuffer:
    return _state["event_buffer"]  # type: ignore[no-any-return]


def get_user_store() -> UserStore:
    return _state["user_store"]  # type: ignore[no-any-return]


def get_external_user_store() -> ExternalUserStore:
    return _state["external_user_store"]  # type: ignore[no-any-return]


def get_api_key_store() -> ApiKeyStore:
    return _state["api_key_store"]  # type: ignore[no-any-return]


def get_invitation_store() -> InvitationStore:
    return _state["invitation_store"]  # type: ignore[no-any-return]


def get_join_domain_store() -> JoinDomainStore:
    return _state["join_domain_store"]  # type: ignore[no-any-return]


def get_organization_store() -> OrganizationStore:
    return _state["organization_store"]  # type: ignore[no-any-return]


def get_organization_directory() -> OrganizationDirectory:
    return _state["organization_directory"]  # type: ignore[no-any-return]


def get_usage_store() -> UsageStore:
    return _state["usage_store"]  # type: ignore[no-any-return]


def get_budget_store() -> BudgetStore:
    return _state["budget_store"]  # type: ignore[no-any-return]


def get_retention_store() -> RetentionStore:
    return RetentionStore()


def get_erasure_store() -> ErasureStore:
    return ErasureStore()


def get_template_store() -> TemplateStore:
    return _state["template_store"]  # type: ignore[no-any-return]


def get_user_changes() -> LocalUserChanges:
    return _state["user_changes"]  # type: ignore[no-any-return]


def get_config() -> SwitchConfig:
    return _state["config"]  # type: ignore[no-any-return]


def get_identity_sessions(request: Request) -> IdentitySessions:
    """The app's follower of identity-provider sessions (`main.py` sets it)."""
    return identity_sessions_of(request)


def trust_settings_changed(organization_id: str) -> None:
    """Tell every process the organization's Switch Trust settings changed,
    once the change has committed (`trust/signals.py`). Nothing is wired to
    hear it in a route test."""
    changed = _state.get("trust_settings_changed")
    if changed is not None:
        changed(organization_id)


def get_trust_connection_check() -> TrustConnectionCheck:
    return _state["trust_connection_check"]  # type: ignore[no-any-return]


def get_protocol() -> AgentCore:
    return _state["protocol"]  # type: ignore[no-any-return]


def current_telemetry() -> TelemetryService | None:
    """The telemetry service, or None where there is nothing wired.

    Reporting from a gateway route needs the service the app was built with,
    and `get_protocol()` raises when nothing has been initialised — which is
    the ordinary state in a route test. An analytics call must never be the
    reason a request fails, and it must never be the reason a test needs a
    protocol service it otherwise has no use for.
    """
    protocol = _state.get("protocol")
    return getattr(protocol, "telemetry", None) if protocol is not None else None


def telemetry_user_id(user_id: str) -> str | None:
    """The person's telemetry pseudonym, or None. Read on every response that
    confirms a session, so it is never the reason one fails: whatever is
    wired in its place that is not a service answering with ids (as a route
    test's stand-in protocol is) gives None."""
    telemetry = current_telemetry()
    if telemetry is None:
        return None
    try:
        ids = telemetry.person_ids(user_id)
    except Exception:
        logger.exception(
            "Could not work out user %s's telemetry id; the session response "
            "carries none.",
            user_id,
        )
        return None
    return ids.user_id if isinstance(ids, PersonIds) else None


def get_install_store() -> MessagingInstallStore:
    """Built here rather than threaded through `init_dependencies`.

    It is stateless — no connection, no configuration, nothing for a shared
    instance to own — and `get_room_yaml_service` above already constructs
    rather than reads.

    Deliberately not reached through `get_install_service`, which is `None` on
    a deployment that registered no app of its own. Install rows outlive those
    credentials: a bridge built by an install has to stay protected after the
    credentials are taken away, which is exactly when the service is gone.
    """
    return MessagingInstallStore()


def get_invite_mailer() -> InviteMailer | None:
    """None when no SMTP relay is configured: an addressed invitation is
    still minted, and the response says nothing was sent."""
    return _state["invite_mailer"]  # type: ignore[no-any-return]


def get_support_mailer() -> SupportMailer | None:
    """The relay invitations go through, for the Contact support dialog
    (`gateway/support.py`); None when there is none."""
    mailer = _state["invite_mailer"]
    if mailer is None or not hasattr(mailer, "send_support_request"):
        return None
    return mailer  # type: ignore[no-any-return]


def get_email_confirmation_mailer() -> EmailConfirmationMailer | None:
    """The relay invitations go through, for the link that confirms an
    account's address (`gateway/email_verification.py`); None when there is
    none."""
    mailer = _state["invite_mailer"]
    if mailer is None or not hasattr(mailer, "send_email_confirmation"):
        return None
    return mailer  # type: ignore[no-any-return]


def get_organization_admin_notices(
    session_factory: Annotated[Any, Depends(get_session_factory)],
    mailer: Annotated[InviteMailer | None, Depends(get_invite_mailer)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationAdminNotices:
    """E-mails to an organization's admins about who administers it, through
    the relay invitations go through, linking to the dashboard."""
    return OrganizationAdminNotices(
        session_factory=session_factory,
        mailer=mailer,
        dashboard_base_url=config.dashboard_base_url,
    )


def get_invite_link_join_notices(
    session_factory: Annotated[Any, Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> InviteLinkJoinNotices:
    """E-mails to an organization's admins when someone joins it with one of
    its invite links, through the relay invitations go through; none where
    there is none."""
    mailer = _state.get("invite_mailer")
    return InviteLinkJoinNotices(
        session_factory=session_factory,
        mailer=mailer if hasattr(mailer, "send_link_join") else None,
        # Read loosely: accepting any invitation asks for this, and a join
        # that can't be e-mailed is logged, never refused.
        dashboard_base_url=getattr(config, "dashboard_base_url", None),
    )


def get_install_service() -> MessagingInstallService | None:
    """None when this deployment registered no messaging app of its own and
    offers no platform installed by link (which may have installs from when
    it had that app).

    Nullable rather than absent because that is the ordinary case, and the
    endpoints have to answer it with a refusal that says so rather than with a
    KeyError.
    """
    return _state["install_service"]  # type: ignore[no-any-return]


def get_device_links() -> Mapping[str, DeviceLinks]:
    """Each platform installed by linking a phone that this server offers,
    by platform; empty where it offers none. Apart from `get_install_service`
    because a workspace may link a phone to a daemon of its own on a server
    with no app of its own."""
    return _state["device_links"]  # type: ignore[no-any-return]


def get_resource_service() -> ResourceService:
    return _state["resource_service"]  # type: ignore[no-any-return]
