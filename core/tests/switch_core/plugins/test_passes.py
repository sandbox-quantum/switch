"""The pass and change-notice formats a plugin implements on its own side.

Each is checked against the format written out by hand here, not only
against Switch's own signer, so a change to the signer that a plugin would
not follow fails here."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.plugins.notices import (
    SKEW_SECONDS,
    NoticeUnauthenticated,
    check_notice,
    notice_signature,
)
from switch_core.plugins.passes import (
    PassClaims,
    PassInvalid,
    sign_pass,
    verify_pass,
)

SECRET = "a-plugin-secret-for-tests"
NOW = 1_800_000_000


def _claims(**overrides: object) -> PassClaims:
    fields: dict[str, object] = {
        "plugin": "plugin-1",
        "plugin_slug": "store",
        "tenant": "tenant-1",
        "room": "room-1",
        "item": "item-1",
        "ref": "ref-1",
        "type": "design",
        "access": "read",
        "sub": "user-1",
        "sub_kind": "user",
        "iat": NOW,
        "exp": NOW + 300,
        **overrides,
    }
    return PassClaims(**fields)  # type: ignore[arg-type]


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_a_pass_is_the_documented_format() -> None:
    token = sign_pass(SECRET, _claims())

    version, payload, signature = token.split(".")
    assert version == "v1"
    assert "=" not in payload and "=" not in signature
    raw = _unb64(payload)
    assert raw == json.dumps(json.loads(raw), separators=(",", ":")).encode()
    assert json.loads(raw) == {
        "v": 1,
        "plugin": "plugin-1",
        "plugin_slug": "store",
        "tenant": "tenant-1",
        "room": "room-1",
        "item": "item-1",
        "ref": "ref-1",
        "type": "design",
        "access": "read",
        "sub": "user-1",
        "sub_kind": "user",
        "iat": NOW,
        "exp": NOW + 300,
    }
    expected = hmac.new(
        SECRET.encode(), f"v1.{payload}".encode(), hashlib.sha256
    ).digest()
    assert _unb64(signature) == expected


@given(
    sub=st.text(min_size=1, max_size=40),
    ref=st.text(min_size=1, max_size=40),
    access=st.sampled_from(["read", "write"]),
    sub_kind=st.sampled_from(["user", "agent"]),
)
def test_a_pass_verifies_back_to_what_was_signed(
    sub: str, ref: str, access: str, sub_kind: str
) -> None:
    claims = _claims(sub=sub, ref=ref, access=access, sub_kind=sub_kind)
    assert verify_pass(SECRET, sign_pass(SECRET, claims), NOW) == claims


def test_a_pass_signed_with_another_secret_is_refused() -> None:
    with pytest.raises(PassInvalid, match="not signed"):
        verify_pass(SECRET, sign_pass("another-secret", _claims()), NOW)


def test_a_pass_whose_payload_was_changed_is_refused() -> None:
    version, _, signature = sign_pass(SECRET, _claims()).split(".")
    forged = base64.urlsafe_b64encode(
        json.dumps({"v": 1, **_claims(access="write").__dict__}).encode()
    ).rstrip(b"=")
    with pytest.raises(PassInvalid, match="not signed"):
        verify_pass(SECRET, f"{version}.{forged.decode()}.{signature}", NOW)


def test_an_expired_pass_is_refused() -> None:
    token = sign_pass(SECRET, _claims())
    assert verify_pass(SECRET, token, NOW + 299).item == "item-1"
    with pytest.raises(PassInvalid, match="expired"):
        verify_pass(SECRET, token, NOW + 300)


@pytest.mark.parametrize("token", ["", "v1.abc", "v2.a.b", "v1.!!.??"])
def test_something_that_is_not_a_pass_is_refused(token: str) -> None:
    with pytest.raises(PassInvalid):
        verify_pass(SECRET, token, NOW)


def test_a_notice_signature_is_the_documented_format() -> None:
    body = b'{"item":"i","revision":2}'
    expected = hmac.new(
        SECRET.encode(), f"{NOW}.".encode() + body, hashlib.sha256
    ).hexdigest()
    assert notice_signature(SECRET, str(NOW), body) == f"v1={expected}"
    check_notice(SECRET, str(NOW), f"v1={expected}", body, now=NOW)


def test_a_notice_with_another_body_or_secret_is_refused() -> None:
    body = b'{"item":"i","revision":2}'
    signature = notice_signature(SECRET, str(NOW), body)
    with pytest.raises(NoticeUnauthenticated):
        check_notice(SECRET, str(NOW), signature, body + b" ", now=NOW)
    with pytest.raises(NoticeUnauthenticated):
        check_notice("another", str(NOW), signature, body, now=NOW)


@pytest.mark.parametrize("offset", [SKEW_SECONDS + 1, -(SKEW_SECONDS + 1)])
def test_a_notice_too_far_from_the_clock_is_refused(offset: int) -> None:
    body = b"{}"
    sent = str(NOW + offset)
    with pytest.raises(NoticeUnauthenticated, match="seconds"):
        check_notice(SECRET, sent, notice_signature(SECRET, sent, body), body, NOW)


def test_a_notice_at_the_edge_of_the_window_is_taken() -> None:
    body = b"{}"
    sent = str(NOW - SKEW_SECONDS)
    check_notice(SECRET, sent, notice_signature(SECRET, sent, body), body, NOW)
