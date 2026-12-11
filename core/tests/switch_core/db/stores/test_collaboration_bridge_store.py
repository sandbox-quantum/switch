from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Client,
    CollaborationBridge,
    Tenant,
    TenantNotBoundError,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.tenant_context import no_tenant, tenant_scope


async def _make_bridge(session: AsyncSession) -> str:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="mattermost",
        display_name="MM",
        client_id=client.id,
        status="active",
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


@pytest.mark.asyncio
async def test_agent_greetings_enabled_defaults_true(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.agent_greetings_enabled is True


@pytest.mark.asyncio
async def test_set_agent_greetings_enabled_toggles_and_persists(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)

        updated = await store.set_agent_greetings_enabled(session, bridge_id, False)
        assert updated.agent_greetings_enabled is False
        await session.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.agent_greetings_enabled is False


@pytest.mark.asyncio
async def test_set_agent_greetings_enabled_unknown_bridge_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await store.set_agent_greetings_enabled(session, "does-not-exist", False)


@pytest.mark.asyncio
async def test_no_default_bridge_until_one_is_nominated(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)

        assert await store.get_default(session) is None
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.is_default is False


@pytest.mark.asyncio
async def test_set_default_persists(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.set_default(session, bridge_id)
        await session.commit()

    async with session_factory() as session:
        default = await store.get_default(session)
        assert default is not None
        assert default.id == bridge_id


@pytest.mark.asyncio
async def test_nominating_a_new_default_demotes_the_previous_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Only one bridge may be default — promoting a second must demote the
    first rather than trip the partial unique index."""
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        first = await _make_bridge(session)
        second = await _make_bridge(session)

        await store.set_default(session, first)
        await store.set_default(session, second)
        await session.commit()

    async with session_factory() as session:
        default = await store.get_default(session)
        assert default is not None
        assert default.id == second

        demoted = await store.get(session, first)
        assert demoted is not None
        assert demoted.is_default is False


@pytest.mark.asyncio
async def test_set_default_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)

        await store.set_default(session, bridge_id)
        await store.set_default(session, bridge_id)
        await session.commit()

    async with session_factory() as session:
        default = await store.get_default(session)
        assert default is not None
        assert default.id == bridge_id


@pytest.mark.asyncio
async def test_set_default_unknown_bridge_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await store.set_default(session, "does-not-exist")


@pytest.mark.asyncio
async def test_get_default_does_not_choke_on_a_second_tenants_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """`is_default` is unique per tenant, not globally — two tenants may each
    have nominated one. Before scoping the read, an unfiltered `.one_or_none()`
    matched both rows the moment a second tenant had a default and raised
    `MultipleResultsFound`, a 500 out of `create_room` for every tenant, not
    just the one that just onboarded.

    The other tenant's bridge is created and nominated on a session opened
    with `tenant_session`, not by entering `tenant_scope(other_tenant)` inside
    the session already open for the own-tenant arrangement above. That
    session's transaction was already stamped with the ambient tenant by its
    first statement — the `set_config` a transaction gets is issued once, at
    `after_begin` — so rebinding the contextvar mid-transaction would not move
    what Postgres was told; it would only make the two disagree. Opening a
    fresh session inside `tenant_session(other_tenant)` stamps its
    transaction with the other tenant from the first statement on.
    """
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        await session.flush()
        own_bridge = await _make_bridge(session)
        await store.set_default(session, own_bridge)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await store.set_default(other_session, other_bridge)
        await other_session.commit()

    async with session_factory() as session:
        default = await store.get_default(session)
        assert default is not None
        assert default.id == own_bridge

    async with session_factory() as session:
        with tenant_scope(other_tenant):
            default = await store.get_default(session)
        assert default is not None
        assert default.id == other_bridge


@pytest.mark.asyncio
async def test_set_default_does_not_demote_another_tenants_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The dangerous shape of the same bug: an unscoped `get_default` reads
    another tenant's default as "the current one" whenever the bound tenant
    has none of its own yet, and `set_default` then demotes a bridge it was
    never asked about — silently disabling another tenant's default the first
    time this tenant nominates its own.

    The other tenant's bridge is arranged and read back through its own
    session, opened with `tenant_session`, rather than by wrapping a
    `tenant_scope(other_tenant)` block around statements on a session shared
    with the own-tenant arrangement. A session's transaction is stamped with
    whatever tenant was bound at its first statement — `set_config` rides
    `after_begin`, issued once — so rebinding the contextvar afterwards, or
    reverting it on the way out of a `with` block, changes nothing the
    database was told; it only makes the next statement disagree with the
    one before it. Two sessions, each opened inside the binding it needs,
    keep every statement honest about which tenant it ran under.
    """
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await store.set_default(other_session, other_bridge)
        await other_session.commit()

    async with session_factory() as session:
        own_bridge = await _make_bridge(session)
        await store.set_default(session, own_bridge)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_default = await store.get(other_session, other_bridge)
        assert other_default is not None
        assert other_default.is_default is True, (
            "the other tenant's default was demoted by a write it was never part of"
        )

    async with session_factory() as session:
        own_default = await store.get(session, own_bridge)
        assert own_default is not None
        assert own_default.is_default is True


@pytest.mark.asyncio
async def test_set_default_another_tenants_bridge_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A tenant cannot nominate another tenant's bridge as default."""
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await other_session.commit()

    async with session_factory() as session:
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_default(session, other_bridge)

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge_row = await store.get(other_session, other_bridge)
        assert other_bridge_row is not None
        assert other_bridge_row.is_default is False


@pytest.mark.asyncio
async def test_get_all_and_get_active_return_only_the_bound_tenants_bridges(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The suite connects as the owner, which row-level security exempts, so
    this pins the store's own filter rather than the policy."""
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        own_bridge = await _make_bridge(session)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await other_session.commit()

    async with session_factory() as session:
        assert [b.id for b in await store.get_all(session)] == [own_bridge]
        assert [b.id for b in await store.get_active(session)] == [own_bridge]

    async with tenant_session(session_factory, other_tenant) as other_session:
        assert [b.id for b in await store.get_all(other_session)] == [other_bridge]
        assert [b.id for b in await store.get_active(other_session)] == [other_bridge]


@pytest.mark.asyncio
async def test_get_active_leaves_out_the_bound_tenants_inactive_bridges(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        active = await _make_bridge(session)
        inactive = await _make_bridge(session)
        await store.update_status(session, inactive, "inactive")
        await session.commit()

    async with session_factory() as session:
        assert sorted(b.id for b in await store.get_all(session)) == sorted(
            [active, inactive]
        )
        assert [b.id for b in await store.get_active(session)] == [active]


@pytest.mark.asyncio
async def test_get_and_get_many_return_only_the_bound_tenants_bridges(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A tenant cannot retrieve another tenant's bridge by id via get or get_many."""
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        own_bridge = await _make_bridge(session)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await other_session.commit()

    async with session_factory() as session:
        own_row = await store.get(session, own_bridge)
        assert own_row is not None
        assert own_row.id == own_bridge
        assert await store.get(session, other_bridge) is None
        assert [
            b.id for b in await store.get_many(session, [own_bridge, other_bridge])
        ] == [own_bridge]

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_row = await store.get(other_session, other_bridge)
        assert other_row is not None
        assert other_row.id == other_bridge
        assert await store.get(other_session, own_bridge) is None
        assert [
            b.id
            for b in await store.get_many(other_session, [own_bridge, other_bridge])
        ] == [other_bridge]


@pytest.mark.asyncio
async def test_listing_bridges_with_no_tenant_bound_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    with no_tenant():
        async with session_factory() as session:
            with pytest.raises(TenantNotBoundError):
                await store.get(session, "any-id")
            with pytest.raises(TenantNotBoundError):
                await store.get_many(session, ["any-id"])
            with pytest.raises(TenantNotBoundError):
                await store.get_all(session)
            with pytest.raises(TenantNotBoundError):
                await store.get_active(session)
            with pytest.raises(TenantNotBoundError):
                await store.get_default(session)
            with pytest.raises(TenantNotBoundError):
                await store.set_default(session, "any-id")
            with pytest.raises(TenantNotBoundError):
                await store.update_status(session, "any-id", "inactive")
            with pytest.raises(TenantNotBoundError):
                await store.set_agent_greetings_enabled(session, "any-id", False)
            with pytest.raises(TenantNotBoundError):
                await store.set_channel_creation_enabled(session, "any-id", False)
            with pytest.raises(TenantNotBoundError):
                await store.set_preconfigured(session, "any-id", False)
            with pytest.raises(TenantNotBoundError):
                await store.merge_connection_config(session, "any-id", {})
            with pytest.raises(TenantNotBoundError):
                await store.set_service_url(session, "any-id", "https://example.com")
            with pytest.raises(TenantNotBoundError):
                await store.set_channel_team(session, "any-id", "chan", "team")
            with pytest.raises(TenantNotBoundError):
                await store.replace_team(
                    session, "any-id", expected=None, team_id="team"
                )
            with pytest.raises(TenantNotBoundError):
                await store.delete(session, "any-id")


@pytest.mark.asyncio
async def test_cross_tenant_config_mutation_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A tenant cannot mutate another tenant's bridge configuration."""
    store = CollaborationBridgeStore()
    other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
        await _make_bridge(session)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge = await _make_bridge(other_session)
        await other_session.commit()

    async with session_factory() as session:
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.merge_connection_config(
                session, other_bridge, {"webhook_url": "https://evil.com"}
            )
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_service_url(session, other_bridge, "https://evil.com")
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_channel_team(
                session, other_bridge, "19:a@thread.tacv2", "team-evil"
            )
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.replace_team(
                session, other_bridge, expected=None, team_id="team-evil"
            )
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.update_status(session, other_bridge, "inactive")
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_agent_greetings_enabled(session, other_bridge, False)
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_channel_creation_enabled(session, other_bridge, False)
        with pytest.raises(ValueError, match="Bridge not found"):
            await store.set_preconfigured(session, other_bridge, False)

        # Deleting another tenant's bridge must be a no-op (not delete it)
        await store.delete(session, other_bridge)
        await session.commit()

    async with tenant_session(session_factory, other_tenant) as other_session:
        other_bridge_row = await store.get(other_session, other_bridge)
        assert other_bridge_row is not None
        assert (
            other_bridge_row.connection_config is None
            or "webhook_url" not in other_bridge_row.connection_config
        )
        assert other_bridge_row.status == "active"
        assert other_bridge_row.agent_greetings_enabled is True


@pytest.mark.asyncio
async def test_set_channel_team_merges_rather_than_replaces(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Learning one channel's team must not forget the others.

    The map is a single JSONB value, so a write that assigned instead of
    merging would drop every channel learned before it — and each loss costs
    Teams channel capture until the bot is mentioned in that channel again.
    """
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)

        await store.set_channel_team(session, bridge_id, "19:a@thread.tacv2", "team-1")
        await store.set_channel_team(session, bridge_id, "19:b@thread.tacv2", "team-2")
        await session.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["channel_teams"] == {
            "19:a@thread.tacv2": "team-1",
            "19:b@thread.tacv2": "team-2",
        }


@pytest.mark.asyncio
async def test_set_channel_team_updates_a_channel_that_moved(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)

        await store.set_channel_team(session, bridge_id, "19:a@thread.tacv2", "team-1")
        await store.set_channel_team(session, bridge_id, "19:a@thread.tacv2", "team-2")
        await session.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["channel_teams"] == {
            "19:a@thread.tacv2": "team-2"
        }


@pytest.mark.asyncio
async def test_set_channel_team_leaves_the_rest_of_the_config_alone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.set_service_url(session, bridge_id, "https://smba.example")

        await store.set_channel_team(session, bridge_id, "19:a@thread.tacv2", "team-1")
        await session.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["service_url"] == "https://smba.example"
        assert bridge.connection_config["channel_teams"]


@pytest.mark.asyncio
async def test_set_channel_team_unknown_bridge_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await store.set_channel_team(session, "does-not-exist", "19:a", "team-1")


@pytest.mark.asyncio
async def test_concurrent_channel_team_writes_do_not_lose_each_other(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The Teams bridge persists a channel's team the first time it sees that
    channel, each from its own session — so a burst of new channels is a burst
    of concurrent read-modify-writes on one JSONB value. Unlocked, the last
    write won and the rest vanished; measured at eight concurrent writes
    landing two. A dropped entry is the exact state that makes Graph refuse
    that channel's subscription after the next restart.
    """
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    async def write(index: int) -> None:
        # Mirrors lifecycle_service._persist_channel_team: its own session.
        async with session_factory() as session:
            await store.set_channel_team(
                session, bridge_id, f"19:c{index}@thread.tacv2", f"team-{index}"
            )
            await session.commit()

    await asyncio.gather(*(write(i) for i in range(8)))

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["channel_teams"] == {
            f"19:c{i}@thread.tacv2": f"team-{i}" for i in range(8)
        }


@pytest.mark.asyncio
async def test_a_service_url_write_does_not_clobber_learned_channel_teams(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The two writers share one JSONB column, so they race each other as well
    # as themselves.
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    async def set_team() -> None:
        async with session_factory() as session:
            await store.set_channel_team(
                session, bridge_id, "19:a@thread.tacv2", "team-1"
            )
            await session.commit()

    async def set_url() -> None:
        async with session_factory() as session:
            await store.set_service_url(session, bridge_id, "https://smba.example")
            await session.commit()

    await asyncio.gather(set_team(), set_url())

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["service_url"] == "https://smba.example"
        assert bridge.connection_config["channel_teams"] == {
            "19:a@thread.tacv2": "team-1"
        }


@pytest.mark.asyncio
async def test_an_edit_merges_into_what_the_bridge_learned_since_it_was_read(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An edit's session reads the bridge, waits on the platform, then writes;
    what the running bridge persisted in between must survive the write."""
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()

    async with session_factory() as editing:
        held = await store.get(editing, bridge_id)
        assert held is not None
        assert "channel_teams" not in (held.connection_config or {})

        async with session_factory() as learning:
            await store.set_channel_team(
                learning, bridge_id, "19:a@thread.tacv2", "team-1"
            )
            await learning.commit()

        await store.merge_connection_config(editing, bridge_id, {"team_id": "team-9"})
        await editing.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["team_id"] == "team-9"
        assert bridge.connection_config["channel_teams"] == {
            "19:a@thread.tacv2": "team-1"
        }


@pytest.mark.asyncio
async def test_replace_team_stores_a_first_default_team(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.set_service_url(session, bridge_id, "https://smba.example")

        stored = await store.replace_team(
            session, bridge_id, expected=None, team_id="team-1"
        )
        await session.commit()

    assert stored is not None
    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["team_id"] == "team-1"
        assert bridge.connection_config["service_url"] == "https://smba.example"


@pytest.mark.asyncio
async def test_replace_team_keeps_a_default_team_already_chosen(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.merge_connection_config(session, bridge_id, {"team_id": "chosen"})

        stored = await store.replace_team(
            session, bridge_id, expected=None, team_id="team-1"
        )
        await session.commit()

    assert stored is None
    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["team_id"] == "chosen"


@pytest.mark.asyncio
async def test_replace_team_clears_only_the_team_it_was_told_of(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.merge_connection_config(session, bridge_id, {"team_id": "team-2"})

        assert (
            await store.replace_team(
                session, bridge_id, expected="team-1", team_id=None
            )
            is None
        )
        assert (
            await store.replace_team(
                session, bridge_id, expected="team-2", team_id=None
            )
            is not None
        )
        await session.commit()

    async with session_factory() as session:
        bridge = await store.get(session, bridge_id)
        assert bridge is not None
        assert bridge.connection_config["team_id"] is None


@pytest.mark.asyncio
async def test_replace_team_treats_a_cleared_default_as_none(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Leaving the default team stores None rather than dropping the key, and
    an empty string is no team either."""
    store = CollaborationBridgeStore()
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await store.merge_connection_config(session, bridge_id, {"team_id": ""})

        stored = await store.replace_team(
            session, bridge_id, expected=None, team_id="team-1"
        )
        await session.commit()

    assert stored is not None
