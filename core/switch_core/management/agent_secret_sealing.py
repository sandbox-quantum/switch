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

from switch_core.management.agent_secrets import validate_scope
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
# Must match MAX_SECRET_VALUE_BYTES in sealed-secret.ts.
MAX_SECRET_VALUE_BYTES = 16384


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
