"""The cost every password hash is made with.

The suite hashes at bcrypt's lowest cost (`tests/conftest.py`), so this is the
one place production's own is checked."""

from __future__ import annotations

import bcrypt
import pytest

from switch_core.gateway.auth import hash_password


def test_a_password_is_hashed_at_cost_12(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bcrypt, "gensalt", bcrypt.gensalt.__wrapped__)

    assert hash_password("correct horse").startswith("$2b$12$")
