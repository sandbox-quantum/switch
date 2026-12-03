"""The exemption from row-level security, asked of a role the policies apply to.

Everything here runs against `rls_harness.restricted`, never `session_factory`
or `rls_harness.owner`. That is not a preference: the owner is exempt from
every policy in this schema by ownership, so a test of the exemption asked of
the owner passes whether or not the exemption exists.

**Every arrangement leaves the table it reads populated.** Postgres does not
evaluate a policy for a scan that yields no rows, so a "the policy refuses
this" assertion against an empty table is satisfied by a database with no
policies in it at all. Two of the nineteen call sites this exemption was built
for were invisible for exactly that reason — they returned nothing, silently,
until a row existed — so the rule is written down here rather than left to
whoever adds the next test.

Five things are pinned:

- **the catalogue**: the functions installed are exactly `TENANT_LOOKUPS`, and
  each one is `SECURITY DEFINER`, `STABLE`, and carries a search path that a
  temporary table cannot shadow;
- **the behaviour**: each answers correctly for the restricted role, against
  two tenants, where the equivalent ordinary read answers nothing;
- **the boundary**: they return tenant ids and never rows, and the tables they
  read are still refused to the same role in the same session;
- **what that boundary does not cover**: `users` carries no tenant and so no
  policy, which makes the whole user-to-tenant membership graph readable with
  nothing bound. Written down as a deliberate property rather than left to be
  found, because the shorter statement of the boundary — "the tenant of an
  identifier you already hold" — reads as though it were covered;
- **the constraint they rest on**: no scoped table has `force row level
  security`, which would take the ownership exemption away from them and leave
  nothing in the process able to resolve a credential.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import switch_core
from switch_core.db.audit_history_ddl import PURGE_FUNCTION_NAME
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentControllerOperation,
    AgentEventRow,
    AgentPositionTicket,
    AgentRuntimeState,
    ApiKey,
    ApprovalRequest,
    Client,
    CollaborationBridge,
    Invitation,
    MessagingInstall,
    Organization,
    OrganizationMember,
    PendingAttachmentGroup,
    PendingDecision,
    PersonErasure,
    Room,
    RoomSchedule,
    Tenant,
    TenantJoinDomain,
    TenantMember,
    User,
)
from switch_core.db.tenant_lookup import (
    SECURE_SEARCH_PATH,
    TENANT_LOOKUPS,
    TENANT_LOOKUPS_BY_NAME,
    all_organization_ids,
    all_tenant_ids,
    create_lookup_ddl,
    tenant_of_agent_oauth_client,
    tenant_of_api_key,
    tenant_of_collaboration_bridge,
    tenant_of_invitation,
    tenant_of_messaging_install,
    tenant_of_room,
    tenants_bindable_by_user,
    tenants_inviting_email,
    tenants_of_organization,
    tenants_of_user,
    tenants_open_to_domain,
    tenants_with_active_runtime_states,
    tenants_with_agent_events_before,
    tenants_with_approvals_due,
    tenants_with_due_attachment_groups,
    tenants_with_login_checks_to_sweep,
    tenants_with_open_erasures,
    tenants_with_pending_decisions,
    tenants_with_room_schedules_due,
)
from switch_core.management.login_check_sweep import sweep_login_checks
from switch_core.management.service import CHECK_LOGIN_KIND
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant

# The revision that installs the exemption for a database built by Alembic.
_LOOKUP_REVISION = "9c41a7b0e5d8"

# What a later revision took back out, and which one did it. A migration is
# a record of a change that already happened, so `9c41a7b0e5d8` still names
# every function it created; the live module names what the schema holds
# today. The two agree only once the drops between them are accounted for,
# and naming the revision here is what keeps 'we removed it from the module'
# from passing as 'we removed it from the database'.
_DROPPED_SINCE = {
    "tenant_of_client": "b1d7c4f0a92e",
    "tenant_of_server_connector": "e223eae63078",
}

# The same bookkeeping in the other direction: a lookup the live module names
# that `9c41a7b0e5d8` never created, and the revision that did create it. The
# frozen-copy comparison below has to know about both to stay exact — without
# these entries the only way to keep it green would be to loosen it to a subset
# check, and a subset check passes for a lookup that exists in the module and
# in no migration at all, which is a deployment whose invitation acceptance —
# or whose inbound webhook — cannot resolve a tenant with the whole suite green.
_ADDED_SINCE = {
    "tenant_of_invitation": "5daaea6b674d",
    "tenant_of_messaging_install": "c8a4e21f6d30",
    "tenants_of_cloud_machine": "b6e1c9d4a7f2",
    "tenants_inviting_email": "4b8e2d61c9f7",
    "tenants_open_to_domain": "7d3f5a19e2c8",
    "tenant_of_sign_in_flow": "e5956cbd3bdc",
    "tenants_bindable_by_user": "5c2e8f17a9d4",
    "all_organization_ids": "10f6d02ac5bc",
    "directory_organizations_of_user": "f2b8d6c1a4e9",
    "directory_organizations": "a7c3e9f15b20",
    "tenants_of_organization": "c3d9a1f7b246",
    "tenants_with_pending_decisions": "689d7d8ff913",
    "tenants_with_due_attachment_groups": "6ad4b2e3b0ea",
    "tenants_with_active_runtime_states": "6ad4b2e3b0ea",
    "tenants_with_open_erasures": "6ad4b2e3b0ea",
    "tenants_with_agent_events_before": "6ad4b2e3b0ea",
    "tenants_with_approvals_due": "6ad4b2e3b0ea",
    "tenants_with_room_schedules_due": "6ad4b2e3b0ea",
    "tenants_with_login_checks_to_sweep": "97c3f0f0fe7e",
}

# A third kind of change, and the quietest: a lookup whose body a later
# revision replaced. Creation and removal both show up as a function that is
# there or is not; a redefinition leaves a function of the right name and
# signature answering a different question, which nothing about the shape of
# the schema reveals. So the revision that last wrote the body is named here
# and compared against the module, while the creating revision above goes on
# owning the drop.
_REDEFINED_SINCE = {
    "tenant_of_messaging_install": "a7f2c3e9b481",
    "tenants_bindable_by_user": "e2c7a94f1b38",
}


def _revision_module(revision: str) -> ModuleType:
    """One revision module, loaded through Alembic.

    Alembic's own loader rather than an `importlib` call on a path, so this
    finds the file the same way a deployment would and fails the same way if
    the revision were renamed or removed.
    """
    core = Path(switch_core.__file__).resolve().parents[1]
    config = Config(str(core / "alembic.ini"))
    config.set_main_option("script_location", str(core / "switch_core" / "migrations"))
    return ScriptDirectory.from_config(config).get_revision(revision).module


def _migration_module() -> ModuleType:
    """The revision that installed the exemption."""
    return _revision_module(_LOOKUP_REVISION)


class _Fixture:
    """The ids two populated tenants leave behind, for the assertions below."""

    def __init__(self) -> None:
        self.tenant_a: str = ""
        self.tenant_b: str = ""
        self.client_a: str = ""
        self.room_a: str = ""
        self.bridge_a: str = ""
        self.key_hash_a: str = ""
        self.workspace_a: str = ""
        self.workspace_b: str = ""
        self.oauth_client_a: str = ""
        self.user_a: str = ""
        self.user_in_both: str = ""
        self.invitation_token_hash_a: str = ""
        self.invitation_token_hash_b: str = ""


async def _room_and_agent(harness: RLSHarness, tenant_id: str) -> tuple[str, str]:
    """The room and agent `_two_populated_tenants` left in `tenant_id`."""
    async with harness.owner() as session:
        room_id = await session.scalar(
            select(Room.id).where(Room.tenant_id == tenant_id)
        )
        agent_id = await session.scalar(
            select(Agent.id).where(Agent.tenant_id == tenant_id)
        )
    assert room_id is not None and agent_id is not None
    return room_id, agent_id


CHECK = "provider.check_login"


async def _extra_tenant(harness: RLSHarness, fixture: _Fixture) -> str:
    """A third tenant, with only the person who is in both of the others."""
    tenant_id = f"tenant-c-{uuid.uuid4().hex[:8]}"
    async with harness.owner() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.flush()
        session.add(
            TenantMember(
                tenant_id=tenant_id, user_id=fixture.user_in_both, role="member"
            )
        )
        await session.commit()
    return tenant_id


async def _login_checks(
    harness: RLSHarness,
    user_id: str,
    checks: list[tuple[str, str, str, dict, datetime]],
) -> list[str]:
    """Controller operations, each `(tenant, kind, state, params,
    created_at)`, on one controller per tenant. Their ids, in order."""
    controllers: dict[str, str] = {}
    ids: list[str] = []
    async with harness.owner() as session:
        for tenant_id, kind, state, params, created_at in checks:
            if tenant_id not in controllers:
                controller = AgentController(
                    tenant_id=tenant_id, owner_id=user_id, name="box", kind="console"
                )
                session.add(controller)
                await session.flush()
                controllers[tenant_id] = controller.id
            operation = AgentControllerOperation(
                tenant_id=tenant_id,
                controller_id=controllers[tenant_id],
                kind=kind,
                params=params,
                state=state,
                created_by=user_id,
                created_at=created_at,
            )
            session.add(operation)
            await session.flush()
            ids.append(operation.id)
        await session.commit()
    return ids


async def _two_populated_tenants(harness: RLSHarness) -> _Fixture:
    """Two tenants, each with a full set of the rows the lookups read.

    Both tenants are populated rather than just the one under test, because
    the question every lookup answers is "which of them", and a single-tenant
    arrangement cannot tell a correct answer apart from the only answer
    available. Written through the owner: creating a second `tenants` row is
    necessarily a system operation, since that table's policy compares on `id`
    and no session can be bound to two tenants at once.
    """
    fixture = _Fixture()
    suffix = uuid.uuid4().hex[:8]
    fixture.tenant_a = f"tenant-a-{suffix}"
    fixture.tenant_b = f"tenant-b-{suffix}"
    fixture.oauth_client_a = f"oauth-{suffix}"
    fixture.key_hash_a = f"hash-a-{suffix}"
    fixture.workspace_a = f"T-a-{suffix}"
    fixture.workspace_b = f"T-b-{suffix}"

    async with harness.owner() as session:
        for tenant_id in (fixture.tenant_a, fixture.tenant_b):
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.flush()

        user_a = User(name="A", email=f"a-{suffix}@example.test", role="user")
        user_both = User(name="Both", email=f"both-{suffix}@example.test", role="user")
        session.add_all([user_a, user_both])
        await session.flush()
        fixture.user_a, fixture.user_in_both = user_a.id, user_both.id
        session.add_all(
            [
                TenantMember(
                    tenant_id=fixture.tenant_a, user_id=user_a.id, role="member"
                ),
                TenantMember(
                    tenant_id=fixture.tenant_a, user_id=user_both.id, role="member"
                ),
                TenantMember(
                    tenant_id=fixture.tenant_b, user_id=user_both.id, role="member"
                ),
            ]
        )

        for tenant_id, tag in ((fixture.tenant_a, "a"), (fixture.tenant_b, "b")):
            client = Client(
                tenant_id=tenant_id,
                transport_user_id=f"@client-{tag}-{suffix}:test",
                display_name=f"client {tag}",
                type="agent",
            )
            room = Room(
                tenant_id=tenant_id,
                transport_room_id=f"!room-{tag}-{suffix}:test",
                name=f"room {tag}",
                description="",
            )
            key = ApiKey(
                tenant_id=tenant_id,
                user_id=user_both.id,
                key_hash=f"hash-{tag}-{suffix}",
                encrypted_key="x",
                label=f"key {tag}",
                type="agent",
            )
            session.add_all([client, room, key])
            await session.flush()
            bridge = CollaborationBridge(
                tenant_id=tenant_id,
                type="slack",
                display_name=f"bridge {tag}",
                status="active",
                connection_config={},
                client_id=client.id,
            )
            session.add(bridge)
            invitation = Invitation(
                tenant_id=tenant_id,
                role="member",
                email=None,
                token_hash=f"invitation-hash-{tag}-{suffix}",
                expires_at=datetime.now(UTC) + timedelta(days=1),
                uses_remaining=1,
                created_by=user_both.id,
            )
            session.add(invitation)
            session.add(
                MessagingInstall(
                    tenant_id=tenant_id,
                    platform="slack",
                    external_workspace_id=f"T-{tag}-{suffix}",
                    encrypted_bot_token="x",
                    scopes="chat:write",
                    status="active",
                    installed_by_user_id=user_both.id,
                )
            )
            session.add(
                Agent(
                    tenant_id=tenant_id,
                    name=f"agent-{tag}-{suffix}",
                    description="",
                    owner_id=user_both.id,
                    client_id=client.id,
                    api_key_id=key.id,
                    agent_type="always_on",
                    integration_profile={"connection_model": "always_on"},
                    connector_type="test",
                    oauth_client_id=(
                        fixture.oauth_client_a if tag == "a" else f"oauth-b-{suffix}"
                    ),
                )
            )
            await session.flush()
            if tag == "a":
                fixture.client_a = client.id
                fixture.room_a = room.id
                fixture.bridge_a = bridge.id
                fixture.invitation_token_hash_a = invitation.token_hash
            else:
                fixture.invitation_token_hash_b = invitation.token_hash
        await session.commit()
    return fixture


class TestTheCatalogueIsWhatIsInstalled:
    async def test_every_lookup_exists_and_nothing_else_does(
        self, rls_harness: RLSHarness
    ) -> None:
        """The set of exempt functions in the database is exactly the list in
        `db/tenant_lookup.py`, plus the audit-history purge
        (`db/audit_history_ddl.py`), which deletes rather than looks up and
        so is not a lookup.

        Both directions matter, and the second more than the first: a
        `SECURITY DEFINER` function nobody has written down is an exemption
        nobody is auditing. `require_tenant_id` is the only other function
        here that is not one, and it is not `SECURITY DEFINER`, which is what
        this test keys on rather than a name.
        """
        async with rls_harness.restricted() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT p.proname
                        FROM pg_proc p
                        JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'public' AND p.prosecdef
                        """
                    )
                )
            ).scalars()
            installed = set(rows)
        assert installed == {lookup.name for lookup in TENANT_LOOKUPS} | {
            PURGE_FUNCTION_NAME
        }

    async def test_each_one_is_stable_and_cannot_have_its_tables_shadowed(
        self, rls_harness: RLSHarness
    ) -> None:
        """`STABLE` so the planner evaluates it once rather than per row, and
        a `search_path` with `pg_temp` last so a role able to create a
        temporary table cannot put its own `tenants` in front of the real one
        and have a function running as the owner read it."""
        async with rls_harness.restricted() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT p.proname, p.provolatile::text, p.proconfig
                        FROM pg_proc p
                        JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'public' AND p.prosecdef
                          AND p.proname = ANY(:names)
                        """
                    ),
                    {"names": [lookup.name for lookup in TENANT_LOOKUPS]},
                )
            ).all()
        assert len(rows) == len(TENANT_LOOKUPS)
        for name, volatility, config in rows:
            assert volatility == "s", f"{name} is not STABLE"
            assert config is not None, f"{name} sets no search_path"
            paths = [entry for entry in config if entry.startswith("search_path=")]
            assert paths, f"{name} sets no search_path: {config}"
            assert paths[0].endswith("pg_temp"), (
                f"{name} does not put pg_temp last in its search_path: {paths[0]}"
            )

    async def test_no_scoped_table_forces_row_level_security(
        self, rls_harness: RLSHarness
    ) -> None:
        """The constraint the whole exemption rests on.

        `SECURITY DEFINER` is only half of why these functions can read across
        tenants: the other half is that they run as the schema owner, and
        Postgres exempts an owner from its own tables' policies *unless* the
        table sets `force row level security`. Setting it anywhere would leave
        nothing in the process able to answer "which tenant is this
        credential in", so every request would fail to authenticate. Boot
        refuses to start for the same reason (`db/runtime_role.py`); this
        catches it in CI, where the schema is actually built.
        """
        async with rls_harness.restricted() as session:
            forced = (
                await session.execute(
                    text(
                        """
                        SELECT c.relname
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND c.relforcerowsecurity
                        """
                    )
                )
            ).scalars()
        assert list(forced) == []


class TestWhatTheyAnswer:
    async def test_all_tenant_ids_sees_every_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        found = await all_tenant_ids(rls_harness.restricted)
        assert {fixture.tenant_a, fixture.tenant_b} <= set(found)

    async def test_tenants_of_organization_sees_only_its_workspaces(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        organization_id = f"org-{uuid.uuid4().hex[:8]}"
        async with rls_harness.owner() as session:
            session.add(
                Organization(id=organization_id, slug=organization_id, name="O")
            )
            await session.flush()
            tenant_a = await session.get(Tenant, fixture.tenant_a)
            assert tenant_a is not None
            tenant_a.organization_id = organization_id
            await session.commit()

        assert await tenants_of_organization(
            rls_harness.restricted, organization_id
        ) == [fixture.tenant_a]

    async def test_tenants_with_pending_decisions_sees_only_those_waiting(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        async with rls_harness.owner() as session:
            room_b = await session.scalar(
                select(Room.id).where(Room.tenant_id == fixture.tenant_b)
            )
            assert room_b is not None
            session.add(
                PendingDecision(
                    tenant_id=fixture.tenant_b,
                    room_id=room_b,
                    room_seq=1,
                    message_key="m-1",
                )
            )
            await session.commit()

        found = await tenants_with_pending_decisions(rls_harness.restricted)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_due_attachment_groups_sees_only_those_due(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        now = datetime.now(UTC)
        async with rls_harness.owner() as session:
            for tenant_id, deadline in (
                (fixture.tenant_a, now + timedelta(minutes=5)),
                (fixture.tenant_b, now - timedelta(seconds=1)),
            ):
                room_id, _ = await _room_and_agent(rls_harness, tenant_id)
                session.add(
                    PendingAttachmentGroup(
                        tenant_id=tenant_id,
                        room_id=room_id,
                        group_id="g-1",
                        total=2,
                        from_seq=1,
                        deadline=deadline,
                    )
                )
            await session.commit()

        found = await tenants_with_due_attachment_groups(rls_harness.restricted)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_active_runtime_states_skips_the_idle(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        async with rls_harness.owner() as session:
            for tenant_id, state in (
                (fixture.tenant_a, "idle"),
                (fixture.tenant_b, "working"),
            ):
                room_id, agent_id = await _room_and_agent(rls_harness, tenant_id)
                session.add(
                    AgentRuntimeState(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        room_id=room_id,
                        state=state,
                    )
                )
            await session.commit()

        found = await tenants_with_active_runtime_states(rls_harness.restricted)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_open_erasures_skips_the_finished(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        async with rls_harness.owner() as session:
            session.add_all(
                [
                    PersonErasure(
                        tenant_id=fixture.tenant_a, external_user_ids=[], state="done"
                    ),
                    PersonErasure(
                        tenant_id=fixture.tenant_a,
                        external_user_ids=[],
                        state="failed",
                    ),
                    PersonErasure(
                        tenant_id=fixture.tenant_b,
                        external_user_ids=[],
                        state="running",
                    ),
                ]
            )
            await session.commit()

        found = await tenants_with_open_erasures(rls_harness.restricted)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_agent_events_before_reads_events_and_tickets(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        now = datetime.now(UTC)
        cutoff = now - timedelta(hours=1)
        async with rls_harness.owner() as session:
            for tenant_id, created_at in (
                (fixture.tenant_a, now),
                (fixture.tenant_b, cutoff - timedelta(seconds=1)),
            ):
                room_id, agent_id = await _room_and_agent(rls_harness, tenant_id)
                session.add(
                    AgentEventRow(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        seq=1,
                        room_id=room_id,
                        room_seq=1,
                        type="message",
                        payload={},
                        notifiable=True,
                        created_at=created_at,
                    )
                )
            await session.commit()

        found = await tenants_with_agent_events_before(rls_harness.restricted, cutoff)
        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

        _, agent_a = await _room_and_agent(rls_harness, fixture.tenant_a)
        async with rls_harness.owner() as session:
            session.add(
                AgentPositionTicket(
                    tenant_id=fixture.tenant_a,
                    agent_id=agent_a,
                    position={},
                    created_at=cutoff - timedelta(seconds=1),
                )
            )
            await session.commit()

        found = await tenants_with_agent_events_before(rls_harness.restricted, cutoff)
        assert {fixture.tenant_a, fixture.tenant_b} <= set(found)

    async def test_tenants_with_approvals_due_sees_only_open_expired_requests(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        now = datetime.now(UTC)
        past = now - timedelta(seconds=1)
        async with rls_harness.owner() as session:
            _, agent_a = await _room_and_agent(rls_harness, fixture.tenant_a)
            _, agent_b = await _room_and_agent(rls_harness, fixture.tenant_b)
            for tenant_id, agent_id, request_id, state, expires_at in (
                (
                    fixture.tenant_a,
                    agent_a,
                    "r-future",
                    "open",
                    now + timedelta(hours=1),
                ),
                (fixture.tenant_a, agent_a, "r-never", "open", None),
                (fixture.tenant_a, agent_a, "r-answered", "answered", past),
                (fixture.tenant_b, agent_b, "r-due", "open", past),
            ):
                session.add(
                    ApprovalRequest(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        session_id="s-1",
                        request_id=request_id,
                        turn_id="t-1",
                        kind="approval",
                        title="May I?",
                        options=[],
                        questions=[],
                        state=state,
                        expires_at=expires_at,
                    )
                )
            await session.commit()

        found = await tenants_with_approvals_due(rls_harness.restricted, now)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_room_schedules_due_skips_paused_and_future_runs(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        now = datetime.now(UTC)
        past = now - timedelta(seconds=1)
        async with rls_harness.owner() as session:
            room_a, _ = await _room_and_agent(rls_harness, fixture.tenant_a)
            room_b, _ = await _room_and_agent(rls_harness, fixture.tenant_b)
            for tenant_id, room_id, paused, next_run_at in (
                (fixture.tenant_a, room_a, False, now + timedelta(hours=1)),
                (fixture.tenant_a, room_a, True, past),
                (fixture.tenant_a, room_a, False, None),
                (fixture.tenant_b, room_b, False, past),
            ):
                session.add(
                    RoomSchedule(
                        tenant_id=tenant_id,
                        room_id=room_id,
                        author_id=fixture.user_in_both,
                        agent_ids=[],
                        text="stand-up",
                        cron="0 9 * * *",
                        timezone="UTC",
                        paused=paused,
                        next_run_at=next_run_at,
                    )
                )
            await session.commit()

        found = await tenants_with_room_schedules_due(rls_harness.restricted, now)

        assert fixture.tenant_b in found
        assert fixture.tenant_a not in found

    async def test_tenants_with_login_checks_to_sweep_sees_only_those_to_expire_or_cut(
        self, rls_harness: RLSHarness
    ) -> None:
        """Tenant A has only checks the sweep leaves alone: one still open
        inside the window, one finished with its sealed copy already cut, and
        an open one of another kind. Tenant B has one finished check still
        carrying its sealed login. A tenant whose only check is open past the
        cutoff (C, made here) is named too."""
        fixture = await _two_populated_tenants(rls_harness)
        tenant_c = await _extra_tenant(rls_harness, fixture)
        now = datetime.now(UTC)
        cutoff = now - timedelta(minutes=15)
        await _login_checks(
            rls_harness,
            fixture.user_in_both,
            [
                (
                    fixture.tenant_a,
                    CHECK,
                    "pending",
                    {"provider": "codex", "sealed": {}},
                    now,
                ),
                (fixture.tenant_a, CHECK, "succeeded", {"provider": "codex"}, now),
                (
                    fixture.tenant_a,
                    "agent.restart",
                    "pending",
                    {"sealed": {}},
                    cutoff - timedelta(minutes=1),
                ),
                (
                    fixture.tenant_b,
                    CHECK,
                    "failed",
                    {"provider": "codex", "sealed": {}},
                    now,
                ),
                (
                    tenant_c,
                    CHECK,
                    "claimed",
                    {"provider": "codex"},
                    cutoff - timedelta(minutes=1),
                ),
            ],
        )

        found = await tenants_with_login_checks_to_sweep(
            rls_harness.restricted, CHECK, cutoff
        )

        assert fixture.tenant_b in found
        assert tenant_c in found
        assert fixture.tenant_a not in found

    async def test_the_login_check_sweep_works_as_the_restricted_role(
        self, rls_harness: RLSHarness
    ) -> None:
        """What failed every pass on a box cluster: the sweep, which binds no
        tenant, cutting a finished check's sealed copy and expiring a stale
        open one, as a role the policy applies to. Each in its own workspace;
        the check still inside the window is left as it was."""
        assert CHECK_LOGIN_KIND == CHECK
        fixture = await _two_populated_tenants(rls_harness)
        now = datetime.now(UTC)
        stale = now - timedelta(minutes=16)
        finished, left_open, fresh = await _login_checks(
            rls_harness,
            fixture.user_in_both,
            [
                (
                    fixture.tenant_a,
                    CHECK,
                    "succeeded",
                    {"provider": "codex", "sealed": {"c": 1}},
                    now,
                ),
                (
                    fixture.tenant_b,
                    CHECK,
                    "pending",
                    {"provider": "codex", "sealed": {"c": 2}},
                    stale,
                ),
                (
                    fixture.tenant_b,
                    CHECK,
                    "pending",
                    {"provider": "codex", "sealed": {"c": 3}},
                    now,
                ),
            ],
        )

        await sweep_login_checks(rls_harness.restricted, now)

        async with rls_harness.owner() as session:
            rows = {
                row.id: row
                for row in (
                    await session.scalars(select(AgentControllerOperation))
                ).all()
            }
        assert rows[finished].params == {"provider": "codex"}
        assert rows[left_open].state == "expired"
        assert rows[fresh].state == "pending"
        assert rows[fresh].params == {"provider": "codex", "sealed": {"c": 3}}

    async def test_a_moment_with_no_time_zone_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        with pytest.raises(ValueError, match="no time zone"):
            await tenants_with_approvals_due(
                rls_harness.restricted, datetime(2026, 11, 30, 12, 0)
            )

    async def test_all_organization_ids_sees_every_organization(
        self, rls_harness: RLSHarness
    ) -> None:
        """Including one with no workspace, which no pass over workspaces
        would reach."""
        found_before = set(await all_organization_ids(rls_harness.restricted))
        ids = [f"org-{uuid.uuid4().hex[:8]}" for _ in range(2)]
        async with rls_harness.owner() as session:
            for organization_id in ids:
                session.add(
                    Organization(id=organization_id, slug=organization_id, name="O")
                )
            await session.commit()
        found = set(await all_organization_ids(rls_harness.restricted))
        assert found - found_before == set(ids)

    async def test_the_same_question_asked_the_ordinary_way_sees_one_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        """The measurement that makes the previous test mean something.

        `tenants` carries the same policy as everything else, comparing on
        `id`, so a session bound to a tenant sees exactly its own row — and
        one bound to nothing sees an error rather than every row. Both are
        asserted here so the exemption is measured against the behaviour it
        exists to work around, rather than against nothing.
        """
        fixture = await _two_populated_tenants(rls_harness)
        with tenant_scope(fixture.tenant_a):
            async with rls_harness.restricted() as session:
                visible = (
                    await session.execute(text("SELECT id FROM tenants"))
                ).scalars()
                assert list(visible) == [fixture.tenant_a]

        async with rls_harness.restricted() as session:
            with pytest.raises(DBAPIError) as raised:
                await session.execute(text("SELECT id FROM tenants"))
        assert "app.tenant_id is not set" in str(raised.value)

    async def test_a_membership_resolves_to_its_tenants(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        assert await tenants_of_user(rls_harness.restricted, fixture.user_a) == [
            fixture.tenant_a
        ]
        assert sorted(
            await tenants_of_user(rls_harness.restricted, fixture.user_in_both)
        ) == sorted([fixture.tenant_a, fixture.tenant_b])

    async def test_an_archived_workspace_is_bindable_only_by_its_org_admins(
        self, rls_harness: RLSHarness
    ) -> None:
        """A member keeps the membership row, so `tenants_of_user` still lists
        it and Restore gives the workspace back; only binding it is refused.
        The organization's `org_admin` still binds it, to restore it."""
        fixture = await _two_populated_tenants(rls_harness)
        organization_id = f"org-{uuid.uuid4().hex[:8]}"
        async with rls_harness.owner() as session:
            session.add(
                Organization(id=organization_id, slug=organization_id, name="O")
            )
            await session.flush()
            session.add(
                OrganizationMember(
                    organization_id=organization_id,
                    user_id=fixture.user_in_both,
                    role="org_admin",
                )
            )
            tenant_a = await session.get(Tenant, fixture.tenant_a)
            assert tenant_a is not None
            tenant_a.organization_id = organization_id
            tenant_a.archived_at = datetime.now(UTC)
            await session.commit()

        restricted = rls_harness.restricted
        assert await tenants_bindable_by_user(restricted, fixture.user_a) == []
        assert await tenants_of_user(restricted, fixture.user_a) == [fixture.tenant_a]
        assert await tenants_bindable_by_user(
            restricted, fixture.user_in_both
        ) == sorted([fixture.tenant_a, fixture.tenant_b])

        async with rls_harness.owner() as session:
            tenant_a = await session.get(Tenant, fixture.tenant_a)
            assert tenant_a is not None
            tenant_a.archived_at = None
            await session.commit()

        assert await tenants_bindable_by_user(restricted, fixture.user_a) == [
            fixture.tenant_a
        ]

    async def test_an_api_key_hash_resolves_to_its_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        suffix = fixture.key_hash_a.rsplit("-", 1)[-1]
        assert (
            await tenant_of_api_key(rls_harness.restricted, f"hash-a-{suffix}")
            == fixture.tenant_a
        )
        assert (
            await tenant_of_api_key(rls_harness.restricted, f"hash-b-{suffix}")
            == fixture.tenant_b
        )

    async def test_an_unknown_key_resolves_to_nothing_rather_than_raising(
        self, rls_harness: RLSHarness
    ) -> None:
        """An unrecognised bearer token is a 401, not a 500. The middleware
        stops here and never issues the second, scoped query, which is also
        what keeps an unauthenticated flood to one round trip."""
        await _two_populated_tenants(rls_harness)
        assert await tenant_of_api_key(rls_harness.restricted, "no-such-hash") is None

    async def test_a_room_and_bridge_resolve_to_their_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        restricted = rls_harness.restricted
        assert await tenant_of_room(restricted, fixture.room_a) == fixture.tenant_a
        assert (
            await tenant_of_collaboration_bridge(restricted, fixture.bridge_a)
            == fixture.tenant_a
        )

    async def test_an_invitation_token_hash_resolves_to_its_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        assert (
            await tenant_of_invitation(
                rls_harness.restricted, fixture.invitation_token_hash_a
            )
            == fixture.tenant_a
        )
        assert (
            await tenant_of_invitation(
                rls_harness.restricted, fixture.invitation_token_hash_b
            )
            == fixture.tenant_b
        )

    async def test_an_unknown_invitation_token_resolves_to_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        """An invitation link nobody minted is a 404, not a 500 — same shape
        as an unrecognised bearer token."""
        await _two_populated_tenants(rls_harness)
        assert (
            await tenant_of_invitation(rls_harness.restricted, "no-such-hash") is None
        )

    async def test_an_address_resolves_to_the_tenants_with_live_invitations_for_it(
        self, rls_harness: RLSHarness
    ) -> None:
        """Only live invitations count, the address matches in any case, and
        a tenant with several answers once. Tenant B's invitations to the
        address are all dead in a different way, so it must not appear."""
        fixture = await _two_populated_tenants(rls_harness)
        address = f"invitee-{uuid.uuid4().hex[:8]}@example.test"
        now = datetime.now(UTC)
        live: dict[str, object] = {
            "expires_at": now + timedelta(days=1),
            "uses_remaining": 1,
        }
        rows = [
            (fixture.tenant_a, address.upper(), live),
            (fixture.tenant_a, address, live),
            (fixture.tenant_b, address, {**live, "revoked_at": now}),
            (
                fixture.tenant_b,
                address,
                {**live, "expires_at": now - timedelta(minutes=1)},
            ),
            (fixture.tenant_b, address, {**live, "uses_remaining": 0}),
            (fixture.tenant_b, f"other-{address}", live),
        ]
        async with rls_harness.owner() as session:
            for tenant_id, email, state in rows:
                session.add(
                    Invitation(
                        tenant_id=tenant_id,
                        role="member",
                        email=email,
                        token_hash=uuid.uuid4().hex,
                        created_by=fixture.user_in_both,
                        **state,
                    )
                )
            await session.commit()

        assert await tenants_inviting_email(rls_harness.restricted, address) == [
            fixture.tenant_a
        ]
        assert (
            await tenants_inviting_email(rls_harness.restricted, "nobody@example.test")
            == []
        )

    async def test_a_domain_resolves_to_the_tenants_open_to_it(
        self, rls_harness: RLSHarness
    ) -> None:
        """The domain matches in any case, and only the tenants open to it
        answer."""
        fixture = await _two_populated_tenants(rls_harness)
        domain = f"open-{uuid.uuid4().hex[:8]}.example.test"
        async with rls_harness.owner() as session:
            session.add(
                TenantJoinDomain(
                    tenant_id=fixture.tenant_a,
                    domain=domain,
                    created_by=fixture.user_in_both,
                )
            )
            session.add(
                TenantJoinDomain(
                    tenant_id=fixture.tenant_b,
                    domain=f"other-{domain}",
                    created_by=fixture.user_in_both,
                )
            )
            await session.commit()

        assert await tenants_open_to_domain(rls_harness.restricted, domain.upper()) == [
            fixture.tenant_a
        ]
        assert (
            await tenants_open_to_domain(rls_harness.restricted, "nobody.example.test")
            == []
        )

    async def test_an_installed_workspace_resolves_to_the_tenant_that_installed_it(
        self, rls_harness: RLSHarness
    ) -> None:
        """The whole of what routes an inbound webhook.

        Both tenants have installed the same platform, so a lookup that
        ignored its arguments, or matched on the platform alone, answers twice
        and is refused rather than passing.
        """
        fixture = await _two_populated_tenants(rls_harness)
        restricted = rls_harness.restricted
        assert (
            await tenant_of_messaging_install(restricted, "slack", fixture.workspace_a)
            == fixture.tenant_a
        )
        assert (
            await tenant_of_messaging_install(restricted, "slack", fixture.workspace_b)
            == fixture.tenant_b
        )

    async def test_a_workspace_on_another_platform_resolves_to_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        """The pair is the key, not either half of it.

        A workspace id that exists under `slack` must not answer for `teams`;
        the two arguments being applied to the columns they name is the
        difference between routing an event and delivering it to whoever
        happened to mint the same string first.
        """
        fixture = await _two_populated_tenants(rls_harness)
        assert (
            await tenant_of_messaging_install(
                rls_harness.restricted, "teams", fixture.workspace_a
            )
            is None
        )

    async def test_an_uninstalled_workspace_resolves_to_nothing_rather_than_raising(
        self, rls_harness: RLSHarness
    ) -> None:
        """A webhook for a workspace we are not installed in is a request to
        reject, not a fault. Same shape as an unknown bearer token."""
        await _two_populated_tenants(rls_harness)
        assert (
            await tenant_of_messaging_install(
                rls_harness.restricted, "slack", "T-never-installed"
            )
            is None
        )

    async def test_an_oauth_client_resolves_to_the_one_tenant_holding_it(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_populated_tenants(rls_harness)
        assert (
            await tenant_of_agent_oauth_client(
                rls_harness.restricted, fixture.oauth_client_a
            )
            == fixture.tenant_a
        )

    async def test_a_second_tenant_cannot_take_an_oauth_client_id(
        self, rls_harness: RLSHarness
    ) -> None:
        """The client id is how an OIDC sign-in finds its agent before any
        tenant is known, so it must name one agent deployment-wide. Were a
        second tenant able to register it, the lookup would have to refuse
        both — the first tenant's agents locked out by someone else's row."""
        fixture = await _two_populated_tenants(rls_harness)
        async with rls_harness.owner() as session:
            with pytest.raises(IntegrityError, match="uq_agents_oauth_client_id"):
                await session.execute(
                    text(
                        "UPDATE agents SET oauth_client_id = :oauth "
                        "WHERE tenant_id = :tenant"
                    ),
                    {"oauth": fixture.oauth_client_a, "tenant": fixture.tenant_b},
                )


class TestWhatTheExemptionDiscloses:
    """The boundary is on rows, not on the shape of the deployment.

    `db/tenant_lookup.py` used to claim that the most a caller could extract
    was the tenant of an identifier it already held. That is false three ways,
    and the two that are closed are pinned elsewhere: `all_tenant_ids()` takes
    no identifier at all (`TestWhatTheyAnswer` above), and `PUBLIC` no longer
    holds `EXECUTE` (`test_runtime_role.py`). The third is not closed, and is
    pinned here as a deliberate property rather than left to be rediscovered
    as a surprise.
    """

    async def test_the_membership_graph_is_readable_with_nothing_bound(
        self, rls_harness: RLSHarness
    ) -> None:
        """`users` carries no tenant, so it carries no policy.

        A person is global — the per-tenant object is the `tenant_members`
        row — and `db/rls_ddl.py`'s `GLOBAL_TABLES` says so on purpose. The
        consequence is that a session with nothing bound reads every user id,
        and feeding those to `tenants_of_user` one at a time reconstructs the
        whole user-to-tenant membership graph. No row of a scoped table
        crosses a boundary doing it; what is disclosed is who exists and which
        tenants they belong to.

        Closing it means giving `users` a tenant, which it cannot have while a
        person may belong to more than one, or taking `tenants_of_user` out of
        the exemption, which is the read every gateway login depends on. So it
        stands, and it stands as something written down: anyone holding the
        runtime role's credentials can learn this, and that is the boundary
        this design draws rather than an oversight in it.
        """
        fixture = await _two_populated_tenants(rls_harness)

        async with rls_harness.restricted() as session:
            user_ids = [
                row[0] for row in await session.execute(text("SELECT id FROM users"))
            ]
        assert {fixture.user_a, fixture.user_in_both} <= set(user_ids)

        graph = {
            user_id: sorted(await tenants_of_user(rls_harness.restricted, user_id))
            for user_id in user_ids
        }
        assert graph[fixture.user_a] == [fixture.tenant_a]
        assert graph[fixture.user_in_both] == sorted(
            [fixture.tenant_a, fixture.tenant_b]
        )

    async def test_the_membership_rows_themselves_are_still_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        """The half that is closed, next to the half that is not.

        `tenant_members` is scoped, so the row — its role, when it was
        written, everything on it other than the pair of ids — is refused to
        the same session that just reconstructed the pairs. That is the
        difference between disclosing metadata and disclosing data, and it is
        the line the exemption actually holds.
        """
        await _two_populated_tenants(rls_harness)

        async with rls_harness.restricted() as session:
            with pytest.raises(DBAPIError) as raised:
                await session.execute(text("SELECT role FROM tenant_members"))
        assert "app.tenant_id is not set" in str(raised.value)


class TestTheBoundary:
    async def test_a_lookup_leaves_the_tables_it_read_still_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        """The exemption is the function, not the caller and not the session.

        A caller that has just learned a tenant id from `tenant_of_api_key`
        has learned exactly that, and reading the row it named still needs the
        tenant bound. Asserted in the same session so there is no question of
        a different connection answering.
        """
        fixture = await _two_populated_tenants(rls_harness)
        suffix = fixture.key_hash_a.rsplit("-", 1)[-1]
        assert (
            await tenant_of_api_key(rls_harness.restricted, f"hash-a-{suffix}")
            == fixture.tenant_a
        )
        async with rls_harness.restricted() as session:
            assert (
                await session.execute(text("SELECT count(*) FROM all_tenant_ids()"))
            ).scalar_one() >= 2
            with pytest.raises(DBAPIError) as raised:
                await session.execute(text("SELECT id FROM api_keys"))
        assert "app.tenant_id is not set" in str(raised.value)

    async def test_a_lookup_does_not_inherit_the_callers_tenant(
        self, rls_harness: RLSHarness
    ) -> None:
        """Reached from inside a bound context — a gateway request resolving a
        bridge's tenant, say — the answer is still the row's own. The wrapper
        unbinds for its own session precisely so that the enumeration is not
        silently narrowed to whoever asked."""
        fixture = await _two_populated_tenants(rls_harness)
        with tenant_scope(fixture.tenant_a):
            found = await all_tenant_ids(rls_harness.restricted)
            assert (
                await tenant_of_room(rls_harness.restricted, fixture.room_a)
                == fixture.tenant_a
            )
        assert {fixture.tenant_a, fixture.tenant_b} <= set(found)

    async def test_the_callers_binding_survives_a_lookup(
        self, rls_harness: RLSHarness
    ) -> None:
        """Unbinding for the lookup must not unbind the caller. A request that
        resolved something mid-flight and then found its own tenant gone would
        fail on its next scoped read, which is a worse bug than the one the
        unbinding prevents."""
        fixture = await _two_populated_tenants(rls_harness)
        with tenant_scope(fixture.tenant_a):
            await all_tenant_ids(rls_harness.restricted)
            async with rls_harness.restricted() as session:
                still_visible = (
                    await session.execute(text("SELECT id FROM tenants"))
                ).scalars()
                assert list(still_visible) == [fixture.tenant_a]


class TestTheMigrationInstallsTheSameThing:
    """A frozen copy is the right shape for a migration — it must not change
    meaning because a module later does — and its failure mode is falling
    behind in silence: the schema `create_all` builds gets the live module's
    functions, so every test above passes, while a deployment built by Alembic
    gets whatever the migration froze.
    """

    def test_the_frozen_list_matches_the_live_one(self) -> None:
        module = _migration_module()
        assert module.SECURE_SEARCH_PATH == SECURE_SEARCH_PATH
        frozen = {
            (name, parameters, signature, body)
            for name, parameters, signature, body in module.LOOKUPS
            if name not in _DROPPED_SINCE
        }
        live = {
            (
                lookup.name,
                lookup.parameter_declaration,
                lookup.signature,
                lookup.query,
            )
            for lookup in TENANT_LOOKUPS
            if lookup.name not in _ADDED_SINCE
        }
        assert frozen == live, (
            "the frozen LOOKUPS in migration 9c41a7b0e5d8 no longer match "
            "db/tenant_lookup.py. A deployment built by Alembic would get the "
            "migration's functions and every test above would still pass "
            "against create_all's. If the divergence is deliberate, express "
            "it as a new migration rather than by editing this one — and name "
            "the lookup in _DROPPED_SINCE or _ADDED_SINCE above, whichever "
            "the new migration does, so this comparison stays exact rather "
            "than being loosened."
        )

    def test_the_added_lookup_is_installed_by_a_revision_and_not_only_here(
        self,
    ) -> None:
        """The mirror of the dropped-lookup test, and the more dangerous half.

        A lookup added to `db/tenant_lookup.py` is built by `create_all`, so
        every test in this file exercises it and passes. A deployment's schema
        is built by Alembic, which knows nothing about it: the function is
        absent, and the first call — an invitation acceptance or an inbound
        webhook trying to resolve a tenant — fails at runtime in production and
        nowhere else.

        Comparing the rendered statement rather than the pieces, for the same
        reason the test below does: a revision that created the function
        `SECURITY INVOKER`, or without the `search_path`, would install
        something that cannot read across tenants at all.

        Driven by `_ADDED_SINCE` rather than naming one lookup, so the next
        entry is covered by adding it there and nowhere else.

        The body is compared against `_REDEFINED_SINCE` where there is an
        entry, because the revision that creates a function is not always the
        one that last says what it does. The drop is still the creating
        revision's: a redefinition replaces a body and leaves the function it
        replaced nothing to undo.
        """
        for name, revision in _ADDED_SINCE.items():
            lookup = TENANT_LOOKUPS_BY_NAME[name]
            defining = _REDEFINED_SINCE.get(name, revision)
            module = _revision_module(defining)
            assert getattr(module, f"CREATE_{name.upper()}") == create_lookup_ddl(
                lookup
            ), (
                f"revision {defining} would install {name} with different DDL "
                "from the one db/tenant_lookup.py builds."
            )
            assert getattr(_revision_module(revision), f"DROP_{name.upper()}") == (
                f"DROP FUNCTION IF EXISTS {lookup.signature}"
            )

    def test_each_dropped_lookup_is_dropped_by_a_revision_and_not_only_here(
        self,
    ) -> None:
        """Removing a function from `db/tenant_lookup.py` removes it from what
        `create_all` builds and from nothing else.

        A deployment's schema is built by Alembic, so a lookup deleted from the
        module and left in the chain is still installed, still `SECURITY
        DEFINER`, and still answers — while every test in this file, which
        builds its schema from the models, agrees it is gone. That is the exact
        shape of failure the frozen-copy tests exist for, arrived at from the
        other direction.

        The downgrade is checked against `9c41a7b0e5d8`'s frozen text rather
        than against what the module would build, because the module no longer
        builds it at all: a rollback past the dropping revision has to land on
        the schema the revision below it created.
        """
        installed = _migration_module()
        frozen = {
            name: (parameters, signature, body)
            for name, parameters, signature, body in installed.LOOKUPS
        }
        for name, revision in _DROPPED_SINCE.items():
            dropped = _revision_module(revision)
            parameters, signature, body = frozen[name]
            assert getattr(dropped, f"DROP_{name.upper()}") == (
                f"DROP FUNCTION IF EXISTS {signature}"
            )
            create = getattr(dropped, f"CREATE_{name.upper()}")
            assert create == installed.create_lookup_ddl(name, parameters, body), (
                f"the downgrade would recreate {name} with different DDL from "
                "the one 9c41a7b0e5d8 installed, so a rollback past it lands on "
                "a schema that revision would not recognise."
            )

    def test_the_statement_it_would_run_is_the_statement_the_module_builds(
        self,
    ) -> None:
        """The list agreeing is not enough: the template matters too.

        A frozen copy naming every function and every body correctly could
        still say `SECURITY INVOKER`, or drop the `search_path`, and the check
        above would pass. Nothing else would catch it — this suite builds its
        schema from the models, so the migration's own DDL is never executed
        here, and an Alembic-built database would install functions
        unable to resolve a tenant with the whole suite green. So what is
        compared is the rendered statement, not the inputs to it.
        """
        module = _migration_module()
        for lookup in TENANT_LOOKUPS:
            if lookup.name in _ADDED_SINCE:
                continue
            assert module.create_lookup_ddl(
                lookup.name, lookup.parameter_declaration, lookup.query
            ) == create_lookup_ddl(lookup), (
                f"migration 9c41a7b0e5d8 would install {lookup.name} with "
                "different DDL from the one db/tenant_lookup.py builds."
            )
