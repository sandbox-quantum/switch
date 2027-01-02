"""Passes: Switch vouching to a plugin for who may do what to one item.

A plugin has no accounts. Whoever opens an item gets a pass from Switch and
hands it to the plugin, which checks it with the secret the two share. The
format is fixed, because each plugin implements the check on its own:

    pass    = "v1." + b64url(payload) + "." + b64url(signature)
    payload = compact UTF-8 JSON:
              {"v": 1, "plugin", "plugin_slug", "tenant", "room", "item",
               "ref", "type", "access", "sub", "sub_kind": "user" | "agent",
               "iat", "exp"}
    signature = HMAC-SHA256(key = the shared secret as UTF-8,
                            message = "v1." + b64url(payload))

base64url without padding; `iat` and `exp` are Unix seconds, `exp` is `iat`
plus `PASS_SECONDS`. `plugin` is the plugin's id, `plugin_slug` its slug,
which a service installed under one slug in several workspaces can check,
being the same in each.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from typing import Literal

PASS_VERSION = "v1"
PASS_SECONDS = 300

SubjectKind = Literal["user", "agent"]


class PassInvalid(ValueError):
    """A pass that is malformed, not signed with the secret, or expired."""


@dataclass(frozen=True)
class PassClaims:
    plugin: str
    plugin_slug: str
    tenant: str
    room: str
    item: str
    ref: str
    type: str
    access: str
    sub: str
    sub_kind: SubjectKind
    iat: int
    exp: int


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(secret: str, signed: str) -> bytes:
    return hmac.new(secret.encode(), signed.encode("ascii"), hashlib.sha256).digest()


def sign_pass(secret: str, claims: PassClaims) -> str:
    payload = json.dumps(
        {"v": 1, **asdict(claims)}, separators=(",", ":"), ensure_ascii=False
    ).encode()
    signed = f"{PASS_VERSION}.{b64url(payload)}"
    return f"{signed}.{b64url(_signature(secret, signed))}"


def verify_pass(secret: str, token: str, now: int) -> PassClaims:
    """The claims of `token`, when it is signed with `secret` and has not
    expired at `now`. Raises `PassInvalid` otherwise."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != PASS_VERSION:
        raise PassInvalid("Not a v1 pass.")
    signed = f"{parts[0]}.{parts[1]}"
    try:
        signature = unb64url(parts[2])
        payload = json.loads(unb64url(parts[1]))
    except (binascii.Error, ValueError) as error:
        raise PassInvalid("The pass is not base64url JSON.") from error
    if not hmac.compare_digest(signature, _signature(secret, signed)):
        raise PassInvalid("The pass is not signed with this plugin's secret.")
    if not isinstance(payload, dict) or payload.pop("v", None) != 1:
        raise PassInvalid("The pass is not version 1.")
    try:
        claims = PassClaims(**payload)
    except TypeError as error:
        raise PassInvalid("The pass does not carry the v1 claims.") from error
    if claims.exp <= now:
        raise PassInvalid("The pass has expired.")
    return claims
