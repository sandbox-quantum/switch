"""The flagged providers (`additional_agent_providers`) and a machine's logins,
end to end against Postgres.

With the flag off, nothing starts using a flagged provider on a machine: its
browser sign-in, a login given for it and a check of one are refused, as
Copilot's and Kiro's browser sign-ins were before they had one, and a
controller is told the providers the deployment offers so a Switch Cloud box
neither checks, reports nor runs a flagged one. With it on, each is as the
flagged providers' work made it.
"""

from __future__ import annotations

import base64
import os

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.providers.registry import agent_providers
from switch_core.sealed_envelope import key_id
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    cookies_for,
    enroll_console,
    status_report,
)

GA = ["claude", "codex", "opencode", "antigravity", "cursor"]
_CAN_SIGN_IN = ["provider.login.browser"]


def _b64(size: int) -> str:
    return base64.b64encode(os.urandom(size)).decode()


def _sealed(public_key: str) -> dict[str, str]:
    return {
        "alg": "X25519-HKDF-SHA256-A256GCM",
        "key_id": key_id(public_key),
        "ephemeral_key": _b64(32),
        "nonce": _b64(12),
        "ciphertext": _b64(80),
    }


async def _keyed(
    harness: Harness, client, features: list[str] = _CAN_SIGN_IN
) -> tuple[EnrolledController, str]:
    owner = await add_member(harness.session_factory, "ada")
    controller = await enroll_console(harness, client, owner)
    key = _b64(32)
    registered = await client.patch(
        f"/v1/management/controllers/{controller.controller_id}",
        json={"public_key": {"alg": "X25519", "key": key}},
        headers=controller.headers,
    )
    assert registered.status_code == 200, registered.text
    report = status_report(1)
    report["controller"]["features"] = features
    reported = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert reported.status_code == 200, reported.text
    return controller, key


def _path(controller: EnrolledController, provider: str, tail: str = "") -> str:
    return (
        f"/gateway/management/controllers/{controller.controller_id}"
        f"/provider-logins/{provider}{tail}"
    )


@pytest.mark.parametrize("flag", [False, True])
async def test_a_status_answer_names_the_providers_the_flags_offer(
    session_factory: async_sessionmaker[AsyncSession], flag: bool
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=flag)
    async with harness.client() as client:
        owner = await add_member(harness.session_factory, "ada")
        controller = await enroll_console(harness, client, owner)
        answer = await client.put(
            f"/v1/management/controllers/{controller.controller_id}/status",
            json=status_report(1),
            headers=controller.headers,
        )
        # The same report again changes nothing, and is answered the same.
        again = await client.put(
            f"/v1/management/controllers/{controller.controller_id}/status",
            json=status_report(2),
            headers=controller.headers,
        )
    assert answer.status_code == 200, answer.text
    expected = [p.id for p in agent_providers()] if flag else GA
    assert answer.json()["offered_providers"] == expected
    assert again.json()["offered_providers"] == expected


@pytest.mark.parametrize("provider", ["copilot", "kiro"])
async def test_with_the_flag_off_a_flagged_browser_sign_in_is_refused_as_before(
    session_factory: async_sessionmaker[AsyncSession], provider: str
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=False)
    async with harness.client() as client:
        controller, _ = await _keyed(harness, client)
        refused = await client.post(
            _path(controller, provider, "/browser"),
            cookies=cookies_for(controller.owner),
        )
        claude = await client.post(
            _path(controller, "claude", "/browser"),
            cookies=cookies_for(controller.owner),
        )
    assert refused.status_code == 422, refused.text
    # Main's words for a provider with no browser sign-in.
    assert "can't be signed in through a browser" in refused.text
    assert claude.status_code == 200, claude.text


@pytest.mark.parametrize("provider", ["copilot", "kiro"])
async def test_with_the_flag_on_a_flagged_browser_sign_in_starts(
    session_factory: async_sessionmaker[AsyncSession], provider: str
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=True)
    async with harness.client() as client:
        controller, _ = await _keyed(harness, client)
        started = await client.post(
            _path(controller, provider, "/browser"),
            cookies=cookies_for(controller.owner),
        )
    assert started.status_code == 200, started.text


_KIRO_CHOICE = [*_CAN_SIGN_IN, "provider.login.kiro_choice"]
_IDENTITY_CENTER = {
    "via": "identity-center",
    "start_url": "https://example-org.awsapps.com/start",
    "region": "eu-west-1",
}


async def test_a_kiro_sign_in_carries_the_account_chosen_to_a_controller_that_takes_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=True)
    async with harness.client() as client:
        controller, _ = await _keyed(harness, client, _KIRO_CHOICE)
        google = await client.post(
            _path(controller, "kiro", "/browser"),
            json={"kiro": {"via": "google"}},
            cookies=cookies_for(controller.owner),
        )
        idc = await client.post(
            _path(controller, "kiro", "/browser"),
            json={"kiro": _IDENTITY_CENTER},
            cookies=cookies_for(controller.owner),
        )
        plain = await client.post(
            _path(controller, "kiro", "/browser"), cookies=cookies_for(controller.owner)
        )
        operations = await client.get(
            "/gateway/management/operations",
            params={"controller_id": controller.controller_id},
            cookies=cookies_for(controller.owner),
        )
    for started in (google, idc, plain):
        assert started.status_code == 200, started.text
    assert google.json()["operation"]["params"]["kiro"] == {"via": "google"}
    assert idc.json()["operation"]["params"]["kiro"] == _IDENTITY_CENTER
    assert "kiro" not in plain.json()["operation"]["params"]
    # Each newer sign-in replaced the one before, whichever account it was for.
    states = {op["id"]: op["state"] for op in operations.json()}
    assert states[google.json()["operation"]["id"]] == "cancelled"
    assert states[idc.json()["operation"]["id"]] == "cancelled"
    assert states[plain.json()["operation"]["id"]] == "pending"


@pytest.mark.parametrize(
    "kiro",
    [
        {"via": "facebook"},
        {"via": "identity-center", "region": "eu-west-1"},
        {
            "via": "identity-center",
            "start_url": "http://example-org.awsapps.com/start",
            "region": "eu-west-1",
        },
        {**_IDENTITY_CENTER, "region": "eu-west-1; rm"},
        {"via": "google", "region": "eu-west-1"},
    ],
)
async def test_a_kiro_choice_it_cant_use_is_refused(
    session_factory: async_sessionmaker[AsyncSession], kiro: dict[str, str]
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=True)
    async with harness.client() as client:
        controller, _ = await _keyed(harness, client, _KIRO_CHOICE)
        refused = await client.post(
            _path(controller, "kiro", "/browser"),
            json={"kiro": kiro},
            cookies=cookies_for(controller.owner),
        )
    assert refused.status_code == 422, refused.text


async def test_a_kiro_choice_is_refused_for_another_provider_and_an_older_controller(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=True)
    async with harness.client() as client:
        controller, _ = await _keyed(harness, client, _CAN_SIGN_IN)
        older = await client.post(
            _path(controller, "kiro", "/browser"),
            json={"kiro": {"via": "github"}},
            cookies=cookies_for(controller.owner),
        )
        copilot = await client.post(
            _path(controller, "copilot", "/browser"),
            json={"kiro": {"via": "github"}},
            cookies=cookies_for(controller.owner),
        )
        builder_id = await client.post(
            _path(controller, "kiro", "/browser"), cookies=cookies_for(controller.owner)
        )
    # An older controller would sign in with a Builder ID whatever was chosen.
    assert older.status_code == 409, older.text
    assert "Update it" in older.text
    assert copilot.status_code == 422, copilot.text
    assert builder_id.status_code == 200, builder_id.text


@pytest.mark.parametrize("flag", [False, True])
async def test_a_flagged_login_is_given_or_checked_only_with_the_flag_on(
    session_factory: async_sessionmaker[AsyncSession], flag: bool
) -> None:
    harness = build_harness(session_factory, additional_agent_providers=flag)
    async with harness.client() as client:
        controller, key = await _keyed(harness, client)
        given = await client.put(
            _path(controller, "copilot"),
            json={"sealed": _sealed(key)},
            cookies=cookies_for(controller.owner),
        )
        checked = await client.post(
            _path(controller, "droid", "/check"),
            json={"sealed": _sealed(key)},
            cookies=cookies_for(controller.owner),
        )
        ga = await client.put(
            _path(controller, "codex"),
            json={"sealed": _sealed(key)},
            cookies=cookies_for(controller.owner),
        )
    assert ga.status_code == 200, ga.text
    if flag:
        assert given.status_code == 200, given.text
        assert checked.status_code == 200, checked.text
    else:
        assert given.status_code == 422, given.text
        assert "additional_agent_providers" in given.text
        assert checked.status_code == 422, checked.text
