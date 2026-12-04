"""Signing in through WorkOS AuthKit: its own sign-in, PKCE on the server,
started from and finished at the routes in `oidc_routes.py`."""

from __future__ import annotations

import logging
import re
import secrets
import time

from fastapi import HTTPException, Request
from starlette.responses import RedirectResponse

from switch_core.config import WORKOS_IDENTITY_ISSUER
from switch_core.gateway.login_limits import client_address
from switch_core.gateway.sign_in_flow import (
    Identity,
    Pending,
    ProviderSession,
    SignInError,
    challenge_of,
)
from switch_core.workos_authkit import (
    AuthKit,
    AuthKitOrganization,
    AuthKitRefused,
    AuthKitUnavailable,
)

logger = logging.getLogger(__name__)

# What WorkOS sends to the Initiate login URI for a sign-in to continue (an
# invitation, an organization's own sign-in, a login hint), plus `screen_hint`
# (`sign-in` or `sign-up`) from Switch's own sign-in page, forwarded to
# AuthKit's authorize endpoint as they came.
_FORWARDED = ("invitation_token", "organization_id", "login_hint", "screen_hint")
# WorkOS's ids and tokens are plain; a login hint is an address, which may hold
# any printable character but a space (o'brien@…, a+b=c@…), and only goes back
# to WorkOS, URL-encoded.
_FORWARDED_VALUE = {
    "invitation_token": re.compile(r"^[A-Za-z0-9_.@+-]{1,512}$"),
    "organization_id": re.compile(r"^[A-Za-z0-9_.@+-]{1,512}$"),
    "login_hint": re.compile(r"^[!-~]{1,320}$"),
    "screen_hint": re.compile(r"^(sign-in|sign-up)$"),
}


def forwarded_from(request: Request) -> dict[str, str]:
    """What WorkOS sent the Initiate login URI to pass on to AuthKit's
    sign-in, each checked (`_FORWARDED_VALUE`)."""
    found: dict[str, str] = {}
    for name in _FORWARDED:
        value = request.query_params.get(name)
        if value is None:
            continue
        if not _FORWARDED_VALUE[name].match(value):
            raise HTTPException(status_code=400, detail=f"Malformed {name}")
        found[name] = value
    return found


# AuthKit's own sign-in, PKCE on the server. Each sign-in under way is kept in
# the login cookie under its state, so two in one browser do not overwrite
# each other; at most `_PENDING_LIMIT`, so the cookie stays small. A state
# that comes back unknown (the cookie expired during a long password reset,
# say) restarts the sign-in once; the restart's state is marked, so a cookie
# that never comes back cannot loop with AuthKit's silent sign-in.

_AUTHKIT_SESSION_KEY = "authkit_sign_ins"
_PENDING_LIMIT = 2
_PENDING_TTL_SECONDS = 600
_RESTARTED = "r."


def _authkit_of(request: Request) -> AuthKit:
    found = getattr(request.app.state, "authkit", None)
    if not isinstance(found, AuthKit):
        raise RuntimeError(
            "GATEWAY_SIGN_IN_PROVIDER=workos, but no AuthKit client is set up"
        )
    return found


def authkit_login(
    request: Request,
    redirect_uri: str,
    pending: Pending,
    forwarded: dict[str, str],
    *,
    restarted: bool,
) -> RedirectResponse:
    state = (_RESTARTED if restarted else "") + secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    now = int(time.time())
    sign_ins = {
        key: value
        for key, value in dict(request.session.get(_AUTHKIT_SESSION_KEY) or {}).items()
        if isinstance(value, dict)
        and int(value.get("at", 0)) > now - _PENDING_TTL_SECONDS
    }
    sign_ins[state] = {
        "verifier": verifier,
        "handoff": pending.handoff,
        "next": pending.next,
        "at": now,
    }
    newest = sorted(sign_ins.items(), key=lambda item: item[1]["at"])[-_PENDING_LIMIT:]
    request.session[_AUTHKIT_SESSION_KEY] = dict(newest)
    return RedirectResponse(
        url=_authkit_of(request).authorize_url(
            redirect_uri=redirect_uri,
            state=state,
            challenge=challenge_of(verifier),
            extra=forwarded,
        ),
        status_code=302,
    )


def client_ip(request: Request) -> str | None:
    """The address a sign-in came from, for WorkOS's bot protection: the
    client's own, as uvicorn resolved it behind the proxies it trusts
    (`FORWARDED_ALLOW_IPS`), or None rather than a proxy's
    (`login_limits.client_address`)."""
    address = client_address(request)
    return None if address is None else str(address)


async def _organizations_in_order(
    organizations: list[AuthKitOrganization],
) -> list[str]:
    # The organization a sign-in lands in changes nothing here: memberships
    # are read from WorkOS on their own
    # (`oidc_routes._bring_in_organizations`), and an organization's own
    # token is renewed for it when an action needs one
    # (`IdentitySessions.organization_token`). So any one listed that
    # accepts the sign-in lets it finish, in the order WorkOS lists them.
    return [organization.id for organization in organizations]


async def authkit_identity(
    request: Request,
) -> tuple[Identity, Pending] | RedirectResponse:
    state = request.query_params.get("state") or ""
    sign_ins = dict(request.session.get(_AUTHKIT_SESSION_KEY) or {})
    kept = sign_ins.pop(state, None)
    request.session[_AUTHKIT_SESSION_KEY] = sign_ins
    error = request.query_params.get("error")
    if error is not None:
        logger.info(
            "AuthKit sign-in came back with %r: %r",
            error,
            request.query_params.get("error_description"),
        )
        raise SignInError("cancelled" if error == "access_denied" else "refused")
    code = request.query_params.get("code")
    if not code:
        raise SignInError("refused")
    if (
        not isinstance(kept, dict)
        or int(kept.get("at", 0)) <= int(time.time()) - _PENDING_TTL_SECONDS
    ):
        if state.startswith(_RESTARTED):
            logger.warning(
                "AuthKit sign-in came back twice with a state this browser did "
                "not keep; is the login cookie being dropped (a proxy rewriting "
                "the Host header, or a Secure cookie over http)?"
            )
            raise SignInError("expired")
        return RedirectResponse(
            url=f"{request.url_for('oidc_login').path}?restart=1", status_code=303
        )
    pending = Pending(kept.get("handoff"), kept.get("next"))
    try:
        signed_in = await _authkit_of(request).authenticate(
            code=code,
            verifier=str(kept["verifier"]),
            ip_address=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            choose_organization=_organizations_in_order,
        )
    except AuthKitRefused as refused:
        logger.warning(
            "AuthKit refused the sign-in (%s): %s", refused.code, refused.message
        )
        raise SignInError("refused") from refused
    except AuthKitUnavailable as unavailable:
        logger.error("AuthKit sign-in could not finish: %s", unavailable.message)
        raise SignInError("unavailable") from unavailable
    if signed_in.impersonated:
        logger.warning(
            "Refused a WorkOS impersonation of user %s: Switch does not accept "
            "impersonated sign-ins",
            signed_in.user_id,
        )
        raise SignInError("impersonation")
    return (
        Identity(
            iss=WORKOS_IDENTITY_ISSUER,
            sub=signed_in.user_id,
            email=signed_in.email,
            email_verified=signed_in.email_verified,
            name=signed_in.name or signed_in.email.split("@")[0],
            match_legacy=False,
            provider_session=ProviderSession(
                session_id=signed_in.session_id,
                refresh_token=signed_in.refresh_token,
            ),
        ),
        pending,
    )
