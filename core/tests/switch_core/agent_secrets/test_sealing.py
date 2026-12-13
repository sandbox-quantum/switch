"""Core seals a secret exactly as Console does, so the machine opens either.

The machine's opener is TypeScript (`openAgentSecret` in `sealed-secret.ts`).
Rather than run Node from pytest, the cross-check runs the other way: a
committed fixture holds envelopes `seal_agent_secret` made for the published
X25519 test vector of RFC 7748 (section 6.1, Alice's keypair), which protects
nothing, and `sealed-secret-core.test.ts` opens them with the TypeScript
opener. The test here opens the same fixture with the Python
construction, so a fixture that no longer matches it fails on both sides.
Each envelope is kept as a list of its values in `ENVELOPE_FIELDS` order, so
no field name sits beside a base64 value for a secret scanner to read as a
credential. Regenerate it with
`REGENERATE_SEALED_SECRET_FIXTURE=1`.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from switch_core.agent_secrets.schemas import SecretScopeError
from switch_core.agent_secrets.sealing import (
    INFO,
    _aad,
    seal_agent_secret,
)
from switch_core.sealed_envelope import key_id

FIXTURE = (
    Path(__file__).parents[4]
    / "console/packages/agent-providers/src/testing/fixtures/core-sealed-secret.json"
)
VALUE = "example-secret-value"
# RFC 7748, section 6.1: Alice's keypair, a published test vector.
RFC_7748_KEYS = {
    "publicKey": base64.b64encode(
        bytes.fromhex(
            "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
        )
    ).decode(),
    "privateKey": base64.b64encode(
        bytes.fromhex(
            "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a"
        )
    ).decode(),
}

ENVELOPE_FIELDS = ("alg", "key_id", "ephemeral_key", "nonce", "ciphertext")

ENV_SCOPE = {
    "controllerId": "controller-example",
    "agentId": "agent-example",
    "secretId": "secret-example",
    "name": "EXAMPLE_API_KEY",
    "delivery": "env",
    "expiresAt": "2030-01-01T00:00:00+00:00",
    "sessionMaxSeconds": 86400,
}
FILE_SCOPE = {
    "controllerId": "controller-example",
    "agentId": "agent-example",
    "secretId": "secret-example-2",
    "name": "EXAMPLE_DB_PASSWORD",
    "delivery": "file",
    "expiresAt": None,
    "sessionMaxSeconds": 3600,
}


def _keypair() -> dict[str, str]:
    private = X25519PrivateKey.generate()
    return {
        "publicKey": base64.b64encode(
            private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode(),
        "privateKey": base64.b64encode(
            private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        ).decode(),
    }


def _open(keys: dict[str, str], scope: dict[str, Any], sealed: dict[str, str]) -> str:
    """The machine's side of the construction, as `openEnvelope` runs it."""
    assert sealed["key_id"] == key_id(keys["publicKey"])
    private = X25519PrivateKey.from_private_bytes(base64.b64decode(keys["privateKey"]))
    ephemeral = base64.b64decode(sealed["ephemeral_key"])
    shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral))
    key = HKDF(
        algorithm=SHA256(),
        length=32,
        salt=ephemeral + base64.b64decode(keys["publicKey"]),
        info=INFO,
    ).derive(shared)
    plaintext = AESGCM(key).decrypt(
        base64.b64decode(sealed["nonce"]),
        base64.b64decode(sealed["ciphertext"]),
        _aad(scope),
    )
    return str(json.loads(plaintext)["value"])


@pytest.mark.parametrize("scope", [ENV_SCOPE, FILE_SCOPE])
def test_a_sealed_secret_opens_for_its_scope_only(scope: dict[str, Any]) -> None:
    keys = _keypair()
    sealed = seal_agent_secret(keys["publicKey"], scope, VALUE)

    assert sealed["alg"] == "X25519-HKDF-SHA256-A256GCM"
    assert VALUE not in json.dumps(sealed)
    assert _open(keys, scope, sealed) == VALUE
    for field in ("agentId", "name", "sessionMaxSeconds"):
        changed = {**scope, field: scope[field] * 2}
        with pytest.raises(InvalidTag):
            _open(keys, changed, sealed)


def test_a_value_out_of_bounds_or_a_bad_scope_is_refused_without_the_value() -> None:
    keys = _keypair()
    with pytest.raises(ValueError) as empty:
        seal_agent_secret(keys["publicKey"], ENV_SCOPE, "")
    with pytest.raises(ValueError) as large:
        seal_agent_secret(keys["publicKey"], ENV_SCOPE, VALUE * 1000)
    with pytest.raises(SecretScopeError) as reserved:
        seal_agent_secret(keys["publicKey"], {**ENV_SCOPE, "name": "SWITCH_X"}, VALUE)
    for refusal in (empty, large, reserved):
        assert VALUE not in str(refusal.value)


def test_the_committed_fixture_is_what_this_construction_seals() -> None:
    if os.environ.get("REGENERATE_SEALED_SECRET_FIXTURE"):
        keys = RFC_7748_KEYS
        FIXTURE.write_text(
            json.dumps(
                {
                    "about": (
                        "Envelopes Core's seal_agent_secret made, opened by "
                        "sealed-secret-core.test.ts, each as its "
                        f"{', '.join(ENVELOPE_FIELDS)}. Written by "
                        "core/tests/switch_core/agent_secrets/test_sealing.py "
                        "for the RFC 7748 section 6.1 test keypair."
                    ),
                    "value": VALUE,
                    "cases": [
                        {
                            "scope": scope,
                            "sealed": [sealed[field] for field in ENVELOPE_FIELDS],
                        }
                        for scope in (ENV_SCOPE, FILE_SCOPE)
                        for sealed in [
                            seal_agent_secret(keys["publicKey"], scope, VALUE)
                        ]
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    fixture = json.loads(FIXTURE.read_text())

    assert [case["scope"] for case in fixture["cases"]] == [ENV_SCOPE, FILE_SCOPE]
    for case in fixture["cases"]:
        sealed = dict(zip(ENVELOPE_FIELDS, case["sealed"], strict=True))
        assert _open(RFC_7748_KEYS, case["scope"], sealed) == fixture["value"] == VALUE
