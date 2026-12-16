"""A chat created with a `bridgeId`: a direct chat that is a private channel
on that bridge, between the caller's own linked account and the agent."""

from __future__ import annotations

import asyncio
import copy
import weakref
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from switch_core.agent_runs import AgentOrigin, RunService
from switch_core.db.models import (
    Agent,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    User,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_chats_routes import _code

TENANT = "00000000-0000-0000-0000-000000000000"


class _FakeCore:
    def __init__(self, transport_user_id: str, known: dict[str, str]) -> None:
        self._workspace_consumer_transport_user_id = transport_user_id
        self._known = known
        self.dm_calls: list[dict[str, str]] = []
        self.users_added: list[list[str]] = []

        async def create_dm_channel(
            *, agent_name: str, user_name: str, user_external_id: str
        ) -> str:
            self.dm_calls.append(
                {
                    "agent_name": agent_name,
                    "user_name": user_name,
                    "user_external_id": user_external_id,
                }
            )
            # Yields, so a concurrent attempt can run while the channel is made.
            await asyncio.sleep(0.05)
            return f"C-DM-{len(self.dm_calls)}"

        async def ensure_channel_subscriptions(channels: Any) -> None:
            return None

        async def channel_web_url(external_channel_id: str) -> str | None:
            return f"https://app.slack.com/client/T-ACME/{external_channel_id}"

        self.adapter = SimpleNamespace(
            create_dm_channel=create_dm_channel,
            dm_channel_is_private_channel=True,
            ensure_channel_subscriptions=ensure_channel_subscriptions,
            channel_web_url=channel_web_url,
            adds_people_by_invitation=False,
        )

    async def resolve_external_user_id_map(
        self, user_names: list[str]
    ) -> dict[str, str]:
        return {n: self._known[n] for n in user_names if n in self._known}

    def begin_provisioning(self, channel_id: str) -> None:
        return None

    def end_provisioning(self, channel_id: str) -> None:
        return None

    async def announce_connection(self, channel_id: str) -> None:
        return None

    def add_room_mapping(self, *args: Any) -> None:
        return None

    async def ensure_external_users_in_room(
        self, room_id: str, transport_room_id: str, external_user_ids: list[str]
    ) -> None:
        self.users_added.append(external_user_ids)


class _FakeCollabLifecycle:
    def __init__(self, bridges: dict[str, _FakeCore]) -> None:
        self._bridges = bridges

    def get(self, bridge_id: str) -> _FakeCore | None:
        return self._bridges.get(bridge_id)

    def get_adapter(self, bridge_id: str) -> Any:
        core = self._bridges.get(bridge_id)
        return core.adapter if core is not None else None

    def rooms_changed(self, bridge_id: str) -> None:
        return None

    def typed_commands(self, bridge_type, connection_config):
        return {}

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: object
    ) -> str | None:
        return None


async def _slack(chats: _Harness, *, link: User | None) -> tuple[str, _FakeCore]:
    """A running Slack bridge on which `link`, if given, has claimed `U-ALICE`."""
    async with chats.factory() as session:
        bot = Client(
            transport_user_id="@slack-bot:switch.test",
            display_name="Slack Bot",
            type="bridge",
        )
        session.add(bot)
        await session.flush()
        bridge = CollaborationBridge(
            tenant_id=TENANT,
            type="slack",
            display_name="Acme Slack",
            connection_config={},
            client_id=bot.id,
            status="active",
            channel_creation_enabled=True,
        )
        session.add(bridge)
        await session.flush()
        if link is not None:
            person = Client(
                transport_user_id="@slack-alice:switch.test",
                display_name="alice.s",
                type="human",
            )
            session.add(person)
            await session.flush()
            external = ExternalUser(
                bridge_id=bridge.id,
                external_user_id="U-ALICE",
                external_username="alice.s",
                client_id=person.id,
            )
            session.add(external)
            await session.flush()
            session.add(
                ExternalUserClaim(external_user_id=external.id, user_id=link.id)
            )
        await session.commit()
        bridge_id = bridge.id
    core = _FakeCore("@slack-bot:switch.test", {"alice.s": "U-ALICE"})
    collab = _FakeCollabLifecycle({bridge_id: core})
    chats.room_service._collab_lifecycle = collab  # type: ignore[assignment]
    chats.service._collab_lifecycle = collab  # type: ignore[assignment]
    return bridge_id, core


async def _create(
    chats: _Harness,
    agents: list[Agent],
    bridge_id: str,
    request_id: str = "c1",
    resume_only: bool = False,
    announce_room_id: str | None = None,
) -> httpx.Response:
    return await chats.client.post(
        "/chats",
        json={
            "agentIds": [agent.id for agent in agents],
            "requestId": request_id,
            "bridgeId": bridge_id,
            "resumeOnly": resume_only,
            "announceRoomId": announce_room_id,
        },
        headers=chats.as_user(chats.alice),
    )


async def test_a_bridged_chat_opens_a_dm_with_the_callers_linked_account(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 200, response.text
    chat = response.json()["chat"]
    assert chat["bridgeType"] == "slack"
    # Slack gives the chat a private channel, so its room is a private room:
    # it routes and takes members like one.
    assert chat["channelType"] == "channel_private"
    assert core.dm_calls == [
        {"agent_name": "helper", "user_name": "alice.s", "user_external_id": "U-ALICE"}
    ]
    async with chats.factory() as session:
        room = await session.get(Room, chat["roomId"])
        assert room is not None
        assert room.bridge_id == bridge_id
        assert room.external_channel_id == "C-DM-1"
        assert room.name == "helper · Acme Slack"


async def test_a_bridged_chat_goes_by_the_agents_display_name(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    async with chats.factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == agent.id).values(display_name="Helper Bot")
        )
        await session.commit()
    bridge_id, core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 200, response.text
    assert response.json()["chat"]["name"] == "Helper Bot · Acme Slack"
    assert [call["agent_name"] for call in core.dm_calls] == ["Helper Bot"]


async def test_a_bridged_chat_describes_its_channel_not_a_console_chat(
    chats: _Harness,
) -> None:
    """The buddy's hand-off room is a channel on the platform. Its
    description is what Console shows for the room, and what the run trace
    repeats in a later kickoff, which people read too."""
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 200, response.text
    room_id = response.json()["chat"]["roomId"]
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        assert room.description == "Private Slack channel with helper"

    runs = RunService(
        room_store=RoomStore(), agent_store=AgentStore(), session_factory=chats.factory
    )
    with tenant_scope(TENANT):
        trace = await runs._trace(
            AgentOrigin(
                agent_id=agent.id,
                agent_name="helper",
                owner_id=chats.alice.id,
                owner_name="Alice",
                parent_room_id=room_id,
                run_id=None,
            ),
            tenant_id=TENANT,
        )
    assert trace is not None
    assert "Private Slack channel with helper" in trace
    assert "Switch Console chat" not in trace


async def test_the_linked_account_is_used_even_when_another_shares_its_name(
    chats: _Harness,
) -> None:
    """After a rename, another cached account on the bridge can hold the
    linked one's old handle; the hand-off must still reach the linked one."""
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    core._known = {"alice.s": "U-OTHER"}

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 200, response.text
    assert [call["user_external_id"] for call in core.dm_calls] == ["U-ALICE"]
    assert core.users_added == [["U-ALICE"]]


async def test_a_retry_returns_the_same_chat_and_opens_one_channel(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    first = await _create(chats, [agent], bridge_id)
    again = await _create(chats, [agent], bridge_id)

    assert first.status_code == 200, first.text
    assert again.status_code == 200, again.text
    assert again.json()["chat"]["roomId"] == first.json()["chat"]["roomId"]
    assert len(core.dm_calls) == 1


async def test_a_retry_with_a_changed_greeting_is_the_same_request(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    async def create(greeting: str) -> httpx.Response:
        return await chats.client.post(
            "/chats",
            json={
                "agentId": agent.id,
                "requestId": "c1",
                "bridgeId": bridge_id,
                "greeting": greeting,
            },
            headers=chats.as_user(chats.alice),
        )

    first = await create("Hi.")
    again = await create("Hello there.")

    assert again.status_code == 200, again.text
    assert again.json()["chat"]["roomId"] == first.json()["chat"]["roomId"]
    assert len(core.dm_calls) == 1


async def test_an_unlinked_caller_is_told_to_link_their_account(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=None)

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 422
    assert _code(response) == "ACCOUNT_NOT_LINKED"
    assert core.dm_calls == []


async def test_a_bridged_chat_has_one_agent(chats: _Harness) -> None:
    one = await chats.agent("one", owner=chats.alice)
    two = await chats.agent("two", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [one, two], bridge_id)

    assert response.status_code == 422
    assert _code(response) == "BRIDGED_CHAT_NEEDS_ONE_AGENT"
    assert core.dm_calls == []


async def _create_on(
    chats: _Harness, service: Any, agent: Agent, bridge_id: str
) -> Room:
    with tenant_scope(TENANT):
        return await service.create_chat(
            TENANT,
            chats.alice,
            agent_ids=[agent.id],
            member_user_ids=[],
            name=None,
            request_id="c1",
            greeting=None,
            kind=None,
            bridge_id=bridge_id,
            resume_only=False,
            announce_room_id=None,
        )


async def test_two_processes_racing_one_request_open_one_channel(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    other = copy.copy(chats.service)
    other._locks = weakref.WeakValueDictionary()

    first, second = await asyncio.gather(
        _create_on(chats, chats.service, agent, bridge_id),
        _create_on(chats, other, agent, bridge_id),
    )

    assert first.id == second.id
    assert len(core.dm_calls) == 1


async def test_a_retry_after_a_failed_join_finishes_the_same_chat(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    make_lasting = chats.service._make_lasting
    failures = [RuntimeError("join failed")]

    async def failing_make_lasting(*args: Any) -> None:
        if failures:
            raise failures.pop()
        await make_lasting(*args)

    monkeypatch.setattr(chats.service, "_make_lasting", failing_make_lasting)

    with pytest.raises(RuntimeError, match="join failed"):
        await _create_on(chats, chats.service, agent, bridge_id)
    room = await _create_on(chats, chats.service, agent, bridge_id)
    again = await _create(chats, [agent], bridge_id)

    assert again.status_code == 200, again.text
    assert again.json()["chat"]["roomId"] == room.id
    assert len(core.dm_calls) == 1


async def test_a_retry_after_a_failed_bridge_invite_puts_the_bridge_in(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    provisioning = chats.room_service._provisioning
    invite = provisioning.invite_to_room
    bridge_invites: list[str] = []
    failures = [RuntimeError("invite failed")]

    async def failing_invite(room_id: str, user_id: str) -> None:
        if user_id == "@slack-bot:switch.test":
            if failures:
                raise failures.pop()
            bridge_invites.append(room_id)
        await invite(room_id, user_id)

    monkeypatch.setattr(provisioning, "invite_to_room", failing_invite)

    with pytest.raises(RuntimeError, match="invite failed"):
        await _create_on(chats, chats.service, agent, bridge_id)
    assert core.users_added == []
    room = await _create_on(chats, chats.service, agent, bridge_id)

    assert bridge_invites == [room.transport_room_id]
    assert core.users_added == [["U-ALICE"]]
    assert len(core.dm_calls) == 1


async def test_resuming_a_create_that_never_started_makes_nothing(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [agent], bridge_id, resume_only=True)

    assert response.status_code == 404
    assert _code(response) == "NO_SUCH_OPERATION"
    assert core.dm_calls == []
    async with chats.factory() as session:
        rooms = await session.scalar(
            select(func.count()).select_from(Room).where(Room.bridge_id == bridge_id)
        )
    assert rooms == 0
    created = await _create(chats, [agent], bridge_id)
    assert created.status_code == 200, created.text


async def test_resuming_a_finished_create_returns_its_chat(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)

    first = await _create(chats, [agent], bridge_id)
    again = await _create(chats, [agent], bridge_id, resume_only=True)

    assert again.status_code == 200, again.text
    assert again.json()["chat"]["roomId"] == first.json()["chat"]["roomId"]
    assert len(core.dm_calls) == 1


async def test_resuming_a_create_that_failed_after_saving_finishes_it(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    make_lasting = chats.service._make_lasting
    failures = [RuntimeError("join failed")]

    async def failing_make_lasting(*args: Any) -> None:
        if failures:
            raise failures.pop()
        await make_lasting(*args)

    monkeypatch.setattr(chats.service, "_make_lasting", failing_make_lasting)

    with pytest.raises(RuntimeError, match="join failed"):
        await _create_on(chats, chats.service, agent, bridge_id)
    resumed = await _create(chats, [agent], bridge_id, resume_only=True)
    again = await _create(chats, [agent], bridge_id)

    assert resumed.status_code == 200, resumed.text
    assert again.json()["chat"]["roomId"] == resumed.json()["chat"]["roomId"]
    assert len(core.dm_calls) == 1


async def test_two_linked_accounts_on_the_bridge_are_refused(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    async with chats.factory() as session:
        person = Client(
            transport_user_id="@slack-alice-old:switch.test",
            display_name="alice.old",
            type="human",
        )
        session.add(person)
        await session.flush()
        external = ExternalUser(
            bridge_id=bridge_id,
            external_user_id="U-ALICE-OLD",
            external_username="alice.old",
            client_id=person.id,
        )
        session.add(external)
        await session.flush()
        session.add(
            ExternalUserClaim(external_user_id=external.id, user_id=chats.alice.id)
        )
        await session.commit()

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 409
    assert _code(response) == "ACCOUNTS_AMBIGUOUS"
    assert core.dm_calls == []


async def test_a_retry_after_the_linked_account_changed_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _slack(chats, link=chats.alice)
    provisioning = chats.room_service._provisioning
    invite = provisioning.invite_to_room
    failures = [RuntimeError("invite failed")]

    async def failing_invite(room_id: str, user_id: str) -> None:
        if user_id == "@slack-bot:switch.test" and failures:
            raise failures.pop()
        await invite(room_id, user_id)

    monkeypatch.setattr(provisioning, "invite_to_room", failing_invite)
    with pytest.raises(RuntimeError, match="invite failed"):
        await _create_on(chats, chats.service, agent, bridge_id)
    async with chats.factory() as session:
        await session.execute(
            update(ExternalUser)
            .where(ExternalUser.external_user_id == "U-ALICE")
            .values(external_user_id="U-ALICE-NEW")
        )
        await session.commit()

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 409
    assert _code(response) == "LINKED_ACCOUNT_CHANGED"
    assert core.users_added == []
    assert len(core.dm_calls) == 1


class _Posts:
    """What the agent posts as itself (`MessageRouter.post_as_agent`)."""

    def __init__(self, chats: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[dict[str, Any]] = []

        async def post_as_agent(
            tenant_id: str,
            agent_id: str,
            room_id: str,
            body: str,
            *,
            thread_root_id: str | None,
            client_txn_id: str,
        ) -> str:
            self.calls.append(
                {
                    "agent_id": agent_id,
                    "room_id": room_id,
                    "body": body,
                    "thread_root_id": thread_root_id,
                    "client_txn_id": client_txn_id,
                }
            )
            return f"$event-{len(self.calls)}"

        monkeypatch.setattr(chats.service._router, "post_as_agent", post_as_agent)


async def test_the_new_channel_is_announced_in_the_welcome_chat_once(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    welcome = await chats.new_chat(chats.alice, agent, "welcome")
    bridge_id, _ = await _slack(chats, link=chats.alice)

    first = await _create(chats, [agent], bridge_id, announce_room_id=welcome)
    retried = await _create(chats, [agent], bridge_id, announce_room_id=welcome)
    resumed = await _create(
        chats, [agent], bridge_id, resume_only=True, announce_room_id=welcome
    )

    assert first.status_code == 200, first.text
    assert retried.status_code == 200, retried.text
    assert resumed.status_code == 200, resumed.text
    operation_id = chats.service._operation_id(TENANT, chats.alice.id, "c1")
    assert posts.calls == [
        {
            "agent_id": agent.id,
            "room_id": welcome,
            "body": "Your private Slack channel is ready: "
            "[your private Slack channel](https://app.slack.com/client/T-ACME/C-DM-1)"
            " — let’s continue there.",
            "thread_root_id": None,
            "client_txn_id": f"handoff-announce:{operation_id}",
        }
    ]


async def test_a_create_that_failed_after_saving_announces_when_resumed(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    welcome = await chats.new_chat(chats.alice, agent, "welcome")
    bridge_id, _ = await _slack(chats, link=chats.alice)
    provisioning = chats.room_service._provisioning
    invite = provisioning.invite_to_room
    failures = [RuntimeError("invite failed")]

    async def failing_invite(room_id: str, user_id: str) -> None:
        if user_id == "@slack-bot:switch.test" and failures:
            raise failures.pop()
        await invite(room_id, user_id)

    monkeypatch.setattr(provisioning, "invite_to_room", failing_invite)
    with pytest.raises(RuntimeError, match="invite failed"), tenant_scope(TENANT):
        await chats.service.create_chat(
            TENANT,
            chats.alice,
            agent_ids=[agent.id],
            member_user_ids=[],
            name=None,
            request_id="c1",
            greeting=None,
            kind=None,
            bridge_id=bridge_id,
            resume_only=False,
            announce_room_id=welcome,
        )
    assert posts.calls == []

    resumed = await _create(
        chats, [agent], bridge_id, resume_only=True, announce_room_id=welcome
    )

    assert resumed.status_code == 200, resumed.text
    assert [call["room_id"] for call in posts.calls] == [welcome]


async def test_the_announcement_names_the_channel_when_known(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    welcome = await chats.new_chat(chats.alice, agent, "welcome")
    bridge_id, _ = await _slack(chats, link=chats.alice)
    original = chats.service._announce_channel

    async def named(
        tenant_id: str, agent_id: str, room_id: str, room: Room, operation_id: str
    ) -> None:
        async with chats.factory() as session:
            await RoomStore().set_created_channel_name(session, room.id, "helper-dm")
            await session.commit()
        await original(tenant_id, agent_id, room_id, room, operation_id)

    monkeypatch.setattr(chats.service, "_announce_channel", named)

    response = await _create(chats, [agent], bridge_id, announce_room_id=welcome)

    assert response.status_code == 200, response.text
    assert [call["body"] for call in posts.calls] == [
        "Your private Slack channel is ready: "
        "[#helper-dm](https://app.slack.com/client/T-ACME/C-DM-1)"
        " — let’s continue there."
    ]


async def test_announcing_in_a_chat_the_caller_is_not_in_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    bobs_agent = await chats.agent("bobs-helper", owner=chats.bob)
    bobs_chat = await chats.new_chat(chats.bob, bobs_agent, "bob-welcome")
    bridge_id, core = await _slack(chats, link=chats.alice)

    response = await _create(chats, [agent], bridge_id, announce_room_id=bobs_chat)

    # Bob's chat is private, so it isn't there for Alice, as an unknown id isn't.
    assert response.status_code == 404
    assert _code(response) == "ROOM_NOT_FOUND"
    assert core.dm_calls == []
    assert posts.calls == []


async def test_announcing_in_a_chat_not_direct_with_the_agent_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)
    with_other = await chats.new_chat(chats.alice, other, "other-chat")
    group = await chats.client.post(
        "/chats",
        json={"agentIds": [agent.id, other.id], "requestId": "group"},
        headers=chats.as_user(chats.alice),
    )
    assert group.status_code == 200, group.text
    group_id = group.json()["chat"]["roomId"]
    bridge_id, core = await _slack(chats, link=chats.alice)

    for request_id, room_id in (("c1", with_other), ("c2", group_id)):
        response = await _create(
            chats, [agent], bridge_id, request_id=request_id, announce_room_id=room_id
        )
        assert response.status_code == 422
        assert _code(response) == "ANNOUNCE_ROOM_NOT_DIRECT"
    assert core.dm_calls == []
    assert posts.calls == []


async def test_an_announcement_needs_a_bridge(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    welcome = await chats.new_chat(chats.alice, agent, "welcome")

    response = await chats.client.post(
        "/chats",
        json={"agentId": agent.id, "requestId": "c1", "announceRoomId": welcome},
        headers=chats.as_user(chats.alice),
    )

    assert response.status_code == 422
    assert _code(response) == "ANNOUNCE_NEEDS_BRIDGE"


# ── Teams: the person's chat with the Switch app ─────────────────────────────

ALICE_ENTRA = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
TEAMS_CHAT_LINK = "https://teams.microsoft.com/l/chat/0/0?users=28:app&tenantId=t"


async def _teams(chats: _Harness) -> tuple[str, _FakeCore]:
    """A running Teams bridge on which Alice has linked her work account. Its
    direct chat is her one-to-one chat with the app, not a private channel."""
    async with chats.factory() as session:
        bot = Client(
            transport_user_id="@teams-bot:switch.test",
            display_name="Teams Bot",
            type="bridge",
        )
        session.add(bot)
        await session.flush()
        bridge = CollaborationBridge(
            tenant_id=TENANT,
            type="teams",
            display_name="Acme Teams",
            connection_config={},
            client_id=bot.id,
            status="active",
            channel_creation_enabled=True,
        )
        session.add(bridge)
        await session.flush()
        person = Client(
            transport_user_id="@teams-alice:switch.test",
            display_name="alice.t",
            type="human",
        )
        session.add(person)
        await session.flush()
        external = ExternalUser(
            bridge_id=bridge.id,
            external_user_id=ALICE_ENTRA,
            external_username="alice.t",
            client_id=person.id,
        )
        session.add(external)
        await session.flush()
        session.add(
            ExternalUserClaim(external_user_id=external.id, user_id=chats.alice.id)
        )
        await session.commit()
        bridge_id = bridge.id
    core = _FakeCore("@teams-bot:switch.test", {"alice.t": ALICE_ENTRA})

    async def create_dm_channel(
        *, agent_name: str, user_name: str, user_external_id: str
    ) -> str:
        core.dm_calls.append(
            {
                "agent_name": agent_name,
                "user_name": user_name,
                "user_external_id": user_external_id,
            }
        )
        # Teams keeps one chat per person and app: asking again answers it.
        return "a:chat-alice"

    async def channel_web_url(external_channel_id: str) -> str | None:
        return TEAMS_CHAT_LINK

    core.adapter.create_dm_channel = create_dm_channel
    core.adapter.dm_channel_is_private_channel = False
    core.adapter.channel_web_url = channel_web_url
    collab = _FakeCollabLifecycle({bridge_id: core})
    chats.room_service._collab_lifecycle = collab  # type: ignore[assignment]
    chats.service._collab_lifecycle = collab  # type: ignore[assignment]
    return bridge_id, core


async def _create_with_greeting(
    chats: _Harness, agent: Agent, bridge_id: str, request_id: str
) -> httpx.Response:
    return await chats.client.post(
        "/chats",
        json={
            "agentIds": [agent.id],
            "requestId": request_id,
            "bridgeId": bridge_id,
            "greeting": "Hi Alice, this is our chat. What do you mostly work on?",
        },
        headers=chats.as_user(chats.alice),
    )


async def _existing_direct_room(
    chats: _Harness, bridge_id: str, agents: list[Agent]
) -> str:
    """The room Alice's chat with the app already is: made when she first
    wrote to the app there."""
    async with chats.factory() as session:
        room = Room(
            tenant_id=TENANT,
            transport_room_id="!alice-teams-dm:switch.test",
            name="alice.t",
            description="",
            channel_type="direct",
            bridge_id=bridge_id,
            external_channel_id="a:chat-alice",
            owner_id=chats.alice.id,
            created_by=chats.alice.id,
            read_visibility="private",
            write_visibility="private",
        )
        session.add(room)
        await session.flush()
        await RoomStore().add_agents(session, room.id, [agent.id for agent in agents])
        await session.commit()
        return room.id


async def test_a_teams_chat_is_a_direct_room_in_the_persons_chat_with_the_app(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, core = await _teams(chats)

    response = await _create(chats, [agent], bridge_id)

    assert response.status_code == 200, response.text
    chat = response.json()["chat"]
    assert chat["bridgeType"] == "teams"
    # A direct room: its one agent answers every message, no @ needed.
    assert chat["channelType"] == "direct"
    assert core.dm_calls == [
        {
            "agent_name": "helper",
            "user_name": "alice.t",
            "user_external_id": ALICE_ENTRA,
        }
    ]
    async with chats.factory() as session:
        room = await session.get(Room, chat["roomId"])
        assert room is not None
        assert room.external_channel_id == "a:chat-alice"
        assert room.description == "Microsoft Teams chat with helper"


async def test_the_teams_chat_is_announced_as_a_chat_not_a_channel(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    welcome = await chats.new_chat(chats.alice, agent, "welcome")
    bridge_id, _ = await _teams(chats)

    response = await _create(chats, [agent], bridge_id, announce_room_id=welcome)

    assert response.status_code == 200, response.text
    assert [call["body"] for call in posts.calls] == [
        f"Switch opened a chat for us in Microsoft Teams: [open it]({TEAMS_CHAT_LINK})"
        " — let’s continue there."
    ]


async def test_a_teams_chat_already_a_room_with_the_agent_alone_becomes_the_chat(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    existing = await _existing_direct_room(chats, bridge_id, [agent])

    first = await _create_with_greeting(chats, agent, bridge_id, "c1")
    again = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert first.status_code == 200, first.text
    assert again.status_code == 200, again.text
    assert first.json()["chat"]["roomId"] == existing
    assert again.json()["chat"]["roomId"] == existing
    operation_id = chats.service._operation_id(TENANT, chats.alice.id, "c1")
    # The opener the agent would have joined with, said once.
    assert posts.calls == [
        {
            "agent_id": agent.id,
            "room_id": existing,
            "body": "Hi Alice, this is our chat. What do you mostly work on?",
            "thread_root_id": None,
            "client_txn_id": f"handoff-greeting:{operation_id}",
        }
    ]
    async with chats.factory() as session:
        rooms = (
            await session.execute(
                select(func.count())
                .select_from(Room)
                .where(Room.external_channel_id == "a:chat-alice")
            )
        ).scalar_one()
    assert rooms == 1


async def test_a_teams_chat_already_a_room_with_other_agents_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    other = await chats.agent("other", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    await _existing_direct_room(chats, bridge_id, [agent, other])

    response = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert response.status_code == 409
    assert _code(response) == "CHAT_IN_USE"
    assert "!invite-agent @helper" in response.json()["detail"]["message"]
    assert posts.calls == []


async def _rooms_on_alices_chat(chats: _Harness) -> list[Room]:
    async with chats.factory() as session:
        return list(
            (
                await session.execute(
                    select(Room).where(Room.external_channel_id == "a:chat-alice")
                )
            ).scalars()
        )


async def test_a_teams_chat_already_an_archived_room_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    existing = await _existing_direct_room(chats, bridge_id, [agent])
    async with chats.factory() as session:
        await session.execute(
            update(Room)
            .where(Room.id == existing)
            .values(archived_at=datetime.now(UTC))
        )
        await session.commit()

    response = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert response.status_code == 409
    assert _code(response) == "CHAT_IN_USE"
    assert response.json()["detail"]["message"] == (
        "Your chat with the Switch app in Microsoft Teams belongs to an archived "
        "room in Switch. Restore that room to continue there."
    )
    assert posts.calls == []
    [room] = await _rooms_on_alices_chat(chats)
    assert room.id == existing
    assert room.archived_at is not None


@pytest.mark.parametrize("channel_type", ["group", "channel_private"])
async def test_a_teams_chat_already_a_room_that_is_not_direct_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch, channel_type: str
) -> None:
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    existing = await _existing_direct_room(chats, bridge_id, [agent])
    async with chats.factory() as session:
        await session.execute(
            update(Room).where(Room.id == existing).values(channel_type=channel_type)
        )
        await session.commit()

    response = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert response.status_code == 409
    assert _code(response) == "CHAT_IN_USE"
    assert response.json()["detail"]["message"] == (
        "Your chat with the Switch app in Microsoft Teams is already used by "
        "another room in Switch, so it cannot be your chat with helper."
    )
    assert posts.calls == []
    assert [room.id for room in await _rooms_on_alices_chat(chats)] == [existing]


async def test_a_teams_chat_already_a_room_the_agent_left_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal names what stands in the way: the agent isn't there."""
    posts = _Posts(chats, monkeypatch)
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    existing = await _existing_direct_room(chats, bridge_id, [])

    response = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert response.status_code == 409
    assert _code(response) == "CHAT_IN_USE"
    assert response.json()["detail"]["message"] == (
        "Your chat with the Switch app in Microsoft Teams is already a room in "
        "Switch, with no agent in it. Continue there: bring helper in with "
        "!invite-agent @helper."
    )
    assert posts.calls == []
    assert [room.id for room in await _rooms_on_alices_chat(chats)] == [existing]
    async with chats.factory() as session:
        assert await RoomStore().get_agent_ids(session, existing) == []


async def test_a_teams_chat_the_agent_leaves_while_it_is_opened_is_refused(
    chats: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    bridge_id, _ = await _teams(chats)
    existing = await _existing_direct_room(chats, bridge_id, [agent])
    greeted: list[str] = []

    async def post_as_agent(
        tenant_id: str,
        agent_id: str,
        room_id: str,
        body: str,
        *,
        thread_root_id: str | None,
        client_txn_id: str,
    ) -> str | None:
        greeted.append(room_id)
        return None

    monkeypatch.setattr(chats.service._router, "post_as_agent", post_as_agent)

    response = await _create_with_greeting(chats, agent, bridge_id, "c1")

    assert response.status_code == 409
    assert _code(response) == "CHAT_IN_USE"
    assert response.json()["detail"]["message"] == (
        "helper left your chat with the Switch app in Microsoft Teams while "
        "Switch was opening it. Continue there: bring it back with "
        "!invite-agent @helper."
    )
    assert greeted == [existing]
    assert [room.id for room in await _rooms_on_alices_chat(chats)] == [existing]
