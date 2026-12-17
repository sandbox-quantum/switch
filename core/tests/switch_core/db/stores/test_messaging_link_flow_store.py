"""Link flows: one waiting per workspace, ended by exactly one process, their
code's address and own daemon encrypted and cleared as they end, found across
every workspace by the sweep, and pruned once long ended unless their account
may still be on the server's daemon.

Against a real Postgres through the restricted role, since the guarantees are
the partial unique index, the conditional updates and row-level security.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from switch_core.db.models import (
    Client,
    CollaborationBridge,
    MessagingLinkFlow,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_link_flow_store import (
    LINK_CANCELLED,
    LINK_EXPIRED,
    LINK_FAILED,
    LINK_LINKED,
    LINK_WAITING,
    LinkFlowAccountMismatch,
    LinkFlowPending,
    MessagingLinkFlowStore,
    OwnDaemon,
)
from tests.conftest import TEST_KEYRING, RLSHarness

pytestmark = pytest.mark.no_ambient_tenant

_TTL = timedelta(minutes=2)
_URI = "sgnl://linkdevice?uuid=abc&pub_key=def"


class _Fixture:
    def __init__(self) -> None:
        self.tenant_a = ""
        self.tenant_b = ""
        self.user_id = ""


async def _two_tenants(owner: async_sessionmaker) -> _Fixture:
    fixture = _Fixture()
    suffix = uuid.uuid4().hex[:8]
    fixture.tenant_a = f"tenant-a-{suffix}"
    fixture.tenant_b = f"tenant-b-{suffix}"
    async with owner() as session:
        for tenant_id in (fixture.tenant_a, fixture.tenant_b):
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        user = User(name="linker", email=f"{suffix}@example.test", role="user")
        session.add(user)
        await session.flush()
        fixture.user_id = user.id
        await session.commit()
    return fixture


async def _start(
    store: MessagingLinkFlowStore,
    factory: async_sessionmaker,
    tenant_id: str,
    user_id: str,
    *,
    platform: str = "signal",
    own_daemon: OwnDaemon | None = None,
) -> MessagingLinkFlow:
    async with tenant_session(factory, tenant_id) as session:
        flow = await store.create_pending(
            session,
            flow_id=str(uuid.uuid4()),
            platform=platform,
            mode="official" if own_daemon is None else "own",
            created_by_user_id=user_id,
            link_uri=_URI,
            own_daemon=own_daemon,
            ttl=_TTL,
        )
        await session.commit()
    return flow


async def _bridge(owner: async_sessionmaker, tenant_id: str) -> str:
    async with owner() as session:
        client = Client(
            tenant_id=tenant_id,
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            tenant_id=tenant_id,
            type="signal",
            display_name="Signal",
            status="active",
            connection_config={},
            client_id=client.id,
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


class TestStartingALink:
    async def test_a_flow_waits_with_its_address_encrypted(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)

        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        assert flow.tenant_id == fixture.tenant_a
        assert flow.status == LINK_WAITING
        assert flow.encrypted_link_uri is not None
        assert _URI not in flow.encrypted_link_uri
        assert store.link_uri(flow) == _URI
        assert store.own_daemon(flow) is None
        assert flow.expires_at > flow.created_at

    async def test_an_own_link_keeps_its_daemon_encrypted(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        daemon = OwnDaemon(
            daemon_url="https://signal.example.test", daemon_secret="s" * 40
        )

        flow = await _start(
            store,
            rls_harness.restricted,
            fixture.tenant_a,
            fixture.user_id,
            own_daemon=daemon,
        )

        assert flow.mode == "own"
        assert flow.encrypted_own_daemon is not None
        assert "s" * 40 not in flow.encrypted_own_daemon
        assert store.own_daemon(flow) == daemon

    async def test_the_mode_and_the_daemon_must_agree(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            with pytest.raises(ValueError):
                await store.create_pending(
                    session,
                    flow_id=str(uuid.uuid4()),
                    platform="signal",
                    mode="own",
                    created_by_user_id=fixture.user_id,
                    link_uri=_URI,
                    own_daemon=None,
                    ttl=_TTL,
                )

    async def test_a_second_link_in_the_workspace_is_refused_naming_the_first(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        first = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            with pytest.raises(LinkFlowPending) as refused:
                await store.create_pending(
                    session,
                    flow_id=str(uuid.uuid4()),
                    platform="signal",
                    mode="official",
                    created_by_user_id=fixture.user_id,
                    link_uri=_URI,
                    own_daemon=None,
                    ttl=_TTL,
                )
            # The refusal leaves the transaction usable.
            assert await session.scalar(text("SELECT 1")) == 1

        assert refused.value.flow.id == first.id

    async def test_two_racing_starts_make_one_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)

        async def start() -> str:
            try:
                return (
                    await _start(
                        store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
                    )
                ).id
            except LinkFlowPending:
                return "refused"

        outcomes = await asyncio.gather(start(), start(), start())

        assert outcomes.count("refused") == 2

    async def test_other_workspaces_and_platforms_are_not_held_back(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        await _start(store, rls_harness.restricted, fixture.tenant_a, fixture.user_id)

        await _start(store, rls_harness.restricted, fixture.tenant_b, fixture.user_id)
        await _start(
            store,
            rls_harness.restricted,
            fixture.tenant_a,
            fixture.user_id,
            platform="other",
        )

    async def test_a_flow_left_waiting_past_its_expiry_gives_way(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        stale = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        async with rls_harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.id == stale.id)
                .values(expires_at=text("now() - interval '1 second'"))
            )
            await session.commit()

        fresh = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            old = await store.get(session, stale.id)
        assert old is not None
        assert old.status == LINK_EXPIRED
        assert old.encrypted_link_uri is None
        assert fresh.status == LINK_WAITING

    async def test_another_workspace_sees_no_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_b) as session:
            assert await store.get(session, flow.id) is None
            assert await store.cancel(session, flow.id) is None


class TestEndingALink:
    @pytest.mark.parametrize(
        ("end", "status"),
        [
            ("mark_linked", LINK_LINKED),
            ("expire", LINK_EXPIRED),
            ("cancel", LINK_CANCELLED),
        ],
    )
    async def test_ending_clears_the_address_and_frees_the_workspace(
        self, rls_harness: RLSHarness, end: str, status: str
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            ended = await getattr(store, end)(session, flow.id)
            await session.commit()

        assert ended is not None
        assert ended.status == status
        assert ended.encrypted_link_uri is None
        assert store.link_uri(ended) is None
        await _start(store, rls_harness.restricted, fixture.tenant_a, fixture.user_id)

    async def test_ending_an_own_link_clears_its_daemon(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store,
            rls_harness.restricted,
            fixture.tenant_a,
            fixture.user_id,
            own_daemon=OwnDaemon(
                daemon_url="https://signal.example.test", daemon_secret="s3cret"
            ),
        )
        assert flow.encrypted_own_daemon is not None

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            ended = await store.fail(session, flow.id, error="refused")
            await session.commit()

        assert ended is not None
        assert ended.encrypted_own_daemon is None
        assert store.own_daemon(ended) is None

    async def test_a_failure_says_why(self, rls_harness: RLSHarness) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            failed = await store.fail(session, flow.id, error="The code timed out.")
            await session.commit()

        assert failed is not None
        assert failed.status == LINK_FAILED
        assert failed.error == "The code timed out."

    async def test_only_one_of_two_racing_ends_takes(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async def end(how: str) -> MessagingLinkFlow | None:
            async with tenant_session(
                rls_harness.restricted, fixture.tenant_a
            ) as session:
                ended = await getattr(store, how)(session, flow.id)
                await session.commit()
                return ended

        outcomes = await asyncio.gather(end("mark_linked"), end("cancel"))

        assert sum(outcome is not None for outcome in outcomes) == 1

    async def test_an_ended_flow_does_not_end_again(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.cancel(session, flow.id)
            await session.commit()

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            assert await store.mark_linked(session, flow.id) is None
            assert await store.heartbeat(session, flow.id) is False
            current = await store.get(session, flow.id)
        assert current is not None
        assert current.status == LINK_CANCELLED

    async def test_a_heartbeat_moves_while_waiting(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            assert await store.heartbeat(session, flow.id) is True
            await session.commit()


class TestTheAccountAndTheBridge:
    async def test_the_account_is_recorded_even_on_a_cancelled_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        """A phone that finished linking after the admin cancelled still made
        an account, and the sweep needs to find it."""
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.cancel(session, flow.id)
            recorded = await store.set_account(
                session, flow.id, account_aci="aci-1", account_number="+15550100"
            )
            await session.commit()

        assert recorded.status == LINK_CANCELLED
        assert recorded.account_aci == "aci-1"
        assert recorded.account_number == "+15550100"

    async def test_a_different_account_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.set_account(
                session, flow.id, account_aci="aci-1", account_number=None
            )
            await store.set_account(
                session, flow.id, account_aci="aci-1", account_number="+15550100"
            )
            with pytest.raises(LinkFlowAccountMismatch):
                await store.set_account(
                    session, flow.id, account_aci="aci-2", account_number=None
                )

    async def test_the_bridge_is_set_once_and_only_on_a_linked_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        bridge_id = await _bridge(rls_harness.owner, fixture.tenant_a)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            assert await store.set_bridge(session, flow.id, bridge_id) is None
            await store.mark_linked(session, flow.id)
            bridged = await store.set_bridge(session, flow.id, bridge_id)
            assert bridged is not None
            assert bridged.bridge_id == bridge_id
            assert await store.set_bridge(session, flow.id, bridge_id) is None
            await session.commit()

    async def test_deleting_the_bridge_keeps_the_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        bridge_id = await _bridge(rls_harness.owner, fixture.tenant_a)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.mark_linked(session, flow.id)
            await store.set_bridge(session, flow.id, bridge_id)
            await session.commit()

        async with rls_harness.owner() as session:
            await session.execute(
                delete(CollaborationBridge).where(CollaborationBridge.id == bridge_id)
            )
            await session.commit()

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            kept = await store.get(session, flow.id)
        assert kept is not None
        assert kept.bridge_id is None
        assert kept.tenant_id == fixture.tenant_a

    async def test_deleting_the_person_who_started_it_keeps_the_flow(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with rls_harness.owner() as session:
            await session.execute(delete(User).where(User.id == fixture.user_id))
            await session.commit()

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            kept = await store.get(session, flow.id)
        assert kept is not None
        assert kept.created_by_user_id is None


class TestCountsAndTheSweep:
    async def test_links_started_in_the_last_hour_are_counted_per_workspace(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        for _ in range(2):
            flow = await _start(
                store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
            )
            async with tenant_session(
                rls_harness.restricted, fixture.tenant_a
            ) as session:
                await store.cancel(session, flow.id)
                await session.commit()
        await _start(store, rls_harness.restricted, fixture.tenant_b, fixture.user_id)
        async with rls_harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.tenant_id == fixture.tenant_b)
                .values(created_at=text("now() - interval '2 hours'"))
            )
            await session.commit()

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            assert (
                await store.count_started_since(
                    session,
                    platform="signal",
                    mode="official",
                    since=timedelta(hours=1),
                )
                == 2
            )
        async with tenant_session(rls_harness.restricted, fixture.tenant_b) as session:
            assert (
                await store.count_started_since(
                    session,
                    platform="signal",
                    mode="official",
                    since=timedelta(hours=1),
                )
                == 0
            )

    async def test_the_sweep_reads_every_workspace(
        self, rls_harness: RLSHarness
    ) -> None:
        """Expired flows with no bridge, from both workspaces; never a live
        one, one that became a bridge, or another platform's."""
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        bridge_id = await _bridge(rls_harness.owner, fixture.tenant_a)
        abandoned = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        bridged = await _start(
            store,
            rls_harness.restricted,
            fixture.tenant_a,
            fixture.user_id,
            platform="signal-bridged",
        )
        orphaned = await _start(
            store, rls_harness.restricted, fixture.tenant_b, fixture.user_id
        )
        async with tenant_session(rls_harness.restricted, fixture.tenant_b) as session:
            await store.set_account(
                session, orphaned.id, account_aci="aci-9", account_number=None
            )
            await store.expire(session, orphaned.id)
            await session.commit()
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.mark_linked(session, bridged.id)
            await store.set_bridge(session, bridged.id, bridge_id)
            await session.commit()
        async with rls_harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(
                    MessagingLinkFlow.id.in_([abandoned.id, bridged.id, orphaned.id])
                )
                .values(expires_at=text("now() - interval '1 second'"))
            )
            await session.commit()
        live = await _start(
            store,
            rls_harness.restricted,
            fixture.tenant_b,
            fixture.user_id,
            platform="signal-live",
        )

        swept = await store.expired_across_workspaces(
            rls_harness.restricted, platform="signal"
        )
        swept_bridged = await store.expired_across_workspaces(
            rls_harness.restricted, platform="signal-bridged"
        )
        swept_live = await store.expired_across_workspaces(
            rls_harness.restricted, platform="signal-live"
        )

        assert {(flow.id, flow.tenant_id) for flow in swept} >= {
            (abandoned.id, fixture.tenant_a),
            (orphaned.id, fixture.tenant_b),
        }
        by_id = {flow.id: flow for flow in swept}
        assert by_id[abandoned.id].status == LINK_WAITING
        assert by_id[orphaned.id].account_aci == "aci-9"
        assert bridged.id not in {flow.id for flow in swept_bridged}
        assert live.id not in {flow.id for flow in swept_live}

    async def test_a_swept_flow_is_deleted(self, rls_harness: RLSHarness) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        flow = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            await store.delete(session, flow.id)
            await session.commit()

        async with rls_harness.owner() as session:
            assert (
                await session.scalar(
                    select(MessagingLinkFlow).where(MessagingLinkFlow.id == flow.id)
                )
                is None
            )


class TestPruning:
    async def _ended(
        self,
        store: MessagingLinkFlowStore,
        harness: RLSHarness,
        fixture: _Fixture,
        *,
        aci: str | None,
        own: bool = False,
        days: int = 4,
        tenant_id: str | None = None,
    ) -> str:
        tenant = tenant_id or fixture.tenant_a
        flow = await _start(
            store,
            harness.restricted,
            tenant,
            fixture.user_id,
            own_daemon=(
                OwnDaemon(daemon_url="https://signal.example.test", daemon_secret=None)
                if own
                else None
            ),
        )
        async with tenant_session(harness.restricted, tenant) as session:
            if aci is not None:
                await store.set_account(
                    session, flow.id, account_aci=aci, account_number=None
                )
            await store.fail(session, flow.id, error="refused")
            await session.commit()
        async with harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.id == flow.id)
                .values(updated_at=text(f"now() - interval '{days} days'"))
            )
            await session.commit()
        return flow.id

    async def test_old_ended_links_go_and_one_whose_account_may_be_on_the_daemon_stays(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        no_account = await self._ended(store, rls_harness, fixture, aci=None)
        own = await self._ended(store, rls_harness, fixture, aci="aci-own", own=True)
        listed = await self._ended(store, rls_harness, fixture, aci="aci-listed")
        unlisted = await self._ended(store, rls_harness, fixture, aci="aci-unlisted")
        recent = await self._ended(store, rls_harness, fixture, aci=None, days=1)
        theirs = await self._ended(
            store, rls_harness, fixture, aci=None, tenant_id=fixture.tenant_b
        )
        waiting = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )
        async with rls_harness.owner() as session:
            await session.execute(
                update(MessagingLinkFlow)
                .where(MessagingLinkFlow.id == waiting.id)
                .values(updated_at=text("now() - interval '4 days'"))
            )
            await session.commit()

        async def left(daemon_accounts: frozenset[str] | None) -> set[str]:
            async with tenant_session(
                rls_harness.restricted, fixture.tenant_a
            ) as session:
                await store.prune_ended(
                    session,
                    platform="signal",
                    older_than=timedelta(days=3),
                    daemon_accounts=daemon_accounts,
                )
                await session.commit()
                return {
                    flow.id for flow in await session.scalars(select(MessagingLinkFlow))
                }

        # Not knowing the daemon's accounts keeps every official link that
        # linked one.
        assert await left(None) == {listed, unlisted, recent, waiting.id}
        assert no_account and own
        assert await left(frozenset({"aci-listed"})) == {listed, recent, waiting.id}
        async with tenant_session(rls_harness.restricted, fixture.tenant_b) as session:
            assert [f.id for f in await session.scalars(select(MessagingLinkFlow))] == [
                theirs
            ]

    async def test_official_links_with_no_account_are_found_across_workspaces(
        self, rls_harness: RLSHarness
    ) -> None:
        """Ended or still waiting: a waiting one may yet be the link an
        account came from."""
        fixture = await _two_tenants(rls_harness.owner)
        store = MessagingLinkFlowStore(TEST_KEYRING)
        a = await self._ended(store, rls_harness, fixture, aci=None, days=0)
        b = await self._ended(
            store, rls_harness, fixture, aci=None, days=0, tenant_id=fixture.tenant_b
        )
        await self._ended(store, rls_harness, fixture, aci="aci-1", days=0)
        await self._ended(store, rls_harness, fixture, aci=None, own=True, days=0)
        waiting = await _start(
            store, rls_harness.restricted, fixture.tenant_a, fixture.user_id
        )

        found = await store.without_account_across_workspaces(
            rls_harness.restricted, platform="signal", since=timedelta(minutes=10)
        )

        mine = {
            flow.id
            for flow in found
            if flow.tenant_id in (fixture.tenant_a, fixture.tenant_b)
        }
        assert mine == {a, b, waiting.id}
