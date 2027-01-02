"""Tickets that open a preview of a hosted plug-in's version.

A version that is not live is shown only to an admin of its workspace
(`hosted.py`). An admin looking at versions in the dashboard is signed in
there, not on the apps address, where previews are served and where the
draft itself would be the page to sign in on. So the gateway's admin routes
answer each preview address with a ticket:

    ticket  = "pv1." + b64url(payload) + "." + b64url(signature)
    payload = compact UTF-8 JSON: {"tenant", "slug", "version", "exp"}
    signature = HMAC-SHA256(key = the server's key for publish passes,
                            message = "pv1." + b64url(payload))

It opens that one version of that one plug-in until `exp`
(`PREVIEW_TICKET_SECONDS` after it was made). Only the gateway's admin routes
hand one out: an agent is told a preview's address without one.
"""

from __future__ import annotations

import binascii
import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from switch_core.keys import Purpose
from switch_core.plugins.passes import b64url, unb64url

if TYPE_CHECKING:
    from switch_core.keys import Keyring

TICKET_VERSION = "pv1"
TICKET_PARAM = "ticket"
TICKET_COOKIE = "switch_preview"
PREVIEW_TICKET_SECONDS = 3600


@dataclass(frozen=True)
class PreviewClaims:
    tenant: str
    slug: str
    version: int
    exp: int


def _signature(key: bytes, signed: str) -> bytes:
    return hmac.new(key, signed.encode("ascii"), hashlib.sha256).digest()


def sign_preview_ticket(keyring: Keyring, claims: PreviewClaims) -> str:
    payload = json.dumps(asdict(claims), separators=(",", ":")).encode()
    signed = f"{TICKET_VERSION}.{b64url(payload)}"
    key = keyring.derive(Purpose.PLUGIN_PUBLISH_PASS)
    return f"{signed}.{b64url(_signature(key, signed))}"


def ticket_opens(
    keyring: Keyring, token: str, *, tenant: str, slug: str, version: int, now: int
) -> bool:
    """Whether `token` is a ticket this server signed for that version of
    that plug-in, not yet expired at `now`."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TICKET_VERSION:
        return False
    signed = f"{parts[0]}.{parts[1]}"
    try:
        signature = unb64url(parts[2])
        payload = json.loads(unb64url(parts[1]))
    except (binascii.Error, ValueError):
        return False
    if not any(
        hmac.compare_digest(signature, _signature(key, signed))
        for key in keyring.verification_keys(Purpose.PLUGIN_PUBLISH_PASS)
    ):
        return False
    try:
        claims = PreviewClaims(**payload)
    except TypeError:
        return False
    return (
        claims.tenant == tenant
        and claims.slug == slug
        and claims.version == version
        and isinstance(claims.exp, int)
        and claims.exp > now
    )
