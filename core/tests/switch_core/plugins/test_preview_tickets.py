"""The ticket that opens a preview of a hosted plug-in's version: what it
carries, and that it opens that one version of that one plug-in of that one
workspace, until it expires, and only as this server signed it."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest

from switch_core.keys import Keyring, Purpose
from switch_core.plugins.passes import b64url, unb64url
from switch_core.plugins.preview_tickets import (
    PREVIEW_TICKET_SECONDS,
    TICKET_COOKIE,
    TICKET_PARAM,
    PreviewClaims,
    sign_preview_ticket,
    ticket_opens,
)
from switch_core.plugins.publishing import PublishClaims, sign_publish_pass

TENANT = "00000000-0000-0000-0000-000000000000"
KEYS = Keyring.parse("k2:" + "b" * 40 + ",k1:" + "a" * 40, legacy_secret=None)
EXPIRES = 2_000


def _claims(**given: Any) -> PreviewClaims:
    values: dict[str, Any] = {
        "tenant": TENANT,
        "slug": "studio",
        "version": 3,
        "exp": EXPIRES,
    }
    values.update(given)
    return PreviewClaims(**values)


def _opens(token: str, keyring: Keyring = KEYS, **asked: Any) -> bool:
    """Whether `token` opens version 3 of `studio` a second before `EXPIRES`,
    unless `asked` says another."""
    where: dict[str, Any] = {
        "tenant": TENANT,
        "slug": "studio",
        "version": 3,
        "now": EXPIRES - 1,
        **asked,
    }
    return ticket_opens(keyring, token, **where)


def _signed(payload: bytes, keyring: Keyring = KEYS, prefix: str = "pv1") -> str:
    """`payload` signed as this server signs a ticket's."""
    signed = f"{prefix}.{b64url(payload)}"
    signature = hmac.new(
        keyring.derive(Purpose.PLUGIN_PUBLISH_PASS),
        signed.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signed}.{b64url(signature)}"


def test_a_ticket_carries_its_claims_signed() -> None:
    token = sign_preview_ticket(KEYS, _claims())
    version, payload, signature = token.split(".")
    assert version == "pv1"
    assert json.loads(unb64url(payload)) == {
        "tenant": TENANT,
        "slug": "studio",
        "version": 3,
        "exp": EXPIRES,
    }
    assert len(unb64url(signature)) == 32
    # As the module says it is made, so another signer can be checked against it.
    assert token == _signed(unb64url(payload))
    assert (TICKET_PARAM, TICKET_COOKIE) == ("ticket", "switch_preview")
    assert PREVIEW_TICKET_SECONDS == 3600


def test_a_ticket_opens_its_version_until_it_expires() -> None:
    token = sign_preview_ticket(KEYS, _claims())
    assert _opens(token)
    assert _opens(token, now=0)
    assert not _opens(token, now=EXPIRES)
    assert not _opens(token, now=EXPIRES + 1)


@pytest.mark.parametrize(
    "asked",
    [
        {"tenant": "11111111-1111-1111-1111-111111111111"},
        {"slug": "another"},
        {"slug": "studio2"},
        {"version": 2},
        {"version": 4},
        {"version": 33},
    ],
)
def test_a_ticket_opens_no_other_workspace_plugin_or_version(
    asked: dict[str, Any],
) -> None:
    assert not _opens(sign_preview_ticket(KEYS, _claims()), **asked)
    # And one signed for what is asked does open it.
    assert _opens(sign_preview_ticket(KEYS, _claims(**asked)), **asked)


def test_a_ticket_is_checked_against_this_servers_keys() -> None:
    token = sign_preview_ticket(KEYS, _claims())
    version, payload, signature = token.split(".")
    other = sign_preview_ticket(KEYS, _claims(version=4))
    later = sign_preview_ticket(KEYS, _claims(exp=EXPIRES + 3600))
    forgeries = [
        # Another ticket's claims under this one's signature, and the reverse.
        f"{version}.{other.split('.')[1]}.{signature}",
        f"{version}.{payload}.{other.split('.')[2]}",
        f"{version}.{later.split('.')[1]}.{signature}",
        f"pv2.{payload}.{signature}",
        f"pp1.{payload}.{signature}",
        f"{version}.{payload}",
        f"{version}.{payload}.",
        f"{version}.{payload}.{signature}.{signature}",
        f"{version}..{signature}",
        f"{version}.{payload}.not base64!",
        f"{version}.not base64!.{signature}",
        "pv1.e30.e30",
        "not a ticket",
        "",
    ]
    for forged in forgeries:
        assert not _opens(forged), forged
    assert not _opens(later, now=EXPIRES + 3600)
    elsewhere = Keyring.parse("k9:" + "z" * 40, legacy_secret=None)
    assert not _opens(token, elsewhere)
    assert not _opens(sign_preview_ticket(elsewhere, _claims()))


def test_a_ticket_signed_before_a_key_rotation_still_opens() -> None:
    before = Keyring.parse("k1:" + "a" * 40, legacy_secret=None)
    assert _opens(sign_preview_ticket(before, _claims()))
    # One signed with the key now current is not one the old server signed.
    assert not _opens(sign_preview_ticket(KEYS, _claims()), before)


def test_a_publish_pass_is_no_ticket() -> None:
    """Both are signed with the same derived key; what is signed begins with
    which of them it is."""
    publish_pass = sign_publish_pass(
        KEYS,
        PublishClaims(
            tenant=TENANT,
            slug="studio",
            owner="ada",
            agent="builder-id",
            agent_name="builder",
            exp=EXPIRES,
        ),
    )
    assert not _opens(publish_pass)
    _, payload, signature = publish_pass.split(".")
    assert not _opens(f"pv1.{payload}.{signature}")


@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        b"[]",
        b"null",
        b"not json",
        b"\xff\xfe",
        json.dumps({"tenant": TENANT, "slug": "studio", "version": 3}).encode(),
        json.dumps(
            {"tenant": TENANT, "slug": "studio", "version": 3, "exp": EXPIRES, "x": 1}
        ).encode(),
        json.dumps(
            {"tenant": TENANT, "slug": "studio", "version": 3, "exp": None}
        ).encode(),
        json.dumps(
            {"tenant": TENANT, "slug": "studio", "version": 3, "exp": "9999"}
        ).encode(),
        json.dumps(
            {"tenant": TENANT, "slug": "studio", "version": "3", "exp": EXPIRES}
        ).encode(),
    ],
)
def test_a_signed_ticket_whose_claims_are_not_a_tickets_opens_nothing(
    payload: bytes,
) -> None:
    """Signed with the server's own key, so only the claims are wrong."""
    assert not _opens(_signed(payload))
