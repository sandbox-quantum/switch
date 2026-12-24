"""Provider logins sealed to a controller's own key, under the envelope in
`switch_core/sealed_envelope.py`."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from switch_core.sealed_envelope import SealedLogin, _decoded

PUBLIC_KEY_ALG = "X25519"


class PublicKey(BaseModel):
    """The key a controller's provider logins are sealed to."""

    model_config = ConfigDict(extra="forbid")

    alg: Literal["X25519"]
    key: str

    @field_validator("key")
    @classmethod
    def _is_a_key(cls, value: str) -> str:
        if len(_decoded(value, "key")) != 32:
            raise ValueError("an X25519 public key is 32 bytes")
        return value


class PutSealedLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sealed: SealedLogin


class ReplaceSealedLoginRequest(BaseModel):
    """A login the controller renewed itself, sealed to its own key, in place
    of the revision it came from."""

    model_config = ConfigDict(extra="forbid")

    sealed: SealedLogin
    replaces: int
