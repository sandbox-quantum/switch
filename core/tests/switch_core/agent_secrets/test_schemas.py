"""A person's own secrets given to their agents, end to end against Postgres.

The owner names a secret and gives it to an agent on the machine that runs
it, its value sealed to that machine's key; the machine reads the sealed
grants and records which session it delivered them into; the agent lists the
names it was given. Switch checks the envelope's key and that the scope names
the grant, and never sees a value. The sealed values here are stand-ins of the
right shape: Switch never opens one.
"""

from __future__ import annotations

import base64
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_secrets.schemas import MAX_SECRET_CIPHERTEXT_BYTES, SECRETS_OFF
from switch_core.bridges.agent.operations import context as op_context
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentConnectionRecord,
    AgentController,
    AgentDefinition,
    AgentSecret,
    AgentSecretDelivery,
    AgentSecretGrant,
    AgentSessionActivityItem,
    AgentSessionPlacement,
    AuditEvent,
    SwitchCoreProcess,
    Tool,
    User,
)
from switch_core.feature_flags import AGENT_SECRETS
from switch_core.gateway.agent_secrets import router as agent_secrets_router
from switch_core.sealed_envelope import key_id
from tests.switch_core.connections.fake_vendor import FakeVendor
from tests.switch_core.connections.service_harness import (
    BEFORE_SPLIT_CATALOG,
    adopt,
    agent_with_key,
    build_service_harness,
    code,
)
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    add_room,
    bearer,
    cookies_for,
    enroll_console,
    place_agent,
)

NAME = "EXAMPLE_API_KEY"


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_service_harness(
        session_factory,
        FakeVendor(),
        workspace_gate=False,
        catalog=BEFORE_SPLIT_CATALOG,
    )[0]
    harness.gateway_app.include_router(agent_secrets_router)
    harness.protocol.config.feature_flags = {AGENT_SECRETS: True}
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


def _b64(size: int) -> str:
    return base64.b64encode(os.urandom(size)).decode()


def _sealed(public_key: str, ciphertext_bytes: int = 80) -> dict[str, str]:
    return {
        "alg": "X25519-HKDF-SHA256-A256GCM",
        "key_id": key_id(public_key),
        "ephemeral_key": _b64(32),
        "nonce": _b64(12),
        "ciphertext": _b64(ciphertext_bytes),
    }


class Setup:
    """Ada, her machine with its key, her managed agent on it, and her secret."""

    def __init__(
        self,
        owner: User,
        controller: EnrolledController,
        public_key: str,
        agent_id: str,
        secret: dict[str, Any],
    ) -> None:
        self.owner = owner
        self.controller = controller
        self.public_key = public_key
        self.agent_id = agent_id
        self.secret = secret

    @property
    def secret_id(self) -> str:
        return str(self.secret["id"])

    @property
    def cookies(self) -> dict[str, str]:
        return cookies_for(self.owner)

    def scope(self, **overrides: Any) -> dict[str, Any]:
        return {
            "controllerId": self.controller.controller_id,
            "agentId": self.agent_id,
            "secretId": self.secret_id,
            "name": self.secret["name"],
            "delivery": "env",
            "expiresAt": self.secret["expires_at"],
            **overrides,
        }

    def body(self, **scope_overrides: Any) -> dict[str, Any]:
        scope = self.scope(**scope_overrides)
        return {
            "delivery": scope["delivery"],
            "scope": scope,
            "sealed": _sealed(self.public_key),
        }


async def _machine(
    harness: Harness, client: httpx.AsyncClient, owner: User, name: str
) -> tuple[EnrolledController, str]:
    controller = await enroll_console(harness, client, owner, name=name)
    public_key = _b64(32)
    registered = await client.patch(
        f"/v1/management/controllers/{controller.controller_id}",
        json={"public_key": {"alg": "X25519", "key": public_key}},
        headers=controller.headers,
    )
    assert registered.status_code == 200, registered.text
    return controller, public_key


async def _create_secret(
    client: httpx.AsyncClient,
    owner: User,
    name: str = NAME,
    expires_at: str | None = None,
) -> httpx.Response:
    return await client.post(
        "/gateway/agent-secrets",
        json={"name": name, "note": "for the example API", "expires_at": expires_at},
        cookies=cookies_for(owner),
    )


async def _setup(
    harness: Harness, client: httpx.AsyncClient, expires_at: str | None = None
) -> Setup:
    owner = await add_member(harness.session_factory, "ada")
    controller, public_key = await _machine(harness, client, owner, "laptop")
    agent_id = await place_agent(client, controller, name="builder")
    created = await _create_secret(client, owner, expires_at=expires_at)
    assert created.status_code == 201, created.text
    return Setup(owner, controller, public_key, agent_id, created.json()["secret"])


async def _grant(
    client: httpx.AsyncClient, setup: Setup, body: dict[str, Any]
) -> httpx.Response:
    return await client.put(
        f"/gateway/agent-secrets/{setup.secret_id}/grants/{setup.agent_id}",
        json=body,
        cookies=setup.cookies,
    )


async def _granted(client: httpx.AsyncClient, setup: Setup) -> dict[str, Any]:
    response = await _grant(client, setup, setup.body())
    assert response.status_code == 200, response.text
    return dict(response.json()["grant"])


async def _listed(client: httpx.AsyncClient, owner: User) -> list[dict[str, Any]]:
    response = await client.get("/gateway/agent-secrets", cookies=cookies_for(owner))
    assert response.status_code == 200, response.text
    assert "ciphertext" not in response.text
    return list(response.json()["secrets"])


async def _actions(harness: Harness) -> list[str]:
    async with harness.session_factory() as session:
        return list(
            await session.scalars(
                select(AuditEvent.action)
                .where(AuditEvent.target_type == "agent_secret")
                .order_by(AuditEvent.occurred_at)
            )
        )


class TestSecrets:
    async def test_the_owner_names_notes_and_deletes_a_secret(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        created = await _create_secret(client, owner, expires_at="2030-01-01T00:00:00Z")
        assert created.status_code == 201, created.text
        secret = created.json()["secret"]
        assert (secret["name"], secret["grants"]) == (NAME, [])
        assert datetime.fromisoformat(secret["expires_at"]) == datetime(
            2030, 1, 1, tzinfo=UTC
        )

        noted = await client.put(
            f"/gateway/agent-secrets/{secret['id']}/note",
            json={"note": "rotated in March"},
            cookies=cookies_for(owner),
        )
        assert noted.json()["secret"]["note"] == "rotated in March"
        assert [s["note"] for s in await _listed(client, owner)] == ["rotated in March"]

        deleted = await client.delete(
            f"/gateway/agent-secrets/{secret['id']}", cookies=cookies_for(owner)
        )
        assert deleted.status_code == 200, deleted.text
        assert await _listed(client, owner) == []
        assert await _actions(harness) == [
            AuditAction.AGENT_SECRET_CREATED,
            AuditAction.AGENT_SECRET_UPDATED,
            AuditAction.AGENT_SECRET_DELETED,
        ]

    async def test_a_name_twice_or_reserved_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        assert (await _create_secret(client, owner)).status_code == 201
        assert (await _create_secret(client, owner)).status_code == 409
        for name in ("SWITCH_API_TOKEN", "switch_x", "1KEY", "A-B", "A" * 129):
            refused = await _create_secret(client, owner, name=name)
            assert refused.status_code == 422, (name, refused.text)

    async def test_nobody_else_sees_or_changes_a_secret(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        bob = await add_member(harness.session_factory, "bob")
        bobs = cookies_for(bob)

        assert await _listed(client, bob) == []
        path = f"/gateway/agent-secrets/{setup.secret_id}"
        assert (
            await client.put(f"{path}/note", json={"note": "x"}, cookies=bobs)
        ).status_code == 404
        assert (
            await client.put(f"{path}/expiry", json={"expires_at": None}, cookies=bobs)
        ).status_code == 404
        assert (await client.delete(path, cookies=bobs)).status_code == 404
        grant_path = f"{path}/grants/{setup.agent_id}"
        assert (
            await client.put(grant_path, json=setup.body(), cookies=bobs)
        ).status_code == 404
        assert (await client.delete(grant_path, cookies=bobs)).status_code == 404
        assert (
            await client.get("/gateway/agent-secrets/deliveries", cookies=bobs)
        ).json() == {"deliveries": []}

        # Nor gives his own secret to her agent.
        his = (await _create_secret(client, bob)).json()["secret"]
        to_hers = await client.put(
            f"/gateway/agent-secrets/{his['id']}/grants/{setup.agent_id}",
            json=setup.body(secretId=his["id"]),
            cookies=bobs,
        )
        assert to_hers.status_code == 404, to_hers.text
        assert len((await _listed(client, setup.owner))[0]["grants"]) == 1


class TestGrants:
    async def test_the_owner_gives_a_secret_to_their_agent_on_its_machine(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        body = setup.body()

        first = await _grant(client, setup, body)
        again = await _grant(client, setup, body)

        assert first.status_code == 200, first.text
        grant = first.json()["grant"]
        assert grant["scope"] == body["scope"]
        assert (grant["agent_id"], grant["controller_id"], grant["delivery"]) == (
            setup.agent_id,
            setup.controller.controller_id,
            "env",
        )
        assert "sealed" not in grant
        assert again.json()["grant"]["revision"] > grant["revision"]
        [listed] = await _listed(client, setup.owner)
        assert [g["grant_id"] for g in listed["grants"]] == [grant["grant_id"]]
        assert (await _actions(harness))[-2:] == [AuditAction.AGENT_SECRET_GRANTED] * 2

    @pytest.mark.parametrize(
        ("overrides", "says"),
        [
            ({"agentId": "another-agent"}, "agentId"),
            ({"controllerId": "another-machine"}, "controllerId"),
            ({"secretId": "another-secret"}, "secretId"),
            ({"name": "OTHER_KEY"}, "name"),
            ({"expiresAt": "2030-01-01T00:00:00Z"}, "expiresAt"),
            ({"name": f"{NAME}\nX"}, "line break"),
            ({"url": "https://mcp.example.com/mcp"}, "url"),
            ({"name": "SWITCH_API_TOKEN"}, "reserved"),
            ({"delivery": "hidden"}, "delivery"),
            ({"extra": "field"}, "extra"),
        ],
    )
    async def test_a_scope_that_does_not_name_this_grant_is_refused(
        self,
        harness: Harness,
        client: httpx.AsyncClient,
        overrides: dict[str, Any],
        says: str,
    ) -> None:
        setup = await _setup(harness, client)
        response = await _grant(client, setup, setup.body(**overrides))

        assert response.status_code == 422, response.text
        assert says in response.text
        assert (await _listed(client, setup.owner))[0]["grants"] == []

    async def test_a_delivery_other_than_the_scopes_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        body = setup.body()
        body["delivery"] = "file"
        response = await _grant(client, setup, body)
        assert response.status_code == 422, response.text
        assert "delivery" in response.text

    async def test_the_expiry_must_be_the_secrets_to_the_instant(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client, expires_at="2030-01-01T00:00:00Z")
        same_instant = await _grant(
            client, setup, setup.body(expiresAt="2030-01-01T01:00:00+01:00")
        )
        never = await _grant(client, setup, setup.body(expiresAt=None))
        assert same_instant.status_code == 200, same_instant.text
        assert never.status_code == 422, never.text

    async def test_the_largest_sealed_value_is_kept_and_one_byte_more_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        body = setup.body()
        body["sealed"] = _sealed(setup.public_key, MAX_SECRET_CIPHERTEXT_BYTES)
        largest = await _grant(client, setup, body)
        body["sealed"] = _sealed(setup.public_key, MAX_SECRET_CIPHERTEXT_BYTES + 1)
        too_large = await _grant(client, setup, body)

        assert MAX_SECRET_CIPHERTEXT_BYTES == 98332
        assert largest.status_code == 200, largest.text
        assert too_large.status_code == 422, too_large.text
        assert f"at most {MAX_SECRET_CIPHERTEXT_BYTES} bytes" in too_large.text

    async def test_an_agent_is_not_given_two_names_that_differ_only_in_case(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        lower = await _create_secret(client, setup.owner, name=NAME.lower())
        assert lower.status_code == 201, lower.text
        other = Setup(
            setup.owner,
            setup.controller,
            setup.public_key,
            setup.agent_id,
            lower.json()["secret"],
        )
        response = await _grant(client, other, other.body())
        assert response.status_code == 409, response.text
        assert "differs from it only in case" in response.text

    async def test_a_value_sealed_to_another_key_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        body = setup.body()
        body["sealed"] = _sealed(_b64(32))
        response = await _grant(client, setup, body)
        assert response.status_code == 409, response.text
        assert "key" in response.text

    async def test_a_machine_without_a_key_or_an_agent_on_none_is_refused(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        keyless = await enroll_console(harness, client, owner, name="keyless")
        on_keyless = await place_agent(client, keyless, name="keyless-agent")
        nowhere, _ = await agent_with_key(harness.session_factory, owner, "nowhere")
        secret = (await _create_secret(client, owner)).json()["secret"]
        for agent_id, controller_id in (
            (on_keyless, keyless.controller_id),
            (nowhere, "x"),
        ):
            response = await client.put(
                f"/gateway/agent-secrets/{secret['id']}/grants/{agent_id}",
                json={
                    "delivery": "env",
                    "scope": {
                        "controllerId": controller_id,
                        "agentId": agent_id,
                        "secretId": secret["id"],
                        "name": NAME,
                        "delivery": "env",
                        "expiresAt": None,
                    },
                    "sealed": _sealed(_b64(32)),
                },
                cookies=cookies_for(owner),
            )
            assert response.status_code == 409, response.text

    async def test_a_new_expiry_revokes_every_grant(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        path = f"/gateway/agent-secrets/{setup.secret_id}/expiry"

        unchanged = await client.put(
            path, json={"expires_at": None}, cookies=setup.cookies
        )
        changed = await client.put(
            path, json={"expires_at": "2030-01-01T00:00:00Z"}, cookies=setup.cookies
        )

        assert unchanged.json()["revoked_grants"] == 0
        assert changed.status_code == 200, changed.text
        assert changed.json()["revoked_grants"] == 1
        assert "revoked" in changed.json()["message"]
        assert changed.json()["secret"]["grants"] == []

    async def test_the_owner_takes_a_grant_back(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        path = f"/gateway/agent-secrets/{setup.secret_id}/grants/{setup.agent_id}"

        assert (await client.delete(path, cookies=setup.cookies)).status_code == 200
        assert (await client.delete(path, cookies=setup.cookies)).status_code == 404
        assert (await _listed(client, setup.owner))[0]["grants"] == []
        assert (await _actions(harness))[-1] == AuditAction.AGENT_SECRET_REVOKED


class TestCascades:
    async def test_a_grant_goes_with_its_secret_agent_or_machine(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)

        async def grants() -> int:
            async with harness.session_factory() as session:
                return len(list(await session.scalars(select(AgentSecretGrant))))

        await _granted(client, setup)
        async with harness.session_factory() as session:
            await session.execute(delete(AgentSecret))
            await session.commit()
        assert await grants() == 0

        setup.secret = (await _create_secret(client, setup.owner)).json()["secret"]
        await _granted(client, setup)
        async with harness.session_factory() as session:
            await session.execute(update(AgentDefinition).values(controller_id=None))
            await session.execute(delete(AgentController))
            await session.commit()
        assert await grants() == 0

    async def test_a_grant_goes_with_its_agent(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        async with harness.session_factory() as session:
            await session.execute(delete(Tool).where(Tool.agent_id == setup.agent_id))
            await session.execute(delete(Agent).where(Agent.id == setup.agent_id))
            await session.commit()
            assert list(await session.scalars(select(AgentSecretGrant))) == []
            assert len(list(await session.scalars(select(AgentSecret)))) == 1


class TestHost:
    async def test_the_machine_reads_its_agents_sealed_grants(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        body = setup.body()
        granted = (await _grant(client, setup, body)).json()["grant"]

        response = await client.get(
            f"/agents/{setup.agent_id}/secret-grants", headers=setup.controller.headers
        )

        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "grants": [
                {
                    "grant_id": granted["grant_id"],
                    "revision": granted["revision"],
                    "delivery": "env",
                    "scope": body["scope"],
                    "sealed": body["sealed"],
                }
            ]
        }

    async def test_with_the_flag_off_none_is_read_and_the_tools_refuse(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        harness.protocol.config.feature_flags = {}

        grants = await client.get(
            f"/agents/{setup.agent_id}/secret-grants", headers=setup.controller.headers
        )
        refusals = [
            await client.post(
                f"/agents/{setup.agent_id}/ops/{tool}",
                json=args,
                headers=setup.controller.headers,
            )
            for tool, args in (
                ("list_my_secrets", {}),
                ("request_secret", {"name": NAME, "purpose": "a report"}),
            )
        ]

        assert grants.status_code == 200, grants.text
        assert grants.json() == {"grants": []}
        for refusal in refusals:
            assert refusal.status_code == 400, refusal.text
            assert SECRETS_OFF in refusal.text

    async def test_another_agent_or_machine_never_reads_them(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        _, other_key = await agent_with_key(
            harness.session_factory, setup.owner, "other"
        )
        bob = await add_member(harness.session_factory, "bob")
        bobs_machine, _ = await _machine(harness, client, bob, "bobs")
        path = f"/agents/{setup.agent_id}/secret-grants"

        for headers in (bearer(other_key), bobs_machine.headers):
            response = await client.get(path, headers=headers)
            assert response.status_code == 403, response.text
            assert "ciphertext" not in response.text

    async def test_a_grant_for_a_machine_the_agent_left_is_not_given(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        desktop, _ = await _machine(harness, client, setup.owner, "desktop")
        await adopt(harness, setup.owner, desktop, setup.agent_id)

        response = await client.get(
            f"/agents/{setup.agent_id}/secret-grants", headers=desktop.headers
        )

        assert response.status_code == 200, response.text
        assert response.json() == {"grants": []}

    async def test_an_expired_secret_is_not_given(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        await _granted(client, setup)
        async with harness.session_factory() as session:
            await session.execute(
                update(AgentSecret).values(
                    expires_at=datetime.now(UTC) - timedelta(minutes=1)
                )
            )
            await session.commit()

        response = await client.get(
            f"/agents/{setup.agent_id}/secret-grants", headers=setup.controller.headers
        )

        assert response.json() == {"grants": []}

    async def test_deliveries_are_recorded_for_the_agents_own_grants_only(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        grant = await _granted(client, setup)
        reviewer = await place_agent(client, setup.controller, name="reviewer")
        theirs = await client.put(
            f"/gateway/agent-secrets/{setup.secret_id}/grants/{reviewer}",
            json=setup.body(agentId=reviewer),
            cookies=setup.cookies,
        )
        assert theirs.status_code == 200, theirs.text
        path = f"/agents/{setup.agent_id}/secret-deliveries"

        foreign = await client.post(
            path,
            json={
                "session_id": "session-1",
                "deliveries": [
                    {"grant_id": grant["grant_id"], "revision": grant["revision"]},
                    {
                        "grant_id": theirs.json()["grant"]["grant_id"],
                        "revision": theirs.json()["grant"]["revision"],
                    },
                ],
            },
            headers=setup.controller.headers,
        )
        own = await client.post(
            path,
            json=_deliveries(grant),
            headers=setup.controller.headers,
        )

        assert code(foreign) == (403, "forbidden")
        assert own.status_code == 200, own.text
        assert own.json() == {"recorded": 1}
        async with harness.session_factory() as session:
            [row] = list(await session.scalars(select(AgentSecretDelivery)))
        assert (
            row.owner_user_id,
            row.agent_id,
            row.controller_id,
            row.secret_id,
            row.secret_name,
            row.grant_revision,
            row.session_id,
        ) == (
            setup.owner.id,
            setup.agent_id,
            setup.controller.controller_id,
            setup.secret_id,
            NAME,
            grant["revision"],
            "session-1",
        )
        log = await client.get(
            "/gateway/agent-secrets/deliveries", cookies=setup.cookies
        )
        [entry] = log.json()["deliveries"]
        assert (entry["secret_name"], entry["session_id"]) == (NAME, "session-1")
        assert entry["room_id"] is None
        assert "ciphertext" not in log.text

    @pytest.mark.parametrize("lookup", ["placement", "activity"])
    async def test_a_delivery_names_its_room_only_while_the_agent_is_still_the_owners(
        self, harness: Harness, client: httpx.AsyncClient, lookup: str
    ) -> None:
        setup = await _setup(harness, client)
        recorded = await client.post(
            f"/agents/{setup.agent_id}/secret-deliveries",
            json=_deliveries(await _granted(client, setup)),
            headers=setup.controller.headers,
        )
        assert recorded.status_code == 200, recorded.text
        room_id = await add_room(harness.session_factory, setup.agent_id)
        await _session_in(harness, setup.agent_id, "session-1", room_id, lookup)

        async def logged_room() -> str | None:
            log = await client.get(
                "/gateway/agent-secrets/deliveries", cookies=setup.cookies
            )
            [entry] = log.json()["deliveries"]
            assert entry["session_id"] == "session-1"
            return entry["room_id"]

        assert await logged_room() == room_id

        # Transfer is refused for a managed agent, so the owner moves in the DB.
        other = await add_member(harness.session_factory, "grace")
        later_room = await add_room(harness.session_factory, setup.agent_id)
        async with harness.session_factory() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == setup.agent_id)
                .values(owner_id=other.id)
            )
            await session.commit()
        await _session_in(harness, setup.agent_id, "session-1", later_room, lookup)

        assert await logged_room() is None

    async def test_a_grant_replaced_since_it_was_read_is_not_recorded(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        read = await _granted(client, setup)
        replaced = await _granted(client, setup)

        response = await client.post(
            f"/agents/{setup.agent_id}/secret-deliveries",
            json=_deliveries(read),
            headers=setup.controller.headers,
        )

        assert replaced["revision"] != read["revision"]
        assert code(response) == (409, "grant_missing")
        assert "replaced" in response.text
        assert await _delivery_rows(harness) == []

    async def test_a_grant_for_a_machine_the_agent_left_is_not_recorded(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client)
        grant = await _granted(client, setup)
        desktop, _ = await _machine(harness, client, setup.owner, "desktop")
        await adopt(harness, setup.owner, desktop, setup.agent_id)
        path = f"/agents/{setup.agent_id}/secret-deliveries"

        from_new = await client.post(
            path, json=_deliveries(grant), headers=desktop.headers
        )
        from_old = await client.post(
            path, json=_deliveries(grant), headers=setup.controller.headers
        )

        assert code(from_new) == (403, "forbidden")
        assert "another machine" in from_new.text
        assert from_old.status_code == 403, from_old.text
        assert await _delivery_rows(harness) == []


async def _session_in(
    harness: Harness, agent_id: str, session_id: str, room_id: str, lookup: str
) -> None:
    """`session_id` in `room_id`: placed there now, or having acted there last."""
    async with harness.session_factory() as session:
        if lookup == "placement":
            process_id = f"proc-{uuid.uuid4().hex[:8]}"
            connection_id = f"conn-{uuid.uuid4().hex[:8]}"
            session.add(SwitchCoreProcess(id=process_id))
            await session.flush()
            session.add(
                AgentConnectionRecord(
                    tenant_id=TENANT_ZERO_ID,
                    id=connection_id,
                    agent_id=agent_id,
                    process_id=process_id,
                    incarnation=1,
                    scope="all",
                    delivery_filter="addressed",
                    spawn_capable=False,
                    transport="sse",
                )
            )
            await session.flush()
            await session.execute(
                delete(AgentSessionPlacement).where(
                    AgentSessionPlacement.agent_id == agent_id,
                    AgentSessionPlacement.session_id == session_id,
                )
            )
            session.add(
                AgentSessionPlacement(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=agent_id,
                    session_id=session_id,
                    room_id=room_id,
                    connection_id=connection_id,
                )
            )
        else:
            at = datetime.now(UTC)
            session.add(
                AgentSessionActivityItem(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=agent_id,
                    session_id=session_id,
                    turn_id=f"turn-{uuid.uuid4().hex[:8]}",
                    item_id="turn",
                    kind="turn",
                    revision=1,
                    status="completed",
                    title="",
                    text="",
                    room_id=room_id,
                    occurred_at=at,
                    updated_at=at,
                )
            )
        await session.commit()


def _deliveries(*grants: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": "session-1",
        "deliveries": [
            {"grant_id": grant["grant_id"], "revision": grant["revision"]}
            for grant in grants
        ],
    }


async def _delivery_rows(harness: Harness) -> list[AgentSecretDelivery]:
    async with harness.session_factory() as session:
        return list(await session.scalars(select(AgentSecretDelivery)))


class TestListMySecrets:
    async def test_the_agent_lists_names_never_values(
        self, harness: Harness, client: httpx.AsyncClient
    ) -> None:
        setup = await _setup(harness, client, expires_at="2030-01-01T00:00:00Z")
        await _granted(client, setup)
        setup.secret = (
            await _create_secret(client, setup.owner, name="DB_PASSWORD")
        ).json()["secret"]
        response = await _grant(client, setup, setup.body(delivery="file"))
        assert response.status_code == 200, response.text

        listed = await client.post(
            f"/agents/{setup.agent_id}/ops/list_my_secrets",
            json={},
            headers=setup.controller.headers,
        )

        assert listed.status_code == 200, listed.text
        assert listed.json()["result"] == {
            "secrets": [
                {"name": "DB_PASSWORD", "delivery": "file", "expires_at": None},
                {
                    "name": NAME,
                    "delivery": "env",
                    "expires_at": "2030-01-01T00:00:00+00:00",
                },
            ]
        }
        assert "ciphertext" not in listed.text and "sealed" not in listed.text


async def test_old_delivery_records_are_pruned_with_token_records(
    harness: Harness,
) -> None:
    async with harness.session_factory() as session:
        for days in (1, 31):
            session.add(
                AgentSecretDelivery(
                    owner_user_id="owner",
                    agent_id="agent",
                    controller_id="machine",
                    secret_id="secret",
                    secret_name=f"KEY_{days}",
                    grant_revision=1,
                    session_id="session",
                    delivered_at=datetime.now(UTC) - timedelta(days=days),
                )
            )
        await session.commit()
        await harness.app.state.service_broker.prune(session)
        names = list(await session.scalars(select(AgentSecretDelivery.secret_name)))
    assert names == ["KEY_1"]
