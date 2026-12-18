"""Provider logins sealed to a controller's own key, end to end against Postgres.

A controller registers its public key; its owner gives it a login sealed to
that key, which the controller is told to take up through a `provider.login`
operation and fetches as ciphertext; the owner can take it back. Switch
checks the envelope and the key it names, and never sees inside.
"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentControllerOperation,
    SealedProviderLogin,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.sealed_envelope import key_id
from tests.conftest import RLSHarness
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    cookies_for,
    enroll_console,
)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


def _b64(size: int) -> str:
    return base64.b64encode(os.urandom(size)).decode()


def _sealed(public_key: str, **overrides: str) -> dict[str, str]:
    return {
        "alg": "X25519-HKDF-SHA256-A256GCM",
        "key_id": key_id(public_key),
        "ephemeral_key": _b64(32),
        "nonce": _b64(12),
        "ciphertext": _b64(80),
        **overrides,
    }


async def _register_key(client, controller: EnrolledController, key: str):
    return await client.patch(
        f"/v1/management/controllers/{controller.controller_id}",
        json={"public_key": {"alg": "X25519", "key": key}},
        headers=controller.headers,
    )


def _logins_path(controller: EnrolledController, provider: str | None = None) -> str:
    path = f"/gateway/management/controllers/{controller.controller_id}/provider-logins"
    return f"{path}/{provider}" if provider else path


class TestPublicKey:
    async def test_a_controller_registers_its_key_once(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            first = await _register_key(client, controller, key)
            same = await _register_key(client, controller, key)
            other = await _register_key(client, controller, _b64(32))
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert first.status_code == 200, first.text
        assert first.json()["public_key"] == {
            "alg": "X25519",
            "key": key,
            "key_id": key_id(key),
        }
        assert same.status_code == 200, same.text
        assert other.status_code == 409, other.text
        assert listed.json()[0]["public_key"]["key"] == key

    @pytest.mark.parametrize(
        "public_key",
        [
            {"alg": "RSA", "key": base64.b64encode(b"k" * 32).decode()},
            {"alg": "X25519", "key": base64.b64encode(b"short").decode()},
            {"alg": "X25519", "key": "not base64!"},
        ],
    )
    async def test_anything_but_an_x25519_key_is_refused(
        self, harness: Harness, public_key: dict[str, str]
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.patch(
                f"/v1/management/controllers/{controller.controller_id}",
                json={"public_key": public_key},
                headers=controller.headers,
            )
        assert response.status_code == 422, response.text


class TestSealedLogins:
    async def test_the_owner_gives_a_login_the_controller_fetches(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        sealed = _sealed(key)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            given = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": sealed},
                cookies=cookies_for(owner),
            )
            fetched = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/provider-credentials/claude",
                headers=controller.headers,
            )
            pending = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
            again = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            listed = await client.get(
                _logins_path(controller), cookies=cookies_for(owner)
            )
        assert given.status_code == 200, given.text
        body = given.json()
        assert body["login"]["provider"] == "claude"
        assert body["login"]["revision"] == 1
        assert "ciphertext" not in body["login"]
        assert body["operation"]["kind"] == "provider.login"
        assert body["operation"]["params"] == {
            "provider": "claude",
            "method": "sealed",
            "revision": 1,
        }
        assert fetched.status_code == 200, fetched.text
        assert fetched.headers["cache-control"] == "no-store"
        assert fetched.json() == {
            "provider": "claude",
            "revision": 1,
            "sealed": sealed,
            "sealed_by": owner.id,
        }
        assert [operation["kind"] for operation in pending.json()["operations"]] == [
            "provider.login"
        ]
        assert again.json()["login"]["revision"] == 2
        assert [(login["provider"], login["revision"]) for login in listed.json()] == [
            ("claude", 2)
        ]

    async def test_a_missing_login_is_provider_login_missing(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/provider-credentials/codex",
                headers=controller.headers,
            )
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "provider_login_missing"

    async def test_a_login_sealed_to_another_key_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            keyless = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(_b64(32))},
                cookies=cookies_for(owner),
            )
            await _register_key(client, controller, _b64(32))
            stale = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(_b64(32))},
                cookies=cookies_for(owner),
            )
        assert keyless.status_code == 409, keyless.text
        assert stale.status_code == 409, stale.text
        assert "no longer has" in stale.json()["error"]["message"]

    async def test_a_malformed_envelope_or_provider_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            short_nonce = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key, nonce=_b64(8))},
                cookies=cookies_for(owner),
            )
            plaintext = await client.put(
                _logins_path(controller, "claude"),
                json={"kind": "api-key", "credential": "sk-ant-api-placeholder"},
                cookies=cookies_for(owner),
            )
            unknown = await client.put(
                _logins_path(controller, "notepad"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert short_nonce.status_code == 422, short_nonce.text
        assert plaintext.status_code == 422, plaintext.text
        assert unknown.status_code == 422, unknown.text

    async def test_only_the_owner_sees_or_gives_a_machine_logins(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "bob")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            given = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(other),
            )
            listed = await client.get(
                _logins_path(controller), cookies=cookies_for(other)
            )
        assert given.status_code == 404, given.text
        assert listed.status_code == 404, listed.text

    async def test_withdrawing_a_login_has_the_controller_recheck(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            withdrawn = await client.delete(
                _logins_path(controller, "claude"), cookies=cookies_for(owner)
            )
            twice = await client.delete(
                _logins_path(controller, "claude"), cookies=cookies_for(owner)
            )
            fetched = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/provider-credentials/claude",
                headers=controller.headers,
            )
            pending = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
        assert withdrawn.status_code == 200, withdrawn.text
        assert twice.status_code == 404, twice.text
        assert fetched.status_code == 404, fetched.text
        assert [operation["kind"] for operation in pending.json()["operations"]] == [
            "provider.login",
            "provider.recheck",
        ]

    async def test_removing_a_sign_in_a_box_keeps_itself_signs_it_out_there(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            laptop = await enroll_console(harness, client, owner)
            box = await enroll_console(harness, client, owner, name="box")
            await _on_box(harness, box)
            on_laptop = await client.delete(
                _logins_path(laptop, "cursor"), cookies=cookies_for(owner)
            )
            not_kept = await client.delete(
                _logins_path(box, "claude"), cookies=cookies_for(owner)
            )
            cursor = await client.delete(
                _logins_path(box, "cursor"), cookies=cookies_for(owner)
            )
            antigravity = await client.delete(
                _logins_path(box, "antigravity"), cookies=cookies_for(owner)
            )
            pending = await client.get(
                f"/v1/management/controllers/{box.controller_id}/operations",
                params={"state": "pending"},
                headers=box.headers,
            )
        # Only a box keeps Cursor's or Antigravity's sign-in itself.
        assert on_laptop.status_code == 404, on_laptop.text
        # Any other provider's login on a box is one Switch gave, and none was.
        assert not_kept.status_code == 404, not_kept.text
        assert cursor.status_code == 200, cursor.text
        assert antigravity.status_code == 200, antigravity.text
        assert [
            (operation["kind"], operation["params"])
            for operation in pending.json()["operations"]
        ] == [
            ("provider.sign_out", {"provider": "cursor"}),
            ("provider.sign_out", {"provider": "antigravity"}),
        ]

    async def test_removing_a_login_given_to_a_provider_a_box_keeps_signed_in_leaves_that_sign_in(
        self, harness: Harness
    ) -> None:
        # Antigravity's Google sign-in is kept on a box, but a Vertex AI login
        # Switch gave it is taken back alone: the first Remove withdraws it and
        # leaves the sign-in, and only the next signs that out.
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            box = await enroll_console(harness, client, owner, name="box")
            await _on_box(harness, box)
            await _register_key(client, box, key)
            given = await client.put(
                _logins_path(box, "antigravity"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            withdrawn = await client.delete(
                _logins_path(box, "antigravity"), cookies=cookies_for(owner)
            )
            signed_out = await client.delete(
                _logins_path(box, "antigravity"), cookies=cookies_for(owner)
            )
            pending = await client.get(
                f"/v1/management/controllers/{box.controller_id}/operations",
                params={"state": "pending"},
                headers=box.headers,
            )
        assert given.status_code == 200, given.text
        assert withdrawn.status_code == 200, withdrawn.text
        assert signed_out.status_code == 200, signed_out.text
        assert [
            (operation["kind"], operation["params"].get("provider"))
            for operation in pending.json()["operations"]
        ] == [
            ("provider.login", "antigravity"),
            ("provider.recheck", "antigravity"),
            ("provider.sign_out", "antigravity"),
        ]

    async def test_removing_a_key_a_box_keeps_for_its_agents_withdraws_it(
        self, harness: Harness
    ) -> None:
        # Copilot's key is kept on a box, in its agents' environment, but it is
        # a login Switch gave: removing it withdraws it, and signs nothing out.
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            box = await enroll_console(harness, client, owner, name="box")
            await _on_box(harness, box)
            await _register_key(client, box, key)
            given = await client.put(
                _logins_path(box, "copilot"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            withdrawn = await client.delete(
                _logins_path(box, "copilot"), cookies=cookies_for(owner)
            )
            twice = await client.delete(
                _logins_path(box, "copilot"), cookies=cookies_for(owner)
            )
            pending = await client.get(
                f"/v1/management/controllers/{box.controller_id}/operations",
                params={"state": "pending"},
                headers=box.headers,
            )
        assert given.status_code == 200, given.text
        assert withdrawn.status_code == 200, withdrawn.text
        assert twice.status_code == 404, twice.text
        assert [
            (operation["kind"], operation["params"].get("provider"))
            for operation in pending.json()["operations"]
        ] == [("provider.login", "copilot"), ("provider.recheck", "copilot")]

    async def test_revoking_the_machine_drops_its_logins(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            revoked = await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies_for(owner),
            )
            listed = await client.get(
                _logins_path(controller), cookies=cookies_for(owner)
            )
            again = await client.put(
                _logins_path(controller, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert revoked.status_code == 200, revoked.text
        assert listed.json() == []
        assert again.status_code == 409, again.text


def _check_path(controller: EnrolledController, provider: str) -> str:
    return f"{_logins_path(controller, provider)}/check"


async def _stored_params(harness: Harness, operation_id: str) -> dict:
    """The operation's params as the database holds them."""
    from sqlalchemy import select

    from switch_core.db.models import AgentControllerOperation

    async with harness.session_factory() as session:
        row = (
            await session.execute(
                select(AgentControllerOperation).where(
                    AgentControllerOperation.id == operation_id
                )
            )
        ).scalar_one()
        return dict(row.params)


class TestCheckingALogin:
    """A login sent to a machine only to be checked: never kept as its login,
    the sealed copy cut once the machine answers, owner-only, rate limited."""

    async def test_the_machine_is_asked_to_check_it_and_nothing_is_kept(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        sealed = _sealed(key)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            asked = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": sealed},
                cookies=cookies_for(owner),
            )
            pending = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
            listed = await client.get(
                _logins_path(controller), cookies=cookies_for(owner)
            )
            fetched = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/provider-credentials/codex",
                headers=controller.headers,
            )
            operation_id = asked.json()["operation"]["id"]
            claimed = await client.post(
                f"/v1/management/operations/{operation_id}/claim",
                headers=controller.headers,
            )
            stored_before = await _stored_params(harness, operation_id)
            done = await client.post(
                f"/v1/management/operations/{operation_id}/result",
                json={
                    "outcome": "failed",
                    "error": {
                        "code": "login_rejected",
                        "message": "The provider didn't accept this codex login.",
                    },
                },
                headers=controller.headers,
            )
            owners_view = await client.get(
                "/gateway/management/operations",
                params={"controller_id": controller.controller_id},
                cookies=cookies_for(owner),
            )
        assert asked.status_code == 200, asked.text
        operation = asked.json()["operation"]
        assert operation["kind"] == "provider.check_login"
        # The owner's view never carries the sealed copy.
        assert operation["params"] == {"provider": "codex"}
        # The controller is handed it, to open and check.
        [offered] = pending.json()["operations"]
        assert offered["kind"] == "provider.check_login"
        assert offered["params"] == {"provider": "codex", "sealed": sealed}
        # Not the machine's login.
        assert listed.json() == []
        assert fetched.status_code == 404, fetched.text
        assert claimed.status_code == 200, claimed.text
        assert stored_before["sealed"] == sealed
        # Answered: the verdict stays, the sealed copy goes.
        assert done.status_code == 204, done.text
        assert await _stored_params(harness, operation_id) == {"provider": "codex"}
        [seen] = owners_view.json()
        assert seen["state"] == "failed"
        assert seen["result"]["error"]["code"] == "login_rejected"
        assert seen["params"] == {"provider": "codex"}

    async def test_an_unanswered_check_expires_soon_and_loses_its_sealed_copy(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            asked = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            harness.clock.advance(minutes=16)
            pending = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
        operation_id = asked.json()["operation"]["id"]
        assert pending.json()["operations"] == []
        assert await _stored_params(harness, operation_id) == {"provider": "codex"}

    async def test_only_the_owner_can_ask_and_only_with_the_machines_key(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "bob")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            someone_else = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(other),
            )
            stale = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(_b64(32))},
                cookies=cookies_for(owner),
            )
            plaintext = await client.post(
                _check_path(controller, "codex"),
                json={"kind": "api-key", "credential": "sk-placeholder-not-a-key"},
                cookies=cookies_for(owner),
            )
            unknown = await client.post(
                _check_path(controller, "notepad"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert someone_else.status_code == 404, someone_else.text
        assert stale.status_code == 409, stale.text
        assert plaintext.status_code == 422, plaintext.text
        assert unknown.status_code == 422, unknown.text

    async def test_a_machine_checks_at_most_ten_logins_an_hour(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)

            async def ask() -> int:
                answer = await client.post(
                    _check_path(controller, "codex"),
                    json={"sealed": _sealed(key)},
                    cookies=cookies_for(owner),
                )
                return answer.status_code

            first_ten = [await ask() for _ in range(10)]
            eleventh = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            # Giving a login is not a check, and is not limited by them.
            given = await client.put(
                _logins_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            harness.clock.advance(minutes=61)
            later = await ask()
        assert first_ten == [200] * 10
        assert eleventh.status_code == 429, eleventh.text
        assert eleventh.json()["error"]["code"] == "rate_limited"
        assert given.status_code == 200, given.text
        assert later == 200

    async def test_the_owner_never_sees_the_sealed_copy_even_while_it_is_open(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            asked = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            listed = await client.get(
                "/gateway/management/operations",
                params={"controller_id": controller.controller_id},
                cookies=cookies_for(owner),
            )
        assert asked.json()["operation"]["params"] == {"provider": "codex"}
        [open_check] = listed.json()
        assert open_check["state"] == "pending"
        assert open_check["params"] == {"provider": "codex"}
        assert "ciphertext" not in listed.text

    async def test_the_sweep_cuts_a_check_on_a_box_that_never_polls_again(
        self, harness: Harness
    ) -> None:
        from switch_core.management.service import sweep_login_checks
        from switch_core.tenant_context import no_tenant

        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            asked = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        operation_id = asked.json()["operation"]["id"]
        with no_tenant():
            # Not yet 15 minutes: left alone.
            await sweep_login_checks(harness.session_factory, harness.clock.now)
        assert "sealed" in await _stored_params(harness, operation_id)
        harness.clock.advance(minutes=16)
        with no_tenant():
            await sweep_login_checks(harness.session_factory, harness.clock.now)
        assert await _stored_params(harness, operation_id) == {"provider": "codex"}

    async def test_without_a_box_cluster_the_route_is_not_there(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from switch_core import box_cluster

        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            monkeypatch.setattr(box_cluster, "_process_on", False)
            asked = await client.post(
                _check_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert asked.status_code == 404, asked.text
        assert asked.json() == {"detail": "Not Found"}


async def _on_box(harness: Harness, controller: EnrolledController) -> None:
    """Put the controller on a Switch Cloud box, as its enrolment would."""
    from sqlalchemy import select

    from switch_core.db.models import TENANT_ZERO_ID, MachineWorkspace
    from switch_core.db.session_scope import tenant_session
    from tests.switch_core.hosted_machine_helpers import seed_machine

    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        machine = await seed_machine(
            session,
            owner_id=controller.owner.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
        )
        machine.backend = "box"
        workspace = await session.scalar(
            select(MachineWorkspace).where(MachineWorkspace.machine_id == machine.id)
        )
        workspace.controller_id = controller.controller_id
        await session.commit()
    harness.controller_auth_cache.clear()


def _credentials_path(controller: EnrolledController, provider: str) -> str:
    return f"/v1/management/controllers/{controller.controller_id}/provider-credentials/{provider}"


class TestRenewedLogins:
    """A box's controller renews a Codex ChatGPT sign-in itself and keeps each
    rotation in place of the revision it came from, never over a newer one."""

    async def test_a_box_keeps_a_renewal_in_place_of_the_revision_it_came_from(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        renewed = _sealed(key)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await _on_box(harness, controller)
            await client.put(
                _logins_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            kept = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": renewed, "replaces": 1},
                headers=controller.headers,
            )
            stale = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(key), "replaces": 1},
                headers=controller.headers,
            )
            fetched = await client.get(
                _credentials_path(controller, "codex"), headers=controller.headers
            )
            pending = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
        assert kept.status_code == 200, kept.text
        assert kept.json()["revision"] == 2
        assert "ciphertext" not in kept.json()
        # The owner gave another login meanwhile, or another renewal landed: refused.
        assert stale.status_code == 409, stale.text
        assert fetched.json() == {
            "provider": "codex",
            "revision": 2,
            "sealed": renewed,
            "sealed_by": owner.id,
        }
        # Renewing asks the controller to do nothing: no operation is queued for it.
        assert [op["kind"] for op in pending.json()["operations"]] == ["provider.login"]

    async def test_a_renewal_never_brings_back_a_withdrawn_login_or_a_foreign_key(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await _on_box(harness, controller)
            none_given = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(key), "replaces": 1},
                headers=controller.headers,
            )
            await client.put(
                _logins_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            foreign = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(_b64(32)), "replaces": 1},
                headers=controller.headers,
            )
            await client.delete(
                _logins_path(controller, "codex"), cookies=cookies_for(owner)
            )
            withdrawn = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(key), "replaces": 1},
                headers=controller.headers,
            )
            fetched = await client.get(
                _credentials_path(controller, "codex"), headers=controller.headers
            )
        assert none_given.status_code == 409, none_given.text
        assert foreign.status_code == 409, foreign.text
        assert withdrawn.status_code == 409, withdrawn.text
        assert fetched.status_code == 404, fetched.text

    async def test_a_renewal_never_replaces_a_login_another_person_gave(
        self, harness: Harness
    ) -> None:
        """Only the controller's owner gives it logins, so this can't happen
        through the API; the row is changed underneath to show the renewal
        itself refuses it."""
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "bo")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await _on_box(harness, controller)
            await client.put(
                _logins_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            async with tenant_session(
                harness.session_factory, TENANT_ZERO_ID
            ) as session:
                await session.execute(
                    update(SealedProviderLogin)
                    .where(
                        SealedProviderLogin.controller_id == controller.controller_id
                    )
                    .values(sealed_by=other.id)
                )
                await session.commit()
            refused = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(key), "replaces": 1},
                headers=controller.headers,
            )
            fetched = await client.get(
                _credentials_path(controller, "codex"), headers=controller.headers
            )
        assert refused.status_code == 409, refused.text
        assert fetched.json()["revision"] == 1
        assert fetched.json()["sealed_by"] == other.id

    async def test_only_a_box_keeps_a_login_it_renewed(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        key = _b64(32)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _register_key(client, controller, key)
            await client.put(
                _logins_path(controller, "codex"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            refused = await client.put(
                _credentials_path(controller, "codex"),
                json={"sealed": _sealed(key), "replaces": 1},
                headers=controller.headers,
            )
        assert refused.status_code == 403, refused.text


class TestTheSweepUnderRowLevelSecurity:
    """The hosted sweep runs as the restricted runtime role in a deployment,
    which row-level security applies to. With nothing bound, that role may
    write no scoped row, so the sweep has to bind each tenant it works in."""

    async def test_it_sweeps_every_tenant_as_the_restricted_role(
        self, rls_harness: RLSHarness
    ) -> None:
        from switch_core.management.service import (
            CHECK_LOGIN_KIND,
            CHECK_LOGIN_TTL,
            sweep_login_checks,
        )
        from switch_core.tenant_context import no_tenant

        now = datetime.now(UTC)
        old = now - CHECK_LOGIN_TTL - timedelta(minutes=1)
        suffix = uuid.uuid4().hex[:8]
        tenants = [f"tenant-a-{suffix}", f"tenant-b-{suffix}"]
        ids: dict[tuple[str, str], str] = {}
        async with rls_harness.owner() as session:
            for tenant_id in tenants:
                session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
            for tenant_id in tenants:
                user = User(
                    name=tenant_id, email=f"{tenant_id}@example.test", role="user"
                )
                session.add(user)
                await session.flush()
                controller = AgentController(
                    tenant_id=tenant_id, owner_id=user.id, name="box", kind="console"
                )
                session.add(controller)
                await session.flush()
                for label, kind, state, params in (
                    (
                        "finished",
                        CHECK_LOGIN_KIND,
                        "succeeded",
                        {"provider": "codex", "sealed": "x"},
                    ),
                    ("stale", CHECK_LOGIN_KIND, "pending", {"provider": "codex"}),
                    ("other", "provider.login", "succeeded", {"sealed": "x"}),
                ):
                    operation = AgentControllerOperation(
                        tenant_id=tenant_id,
                        controller_id=controller.id,
                        kind=kind,
                        params=params,
                        state=state,
                        created_by=user.id,
                        created_at=old,
                    )
                    session.add(operation)
                    await session.flush()
                    ids[(tenant_id, label)] = operation.id
            await session.commit()

        with no_tenant():
            await sweep_login_checks(rls_harness.restricted, now)

        async with rls_harness.owner() as session:
            for tenant_id in tenants:
                finished = await session.get(
                    AgentControllerOperation, ids[(tenant_id, "finished")]
                )
                stale = await session.get(
                    AgentControllerOperation, ids[(tenant_id, "stale")]
                )
                other = await session.get(
                    AgentControllerOperation, ids[(tenant_id, "other")]
                )
                assert finished is not None and stale is not None and other is not None
                assert finished.params == {"provider": "codex"}
                assert stale.state == "expired"
                assert other.params == {"sealed": "x"}
