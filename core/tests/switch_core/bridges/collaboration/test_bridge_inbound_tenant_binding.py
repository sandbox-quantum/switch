"""An inbound platform event acts under the tenant it belongs to (CHOO-2623).

`_traced` is the one choke point every inbound handler goes through, and it is
where the tenant is bound: the room's, when the channel already maps to one;
the bridge's, when it does not and the handler is about to create the room.

Two properties fall out of doing it there, and both are pinned below.

**A room created after the bridge started resolves like any other.** The
channel map is not only loaded at boot — `add_room_mapping` is called whenever
a room is created, adopted or moved onto a channel — so it, and not the boot
load, is what has to carry the tenant. It does, which is why the inbound path
reads no row at all.

**The platform stops mattering.** Mattermost's websocket runs on an OS thread
and hands its coroutine over with `asyncio.run_coroutine_threadsafe`, which
starts it in an *empty* context; Slack's dispatches from a task that inherited
whatever created it. Binding at the choke point rather than depending on what
the handler inherits means both land in the same tenant, so which platform a
message arrived on can no longer decide where its room goes.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.collaboration_core import (
    MEMBERSHIP_EVENTS_AT_ONCE,
    CollaborationCore,
)
from switch_core.bridges.collaboration.models import InboundAgentJoin
from switch_core.tenant_context import current_tenant_id, tenant_scope

BRIDGE_TENANT = "tenant-bridge"
ROOM_TENANT = "tenant-room"


class _ExplodingSessionFactory:
    """A session factory that fails if anything opens a session.

    The inbound path must resolve a tenant from what it already holds. A read
    here would not merely be slow: it would run under whatever tenant is bound
    at the time, which on this path is the question being asked.
    """

    def __call__(self) -> Any:
        raise AssertionError(
            "the inbound path opened a database session to resolve a tenant; "
            "add_room_mapping is supposed to have recorded it already"
        )


def _bridge() -> CollaborationCore:
    bridge = CollaborationCore.__new__(CollaborationCore)
    bridge._bridge_id = "bridge-1"
    bridge._bridge_tenant_id = BRIDGE_TENANT
    bridge._bridge_type = "mattermost"
    bridge._bridge_display_name = "Test workspace"
    bridge._channel_to_room = {}
    bridge._room_to_channel = {}
    bridge._mapping_stamps = 0
    bridge._mapping_stamped = {}
    bridge._reloaded_stamp = 0
    bridge._room_tenants = {}
    bridge._session_factory = _ExplodingSessionFactory()  # type: ignore[assignment]
    bridge._membership_slots = asyncio.Semaphore(MEMBERSHIP_EVENTS_AT_ONCE)
    return bridge


def _event(channel_id: str) -> SimpleNamespace:
    return SimpleNamespace(channel_id=channel_id)


async def test_an_unmapped_channel_binds_the_bridges_own_tenant() -> None:
    """Auto-room-creation. There is no room to ask, but the answer is not
    ambient either: a room this bridge creates belongs to the tenant that owns
    the bridge, and the schema agrees — `rooms` keys to
    `collaboration_bridges` on `tenant_id`."""
    bridge = _bridge()
    seen: list[str | None] = []

    async def _handler(event: object) -> None:
        seen.append(current_tenant_id())

    await bridge._traced("message", _handler)(_event("C-unknown"))

    assert seen == [BRIDGE_TENANT]


async def test_the_binding_does_not_outlive_the_event() -> None:
    bridge = _bridge()
    bridge.add_room_mapping("room-1", "!one:test", "C1", ROOM_TENANT)

    async def _handler(event: object) -> None:
        assert current_tenant_id() == ROOM_TENANT

    await bridge._traced("message", _handler)(_event("C1"))

    assert current_tenant_id() is None


async def test_removing_a_mapping_forgets_the_tenant_with_it() -> None:
    """Otherwise the tenant map is the one part of the mapping that only ever
    grows, and a room id reused after a bridge move would resolve to a stale
    answer with nothing to correct it."""
    bridge = _bridge()
    bridge.add_room_mapping("room-1", "!one:test", "C1", ROOM_TENANT)
    bridge.remove_room_mapping("room-1", "!one:test")

    assert bridge._room_tenants == {}


async def test_the_dispatch_style_cannot_change_the_tenant() -> None:
    """Mattermost, in miniature, and the reason platform stopped mattering.

    The two arms differ in the context the handler is reached under, which is
    the whole variable:

    - the *threaded* arm is what Mattermost does — its websocket runs on an OS
      thread and hands the coroutine over with `run_coroutine_threadsafe`,
      which copies the calling thread's context. That thread has never bound
      anything, so the handler starts empty;
    - the *inline* arm is what every other adapter does, from a task that
      inherited whatever created it — here, a third tenant that is neither the
      room's nor the bridge's, standing in for the operator who restarted the
      bridge.

    Under the model this replaces, the first landed in tenant zero and the
    second in whatever it inherited. Both now land on the room's.
    """
    bridge = _bridge()
    bridge.add_room_mapping("room-1", "!one:test", "C1", ROOM_TENANT)
    seen: list[str | None] = []

    async def _handler(event: object) -> None:
        seen.append(current_tenant_id())

    traced = bridge._traced("message", _handler)
    loop = asyncio.get_running_loop()
    from_thread: list[concurrent.futures.Future[None]] = []

    def _dispatch_from_a_thread() -> None:
        # A real OS thread, so the context it copies is genuinely empty rather
        # than this test's own.
        from_thread.append(asyncio.run_coroutine_threadsafe(traced(_event("C1")), loop))

    thread = threading.Thread(target=_dispatch_from_a_thread)
    thread.start()
    while not from_thread:
        await asyncio.sleep(0)
    await asyncio.wrap_future(from_thread[0])
    thread.join()

    with tenant_scope("tenant-whoever-restarted-the-bridge"):
        await traced(_event("C1"))

    assert seen == [ROOM_TENANT, ROOM_TENANT]


class TestAHumanActorIsMintedInTheBridgesTenant:
    """A human actor is per-bridge and reused for every room the person it stands
    for ever speaks in, so it cannot be stamped with the tenant of whichever
    room happened to trigger it first. The rooms a bridge carries are all in
    its tenant (`rooms` keys to `collaboration_bridges` on `tenant_id`), so
    the bridge's is the only answer that holds for all of them.
    """

    async def test_the_identity_is_created_under_the_bridges_tenant(self) -> None:
        bridge = CollaborationCore.__new__(CollaborationCore)
        bridge._bridge_id = "bridge-1"
        bridge._bridge_tenant_id = BRIDGE_TENANT
        bridge._bridge_type = "mattermost"
        bridge._bridge_display_name = "Test workspace"
        bridge._human_actor_locks = {}
        bridge._human_actors = {}
        bridge._human_user_ids = set()
        seen: list[str | None] = []

        async def _locked(external_user_id: str, external_username: str) -> str:
            seen.append(current_tenant_id())
            return "client-1"

        bridge._create_human_actor_locked = _locked  # type: ignore[assignment]

        # Reached from inside an inbound event for a room — the binding the
        # human actor must *not* adopt, were the two ever to differ.
        with tenant_scope(ROOM_TENANT):
            assert await bridge._create_human_actor("U1", "alice") == "client-1"

        assert seen == [BRIDGE_TENANT]

    async def test_a_cached_human_actor_is_returned_without_reminting(self) -> None:
        bridge = CollaborationCore.__new__(CollaborationCore)
        bridge._bridge_tenant_id = BRIDGE_TENANT
        bridge._human_actor_locks = {}
        bridge._human_actors = {"U1": "client-1"}

        # The cache check lives inside the locked half, so this proves the
        # split did not move it out from under the lock.
        bridge._create_human_actor_locked = (
            CollaborationCore._create_human_actor_locked.__get__(bridge)
        )  # type: ignore[assignment]

        assert await bridge._create_human_actor("U1", "alice") == "client-1"


@pytest.mark.parametrize("tenant", [BRIDGE_TENANT, ROOM_TENANT])
async def test_the_mapping_records_whatever_tenant_it_is_given(tenant: str) -> None:
    """`add_room_mapping` does not guess. Its caller has the room row in hand
    and passes the row's tenant, so a room whose tenant somehow differs from
    its bridge's is still handled under its own."""
    bridge = _bridge()
    room_id = f"room-{uuid.uuid4().hex[:8]}"
    bridge.add_room_mapping(room_id, f"!{room_id}:test", "C1", tenant)

    assert await bridge._room_tenant(room_id) == tenant


class TestBridgeLevelWorkBindsTheBridgesTenant:
    """Everything a bridge does that is not for one room in particular. All of
    it is reached with nothing bound — from `CollaborationCore.start`, which the
    bridge's task calls after unbinding, or from a callback the adapter holds
    and invokes on its own task."""

    def _bridge_with_store(self, seen: list[str | None]) -> CollaborationCore:
        class _Session:
            async def __aenter__(self) -> Any:
                seen.append(current_tenant_id())
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

        class _AgentStore:
            async def get_by_name(self, session: Any, name: str) -> Any:
                return None

            async def get_all(self, session: Any) -> list[Any]:
                return []

        bridge = CollaborationCore.__new__(CollaborationCore)
        bridge._bridge_id = "bridge-1"
        bridge._bridge_tenant_id = BRIDGE_TENANT
        bridge._bridge_type = "mattermost"
        bridge._bridge_display_name = "Test workspace"
        bridge._agent_store = _AgentStore()  # type: ignore[assignment]
        bridge._session_factory = _Session  # type: ignore[assignment]
        return bridge

    async def test_the_presentation_resolver_binds_it(self) -> None:
        """Installed on the adapter, so it is called from the adapter's own
        task with nothing bound. Agent names are unique *per tenant*, so an
        unscoped read here raises `MultipleResultsFound` the day two tenants
        both have a `reviewer`."""
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)

        assert await bridge._agent_presentation("worker") is None

        assert seen == [BRIDGE_TENANT]

    async def test_the_registered_agent_check_binds_it(self) -> None:
        """Whether a username is one of this bridge's agents is a question about
        the bridge's tenant, so an agent of the same name in another tenant does
        not cause a person's message or join here to be dropped as an echo."""
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)

        class _ScopedAgentStore:
            async def get_by_name(self, session: Any, name: str) -> Any:
                agents = {
                    (BRIDGE_TENANT, "worker"): SimpleNamespace(name="worker"),
                    ("tenant-other", "alice"): SimpleNamespace(name="alice"),
                }
                return agents.get((current_tenant_id(), name))

        bridge._agent_store = _ScopedAgentStore()  # type: ignore[assignment]

        with tenant_scope("tenant-other"):
            assert await bridge._is_registered_agent("alice") is False
            assert await bridge._is_registered_agent("worker") is True

        assert seen == [BRIDGE_TENANT, BRIDGE_TENANT]

    async def test_the_identity_task_unbinds_and_then_binds_it(self) -> None:
        """The provisioning task is spawned from `CollaborationCore.start`; it must
        not keep whatever created it, and the read it does must still be the
        bridge's."""
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)
        inside: list[str | None] = []

        class _Adapter:
            async def sync_agent_identities(
                self, agents: object
            ) -> list[tuple[str, BaseException]]:
                return []

        bridge._adapter = _Adapter()  # type: ignore[assignment]

        original = bridge._create_agent_identities

        async def _watched() -> None:
            inside.append(current_tenant_id())
            await original()

        bridge._create_agent_identities = _watched  # type: ignore[method-assign]
        # Every agent is to be read, as `start` asks.
        bridge._identities_stale = True

        with tenant_scope("tenant-whoever-started-the-bridge"):
            await bridge._run_agent_identities()

        assert inside == [None], "the identity task kept its creator's tenant"
        assert seen == [BRIDGE_TENANT]

    async def test_the_agent_join_handler_binds_it(self) -> None:
        """An inbound agent join looks up the agent in this bridge's tenant so
        an agent of the same name in another tenant is ignored rather than
        added to a room or triggering room creation on this bridge."""
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)
        bridge._channel_to_room = {"C1": ("room-1", "!one:test")}
        added: list[tuple[str, list[str]]] = []

        class _ScopedAgentStore:
            async def get_by_name(self, session: Any, name: str) -> Any:
                agents = {
                    (BRIDGE_TENANT, "worker"): SimpleNamespace(name="worker"),
                    ("tenant-other", "finance-bot"): SimpleNamespace(
                        name="finance-bot"
                    ),
                }
                return agents.get((current_tenant_id(), name))

        async def add_agents_to_room(
            room_id: str, *, agent_names: list[str], added_by_kind: str
        ) -> None:
            added.append((room_id, agent_names))

        bridge._agent_store = _ScopedAgentStore()  # type: ignore[assignment]
        bridge._room_service = SimpleNamespace(  # type: ignore[assignment]
            add_agents_to_room=add_agents_to_room
        )

        with tenant_scope("tenant-other"):
            await bridge._handle_agent_joined_channel_locked(
                InboundAgentJoin(
                    channel_id="C1",
                    channel_type="channel_public",
                    agent_name="finance-bot",
                    adder_unknown=False,
                )
            )
            assert added == []

            await bridge._handle_agent_joined_channel_locked(
                InboundAgentJoin(
                    channel_id="C1",
                    channel_type="channel_public",
                    agent_name="worker",
                    adder_unknown=False,
                )
            )
            assert added == [("room-1", ["worker"])]

        assert seen == [BRIDGE_TENANT, BRIDGE_TENANT]

    async def test_resolve_agents_for_channel_binds_bridge_tenant_and_excludes_other_tenants(
        self,
    ) -> None:
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)

        class _MixedAgentStore:
            async def get_all(self, session: Any) -> list[Any]:
                tenant = current_tenant_id()
                return [
                    agent
                    for agent in [
                        SimpleNamespace(
                            id="agent-own", name="shared-bot", tenant_id=BRIDGE_TENANT
                        ),
                        SimpleNamespace(
                            id="agent-foreign",
                            name="foreign-bot",
                            tenant_id="tenant-other",
                        ),
                    ]
                    if agent.tenant_id == tenant
                ]

        class _Adapter:
            def __init__(self, names: list[str]) -> None:
                self._names = names

            async def get_channel_agent_names(self, channel_id: str) -> list[str]:
                return self._names

        bridge._agent_store = _MixedAgentStore()  # type: ignore[assignment]
        bridge._adapter = _Adapter([])  # type: ignore[assignment]

        lobby_agents = await bridge._resolve_agents_for_channel("D1", "lobby")
        assert lobby_agents == ["agent-own"]
        assert seen == [BRIDGE_TENANT]

        seen.clear()
        bridge._adapter = _Adapter(["shared-bot", "foreign-bot"])  # type: ignore[assignment]
        named_agents = await bridge._resolve_agents_for_channel("C1", "channel_public")
        assert named_agents == ["agent-own"]
        assert seen == [BRIDGE_TENANT]

    async def test_is_registered_agent_binds_bridge_tenant_and_excludes_other_tenants(
        self,
    ) -> None:
        seen: list[str | None] = []
        bridge = self._bridge_with_store(seen)

        class _TenantAwareAgentStore:
            async def get_by_name(self, session: Any, name: str) -> Any:
                tenant = current_tenant_id()
                if name == "own-bot" and tenant == BRIDGE_TENANT:
                    return SimpleNamespace(
                        id="agent-own", name="own-bot", tenant_id=BRIDGE_TENANT
                    )
                if name == "foreign-bot" and tenant == "tenant-other":
                    return SimpleNamespace(
                        id="agent-foreign",
                        name="foreign-bot",
                        tenant_id="tenant-other",
                    )
                return None

        bridge._agent_store = _TenantAwareAgentStore()  # type: ignore[assignment]

        assert await bridge._is_registered_agent("own-bot") is True
        assert seen == [BRIDGE_TENANT]

        seen.clear()
        assert await bridge._is_registered_agent("foreign-bot") is False
        assert seen == [BRIDGE_TENANT]

        seen.clear()
        assert await bridge._is_registered_agent("human-alice") is False
        assert seen == [BRIDGE_TENANT]
