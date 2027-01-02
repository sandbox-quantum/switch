from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.account_reset import AccountReset
from switch_core.accounts.deletion import (
    AccountDeletion,
    AccountDeletionIncomplete,
    AccountDeletionRefused,
    AccountDeletionWaiting,
    Workspace,
)
from switch_core.accounts.own_organizations import OwnOrganizationsDeletion
from switch_core.apps.urls import InstalledAppUrls
from switch_core.box_cluster import box_cluster_on
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.models import KnownUserLabel
from switch_core.bridges.resource.service import ResourceService
from switch_core.chats.member_names import rename_member_clients
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.connections.broker import ServiceBroker, get_service_broker
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import TENANT_ZERO_ID, ExternalUser, User
from switch_core.db.session_scope import organization_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    claim_conflict,
    owner_stopped,
)
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore, email_taken
from switch_core.gateway.auth import (
    BROWSER_HANDOFFS,
    SESSION_ID_CLAIM,
    SIGNUP_REFUSED_DETAIL,
    AuthenticatedCaller,
    AuthenticatedSession,
    DirectoryOrganizations,
    PasswordChecksBusy,
    PasswordCheckSlot,
    connector_apps_in_dashboard,
    deployment_manager,
    describe_session_state,
    get_authenticated_caller,
    get_authenticated_session,
    get_authenticated_user_id,
    get_current_user,
    hash_password_off_loop,
    identity_session_claim,
    in_linked_organization,
    initial_tenant_claim,
    list_held_memberships,
    list_tenant_memberships,
    operator_entered_workspace,
    password_check_slot,
    password_matches_off_loop,
    session_claims,
    session_identity,
    session_signed_in,
    session_tenant,
    set_session_cookie,
    sign_out_session,
    signed_in_now,
    signup_refused_by_edge,
    tenants_held_by,
    tenants_with_invitations_for,
    verify_password_off_loop,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_agent_store,
    get_api_key_store,
    get_app_urls,
    get_bridge_store,
    get_client_lifecycle,
    get_collab_lifecycle,
    get_config,
    get_email_confirmation_mailer,
    get_external_user_store,
    get_identity_sessions,
    get_organization_admin_notices,
    get_organization_directory,
    get_organization_store,
    get_protocol,
    get_resource_service,
    get_room_service,
    get_session,
    get_session_factory,
    get_system_session,
    get_template_store,
    get_user_store,
    telemetry_user_id,
)
from switch_core.gateway.email_domains import email_kind
from switch_core.gateway.email_verification import (
    ConfirmationNotSent,
    ConfirmationRefused,
    send_confirmation,
)
from switch_core.gateway.hosted_machines import (
    MachineUnavailable,
    ensure_machine,
    hosted_settings,
)
from switch_core.gateway.identity_sessions import IdentitySessions
from switch_core.gateway.invite_mail import EmailConfirmationMailer
from switch_core.gateway.login_limits import (
    LoginAttempt,
    admit_login,
    count_signup,
    counted_address,
    refuse_signup_from,
)
from switch_core.gateway.schemas import (
    AccountDeletionCheck,
    AuthConfigResponse,
    ChangePasswordRequest,
    DeleteAccountProgress,
    DeleteAccountRequest,
    LinkedIdentity,
    LoginRequest,
    OidcLoginOptionView,
    OwnOrganizationOut,
    PendingIdentity,
    ServerDeclaration,
    SessionStateResponse,
    SessionUserResponse,
    SignOutResponse,
    SignupMachine,
    SignupRequest,
    SignupResponse,
    StartOverResponse,
    UpdateMeRequest,
)
from switch_core.gateway.sign_in_events import record_sign_in, sign_in_failed
from switch_core.gateway.workspace_creation import in_a_directory_organization
from switch_core.observability.catalogue import AUTH_SIGN_IN_FAILURES
from switch_core.observability.metrics import metrics
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.organization_directory import OrganizationDirectory
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.room_service import RoomService
from switch_core.telemetry import emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.attribution import bind_person
from switch_core.telemetry.catalogue import HEARD_FROM
from switch_core.tenant_context import tenant_scope
from switch_core.version import server_declaration
from switch_core.visibility.box_provision import ask_for_box
from switch_core.visibility.guards import get_operator_list
from switch_core.visibility.operators import OperatorList

logger = logging.getLogger(__name__)

# Where the link to the sign-up page came from, as the web dashboard read it
# from the link's `utm_source` into one of `HEARD_FROM`'s categories. A header
# rather than a field of the strict body, so a server without it ignores it.
REFERRAL_HEADER = "x-switch-referral"


def signup_referral(request: Request) -> str:
    """The sign-up's `referral`: the category the dashboard sent, `none` when
    it sent none, and `other` for a value that is not one, which no dashboard
    of this server's sends."""
    sent = request.headers.get(REFERRAL_HEADER)
    if sent is None:
        return "none"
    if sent in HEARD_FROM.values:
        return sent
    logger.warning("A sign-up carried a referral that is not a category: %r", sent[:40])
    return "other"


router = APIRouter()


async def _withdraw_unchecked(
    attempt: LoginAttempt, session: AsyncSession, slot: PasswordCheckSlot | None
) -> None:
    """Take an attempt back off its counts when its request was cancelled
    before any password check began: still waiting for a slot, or holding one
    with nothing started on it. Otherwise closing connections that are queued
    for a slot would count against an email or an address with no password
    ever checked. One whose check is already running stays counted. Shielded,
    since the request it runs for is going away."""
    if slot is not None and slot.running is not None:
        return
    try:
        # Cancelled while it read the account: that read is dropped, and
        # the refund starts a transaction of its own.
        if session.in_transaction():
            await asyncio.shield(session.rollback())
        await asyncio.shield(attempt.withdrawn(session))
    except Exception:
        logger.warning(
            "Could not take back a sign-in attempt cancelled before its check",
            exc_info=True,
        )


MACHINE_OWNER_STOPPED = "Your cloud machine is stopped. Start it in Switch Console."
MACHINE_AFTER_WORKSPACE = "Your cloud machine starts once you have created a workspace."


def _gateway_declaration() -> ServerDeclaration:
    return ServerDeclaration.model_validate(server_declaration("gateway-api"))


def _session_response(user: User) -> SessionUserResponse:
    """An authenticated session, carrying what the server is (CHOO-1865).

    Every response that establishes or confirms a session says so, which means
    a client learns the server's ranges on the call it already makes. Signing
    in, refreshing and signing out are frozen and excluded from `gateway-api`,
    so this is the one path that cannot itself be the thing that broke.
    """
    return SessionUserResponse(
        id=user.id,
        name=user.name,
        email=user.email,
        role=user.role,
        created_at=str(user.created_at),
        has_password=user.password_hash is not None,
        email_verified=user.email_verified_at is not None,
        server=_gateway_declaration(),
        telemetry_user_id=telemetry_user_id(user.id),
    )


def _telemetry_enabled() -> bool:
    telemetry = current_telemetry()
    return telemetry is not None and telemetry.enabled is True


@router.get("/version")
async def get_version(
    _user: Annotated[User, Depends(get_current_user)],
) -> ServerDeclaration:
    """What this switch-core is, and what it speaks to first-party UI clients.

    Authenticated, and scoped to this credential: a gateway session sees
    `gateway-api` and nothing else. `db-schema` is internal to switch-core and
    appears in no externally facing response at all.

    Diagnostics only — a client already receives this on every session
    response, so it never needs an extra call to stay informed.
    """
    return _gateway_declaration()


@router.post("/auth/login")
async def login(
    req: LoginRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> SessionUserResponse:
    # `get_system_session`, not `get_session`: there is no caller to take a
    # tenant from until this route decides there is one. It only ever reads
    # `users`, which is global (a person is one account across tenants), and
    # counts the attempt in `auth_attempts`, global too, so there is nothing
    # here a tenant would scope. Which workspace the new session selects comes
    # from the membership lookup, on a session of its own.
    if not config.gateway_password_login_enabled:
        raise HTTPException(status_code=403, detail="Password login is disabled")

    attempt = await admit_login(session, config, req.email, request)
    taken: PasswordCheckSlot | None = None
    try:
        user = await user_store.get_by_email(session, req.email)
        # One connection at a time, and none held across bcrypt.
        await session.commit()
        async with password_check_slot(config) as slot:
            taken = slot
            matched = await password_matches_off_loop(user, req.password, slot)
    except PasswordChecksBusy:
        await attempt.withdrawn(session)
        raise
    except asyncio.CancelledError:
        await _withdraw_unchecked(attempt, session, taken)
        raise
    if not matched:
        # Counted for the alert on password guessing; nothing about who. The
        # security event names the account when there is one, for alerting
        # on one account being guessed at.
        metrics().increment(AUTH_SIGN_IN_FAILURES, {})
        attempt.failed()
        sign_in_failed(
            request,
            method="password",
            reason="unknown_account" if user is None else "wrong_password",
            user_id=None if user is None else user.id,
            tenant_id=None,
        )
        raise HTTPException(status_code=401, detail="Invalid email or password")
    assert user is not None
    await attempt.succeeded(session)

    tenant_claim = await initial_tenant_claim(session_factory, user_store, user)
    await record_sign_in(
        session,
        request,
        user_id=user.id,
        method="password",
        details={"tenant_id": tenant_claim},
    )
    await session.commit()
    bind_person(user.id)
    emit_safely(current_telemetry(), "signed_in", {"method": "password"})
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        tenant_claim,
        signed_in_now(None),
    )
    return _session_response(user)


async def _prewarm(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    user_id: str,
    config: SwitchConfig,
    settings: HostedControllerSettings | None,
) -> SignupMachine:
    try:
        machine, _workspace = await ensure_machine(
            session, factory, user_id, config, settings
        )
    except (MachineUnavailable, CloudMachineConflict) as error:
        await session.rollback()
        logger.warning(
            "Signed-up user %s has no cloud machine warming: %s", user_id, error
        )
        return SignupMachine(status="unavailable", reason=str(error))
    await session.commit()
    await ask_for_box(
        factory,
        machine_id=machine.id,
        config=config,
        settings=settings,
        now=datetime.now(UTC),
    )
    if (conflict := claim_conflict(machine, datetime.now(UTC))) is not None:
        return SignupMachine(status="unavailable", reason=conflict)
    if owner_stopped(machine):
        return SignupMachine(status="unavailable", reason=MACHINE_OWNER_STOPPED)
    return SignupMachine(status="starting", reason=None)


async def _refuse_signup(
    session: AsyncSession, user_store: UserStore, email: str, config: SwitchConfig
) -> None:
    """Raise if this sign-up must be refused: the hourly cap is reached, or the
    email is taken. Rolls back before raising, so a refusal never leaves the
    transaction, or an advisory lock taken in it, open."""
    created, retry_after = await user_store.created_in_last_hour(session)
    if created >= config.gateway_signup_max_per_hour:
        logger.warning(
            "Refused sign-up: %d users created in the last hour (cap %d)",
            created,
            config.gateway_signup_max_per_hour,
        )
        await session.rollback()
        emit_safely(current_telemetry(), "signup_refused", {"reason": "rate_limited"})
        raise HTTPException(
            status_code=429,
            detail="Too many sign-ups in the last hour. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )
    if await user_store.get_by_email(session, email) is not None:
        await session.rollback()
        emit_safely(current_telemetry(), "signup_refused", {"reason": "email_taken"})
        raise HTTPException(status_code=409, detail="Email already registered")


@router.post("/auth/signup", status_code=201)
async def signup(
    req: SignupRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
    mailer: Annotated[
        EmailConfirmationMailer | None, Depends(get_email_confirmation_mailer)
    ],
) -> SignupResponse:
    """Open self sign-up: a new account, signed in.

    Where it lands follows `gateway_signup_mode`, as an OIDC first sign-in
    does. Under "default_tenant" it joins tenant zero by name, since no caller
    exists yet to take a tenant from, and its cloud machine starts warming:
    claimed after the account is committed, and failing to claim one never
    fails the sign-up, the response says why instead. Under "open" it joins
    nothing and creates its workspace next (`POST /organizations`), whose
    machine is warmed then.

    Nothing about the sign-up proves the address is the person's, so the
    account starts unconfirmed (`gateway/email_verification.py`) and is mailed
    a link to confirm it, where the server has a mail relay.
    """
    if not config.gateway_signup_open:
        emit_safely(current_telemetry(), "signup_refused", {"reason": "disabled"})
        raise HTTPException(status_code=403, detail="Sign-up is turned off here")
    if signup_refused_by_edge(request, config):
        logger.warning(
            "Refused sign-up: the request is marked as from a country without sign-up"
        )
        emit_safely(current_telemetry(), "signup_refused", {"reason": "country"})
        raise HTTPException(status_code=403, detail=SIGNUP_REFUSED_DETAIL)

    address = counted_address(request)
    with tenant_scope(TENANT_ZERO_ID):
        # Checked before the hash so a refusal stays cheap, and again under the
        # lock after it; neither the lock nor a connection is held across bcrypt.
        await refuse_signup_from(session, address)
        await _refuse_signup(session, user_store, req.email, config)
        await session.rollback()
        password_hash = await hash_password_off_loop(req.password)

        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": "gateway-signup"},
        )
        await refuse_signup_from(session, address)
        await _refuse_signup(session, user_store, req.email, config)
        user = User(
            name=req.display_name or req.email.split("@")[0],
            email=req.email,
            role="user",
            password_hash=password_hash,
        )
        joins_tenant_zero = config.gateway_signup_mode == "default_tenant"
        try:
            async with session.begin_nested():
                if joins_tenant_zero:
                    await user_store.create(session, user)
                else:
                    await user_store.create_without_membership(session, user)
        except IntegrityError as err:
            if not email_taken(err):
                raise
            await session.rollback()
            emit_safely(
                current_telemetry(), "signup_refused", {"reason": "email_taken"}
            )
            raise HTTPException(
                status_code=409, detail="Email already registered"
            ) from None
        await count_signup(session, config, address)
        await session.commit()
        logger.info("Signed up user %s", user.id)
        bind_person(user.id)
        emit_safely(
            current_telemetry(),
            "account_created",
            {
                "method": "signup",
                "email_kind": email_kind(user.email),
                "with_invitation": bool(
                    await tenants_with_invitations_for(session_factory, user.email)
                ),
                "referral": signup_referral(request),
            },
        )
        if joins_tenant_zero:
            emit_safely(
                current_telemetry(),
                "workspace_member_joined",
                {"via": "default_workspace", "role": "member"},
            )

        set_session_cookie(
            response,
            user,
            config.keyring,
            config.gateway_cookie_secure,
            TENANT_ZERO_ID if joins_tenant_zero else None,
            signed_in_now(None),
        )
        signed_in = _session_response(user)
        if not joins_tenant_zero:
            machine = SignupMachine(
                status="unavailable", reason=MACHINE_AFTER_WORKSPACE
            )
        elif box_cluster_on() and config.hosted_pool_size > 0:
            # A warm pool: no box at sign-up. One is
            # taken from the pool, or made, at the person's first start, so
            # the pool's boxes go to people who use them. The answer says
            # nothing is wrong, as before (Console shows nothing for
            # `starting`). With no pool, a sign-up asks for the box as before.
            machine = SignupMachine(status="starting", reason=None)
        else:
            machine = await _prewarm(
                session, session_factory, user.id, config, settings
            )
    if config.deployment_kind != "switch_cloud":
        # Only Switch Cloud asks for a confirmed address (`require_verified_email`).
        pass
    elif mailer is None:
        logger.warning(
            "Signed-up user %s can't be sent a link to confirm their address: "
            "no mail relay is configured (GATEWAY_SMTP_HOST)",
            signed_in.id,
        )
    else:
        try:
            await send_confirmation(session_factory, mailer, config, signed_in.id)
        except (ConfirmationNotSent, ConfirmationRefused):
            # Logged where raised; the person can send another.
            pass
    return SignupResponse(**signed_in.model_dump(), machine=machine)


@router.post("/auth/refresh")
async def refresh(
    request: Request,
    response: Response,
    user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> SessionUserResponse:
    # Re-mint the switch_auth cookie from the still-valid session so an active
    # client renews before expiry without re-authenticating — provider-agnostic
    # (works for password and OIDC users alike, since it re-issues from the User
    # rather than replaying either login flow). get_current_user rejects a
    # missing/expired/invalid cookie with 401, so an expired session cannot renew
    # itself; the client falls back to interactive sign-in in that case.
    #
    # `request.state.tenant_id` is what get_current_user just resolved this
    # request to — carrying it forward is the whole point: re-minting from
    # `user` alone would drop whatever tenant this session had selected.
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        request.state.tenant_id,
        session_signed_in(request),
    )
    return _session_response(user)


def _sign_out_return(config: SwitchConfig) -> str | None:
    """Where WorkOS sends the browser back to after ending an AuthKit session:
    the dashboard's sign-in page, registered as one of the AuthKit
    application's sign-out URIs; with no dashboard address, the application's
    default sign-out URI."""
    base = config.dashboard_base_url
    return None if base is None else f"{base.rstrip('/')}/login"


def _not_all_ended(failed: int, end_session_url: str | None) -> JSONResponse:
    """A 502 that still carries the sign-out: the cookie cleared, and where
    the browser goes to end its own AuthKit session. A raised HTTPException
    would drop both."""
    answer = JSONResponse(
        status_code=502,
        content={
            "detail": (
                "You're signed out of Switch everywhere, but "
                f"{failed} of your sign-ins at WorkOS could not be ended, so "
                "they may still sign you in without asking for a password. "
                "Sign in and sign out of every device again to end them."
            ),
            "end_session_url": end_session_url,
        },
    )
    answer.delete_cookie("switch_auth", path="/")
    return answer


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    identity_sessions: Annotated[IdentitySessions, Depends(get_identity_sessions)],
) -> SignOutResponse:
    """Sign out of this session: clear this browser's cookie, and refuse
    every copy of it from now on, wherever it was copied to. The account's
    other sessions are left alone; `/auth/sessions/revoke` ends them all.

    Takes no session, so a client holding an expired or broken cookie can
    always clear it, and `get_system_session` because a session belongs to no
    workspace: the revocation is one global row (`revoked_sessions`).

    A session that stood on a WorkOS AuthKit session ends that too: it is
    marked ended here, and the answer's `end_session_url` sends the browser
    to WorkOS to end it there, as signing out of any application sharing it
    does. Read with the cookie's signature checked and its expiry not, so an
    expired cookie still ends what it stood on.

    Not for a browser opened from Switch Console's one-time link
    (`gateway/browser_handoff.py`): it stands on Console's AuthKit session,
    which signing out of the browser leaves alone, as it leaves Console's
    Switch session. Only the browser's own session ends, and the answer
    sends it nowhere.
    """
    await sign_out_session(session, request, config)
    end_session_url = await _end_this_browsers_identity_session(
        session, request, config, identity_sessions
    )
    response.delete_cookie("switch_auth", path="/")
    return SignOutResponse(ok=True, end_session_url=end_session_url)


async def _end_this_browsers_identity_session(
    session: AsyncSession,
    request: Request,
    config: SwitchConfig,
    identity_sessions: IdentitySessions,
) -> str | None:
    """End the WorkOS AuthKit session this browser's cookie stands on, as
    signing out of it does, and answer where the browser goes to end it at
    WorkOS too. None for a cookie that stands on none, or one opened from
    Switch Console's one-time link (`logout`)."""
    token = request.cookies.get("switch_auth")
    payload = (
        None
        if token is None
        else session_claims(token, config.keyring, check_expiry=False)
    )
    identity_session = None if payload is None else identity_session_claim(payload)
    if payload is None or identity_session is None:
        return None
    session_id = payload.get(SESSION_ID_CLAIM)
    opened_by_console = isinstance(
        session_id, str
    ) and await BROWSER_HANDOFFS.opened_by_link(session, session_id)
    # Ends the read's transaction so no connection is held while WorkOS is
    # asked. A commit, not a rollback: nothing is pending from either caller,
    # and if something ever were, it would be kept rather than dropped.
    await session.commit()
    if opened_by_console:
        return None
    return await identity_sessions.end_here(
        payload["sub"], identity_session, _sign_out_return(config)
    )


@router.post("/auth/sessions/revoke", response_model=SignOutResponse)
async def end_my_sessions(
    request: Request,
    response: Response,
    user_id: Annotated[str, Depends(get_authenticated_user_id)],
    session: Annotated[AsyncSession, Depends(get_system_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    identity_sessions: Annotated[IdentitySessions, Depends(get_identity_sessions)],
) -> SignOutResponse | JSONResponse:
    """Sign out of all devices, this one included.

    `/auth/logout` clears only this browser's cookie, so a copy of it, or a
    session left open elsewhere, stays valid until it expires. This moves the
    account's session version on, which every cookie minted before it fails
    against. Needs no workspace selected, like `/tenants/{id}/switch`, so a
    person with several can always reach it.

    Every WorkOS AuthKit session of this person's that Switch made is revoked
    there too (those of other applications are left alone), and this browser
    is sent to end its own, as `/auth/logout` does. One that could not be
    revoked is reported with a 502; Switch's own sessions have all ended by
    then regardless.
    """
    await user_store.end_sessions(session, user_id)
    await record_server_audit_event(
        session,
        actor_user_id=user_id,
        action=ServerAuditAction.USER_SESSIONS_ENDED,
        target_type="user",
        target_id=user_id,
        details=None,
    )
    await session.commit()
    here = session_identity(request)
    failed = await identity_sessions.end_all(user_id, keep=here)
    end_session_url = (
        None
        if here is None
        else await identity_sessions.end_here(user_id, here, _sign_out_return(config))
    )
    if failed:
        return _not_all_ended(failed, end_session_url)
    response.delete_cookie("switch_auth", path="/")
    return SignOutResponse(ok=True, end_session_url=end_session_url)


async def _end_identity_sessions_before_deleting(
    identity_sessions: IdentitySessions, user_id: str, keep: str | None
) -> None:
    """End every identity-provider session of an account about to be deleted
    but `keep`, this browser's, after the deletion's own refusals have been
    checked: the rows go with the account, and a device left on a live
    AuthKit session would be signed straight back in and given a new
    account. A session that could not be ended, its listing at WorkOS
    included, refuses the deletion, to be tried again.

    One refusal can still come after this: the deletion checks again, under
    its lock, that the person is not an organization's last admin
    (`AccountDeletion.delete`), and a concurrent change can make them one.
    Their other devices are then signed out though the account stays. That
    race is accepted rather than revoking only once the account is gone,
    which would let a revoke that fails leave a device signed in to a new
    account. This browser's own sign-in is left until the deletion has gone
    through, so a person refused stays signed in here."""
    failed = await identity_sessions.end_all(user_id, keep=keep)
    if failed:
        raise HTTPException(
            status_code=502,
            detail=(
                f"{failed} of the account's sign-ins could not be ended at WorkOS, "
                "so it was not deleted. Try again in a moment."
            ),
        )


@router.get("/auth/config")
async def auth_config(
    config: Annotated[SwitchConfig, Depends(get_config)],
    app_urls: Annotated[InstalledAppUrls, Depends(get_app_urls)],
) -> AuthConfigResponse:
    # Unauthenticated on purpose: the login page reads this before any session
    # exists to decide which login methods to offer.
    return AuthConfigResponse(
        password_login_enabled=config.gateway_password_login_enabled,
        signup_enabled=config.gateway_signup_joins_tenant_zero,
        web_signup_enabled=config.gateway_signup_open and config.hosted_agents_enabled,
        account_deletion_enabled=config.gateway_allow_account_deletion,
        test_account_reset_enabled=config.gateway_allow_test_account_reset,
        oidc_enabled=config.gateway_sso_enabled,
        oidc_provider_label=config.gateway_oidc_provider_label,
        oidc_login_options=[
            OidcLoginOptionView(id=option.id, label=option.label)
            for option in config.gateway_oidc_login_options
        ],
        oidc_browser_handoff=config.gateway_sso_enabled,
        oidc_sign_up_screen=config.gateway_workos_sign_in,
        sign_in_provider=(
            config.gateway_sign_in_provider if config.gateway_sso_enabled else None
        ),
        signup_mode=config.gateway_signup_mode,
        telemetry_enabled=_telemetry_enabled(),
        deployment_kind=config.deployment_kind,
        client_app_urls=list(
            app_urls.trusted_urls()
            if hasattr(app_urls, "trusted_urls")
            else await app_urls.urls()
        ),
    )


@router.get("/auth/session")
async def session_state(
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    operators: Annotated[OperatorList, Depends(get_operator_list)],
) -> SessionStateResponse:
    """Who is signed in, which workspace this session is in, and — when it
    is in none — what would get it into one.

    Answers for every signed-in caller, including the ones `/auth/me` refuses:
    someone with no workspace yet, or with several and none selected. That is
    exactly who a client needs to ask, which is why this reports what tenant
    resolution would decide (`describe_session_state`) instead of depending on
    `get_current_user`, which raises for them.
    """
    user = await user_store.get(session, auth.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    # One connection at a time: release this one before the lookup opens its own.
    await session.commit()
    tenants = await list_tenant_memberships(session_factory, user_store, user.id)
    entered = await operator_entered_workspace(
        session_factory, user, auth.tenant_claim, tenants
    )
    tenant = session_tenant(auth.tenant_claim, tenants, entered)
    directory_organizations: DirectoryOrganizations = "not_asked"
    if (
        config.organizations_created_in_directory
        and not tenants
        and user.role != "admin"
    ):
        found = await in_a_directory_organization(
            session, user_store, organization_directory, user
        )
        directory_organizations = (
            "unreadable" if found is None else "member" if found else "none"
        )
    linked = False
    if tenant is not None and tenant.organization_id is not None:
        async with organization_session(
            session_factory, tenant.organization_id
        ) as organization_reader:
            linked = await in_linked_organization(
                organization_reader, organization_directory, tenant.organization_id
            )
    return describe_session_state(
        config,
        user,
        tenant,
        tenants,
        client_lifecycle.tenants_isolated,
        can_manage_connector_apps=await deployment_manager(session_factory, user)
        is not None,
        connector_apps_in_dashboard=await connector_apps_in_dashboard(session_factory),
        linked_organization=linked,
        directory_organizations=directory_organizations,
        # Read from the operator list only, never from `users.role`. A hint for
        # the web's navigation, so nothing is written to the operator log here:
        # `require_operator` records list changes before any operator route
        # answers.
        # Without a box cluster, not read or sent.
        hosted_operator=operators.is_operator(user.id) if box_cluster_on() else None,
    )


@router.get("/auth/me")
async def me(
    user: Annotated[User, Depends(get_current_user)],
) -> SessionUserResponse:
    return _session_response(user)


def _account_label(
    collab_lifecycle: CollaborationBridgeLifecycleService, identity: ExternalUser
) -> KnownUserLabel:
    """How a linked account is named: as its running bridge names it, or by
    its stored name, a handle, while the bridge is stopped."""
    adapter = collab_lifecycle.get_adapter(identity.bridge_id)
    if adapter is None:
        return KnownUserLabel(display_name=identity.external_username, has_handle=True)
    return adapter.known_user_label(
        identity.external_user_id, identity.external_username
    )


@router.get("/auth/me/identities")
async def my_identities(
    session: Annotated[AsyncSession, Depends(get_session)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    user: Annotated[User, Depends(get_current_user)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
) -> list[LinkedIdentity]:
    """The messaging-app accounts this user has claimed (CHOO-2137).

    An owner-only agent is only reachable by its owner over a bridge that
    appears in this list, so Switch Console reads it to warn when an agent has
    been sealed on a platform where its owner cannot be recognised. A link
    still waiting for the account to confirm it is not one of them: see
    `my_pending_identities`.
    """
    linked: list[LinkedIdentity] = []
    for identity, claim in await external_user_store.claims_of_user(session, user.id):
        bridge = await bridge_store.get(session, identity.bridge_id)
        if bridge is None:
            continue
        label = _account_label(collab_lifecycle, identity)
        linked.append(
            LinkedIdentity(
                id=identity.id,
                bridge_id=identity.bridge_id,
                bridge_display_name=bridge.display_name,
                bridge_type=bridge.type,
                external_user_id=identity.external_user_id,
                external_username=identity.external_username,
                external_display_name=label.display_name,
                has_handle=label.has_handle,
                verified=claim.verified_at is not None,
                linked_at=claim.created_at,
                awaiting_confirmation=await external_user_store.get_link_request(
                    session, identity.id, user.id
                )
                is not None,
            )
        )
    return linked


@router.get("/auth/me/identities/pending")
async def my_pending_identities(
    session: Annotated[AsyncSession, Depends(get_session)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    collab_lifecycle: Annotated[
        CollaborationBridgeLifecycleService, Depends(get_collab_lifecycle)
    ],
) -> list[PendingIdentity]:
    """The messaging-app accounts waiting to confirm a link to this user
    (CHOO-3881), which count for nothing until they do."""
    pending: list[PendingIdentity] = []
    for identity, request in await external_user_store.link_requests_of_user(
        session, user.id
    ):
        bridge = await bridge_store.get(session, identity.bridge_id)
        if bridge is None:
            continue
        requested_by = request.requested_by_user_id
        requester = (
            await user_store.get(session, requested_by)
            if requested_by is not None and requested_by != user.id
            else None
        )
        label = _account_label(collab_lifecycle, identity)
        pending.append(
            PendingIdentity(
                id=identity.id,
                bridge_id=identity.bridge_id,
                bridge_display_name=bridge.display_name,
                bridge_type=bridge.type,
                external_user_id=identity.external_user_id,
                external_username=identity.external_username,
                external_display_name=label.display_name,
                has_handle=label.has_handle,
                requested_by_name=requester.name if requester is not None else None,
                code_expires_at=request.code_expires_at,
            )
        )
    return pending


@router.get("/auth/me/deletion")
async def check_my_account_deletion(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    resource_service: Annotated[ResourceService, Depends(get_resource_service)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    mode: Literal["delete", "reset"] = "delete",
) -> AccountDeletionCheck:
    """What `DELETE /auth/me` would refuse with now, for the Gateway to say so
    before the caller types their email rather than after. Changes nothing,
    and the deletion checks again when it runs: someone else can be made an
    admin, or stop being one, in between.

    With `mode=reset`, what `POST /auth/me/reset-test-account` would refuse
    with instead (404 where resets are off). The reset tears down the
    account's cloud machine and disconnects the messaging apps of the
    workspaces it purges, so neither stops it, as both stop a deletion."""
    if mode == "delete" and not config.gateway_allow_account_deletion:
        raise HTTPException(
            status_code=404, detail="Account deletion is not enabled on this server."
        )
    if mode == "reset" and not config.gateway_allow_test_account_reset:
        raise HTTPException(
            status_code=404, detail="Test-account reset is not enabled on this server."
        )
    user = await user_store.get(session, caller.id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    deletion = _account_deletion(
        request,
        session_factory,
        protocol,
        broker,
        resource_service,
        room_service,
        user_store,
        organization_store,
        agent_store,
        api_key_store,
        template_store,
        client_lifecycle,
        notices,
        config,
    )
    workspaces = await _workspaces_to_delete(
        deletion, session_factory, user_store, user.id
    )
    notice = await deletion.machine_notice(user.id)
    machine: Literal["box", "cloud_machine"] | None = (
        "cloud_machine" if notice.kind == "vm" else notice.kind
    )
    moved_recently = notice.pre_move_copy
    if mode == "reset":
        reset = AccountReset(
            session_factory=session_factory,
            purge=request.app.state.organization_purge,
            deletion=deletion,
        )
        return AccountDeletionCheck(
            refusal=await reset.refusal(user, workspaces, keep_login=False),
            machine=machine,
            machines=notice.boxes,
            moved_recently=moved_recently,
        )
    own = _own_organizations_deletion(request, session_factory, deletion)
    organizations = await own.own_organizations(user.id)
    return AccountDeletionCheck(
        refusal=await own.refusal(session, user, workspaces, with_organizations=False),
        machine=machine,
        machines=notice.boxes,
        moved_recently=moved_recently,
        organizations=[
            OwnOrganizationOut(id=o.id, name=o.name, workspaces=o.workspaces)
            for o in organizations
        ],
        refusal_with_organizations=(
            await own.refusal(session, user, workspaces, with_organizations=True)
            if organizations
            else None
        ),
    )


@router.delete("/auth/me")
async def delete_my_account(
    req: DeleteAccountRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    resource_service: Annotated[ResourceService, Depends(get_resource_service)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    identity_sessions: Annotated[IdentitySessions, Depends(get_identity_sessions)],
    progress: bool = False,
) -> DeleteAccountProgress:
    """Delete the caller's own account, everywhere on this server.

    The account's cloud machines go first: marked deleted, their controllers
    revoked, and each box's removal confirmed gone, before anything of the
    account itself changes. While that is still under way nothing else is
    deleted, and asking again carries on. With `progress=1` (today's web
    dialog) a deletion still waiting answers 200 `finished: false` with what
    it waits on; without it, as every older client asks, it answers 409 with
    the same words, so no client ever reports a deletion that hasn't happened.

    Binds no tenant because it acts on every workspace the caller is in, each
    in a `tenant_session` of its own (`accounts/deletion.py`); `session`, with
    nothing bound, carries only the rows that belong to no workspace — the
    `users` row and its sign-in identities. The caller confirms by typing
    their email, since an SSO account has no password to ask for. A refusal
    is a 409 saying what to do first, and leaves the account untouched. The
    admins of an organization the caller was `org_admin` of are e-mailed
    after the response, once the deletion has committed and nothing here
    holds a connection.
    """
    if not config.gateway_allow_account_deletion:
        raise HTTPException(
            status_code=404, detail="Account deletion is not enabled on this server."
        )
    user = await _confirmed_user(session, user_store, caller, req)
    deletion = _account_deletion(
        request,
        session_factory,
        protocol,
        broker,
        resource_service,
        room_service,
        user_store,
        organization_store,
        agent_store,
        api_key_store,
        template_store,
        client_lifecycle,
        notices,
        config,
    )
    workspaces = await _workspaces_to_delete(
        deletion, session_factory, user_store, user.id
    )
    own = _own_organizations_deletion(request, session_factory, deletion)
    with_organizations = req.delete_organizations
    reason = await own.refusal(
        session, user, workspaces, with_organizations=with_organizations
    )
    if reason is not None:
        raise HTTPException(status_code=409, detail=reason)
    # The checks only read. Their transaction ends here, so the connection is
    # not held through a deletion that opens sessions of its own per workspace,
    # nor while WorkOS is asked to end the account's sign-ins.
    await session.commit()
    workspace_count = len(
        await list_tenant_memberships(session_factory, user_store, user.id)
    )
    age = age_days(user.created_at)
    here = session_identity(request)
    this_browser = (
        None
        if here is None
        else next(
            (
                row
                for row in await identity_sessions.live_sessions(user.id)
                if row.id == here
            ),
            None,
        )
    )
    await _end_identity_sessions_before_deleting(identity_sessions, user.id, here)
    try:
        changes = await own.delete(
            session,
            user,
            workspaces,
            with_organizations=with_organizations,
            actor_id=user.id,
            delete_messages=req.delete_messages,
        )
    except AccountDeletionWaiting as waiting:
        # Still removing the cloud machine, or a purge waiting on what lives
        # outside Switch: nothing of the account has gone.
        if not progress:
            raise HTTPException(status_code=409, detail=str(waiting)) from None
        return DeleteAccountProgress(
            ok=False, finished=False, waiting=str(waiting), end_session_url=None
        )
    except AccountDeletionRefused as refused:
        raise HTTPException(status_code=409, detail=str(refused)) from None
    except AccountDeletionIncomplete as incomplete:
        await _tell_admins_of_incomplete_deletion(session, notices, incomplete)
        raise
    emit_safely(
        current_telemetry(),
        "account_deleted",
        {"age_days": age, "workspace_count": workspace_count},
    )
    background.add_task(notices.send_all, changes)
    response.delete_cookie("switch_auth", path="/")
    # Its row went with the account; its AuthKit session is ended here, and
    # left to the browser only when WorkOS could not be asked.
    end_session_url = await identity_sessions.end_after_deletion(
        user.id, [], this_browser, _sign_out_return(config)
    )
    return DeleteAccountProgress(
        ok=True, finished=True, waiting=None, end_session_url=end_session_url
    )


@router.post("/auth/me/reset-test-account")
async def reset_test_account(
    req: DeleteAccountRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    resource_service: Annotated[ResourceService, Depends(get_resource_service)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    identity_sessions: Annotated[IdentitySessions, Depends(get_identity_sessions)],
) -> StartOverResponse:
    """Wipe the caller's own test account, on a test or canary server that
    allows it (`gateway_allow_test_account_reset`): an organization nobody
    else is in is purged whole; elsewhere only the workspaces the caller is
    alone in are purged, and the caller leaves the rest, the server's default
    workspace included (`accounts/account_reset.py`). Refused with a 409 for
    anything `DELETE /auth/me` refuses. A refusal found before the teardown
    changes nothing; one raised later (rare: someone's role changing mid-reset,
    say) can leave the reset part-done, and asking again finishes it or says
    what still stands in the way. While a
    cloud machine is still being torn down it answers `finished: false` with
    what it waits on, having signed nobody out; asking again finishes it."""
    reset, user, workspaces = await _test_reset(
        req,
        request,
        session,
        session_factory,
        caller,
        user_store,
        organization_store,
        agent_store,
        api_key_store,
        template_store,
        protocol,
        resource_service,
        room_service,
        broker,
        client_lifecycle,
        notices,
        config,
    )
    # The reset decides its refusals as it goes, and the account's identity
    # sessions go with it, so they are read first and ended at WorkOS only
    # once it has gone through: a refused or waiting reset signs nobody out.
    # A test account signing straight back in afterwards is the fresh start a
    # reset is for, so one that could not be revoked is logged, not refused.
    user_id = user.id
    here = session_identity(request)
    live = await identity_sessions.live_sessions(user_id)
    try:
        changes = await reset.reset(session, user, workspaces, keep_login=False)
    except AccountDeletionWaiting as waiting:
        return StartOverResponse(
            finished=False, waiting=str(waiting), end_session_url=None
        )
    except AccountDeletionRefused as refused:
        raise HTTPException(status_code=409, detail=str(refused)) from None
    except AccountDeletionIncomplete as incomplete:
        await _tell_admins_of_incomplete_deletion(session, notices, incomplete)
        raise
    background.add_task(notices.send_all, changes)
    this_browser = next((row for row in live if row.id == here), None)
    end_session_url = await identity_sessions.end_after_deletion(
        user_id,
        [row for row in live if row is not this_browser],
        this_browser,
        _sign_out_return(config),
    )
    response.delete_cookie("switch_auth", path="/")
    return StartOverResponse(
        finished=True, waiting=None, end_session_url=end_session_url
    )


@router.post("/auth/me/start-over")
async def start_over(
    req: DeleteAccountRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    caller: Annotated[AuthenticatedCaller, Depends(get_authenticated_caller)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    api_key_store: Annotated[ApiKeyStore, Depends(get_api_key_store)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    resource_service: Annotated[ResourceService, Depends(get_resource_service)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
    notices: Annotated[
        OrganizationAdminNotices, Depends(get_organization_admin_notices)
    ],
    config: Annotated[SwitchConfig, Depends(get_config)],
    identity_sessions: Annotated[IdentitySessions, Depends(get_identity_sessions)],
) -> StartOverResponse:
    """Wipe what the caller's test account owns but keep its login, on a
    server that allows test-account resets: the workspaces a reset purges
    and the account's cloud machines go, and the caller is signed out, so
    signing in again starts from creating a workspace. A session that stood
    on a WorkOS AuthKit session ends that too, as signing out does
    (`end_session_url`). While a cloud machine is still being torn down it
    answers `finished: false` with what it waits on, having signed nobody
    out; asking again finishes it."""
    reset, user, workspaces = await _test_reset(
        req,
        request,
        session,
        session_factory,
        caller,
        user_store,
        organization_store,
        agent_store,
        api_key_store,
        template_store,
        protocol,
        resource_service,
        room_service,
        broker,
        client_lifecycle,
        notices,
        config,
    )
    try:
        await reset.reset(session, user, workspaces, keep_login=True)
    except AccountDeletionWaiting as waiting:
        return StartOverResponse(
            finished=False, waiting=str(waiting), end_session_url=None
        )
    except AccountDeletionRefused as refused:
        raise HTTPException(status_code=409, detail=str(refused)) from None
    end_session_url = await _end_this_browsers_identity_session(
        session, request, config, identity_sessions
    )
    response.delete_cookie("switch_auth", path="/")
    return StartOverResponse(
        finished=True, waiting=None, end_session_url=end_session_url
    )


async def _test_reset(
    req: DeleteAccountRequest,
    request: Request,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    caller: AuthenticatedCaller,
    user_store: UserStore,
    organization_store: OrganizationStore,
    agent_store: AgentStore,
    api_key_store: ApiKeyStore,
    template_store: TemplateStore,
    protocol: AgentCore,
    resource_service: ResourceService,
    room_service: RoomService,
    broker: ServiceBroker,
    client_lifecycle: ClientLifecycleService,
    notices: OrganizationAdminNotices,
    config: SwitchConfig,
) -> tuple[AccountReset, User, list[Workspace]]:
    """The reset for the caller's confirmed account and its workspaces, on a
    server that allows test-account resets; 404 elsewhere. Commits the
    caller's session, which is not held through the reset."""
    if not config.gateway_allow_test_account_reset:
        raise HTTPException(
            status_code=404, detail="Test-account reset is not enabled on this server."
        )
    user = await _confirmed_user(session, user_store, caller, req)
    deletion = _account_deletion(
        request,
        session_factory,
        protocol,
        broker,
        resource_service,
        room_service,
        user_store,
        organization_store,
        agent_store,
        api_key_store,
        template_store,
        client_lifecycle,
        notices,
        config,
    )
    reset = AccountReset(
        session_factory=session_factory,
        purge=request.app.state.organization_purge,
        deletion=deletion,
    )
    workspaces = await _workspaces_to_delete(
        deletion, session_factory, user_store, user.id
    )
    # As `delete_my_account`: not held through the purges and the deletion.
    await session.commit()
    return reset, user, workspaces


async def _tell_admins_of_incomplete_deletion(
    session: AsyncSession,
    notices: OrganizationAdminNotices,
    incomplete: AccountDeletionIncomplete,
) -> None:
    """E-mail the admins of the organizations a failed deletion already took
    the person's admin role from, before the failure becomes the response:
    an error response runs no background task. The request's transaction is
    rolled back first, so none is held while the relay is talked to."""
    await session.rollback()
    await notices.send_all(incomplete.admin_changes)


async def _confirmed_user(
    session: AsyncSession,
    user_store: UserStore,
    caller: AuthenticatedCaller,
    req: DeleteAccountRequest,
) -> User:
    user = await user_store.get(session, caller.id)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    if req.email.strip().lower() != user.email.lower():
        raise HTTPException(
            status_code=400, detail="That email doesn't match this account."
        )
    return user


def _account_deletion(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    protocol: AgentCore,
    broker: ServiceBroker,
    resource_service: ResourceService,
    room_service: RoomService,
    user_store: UserStore,
    organization_store: OrganizationStore,
    agent_store: AgentStore,
    api_key_store: ApiKeyStore,
    template_store: TemplateStore,
    client_lifecycle: ClientLifecycleService,
    notices: OrganizationAdminNotices,
    config: SwitchConfig,
) -> AccountDeletion:
    return AccountDeletion(
        session_factory=session_factory,
        protocol=protocol,
        # Set by the wiring when agent management runs (`switch_core.main`).
        management=getattr(request.app.state, "controller_revoker", None),
        broker=broker,
        resources=resource_service,
        rooms=room_service,
        sign_in_flows=request.app.state.sign_in_flows,
        users=user_store,
        organizations=organization_store,
        agents=agent_store,
        api_keys=api_key_store,
        templates=template_store,
        clients=client_lifecycle,
        admin_email=config.gateway_admin_email,
        admin_notices=notices,
        machines=request.app.state.organization_purge,
    )


def _own_organizations_deletion(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    deletion: AccountDeletion,
) -> OwnOrganizationsDeletion:
    return OwnOrganizationsDeletion(
        session_factory=session_factory,
        purge=request.app.state.organization_purge,
        deletion=deletion,
        outside=request.app.state.outside_switch,
    )


async def _workspaces_to_delete(
    deletion: AccountDeletion,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> list[Workspace]:
    memberships = [
        Workspace(id=m.id, name=m.name, role=m.role)
        for m in await list_held_memberships(session_factory, user_store, user_id)
    ]
    return await deletion.with_former_workspaces(user_id, memberships)


@router.patch("/auth/me")
async def update_me(
    req: UpdateMeRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user: Annotated[User, Depends(get_current_user)],
) -> SessionUserResponse:
    """Change the signed-in person's display name.

    Like the password change, this writes the `User` that `get_current_user`
    handed over and commits the session `get_session` handed over, which are
    the same object within a request.
    """
    user.name = req.name
    await session.commit()
    # The name other members see beside what this person writes in a
    # Console chat is their member client's, copied when it was made.
    await rename_member_clients(
        session_factory,
        await tenants_held_by(session_factory, user.id),
        user.id,
        req.name,
    )
    return _session_response(user)


@router.put("/auth/me/password")
async def change_password(
    req: ChangePasswordRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> dict[str, bool]:
    """Change the signed-in person's password, signing them out everywhere
    else. The current password is checked as a sign-in is: counted against
    the per-email and per-address limits first, then in a password check
    slot.

    The database ends every session on a password change
    (`db/session_version_ddl.py`), this one included, so the cookie is
    minted again from the row as it now stands: whoever changed the password
    stays signed in here, and every other copy of the old cookie is refused.
    """
    # Counted as a sign-in is, against the account's email and the client's
    # address. `admit_login` commits, so no connection is held across bcrypt.
    attempt = await admit_login(session, config, user.email, request)
    taken: PasswordCheckSlot | None = None
    try:
        async with password_check_slot(config) as slot:
            taken = slot
            matched = await verify_password_off_loop(
                req.current_password, user.password_hash, slot
            )
    except PasswordChecksBusy:
        await attempt.withdrawn(session)
        raise
    except asyncio.CancelledError:
        await _withdraw_unchecked(attempt, session, taken)
        raise
    if not matched:
        attempt.failed()
        raise HTTPException(status_code=403, detail="Current password is incorrect")
    await attempt.succeeded(session)

    user.password_hash = await hash_password_off_loop(req.new_password)
    await session.commit()
    await session.refresh(user)
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        request.state.tenant_id,
        session_signed_in(request),
    )
    return {"ok": True}
