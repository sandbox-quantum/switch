"""Passes Switch signs, and the store's own view tokens.

A pass is `v1.<payload>.<signature>`: the payload is base64url JSON (no
padding) naming the plug-in, workspace, room, item, its type and `ref` (the
store's own id for it), the access granted, who it is for, and when it was
issued and expires. The signature is base64url HMAC-SHA256 of `v1.<payload>`
with the plug-in's shared secret. Switch decides who may have one; the store
only checks it.

A view token is the store's own: `vt1.<payload>.<signature>`, signed with a
key derived from the same secret, so nothing Switch signs can pass for one
and no view token can pass for a pass. It names one item and one version and
grants reading it only.
"""

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Literal

Access = Literal["read", "write"]

PASS_PREFIX = "v1"
VIEW_PREFIX = "vt1"


class PassRefused(Exception):
    """A pass or view token that does not grant what was asked; the message says why."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(key: bytes, signed: str) -> str:
    return _b64(hmac.new(key, signed.encode(), hashlib.sha256).digest())


def _open(token: str, prefix: str, key: bytes) -> dict[str, object]:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != prefix:
        raise PassRefused("This is not a pass Switch issued for this store.")
    signed = f"{parts[0]}.{parts[1]}"
    if not hmac.compare_digest(_sign(key, signed), parts[2]):
        raise PassRefused("The pass's signature does not match.")
    try:
        payload = json.loads(_unb64(parts[1]))
    except ValueError as exc:
        raise PassRefused("The pass is not readable.") from exc
    if not isinstance(payload, dict):
        raise PassRefused("The pass is not readable.")
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp <= int(time.time()):
        raise PassRefused("The pass has expired. Ask Switch for a new one.")
    return payload


@dataclass(frozen=True)
class Pass:
    room: str
    item: str
    ref: str
    type: str
    access: Access
    sub: str
    sub_kind: str
    exp: int


def verify_pass(
    token: str, *, secret: bytes, plugin_id: str | None, plugin_slug: str | None
) -> Pass:
    """A pass Switch signed for this store: one naming its registration's id,
    or, for a store declared in Switch's configuration, its slug."""
    payload = _open(token, PASS_PREFIX, secret)
    ours = (
        payload.get("plugin") == plugin_id
        if plugin_id is not None
        else payload.get("plugin_slug") == plugin_slug
    )
    if payload.get("v") != 1 or not ours:
        raise PassRefused("The pass is for another plug-in.")
    access = payload.get("access")
    if access not in ("read", "write"):
        raise PassRefused("The pass grants no access this store knows.")
    fields = {
        name: payload.get(name)
        for name in ("room", "item", "ref", "type", "sub", "sub_kind")
    }
    for name, value in fields.items():
        if not isinstance(value, str) or not value:
            raise PassRefused(f"The pass has no {name}.")
    return Pass(
        room=str(fields["room"]),
        item=str(fields["item"]),
        ref=str(fields["ref"]),
        type=str(fields["type"]),
        access=access,
        sub=str(fields["sub"]),
        sub_kind=str(fields["sub_kind"]),
        exp=int(payload["exp"]),  # type: ignore[call-overload]
    )


def _view_key(secret: bytes) -> bytes:
    return hmac.new(secret, b"design-store view tokens", hashlib.sha256).digest()


@dataclass(frozen=True)
class ViewGrant:
    ref: str
    version: int


def issue_view_token(secret: bytes, grant: ViewGrant, ttl_s: int) -> str:
    payload = {
        "ref": grant.ref,
        "version": grant.version,
        "exp": int(time.time()) + ttl_s,
    }
    body = f"{VIEW_PREFIX}.{_b64(json.dumps(payload, separators=(',', ':')).encode())}"
    return f"{body}.{_sign(_view_key(secret), body)}"


def verify_view_token(token: str, secret: bytes) -> ViewGrant:
    payload = _open(token, VIEW_PREFIX, _view_key(secret))
    ref, version = payload.get("ref"), payload.get("version")
    if not isinstance(ref, str) or not isinstance(version, int):
        raise PassRefused("The view address is not readable.")
    return ViewGrant(ref=ref, version=version)
