"""Sealing a secret's value on Core, for a value typed where Console is not.

Console seals a secret on the owner's device (`sealAgentSecret` in
`@switch-console/agent-providers`, `sealed-secret.ts`), and that stays the
stronger path. A chat platform's modal hands Core the value instead, so Core
seals it at once to the agent's machine's enrolled key, byte-compatible with
that function, and keeps only the envelope. The value lives in memory for the
one call and is never logged or stored. The construction is
`management/sealed_logins.py`'s, with the HKDF info and AAD of a secret.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.models import Agent, AgentSecret, User
from switch_core.gateway.agent_secrets import give_secret, sealing_machine
from switch_core.management.agent_secrets import (
    Delivery,
    SealedSecret,
    validate_scope,
)
from switch_core.management.sealed_logins import SEALED_LOGIN_ALG, _decoded, key_id

INFO = b"switch agent secret v1"
AAD_LABEL = "switch-agent-secret-v1"
AAD_FIELDS = (
    "controllerId",
    "agentId",
    "secretId",
    "name",
    "delivery",
    "expiresAt",
    "sessionMaxSeconds",
    "url",
    "headerName",
    "headerTemplate",
)
# Must match MAX_SECRET_VALUE_BYTES and DEFAULT_SECRET_SESSION_MAX_SECONDS in sealed-secret.ts.
MAX_SECRET_VALUE_BYTES = 16384
DEFAULT_SESSION_MAX_SECONDS = 24 * 60 * 60


class HiddenSettings(BaseModel):
    """Where a hidden secret goes: as `url`, `headerName` and `headerTemplate`
    in `sealed-secret.ts`'s scope."""

    model_config = ConfigDict(extra="forbid")

    url: str
    header_name: str
    header_template: str


def _aad(scope: dict[str, Any]) -> bytes:
    fields = [
        "" if scope.get(field) is None else str(scope[field]) for field in AAD_FIELDS
    ]
    return "\n".join([AAD_LABEL, *fields]).encode()


def seal_agent_secret(
    public_key_b64: str, scope: dict[str, Any], value: str
) -> dict[str, str]:
    """`value` sealed to the machine key `public_key_b64` for `scope`, as
    `sealAgentSecret` seals it. Raises `SecretScopeError` for a scope a
    secret cannot be sealed for, and `ValueError` for a value out of bounds;
    neither message holds the value."""
    validate_scope(scope)
    size = len(value.encode("utf-8", errors="strict"))
    if not 1 <= size <= MAX_SECRET_VALUE_BYTES:
        raise ValueError(
            f"A secret's value must be 1 to {MAX_SECRET_VALUE_BYTES} bytes of UTF-8."
        )
    machine_public = _decoded(public_key_b64, "public key")
    if len(machine_public) != 32:
        raise ValueError("An X25519 public key is 32 bytes.")
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw
    )
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(machine_public))
    key = HKDF(
        algorithm=SHA256(), length=32, salt=ephemeral_public + machine_public, info=INFO
    ).derive(shared)
    nonce = os.urandom(12)
    plaintext = json.dumps({"value": value}, ensure_ascii=False, separators=(",", ":"))
    ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode(), _aad(scope))
    return {
        "alg": SEALED_LOGIN_ALG,
        "key_id": key_id(public_key_b64),
        "ephemeral_key": base64.b64encode(ephemeral_public).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "ciphertext": base64.b64encode(ciphertext).decode(),
    }


async def grant_from_value(
    session: AsyncSession,
    client_lifecycle: ClientLifecycleService,
    *,
    owner: User,
    agent: Agent,
    secret: AgentSecret,
    delivery: Delivery,
    hidden_settings: HiddenSettings | None,
    value: str,
) -> dict[str, Any]:
    """Give `owner`'s `secret` to their `agent` from its value, sealed here
    to the key of the machine that runs the agent now, for the scope Console
    would build: that machine, the stored expiry as Core writes it, and
    Console's default session limit. Commits, answers the agent's waiting
    request for it, and returns what `put_secret_grant` does. Raises
    `HTTPException` with the reason the grant is refused, as that route does.
    The caller has checked that `owner` owns `agent` and `secret`."""
    controller = await sealing_machine(session, agent, owner)
    assert controller.public_key is not None
    scope: dict[str, Any] = {
        "controllerId": controller.id,
        "agentId": agent.id,
        "secretId": secret.id,
        "name": secret.name,
        "delivery": delivery,
        "expiresAt": None
        if secret.expires_at is None
        else secret.expires_at.isoformat(),
        "sessionMaxSeconds": DEFAULT_SESSION_MAX_SECONDS,
    }
    if delivery == "hidden":
        if hidden_settings is None:
            raise HTTPException(
                status_code=422,
                detail="A hidden secret needs its MCP server and header.",
            )
        scope |= {
            "url": hidden_settings.url,
            "headerName": hidden_settings.header_name,
            "headerTemplate": hidden_settings.header_template,
        }
    try:
        sealed = SealedSecret.model_validate(
            seal_agent_secret(controller.public_key["key"], scope, value)
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    return await give_secret(
        session,
        client_lifecycle,
        user=owner,
        secret=secret,
        agent=agent,
        controller=controller,
        delivery=delivery,
        scope=scope,
        sealed=sealed,
    )
