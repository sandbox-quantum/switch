from __future__ import annotations

import asyncio
import datetime
import functools
import logging
import math
import secrets
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import HTTPConnection

from switch_core import room_admins, room_policy
from switch_core.accounts.service_account import sign_in_refusal
from switch_core.accounts.suspension import (
    ACCOUNT_SUSPENDED_CODE,
    ACCOUNT_SUSPENDED_MESSAGE,
)
from switch_core.archived_workspace import WORKSPACE_ARCHIVED, archived_since
from switch_core.authz import (
    ORGANIZATION_ADMIN_ROLE,
    ORGANIZATION_ADMIN_TENANT_ROLE,
    Principal,
    require_group_filing,
)
from switch_core.config import SwitchConfig
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    App,
    Organization,
    OrganizationMember,
    PublicSandbox,
    Room,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.browser_handoff_store import BrowserHandoffStore
from switch_core.db.stores.revoked_session_store import RevokedSessionStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.tenant_lookup import (
    directory_organizations_of_user,
    only_organization_id,
    tenant_of_invitation,
    tenants_bindable_by_user,
    tenants_inviting_email,
    tenants_of_organization,
    tenants_of_user,
    tenants_open_to_domain,
)
from switch_core.feature_flags import public_apps_enabled
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.identity_sessions import identity_sessions_of
from switch_core.gateway.public_apps import (
    GUEST_APP_CLAIM,
    GUEST_SANDBOX_CLAIM,
    PUBLIC_GUEST_SCOPE,
    PublicAppConfig,
    extract_guest_bearer,
    parse_public_config,
)
from switch_core.gateway.schemas import (
    OrganizationSummary,
    SessionStateResponse,
    SessionStateUser,
    TenantMembershipResponse,
)
from switch_core.keys import Keyring, KeyringError, Purpose
from switch_core.logging_context import log_context
from switch_core.organization_directory import OrganizationDirectory
from switch_core.room_policy import RoomAction, RoomCaller, RoomDecision
from switch_core.telemetry.attribution import attributed_to_person, bind_person
from switch_core.tenant_context import tenant_scope

logger = logging.getLogger(__name__)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 24
# The `users.session_version` a session was minted with. A cookie minted before
# the claim existed carries none and counts as 0, the value every account
# started at, so the deploy that added it signed nobody out.
SESSION_VERSION_CLAIM = "sv"
# When the person last proved who they are, as a UNIX time. Every re-mint
# (refresh, switching workspace) carries it forward, and no session outlives
# it by more than `SESSION_MAX_AGE`, however often it is refreshed: then the
# person signs in again. A cookie minted before the claim existed is taken
# to have signed in when it was minted (`iat`), the earliest moment it can
# vouch for, so the deploy that added it signed nobody out early.
AUTH_TIME_CLAIM = "auth_time"
SESSION_MAX_AGE = datetime.timedelta(days=14)
# Which sign-in a cookie belongs to: a random id minted at sign-in and carried
# by every re-mint of that session, so signing out (`/auth/logout`) refuses
# every copy of the session's cookie, wherever it was copied, and leaves the
# person's other sessions alone (`revoked_sessions`). A cookie minted before
# the claim existed carries none: it cannot be signed out of on its own, and
# is given an id the next time it is minted again.
SESSION_ID_CLAIM = "sid"
# The identity-provider session a sign-in through WorkOS AuthKit stands on: an
# `identity_sessions` row id, never the provider's own session id. Absent for
# a password or generic OIDC sign-in. Carried by every re-mint, like the
# session's id.
IDENTITY_SESSION_CLAIM = "isid"

REVOKED_SESSIONS = RevokedSessionStore()
# The one-time sign-ins Switch Console hands a browser
# (`gateway/browser_handoff.py`). Signing out of a session signs out the
# browser sessions it opened, so this module reads them too.
BROWSER_HANDOFFS = BrowserHandoffStore(session_max_age=SESSION_MAX_AGE)

# The `error` discriminator on the three tenant-resolution failures a client
# has to tell apart. A bare `{"detail": [...]}` is indistinguishable from
# FastAPI's own validation failures, and the status code alone does not
# separate "choose a workspace" from "the one you chose is gone" — both of
# which the caller can fix without help, unlike the third.
TENANT_SELECTION_REQUIRED = "tenant_selection_required"
TENANT_SELECTION_INVALID = "tenant_selection_invalid"
TENANT_MEMBERSHIP_UNRESOLVED = "tenant_membership_unresolved"
# The workspace a member's session names, or their only one, was archived.
TENANT_ARCHIVED = "tenant_archived"
# A write from a dashboard tab showing another workspace than the session's.
WORKSPACE_MISMATCH = "workspace_mismatch"

# The workspace the dashboard page sending a request shows. The session's
# workspace is a claim in a cookie every tab shares, so a tab left open after
# another tab switched workspace would otherwise write into the new one while
# still showing the old. Only the dashboard sends it; a request without it is
# bound as it always was.
WORKSPACE_HEADER = "X-Switch-Workspace"


SIGNUP_REFUSED_DETAIL = "New Switch accounts are not available in your country."


def signup_refused_by_edge(request: Request, config: SwitchConfig) -> bool:
    """Whether the edge in front of the server marked this request as one
    that may not create an account (`gateway_signup_refused_header`)."""
    header = config.gateway_signup_refused_header
    return header is not None and header in request.headers


def hash_password(password: str) -> str:
    result: bytes = bcrypt.hashpw(password.encode(), bcrypt.gensalt())
    return result.decode()


def verify_password(password: str, password_hash: str | None) -> bool:
    # OIDC-provisioned users have no local password hash — password login must
    # fail cleanly for them rather than raising.
    if password_hash is None:
        return False
    result: bool = bcrypt.checkpw(password.encode(), password_hash.encode())
    return result


async def hash_password_off_loop(password: str) -> str:
    """`hash_password` on a worker thread.

    bcrypt is slow on purpose, a few hundred milliseconds of CPU per call, and
    it holds the event loop for all of it: on the loop, every other request in
    the process waits behind one login. Call it with no transaction open, too,
    or the connection waits with them.
    """
    return await asyncio.to_thread(hash_password, password)


# Each event loop's own semaphore: one per process in production, and one
# per test, whose loops come and go.
_password_checks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


class PasswordChecksBusy(HTTPException):
    """Every password check slot stayed taken for the whole wait."""

    def __init__(self, waited_seconds: float) -> None:
        wait = max(1, math.ceil(waited_seconds))
        super().__init__(
            status_code=429,
            detail="Switch is busy checking other passwords. Try again in "
            f"{wait} second{'s' if wait != 1 else ''}.",
            headers={"Retry-After": str(wait)},
        )


class PasswordCheckSlot:
    """One of the process's password check slots (`password_check_slot`)."""

    def __init__(self) -> None:
        self.running: asyncio.Future[Any] | None = None

    async def run[T](self, check: Callable[..., T], *args: Any) -> T:
        """`check` on a worker thread. The slot stays taken until the thread
        is done, even if the request is cancelled before it is."""
        running = asyncio.ensure_future(asyncio.to_thread(check, *args))
        self.running = running
        return await asyncio.shield(running)


@asynccontextmanager
async def password_check_slot(config: SwitchConfig) -> AsyncIterator[PasswordCheckSlot]:
    """Hold one of the process's password check slots
    (`gateway_password_checks_at_once`), or raise `PasswordChecksBusy` if
    none frees within `gateway_password_check_wait_seconds`. Taken only once
    an attempt has passed the per-email and per-address limits, so a locked
    out caller never holds one; the caller takes a refused attempt back off
    those counts."""
    loop = asyncio.get_running_loop()
    slots = _password_checks.get(loop)
    if slots is None:
        slots = _password_checks[loop] = asyncio.Semaphore(
            config.gateway_password_checks_at_once
        )
    try:
        await asyncio.wait_for(
            slots.acquire(), timeout=config.gateway_password_check_wait_seconds
        )
    except TimeoutError:
        logger.warning(
            "Refused a password check: %d already running and none finished within %gs",
            config.gateway_password_checks_at_once,
            config.gateway_password_check_wait_seconds,
        )
        raise PasswordChecksBusy(config.gateway_password_check_wait_seconds) from None
    slot = PasswordCheckSlot()
    try:
        yield slot
    finally:
        if slot.running is not None and not slot.running.done():
            slot.running.add_done_callback(lambda _: slots.release())
        else:
            slots.release()


async def verify_password_off_loop(
    password: str, password_hash: str | None, slot: PasswordCheckSlot
) -> bool:
    """`verify_password` on a worker thread, for the same reason as
    `hash_password_off_loop`, in a password check slot the caller holds."""
    return await slot.run(verify_password, password, password_hash)


@functools.cache
def _stand_in_hash() -> str:
    """A hash of a password nobody has, made once a process at the cost
    `hash_password` uses, to compare against where there is no account's."""
    return hash_password(secrets.token_urlsafe(32))


def password_matches(user: User | None, password: str) -> bool:
    """Whether `password` is `user`'s, at the cost of exactly one bcrypt
    comparison whether or not there is an account, or one with a password.

    A sign-in that answered sooner for an email with no account would say by
    its timing alone which emails have one, whatever its answer said.
    """
    if user is None or user.password_hash is None:
        bcrypt.checkpw(password.encode(), _stand_in_hash().encode())
        return False
    return verify_password(password, user.password_hash)


async def password_matches_off_loop(
    user: User | None, password: str, slot: PasswordCheckSlot
) -> bool:
    """`password_matches` on a worker thread, for the same reason as
    `hash_password_off_loop`, in a password check slot the caller holds."""
    return await slot.run(password_matches, user, password)


def create_jwt(
    user_id: str,
    email: str,
    role: str,
    keyring: Keyring,
    tenant_id: str | None,
    *,
    session_version: int,
    auth_time: datetime.datetime,
    session_id: str,
    identity_session: str | None,
) -> str:
    """Sign a session JWT. `tenant_id` is the caller's selected tenant, or
    `None` for a session that has not selected one yet (a fresh login, or a
    multi-membership account that has never called `/tenants/{id}/switch`).

    The claim only ever *selects*: `_resolve_tenant_id` re-checks it against a
    live membership row on every request, so a forged or stale value buys
    nothing (`docs/old/multi-tenancy-phase2-tenants.md`, §3).

    `auth_time` is when the person signed in: now, for a sign-in, and the
    presented session's own (`session_auth_time`) for a re-mint. A session
    signed in `SESSION_MAX_AGE` ago or longer is refused with 401 rather than
    minted again. `session_id` is the session's (`SESSION_ID_CLAIM`): new for
    a sign-in, the presented session's own for a re-mint. So is
    `identity_session` (`IDENTITY_SESSION_CLAIM`), so a session stays on the
    identity-provider session it signed in with.
    """
    now = datetime.datetime.now(datetime.UTC)
    payload: dict[str, object] = {
        "sub": user_id,
        "email": email,
        "role": role,
        "tenant_id": tenant_id,
        SESSION_VERSION_CLAIM: session_version,
        AUTH_TIME_CLAIM: int(auth_time.timestamp()),
        SESSION_ID_CLAIM: session_id,
        "exp": session_expires_at(now, auth_time),
        "iat": now,
    }
    if identity_session is not None:
        payload[IDENTITY_SESSION_CLAIM] = identity_session
    return jwt.encode(
        payload,
        keyring.derive(Purpose.SESSION),
        algorithm=JWT_ALGORITHM,
        headers={"kid": keyring.current.id},
    )


def session_expires_at(
    now: datetime.datetime, auth_time: datetime.datetime
) -> datetime.datetime:
    """When a session minted at `now` expires: `JWT_EXPIRY_HOURS` from now,
    or `SESSION_MAX_AGE` after its sign-in if that comes first. 401 for a
    session already past the second."""
    signed_in_until = auth_time + SESSION_MAX_AGE
    if signed_in_until <= now:
        raise HTTPException(status_code=401, detail="Session too old; sign in again")
    return min(now + datetime.timedelta(hours=JWT_EXPIRY_HOURS), signed_in_until)


@dataclass(frozen=True)
class SignedIn:
    """Which sign-in a session cookie is minted for: its id
    (`SESSION_ID_CLAIM`), when the person proved who they are
    (`AUTH_TIME_CLAIM`), and the identity-provider session it stands on
    (`IDENTITY_SESSION_CLAIM`), if any. New for a sign-in (`signed_in_now`);
    the presented session's own for every re-mint (`session_signed_in`)."""

    session_id: str
    at: datetime.datetime
    identity_session: str | None


def signed_in_now(identity_session: str | None) -> SignedIn:
    """A new session, for someone who has just signed in, standing on
    `identity_session` for a sign-in through WorkOS AuthKit."""
    return SignedIn(
        session_id=secrets.token_urlsafe(16),
        at=datetime.datetime.now(datetime.UTC),
        identity_session=identity_session,
    )


def session_signed_in(request: Request) -> SignedIn:
    """The request's session, for minting it again: its id, when it signed
    in (`session_auth_time`) and the identity-provider session it stands on
    (`session_identity`). A cookie minted before sessions had ids is given
    one here, and can be signed out of on its own from then on."""
    return SignedIn(
        session_id=session_id_of(request) or secrets.token_urlsafe(16),
        at=session_auth_time(request),
        identity_session=session_identity(request),
    )


def new_session_id() -> str:
    """An id for a session no one has signed in to yet (`SESSION_ID_CLAIM`),
    for a sign-in proved somewhere else: a browser redeeming the code Switch
    Console handed it (`gateway/browser_handoff.py`) opens a session of its
    own, with Console's sign-in time."""
    return secrets.token_urlsafe(16)


def session_id_of(request: Request) -> str | None:
    """The id of the request's session (`SESSION_ID_CLAIM`), or None for a
    cookie minted before sessions had ids. Set wherever the session cookie
    is authenticated, like `session_auth_time`, and raises where it was not.
    """
    if not hasattr(request.state, "session_id"):
        raise RuntimeError(
            "session_id_of read on a request whose session was not authenticated"
        )
    session_id: str | None = request.state.session_id
    return session_id


def set_session_cookie(
    response: Response,
    user: User,
    keyring: Keyring,
    secure: bool,
    tenant_id: str | None,
    signed_in: SignedIn,
) -> None:
    """Mint the switch_auth session cookie for an authenticated user.

    Shared by password login, the OIDC callback, `/auth/refresh` and
    `/tenants/{id}/switch` so the session contract stays identical regardless
    of how the user proved their identity or picked their tenant. Every one of
    those four must pass `tenant_id` explicitly — `/auth/refresh` is the path
    most likely to get this wrong, because it re-mints from the still-valid
    `User` alone otherwise, silently dropping whatever tenant was selected.

    `secure` gates the Secure flag: True on HTTPS deployments so the JWT is
    never sent over plain HTTP, False for local dev served over http://.

    `signed_in` is `signed_in_now()` for a sign-in, and
    `session_signed_in(request)` for every re-mint, so refreshing or switching
    workspace keeps the session's id and never extends it past
    `SESSION_MAX_AGE`.

    An account nobody may be signed in as is refused here, which is every way
    a session starts (`refuse_sign_in`).
    """
    refuse_sign_in(user)
    now = datetime.datetime.now(datetime.UTC)
    expires_at = session_expires_at(now, signed_in.at)
    token = create_jwt(
        user.id,
        user.email,
        user.role,
        keyring,
        tenant_id,
        session_version=user.session_version,
        auth_time=signed_in.at,
        session_id=signed_in.session_id,
        identity_session=signed_in.identity_session,
    )
    response.set_cookie(
        key="switch_auth",
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=int((expires_at - now).total_seconds()),
        path="/",
    )


def refuse_sign_in(user: User) -> None:
    """403 for an account nobody may be signed in as: a suspended one
    (`accounts/suspension.py`), or the agent-registration service account
    (`service_account.sign_in_refusal`). Suspending an account also ends its
    sessions, so this is what keeps it from starting another, and the check
    on every request is what stands if that were missed."""
    if user.suspended_at is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "error": ACCOUNT_SUSPENDED_CODE,
                "message": ACCOUNT_SUSPENDED_MESSAGE,
            },
        )
    refusal = sign_in_refusal(user)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)


def _session_key(token: str, keyring: Keyring) -> bytes | str:
    """The key a session token was signed with, named by its `kid`.

    A token with no `kid` was signed with `JWT_SECRET_KEY` before
    `SECRET_KEYS`, and verifies only while that is still set.
    """
    key_id = jwt.get_unverified_header(token).get("kid")
    if key_id is None:
        if keyring.legacy_secret is None:
            raise jwt.InvalidTokenError("session predates SECRET_KEYS")
        return keyring.legacy_secret
    if not isinstance(key_id, str):
        raise jwt.InvalidTokenError("malformed kid")
    try:
        return keyring.derive(Purpose.SESSION, key_id)
    except KeyringError as exc:
        raise jwt.InvalidTokenError(str(exc)) from exc


def session_claims(
    token: str, keyring: Keyring, *, check_expiry: bool
) -> dict[str, Any] | None:
    """A session token's claims, if its signature checks out and, with
    `check_expiry`, it has not expired; None otherwise. Signing out reads
    them without the expiry, since it ends what an expired cookie stood on
    too. Reads nothing: whether the session was ended since, or the user is
    still there, is for authentication to ask."""
    try:
        payload = jwt.decode(
            token,
            _session_key(token, keyring),
            algorithms=[JWT_ALGORITHM],
            options={"verify_exp": check_expiry},
        )
    except jwt.InvalidTokenError:
        return None
    return payload if isinstance(payload, dict) else None


def session_subject(token: str, keyring: Keyring) -> str | None:
    """The user a session token names, as `session_claims` reads it."""
    payload = session_claims(token, keyring, check_expiry=True)
    subject = payload.get("sub") if payload is not None else None
    return subject if isinstance(subject, str) else None


def decode_jwt(token: str, keyring: Keyring) -> dict:
    try:
        return jwt.decode(
            token, _session_key(token, keyring), algorithms=[JWT_ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


async def _authenticate(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> dict:
    """Decode the switch_auth cookie and confirm its subject still exists.

    Nothing here binds a tenant — both reads are on `users`, which carries no
    tenant column and so no policy, so a session with nothing bound is the
    honest way to read it. Shared by `get_current_user` (which goes on to bind
    one) and `get_authenticated_user_id` (which deliberately does not).
    """
    payload = _session_claims(request, config)
    await _require_current_session(request, session_factory, user_store, payload)
    return payload


def _session_claims(request: HTTPConnection, config: SwitchConfig) -> dict:
    """The session cookie's (or `public_guest` bearer token's, when `public_apps`
    is enabled) claims, verified. Also records on the request when the session
    signed in, for a route that mints it again (`session_auth_time`)."""
    bearer = (
        extract_guest_bearer(request)
        if public_apps_enabled(getattr(config, "feature_flags", {}))
        else None
    )
    if bearer is not None:
        payload = decode_jwt(bearer, config.keyring)
        if payload.get("scope") != PUBLIC_GUEST_SCOPE:
            raise HTTPException(status_code=401, detail="Invalid bearer token")
    else:
        token = request.cookies.get("switch_auth")
        if token is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        payload = decode_jwt(token, config.keyring)
    request.state.session_auth_time = _auth_time(payload)
    request.state.session_id = _session_id(payload)
    request.state.identity_session = identity_session_claim(payload)
    return payload


def guest_context(request: HTTPConnection) -> tuple[str, str, PublicAppConfig] | None:
    """Return `(sandbox_id, app_slug, public_config)` when the current
    request was authenticated as an anonymous public-app guest, else None."""
    sandbox_id = getattr(request.state, "guest_sandbox_id", None)
    app_slug = getattr(request.state, "guest_app_slug", None)
    public_config = getattr(request.state, "guest_public_config", None)
    if (
        isinstance(sandbox_id, str)
        and isinstance(app_slug, str)
        and isinstance(public_config, PublicAppConfig)
    ):
        return sandbox_id, app_slug, public_config
    return None


async def _validate_guest_session(
    connection: HTTPConnection,
    session: AsyncSession,
    user: User,
    tenant_id: str,
    payload: dict,
) -> None:
    """Verify that a `public_guest` token (or any `User` with `sandbox_id`)
    belongs to an active, unrevoked, unexpired `PublicSandbox` whose app
    still has public access enabled, and stamp guest context on `request.state`."""
    is_guest_claim = payload.get("scope") == PUBLIC_GUEST_SCOPE
    if user.sandbox_id is None and not is_guest_claim:
        return
    if user.sandbox_id is None or not is_guest_claim:
        raise HTTPException(status_code=401, detail="Invalid guest session")
    sandbox_id = payload.get(GUEST_SANDBOX_CLAIM)
    app_slug = payload.get(GUEST_APP_CLAIM)
    if (
        not isinstance(sandbox_id, str)
        or not isinstance(app_slug, str)
        or sandbox_id != user.sandbox_id
    ):
        raise HTTPException(status_code=401, detail="Invalid guest session")
    now = datetime.datetime.now(datetime.UTC)
    sandbox = await session.get(PublicSandbox, (tenant_id, sandbox_id))
    if (
        sandbox is None
        or sandbox.revoked_at is not None
        or sandbox.expires_at <= now
        or sandbox.app_slug != app_slug
    ):
        raise HTTPException(status_code=401, detail="Guest sandbox expired")
    from sqlalchemy import select as sa_select

    app = await session.scalar(sa_select(App).where(App.slug == app_slug))
    if app is None:
        raise HTTPException(status_code=403, detail="Public app is no longer available")
    pub = parse_public_config(app.public_config)
    if not pub.enabled:
        raise HTTPException(
            status_code=403, detail="Public access to this app is disabled"
        )
    connection.state.guest_sandbox_id = sandbox.id
    connection.state.guest_app_slug = app_slug
    connection.state.guest_public_config = pub


def _auth_time(payload: dict) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(
        payload.get(AUTH_TIME_CLAIM, payload["iat"]), datetime.UTC
    )


def _session_id(payload: dict) -> str | None:
    session_id = payload.get(SESSION_ID_CLAIM)
    return session_id if isinstance(session_id, str) else None


def identity_session_claim(payload: dict) -> str | None:
    """The identity-provider session a session's claims stand on, if any."""
    value = payload.get(IDENTITY_SESSION_CLAIM)
    return value if isinstance(value, str) and value else None


def session_auth_time(request: Request) -> datetime.datetime:
    """When the request's session signed in, for minting it again.

    Set by every dependency that authenticates the session cookie, so a route
    that re-mints one without having authenticated it is a bug, and fails here
    rather than starting the session's lifetime over.
    """
    auth_time: datetime.datetime | None = getattr(
        request.state, "session_auth_time", None
    )
    if auth_time is None:
        raise RuntimeError(
            "session_auth_time read on a request whose session was not authenticated"
        )
    return auth_time


def session_identity(request: Request) -> str | None:
    """The identity-provider session the request's session stands on, for
    minting it again: a re-mint keeps it, as it keeps `session_auth_time`.
    Raises, as that does, on a request whose session was not authenticated."""
    if not hasattr(request.state, "identity_session"):
        raise RuntimeError(
            "session_identity read on a request whose session was not authenticated"
        )
    identity_session: str | None = request.state.identity_session
    return identity_session


def _session_version(payload: dict) -> int:
    return int(payload.get(SESSION_VERSION_CLAIM, 0))


def _refuse_ended_session(current_version: int, payload: dict) -> None:
    """401 for a cookie minted before the account's sessions were ended: a
    password change, losing the server-admin role, or "Sign out of all
    devices" (`users.session_version`)."""
    if current_version != _session_version(payload):
        raise HTTPException(status_code=401, detail="Session ended")


async def _signed_out(session: AsyncSession, session_id: str | None) -> bool:
    return session_id is not None and await REVOKED_SESSIONS.is_revoked(
        session, session_id
    )


async def _refuse_signed_out_session(session: AsyncSession, payload: dict) -> None:
    """401 for a copy of a cookie whose session was signed out of
    (`/auth/logout`), wherever it was copied to."""
    if await _signed_out(session, _session_id(payload)):
        raise HTTPException(status_code=401, detail="Session ended")


async def _check_session(
    connection: HTTPConnection, db: AsyncSession, current_version: int, payload: dict
) -> None:
    """401 for a session that no longer stands: its account's sessions were
    ended since it was minted (`_refuse_ended_session`), it was signed out of
    (`_refuse_signed_out_session`), or the identity-provider session it signed
    in with has ended (`gateway/identity_sessions.py`). `db` is a session the
    caller already holds; both are read on it."""
    _refuse_ended_session(current_version, payload)
    await _refuse_signed_out_session(db, payload)
    identity_session = identity_session_claim(payload)
    if identity_session is not None:
        await identity_sessions_of(connection).require_live(
            db, payload["sub"], identity_session
        )


async def _require_current_session(
    connection: HTTPConnection,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    payload: dict,
) -> None:
    """The cookie's subject still exists and its session still stands
    (`_check_session`)."""
    async with session_factory() as system_session:
        user = await user_store.get(system_session, payload["sub"])
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        await _check_session(connection, system_session, user.session_version, payload)
    if user.sandbox_id is not None or payload.get("scope") == PUBLIC_GUEST_SCOPE:
        tenant_id = payload.get("tenant_id")
        if not isinstance(tenant_id, str):
            raise HTTPException(status_code=401, detail="Invalid guest session")
        async with tenant_session(session_factory, tenant_id) as db:
            await _validate_guest_session(connection, db, user, tenant_id, payload)


async def sign_out_session(
    session: AsyncSession, request: Request, config: SwitchConfig
) -> None:
    """Revoke the session the request's cookie belongs to, so that no copy
    of it is accepted again, and every browser session it handed a sign-in
    to (`_sign_out_sessions_opened_by`). Commits.

    A missing, expired or forged cookie is no session to revoke, and a cookie
    minted before sessions had ids cannot be told apart from the person's
    other sessions: both leave nothing to do, and the second says so.
    """
    token = request.cookies.get("switch_auth")
    if token is None:
        return
    try:
        payload = decode_jwt(token, config.keyring)
    except HTTPException:
        return
    session_id = _session_id(payload)
    if session_id is None:
        logger.warning(
            "Signed out of a session minted before sessions had ids: user=%s. "
            "Copies of its cookie stay valid until they expire.",
            payload["sub"],
        )
        return
    now = datetime.datetime.now(datetime.UTC)
    await REVOKED_SESSIONS.prune(session, now)
    # No copy of the session outlives this, however often it was refreshed.
    await REVOKED_SESSIONS.revoke(
        session, session_id, expires_at=_auth_time(payload) + SESSION_MAX_AGE
    )
    await _sign_out_sessions_opened_by(session, session_id)
    await session.commit()


async def _sign_out_sessions_opened_by(session: AsyncSession, session_id: str) -> None:
    """Revoke every browser session `session_id` handed a sign-in to
    (`gateway/browser_handoff.py`), and any those handed one to in turn, so
    signing out of Switch Console signs out the browsers it opened. Each is
    kept revoked as long as a copy of it could be live."""
    seen = {session_id}
    opened_by = [session_id]
    while opened_by:
        opened = [
            each
            for each in await BROWSER_HANDOFFS.lock_sessions_opened_by(
                session, opened_by
            )
            if each.session_id not in seen
        ]
        for each in opened:
            seen.add(each.session_id)
            await REVOKED_SESSIONS.revoke(
                session,
                each.session_id,
                expires_at=each.signed_in_at + SESSION_MAX_AGE,
            )
        opened_by = [each.session_id for each in opened]


async def session_signed_out(session: AsyncSession, session_id: str | None) -> bool:
    """Whether `session_id` was signed out of (`/auth/logout`). False for a
    session from before sessions had ids, which cannot be signed out of on
    its own."""
    return await _signed_out(session, session_id)


async def session_is_current(
    connection: HTTPConnection,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    session_version: int,
    session_id: str | None,
    identity_session: str | None,
) -> bool:
    """Whether a session minted with `session_version` still stands: the
    account exists, its sessions have not been ended since, this one,
    `session_id`, was not signed out of, and the identity-provider session it
    stands on, `identity_session`, has not ended. Asked again by a socket or
    stream that stays open long after it was authenticated."""
    async with session_factory() as system_session:
        current = await user_store.session_version(system_session, user_id)
        signed_out = await _signed_out(system_session, session_id)
        if current != session_version or signed_out:
            return False
        if identity_session is None:
            return True
        return await identity_sessions_of(connection).live_on(
            system_session, user_id, identity_session
        )


async def session_still_enters(
    connection: HTTPConnection,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    session_version: int,
    session_id: str | None,
    identity_session: str | None,
    tenant_id: str,
) -> bool:
    """`session_is_current`, and the session's workspace still one the person
    may enter: not left, removed from or archived since the socket or stream
    asking was opened (`may_bind_tenant`)."""
    return await session_is_current(
        connection,
        session_factory,
        user_store,
        user_id,
        session_version,
        session_id,
        identity_session,
    ) and await may_bind_tenant(session_factory, user_store, user_id, tenant_id)


async def _require_user_exists(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> None:
    async with session_factory() as system_session:
        if not await user_store.exists(system_session, user_id):
            raise HTTPException(status_code=401, detail="User not found")


async def get_authenticated_user_id(
    request: Request,
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> str:
    """The caller's user id, authenticated but with no tenant bound.

    For the one route that must answer before a tenant can be chosen:
    `GET /tenants` and `POST /tenants/{id}/switch` (`gateway/tenants.py`). A
    caller with several memberships and no selection cannot reach
    `get_current_user` at all — that is the whole point of the 409 it raises —
    so listing and switching have to authenticate independently of it.
    """
    payload = await _authenticate(request, session_factory, user_store, config)
    bind_person(payload["sub"])
    return payload["sub"]  # type: ignore[no-any-return]


@dataclass(frozen=True)
class AuthenticatedSession:
    """An authenticated caller's id and the tenant their session selects, if
    any — the claim as minted, not yet checked against a membership."""

    user_id: str
    tenant_claim: str | None


async def get_authenticated_session(
    request: Request,
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AuthenticatedSession:
    """Like `get_authenticated_user_id`, plus the session's tenant claim.

    Backs `GET /auth/session`, which reports what tenant resolution *would*
    do with this session rather than doing it — so it needs the claim that
    `get_current_user` would resolve, without the 403 or 409 that resolving
    it can raise.
    """
    payload = await _authenticate(request, session_factory, user_store, config)
    bind_person(payload["sub"])
    return AuthenticatedSession(
        user_id=payload["sub"], tenant_claim=payload.get("tenant_id")
    )


async def signed_in_user(
    request: Request,
    session: AsyncSession,
    user_store: UserStore,
    config: SwitchConfig,
) -> User | None:
    """The person the request's session cookie signs in, or None for no
    cookie, or one that is invalid, expired, ended or signed out of.

    For a route that answers with or without a session and only says who is
    signed in: the browser sign-in page asking whose browser it is before it
    replaces the session (`gateway/browser_handoff.py`). Binds no tenant, as
    it reads only `users` and `revoked_sessions`.
    """
    try:
        payload = _session_claims(request, config)
    except HTTPException:
        return None
    user = await user_store.get(session, payload["sub"])
    if user is None or user.session_version != _session_version(payload):
        return None
    if await _signed_out(session, _session_id(payload)):
        return None
    identity_session = identity_session_claim(payload)
    if identity_session is not None and not await identity_sessions_of(request).live_on(
        session, user.id, identity_session
    ):
        return None
    return user


async def session_belongs_to(
    request: Request,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
    *,
    user_id: str,
    tenant_id: str,
) -> bool:
    """Whether the request carries `user_id`'s current session, and they may
    still bind `tenant_id`, as `get_current_user` would let them: a member, an
    organization admin over it, or the platform operator.

    For a route a browser reaches with or without a session, which acts for a
    person and workspace it already knows rather than for whoever is signed
    in: a sign-in's return from a vendor (`gateway/service_flows.py`). A
    missing, expired or ended session is False, not an error.
    """
    try:
        caller = await get_authenticated_session(
            request, session_factory, user_store, config
        )
    except HTTPException:
        return False
    if caller.user_id != user_id:
        return False
    if tenant_id in await tenants_bindable_by(session_factory, user_id):
        return True
    return await _operator_may_enter(session_factory, user_store, user_id, tenant_id)


@dataclass(frozen=True)
class AuthenticatedCaller:
    """An authenticated caller with no tenant bound — read from `users`, which
    carries neither a tenant nor a policy.

    `is_operator` is `users.role == "admin"`, the same global bit
    `require_admin` gates on and the same one `authz.administers_tenant` takes
    as its bypass. It is meaningful here, before any tenant is bound, precisely
    because it is not granted per tenant: a route that has no tenant to ask
    about can still ask whether the caller runs the deployment.
    """

    id: str
    email: str
    # `users.email_verified_at`: when the account proved it owns `email`, or
    # None while it has not (`gateway/email_verification.py`).
    email_verified_at: datetime.datetime | None
    is_operator: bool
    # The workspace the session selects, as minted and not checked against a
    # membership, or None (`AuthenticatedSession.tenant_claim`).
    tenant_claim: str | None


async def get_authenticated_caller(
    request: Request,
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AuthenticatedCaller:
    """Like `get_authenticated_user_id`, but with the whole `users` row's worth
    of the caller that routes with no tenant bound actually need.

    Backs `POST /invitations/accept` (`gateway/tenants.py`) and
    `POST /organizations` (`gateway/organizations.py`): the first checks an email-bound invitation against
    the caller's *current* address, the second asks whether the caller runs the
    deployment. Both decide before any tenant is bound — the same "no tenant
    chosen yet" shape as `get_authenticated_user_id` — and both read the same
    global, unscoped `users` row. Read fresh rather than trusting the JWT's own
    claims, which are a snapshot from login: an address can change, and a
    revoked operator bit must not stay valid for the life of a cookie.
    """
    payload = _session_claims(request, config)
    async with session_factory() as system_session:
        user = await user_store.get(system_session, payload["sub"])
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        await _check_session(request, system_session, user.session_version, payload)
        refuse_sign_in(user)
    bind_person(user.id)
    return AuthenticatedCaller(
        id=user.id,
        email=user.email,
        email_verified_at=user.email_verified_at,
        is_operator=user.role == "admin",
        tenant_claim=payload.get("tenant_id"),
    )


async def tenant_of_invitation_token(
    session_factory: async_sessionmaker[AsyncSession], token_hash: str
) -> str | None:
    """Which tenant an invitation token belongs to, or `None` if it names none.

    A thin wrapper around `db.tenant_lookup.tenant_of_invitation`, kept here
    rather than called directly from `gateway/tenants.py`: the exemption from
    row-level security is meant to be reachable through this one module,
    never through a store or lookup any endpoint could reach for itself (see
    `db/tenant_lookup.py` and `test_tenant_exemption_allowlist.py`) — the same
    reason `_resolve_tenant_id` and `list_tenant_memberships` live here rather
    than being called from the gateway directly.
    """
    return await tenant_of_invitation(session_factory, token_hash)


async def tenants_with_invitations_for(
    session_factory: async_sessionmaker[AsyncSession], email: str
) -> list[str]:
    """Which tenants hold a live invitation addressed to `email`.

    A thin wrapper around `db.tenant_lookup.tenants_inviting_email`, here for
    the same reason as `tenant_of_invitation_token` above: the exemption is
    reached through this one module. The only caller passes the signed-in
    caller's own address, never one taken from a request.
    """
    return await tenants_inviting_email(session_factory, email)


async def tenants_open_to(
    session_factory: async_sessionmaker[AsyncSession], domain: str
) -> list[str]:
    """Which tenants let anyone at `domain` join them without an invitation.

    A thin wrapper around `db.tenant_lookup.tenants_open_to_domain`, for the
    same reason as the wrappers above. The only caller passes the domain of
    the signed-in caller's own address.
    """
    return await tenants_open_to_domain(session_factory, domain)


async def tenants_bindable_by(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> list[str]:
    """Every tenant `user_id` may bind: those they are a member of, unless
    archived, and those they administer as their organization's `org_admin`,
    archived or not. Sorted, each once. One lookup, read on every
    authenticated request."""
    return await tenants_bindable_by_user(session_factory, user_id)


async def tenants_held_by(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> list[str]:
    """`tenants_bindable_by`, and the archived workspaces `user_id` holds a
    membership in, which they may not enter: for what acts on everything a
    person holds rather than where they may go, such as deleting their
    account."""
    return sorted(
        set(await tenants_bindable_by(session_factory, user_id))
        | set(await tenants_of_user(session_factory, user_id))
    )


async def _archived_memberships(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    bindable: list[str],
) -> list[str]:
    """The workspaces `user_id` holds a membership in and may not enter
    because they are archived."""
    return [
        tenant_id
        for tenant_id in await tenants_of_user(session_factory, user_id)
        if tenant_id not in bindable
    ]


async def holds_membership_in(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, tenant_id: str
) -> bool:
    """Whether `user_id` holds a membership row in `tenant_id`, whether or not
    they may enter it: asked once `may_bind_tenant` has said they may not, to
    tell a workspace archived under them from one they never belonged to."""
    return tenant_id in await tenants_of_user(session_factory, user_id)


def _archived_refusal() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"error": TENANT_ARCHIVED, "message": WORKSPACE_ARCHIVED},
    )


async def _in_organization(
    session_factory: async_sessionmaker[AsyncSession],
    candidates: list[str],
    organization_id: str,
) -> list[Tenant]:
    """Those of `candidates` in `organization_id`, in their order. A
    workspace's organization is readable only bound to it, so each is read
    on its own short session, one after another: the caller holds no other
    connection while this runs."""
    found: list[Tenant] = []
    for tenant_id in candidates:
        async with tenant_session(session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
        if tenant is not None and tenant.organization_id == organization_id:
            found.append(tenant)
    return found


async def organization_candidates(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    organization_id: str,
    *,
    is_operator: bool,
) -> list[str]:
    """Where to look for `organization_id`'s workspaces: its own, for the
    platform operator, who may bind any workspace and holds no membership to
    narrow by (`tenants_of_organization`); those `user_id` may bind,
    otherwise. Either way a caller keeps only those still in the
    organization when it reads them."""
    if is_operator:
        return await tenants_of_organization(session_factory, organization_id)
    return await tenants_bindable_by(session_factory, user_id)


async def every_workspace_of(
    session_factory: async_sessionmaker[AsyncSession], organization_id: str
) -> list[Tenant]:
    """Every workspace of `organization_id`, whoever asks, each read on its
    own short session: for a check across all of them, such as whether a
    name is taken (`workspace_creation.refuse_a_workspace_name_taken`)."""
    return await _in_organization(
        session_factory,
        await tenants_of_organization(session_factory, organization_id),
        organization_id,
    )


async def open_workspaces_of(
    session_factory: async_sessionmaker[AsyncSession], organization_id: str
) -> list[str]:
    """The ids of the open (not archived) workspaces of `organization_id`."""
    return [
        tenant.id
        for tenant in await every_workspace_of(session_factory, organization_id)
        if tenant.archived_at is None
    ]


async def workspaces_in_organization(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    organization_id: str,
) -> list[Tenant]:
    """The workspaces of `organization_id` that `user_id` holds a membership
    row in. Each workspace is read on its own short session, one after
    another, so the caller holds no other connection while this runs."""
    return await _in_organization(
        session_factory,
        await tenants_of_user(session_factory, user_id),
        organization_id,
    )


async def organization_workspaces(
    session_factory: async_sessionmaker[AsyncSession],
    admin_id: str,
    organization_id: str,
) -> list[Tenant]:
    """Every workspace of `organization_id`, as its `org_admin` `admin_id`
    reaches them, each read on its own short session."""
    return await _in_organization(
        session_factory,
        await tenants_bindable_by_user(session_factory, admin_id),
        organization_id,
    )


async def organization_workspace_ids(
    session_factory: async_sessionmaker[AsyncSession],
    admin_id: str,
    organization_id: str,
) -> list[str]:
    """The ids of `organization_workspaces`."""
    return [
        tenant.id
        for tenant in await organization_workspaces(
            session_factory, admin_id, organization_id
        )
    ]


async def workspaces_reached_through_organization(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    organization_id: str,
) -> list[Tenant]:
    """The workspaces of `organization_id` that `user_id` stands in only as
    its `org_admin`, holding no membership row there: what they lose on being
    demoted or removed. Each read on its own short session, as
    `workspaces_in_organization` does."""
    members_of = set(await tenants_of_user(session_factory, user_id))
    return await _in_organization(
        session_factory,
        [
            tenant_id
            for tenant_id in await tenants_bindable_by_user(session_factory, user_id)
            if tenant_id not in members_of
        ],
        organization_id,
    )


async def organizations_bindable_by(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> list[OrganizationSummary]:
    """The organizations of the workspaces `user_id` may bind, and their role
    in each, sorted by name.

    One short session per workspace, one after another; the organization's
    row is read on the first session bound to one of its workspaces, where
    its policy lets it be read, and skipped on the rest. An organization
    `user_id` belongs to without being able to bind any of its workspaces is
    left out: there is nothing in it they could open.
    """
    found: dict[str, OrganizationSummary] = {}
    for tenant_id in await tenants_bindable_by(session_factory, user_id):
        async with tenant_session(session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            if tenant is None or tenant.organization_id is None:
                continue
            if tenant.organization_id in found:
                continue
            organization = await session.get(Organization, tenant.organization_id)
            role = await user_store.organization_role(session, tenant_id, user_id)
        if organization is None or role is None:
            logger.warning(
                "User %s may bind workspace %s, but its organization %s or "
                "their role there was gone by the time it was read",
                user_id,
                tenant_id,
                tenant.organization_id,
            )
            continue
        found[organization.id] = OrganizationSummary(
            id=organization.id,
            slug=organization.slug,
            name=organization.name,
            role=role,
        )
    return sorted(found.values(), key=lambda row: (row.name, row.id))


async def organization_workspaces_bindable_by(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    organization_id: str,
    *,
    is_operator: bool,
) -> list[TenantMembershipResponse]:
    """The workspaces of `organization_id` that `user_id` may bind, and their
    role in each: every one for its `org_admin`, their own for a member.

    The platform operator may bind any workspace, and is shown every one of
    the organization's, as `admin` where they hold no role, the standing
    `platform_access` gives them. Each candidate is read on its own short
    session, one after another.
    """
    found: list[TenantMembershipResponse] = []
    for tenant_id in await organization_candidates(
        session_factory, user_id, organization_id, is_operator=is_operator
    ):
        async with tenant_session(session_factory, tenant_id) as session:
            membership = await membership_in_organization(
                session,
                user_store,
                tenant_id,
                user_id,
                organization_id,
                is_operator=is_operator,
            )
        if membership is not None:
            found.append(membership)
    return found


async def membership_in_organization(
    session: AsyncSession,
    user_store: UserStore,
    tenant_id: str,
    user_id: str,
    organization_id: str,
    *,
    is_operator: bool,
) -> TenantMembershipResponse | None:
    """`user_id`'s standing in `tenant_id`, on a session bound to it, as
    `organization_workspaces_bindable_by` lists it; None when the workspace
    is not in `organization_id` or they hold no role there any more."""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.organization_id != organization_id:
        return None
    role = await user_store.effective_tenant_role(session, tenant_id, user_id)
    organization_role = await user_store.organization_role(session, tenant_id, user_id)
    if role is None and is_operator:
        role = ORGANIZATION_ADMIN_TENANT_ROLE
    if role is None:
        logger.warning(
            "tenants_bindable_by named tenant %s for user %s, but their "
            "role there was gone by the time it was read",
            tenant_id,
            user_id,
        )
        return None
    return TenantMembershipResponse(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        role=role,
        organization_role=organization_role,
        organization_id=tenant.organization_id,
        archived_at=archived_since(tenant),
    )


async def _operator_may_enter(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    tenant_id: str,
) -> bool:
    """Whether `user_id` is the platform operator and `tenant_id` exists: the
    operator may bind any workspace, on `platform_access`."""
    async with session_factory() as system_session:
        user = await user_store.get(system_session, user_id)
    if user is None or user.role != "admin":
        return False
    async with tenant_session(session_factory, tenant_id) as session:
        return await session.get(Tenant, tenant_id) is not None


async def operator_entered_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
    tenant_claim: str | None,
    tenants: list[TenantMembershipResponse],
) -> TenantMembershipResponse | None:
    """The workspace the platform operator's claim names, when it is none of
    their own and exists: one they entered on the operator flag alone, which
    `_resolve_tenant_id` binds. None for anyone else."""
    if (
        user.role != "admin"
        or tenant_claim is None
        or any(t.id == tenant_claim for t in tenants)
    ):
        return None
    async with tenant_session(session_factory, tenant_claim) as session:
        tenant = await session.get(Tenant, tenant_claim)
    if tenant is None:
        return None
    return TenantMembershipResponse(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        role="admin",
        organization_role=None,
        organization_id=tenant.organization_id,
        archived_at=archived_since(tenant),
    )


async def record_operator_entry(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    tenant_id: str,
) -> None:
    """Record the operator entering `tenant_id`, when they hold no role that
    administers it: `platform_access` in the workspace's own audit log, where
    its admins read it."""
    async with tenant_session(session_factory, tenant_id) as session:
        if await user_store.administers_by_role(session, tenant_id, user_id):
            return
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=user_id,
            action=AuditAction.PLATFORM_ACCESS,
            target_type="tenant",
            target_id=tenant_id,
            details={"event": "entered"},
        )
        await session.commit()


async def may_bind_tenant(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    tenant_id: str,
) -> bool:
    """Whether `user_id` may bind `tenant_id`: one of `tenants_bindable_by`,
    or any workspace for the platform operator.

    Backs `POST /tenants/{id}/switch`: the claim it goes on to mint never
    authorises by itself (`_resolve_tenant_id` re-checks it on every request
    regardless), but switching still must not let someone select a tenant
    they may not bind.
    """
    if tenant_id in await tenants_bindable_by(session_factory, user_id):
        return True
    return await _operator_may_enter(session_factory, user_store, user_id, tenant_id)


async def _describe_memberships(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    tenant_ids: list[str],
) -> list[TenantMembershipResponse]:
    """Name and role for each of `tenant_ids`, as the caller holds them.

    Takes the ids rather than looking them up so the one caller that already
    has them — `_resolve_tenant_id`, which reads them to decide the case it is
    in — does not ask the exemption a second question it already knows the
    answer to.

    Never holds two connections at once: each tenant is read on its own short
    `tenant_session`, opened and closed before the next one starts. A request
    reaching this has no other session open — `get_current_user` is exactly
    what this exists to run *before* — so nothing here needs the guarantee,
    but the shape is worth keeping anyway: looping bound sessions from inside
    a request that already holds one is the mistake this design explicitly
    rejects.
    """
    memberships: list[TenantMembershipResponse] = []
    for tenant_id in tenant_ids:
        async with tenant_session(session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            role = await user_store.effective_tenant_role(session, tenant_id, user_id)
            organization_role = await user_store.organization_role(
                session, tenant_id, user_id
            )
        if tenant is None or role is None:
            # tenants_bindable_by just said this user may bind this tenant;
            # either read failing to confirm it a moment later is a genuine
            # race (removed between the two calls), not a bug to paper over by
            # including a tenant we can no longer describe.
            logger.warning(
                "tenants_bindable_by named tenant %s for user %s, but it or the "
                "role there was gone by the time it was read",
                tenant_id,
                user_id,
            )
            continue
        memberships.append(
            TenantMembershipResponse(
                id=tenant.id,
                slug=tenant.slug,
                name=tenant.name,
                role=role,
                organization_role=organization_role,
                organization_id=tenant.organization_id,
                archived_at=archived_since(tenant),
            )
        )
    return memberships


async def list_held_memberships(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> list[TenantMembershipResponse]:
    """`list_tenant_memberships`, with the archived workspaces `user_id` holds
    a membership in (`tenants_held_by`)."""
    return await _describe_memberships(
        session_factory,
        user_store,
        user_id,
        await tenants_held_by(session_factory, user_id),
    )


async def list_tenant_memberships(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
) -> list[TenantMembershipResponse]:
    """Every tenant `user_id` belongs to: id, slug, name, and their role in it.

    Backs `GET /tenants`. `_resolve_tenant_id` builds the same list for the
    409 it raises — the same question asked at a different moment
    (`docs/old/multi-tenancy-phase2-tenants.md`, §7) — but goes straight to
    `_describe_memberships` with ids it has already read.
    """
    return await _describe_memberships(
        session_factory,
        user_store,
        user_id,
        await tenants_bindable_by(session_factory, user_id),
    )


async def initial_tenant_claim(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user: User,
) -> str | None:
    """The tenant a freshly signed-in session should select, if one is
    unambiguous: the workspace the user last selected, while they still
    belong to it; otherwise their only workspace; otherwise none.

    A null claim would ask a person with two workspaces to choose again on
    every visit. This stays a selection, not a
    grant — `_resolve_tenant_id` re-checks the claim on every request — and it
    is checked against current memberships here too, so signing in again is
    still how a session whose workspace was taken away recovers.
    """
    memberships = await tenants_bindable_by(session_factory, user.id)
    last = user_store.last_tenant_id(user)
    if last is not None and last in memberships:
        return last
    if len(memberships) == 1:
        return memberships[0]
    return None


async def signed_in_tenant_claim(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user: User,
    workos_organization_id: str | None,
) -> str | None:
    """`initial_tenant_claim`, except that a sign-in for one WorkOS
    organization (an invitation to it, or the one picked on AuthKit's page)
    lands in that organization's workspace, where the person may enter it,
    rather than where they were last or on the workspace picker, which would
    ask them to choose again."""
    if workos_organization_id is not None:
        bindable = set(await tenants_bindable_by(session_factory, user.id))
        # The lookup also returns the organizations following WorkOS that the
        # person is already in, so keep only the one this sign-in was for.
        for organization_id in await directory_organizations_of_user(
            session_factory, user.id, [workos_organization_id]
        ):
            async with organization_session(
                session_factory, organization_id
            ) as session:
                organization = await session.get(Organization, organization_id)
            if (
                organization is None
                or organization.workos_organization_id != workos_organization_id
            ):
                continue
            for tenant_id in sorted(
                await tenants_of_organization(session_factory, organization_id)
            ):
                if tenant_id in bindable:
                    return tenant_id
    return await initial_tenant_claim(session_factory, user_store, user)


async def rebind_if_left(
    request: Request,
    response: Response,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user: User,
    config: SwitchConfig,
) -> None:
    """After the caller changed their own membership: when the workspace the
    session is bound to is no longer one they may enter, re-mint the session
    onto the one `initial_tenant_claim` picks, or none, as deleting a
    workspace does, rather than leave it naming one they left. A re-mint, so
    it keeps the session's sign-in time (`session_auth_time`)."""
    await rebind_unless_enters(
        request,
        response,
        session_factory,
        user_store,
        user,
        config,
        require_tenant_id(),
    )


async def rebind_unless_enters(
    request: Request,
    response: Response,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user: User,
    config: SwitchConfig,
    tenant_claim: str | None,
) -> None:
    """`rebind_if_left` for the workspace the session selects,
    `tenant_claim`, on a route that binds none: nothing when it selects
    none, or one they may still enter."""
    if tenant_claim is None or tenant_claim in await tenants_bindable_by(
        session_factory, user.id
    ):
        return
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        await initial_tenant_claim(session_factory, user_store, user),
        session_signed_in(request),
    )


def workspace_creation_refusal(
    config: SwitchConfig,
    *,
    is_operator: bool,
    workspaces_created: int,
    new_organization: bool,
) -> str | None:
    """Why this caller may not create a workspace, or None if they may.

    Operators always may. Otherwise every mode allows
    `gateway_max_workspaces_per_user` creations over a person's lifetime —
    each workspace is work for every per-tenant sweep
    (`docs/old/multi-tenancy-phase2-tenants.md`, §5) — and `invite_only`
    sign-up refuses a `new_organization` outright. It decides who comes onto
    the server, not what an organization's `org_admin` adds to theirs.
    Returned as a message rather than raised so `GET /auth/session` can report
    the same answer `POST /organizations` enforces.
    """
    if is_operator:
        return None
    if new_organization and config.gateway_signup_mode == "invite_only":
        return (
            "Creating organizations is turned off here. Ask a "
            "workspace admin for an invitation."
        )
    limit = config.gateway_max_workspaces_per_user
    if limit == 0:
        return "Workspace creation is disabled on this deployment"
    if workspaces_created >= limit:
        return (
            f"You have created {workspaces_created} workspaces, and "
            f"this deployment allows {limit}"
        )
    return None


SECOND_ORGANIZATION_REFUSAL = (
    "You already have an organization, and each person can create one. "
    "Invite people to yours, or ask another organization's admin to invite you."
)
SECOND_WORKSPACE_REFUSAL = (
    "This organization already has its workspace, and each organization has "
    "one. Invite people to it instead."
)


def second_organization_refusal(
    config: SwitchConfig, *, is_operator: bool, organizations_created: int
) -> str | None:
    """Why this caller may not create an organization under
    `one_organization_one_workspace`, or None if they may: they have
    created one already. The operator is exempt, as from every self-service
    bound."""
    if is_operator or not config.one_organization_one_workspace:
        return None
    return SECOND_ORGANIZATION_REFUSAL if organizations_created > 0 else None


def creation_refusal(
    config: SwitchConfig, user: User, *, is_operator: bool, new_organization: bool
) -> HTTPException | None:
    """Why `user` may not create a workspace, or with `new_organization` an
    organization and its first workspace, as the answer to raise, or None if
    they may: 403 for `workspace_creation_refusal`, then 409 for
    `second_organization_refusal`. One answer for `POST /organizations`, the
    allowance it locks (`lock_workspace_allowance`) and `GET /auth/session`."""
    refusal = workspace_creation_refusal(
        config,
        is_operator=is_operator,
        workspaces_created=user.workspaces_created,
        new_organization=new_organization,
    )
    if refusal is not None:
        return HTTPException(status_code=403, detail=refusal)
    if new_organization:
        second = second_organization_refusal(
            config,
            is_operator=is_operator,
            organizations_created=user.organizations_created,
        )
        if second is not None:
            return HTTPException(status_code=409, detail=second)
    return None


def second_workspace_refusal(config: SwitchConfig, *, is_operator: bool) -> str | None:
    """Why this caller may not add a workspace to the organization their
    session is in, or None if they may. Their session is bound to one of its
    workspaces, so it always has its one."""
    if is_operator or not config.one_organization_one_workspace:
        return None
    return SECOND_WORKSPACE_REFUSAL


LINKED_ORGANIZATION_REFUSAL = (
    "This organization's workspace and members follow its directory, so this "
    "can't be changed in Switch."
)


async def _organization(session: AsyncSession, organization_id: str) -> Organization:
    organization = await session.get(Organization, organization_id)
    if organization is None:
        raise RuntimeError(
            f"Organization {organization_id} is not visible to this session"
        )
    return organization


async def in_linked_organization(
    session: AsyncSession,
    organization_directory: OrganizationDirectory,
    organization_id: str | None,
) -> bool:
    """Whether the organization's members come from a directory
    (`OrganizationDirectory.keeps_members_of`). Switch does not change the
    workspaces or members of such an organization."""
    if organization_id is None:
        return False
    return organization_directory.keeps_members_of(
        await _organization(session, organization_id)
    )


def refuse_if_linked(
    organization_directory: OrganizationDirectory, organization: Organization
) -> None:
    """Raise 409 for a change to a linked organization's workspaces or their
    members. The operator is refused too."""
    if organization_directory.keeps_members_of(organization):
        raise HTTPException(status_code=409, detail=LINKED_ORGANIZATION_REFUSAL)


async def refuse_in_linked_organization(
    session: AsyncSession,
    organization_directory: OrganizationDirectory,
    organization_id: str | None,
) -> None:
    """`refuse_if_linked` for the organization with this id, which may be
    None."""
    if organization_id is not None:
        refuse_if_linked(
            organization_directory, await _organization(session, organization_id)
        )


def session_tenant(
    tenant_claim: str | None,
    tenants: list[TenantMembershipResponse],
    operator_entered: TenantMembershipResponse | None,
) -> TenantMembershipResponse | None:
    """The workspace `_resolve_tenant_id` would bind, in its order. A claim
    counts only if it names one of `tenants` or the workspace the platform
    operator entered (`operator_entered`). A bad claim is not rescued by a
    sole membership."""
    if tenant_claim is not None:
        tenant = next((t for t in tenants if t.id == tenant_claim), None)
        if tenant is None and operator_entered is not None:
            tenant = operator_entered if operator_entered.id == tenant_claim else None
        return tenant
    if len(tenants) == 1:
        return tenants[0]
    return None


#: What the session found of the caller in the shared account's
#: organizations. It asks only where organizations are created there, and
#: only for someone in no workspace who is not the operator. `member` means
#: they are in one they didn't create. `none` means they are in none.
#: `unreadable` means the read failed. `not_asked` means it did not ask.
DirectoryOrganizations = Literal["member", "none", "unreadable", "not_asked"]


def describe_session_state(
    config: SwitchConfig,
    user: User,
    tenant: TenantMembershipResponse | None,
    tenants: list[TenantMembershipResponse],
    tenants_isolated: bool,
    can_manage_connector_apps: bool,
    connector_apps_in_dashboard: bool,
    *,
    linked_organization: bool,
    directory_organizations: DirectoryOrganizations,
    hosted_operator: bool | None = None,
) -> SessionStateResponse:
    """What `_resolve_tenant_id` would make of this session, as data, given
    the workspace it binds (`tenant`, from `session_tenant`). A client told
    "ready" is never refused by the next request. One told otherwise knows
    which of `/tenants/{id}/switch`, `POST /organizations` or
    `/invitations/accept` gets it unstuck. `linked_organization` says whether
    `tenant`'s organization takes its members from a directory. If so,
    `can_add_workspace` is false. Where organizations are created in the
    shared account, creating one is not offered to the platform operator
    (`OPERATOR_CANNOT_CREATE`) or to someone in a workspace who created one
    there. A creator in no workspace is offered it, because creating connects
    their organization. It is not offered to someone in no workspace who is in
    one of its organizations that they didn't create. It is also not offered
    when their organizations can't be read (`DirectoryOrganizations`)."""
    if tenant is not None:
        state: Literal["ready", "needs_selection", "needs_workspace"] = "ready"
    elif tenants:
        state = "needs_selection"
    else:
        state = "needs_workspace"

    is_operator = user.role == "admin"

    return SessionStateResponse(
        user=SessionStateUser(
            id=user.id,
            name=user.name,
            email=user.email,
            is_operator=is_operator,
            hosted_operator=hosted_operator,
        ),
        tenant=tenant,
        tenants=tenants,
        state=state,
        # A deployment that is not isolating tenants keeps to the one it has,
        # for operators too: creating would refuse any name.
        can_create_workspace=tenants_isolated
        and creation_refusal(
            config, user, is_operator=is_operator, new_organization=True
        )
        is None
        and not (
            config.organizations_created_in_directory
            and (
                is_operator
                or directory_organizations in ("member", "unreadable")
                or (user.created_directory_organization_id is not None and tenants)
            )
        ),
        organizations_unreadable=directory_organizations == "unreadable",
        in_unfollowed_organization=directory_organizations == "member",
        free_beta_seen=user.free_beta_seen_at is not None,
        can_add_workspace=tenants_isolated
        and tenant is not None
        and not linked_organization
        and tenant.organization_role == ORGANIZATION_ADMIN_ROLE
        and creation_refusal(
            config, user, is_operator=is_operator, new_organization=False
        )
        is None
        and second_workspace_refusal(config, is_operator=is_operator) is None,
        one_workspace_per_organization=linked_organization
        or second_workspace_refusal(config, is_operator=is_operator) is not None,
        invite_email_enabled=config.invite_email_enabled,
        can_manage_connector_apps=can_manage_connector_apps,
        connector_apps_in_dashboard=connector_apps_in_dashboard,
        organizations_in_directory=config.organizations_created_in_directory,
        trust_url=config.trust_app_url,
        support_email=config.gateway_support_email
        if config.deployment_kind == "switch_cloud"
        else None,
    )


async def _resolve_tenant_id(
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    user_id: str,
    tenant_claim: str | None,
    choice_enabled: bool,
) -> str:
    """Which tenant a request binds, in the order set out in
    `docs/old/multi-tenancy-phase2-tenants.md`, §4:

    "Membership" below is any tenant the caller may bind
    (`tenants_bindable_by`): one they hold a membership row in, or one their
    organization's `org_admin` role covers.

    1. A claim naming a tenant the caller belongs to → bind it.
    2. A claim naming a tenant the caller does not belong to → 403
       `tenant_selection_invalid`. The caller can fix this unaided — `GET
       /tenants` and `POST /tenants/{id}/switch` both authenticate without
       binding a tenant, and signing in again selects only from current
       memberships — so the message says so rather than sending them to an
       administrator. It is not a rare state either: removing a member puts
       everyone it touches here on their next request.

       The cookie is not cleared here: it is `lax`, so a cross-site
       navigation can reach this path, and any page resetting someone's
       selection on a stale or forged claim would be a worse failure than
       answering 403 and leaving the session alone. Clearing belongs on a
       dedicated endpoint.
    3. No claim, exactly one membership → bind it. Every session issued before
       this change, and every single-workspace account forever, lands here.
    4. No claim, several memberships → 409 `tenant_selection_required`
       carrying the choices, gated on `choice_enabled` because it is a
       breaking change for a client that has never had to handle it. Off,
       this falls through to the same 403 as case 5 — the exact behaviour
       every account had before this change, since two memberships did not
       exist for anyone to reach it.
    5. No memberships → 403 `tenant_membership_unresolved`, the one of the
       three the caller genuinely cannot resolve alone.

    `tenants_bindable_by` is read once and used for every case below it,
    including the 409's body, so this is the same two lookups regardless of
    which case answers.

    It also stands in for the account check: a `tenant_members` or
    `organization_members` row references its `users` row, so a caller with a
    membership exists. Only with none is
    `users` asked, so a deleted account still gets 401 rather than a 403.
    """
    memberships = await tenants_bindable_by(session_factory, user_id)
    if not memberships:
        await _require_user_exists(session_factory, user_store, user_id)

    if tenant_claim is not None:
        if tenant_claim in memberships:
            return tenant_claim
        if await _operator_may_enter(
            session_factory, user_store, user_id, tenant_claim
        ):
            return tenant_claim
        # Said apart from a claim to nothing, so the member of a workspace
        # archived under them is told why it is gone.
        if tenant_claim in await _archived_memberships(
            session_factory, user_id, memberships
        ):
            raise _archived_refusal()
        logger.warning(
            "Tenant claim %s for user %s names no membership", tenant_claim, user_id
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": TENANT_SELECTION_INVALID,
                "message": (
                    "The workspace selected on this session is not one you "
                    "belong to. Choose another, or sign in again."
                ),
            },
        )

    if len(memberships) == 1:
        return memberships[0]

    if len(memberships) > 1 and choice_enabled:
        choices = await _describe_memberships(
            session_factory, user_store, user_id, memberships
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": TENANT_SELECTION_REQUIRED,
                "tenants": [choice.model_dump() for choice in choices],
            },
        )

    if not memberships and await _archived_memberships(
        session_factory, user_id, memberships
    ):
        raise _archived_refusal()
    _log_unresolved_tenant(user_id, len(memberships))
    raise HTTPException(
        status_code=403,
        detail={
            "error": TENANT_MEMBERSHIP_UNRESOLVED,
            "message": (
                "This account is not a member of exactly one workspace; "
                "ask an administrator to check its membership."
            ),
        },
    )


# Each request repeats it, so a user's unresolved-tenant line is logged once an hour.
_UNRESOLVED_LOG_QUIET_SECONDS = 3600.0
_UNRESOLVED_LOG_MAX_USERS = 4096
_unresolved_logged_at: OrderedDict[str, float] = OrderedDict()


def _log_unresolved_tenant(user_id: str, memberships: int) -> None:
    """No membership: yet to join a workspace. Several: the client chose none."""
    now = time.monotonic()
    logged_at = _unresolved_logged_at.get(user_id)
    if logged_at is not None and now - logged_at < _UNRESOLVED_LOG_QUIET_SECONDS:
        return
    _unresolved_logged_at[user_id] = now
    _unresolved_logged_at.move_to_end(user_id)
    while len(_unresolved_logged_at) > _UNRESOLVED_LOG_MAX_USERS:
        _unresolved_logged_at.popitem(last=False)
    logger.log(
        logging.INFO if memberships == 0 else logging.WARNING,
        "Cannot resolve a tenant for user %s: %d memberships and no selection",
        user_id,
        memberships,
    )


def _refuse_a_write_from_another_workspace(
    request: Request, user_id: str, tenant_id: str
) -> None:
    """409 for a write whose `WORKSPACE_HEADER` names another workspace than
    the one this request binds. Reads go ahead: they change nothing, and the
    tab showing them is told when it next writes."""
    if request.method in _SAFE_METHODS:
        return
    shown = request.headers.get(WORKSPACE_HEADER)
    if shown is None or shown == tenant_id:
        return
    logger.info(
        "Refused a write from a tab showing workspace %s; user %s's session is in %s",
        shown,
        user_id,
        tenant_id,
    )
    raise HTTPException(
        status_code=409,
        detail={
            "error": WORKSPACE_MISMATCH,
            "message": "This tab is showing another workspace. Reload to continue.",
        },
    )


@asynccontextmanager
async def _bound_user(
    request: Request,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> AsyncIterator[User]:
    payload = _session_claims(request, config)
    user_id = payload["sub"]
    tenant_claim = payload.get("tenant_id")

    tenant_id = await _resolve_tenant_id(
        session_factory,
        user_store,
        user_id,
        tenant_claim,
        config.gateway_tenant_choice_enabled,
    )
    _refuse_a_write_from_another_workspace(request, user_id, tenant_id)
    request.state.tenant_id = tenant_id

    with (
        tenant_scope(tenant_id),
        log_context(user_id=user_id, tenant_id=tenant_id),
        attributed_to_person(user_id),
    ):
        user = await user_store.get(session, user_id)
        if user is None:
            # Deleted between the two reads; rare, and still not a 500.
            raise HTTPException(status_code=401, detail="User not found")
        await _check_session(request, session, user.session_version, payload)
        refuse_sign_in(user)
        await _validate_guest_session(request, session, user, tenant_id, payload)
        request.state.platform_access = (
            user.role == "admin"
            and not await user_store.administers_by_role(session, tenant_id, user_id)
        )
        if request.state.platform_access and request.method not in _SAFE_METHODS:
            route = request.scope.get("route")
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=user_id,
                action=AuditAction.PLATFORM_ACCESS,
                target_type="tenant",
                target_id=tenant_id,
                details={
                    "event": "write",
                    "method": request.method,
                    "route": getattr(route, "path", request.url.path),
                },
            )
            # Committed before the route runs, so the attempt is recorded
            # whether or not the write succeeds.
            await session.commit()
        yield user


@dataclass(frozen=True)
class SocketCaller:
    """Who opened a gateway WebSocket, and the tenant their session binds."""

    user_id: str
    tenant_id: str
    # When the session cookie the socket was opened with expires, as a UNIX
    # time: the socket is closed then, and the client opens it again with the
    # cookie it has renewed meanwhile.
    expires_at: float
    # The `users.session_version` the cookie was minted with, and its session
    # id, checked again while the socket is open (`session_is_current`).
    session_version: int
    session_id: str | None
    # The identity-provider session the cookie stands on, if any, checked
    # again with it.
    identity_session: str | None


async def authenticate_socket(
    connection: HTTPConnection,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> SocketCaller:
    """`get_current_user`'s checks for a WebSocket, which has no request
    session to load the user on and must not keep one for its lifetime.

    The cookie, the account and the tenant resolution are exactly
    `get_current_user`'s, each on a short session of its own that is closed
    before this returns. Raises the same `HTTPException`s.
    """
    payload = _session_claims(connection, config)
    user_id: str = payload["sub"]
    await _require_current_session(connection, session_factory, user_store, payload)
    tenant_id = await _resolve_tenant_id(
        session_factory,
        user_store,
        user_id,
        payload.get("tenant_id"),
        config.gateway_tenant_choice_enabled,
    )
    bind_person(user_id)
    return SocketCaller(
        user_id=user_id,
        tenant_id=tenant_id,
        expires_at=float(payload["exp"]),
        session_version=_session_version(payload),
        session_id=_session_id(payload),
        identity_session=identity_session_claim(payload),
    )


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AsyncIterator[User]:
    """Authenticate the caller, bind their tenant, and load them on the
    request's own session.

    The order is the whole design. Resolving the tenant needs only the user id
    the JWT already carries, so it happens first, on a separate short-lived
    session (`_resolve_tenant_id`) that is closed before this one is touched.
    Only then is the tenant bound and the `User` read — from `get_session`,
    the same session FastAPI hands the endpoint, so an endpoint that mutates
    this object and commits that session persists the change. Loading it from
    anywhere else silently discards writes.

    The resolved tenant is stamped on `request.state` so `/auth/refresh` can
    re-mint the cookie carrying it forward — the one mint that has no other
    way to learn which tenant this session had selected.
    """
    async with _bound_user(
        request, session, session_factory, user_store, config
    ) as user:
        # Return the auth read's connection before an endpoint borrows another
        # session or waits on external I/O. expire_on_commit=False keeps this
        # User attached and readable; endpoint mutations still commit normally.
        await session.commit()
        yield user


async def get_current_user_in_transaction(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AsyncIterator[User]:
    """`get_current_user`, with the user read's transaction left open.

    For a hot endpoint whose next step is one more read on the same session,
    and which ends the transaction itself before it waits on anything: the
    read then shares the transaction and connection checkout instead of
    opening its own. Every check is `get_current_user`'s.
    """
    async with _bound_user(
        request, session, session_factory, user_store, config
    ) as user:
        yield user


async def require_admin(
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Raise 403 unless `user` is a deployment operator.

    ``User.role == "admin"`` is deliberately global and deliberately not
    self-service: it names the person who runs the server, not a role any
    tenant can grant. Gate deployment-wide actions on this — creating or
    listing every user in the deployment — never a single tenant's resources.
    Those use ``require_tenant_admin``.
    """
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


@dataclass(frozen=True)
class DeploymentManager:
    """Someone who may manage what the deployment sets up for every
    workspace, its connector apps (`gateway/connector_apps.py`): the
    platform operator, or, while the deployment has exactly one
    organization, an `org_admin` of it, whose `organization_id` is set."""

    user: User
    organization_id: str | None

    def audit_details(self) -> dict[str, str]:
        """What the server audit log records of how they may: nothing for the
        operator, the organization for its admin."""
        if self.organization_id is None:
            return {}
        return {"as_admin_of_only_organization": self.organization_id}


async def deployment_manager(
    session_factory: async_sessionmaker[AsyncSession], user: User
) -> DeploymentManager | None:
    """How `user` may manage the deployment, or None when they may not. Read
    afresh on every call, so the `org_admin`s of the only organization lose
    it as soon as a second organization exists, and a demoted one at once."""
    if user.role == "admin":
        return DeploymentManager(user, None)
    organization_id = await only_organization_id(session_factory)
    if organization_id is None:
        return None
    async with organization_session(session_factory, organization_id) as session:
        member = await session.get(OrganizationMember, (organization_id, user.id))
    if member is None or member.role != ORGANIZATION_ADMIN_ROLE:
        return None
    return DeploymentManager(user, organization_id)


async def connector_apps_in_dashboard(
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    """Whether the deployment's connector apps are set up in the dashboard,
    by the `org_admin`s of its organization: while it has exactly one, as
    `deployment_manager` allows. With several, the platform operator sets
    them up with `switch-connector-apps`."""
    return await only_organization_id(session_factory) is not None


async def require_deployment_manager(
    user: Annotated[User, Depends(get_current_user)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
) -> DeploymentManager:
    """Raise 403 unless `user` may manage the deployment
    (`deployment_manager`). For the routes that set up what serves every
    workspace and that a one-organization deployment's own admins run, the
    connector apps, and nowhere else: everything else deployment-wide stays
    `require_admin`."""
    manager = await deployment_manager(session_factory, user)
    if manager is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "Only the platform operator, or an admin of the only "
                "organization here, may do this"
            ),
        )
    return manager


def caller_principal(user: User, is_admin: bool) -> Principal:
    """The `Principal` a gateway request decides as: `is_admin` from
    `get_tenant_is_admin`, and the operator bit read from `user` itself."""
    return Principal(user.id, is_admin=is_admin, is_operator=user.role == "admin")


async def get_tenant_is_admin(
    session: Annotated[AsyncSession, Depends(get_session)],
    user: Annotated[User, Depends(get_current_user)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> bool:
    """Whether `user` may administer the tenant this request is bound to.

    This is the boolean every ``Principal.is_admin`` in a gateway request
    should be built from — see ``UserStore.administers`` for what it actually
    checks.

    Ends the read's transaction before returning, the way `get_current_user`
    does, so the connection is back in the pool before the route body runs. A
    route that went on to open a second session, or to call a messaging
    platform, would otherwise do it holding this one. So it must not be called
    on a session with writes pending.
    """
    is_admin = await user_store.administers(session, user)
    await session.commit()
    return is_admin


async def require_tenant_admin(
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> User:
    """Raise 403 unless `user` may administer the tenant this request is bound to.

    Unlike ``require_admin``, this is granted by ``tenant_members.role`` as
    well as the operator bit — use it for routes that manage one tenant's
    resources (a collaboration bridge, a room) rather than the deployment
    itself.
    """
    if not is_admin:
        raise HTTPException(status_code=403, detail="Workspace admin access required")
    return user


async def require_room_access(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    user: User,
    action: RoomAction,
    is_admin: bool,
    *,
    owns_target: bool = False,
) -> Room:
    """Load a room (404 if missing, or if `user` may not see it) and
    authorize `action` for `user` by the room policy (`room_policy`), raising
    HTTP 403 with its reason if denied.

    Shared chokepoint for gateway routers that act on a room they receive by
    id (attaching references, linking rooms, …) so they cannot operate on a
    room the caller lacks access to.

    `is_admin` comes from ``get_tenant_is_admin``; it is a parameter rather
    than a read of its own so that a route cannot end up authorizing against
    a different admin bit than the one its own dependencies resolved.
    Administering the workspace puts nobody in a room's owner tier: only the
    room's owner and the operator are in it (`room_policy`).
    """
    return await authorize_room(
        session,
        room_store,
        room_id,
        caller_principal(user, is_admin),
        action,
        owns_target=owns_target,
    )


async def authorize_room(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    principal: Principal,
    action: RoomAction,
    *,
    owns_target: bool = False,
) -> Room:
    """`require_room_access` for a caller who already holds a `Principal`: the
    one place a room's access rule is applied, for every gateway route."""
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    await ensure_room_action(
        session, room_store, room, principal, action, owns_target=owns_target
    )
    return room


async def ensure_room_action(
    session: AsyncSession,
    room_store: RoomStore,
    room: Room,
    principal: Principal,
    action: RoomAction,
    *,
    owns_target: bool = False,
) -> None:
    """Raise HTTP 403 with the policy's reason unless `principal` may do
    `action` to `room`. A room they may not see is not found, whatever the
    action, so the answer does not confirm that a private room exists."""
    decision = await decide_room_action(
        session, room_store, room, principal, action, owns_target=owns_target
    )
    if decision.allowed:
        return
    if (
        action == "read"
        or not (
            await decide_room_action(session, room_store, room, principal, "read")
        ).allowed
    ):
        raise HTTPException(status_code=404, detail="Room not found")
    raise HTTPException(status_code=403, detail=decision.reason)


async def decide_room_action(
    session: AsyncSession,
    room_store: RoomStore,
    room: Room,
    principal: Principal,
    action: RoomAction,
    *,
    owns_target: bool = False,
) -> RoomDecision:
    """`room_policy.decide` for a gateway caller. Whether they are in the room,
    and one of its room admins, is asked only when the answer could change the
    outcome."""
    outside = room_policy.decide(
        RoomCaller(principal, in_room=False), room, action, owns_target=owns_target
    )
    if outside.allowed:
        return outside
    where = await room_admins.standing(session, room_store, room.id, principal.id)
    if not where.in_room:
        return outside
    return room_policy.decide(
        RoomCaller(principal, in_room=True, room_admin=where.room_admin),
        room,
        action,
        owns_target=owns_target,
    )


async def require_room_unlink(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    user: User,
    is_admin: bool,
    *,
    owns_target: bool,
) -> Room:
    """Load a room and authorize unlinking a reference, document or package
    from it: raise HTTP 404 if `user` may not see the room, else 403 unless
    they are its owner, one of its room admins or the operator, or own what
    is unlinked and are in the room. `owns_target` is whether `user` owns
    it."""
    return await require_room_access(
        session, room_store, room_id, user, "unlink", is_admin, owns_target=owns_target
    )


async def takes_part_in_room(
    session: AsyncSession, room_store: RoomStore, room_id: str, user_id: str | None
) -> bool:
    """Whether the user owns the room, is in it (in Switch Console or through a
    platform account they claimed), or owns an agent in it. A caller with no
    user (an agent nobody owns) takes part in nothing."""
    if user_id is None:
        return False
    return bool(await room_store.involved_room_ids(session, user_id, [room_id]))


async def readable_room_ids(
    session: AsyncSession, room_store: RoomStore, reader: Principal
) -> set[str]:
    """Ids of every room `reader` may read, archived ones included.

    For endpoints that list rooms reached through something else (a document,
    a package, a reference) so they do not name rooms the caller cannot see.
    """
    rooms = await room_store.list_readable(session, reader, include_archived=True)
    return {r.id for r in rooms}


def require_group_filing_or_403(is_admin: bool) -> None:
    """`authz.require_group_filing` as HTTP 403, for gateway routes."""
    try:
        require_group_filing(is_admin)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
