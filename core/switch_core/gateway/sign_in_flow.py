"""What every sign-in through an identity provider carries and answers,
whichever provider it is: the generic OIDC client (`oidc_routes.py`) or WorkOS
AuthKit (`authkit_sign_in.py`)."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field


class SignInError(Exception):
    """A sign-in that did not finish, and why, as the dashboard's sign-in page
    names it (`?sign_in_error=`): `cancelled`, `refused`, `expired`,
    `email_unverified`, `account_conflict`, `email_unconfirmed_link`,
    `signup_refused`,
    `impersonation`, `unavailable` or `misconfigured`. Logged where raised."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Pending:
    """What a sign-in carries across the identity provider's round trip: a
    hand-back to an app on this computer, and where to land."""

    handoff: dict[str, str] | None
    next: str | None


@dataclass(frozen=True)
class ProviderSession:
    """The WorkOS AuthKit session a sign-in stands on: its id, and the
    refresh token that renews it (a credential, kept encrypted)."""

    session_id: str
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class Identity:
    """Who the identity provider says signed in."""

    iss: str
    sub: str
    email: str
    email_verified: bool
    name: str
    # The generic client's identities from before issuers were tracked are
    # matched on their subject alone; AuthKit's never are.
    match_legacy: bool
    # The provider session the sign-in stands on (WorkOS AuthKit only).
    provider_session: ProviderSession | None
    # The WorkOS organization the sign-in was for, the one an invitation was
    # to or the person picked on AuthKit's page (WorkOS AuthKit only).
    workos_organization_id: str | None
    # The Switch account id the provider's user carried (WorkOS AuthKit only).
    switch_user_id: str | None


def challenge_of(verifier: str) -> str:
    """PKCE's S256 challenge for `verifier`."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
