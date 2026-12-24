"""The credential broker against Postgres, with a fake vendor.

Only the vendor's side is faked: the checks, the per-connection lock, the
refresh, the record and the revocation all run for real. The fake stands in
for GitHub, the one enabled catalog entry, so the catalog's own levels apply.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    IssuedToken,
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.broker import (
    CLIENT_REPLACED,
    CONNECTOR_REVOKED,
    Principal,
    ServiceBroker,
    ServiceError,
    SignIn,
)
from switch_core.connections.loader import CATALOG, CATALOG_ROOT, load_catalog
from switch_core.connections.maintenance import maintain_once
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentDefinition,
    ServiceConnection,
    ServiceGrant,
    ServiceTokenIssuance,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.logging_context import structured_fields
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.security_events import LOGGER_NAME as SECURITY_LOGGER_NAME
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.fake_vendor import FakeVendor
from tests.switch_core.connections.standing import (
    availability,
    connectable,
    read_only,
    standing,
)
from tests.switch_core.connections.test_loader import (
    API_KEY_ENTRY,
    CLI_ENTRY,
    FIELDS_CLI_ENTRY,
    LISTED_CLI_ENTRY,
    OAUTH_ENTRY,
    _write_example,
)
from tests.switch_core.gateway.agent_route_harness import add_agent

STORE = ServiceConnectionStore()
RESOURCES = {"installation_id": 7, "repository_ids": [70, 71]}


@pytest.fixture
def vendor() -> FakeVendor:
    return FakeVendor()


@pytest.fixture
def broker(
    session_factory: async_sessionmaker[AsyncSession], vendor: FakeVendor
) -> ServiceBroker:
    return ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"github": vendor},
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )


@pytest.fixture
def registry() -> Iterator[MetricsRegistry]:
    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


def _secret(*, expires_in: float) -> dict:
    return {
        "access_token": "gho_access_0",
        "expires_at": time.time() + expires_in,
        "refresh_token": "ghr_refresh_0",
        "refresh_expires_at": time.time() + 180 * 86400,
        "login": "ada-gh",
        "user_id": 1001,
    }


class World:
    def __init__(self, owner: User, agent: Agent, grant: ServiceGrant) -> None:
        self.owner = owner
        self.agent = agent
        self.grant = grant


async def _user(session: AsyncSession, name: str) -> User:
    user = User(
        name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.invalid", role="user"
    )
    session.add(user)
    await session.flush()
    session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member"))
    await session.flush()
    return user


async def _connect(
    session: AsyncSession,
    user_id: str,
    *,
    account_id: str = "1001",
    consent: str = "write",
    expires_in: float = 3600,
) -> None:
    await STORE.save_connection(
        session,
        user_id=user_id,
        service="github",
        consent=consent,
        granted_scopes=[],
        account_id=account_id,
        external_identity="ada-gh",
        encrypted_secret=TEST_KEYRING.encrypt(
            json.dumps(_secret(expires_in=expires_in))
        ),
        oauth_client_id=None,
        method="oauth",
        choices={},
    )


async def _world(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    access: str = "write",
    consent: str = "write",
    expires_in: float = 3600,
) -> World:
    async with session_factory() as session:
        owner = await _user(session, "ada")
        agent = await add_agent(session, name="builder", owner_id=owner.id)
        await _connect(session, owner.id, consent=consent, expires_in=expires_in)
        grant = await STORE.save_grant(
            session,
            agent_id=agent.id,
            owner_id=owner.id,
            service="github",
            access=access,
            tool_mode="deny",
            tools=[],
            resources=RESOURCES,
            chosen_resources={},
            account_id="1001",
            created_by=owner.id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()
        return World(owner, agent, grant)


async def _hosted_by(
    session_factory: async_sessionmaker[AsyncSession], world: World, controller_id: str
) -> None:
    """A live controller of the owner's, which the agent's definition places it on."""
    async with session_factory() as session:
        session.add(
            AgentController(
                id=controller_id, owner_id=world.owner.id, name="laptop", kind="console"
            )
        )
        await session.flush()
        session.add(
            AgentDefinition(
                agent_id=world.agent.id,
                owner_id=world.owner.id,
                controller_id=controller_id,
                revision=1,
                desired_state="running",
                definition={},
            )
        )
        await session.commit()


async def _issue(
    broker: ServiceBroker,
    session_factory: async_sessionmaker[AsyncSession],
    agent_id: str,
    principal: Principal | None = None,
    service: str = "github",
):
    async with session_factory() as session:
        return await broker.issue(
            session, agent_id, principal or Principal.agent_key(), service
        )


async def _refused(
    broker: ServiceBroker,
    session_factory: async_sessionmaker[AsyncSession],
    agent_id: str,
    principal: Principal | None = None,
    service: str = "github",
) -> ServiceError:
    with pytest.raises(ServiceError) as caught:
        await _issue(broker, session_factory, agent_id, principal, service)
    return caught.value


async def _issuances(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[ServiceTokenIssuance]:
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(ServiceTokenIssuance).order_by(ServiceTokenIssuance.created_at)
            )
        )


async def _grant(
    session_factory: async_sessionmaker[AsyncSession], grant_id: str
) -> ServiceGrant:
    async with session_factory() as session:
        grant = await STORE.get_grant_by_id(session, grant_id)
        assert grant is not None
        return grant


async def _connection(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> ServiceConnection | None:
    async with session_factory() as session:
        return await STORE.get_connection(session, user_id, "github")


class TestIssue:
    async def test_an_issue_is_recorded_and_counted(
        self, broker, session_factory, vendor, registry
    ) -> None:
        world = await _world(session_factory)
        await _hosted_by(session_factory, world, "controller-1")
        principal = Principal.controller("controller-1", world.owner.id)
        token = await _issue(broker, session_factory, world.agent.id, principal)

        assert token.resources == RESOURCES
        assert vendor.issued == [("gho_access_0", token.token)]
        assert vendor.refreshes == 0
        [record] = await _issuances(session_factory)
        assert (record.agent_id, record.owner_id, record.grant_id) == (
            world.agent.id,
            world.owner.id,
            world.grant.id,
        )
        assert (record.principal, record.controller_id) == (
            "controller",
            "controller-1",
        )
        assert record.permissions == {
            "permissions": {"contents": "write", "pull_requests": "write"},
            "optional_permissions": {"issues": "write"},
        }
        assert record.resources == RESOURCES
        assert record.expires_at == token.expires_at
        assert record.token_sha256 == hashlib.sha256(token.token.encode()).hexdigest()
        assert record.encrypted_token is not None
        assert TEST_KEYRING.decrypt(record.encrypted_token) == token.token
        assert token.token not in repr(token)

        payload = next(
            p for p in registry.collect() if p.name == "switch.service_tokens.requests"
        )
        assert {
            tuple(sorted(point.attributes.items())): point.value
            for point in payload.numbers
        } == {(("connector", "github"), ("outcome", "issued")): 1}

    async def test_what_a_token_was_made_without_is_kept_on_the_grant(
        self, broker, session_factory, vendor
    ) -> None:
        """For `get_my_context` to say, and kept as a status: the grant's
        revision and `updated_at` stay, so agent hosts keep their tokens."""
        world = await _world(session_factory)
        withheld = {
            "permission": "issues",
            "level": "write",
            "given": None,
            "missing_from": "installation",
            "account": "example-org",
            "url": "https://github.com/organizations/example-org/settings/installations/1",
        }
        before = await _grant(session_factory, world.grant.id)

        vendor.withheld = [withheld]
        token = await _issue(broker, session_factory, world.agent.id)
        assert token.withheld_permissions == [withheld]
        kept = await _grant(session_factory, world.grant.id)
        assert kept.withheld_permissions == [withheld]
        assert (kept.revision, kept.updated_at) == (before.revision, before.updated_at)

        vendor.withheld = []
        token = await _issue(broker, session_factory, world.agent.id)
        assert token.withheld_permissions == []
        cleared = await _grant(session_factory, world.grant.id)
        assert cleared.withheld_permissions == []
        assert (cleared.revision, cleared.updated_at) == (
            before.revision,
            before.updated_at,
        )

    async def test_the_record_keeps_the_permissions_the_token_was_made_with(
        self, broker, session_factory, vendor
    ) -> None:
        """Not those the grant's level asks for: a token made without Issues
        is recorded without it."""
        world = await _world(session_factory)
        vendor.minted = {"permissions": {"contents": "write", "pull_requests": "write"}}
        vendor.withheld = [{"permission": "issues", "level": "write", "given": None}]
        await _issue(broker, session_factory, world.agent.id)
        [record] = await _issuances(session_factory)
        assert record.permissions == {
            "permissions": {"contents": "write", "pull_requests": "write"}
        }

    async def test_granting_again_forgets_what_the_last_token_was_made_without(
        self, broker, session_factory, vendor
    ) -> None:
        """The new grant may reach another installation: its own first token
        says again."""
        world = await _world(session_factory)
        vendor.withheld = [{"permission": "issues", "level": "write"}]
        await _issue(broker, session_factory, world.agent.id)
        async with session_factory() as session:
            await STORE.save_grant(
                session,
                agent_id=world.agent.id,
                owner_id=world.owner.id,
                service="github",
                access="read",
                tool_mode="deny",
                tools=[],
                resources=RESOURCES,
                chosen_resources={},
                account_id="1001",
                created_by=world.owner.id,
            )
            await session.commit()
        assert (
            await _grant(session_factory, world.grant.id)
        ).withheld_permissions == []

    async def test_an_issue_is_a_security_event_naming_the_agent_not_the_token(
        self, broker, session_factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)
        world = await _world(session_factory)
        token = await _issue(broker, session_factory, world.agent.id)

        [fields] = [
            structured_fields(record)
            for record in caplog.records
            if record.name == SECURITY_LOGGER_NAME
            and structured_fields(record)["switch"]["event"]
            == "security.service_token.issued"
        ]
        assert fields["switch"]["agent_id"] == world.agent.id
        assert fields["security_details"] == {
            "service": "github",
            "principal": "agent_key",
            "controller_id": None,
        }
        assert token.token not in str(fields)

    async def test_issues_at_once_share_one_fetch_rather_than_queue_on_the_lock(
        self, broker, session_factory, vendor, monkeypatch
    ) -> None:
        world = await _world(session_factory, expires_in=60)
        locked = 0
        lock = ServiceConnectionStore.lock_connection

        async def counting(self, session, user_id, service):
            nonlocal locked
            locked += 1
            await lock(self, session, user_id, service)

        monkeypatch.setattr(ServiceConnectionStore, "lock_connection", counting)
        issued = await asyncio.gather(
            *(_issue(broker, session_factory, world.agent.id) for _ in range(6))
        )

        assert vendor.refreshes == 1
        assert len({token.token for token in issued}) == 6
        # One for the shared fetch, one per record.
        assert locked == 1 + 6

    async def test_a_refused_refresh_needs_reauthorization_with_the_fix(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory, expires_in=60)
        vendor.refresh_error = ReauthorizationRequiredError(
            "GitHub refused the sign-in."
        )
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (409, "connector_revoked")
        assert "reconnect GitHub" in refused.message

        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert (connection.status, connection.error_code) == (
            "needs_reauthorization",
            "refresh_refused",
        )
        again = await _refused(broker, session_factory, world.agent.id)
        assert again.code == "connector_revoked"
        assert again.message == (
            "The GitHub sign-in was revoked or has lapsed. The agent's owner must "
            "reconnect GitHub in Switch Console, under Connectors."
        )
        assert vendor.refreshes == 1
        assert vendor.issued == []

    async def test_a_token_valid_for_two_hours_is_refused_and_revoked(
        self, broker, session_factory, vendor
    ) -> None:
        vendor.lifetime = timedelta(hours=2)
        world = await _world(session_factory)
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code, refused.retryable) == (
            500,
            "internal",
            False,
        )
        assert vendor.revoked == [vendor.issued[0][1]]
        assert await _issuances(session_factory) == []

    async def test_a_vendor_refusal_is_forbidden_with_its_reason(
        self, broker, session_factory, vendor
    ) -> None:
        vendor.issue_error = ServiceAdapterError(
            "Your GitHub account no longer has access to a granted repository."
        )
        world = await _world(session_factory)
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (403, "forbidden")
        assert "no longer has access" in refused.message

    async def test_a_grant_removed_while_issuing_takes_the_token_back(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)

        async def remove_the_grant() -> None:
            async with session_factory() as session:
                await session.execute(
                    delete(ServiceGrant).where(ServiceGrant.id == world.grant.id)
                )
                await session.commit()

        vendor.during_issue = remove_the_grant
        refused = await _refused(broker, session_factory, world.agent.id)
        assert refused.code == "grant_missing"
        assert vendor.revoked == [vendor.issued[0][1]]
        assert await _issuances(session_factory) == []

    async def test_no_secret_or_token_reaches_the_logs(
        self, broker, session_factory, vendor, caplog
    ) -> None:
        caplog.set_level(logging.DEBUG)
        world = await _world(session_factory, expires_in=60)
        token = await _issue(broker, session_factory, world.agent.id)
        # A discarded token that cannot be revoked is logged and recorded.
        vendor.revocable = False
        vendor.lifetime = timedelta(hours=2)
        await _refused(broker, session_factory, world.agent.id)

        async def unreachable(token: str) -> None:
            raise ServiceAdapterError(f"GitHub refused {token}")

        # And a revocation that fails is logged and left queued.
        vendor.revoke_issued = unreachable  # type: ignore[method-assign]
        async with session_factory() as session:
            grant = await STORE.get_grant(session, world.agent.id, "github")
            assert grant is not None
            await broker.revoke_grant(session, grant, world.owner.id)

        secrets = [
            token.token,
            *(issued for _, issued in vendor.issued),
            "gho_access_0",
            "gho_access_1",
            "ghr_refresh_0",
            "ghr_refresh_1",
        ]
        assert caplog.records
        for value in secrets:
            assert value not in caplog.text


class TestChecks:
    async def test_an_unknown_service_is_not_found(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory)
        refused = await _refused(
            broker, session_factory, world.agent.id, service="nowhere"
        )
        assert (refused.status_code, refused.code) == (404, "not_found")

    async def test_a_service_with_no_adapter_is_unavailable(
        self, session_factory
    ) -> None:
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=CATALOG,
            adapters={},
            organization_apps=None,
            disabled={},
            store=STORE,
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=None,
            allow_non_expiring_keys=False,
        )
        world = await _world(session_factory)
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code, refused.retryable) == (
            503,
            "internal",
            False,
        )
        assert refused.message == await availability(broker, "github")
        assert await connectable(broker, "github") is False

    async def test_an_owner_no_longer_in_the_workspace_is_forbidden(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory)
        async with session_factory() as session:
            await session.execute(
                delete(TenantMember).where(TenantMember.user_id == world.owner.id)
            )
            await session.commit()
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (403, "forbidden")

    async def test_no_grant_is_grant_missing_naming_the_fix(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory)
        async with session_factory() as session:
            await session.execute(delete(ServiceGrant))
            await session.commit()
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (403, "grant_missing")
        assert "builder" in refused.message and "the agent's page" in refused.message

    async def test_a_grant_made_on_someone_elses_connection_is_forbidden(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory)
        async with session_factory() as session:
            other = await _user(session, "bob")
            await _connect(session, other.id, account_id="2002")
            await session.execute(
                delete(ServiceGrant).where(ServiceGrant.id == world.grant.id)
            )
            await STORE.save_grant(
                session,
                agent_id=world.agent.id,
                owner_id=other.id,
                service="github",
                access="read",
                tool_mode="allow",
                tools=[],
                resources=RESOURCES,
                chosen_resources={},
                account_id="2002",
                created_by=other.id,
                destructive_mode="off",
                allowed_destructive_tools=[],
            )
            await session.commit()
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (403, "forbidden")

    async def test_another_owners_controller_is_forbidden(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory)
        refused = await _refused(
            broker,
            session_factory,
            world.agent.id,
            Principal.controller("controller-2", "someone-else"),
        )
        assert (refused.status_code, refused.code) == (403, "forbidden")

    async def test_a_relink_to_another_account_needs_a_new_grant(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        async with session_factory() as session:
            await _connect(session, world.owner.id, account_id="1001")
            await session.commit()
        await _issue(broker, session_factory, world.agent.id)

        async with session_factory() as session:
            await _connect(session, world.owner.id, account_id="2002")
            await session.commit()
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (409, "grant_account_changed")
        assert len(vendor.issued) == 1

    @pytest.mark.parametrize(
        ("account_id", "consent", "moves"),
        [("2002", "write", True), ("1001", "write", False), ("1001", "read", True)],
    )
    async def test_connecting_another_account_or_level_moves_the_grants_revision(
        self, broker, session_factory, account_id, consent, moves
    ) -> None:
        """The agent host drops a token it holds only when the grant's
        revision moves; a grant for another account no longer stands, and a
        token issued at the old level must not outlive a change to it."""
        world = await _world(session_factory)
        async with session_factory() as session:
            await broker.connect(
                session,
                user_id=world.owner.id,
                service="github",
                consent=consent,
                granted_scopes=[],
                account_id=account_id,
                external_identity="ada-gh",
                secret=ConnectionSecret(
                    {**_secret(expires_in=3600), "access_token": "gho_access_new"}
                ),
                oauth_client_id=None,
                method="oauth",
                choices={},
            )
        async with session_factory() as session:
            grant = await STORE.get_grant(session, world.agent.id, "github")
        assert grant is not None
        assert (grant.revision != world.grant.revision) is moves

    async def test_write_on_a_read_only_connection_is_forbidden(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory, access="write", consent="read")
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (403, "forbidden")
        assert "only reading" in refused.message

    async def test_a_read_grant_asks_for_the_read_level(
        self, broker, session_factory
    ) -> None:
        world = await _world(session_factory, access="read", consent="read")
        await _issue(broker, session_factory, world.agent.id)
        [record] = await _issuances(session_factory)
        assert record.permissions == {
            "permissions": {"contents": "read", "pull_requests": "read"},
            "optional_permissions": {"issues": "read"},
        }


class TestRevocation:
    async def test_one_call_revokes_more_than_one_batch(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        tokens = [
            (await _issue(broker, session_factory, world.agent.id)).token
            for _ in range(20)
        ]
        async with session_factory() as session:
            grant = await STORE.get_grant(session, world.agent.id, "github")
            assert grant is not None
            warning = await broker.revoke_grant(session, grant, world.owner.id)

        assert warning is None
        assert sorted(vendor.revoked) == sorted(tokens)

    async def test_a_revocation_the_vendor_fails_stays_queued_with_a_warning(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await _issue(broker, session_factory, world.agent.id)

        async def unreachable(token: str) -> None:
            raise ServiceAdapterError("GitHub is unreachable.")

        vendor.revoke_issued = unreachable  # type: ignore[method-assign]
        async with session_factory() as session:
            grant = await STORE.get_grant(session, world.agent.id, "github")
            assert grant is not None
            warning = await broker.revoke_grant(session, grant, world.owner.id)
        assert warning is not None and "1 hour" in warning
        [record] = await _issuances(session_factory)
        assert record.revoke_requested and record.encrypted_token is not None
        assert record.attempts == 1

    async def test_the_tick_revokes_the_tokens_of_a_deleted_agent(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        token = await _issue(broker, session_factory, world.agent.id)
        async with session_factory() as session:
            await session.execute(delete(Agent).where(Agent.id == world.agent.id))
            await session.commit()

        await maintain_once(session_factory, broker, prune=False)
        assert vendor.revoked == [token.token]
        [record] = await _issuances(session_factory)
        assert record.encrypted_token is None

    async def test_the_tick_leaves_live_granted_tokens_alone_and_prunes_old_records(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await _issue(broker, session_factory, world.agent.id)
        old = datetime.now(UTC) - timedelta(days=31)
        async with session_factory() as session:
            session.add(
                ServiceTokenIssuance(
                    grant_id=world.grant.id,
                    agent_id=world.agent.id,
                    owner_id=world.owner.id,
                    service="github",
                    principal="agent_key",
                    controller_id=None,
                    permissions={},
                    resources={},
                    expires_at=old + timedelta(hours=1),
                    token_sha256="0" * 64,
                    encrypted_token=None,
                    revoke_requested=False,
                    attempts=0,
                    created_at=old,
                )
            )
            await session.commit()

        await maintain_once(session_factory, broker, prune=True)
        assert vendor.revoked == []
        [record] = await _issuances(session_factory)
        assert record.encrypted_token is not None

    async def test_a_workspace_holding_no_token_costs_one_read(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await _issue(broker, session_factory, world.agent.id)
        async with session_factory() as session:
            await session.execute(
                ServiceTokenIssuance.__table__.update().values(
                    encrypted_token=None,
                    expires_at=datetime.now(UTC) - timedelta(minutes=5),
                )
            )
            await session.commit()

        statements: list[str] = []

        def seen(conn, cursor, statement, parameters, context, executemany) -> None:
            statements.append(statement)

        async with session_factory() as session:
            engine = session.bind.sync_engine
            event.listen(engine, "before_cursor_execute", seen)
            try:
                assert await broker.revoke_pending(session, ()) is False
            finally:
                event.remove(engine, "before_cursor_execute", seen)

        reads = [s for s in statements if "service_token_issuances" in s]
        assert len(reads) == 1 and reads[0].lstrip().upper().startswith("SELECT")
        assert not any("pg_advisory_xact_lock" in s for s in statements)
        assert vendor.revoked == []


class TestReauthorization:
    async def test_a_sign_in_github_refuses_on_issue_needs_reauthorization(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        vendor.issue_error = ReauthorizationRequiredError(
            "GitHub access expired or was revoked."
        )
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code) == (409, "connector_revoked")
        assert "reconnect GitHub" in refused.message
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert (connection.status, connection.error_code) == (
            "needs_reauthorization",
            "sign_in_refused",
        )


class TestConnectOnly:
    async def test_a_service_that_cannot_issue_is_connectable_but_not_grantable(
        self, session_factory
    ) -> None:
        vendor = FakeVendor()
        vendor.can_issue = False
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=CATALOG,
            adapters={"github": vendor},
            organization_apps=None,
            disabled={},
            store=STORE,
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=None,
            allow_non_expiring_keys=False,
        )
        world = await _world(session_factory, expires_in=60)

        reason = await availability(broker, "github")
        assert reason is not None and "not granted to agents" in reason
        unavailable = (await standing(broker, "github")).unavailable
        assert unavailable is not None and unavailable.code == "not_fully_set_up"
        assert (await standing(broker, "github")).server_setup_needed is False
        assert await connectable(broker, "github") is True
        assert await connectable(broker, "clickup") is False
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code, refused.retryable) == (
            503,
            "internal",
            False,
        )
        assert refused.message == reason
        async with session_factory() as session:
            agent = await session.get(Agent, world.agent.id)
            assert agent is not None
            with pytest.raises(ServiceError) as caught:
                await broker.set_grant(
                    session,
                    agent=agent,
                    actor_id=world.owner.id,
                    service="github",
                    access="read",
                    tool_mode=None,
                    tools=None,
                    resources=RESOURCES,
                )
            assert (caught.value.status_code, caught.value.message) == (422, reason)
            token = await broker.connection_access_token(
                session, world.owner.id, "github"
            )
        assert token == "gho_access_1"
        assert vendor.refreshes == 1 and vendor.issued == []


READ_ONLY = (
    "Switch's GitHub App lets agents read only, so GitHub can't be granted "
    "for writing. Whoever runs Switch can change that in Switch Console, under "
    "Settings → Connector apps."
)


class TestReadOnlyApp:
    """A GitHub App short of the write level's permissions lets agents read
    only: a write grant on it is refused before GitHub is asked, and so is a
    token for one made before. Read grants are untouched."""

    async def test_a_write_grant_is_refused_saying_who_can_change_that(
        self, broker, session_factory, vendor
    ) -> None:
        vendor.read_only = True
        world = await _world(session_factory, access="read")
        assert await read_only(broker, "github") == READ_ONLY
        async with session_factory() as session:
            agent = await session.get(Agent, world.agent.id)
            assert agent is not None
            with pytest.raises(ServiceError) as caught:
                await broker.set_grant(
                    session,
                    agent=agent,
                    actor_id=world.owner.id,
                    service="github",
                    access="write",
                    tool_mode=None,
                    tools=None,
                    resources=RESOURCES,
                )
        assert (
            caught.value.status_code,
            caught.value.code,
            caught.value.message,
            caught.value.retryable,
        ) == (403, "forbidden", READ_ONLY, False)
        async with session_factory() as session:
            with pytest.raises(ServiceError) as checked:
                await broker.check_grant_terms(
                    session,
                    owner_id=world.owner.id,
                    service="github",
                    access="write",
                    repositories=["example-org/app"],
                )
        assert checked.value.message == READ_ONLY
        # Refused before GitHub, or the owner's sign-in, was asked anything.
        assert vendor.checked == [] and vendor.resolved == []
        assert vendor.refreshes == 0
        async with session_factory() as session:
            grant = await session.get(ServiceGrant, (TENANT_ZERO_ID, world.grant.id))
            assert grant is not None and grant.access == "read"

    async def test_a_read_grant_is_made_as_ever(
        self, broker, session_factory, vendor
    ) -> None:
        vendor.read_only = True
        world = await _world(session_factory, access="read")
        async with session_factory() as session:
            agent = await session.get(Agent, world.agent.id)
            assert agent is not None
            grant, _ = await broker.set_grant(
                session,
                agent=agent,
                actor_id=world.owner.id,
                service="github",
                access="read",
                tool_mode=None,
                tools=None,
                resources=RESOURCES,
            )
        assert grant.access == "read"
        token = await _issue(broker, session_factory, world.agent.id)
        assert vendor.issued == [("gho_access_0", token.token)]

    async def test_a_write_grant_made_before_gets_no_token(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory, access="write")
        vendor.read_only = True
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (
            refused.status_code,
            refused.code,
            refused.message,
            refused.retryable,
        ) == (403, "forbidden", READ_ONLY, False)
        assert vendor.issued == [] and await _issuances(session_factory) == []
        # The grant is kept: once the App can write again, so can the agent.
        vendor.read_only = False
        assert await read_only(broker, "github") is None
        token = await _issue(broker, session_factory, world.agent.id)
        assert vendor.issued == [("gho_access_0", token.token)]


class TestAccessEndsInFlight:
    async def test_a_token_issued_as_the_agents_access_ends_is_taken_back(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)

        async def access_ends() -> None:
            async with session_factory() as session:
                await broker.queue_agent_revocation(session, world.agent.id, "github")
                await session.commit()

        vendor.during_issue = access_ends
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code, refused.retryable) == (
            503,
            "internal",
            True,
        )
        assert vendor.revoked == [vendor.issued[0][1]]
        assert await _issuances(session_factory) == []


def _switched_off(
    session_factory: async_sessionmaker[AsyncSession],
    vendor: FakeVendor,
    disabled: dict[str, str],
) -> ServiceBroker:
    return ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"github": vendor},
        organization_apps=None,
        disabled=disabled,
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )


class TestSwitchedOff:
    async def test_a_switched_off_service_says_why_and_is_neither_connected_nor_granted(
        self, session_factory, vendor
    ) -> None:
        reason = "Coming to this server soon."
        broker = _switched_off(session_factory, vendor, {"github": reason})
        world = await _world(session_factory)

        assert await availability(broker, "github") == reason
        unavailable = (await standing(broker, "github")).unavailable
        assert unavailable is not None and unavailable.code == "switched_off"
        assert await connectable(broker, "github") is False
        refused = await _refused(broker, session_factory, world.agent.id)
        assert (refused.status_code, refused.code, refused.retryable) == (
            403,
            "forbidden",
            False,
        )
        assert refused.message == reason
        assert vendor.issued == [] and vendor.refreshes == 0
        async with session_factory() as session:
            agent = await session.get(Agent, world.agent.id)
            assert agent is not None
            with pytest.raises(ServiceError) as caught:
                await broker.set_grant(
                    session,
                    agent=agent,
                    actor_id=world.owner.id,
                    service="github",
                    access="read",
                    tool_mode=None,
                    tools=None,
                    resources=RESOURCES,
                )
            assert (caught.value.status_code, caught.value.message) == (422, reason)
            with pytest.raises(ServiceError) as caught:
                await broker.connect(
                    session,
                    user_id=world.owner.id,
                    service="github",
                    consent="write",
                    granted_scopes=[],
                    account_id="1001",
                    external_identity="ada-gh",
                    secret=ConnectionSecret(_secret(expires_in=3600)),
                    oauth_client_id=None,
                    method="oauth",
                    choices={},
                )
            assert (caught.value.status_code, caught.value.message) == (403, reason)

    async def test_an_empty_reason_reads_switched_off(
        self, session_factory, vendor
    ) -> None:
        broker = _switched_off(session_factory, vendor, {"github": ""})
        assert await availability(broker, "github") == "Switched off here."

    async def test_a_service_outside_the_catalog_stops_the_server(
        self, session_factory, vendor
    ) -> None:
        with pytest.raises(ValueError, match="not in the catalog: \\['nowhere'\\]"):
            _switched_off(session_factory, vendor, {"nowhere": ""})


def pass_through_catalog(
    root: Path, *, max_lifetime: int = 3600, entry: str = OAUTH_ENTRY
) -> dict:
    """The shipped catalog and `example`, a pass-through OAuth vendor."""
    shutil.copytree(CATALOG_ROOT, root)
    _write_example(
        root,
        entry.replace("max_lifetime: 3600", f"max_lifetime: {max_lifetime}"),
    )
    return load_catalog(root)


# `example` with a vendor whose revocation of a sign-in also ends the access
# tokens it issued.
ENDS_TOKENS = OAUTH_ENTRY.replace(
    "    remove_access: Remove Switch under Connected apps in Example.\n",
    "    revocation_url: https://auth.example.test/revoke\n"
    "    revocation_ends_tokens: true\n",
)
assert ENDS_TOKENS != OAUTH_ENTRY


class PassThrough:
    def __init__(self, broker: ServiceBroker, vendor: FakeVendor, world: World) -> None:
        self.broker = broker
        self.vendor = vendor
        self.world = world


async def _pass_through(
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    *,
    expires_in: float,
    max_lifetime: int = 3600,
    entry: str = OAUTH_ENTRY,
    instance_url: str | None = None,
) -> PassThrough:
    vendor = FakeVendor()
    vendor.pass_through = True
    vendor.revocable = False
    vendor.refreshed_lifetime = timedelta(hours=1)
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=pass_through_catalog(root, max_lifetime=max_lifetime, entry=entry),
        adapters={"example": vendor},
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    async with session_factory() as session:
        owner = await _user(session, "ada")
        agent = await add_agent(session, name="planner", owner_id=owner.id)
        await STORE.save_connection(
            session,
            user_id=owner.id,
            service="example",
            consent="write",
            granted_scopes=["read:items", "write:items"],
            account_id="acct-1",
            external_identity="ada@example.test",
            encrypted_secret=TEST_KEYRING.encrypt(
                json.dumps(
                    {
                        "access_token": "owner_access_0",
                        "expires_at": time.time() + expires_in,
                        "refresh_token": "owner_refresh_0",
                        **(
                            {}
                            if instance_url is None
                            else {"instance_url": instance_url}
                        ),
                    }
                )
            ),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )
        grant = await STORE.save_grant(
            session,
            agent_id=agent.id,
            owner_id=owner.id,
            service="example",
            access="write",
            tool_mode="deny",
            tools=[],
            resources={},
            chosen_resources={},
            account_id="acct-1",
            created_by=owner.id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()
    return PassThrough(broker, vendor, World(owner, agent, grant))


def _as_other(entry: str) -> str:
    """`entry` as the second pass-through vendor, `other`."""
    return (
        entry.replace("slug: example", "slug: other")
        .replace("name: Example", "name: Other")
        .replace("{ name: example,", "{ name: other,")
    )


# A second pass-through vendor, whose revocation does not end the tokens.
OTHER_ENTRY = _as_other(OAUTH_ENTRY)


async def _two_pass_through(
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    *,
    entries: tuple[str, str] = (ENDS_TOKENS, OTHER_ENTRY),
) -> tuple[ServiceBroker, dict[str, FakeVendor], User]:
    """`example` and `other`, by default one whose revocation ends its tokens
    and one whose does not; Ada holds both, granted to `planner`, and each
    issued a token."""
    example_entry, other_entry = entries
    shutil.copytree(CATALOG_ROOT, root)
    _write_example(root, other_entry)
    (root / "example").rename(root / "other")
    (root / "other" / "skill" / "SKILL.md").write_text(
        "---\nname: other\ndescription: Work with Other items.\n---\n\nUse the tools.\n"
    )
    _write_example(root, example_entry)
    vendors = {}
    for slug in ("example", "other"):
        vendor = FakeVendor()
        vendor.pass_through = True
        vendor.revocable = False
        vendors[slug] = vendor
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=load_catalog(root),
        adapters=dict(vendors),
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    async with session_factory() as session:
        owner = await _user(session, "ada")
        agent = await add_agent(session, name="planner", owner_id=owner.id)
        for slug in ("example", "other"):
            await STORE.save_connection(
                session,
                user_id=owner.id,
                service=slug,
                consent="write",
                granted_scopes=["read:items", "write:items"],
                account_id="acct-1",
                external_identity="ada@example.test",
                encrypted_secret=TEST_KEYRING.encrypt(
                    json.dumps(
                        {
                            "access_token": f"{slug}_access_0",
                            "expires_at": time.time() + 50 * 60,
                            "refresh_token": f"{slug}_refresh_0",
                        }
                    )
                ),
                oauth_client_id=None,
                method="oauth",
                choices={},
            )
            await STORE.save_grant(
                session,
                agent_id=agent.id,
                owner_id=owner.id,
                service=slug,
                access="write",
                tool_mode="deny",
                tools=[],
                resources={},
                chosen_resources={},
                account_id="acct-1",
                created_by=owner.id,
                destructive_mode="off",
                allowed_destructive_tools=[],
            )
        await session.commit()
    for slug in ("example", "other"):
        await _issue(broker, session_factory, agent.id, service=slug)
    return broker, vendors, owner


async def _reconnect_example(pt: PassThrough, session_factory) -> str | None:
    """Ada signs in to `example` again, to the same account."""
    async with session_factory() as session:
        return await pt.broker.connect(
            session,
            user_id=pt.world.owner.id,
            service="example",
            consent="write",
            granted_scopes=["read:items", "write:items"],
            account_id="acct-1",
            external_identity="ada@example.test",
            secret=ConnectionSecret(
                {
                    "access_token": "owner_access_new",
                    "expires_at": time.time() + 50 * 60,
                    "refresh_token": "owner_refresh_new",
                }
            ),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )


class TestPassThrough:
    async def test_the_grant_names_the_vendors_mcp_servers_and_skill(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [grant] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        assert grant["mcp_servers"] == [
            {
                "name": "example",
                "url": "https://mcp.example.test/v1/mcp",
                "headers": {"Authorization": "Bearer {token}"},
            }
        ]
        assert grant["cli_tools"] == []
        assert grant["skill"]["name"] == "example"

    @pytest.mark.parametrize(
        ("access", "url"),
        [
            ("read", "https://mcp.example.test/v1/mcp?read_only=true"),
            ("write", "https://mcp.example.test/v1/mcp"),
        ],
    )
    async def test_a_read_grant_calls_the_servers_read_only_url(
        self, session_factory, tmp_path, access, url
    ) -> None:
        entry = OAUTH_ENTRY.replace(
            '    - { name: example, url: "https://mcp.example.test/v1/mcp" }\n',
            '    - { name: example, url: "https://mcp.example.test/v1/mcp", '
            'read_url: "https://mcp.example.test/v1/mcp?read_only=true" }\n',
        )
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=entry
        )
        async with session_factory() as session:
            await session.execute(
                update(ServiceGrant)
                .where(ServiceGrant.id == pt.world.grant.id)
                .values(access=access)
            )
            await session.commit()
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [grant] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        assert grant["access"] == access
        assert [server["url"] for server in grant["mcp_servers"]] == [url]

    async def test_the_grant_names_the_vendors_cli_as_the_catalog_has_it(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=CLI_ENTRY
        )
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [grant] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        assert grant["mcp_servers"] == []
        assert grant["cli_tools"] == [
            {
                "name": "example-cli",
                "binary": "excli",
                "token_env": "EXCLI_TOKEN",
                "env": None,
                "config_env": "EXCLI_CONFIG_DIR",
                "allow": ["items", "boards"],
                "deny": ["auth", "--profile"],
                "commands": None,
                "path_flags": {"--upload": "read", "--output": "write", "-o": "write"},
                "path_args": [{"after": "+put", "direction": "read"}],
                "output_cap_bytes": 65536,
                "timeout_s": 120,
                "token_refused": {
                    "exit_code": 1,
                    "json_path": "error.code",
                    "value": 401,
                },
                "release": {
                    "version": "1.2.3",
                    "targets": {
                        "linux-x64": {
                            "url": "https://downloads.example.test/excli-1.2.3-linux-x64.tar.gz",
                            "sha256": "a" * 64,
                            "path": "excli",
                        },
                        "win32-x64": {
                            "url": "https://downloads.example.test/excli-1.2.3-win32-x64.zip",
                            "sha256": "b" * 64,
                            "path": "bin/excli.exe",
                        },
                    },
                },
            }
        ]
        # The answer is JSON, as the route sends it.
        assert json.loads(json.dumps(grant)) == grant

    async def test_a_tool_that_takes_fields_is_handed_the_token_with_them(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory,
            tmp_path / "c",
            expires_in=50 * 60,
            entry=FIELDS_CLI_ENTRY,
            instance_url="https://acme.my.example.test",
        )
        token = await _issue(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        # As a key's fields reach a session host: the secret one apart.
        assert json.loads(token.token) == {
            "public": {"instance_url": "https://acme.my.example.test"},
            "secret": {"access_token": "owner_access_0"},
        }
        # What is recorded is the owner's token itself.
        [record] = await _issuances(session_factory)
        assert record.token_sha256 == hashlib.sha256(b"owner_access_0").hexdigest()

    async def test_a_sign_in_that_kept_no_instance_must_be_made_again(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=FIELDS_CLI_ENTRY
        )
        refused = await _refused(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert refused.status_code == 409
        assert "was connected before Switch kept what its tool needs" in refused.message

    async def test_a_host_that_cannot_hold_a_tool_to_its_commands_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        listed = await _pass_through(
            session_factory, tmp_path / "l", expires_in=50 * 60, entry=LISTED_CLI_ENTRY
        )
        with pytest.raises(ServiceError) as caught:
            listed.broker.require_command_enforcement("example", enforces=False)
        assert (caught.value.status_code, caught.value.code) == (403, "forbidden")
        assert "Update Switch Console" in caught.value.message
        listed.broker.require_command_enforcement("example", enforces=True)

    async def test_a_tool_without_listed_commands_asks_nothing_of_the_host(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=CLI_ENTRY
        )
        pt.broker.require_command_enforcement("example", enforces=False)

    async def test_the_shipped_salesforce_tool_needs_a_host_that_holds_its_commands(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        with pytest.raises(ServiceError, match="Update Switch Console"):
            pt.broker.require_command_enforcement("salesforce", enforces=False)

    async def test_hands_out_the_owners_token_unrevocable_with_its_own_expiry(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        token = await _issue(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert token.token == "owner_access_0"
        assert pt.vendor.refreshes == 0
        remaining = (token.expires_at - datetime.now(UTC)).total_seconds()
        assert 49 * 60 < remaining <= 50 * 60
        assert token.use_until == token.expires_at
        [record] = await _issuances(session_factory)
        assert record.encrypted_token is None
        assert record.token_sha256 == hashlib.sha256(b"owner_access_0").hexdigest()

    async def test_renews_while_fifteen_minutes_remain_where_minted_waits_for_five(
        self, session_factory, tmp_path, broker, vendor
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=10 * 60)
        token = await _issue(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert pt.vendor.refreshes == 1
        assert token.token == "gho_access_1"

        world = await _world(session_factory, expires_in=10 * 60)
        await _issue(broker, session_factory, world.agent.id)
        assert vendor.refreshes == 0

    async def test_holds_back_a_token_past_the_catalogs_lifetime_and_revokes_nothing(
        self, session_factory, tmp_path
    ) -> None:
        """The owner's token runs down to the cap, so the refusal is retryable."""
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=2 * 3600)
        refused = await _refused(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert (refused.status_code, refused.code, refused.retryable) == (
            503,
            "internal",
            True,
        )
        assert "lasts longer than an hour" in refused.message
        assert pt.vendor.revoked == []
        assert await _issuances(session_factory) == []

    async def test_refuses_the_owners_token_handed_out_with_a_shorter_expiry(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        """The lifetime checked is the vendor's: an adapter cannot pass a
        long-lived owner's token off as one that lapses within the cap."""
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=8 * 3600)
        issue = pt.vendor.issue

        async def claims_an_hour(access: AccessToken, request) -> IssuedToken:
            issued = await issue(access, request)
            return IssuedToken(
                token=issued.token,
                expires_at=datetime.now(UTC) + timedelta(minutes=50),
                resources={},
                revocable=False,
                reach=issued.reach,
                withheld=[],
            )

        monkeypatch.setattr(pt.vendor, "issue", claims_an_hour)
        refused = await _refused(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert (refused.status_code, refused.code) == (500, "internal")
        assert "with another expiry" in refused.message
        assert await _issuances(session_factory) == []

    async def test_a_longer_lived_token_is_used_for_an_hour_at_most(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=100 * 60, max_lifetime=7200
        )
        token = await _issue(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        now = datetime.now(UTC)
        assert (token.expires_at - now).total_seconds() > 99 * 60
        assert 59 * 60 < (token.use_until - now).total_seconds() <= 3600

    async def test_an_adapter_offering_the_owners_token_as_revocable_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        pt.vendor.revocable = True
        refused = await _refused(
            pt.broker, session_factory, pt.world.agent.id, service="example"
        )
        assert (refused.status_code, refused.code) == (500, "internal")
        assert "as revocable" in refused.message
        assert pt.vendor.revoked == []
        assert await _issuances(session_factory) == []

    async def test_a_grant_is_on_at_the_connections_level_with_no_choice(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            planner = await add_agent(
                session, name="writer", owner_id=pt.world.owner.id
            )
            await session.commit()
            grant, warning = await pt.broker.set_grant(
                session,
                agent=planner,
                actor_id=pt.world.owner.id,
                service="example",
                access=None,
                tool_mode=None,
                tools=None,
                resources={},
            )
        assert (grant.access, grant.resources, warning) == ("write", {}, None)

        async with session_factory() as session:
            for access, tools in (("read", None), (None, ["search_items"])):
                with pytest.raises(ServiceError) as caught:
                    await pt.broker.set_grant(
                        session,
                        agent=planner,
                        actor_id=pt.world.owner.id,
                        service="example",
                        access=access,  # type: ignore[arg-type]
                        tool_mode=None,
                        tools=tools,
                        resources={},
                    )
                assert caught.value.status_code == 422
                assert "on or off" in caught.value.message

    async def test_a_connection_made_read_only_narrows_every_grant_at_once(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            decided = await pt.broker.decide(
                session, pt.world.agent.id, Principal.agent_key(), "example"
            )
            assert decided.access == "write"
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(consent="read")
            )
            await session.commit()
            decided = await pt.broker.decide(
                session, pt.world.agent.id, Principal.agent_key(), "example"
            )
        assert (decided.access, decided.reach) == ("read", {"scopes": ["read:items"]})

    async def test_a_grants_summary_follows_the_connections_level(
        self, session_factory, tmp_path
    ) -> None:
        """A grant made on a read connection reads as write once the owner
        reconnects with write, since the agent then gets the write token."""
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            await session.execute(
                update(ServiceGrant)
                .where(ServiceGrant.id == pt.world.grant.id)
                .values(access="read")
            )
            await session.commit()
            grant = await STORE.get_grant(session, pt.world.agent.id, "example")
            assert grant is not None

            async def summary() -> str:
                connection = await STORE.get_connection(
                    session, pt.world.owner.id, "example"
                )
                assert grant is not None
                return await pt.broker.summary(session, "planner", grant, connection)

            written = await summary()
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(consent="read")
            )
            await session.commit()
            read = await summary()
            # Made for another account: it gives nothing, so its own level stands.
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(consent="write", account_id="someone-else")
            )
            await session.commit()
            other_account = await summary()
            # Not connected at all: the grant's own level.
            await session.execute(
                delete(ServiceConnection).where(
                    ServiceConnection.user_id == pt.world.owner.id
                )
            )
            await session.commit()
            disconnected = await pt.broker.summary(session, "planner", grant, None)
        assert written == "planner can push to 0 repositories, as the GitHub App."
        assert read == "planner can read 0 repositories, as the GitHub App."
        assert other_account == read
        assert disconnected == read

    async def test_removing_the_grant_or_the_sweep_never_revokes_the_owners_token(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            grant = await STORE.get_grant(session, pt.world.agent.id, "example")
            assert grant is not None
            warning = await pt.broker.revoke_grant(session, grant, pt.world.owner.id)
        await maintain_once(session_factory, pt.broker, prune=False)
        assert pt.vendor.revoked == []
        assert pt.vendor.connections_revoked == []
        # Nothing could take it back, so the record says it was withdrawn and
        # the warning says until when it may keep working.
        async with session_factory() as session:
            [record] = await session.scalars(select(ServiceTokenIssuance))
        assert (record.revoke_requested, record.encrypted_token) == (True, None)
        until = record.expires_at.astimezone(UTC)
        assert warning == (
            "The Example token agents had before this change may stay valid "
            "on Example's side until "
            f"{until:%b} {until.day}, {until:%H:%M} UTC. Switch no longer hands it out."
        )

    async def test_withdrawing_access_marks_only_the_live_pass_through_tokens(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            [live] = await session.scalars(select(ServiceTokenIssuance))
            expired = ServiceTokenIssuance(
                tenant_id=TENANT_ZERO_ID,
                grant_id=live.grant_id,
                agent_id=live.agent_id,
                owner_id=live.owner_id,
                service="example",
                principal="agent_key",
                controller_id=None,
                permissions={},
                resources={},
                expires_at=datetime.now(UTC) - timedelta(minutes=5),
                token_sha256="0" * 64,
                encrypted_token=None,
                revoke_requested=False,
                attempts=0,
            )
            session.add(expired)
            await session.commit()
            live_id, expired_id = live.id, expired.id

        async with session_factory() as session:
            await pt.broker.queue_revocation(
                session, ServiceTokenIssuance.agent_id == pt.world.agent.id
            )
            await session.commit()
            warning = await pt.broker.revoke_withdrawn(
                session, (ServiceTokenIssuance.agent_id == pt.world.agent.id,)
            )
        async with session_factory() as session:
            marked = {
                row.id: row.revoke_requested
                for row in await session.scalars(select(ServiceTokenIssuance))
            }
        assert marked == {live_id: True, expired_id: False}
        assert warning is not None and warning.startswith(
            "The Example token agents had before this change may stay valid"
        )

    async def test_the_sweep_marks_a_pass_through_token_whose_owner_left(
        self, session_factory, tmp_path
    ) -> None:
        """A workspace holding only pass-through tokens is still swept."""
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            await session.execute(
                delete(TenantMember).where(TenantMember.user_id == pt.world.owner.id)
            )
            await session.commit()
        await maintain_once(session_factory, pt.broker, prune=False)
        async with session_factory() as session:
            [record] = await session.scalars(select(ServiceTokenIssuance))
        assert (record.revoke_requested, record.encrypted_token) == (True, None)
        assert pt.vendor.revoked == []

    async def test_disconnecting_another_service_names_only_what_it_withdrew(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            await pt.broker.queue_revocation(
                session, ServiceTokenIssuance.agent_id == pt.world.agent.id
            )
            await session.commit()
            # A service this server has no adapter for: its sign-in cannot be
            # revoked, so the secret is never read.
            warning = await pt.broker.finish_disconnect(
                session,
                pt.world.owner.id,
                [("unset", SignIn(ConnectionSecret({}), None, {}, "oauth", "acct-1"))],
            )
        assert warning is not None
        assert "unset is not set up here" in warning
        assert "Example access" not in warning

    async def test_a_disconnect_names_the_pass_through_tokens_it_could_not_end(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        assert len(pt.vendor.connections_revoked) == 1
        assert warning is not None
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_a_disconnect_that_ends_the_tokens_does_not_say_they_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        # The vendor's revocation of the sign-in also ended the token the
        # agent holds, so nothing given out lives on.
        assert len(pt.vendor.connections_revoked) == 1
        assert warning is None

    async def test_a_failed_revocation_still_says_the_tokens_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        pt.vendor.revoke_connection_error = RuntimeError("vendor down")
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        assert warning is not None
        assert "Example could not revoke the sign-in" in warning
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_a_disconnect_that_sent_no_token_still_says_the_tokens_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            # A kept secret with no token: the adapter has nothing to revoke.
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(encrypted_secret=TEST_KEYRING.encrypt(json.dumps({})))
            )
            await session.commit()
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        assert warning is not None
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_an_admin_revoking_the_connection_does_not_say_the_tokens_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            admin = await _user(session, "grace")
            await session.commit()
            warning = await pt.broker.revoke_connection(
                session, admin.id, pt.world.owner.id, "example"
            )
        assert len(pt.vendor.connections_revoked) == 1
        assert warning is None

    async def test_removing_a_member_names_only_the_tokens_not_ended(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await _two_pass_through(
            session_factory, tmp_path / "c"
        )
        async with session_factory() as session:
            removed = await broker.remove_connections(session, owner.id)
            await session.commit()
            warning = await broker.finish_disconnect(session, owner.id, removed)
        assert sorted(service for service, _ in removed) == ["example", "other"]
        assert len(vendors["example"].connections_revoked) == 1
        assert len(vendors["other"].connections_revoked) == 1
        assert warning is not None
        assert "Other token agents had before this change may stay valid on" in warning
        assert "Example token" not in warning

    async def test_a_reconnect_names_the_tokens_its_revocation_did_not_end(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        warning = await _reconnect_example(pt, session_factory)
        assert len(pt.vendor.connections_revoked) == 1
        assert warning is not None
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_a_reconnect_that_ends_the_tokens_does_not_say_they_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        warning = await _reconnect_example(pt, session_factory)
        # Revoking the old sign-in ended the token the agent holds.
        assert [secret.access_token for secret in pt.vendor.connections_revoked] == [
            "owner_access_0"
        ]
        assert warning is None

    async def test_a_reconnect_that_sent_no_token_still_says_the_tokens_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        async with session_factory() as session:
            # A kept secret with no token: the old sign-in has nothing to revoke.
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(encrypted_secret=TEST_KEYRING.encrypt(json.dumps({})))
            )
            await session.commit()
        warning = await _reconnect_example(pt, session_factory)
        assert warning is not None
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_a_reconnect_whose_revocation_fails_still_says_the_tokens_live_on(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        pt.vendor.revoke_connection_error = RuntimeError("vendor down")
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        warning = await _reconnect_example(pt, session_factory)
        assert warning is not None
        assert "Example could not revoke the old sign-in" in warning
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )

    async def test_a_disconnect_whose_revocation_ended_nothing_says_until_when(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        """A vendor that knew no such sign-in ended no token issued on it."""
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")

        async def ends_nothing(secret: ConnectionSecret, method: str) -> bool:
            return False

        monkeypatch.setattr(pt.vendor, "revoke_connection", ends_nothing)
        async with session_factory() as session:
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        assert warning is not None and warning.startswith(
            "The Example token agents had before this change may stay valid"
        )

    async def test_a_disconnect_says_where_to_end_the_sign_in_last(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")

        async def cannot_revoke(secret: ConnectionSecret, method: str) -> bool:
            raise ConnectionNotRevocable("Remove it in Example.")

        monkeypatch.setattr(pt.vendor, "revoke_connection", cannot_revoke)
        async with session_factory() as session:
            warning = await pt.broker.disconnect(session, pt.world.owner.id, "example")
        assert warning is not None
        assert warning.startswith(
            "The Example token agents had before this change may stay valid"
        )
        assert warning.endswith("Switch no longer hands it out. Remove it in Example.")

    async def test_a_reconnect_whose_revocation_ended_nothing_says_until_when(
        self, session_factory, tmp_path, monkeypatch
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")

        async def ends_nothing(secret: ConnectionSecret, method: str) -> bool:
            return False

        monkeypatch.setattr(pt.vendor, "revoke_connection", ends_nothing)
        warning = await _reconnect(pt, session_factory, account_id="acct-2")
        assert warning is not None and warning.startswith(
            "The Example token agents had before this change may stay valid"
        )

    async def test_a_reconnect_revoked_where_that_ends_its_tokens_names_none(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=ENDS_TOKENS
        )
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        warning = await _reconnect(pt, session_factory, account_id="acct-2")
        assert len(pt.vendor.connections_revoked) == 1
        # No token is named as still working. The grant was made for the
        # old account, so the agent is named to grant again.
        assert warning == "Grant Example again to these agents: planner."

    async def test_a_reconnect_that_keeps_the_old_sign_in_names_its_tokens(
        self, session_factory, tmp_path
    ) -> None:
        """At a vendor that revokes whole grants, as Google does, a reconnect
        to the same account does not revoke, so nothing ended the tokens
        already handed out."""
        pt = await _pass_through(
            session_factory,
            tmp_path / "c",
            expires_in=50 * 60,
            entry=ENDS_TOKENS.replace(
                "    revocation_ends_tokens: true\n",
                "    revocation_ends_tokens: true\n    revocation_ends_grant: true\n",
            ),
        )
        pt.vendor.client_id = "the-client"
        await _issue(pt.broker, session_factory, pt.world.agent.id, service="example")
        warning = await _reconnect(pt, session_factory, account_id="acct-1")
        assert pt.vendor.connections_revoked == []
        assert warning is not None and warning.startswith(
            "The Example token agents had before this change may stay valid"
        )


# `example`, listing its MCP tools by level: its grants name a level.
LISTED = OAUTH_ENTRY.replace(
    "tools: { mode: pass_through }",
    "tools: { mode: listed, read: [search_items], write: [update_item] }",
)
assert LISTED != OAUTH_ENTRY


class TestListedPassThrough:
    async def _granted(
        self, pt: PassThrough, session_factory, **terms
    ) -> tuple[ServiceGrant, dict]:
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            grant, _ = await pt.broker.set_grant(
                session,
                agent=agent,
                actor_id=pt.world.owner.id,
                service="example",
                resources={},
                **terms,
            )
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [listed] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        return grant, listed

    async def test_an_unlisted_entrys_grant_passes_its_tools_through(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [grant] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        assert grant["listed_tools"] is None

    async def test_a_new_grant_reads_and_is_offered_only_the_read_tools(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LISTED
        )
        grant, listed = await self._granted(
            pt, session_factory, access=None, tool_mode=None, tools=None
        )
        assert grant.access == "read"
        assert listed["access"] == "read"
        assert listed["listed_tools"] == ["search_items"]
        async with session_factory() as session:
            decided = await pt.broker.decide(
                session, pt.world.agent.id, Principal.agent_key(), "example"
            )
        assert decided.access == "read"

    async def test_a_write_grant_is_offered_both_levels_tools(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LISTED
        )
        grant, listed = await self._granted(
            pt, session_factory, access="write", tool_mode=None, tools=None
        )
        assert grant.access == "write"
        assert listed["listed_tools"] == ["search_items", "update_item"]
        _, listed = await self._granted(
            pt, session_factory, access="write", tool_mode="deny", tools=["update_item"]
        )
        assert listed["listed_tools"] == ["search_items"]

    async def test_a_write_grant_needs_a_write_connection(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LISTED
        )
        async with session_factory() as session:
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == pt.world.owner.id)
                .values(consent="read")
            )
            await session.commit()
        with pytest.raises(ServiceError) as caught:
            await self._granted(
                pt, session_factory, access="write", tool_mode=None, tools=None
            )
        assert caught.value.status_code == 422
        assert "allows only reading" in caught.value.message

    async def test_a_tool_of_neither_level_cannot_be_granted(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LISTED
        )
        with pytest.raises(ServiceError) as caught:
            await self._granted(
                pt,
                session_factory,
                access="read",
                tool_mode="allow",
                tools=["update_item"],
            )
        assert caught.value.status_code == 422
        assert "Not read tools of Example: update_item." in caught.value.message


# `example`, whose levels follow the vendor's own tool annotations.
LABELLED = OAUTH_ENTRY.replace(
    "tools: { mode: pass_through }",
    "tools: { mode: vendor_labels, never: [move_money] }",
)
assert LABELLED != OAUTH_ENTRY


class TestVendorLabelledPassThrough:
    _granted = TestListedPassThrough._granted

    async def test_a_read_grant_is_offered_the_vendors_read_only_tools(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LABELLED
        )
        grant, listed = await self._granted(
            pt, session_factory, access=None, tool_mode=None, tools=None
        )
        assert grant.access == "read"
        assert listed["listed_tools"] is None
        assert listed["vendor_read_only"] is True
        assert listed["withheld_tools"] == ["move_money"]

    async def test_a_write_grant_is_offered_every_tool_but_the_withheld(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LABELLED
        )
        grant, listed = await self._granted(
            pt, session_factory, access="write", tool_mode=None, tools=None
        )
        assert grant.access == "write"
        assert listed["listed_tools"] is None
        assert listed["vendor_read_only"] is False
        assert listed["withheld_tools"] == ["move_money"]

    async def test_a_grant_names_no_tools(self, session_factory, tmp_path) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LABELLED
        )
        with pytest.raises(ServiceError) as caught:
            await self._granted(
                pt, session_factory, access="read", tool_mode="allow", tools=["x"]
            )
        assert caught.value.status_code == 422
        assert "Example's own labels decide" in caught.value.message

    async def test_an_unlabelled_entrys_grant_offers_every_tool(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        async with session_factory() as session:
            agent = await session.get(Agent, pt.world.agent.id)
            assert agent is not None
            [grant] = await pt.broker.grants_for(session, agent, Principal.agent_key())
        assert grant["vendor_read_only"] is False
        assert grant["withheld_tools"] == []

    async def test_a_host_that_does_not_hold_levels_is_refused(
        self, session_factory, tmp_path
    ) -> None:
        labelled = await _pass_through(
            session_factory, tmp_path / "l", expires_in=50 * 60, entry=LABELLED
        )
        with pytest.raises(ServiceError) as caught:
            labelled.broker.require_level_enforcement("example", enforces=False)
        assert caught.value.status_code == 403
        assert caught.value.code == "forbidden"
        assert "Update Switch Console" in caught.value.message
        with pytest.raises(ServiceError) as caught_destructive:
            labelled.broker.require_level_enforcement(
                "example", enforces=True, enforces_destructive=False
            )
        assert caught_destructive.value.status_code == 403
        labelled.broker.require_level_enforcement(
            "example", enforces=True, enforces_destructive=True
        )

    async def test_an_unlabelled_entry_asks_nothing_of_the_host(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(session_factory, tmp_path / "c", expires_in=50 * 60)
        pt.broker.require_level_enforcement("example", enforces=False)


class TestToolLevels:
    async def test_each_level_follows_the_vendors_labels(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LABELLED
        )
        pt.vendor.labels = {
            "search_items": True,
            "update_item": False,
            "move_money": True,
        }
        async with session_factory() as session:
            levels = await pt.broker.tool_levels(
                session, owner_id=pt.world.owner.id, service="example"
            )
        assert levels == {
            "read": ["search_items"],
            "write": ["update_item"],
            "destructive": [],
            "never": ["move_money"],
        }
        [(token, url)] = pt.vendor.labels_read
        assert token == "owner_access_0"
        assert url.startswith("https://")

    async def test_an_entry_with_its_own_lists_has_none_to_read(
        self, session_factory, tmp_path
    ) -> None:
        pt = await _pass_through(
            session_factory, tmp_path / "c", expires_in=50 * 60, entry=LISTED
        )
        with pytest.raises(ServiceError) as caught:
            async with session_factory() as session:
                await pt.broker.tool_levels(
                    session, owner_id=pt.world.owner.id, service="example"
                )
        assert caught.value.status_code == 422
        assert pt.vendor.labels_read == []


async def _reconnect(
    pt: PassThrough, session_factory, *, account_id: str
) -> str | None:
    """Connect `example` again for Ada, with a new sign-in to `account_id`."""
    async with session_factory() as session:
        return await pt.broker.connect(
            session,
            user_id=pt.world.owner.id,
            service="example",
            consent="write",
            granted_scopes=["read:items", "write:items"],
            account_id=account_id,
            external_identity="ada@example.test",
            secret=ConnectionSecret(
                {
                    "access_token": "owner_access_new",
                    "expires_at": time.time() + 50 * 60,
                    "refresh_token": "owner_refresh_new",
                }
            ),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )


def _workspace_refusal(name: str) -> str:
    return (
        f"{name} is not enabled in this workspace. Ask a workspace admin; they "
        "switch it on under Connectors in Switch Console."
    )


class Gated:
    """A broker with the workspace switch wired, over the shipped catalog and
    `example`, a pass-through OAuth vendor. Ada owns `builder`, connected to
    GitHub and `example` and granted both."""

    def __init__(
        self,
        broker: ServiceBroker,
        github: FakeVendor,
        example: FakeVendor,
        world: World,
    ) -> None:
        self.broker = broker
        self.github = github
        self.example = example
        self.world = world


def _write_telemetry(root: Path) -> None:
    """`telemetry`, a service connected with a key that never expires."""
    directory = root / "telemetry"
    (directory / "skill").mkdir(parents=True)
    (directory / "connection.yaml").write_text(
        API_KEY_ENTRY.replace("slug: example", "slug: telemetry")
        .replace("name: Example", "name: Telemetry")
        .replace("    - name: example\n", "    - name: telemetry\n")
    )
    (directory / "skill" / "SKILL.md").write_text(
        "---\nname: telemetry\ndescription: Query telemetry.\n---\n\nUse the tools.\n"
    )


async def _gated(
    session_factory: async_sessionmaker[AsyncSession],
    root: Path,
    *,
    gate: bool,
    disabled: dict[str, str] | None = None,
) -> Gated:
    github = FakeVendor()
    example = FakeVendor()
    example.pass_through = True
    example.revocable = False
    pass_through_catalog(root)
    _write_telemetry(root)
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=load_catalog(root),
        adapters={"github": github, "example": example},
        organization_apps=None,
        disabled=disabled or {},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=gate,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    world = await _world(session_factory)
    async with session_factory() as session:
        await STORE.save_connection(
            session,
            user_id=world.owner.id,
            service="example",
            consent="write",
            granted_scopes=["read:items", "write:items"],
            account_id="acct-1",
            external_identity="ada@example.test",
            encrypted_secret=TEST_KEYRING.encrypt(
                json.dumps(
                    {
                        "access_token": "owner_access_0",
                        "expires_at": time.time() + 50 * 60,
                        "refresh_token": "owner_refresh_0",
                    }
                )
            ),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )
        await STORE.save_grant(
            session,
            agent_id=world.agent.id,
            owner_id=world.owner.id,
            service="example",
            access="write",
            tool_mode="deny",
            tools=[],
            resources={},
            chosen_resources={},
            account_id="acct-1",
            created_by=world.owner.id,
            destructive_mode="off",
            allowed_destructive_tools=[],
        )
        await session.commit()
    return Gated(broker, github, example, world)


async def _off_by_default(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == TENANT_ZERO_ID)
            .values(services_on_by_default=False)
        )
        await session.commit()


async def _switch(
    session_factory: async_sessionmaker[AsyncSession],
    service: str,
    enabled: bool,
    admin_id: str,
) -> None:
    async with session_factory() as session:
        await WorkspaceServiceStore().set_enabled(session, service, enabled, admin_id)
        await session.commit()


async def _issue_github(g: Gated, session_factory) -> None:
    await _issue(g.broker, session_factory, g.world.agent.id)


async def _set_grant_github(g: Gated, session_factory) -> None:
    async with session_factory() as session:
        agent = await session.get(Agent, g.world.agent.id)
        assert agent is not None
        await g.broker.set_grant(
            session,
            agent=agent,
            actor_id=g.world.owner.id,
            service="github",
            access="read",
            tool_mode=None,
            tools=None,
            resources=RESOURCES,
        )


NEW_GITHUB_SIGN_IN = {**_secret(expires_in=3600), "access_token": "gho_access_new"}
NEW_EXAMPLE_SIGN_IN = {
    "access_token": "owner_access_new",
    "expires_at": time.time() + 3600,
    "refresh_token": "owner_refresh_new",
}
TELEMETRY_KEY = {"api_key": "k", "region": "eu.example.test"}


async def _connect_github(g: Gated, session_factory) -> None:
    async with session_factory() as session:
        await g.broker.connect(
            session,
            user_id=g.world.owner.id,
            service="github",
            consent="write",
            granted_scopes=[],
            account_id="1001",
            external_identity="ada-gh",
            secret=ConnectionSecret(dict(NEW_GITHUB_SIGN_IN)),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )


async def _connect_key(g: Gated, session_factory) -> None:
    async with session_factory() as session:
        await g.broker.connect(
            session,
            user_id=g.world.owner.id,
            service="telemetry",
            consent="write",
            granted_scopes=[],
            account_id="acct-1",
            external_identity="Telemetry key · eu.example.test",
            secret=ConnectionSecret(dict(TELEMETRY_KEY)),
            oauth_client_id=None,
            method="keys",
            choices={},
        )


async def _relink_oauth(g: Gated, session_factory) -> None:
    async with session_factory() as session:
        await g.broker.connect(
            session,
            user_id=g.world.owner.id,
            service="example",
            consent="write",
            granted_scopes=["read:items", "write:items"],
            account_id="acct-1",
            external_identity="ada@example.test",
            secret=ConnectionSecret(dict(NEW_EXAMPLE_SIGN_IN)),
            oauth_client_id=None,
            method="oauth",
            choices={},
        )


# Each entry point, the service it acts on, and that service's name.
ENTRY_POINTS = {
    "issue": (_issue_github, "github", "GitHub"),
    "set_grant": (_set_grant_github, "github", "GitHub"),
    "connect_github": (_connect_github, "github", "GitHub"),
    "relink_oauth": (_relink_oauth, "example", "Example"),
}


class TestWorkspaceSwitch:
    @pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
    @pytest.mark.parametrize(
        ("gate", "row", "on_by_default"),
        [(False, False, False), (True, None, True)],
        ids=["gate_off_row_off", "gate_on_no_row_on_by_default"],
    )
    async def test_allowed(
        self, session_factory, tmp_path, entry_point, gate, row, on_by_default
    ) -> None:
        call, service, _ = ENTRY_POINTS[entry_point]
        g = await _gated(session_factory, tmp_path / "c", gate=gate)
        if not on_by_default:
            await _off_by_default(session_factory)
        if row is not None:
            await _switch(session_factory, service, row, g.world.owner.id)
        await call(g, session_factory)

    @pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
    async def test_off_by_default_every_service_is_off_until_an_admin_switches_it_on(
        self, session_factory, tmp_path, entry_point
    ) -> None:
        call, service, name = ENTRY_POINTS[entry_point]
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _off_by_default(session_factory)
        async with session_factory() as session:
            assert await g.broker.workspace_disabled(session) == set(g.broker._catalog)

        with pytest.raises(ServiceError) as caught:
            await call(g, session_factory)
        assert (caught.value.status_code, caught.value.code) == (403, "forbidden")
        assert caught.value.message == _workspace_refusal(name)

        await _switch(session_factory, service, True, g.world.owner.id)
        await call(g, session_factory)

    @pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
    async def test_switched_off_in_the_workspace_is_refused_naming_who_and_where(
        self, session_factory, tmp_path, entry_point
    ) -> None:
        call, service, name = ENTRY_POINTS[entry_point]
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _switch(session_factory, service, False, g.world.owner.id)
        before = await _all_connections(session_factory)

        with pytest.raises(ServiceError) as caught:
            await call(g, session_factory)

        refused = caught.value
        assert (refused.status_code, refused.code, refused.retryable) == (
            403,
            "forbidden",
            False,
        )
        assert refused.message == _workspace_refusal(name)
        assert g.github.issued == [] and g.github.refreshes == 0
        assert g.github.checked == []
        assert await _all_connections(session_factory) == before

    @pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
    async def test_the_servers_own_reason_is_checked_first(
        self, session_factory, tmp_path, entry_point
    ) -> None:
        call, service, _ = ENTRY_POINTS[entry_point]
        g = await _gated(
            session_factory,
            tmp_path / "c",
            gate=True,
            disabled={service: "Maintenance"},
        )
        await _switch(session_factory, service, True, g.world.owner.id)
        with pytest.raises(ServiceError) as caught:
            await call(g, session_factory)
        assert caught.value.message == "Maintenance"
        # A grant reads the server's switch as unavailable, as it always has.
        assert caught.value.status_code == (422 if entry_point == "set_grant" else 403)

    async def test_a_new_sign_in_refused_by_the_workspace_is_revoked_at_the_vendor(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _switch(session_factory, "example", False, g.world.owner.id)
        with pytest.raises(ServiceError):
            await _relink_oauth(g, session_factory)
        assert [secret.values for secret in g.example.connections_revoked] == [
            NEW_EXAMPLE_SIGN_IN
        ]

        await _switch(session_factory, "github", False, g.world.owner.id)
        with pytest.raises(ServiceError):
            await _connect_github(g, session_factory)
        assert [secret.access_token for secret in g.github.connections_revoked] == [
            "gho_access_new"
        ]

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_a_key_that_never_expires_is_not_stored(
        self, session_factory, tmp_path, enabled
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _switch(session_factory, "telemetry", enabled, g.world.owner.id)
        with pytest.raises(ServiceError) as caught:
            await _connect_key(g, session_factory)
        assert (caught.value.status_code, caught.value.code) == (403, "forbidden")
        assert caught.value.message == (
            "Telemetry only issues keys that never expire, and this Switch server "
            "doesn't allow those."
        )
        assert "telemetry" not in {
            service for service, _, _ in await _all_connections(session_factory)
        }

    async def test_switching_off_keeps_the_grant_and_switching_on_restores_it(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _switch(session_factory, "github", False, g.world.owner.id)

        refused = await _refused(g.broker, session_factory, g.world.agent.id)
        assert (refused.status_code, refused.code) == (403, "forbidden")
        async with session_factory() as session:
            grant = await STORE.get_grant(session, g.world.agent.id, "github")
        assert grant is not None
        assert (grant.id, grant.revision) == (g.world.grant.id, g.world.grant.revision)

        await _switch(session_factory, "github", True, g.world.owner.id)
        token = await _issue(g.broker, session_factory, g.world.agent.id)
        assert token.grant_revision == g.world.grant.revision

    async def test_a_switched_off_service_drops_out_of_the_sessions_grants(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=True)

        async def listed() -> list[str]:
            async with session_factory() as session:
                agent = await session.get(Agent, g.world.agent.id)
                assert agent is not None
                grants = await g.broker.grants_for(
                    session, agent, Principal.agent_key()
                )
            return sorted(grant["service"] for grant in grants)

        assert await listed() == ["example", "github"]
        await _switch(session_factory, "example", False, g.world.owner.id)
        assert await listed() == ["github"]
        await _switch(session_factory, "example", True, g.world.owner.id)
        assert await listed() == ["example", "github"]

    async def test_with_the_gate_off_a_row_changes_nothing(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=False)
        await _switch(session_factory, "example", False, g.world.owner.id)
        async with session_factory() as session:
            agent = await session.get(Agent, g.world.agent.id)
            assert agent is not None
            grants = await g.broker.grants_for(session, agent, Principal.agent_key())
            assert await g.broker.workspace_disabled(session) == set()
        assert sorted(grant["service"] for grant in grants) == ["example", "github"]

    async def test_disconnecting_a_service_switched_off_still_works(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=True)
        await _switch(session_factory, "github", False, g.world.owner.id)
        async with session_factory() as session:
            await g.broker.disconnect(session, g.world.owner.id, "github")
        assert await _connection(session_factory, g.world.owner.id) is None
        assert len(g.github.connections_revoked) == 1


class TestSessionGrants:
    """A session is given a grant only where a token for it would be issued,
    so it never holds tools whose every call is refused."""

    async def _listed(self, g: Gated, session_factory) -> list[str]:
        async with session_factory() as session:
            agent = await session.get(Agent, g.world.agent.id)
            assert agent is not None
            grants = await g.broker.grants_for(session, agent, Principal.agent_key())
        return sorted(grant["service"] for grant in grants)

    async def test_a_service_switched_off_on_the_server_is_left_out(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(
            session_factory,
            tmp_path / "c",
            gate=False,
            disabled={"example": "Maintenance"},
        )

        assert await self._listed(g, session_factory) == ["github"]
        refused = await _refused(
            g.broker, session_factory, g.world.agent.id, service="example"
        )
        assert refused.message == "Maintenance"

    async def test_a_service_whose_app_is_removed_is_left_out_until_it_is_back(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=False)
        g.broker.replace_adapter("example", None)

        assert await self._listed(g, session_factory) == ["github"]
        refused = await _refused(
            g.broker, session_factory, g.world.agent.id, service="example"
        )
        assert (refused.status_code, refused.code) == (503, "internal")
        assert refused.message == await availability(g.broker, "example")

        g.broker.replace_adapter("example", g.example)
        assert await self._listed(g, session_factory) == ["example", "github"]

    async def test_github_whose_app_cannot_issue_is_left_out(
        self, session_factory, tmp_path
    ) -> None:
        g = await _gated(session_factory, tmp_path / "c", gate=False)
        g.github.can_issue = False

        assert await self._listed(g, session_factory) == ["example"]
        refused = await _refused(g.broker, session_factory, g.world.agent.id)
        assert refused.message == await availability(g.broker, "github")
        assert g.github.issued == []


async def _all_connections(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str]]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(ServiceConnection).order_by(ServiceConnection.service)
        )
        return [(row.service, row.account_id, row.encrypted_secret) for row in rows]


class TestReplacedClient:
    async def _recorded(
        self, session_factory: async_sessionmaker[AsyncSession], world: World, client
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == world.owner.id)
                .values(oauth_client_id=client)
            )
            await session.commit()

    async def test_a_connection_through_a_replaced_client_must_reconnect(
        self, broker, session_factory, vendor
    ) -> None:
        """Told at once, with no vendor call: a refresh token the old client
        issued is no use to the new one."""
        world = await _world(session_factory, expires_in=60)
        await self._recorded(session_factory, world, "old-client")
        vendor.client_id = "new-client"
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        # Read as needing reconnecting before anything asks for a token.
        assert connection.status == "active"
        assert (
            broker.connection_status(
                await standing(broker, connection.service), connection
            )
            == "needs_reauthorization"
        )

        refused = await _refused(broker, session_factory, world.agent.id)

        assert refused.code == CONNECTOR_REVOKED
        assert refused.message == (
            "GitHub was connected through an app Switch no longer uses. "
            "The agent's owner must reconnect GitHub in Switch Console, under "
            "Connectors."
        )
        assert vendor.refreshes == 0 and vendor.issued == []
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert (connection.status, connection.error_code) == (
            "needs_reauthorization",
            CLIENT_REPLACED,
        )

    async def test_the_agent_is_told_the_same_reason_on_every_request(
        self, broker, session_factory, vendor
    ) -> None:
        """Once as the replaced client is found, and again once it is recorded."""
        world = await _world(session_factory, expires_in=60)
        await self._recorded(session_factory, world, "old-client")
        vendor.client_id = "new-client"
        for _ in range(2):
            refused = await _refused(broker, session_factory, world.agent.id)
            assert refused.code == CONNECTOR_REVOKED
            assert refused.message == (
                "GitHub was connected through an app Switch no longer uses. "
                "The agent's owner must reconnect GitHub in Switch Console, under "
                "Connectors."
            )

    async def test_the_owner_is_told_to_reconnect_it_themselves(
        self, broker, session_factory, vendor
    ) -> None:
        """The owner reading their own connection, as GitHub's repository
        picker does: once as the replaced client is found, and again once it
        is recorded."""
        world = await _world(session_factory, expires_in=60)
        await self._recorded(session_factory, world, "old-client")
        vendor.client_id = "new-client"

        for _ in range(2):
            with pytest.raises(ServiceError) as caught:
                async with session_factory() as session:
                    await broker.connection_access_token(
                        session, world.owner.id, "github"
                    )
            assert (caught.value.status_code, caught.value.code) == (
                409,
                CONNECTOR_REVOKED,
            )
            assert caught.value.message == (
                "GitHub was connected through an app Switch no longer "
                "uses. Reconnect GitHub in Switch Console, under Connectors."
            )
        assert vendor.refreshes == 0

    async def test_a_refused_sign_in_tells_the_owner_to_reconnect(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory, expires_in=60)
        vendor.refresh_error = ReauthorizationRequiredError(
            "GitHub refused the sign-in."
        )

        with pytest.raises(ServiceError) as caught:
            async with session_factory() as session:
                await broker.connection_access_token(session, world.owner.id, "github")

        assert caught.value.message == (
            "GitHub refused the sign-in. Reconnect GitHub in Switch Console, "
            "under Connectors."
        )
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert connection.error_code == "refresh_refused"

    async def test_the_same_client_issues_as_before(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await self._recorded(session_factory, world, "example-client")
        vendor.client_id = "example-client"

        token = await _issue(broker, session_factory, world.agent.id)
        assert token.resources == RESOURCES

    async def test_a_disconnect_after_the_app_is_removed_says_why_nothing_was_revoked(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        broker.replace_adapter("github", None)
        async with session_factory() as session:
            warning = await broker.disconnect(session, world.owner.id, "github")
        assert warning == (
            "GitHub is not set up here, so Switch could not revoke "
            "the sign-in. Revoke it at GitHub."
        )
        assert vendor.connections_revoked == []
        assert await _connection(session_factory, world.owner.id) is None

    async def test_a_vendor_that_answers_badly_keeps_the_general_warning(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)

        async def refused(secret: object, method: str) -> None:
            raise ServiceAdapterError("GitHub answered 500.")

        vendor.revoke_connection = refused  # type: ignore[method-assign]
        async with session_factory() as session:
            warning = await broker.disconnect(session, world.owner.id, "github")
        assert warning == (
            "GitHub could not revoke the sign-in. Revoke it in your GitHub settings."
        )

    async def test_an_unrecorded_client_keeps_todays_behaviour(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await self._recorded(session_factory, world, None)
        vendor.client_id = "new-client"

        token = await _issue(broker, session_factory, world.agent.id)
        assert token.resources == RESOURCES
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert (await standing(broker, connection.service)).client_replaced(
            connection
        ) is False


class TestWithdrawnMethod:
    """A connection made in a way its entry no longer offers (keys pasted
    for a service people now sign in to, or paste a token for) must be made
    again, and nothing it holds is used meanwhile."""

    async def _made_by(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.user_id == world.owner.id)
                .values(method="keys")
            )
            await session.commit()

    async def test_reads_as_needing_reconnecting_and_is_refused(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory, expires_in=60)
        await self._made_by(session_factory, world)
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert broker.method_withdrawn(connection) is True
        assert (
            broker.connection_status(
                await standing(broker, connection.service), connection
            )
            == "needs_reauthorization"
        )
        assert broker.reconnect_reason(
            await standing(broker, connection.service), connection
        ) == (
            "method_not_offered",
            "GitHub was connected in a way Switch no longer offers.",
        )

        refused = await _refused(broker, session_factory, world.agent.id)

        assert refused.code == CONNECTOR_REVOKED
        assert refused.message == (
            "GitHub was connected in a way Switch no longer offers. The "
            "agent's owner must reconnect GitHub in Switch Console, under Connectors."
        )
        with pytest.raises(ServiceError) as caught:
            async with session_factory() as session:
                await broker.connection_access_token(session, world.owner.id, "github")
        assert caught.value.message == (
            "GitHub was connected in a way Switch no longer offers. "
            "Reconnect GitHub in Switch Console, under Connectors."
        )
        assert vendor.refreshes == 0 and vendor.issued == []
        # Nothing is recorded: the entry may offer that way again.
        connection = await _connection(session_factory, world.owner.id)
        assert connection is not None
        assert (connection.status, connection.error_code) == ("active", None)

    async def test_a_new_grant_on_it_is_refused(
        self, broker, session_factory, vendor
    ) -> None:
        world = await _world(session_factory)
        await self._made_by(session_factory, world)
        async with session_factory() as session:
            with pytest.raises(ServiceError) as caught:
                await broker.check_grant_terms(
                    session,
                    owner_id=world.owner.id,
                    service="github",
                    access="read",
                    repositories=[],
                )
        assert (caught.value.status_code, caught.value.message) == (
            409,
            "Reconnect GitHub in Switch Console, under Connectors, first.",
        )


# `example` at a vendor that, as Google does, ends every sign-in of an account
# in a grant when one is revoked, and the tokens they issued.
ENDS_GRANT = ENDS_TOKENS.replace(
    "    revocation_ends_tokens: true\n",
    "    revocation_ends_tokens: true\n    revocation_ends_grant: true\n",
)
assert ENDS_GRANT != ENDS_TOKENS


def _google_client(project: str, client: str) -> str:
    return f"{project}-{client}.apps.googleusercontent.com"


class TestSharedGrant:
    """Google revokes an account's whole grant to a Cloud project, whichever
    of the project's clients a sign-in went through: two services whose
    clients share a project are one grant."""

    async def _both(
        self, session_factory, root: Path, example_client: str, other_client: str
    ) -> tuple[ServiceBroker, dict[str, FakeVendor], User]:
        broker, vendors, owner = await _two_pass_through(
            session_factory, root, entries=(ENDS_GRANT, _as_other(ENDS_GRANT))
        )
        vendors["example"].client_id = example_client
        vendors["other"].client_id = other_client
        return broker, vendors, owner

    async def test_a_disconnect_keeps_the_grant_another_service_holds(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await self._both(
            session_factory,
            tmp_path / "c",
            _google_client("111111111111", "workspace"),
            _google_client("111111111111", "bigquery"),
        )
        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "example")
        assert vendors["example"].connections_revoked == []
        assert warning is not None
        assert (
            "Your Example sign-in stays active, because Other still uses it. It "
            "ends when you disconnect it too." in warning
        )
        # Nothing ended the tokens already handed out, so they are named.
        assert (
            "Example token agents had before this change may stay valid on" in warning
        )
        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "other")
        assert len(vendors["other"].connections_revoked) == 1
        assert warning is None

    async def test_a_disconnect_revokes_where_the_projects_differ(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await self._both(
            session_factory,
            tmp_path / "c",
            _google_client("111111111111", "workspace"),
            _google_client("222222222222", "bigquery"),
        )
        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "example")
        assert len(vendors["example"].connections_revoked) == 1
        assert warning is None

    async def test_a_disconnect_revokes_where_the_accounts_differ(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await self._both(
            session_factory,
            tmp_path / "c",
            _google_client("111111111111", "workspace"),
            _google_client("111111111111", "bigquery"),
        )
        async with session_factory() as session:
            await session.execute(
                update(ServiceConnection)
                .where(ServiceConnection.service == "other")
                .values(account_id="acct-2")
            )
            await session.commit()
        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "example")
        assert len(vendors["example"].connections_revoked) == 1
        assert warning is None

    async def test_other_vendors_grants_are_one_client_of_one_service(
        self, session_factory, tmp_path
    ) -> None:
        """Only a Google client names its project: elsewhere two services'
        grants are apart, even through clients with the same id."""
        broker, vendors, owner = await self._both(
            session_factory, tmp_path / "c", "the-client", "the-client"
        )
        async with session_factory() as session:
            warning = await broker.disconnect(session, owner.id, "example")
        assert len(vendors["example"].connections_revoked) == 1
        assert warning is None

    async def test_removing_a_member_revokes_a_shared_grant_once(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await self._both(
            session_factory,
            tmp_path / "c",
            _google_client("111111111111", "workspace"),
            _google_client("111111111111", "bigquery"),
        )
        async with session_factory() as session:
            removed = await broker.remove_connections(session, owner.id)
            await session.commit()
            warning = await broker.finish_disconnect(session, owner.id, removed)
        revoked = len(vendors["example"].connections_revoked) + len(
            vendors["other"].connections_revoked
        )
        assert revoked == 1
        # The one revocation ended both services' tokens.
        assert warning is None

    async def test_a_reconnect_keeps_the_grant_another_service_holds(
        self, session_factory, tmp_path
    ) -> None:
        broker, vendors, owner = await self._both(
            session_factory,
            tmp_path / "c",
            _google_client("111111111111", "workspace"),
            _google_client("111111111111", "bigquery"),
        )
        async with session_factory() as session:
            await broker.connect(
                session,
                user_id=owner.id,
                service="example",
                consent="write",
                granted_scopes=["read:items", "write:items"],
                account_id="acct-2",
                external_identity="ada@other.test",
                secret=ConnectionSecret(
                    {
                        "access_token": "owner_access_new",
                        "expires_at": time.time() + 50 * 60,
                        "refresh_token": "owner_refresh_new",
                    }
                ),
                oauth_client_id=None,
                method="oauth",
                choices={},
            )
        # Example moved to another account; its old sign-in shares acct-1's
        # grant with Other, which revoking it would end.
        assert vendors["example"].connections_revoked == []
