from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import delete as sa_delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import JSONResponse, RedirectResponse

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.db.models import TENANT_ZERO_ID, OidcExchangeNonce, User
from switch_core.db.stores.identity_session_store import (
    IdentitySessionConflict,
    IdentitySessionStore,
)
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import (
    OidcIdentityConflictError,
    OidcIdentityRaceError,
    SignupRefusedError,
    UnconfirmedAccountLinkError,
    UserStore,
)
from switch_core.gateway.admission import writes_on_get
from switch_core.gateway.auth import (
    initial_tenant_claim,
    set_session_cookie,
    signed_in_now,
    signed_in_tenant_claim,
    signup_refused_by_edge,
    tenants_with_invitations_for,
)
from switch_core.gateway.authkit_sign_in import (
    authkit_identity,
    authkit_login,
    authkit_of,
    authorize_provider,
    forwarded_from,
    record_switch_user_id,
    take_authkit_sign_in,
    with_invited_organization,
)
from switch_core.gateway.browser_handoff import checked_next
from switch_core.gateway.client_apps import client_app_location
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_app_urls,
    get_client_lifecycle,
    get_config,
    get_organization_directory,
    get_session_factory,
    get_system_session,
    get_user_store,
    telemetry_user_id,
)
from switch_core.gateway.email_domains import email_kind
from switch_core.gateway.hosted_machines import hosted_settings, warm_after_sign_in
from switch_core.gateway.sign_in_events import record_sign_in, sign_in_failed
from switch_core.gateway.sign_in_flow import (
    Identity,
    Pending,
    SignInError,
    challenge_of,
)
from switch_core.gateway.workspace_creation import (
    ensure_default_workspace,
    link_directory_organization,
)
from switch_core.keys import Keyring
from switch_core.observability.catalogue import (
    WORKOS_LINK_FAILED,
    WORKOS_WORKSPACE_SETUP_FAILED,
)
from switch_core.observability.metrics import metrics
from switch_core.organization_directory import (
    DirectoryMembership,
    DirectoryUnavailable,
    OrganizationDirectory,
)
from switch_core.organization_mirror import (
    SIGN_IN,
    bring_in_memberships,
    ensure_workspace_memberships,
)
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.telemetry import emit_safely
from switch_core.telemetry.attribution import attributed, current_attribution
from switch_core.telemetry.catalogue import HEARD_FROM
from switch_core.tenant_context import tenant_scope

logger = logging.getLogger(__name__)

_warned_unverified_claim = False

router = APIRouter()

# Module-level OAuth registry. The single gateway client is registered once at
# app construction (see register_oidc_client) when OIDC is configured.
oauth = OAuth()
_CLIENT_NAME = "gateway_oidc"

# Marks the second leg of the hop to the callback's host (`_callback_host_hop`),
# so a proxy that rewrites the Host header costs one redirect and not a loop.
_ON_CALLBACK_HOST = "on_callback_host"


def register_oidc_client(config: SwitchConfig) -> None:
    """Register the gateway OIDC client from config.

    Endpoints (authorize / token / jwks / issuer) are discovered from the
    provider's well-known metadata, so this works against any standards
    compliant IdP (Okta, Keycloak, Auth0, …) — bring-your-own.
    """
    oauth.register(
        name=_CLIENT_NAME,
        server_metadata_url=config.gateway_oidc_metadata_url,
        client_id=config.gateway_oidc_client_id,
        client_secret=config.gateway_oidc_client_secret,
        client_kwargs={"scope": config.gateway_oidc_scopes},
    )


def _client() -> Any:
    # authlib is untyped here; the returned StarletteOAuth2App exposes
    # authorize_redirect / authorize_access_token / userinfo.
    client = oauth.create_client(_CLIENT_NAME)
    if client is None:
        raise HTTPException(status_code=404, detail="OIDC login is not configured")
    return client


def _callback_host_hop(request: Request, redirect_url: str | None) -> str | None:
    """Where to restart a sign-in begun on another host than the callback's.

    The flow's state is kept in a cookie on the host the browser starts on, and
    the identity provider returns the browser to `redirect_url`. A server that
    answers on two hosts, its own serving the dashboard beside a separate
    dashboard host the provider still returns to, would lose the state on the
    way back. Hostnames only: a cookie is shared across ports, and a proxy may
    drop the port from the Host header. None to start the flow here.
    """
    if not redirect_url:
        return None
    callback = urlsplit(redirect_url)
    if callback.hostname == request.url.hostname:
        return None
    if request.query_params.get(_ON_CALLBACK_HOST):
        logger.warning(
            "OIDC login reached %s after being sent to %s, the host the identity "
            "provider returns to; a proxy may be rewriting the Host header. "
            "Starting the sign-in here, where it may lose its state on return.",
            request.url.hostname,
            callback.hostname,
        )
        return None
    # The sign-in's own parameters go with it: a sign-in option, or the
    # hand-back to an app on this computer, starts over there unchanged.
    query = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key != _ON_CALLBACK_HOST
    ]
    query.append((_ON_CALLBACK_HOST, "1"))
    return urlunsplit(
        (
            callback.scheme,
            callback.netloc,
            request.url_for("oidc_login").path,
            urlencode(query),
            "",
        )
    )


# ── Handing a sign-in back to an app on this computer ────────────────────────
#
# Switch Console signs in through the system browser: it listens on the
# loopback address, opens `/auth/oidc/login` with `return_to` pointing there,
# and the browser comes back to it with a one-time code instead of a session
# cookie the app could not read. The code is only good with the verifier the
# app kept to itself (its SHA-256 is the `challenge` it sent), and only for a
# couple of minutes, so a code seen by anything else on the way is useless.
# A sign-in that does not finish goes back there too, with the reason in
# place of the code (`_sign_in_failed`), so the app stops waiting and says why.
# An app installed in a workspace and served on its own address signs in the
# same way, with the code handed back to one of its pages, which trades it
# through its own forwarder to Switch and so gets the cookie on its address.

_HANDOFF_SESSION_KEY = "oidc_handoff"
_HANDOFF_PATH = "/switch-sign-in"
_HANDOFF_TTL_SECONDS = 120
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_VERIFIER = re.compile(r"^[A-Za-z0-9_-]{43,128}$")


def _loopback_return_to(value: str) -> str:
    """`value` if it is the app's loopback listener, else a refusal: the code
    goes only to this computer, never to an address someone else chose."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        port = None
        parts = None
    if (
        parts is None
        or parts.scheme != "http"
        or parts.hostname not in _LOOPBACK_HOSTS
        or port is None
        or parts.username is not None
        or parts.password is not None
        or parts.path != _HANDOFF_PATH
        or parts.query
        or parts.fragment
    ):
        raise HTTPException(
            status_code=400,
            detail=f"return_to must be http://127.0.0.1:<port>{_HANDOFF_PATH}",
        )
    return value


async def _bring_in_organizations(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    organization_directory: OrganizationDirectory,
    client_lifecycle: ClientLifecycleService,
    user_store: UserStore,
    user: User,
    subject: str,
) -> None:
    """Bring the person's organization memberships up to date with a directory
    kept outside Switch (`organization_mirror.py`). Neither a directory that
    can't be read nor a failure writing Switch's rows stops the sign-in:
    authorization reads Switch's rows, each organization's change commits on
    its own, and an organization left behind is caught up at the next
    sign-in. Both are logged. Then it links each directory organization of
    theirs that no organization here follows (`_link_organizations`), sets
    up each linked organization's workspace (`_ensure_workspace`), and records
    the organization they created (`_record_created_organization`)."""
    try:
        memberships = await organization_directory.memberships_at_sign_in(subject)
    except DirectoryUnavailable as error:
        logger.warning(
            "Could not read user %s's organizations at sign-in; Switch's are "
            "left as they were: %s",
            user.id,
            error.message,
        )
        return
    if memberships is None:
        return
    try:
        found = await bring_in_memberships(session_factory, user.id, memberships)
    except SQLAlchemyError:
        logger.exception(
            "Could not bring user %s's organizations up to date at sign-in; "
            "some of Switch's may be behind the directory",
            user.id,
        )
        return
    listed = found.listed
    if await _link_organizations(
        session_factory, organization_directory, found.unfollowed
    ):
        try:
            listed = (
                await bring_in_memberships(session_factory, user.id, memberships)
            ).listed
        except SQLAlchemyError:
            logger.exception(
                "Could not bring user %s into the organizations linked at "
                "sign-in; the next sign-in tries again",
                user.id,
            )
    for organization_id in listed:
        await _ensure_workspace(
            session_factory, client_lifecycle, user_store, user, organization_id
        )
    await _record_created_organization(
        session, organization_directory, user_store, user, subject, memberships
    )


async def _record_created_organization(
    session: AsyncSession,
    organization_directory: OrganizationDirectory,
    user_store: UserStore,
    user: User,
    subject: str,
    memberships: list[DirectoryMembership],
) -> None:
    """Record the first organization that the person is `org_admin` of and
    created (`created_by`). The session then stops offering to create one
    while they have a workspace. It reads only while none is recorded. An
    organization that can't be read is logged and skipped, and the next
    sign-in reads again. `session` is the sign-in's own, and a failed write
    rolls back alone (a savepoint), so the sign-in goes on."""
    if user.created_directory_organization_id is not None:
        return
    for membership in memberships:
        if membership.role != ORGANIZATION_ADMIN_ROLE:
            continue
        workos_organization_id = membership.workos_organization_id
        try:
            creator = await organization_directory.created_by(workos_organization_id)
        except DirectoryUnavailable as error:
            logger.warning(
                "Could not read who created WorkOS organization %s at sign-in: %s",
                workos_organization_id,
                error.message,
            )
            continue
        if creator != subject:
            continue
        try:
            async with session.begin_nested():
                await user_store.record_created_directory_organization(
                    session, user, workos_organization_id
                )
        except SQLAlchemyError:
            logger.exception(
                "Could not record user %s as the creator of WorkOS organization %s",
                user.id,
                workos_organization_id,
            )
        return


async def _link_organizations(
    session_factory: async_sessionmaker[AsyncSession],
    organization_directory: OrganizationDirectory,
    workos_organization_ids: list[str],
) -> bool:
    """Link each of `workos_organization_ids` that Switch may link
    (`linkable_organization`). Returns True if an organization here may now
    follow one. The next sign-in retries a failure."""
    linked = False
    for workos_organization_id in workos_organization_ids:
        try:
            organization = await organization_directory.linkable_organization(
                workos_organization_id
            )
            if organization is None:
                logger.warning(
                    "WorkOS organization %s is not applicable and was not linked",
                    workos_organization_id,
                )
                continue
            await link_directory_organization(
                session_factory, OrganizationStore(), organization
            )
        except (DirectoryUnavailable, SQLAlchemyError, HTTPException) as error:
            logger.warning(
                "Could not link WorkOS organization %s at sign-in: %s",
                workos_organization_id,
                error,
            )
            metrics().increment(WORKOS_LINK_FAILED, {})
            continue
        linked = True
    return linked


async def _ensure_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    client_lifecycle: ClientLifecycleService,
    user_store: UserStore,
    user: User,
    organization_id: str,
) -> None:
    """Make the linked organization's workspace if needed, and add the person.
    A failure is logged and counted, and the next sign-in tries again."""
    try:
        made = await ensure_default_workspace(
            session_factory,
            client_lifecycle,
            user_store,
            organization_id,
            source=SIGN_IN,
            wait_for_lock=False,
            actor_id=None,
        )
        if made is None:
            await ensure_workspace_memberships(
                session_factory,
                user_store,
                organization_id,
                user_ids=[user.id],
                source=SIGN_IN,
            )
    except Exception:
        # Whatever fails here, the sign-in must still go ahead.
        logger.exception(
            "Workspace setup failed for user %s in organization %s",
            user.id,
            organization_id,
        )
        metrics().increment(WORKOS_WORKSPACE_SETUP_FAILED, {"stage": "sign_in"})


# ── Where a sign-in lands ────────────────────────────────────────────────────


async def _trusted_client_app_urls() -> list[str]:
    """Server-owned hosted app URLs safe for sign-in landing and handoff.
    Never trusts arbitrary tenant-writable `App.urls`."""
    urls = get_app_urls()
    if hasattr(urls, "trusted_urls"):
        return list(urls.trusted_urls())
    return list(await urls.urls())


async def _landing(value: str | None) -> str | None:
    """`value` as where to land after signing in, query kept and fragment
    dropped, or None to land on the dashboard's home.

    A path is a page of the dashboard, under the one-time link's rule
    (`browser_handoff.checked_next`). An absolute URL is an address under a
    server-trusted hosted app URL (`apps/urls.py`,
    `client_apps.client_app_location`). A place either refuses is dropped
    rather than refused, since the dashboard asks for wherever it was when
    the session ended and a stray address must not stop anyone signing in."""
    if not value:
        return None
    if value.startswith("/"):
        try:
            checked = checked_next(value)
        except HTTPException as refused:
            logger.info("Sign-in lands on the dashboard's home: %s", refused.detail)
            return None
        parts = urlsplit(checked)
        return urlunsplit(("", "", parts.path, parts.query, ""))
    try:
        return client_app_location(value, await _trusted_client_app_urls())
    except ValueError as refused:
        logger.warning(
            "Sign-in lands on the dashboard's home rather than in a client app "
            "(is an app served there installed?): %s",
            refused,
        )
        return None


async def _signed_in_location(config: SwitchConfig, value: str | None) -> str:
    """Where the browser goes once signed in: the client app's address
    `value` names, or else its page on the dashboard (`_on_dashboard`)."""
    landing = await _landing(value)
    if landing is None:
        return _on_dashboard(config, "/")
    if landing.startswith("/"):
        return _on_dashboard(config, landing)
    return landing


def _on_dashboard(config: SwitchConfig, location: str) -> str:
    """`location` on the dashboard a sign-in lands on: its own host when it
    has one (`FRONTEND_BASE_URL`), else this one, where the session cookie
    was just set."""
    base = (config.frontend_base_url or "").rstrip("/")
    return f"{base}{location}"


# The security log's reasons for the codes it logged before they were named
# for the sign-in page, kept so what counts them still does. Codes not listed
# are logged as they are.
_LOGGED_AS = {
    "cancelled": "provider_refused",
    "expired": "provider_refused",
    "refused": "provider_refused",
    "misconfigured": "claims_missing",
    "email_unverified": "email_not_verified",
    "account_conflict": "identity_conflict",
    "email_unconfirmed_link": "identity_conflict",
}


def _sign_in_failed(
    config: SwitchConfig, error: SignInError, pending: Pending
) -> RedirectResponse:
    """Where a sign-in that did not finish goes, saying why rather than a
    bare error.

    One Switch Console started goes back to it, to the listener on this
    computer it named when it began (checked then, `_loopback_return_to`),
    with the reason and its state, so Console stops waiting and says why.
    Any other goes to the dashboard's sign-in page, with where it was to land
    (`pending.next`, when it got far enough to know), so the page can go back
    there; the page ignores a client app's address, and signing in from it
    lands on the dashboard's home. The page then waits to be asked rather
    than handing off again."""
    if pending.handoff is not None:
        query = urlencode({"error": error.code, "state": pending.handoff["state"]})
        return RedirectResponse(
            url=f"{pending.handoff['return_to']}?{query}", status_code=303
        )
    fields = {"sign_in_error": error.code}
    if pending.next is not None:
        fields["next"] = pending.next
    query = urlencode(fields)
    return RedirectResponse(
        url=_on_dashboard(config, f"/login?{query}"), status_code=303
    )


# ── Starting a sign-in ───────────────────────────────────────────────────────


async def _handoff_return_to(value: str) -> str:
    """`value` if the code may go there, else a refusal: Switch Console's
    listener on this computer (`_loopback_return_to`), or a page of an app
    installed in a workspace, under one of its `urls` (`apps/urls.py`), which
    trades the code through its own forwarder to Switch and so gets its
    session cookie on its own address. Nowhere else, so a code never goes to
    an address someone else chose."""
    try:
        return _loopback_return_to(value)
    except HTTPException:
        pass
    try:
        located = client_app_location(value, await _trusted_client_app_urls())
    except ValueError as refused:
        logger.info("Sign-in hand-back refused: %s", refused)
        located = None
    if located is None or located != value or "?" in value or "#" in value:
        raise HTTPException(
            status_code=400,
            detail=(
                f"return_to must be http://127.0.0.1:<port>{_HANDOFF_PATH}, or a "
                "page of an installed app with no query"
            ),
        )
    return value


async def _handoff_from(
    return_to: str | None, state: str | None, challenge: str | None
) -> dict[str, str] | None:
    handoff = (return_to, state, challenge)
    if all(part is None for part in handoff):
        return None
    if return_to is None or state is None or challenge is None:
        raise HTTPException(
            status_code=400,
            detail="return_to, state and challenge are given together",
        )
    if not _TOKEN.match(state) or not _CHALLENGE.match(challenge):
        raise HTTPException(status_code=400, detail="Malformed state or challenge")
    return {
        "return_to": await _handoff_return_to(return_to),
        "state": state,
        "challenge": challenge,
    }


def _login_option_params(config: SwitchConfig, provider: str | None) -> dict[str, str]:
    if provider is None:
        return {}
    option = next(
        (o for o in config.gateway_oidc_login_options if o.id == provider), None
    )
    if option is None:
        raise HTTPException(
            status_code=400, detail=f"Unknown sign-in option: {provider}"
        )
    return dict(option.params)


def _redirect_uri(request: Request, config: SwitchConfig) -> str:
    # The redirect URI must exactly match the one registered with the IdP.
    # Behind a reverse proxy / Tailscale the request URL's scheme+host can't be
    # trusted, so prefer the explicitly configured value.
    return config.gateway_oidc_redirect_url or str(request.url_for("oidc_callback"))


@router.get("/auth/oidc/login", name="oidc_login")
async def oidc_login(
    request: Request,
    config: Annotated[SwitchConfig, Depends(get_config)],
    provider: str | None = None,
    return_to: str | None = None,
    state: str | None = None,
    challenge: str | None = None,
    next: str | None = None,
    restart: str | None = None,
    referral: str | None = None,
    authkit_provider: str | None = None,
):
    """Start a sign-in. `provider` picks one of the configured login options;
    `return_to`, `state` and `challenge` together hand the result back to an
    app (Switch Console on this computer, or a page of an installed app on its
    own address) rather than setting a cookie here (`_handoff_return_to`); `next`
    is where to land, a page of the dashboard or an address in a configured
    client app (`_landing`); `referral`, where the link that brought
    the person here came from, for product telemetry if this makes an account.

    `authkit_provider`, under WorkOS AuthKit only, sends the sign-in straight
    to that identity provider (Google, GitHub, Microsoft, Apple) rather than
    AuthKit's own page: Switch Console starts one so in the system browser when
    someone picks it on AuthKit's page in its sign-in window, where those
    providers refuse to sign anyone in.

    Under WorkOS AuthKit this is also the application's Initiate login URI:
    WorkOS sends a sign-in that did not start here (an invitation, a password
    reset, the organization's own sign-in) to it, with what it needs to
    continue, and it is passed on to AuthKit."""
    if not config.gateway_sso_enabled:
        raise HTTPException(status_code=404, detail="OIDC login is not configured")
    if authkit_provider is not None and not config.gateway_workos_sign_in:
        raise HTTPException(
            status_code=400,
            detail="authkit_provider is only for sign-in through WorkOS AuthKit",
        )
    hop = _callback_host_hop(request, config.gateway_oidc_redirect_url)
    if hop is not None:
        return RedirectResponse(url=hop, status_code=302)
    params = _login_option_params(config, provider)
    pending = Pending(
        await _handoff_from(return_to, state, challenge), await _landing(next)
    )
    if referral is not None and referral in HEARD_FROM.values:
        request.session[_REFERRAL_SESSION_KEY] = referral
    else:
        request.session.pop(_REFERRAL_SESSION_KEY, None)
    if config.gateway_workos_sign_in:
        return authkit_login(
            request,
            _redirect_uri(request, config),
            pending,
            await with_invited_organization(request, forwarded_from(request)),
            config.keyring,
            provider=authorize_provider(authkit_provider),
            restarted=restart is not None,
        )
    client = _client()
    oauth_state = secrets.token_urlsafe(24)
    request.session[_STATE_SESSION_KEY] = oauth_state
    if pending.handoff is not None:
        request.session[_HANDOFF_SESSION_KEY] = pending.handoff
    else:
        request.session.pop(_HANDOFF_SESSION_KEY, None)
    if pending.next is not None:
        request.session[_NEXT_SESSION_KEY] = pending.next
    else:
        request.session.pop(_NEXT_SESSION_KEY, None)
    return await client.authorize_redirect(
        request, _redirect_uri(request, config), state=oauth_state, **params
    )


# ── The generic OIDC client ──────────────────────────────────────────────────

_NEXT_SESSION_KEY = "oidc_next"
# The OAuth state of the sign-in this browser started last, which its hand-back
# (`_HANDOFF_SESSION_KEY`) and landing place (`_NEXT_SESSION_KEY`) belong to.
# The provider can still send back an older one (another tab, the Back
# button), whose state authlib keeps too.
_STATE_SESSION_KEY = "oidc_state"
# Where the link that started a sign-in came from, as a `HEARD_FROM` category
# the dashboard sent, kept with the browser until the sign-in comes back.
_REFERRAL_SESSION_KEY = "signup_referral"


async def _oidc_identity(request: Request, config: SwitchConfig) -> Identity:
    client = _client()
    try:
        # Server-side code→token exchange + id_token signature/nonce/aud
        # validation against the discovered JWKS.
        token = await client.authorize_access_token(request)
    except OAuthError as exc:
        logger.warning("OIDC callback failed: %s", exc)
        if exc.error == "access_denied":
            raise SignInError("cancelled") from exc
        if exc.error == "mismatching_state":
            raise SignInError("expired") from exc
        raise SignInError("refused") from exc

    claims = token.get("userinfo")
    if not claims:
        try:
            claims = await client.userinfo(token=token)
        except KeyError as exc:
            # authlib's userinfo() looks up metadata["userinfo_endpoint"],
            # which OIDC discovery makes optional. We only reach this call
            # because token["userinfo"] was falsy, which authlib sets only
            # when both an id_token and the stored nonce were present — so
            # that can mean no id_token came back, or one did but the nonce
            # didn't match. Either way, a provider that also has no
            # userinfo_endpoint leaves no way to read claims at all — a
            # configuration mistake (the wrong issuer for this deployment),
            # not a transient upstream fault, so retrying won't help.
            logger.error(
                "OIDC callback failed: the provider published no "
                "userinfo_endpoint and no claims were available from the "
                "token, so there is nowhere to read claims from (%s)",
                exc,
            )
            raise SignInError("misconfigured") from exc
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            # A non-2xx response, a transport failure (timeout, connection
            # refused), or a 200 whose body isn't JSON (a proxy or captive
            # portal in front of the provider) — the provider's fault, not
            # the caller's.
            logger.error("OIDC userinfo request failed: %s", exc)
            raise SignInError("unavailable") from exc
    email = claims.get("email")
    sub = claims.get("sub")
    if not email or not sub:
        logger.error("OIDC claims missing email/sub (got %s)", sorted(claims))
        raise SignInError("misconfigured")
    email_verified = claims.get("email_verified")
    # A returning identity is looked up on the immutable issuer+subject, never
    # the mutable email; email only decides which account a *new* identity
    # lands in, and only once it's verified (see get_or_create_oidc_user).
    iss = claims.get("iss") or config.gateway_oidc_issuer_url
    if not iss:
        logger.error("OIDC sign-in refused: the token names no issuer")
        raise SignInError("misconfigured")
    return Identity(
        iss=iss,
        sub=sub,
        email=email,
        email_verified=email_verified is True or str(email_verified).lower() == "true",
        name=claims.get("name") or email.split("@")[0],
        match_legacy=True,
        provider_session=None,
        workos_organization_id=None,
        switch_user_id=None,
    )


async def _oidc_pending(request: Request) -> Pending:
    """Where the sign-in coming back was to go, taken out of the browser's
    session only when it is the one this browser started last (its state
    matches). Any other callback has nothing kept for it, so it neither
    hands back to that sign-in's Switch Console nor lands on its page, and
    the sign-in still in progress keeps them for its own callback."""
    kept = request.session.get(_STATE_SESSION_KEY)
    if kept is None or request.query_params.get("state") != kept:
        return Pending(None, None)
    del request.session[_STATE_SESSION_KEY]
    handoff = request.session.pop(_HANDOFF_SESSION_KEY, None)
    return Pending(
        handoff if isinstance(handoff, dict) else None,
        await _landing(request.session.pop(_NEXT_SESSION_KEY, None)),
    )


# ── Finishing a sign-in, either way ──────────────────────────────────────────


def _require_verified(config: SwitchConfig, identity: Identity) -> None:
    # Provisioning trusts the email, so an unverified (attacker-set) one must
    # not be accepted — unless the deployment vouches for its IdP's addresses.
    if identity.email_verified:
        return
    if config.gateway_oidc_require_email_verified:
        logger.warning(
            "Sign-in refused: the identity provider does not say the email is "
            "verified (sub %s). If this IdP's addresses are authoritative, set "
            "GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED=false.",
            identity.sub,
        )
        raise SignInError("email_unverified")
    # A setting, not an event: said once per process as a warning, then at
    # debug for each sign-in it applies to.
    global _warned_unverified_claim
    logger.log(
        logging.DEBUG if _warned_unverified_claim else logging.WARNING,
        "Unverified email accepted (sub %s): the email claim is trusted because "
        "GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED is false.",
        identity.sub,
    )
    _warned_unverified_claim = True


async def _provision(
    request: Request,
    config: SwitchConfig,
    session: AsyncSession,
    user_store: UserStore,
    identity: Identity,
) -> tuple[User, bool]:
    """The account `identity` signs in to, and whether this made it."""
    # A first sign-in provisions the account just in time. Where it lands is
    # `gateway_signup_mode`'s decision. Under "default_tenant" it joins tenant
    # zero, named here rather than left to `TenantScoped`'s fallback, which
    # would produce the same row by accident rather than by decision. Under
    # the self-service modes it joins nothing: `users` and `oidc_identities`
    # are global, so provisioning needs no tenant bound, and the newcomer is
    # sent to onboarding to create a workspace or accept an invitation.
    join_tenant = config.gateway_signup_mode == "default_tenant"
    scope: AbstractContextManager[None] = (
        tenant_scope(TENANT_ZERO_ID) if join_tenant else nullcontext()
    )
    with scope:
        try:
            user, created = await user_store.get_or_create_oidc_user(
                session,
                iss=identity.iss,
                email=identity.email,
                name=identity.name,
                sub=identity.sub,
                email_verified=identity.email_verified,
                join_tenant=join_tenant,
                link_by_email=config.organization_directory == "local",
                create_allowed=not signup_refused_by_edge(request, config),
                match_legacy=identity.match_legacy,
            )
        except SignupRefusedError as exc:
            await session.rollback()
            logger.warning(
                "First sign-in refused (sub %s): the request is marked as from a "
                "country without sign-up",
                identity.sub,
            )
            emit_safely(current_telemetry(), "signup_refused", {"reason": "country"})
            raise SignInError("signup_refused") from exc
        except UnconfirmedAccountLinkError as exc:
            await session.rollback()
            logger.warning("Sign-in identity conflict: %s", exc)
            raise SignInError("email_unconfirmed_link") from exc
        except OidcIdentityConflictError as exc:
            await session.rollback()
            logger.warning("Sign-in identity conflict: %s", exc)
            raise SignInError("account_conflict") from exc
        except OidcIdentityRaceError as exc:
            # Transient contention, not a rejected security decision (see the
            # exception's docstring).
            await session.rollback()
            logger.warning("Sign-in identity resolution raced: %s", exc)
            raise SignInError("unavailable") from exc
        await session.commit()
    return user, created


async def _record_identity_session(
    session: AsyncSession, keyring: Keyring, user: User, identity: Identity
) -> str | None:
    provider_session = identity.provider_session
    if provider_session is None:
        return None
    try:
        row_id = await IdentitySessionStore().record(
            session,
            user_id=user.id,
            provider="workos",
            provider_user_id=identity.sub,
            session_id=provider_session.session_id,
            encrypted_refresh_token=keyring.encrypt(provider_session.refresh_token),
            now=datetime.now(UTC),
        )
    except IdentitySessionConflict as exc:
        await session.rollback()
        logger.error("Sign-in refused: %s", exc)
        raise SignInError("refused") from exc
    await session.commit()
    return row_id


@router.get(
    "/auth/oidc/callback", name="oidc_callback", dependencies=[Depends(writes_on_get)]
)
async def oidc_callback(
    request: Request,
    background: BackgroundTasks,
    config: Annotated[SwitchConfig, Depends(get_config)],
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_directory: Annotated[
        OrganizationDirectory, Depends(get_organization_directory)
    ],
    hosted: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
) -> RedirectResponse:
    """A sign-in coming back from the identity provider. A sign-in that does
    not finish goes back, saying why (`SignInError`), to the Switch Console
    that started it, or else to the dashboard's sign-in page, rather than to
    a bare error (`_sign_in_failed`)."""
    # `get_system_session`: nobody is signed in yet, so there is no principal
    # to take a tenant from — the tenant this route writes into is chosen
    # below, deliberately.
    if not config.gateway_sso_enabled:
        raise HTTPException(status_code=404, detail="OIDC login is not configured")
    method = "authkit" if config.gateway_workos_sign_in else "oidc"
    kept = (
        take_authkit_sign_in(request, config.keyring)
        if config.gateway_workos_sign_in
        else None
    )
    pending = await _oidc_pending(request) if kept is None else kept.pending
    try:
        if kept is None:
            identity = await _oidc_identity(request, config)
        else:
            outcome = await authkit_identity(request, kept)
            if isinstance(outcome, RedirectResponse):
                return outcome
            identity = outcome
        _require_verified(config, identity)
        user, created = await _provision(request, config, session, user_store, identity)
        identity_session = await _record_identity_session(
            session, config.keyring, user, identity
        )
    except SignInError as error:
        sign_in_failed(
            request,
            method=method,
            reason=_LOGGED_AS.get(error.code, error.code),
            user_id=None,
            tenant_id=None,
        )
        return _sign_in_failed(config, error, pending)
    if kept is not None and identity.switch_user_id != user.id:
        background.add_task(
            record_switch_user_id, authkit_of(request), identity.sub, user.id
        )
    referral = request.session.pop(_REFERRAL_SESSION_KEY, None)
    # A sign-in Switch Console started is Console's, though the provider sent
    # it back through the browser.
    with attributed(
        "console" if pending.handoff is not None else current_attribution().source,
        person=user.id,
    ):
        if created:
            emit_safely(
                current_telemetry(),
                "account_created",
                {
                    "method": method,
                    "email_kind": email_kind(user.email),
                    "with_invitation": bool(
                        await tenants_with_invitations_for(session_factory, user.email)
                    ),
                    "referral": referral
                    if isinstance(referral, str) and referral in HEARD_FROM.values
                    else "none",
                },
            )
            if config.gateway_signup_mode == "default_tenant":
                emit_safely(
                    current_telemetry(),
                    "workspace_member_joined",
                    {"via": "default_workspace", "role": "member"},
                )
        emit_safely(current_telemetry(), "signed_in", {"method": method})
    await _bring_in_organizations(
        session,
        session_factory,
        organization_directory,
        client_lifecycle,
        user_store,
        user,
        identity.sub,
    )
    await record_sign_in(
        session,
        request,
        user_id=user.id,
        method=method,
        details={"account_created": created, "handoff": pending.handoff is not None},
    )
    await session.commit()

    if pending.handoff is not None:
        # The app on this computer that started the sign-in takes it from
        # here: the browser goes back to it with a code, and no cookie.
        code = config.keyring.encrypt(
            json.dumps(
                {
                    "jti": str(uuid.uuid4()),
                    "user_id": user.id,
                    "challenge": pending.handoff["challenge"],
                    "isid": identity_session,
                    "exp": int(time.time()) + _HANDOFF_TTL_SECONDS,
                }
            )
        )
        query = urlencode({"code": code, "state": pending.handoff["state"]})
        return RedirectResponse(
            url=f"{pending.handoff['return_to']}?{query}", status_code=303
        )
    # Land the browser back with our own session cookie set: in the client app
    # the sign-in started from (`_landing`), or else on the dashboard, on this
    # host, where the cookie is, unless FRONTEND_BASE_URL names the dashboard's
    # origin. Not `dashboard_base_url`, whose default is the server's public
    # origin, which on a split deployment is not the host the provider
    # returned to.
    response = RedirectResponse(
        url=await _signed_in_location(config, pending.next), status_code=303
    )
    tenant_id = await signed_in_tenant_claim(
        session_factory, user_store, user, identity.workos_organization_id
    )
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        tenant_id,
        signed_in_now(identity_session),
    )
    background.add_task(
        warm_after_sign_in, session_factory, user.id, tenant_id, config, hosted
    )
    return response


class HandoffExchange(BaseModel):
    code: str
    verifier: str


@router.post("/auth/oidc/exchange")
async def oidc_exchange(
    req: HandoffExchange,
    request: Request,
    config: Annotated[SwitchConfig, Depends(get_config)],
    session: Annotated[AsyncSession, Depends(get_system_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> JSONResponse:
    """Trade a code a sign-in handed back to this computer for a session:
    only with the verifier its challenge was made from, and only while fresh."""
    refused = HTTPException(status_code=400, detail="The sign-in code is not valid")

    def refuse(reason: str) -> HTTPException:
        sign_in_failed(
            request,
            method="oidc_handoff",
            reason=reason,
            user_id=None,
            tenant_id=None,
        )
        return refused

    if len(req.code) > 4096 or not _VERIFIER.match(req.verifier):
        raise refuse("malformed")
    try:
        payload = json.loads(config.keyring.decrypt(req.code))
    except Exception as exc:
        raise refuse("undecryptable") from exc
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) < int(time.time()):
        raise refuse("expired")
    if not hmac.compare_digest(
        str(payload.get("challenge", "")), challenge_of(req.verifier)
    ):
        raise refuse("verifier_mismatch")
    jti = payload.get("jti")
    if isinstance(jti, str) and jti:
        now_dt = datetime.now(UTC)
        exp_dt = datetime.fromtimestamp(int(payload["exp"]), tz=UTC)
        await session.execute(
            sa_delete(OidcExchangeNonce).where(OidcExchangeNonce.expires_at < now_dt)
        )
        consumed = (
            await session.execute(
                pg_insert(OidcExchangeNonce)
                .values(jti=jti, expires_at=exp_dt)
                .on_conflict_do_nothing(index_elements=[OidcExchangeNonce.jti])
                .returning(OidcExchangeNonce.jti)
            )
        ).scalar_one_or_none()
        if consumed is None:
            raise refuse("replayed")
        await session.commit()
    user = await session.get(User, str(payload.get("user_id", "")))
    if user is None:
        raise refuse("unknown_account")
    identity_session = payload.get("isid")
    response = JSONResponse(
        {"ok": True, "telemetry_user_id": telemetry_user_id(user.id)}
    )
    set_session_cookie(
        response,
        user,
        config.keyring,
        config.gateway_cookie_secure,
        await initial_tenant_claim(session_factory, user_store, user),
        signed_in_now(identity_session if isinstance(identity_session, str) else None),
    )
    return response
