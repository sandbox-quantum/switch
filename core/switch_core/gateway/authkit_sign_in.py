"""Signing in through WorkOS AuthKit: its own sign-in, PKCE on the server,
started from and finished at the routes in `oidc_routes.py`."""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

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
from switch_core.keys import Keyring
from switch_core.workos_authkit import (
    DIRECT_PROVIDERS,
    AuthKit,
    AuthKitError,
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
    # Names only: which of these WorkOS sends, after an invitation say, is
    # what decides whether a sign-in can skip AuthKit's organization chooser.
    logger.info(
        "Sign-in started with %s from WorkOS",
        ", ".join(sorted(found)) or "nothing",
    )
    return found


async def with_invited_organization(
    request: Request, forwarded: dict[str, str]
) -> dict[str, str]:
    """`forwarded`, naming the organization its invitation is to when WorkOS
    sent the invitation alone: AuthKit then signs the person in to that
    organization rather than asking which of theirs to continue with.

    An invitation that can't be read leaves `forwarded` as it is, logged:
    AuthKit still accepts it, and asks the person to choose."""
    token = forwarded.get("invitation_token")
    if token is None or "organization_id" in forwarded:
        return forwarded
    try:
        organization_id = await authkit_of(request).invitation_organization(token)
    except AuthKitError as error:
        logger.warning(
            "Could not read which organization a WorkOS invitation is to, so "
            "AuthKit asks the person to choose one: %s",
            error.message,
        )
        return forwarded
    if organization_id is None:
        return forwarded
    return {**forwarded, "organization_id": organization_id}


def authorize_provider(value: str | None) -> str:
    """The provider AuthKit's authorize endpoint is sent to: its own page
    (`authkit`) when the sign-in names none, else the identity provider it
    names, which must be one of `DIRECT_PROVIDERS`."""
    if value is None:
        return "authkit"
    if value not in DIRECT_PROVIDERS:
        raise HTTPException(
            status_code=400, detail=f"Unknown AuthKit provider: {value[:64]}"
        )
    return value


# AuthKit's own sign-in, PKCE on the server. Each sign-in under way is kept in
# the login cookie under its state, so two in one browser do not overwrite
# each other; at most `_PENDING_LIMIT`, so the cookie stays small. A state
# that comes back unknown (the cookie expired during a long password reset,
# say) restarts the sign-in once; the restart's state is marked, so a cookie
# that never comes back cannot loop with AuthKit's silent sign-in.
#
# A sign-in Switch Console started carries its hand-back in the state as well,
# sealed with the server's key, because the cookie can be gone by the time
# AuthKit sends the browser back: a new account's sign-up outlasts it, or a
# newer sign-in pushed it out. Such a sign-in restarts still handed back to
# Console, and one that cannot finish is still sent back to Console to say
# why, rather than signing the browser in on the web while Console waits.

_AUTHKIT_SESSION_KEY = "authkit_sign_ins"
_PENDING_LIMIT = 2
_PENDING_TTL_SECONDS = 600
_RESTARTED = "r."
_SEALED = "h."
# How long a sealed hand-back is honoured: as long as Console waits for one.
_SEALED_TTL_SECONDS = 3600


def authkit_of(request: Request) -> AuthKit:
    found = getattr(request.app.state, "authkit", None)
    if not isinstance(found, AuthKit):
        raise RuntimeError(
            "GATEWAY_SIGN_IN_PROVIDER=workos, but no AuthKit client is set up"
        )
    return found


def _new_state(keyring: Keyring, handoff: dict[str, str] | None, now: int) -> str:
    if handoff is None:
        return secrets.token_urlsafe(24)
    return _SEALED + keyring.encrypt(
        json.dumps({"handoff": handoff, "at": now}, separators=(",", ":"))
    )


def _unsealed_handoff(keyring: Keyring, state: str) -> dict[str, str] | None:
    """The hand-back to Switch Console sealed in `state`, or None for a state
    that carries none, or one too old to honour."""
    sealed = state.removeprefix(_RESTARTED)
    if not sealed.startswith(_SEALED):
        return None
    try:
        opened = json.loads(keyring.decrypt(sealed.removeprefix(_SEALED)))
    except ValueError as exc:
        logger.warning(
            "AuthKit sign-in came back with a sealed state this server cannot "
            "open, so it is not handed back to Switch Console: %s",
            exc,
        )
        return None
    at = opened.get("at") if isinstance(opened, dict) else None
    handoff = opened.get("handoff") if isinstance(opened, dict) else None
    if (
        not isinstance(at, int)
        or not isinstance(handoff, dict)
        or not all(isinstance(v, str) for v in handoff.values())
    ):
        logger.warning(
            "AuthKit sign-in came back with a sealed state of the wrong shape, "
            "so it is not handed back to Switch Console"
        )
        return None
    if at <= int(time.time()) - _SEALED_TTL_SECONDS:
        return None
    return handoff


def authkit_login(
    request: Request,
    redirect_uri: str,
    pending: Pending,
    forwarded: dict[str, str],
    keyring: Keyring,
    *,
    provider: str,
    restarted: bool,
) -> RedirectResponse:
    now = int(time.time())
    state = (_RESTARTED if restarted else "") + _new_state(
        keyring, pending.handoff, now
    )
    verifier = secrets.token_urlsafe(48)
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
        url=authkit_of(request).authorize_url(
            redirect_uri=redirect_uri,
            state=state,
            challenge=challenge_of(verifier),
            provider=provider,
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


@dataclass(frozen=True)
class KeptSignIn:
    """An AuthKit sign-in coming back, as far as this browser and its state
    tell: where it was going (`pending`), and the verifier that finishes it,
    or None when the browser no longer keeps it, or has kept it too long, and
    it starts again."""

    state: str
    pending: Pending
    verifier: str | None


def take_authkit_sign_in(request: Request, keyring: Keyring) -> KeptSignIn:
    """The sign-in the state AuthKit came back with names, taken out of the
    login cookie so it cannot be finished twice."""
    state = request.query_params.get("state") or ""
    sign_ins = dict(request.session.get(_AUTHKIT_SESSION_KEY) or {})
    kept = sign_ins.pop(state, None)
    request.session[_AUTHKIT_SESSION_KEY] = sign_ins
    if not isinstance(kept, dict):
        return KeptSignIn(
            state, Pending(_unsealed_handoff(keyring, state), None), verifier=None
        )
    fresh = int(kept.get("at", 0)) > int(time.time()) - _PENDING_TTL_SECONDS
    return KeptSignIn(
        state,
        Pending(kept.get("handoff"), kept.get("next")),
        verifier=str(kept["verifier"]) if fresh else None,
    )


def _restart_url(request: Request, pending: Pending) -> str:
    """The sign-in started again, still going where it was: handed back to
    Switch Console, or to its place on the dashboard, when that is known."""
    query = {"restart": "1"}
    if pending.handoff is not None:
        query.update(
            (key, pending.handoff[key]) for key in ("return_to", "state", "challenge")
        )
    if pending.next is not None:
        query["next"] = pending.next
    return f"{request.url_for('oidc_login').path}?{urlencode(query)}"


async def authkit_identity(
    request: Request, kept: KeptSignIn
) -> Identity | RedirectResponse:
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
    if kept.verifier is None:
        if kept.state.startswith(_RESTARTED):
            logger.warning(
                "AuthKit sign-in came back twice with a state this browser did "
                "not keep; is the login cookie being dropped (a proxy rewriting "
                "the Host header, or a Secure cookie over http)?"
            )
            raise SignInError("expired")
        return RedirectResponse(
            url=_restart_url(request, kept.pending), status_code=303
        )
    try:
        signed_in = await authkit_of(request).authenticate(
            code=code,
            verifier=kept.verifier,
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
    return Identity(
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
        workos_organization_id=signed_in.organization_id,
        switch_user_id=signed_in.switch_user_id,
    )


async def record_switch_user_id(
    authkit: AuthKit, workos_user_id: str, switch_user_id: str
) -> None:
    """Write the account a sign-in signed in to onto its WorkOS user, so a
    person looked up in WorkOS is found in switch-core's logs. Run after the
    sign-in has answered: a write WorkOS refuses is logged and tried again at
    their next sign-in."""
    try:
        await authkit.record_switch_user_id(workos_user_id, switch_user_id)
    except AuthKitError as error:
        logger.warning(
            "Could not write Switch user %s onto WorkOS user %s: %s",
            switch_user_id,
            workos_user_id,
            error.message,
        )
        return
    logger.info(
        "Wrote Switch user %s onto WorkOS user %s", switch_user_id, workos_user_id
    )
