from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.addressing import owner_and_owner_agents_policy
from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import COMMANDS_BY_NAME, _cmd_remove_agent
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Room
from switch_core.delivery.addressing import AddressingDecision, SenderPrincipal

_ALICE = "user-alice"
_BOB = "user-bob"
_CAROL = "user-carol"  # owns the room


def _agent(
    agent_id: str,
    name: str,
    *,
    owner_id: str | None,
    can_manage_agents: bool = False,
    open_to_anyone: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=agent_id,
        name=name,
        display_name=None,
        owner_id=owner_id,
        can_manage_agents=can_manage_agents,
        addressing_policy=(
            None if open_to_anyone else owner_and_owner_agents_policy().model_dump()
        ),
    )


_TARGET = _agent("a1", "alice-agent", owner_id=_ALICE)


class _Harness:
    """A fake admin client plus the resolver the command builds.

    `allowed` is what the target's addressing policy says to the sender;
    `principal` is who the sender resolves to; `admins` are the Switch users
    who administer the workspace, and `operators` those who run the server.
    `removes=False` is a concurrent removal that took the agent out first, so
    this one takes out nobody. `types` is each reply's message type.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        allowed: bool,
        principal: SenderPrincipal | None,
        agents: dict[str, SimpleNamespace],
        room_agent_ids: list[str],
        admins: set[str] = frozenset(),  # type: ignore[assignment]
        operators: set[str] = frozenset(),  # type: ignore[assignment]
        aliases: dict[str, str] | None = None,
        channel_type: str = "channel_public",
        removes: bool = True,
    ) -> None:
        self.posted: list[str] = []
        self.types: list[AdminMessageType] = []
        self.removed: list[tuple[str, list[str]]] = []
        users = {
            uid: SimpleNamespace(
                id=uid,
                # `user-alice` is "alice", alice@example.invalid: who a
                # `!remove-user` in a room on no messaging app is matched to.
                name=uid.removeprefix("user-"),
                email=f"{uid.removeprefix('user-')}@example.invalid",
                metadata_={},
                role="admin" if uid in operators else "member",
            )
            for uid in (_ALICE, _BOB, _CAROL)
        }
        room = Room(
            id="room-1",
            owner_id=_CAROL,
            read_visibility="public",
            write_visibility="public",
            channel_type=channel_type,
        )

        @asynccontextmanager
        async def _tenant_session(_factory: Any, _tenant_id: str):  # type: ignore[no-untyped-def]
            yield SimpleNamespace(get=_session_get)

        async def _session_get(model: Any, key: str) -> Any:
            return room if model is Room else users.get(key)

        class _Resolver:
            def __init__(self, **_kw: Any) -> None:
                pass

            async def permitted(self, _session: Any, **_kw: Any) -> AddressingDecision:
                return AddressingDecision(allowed=allowed, refusal="no")

            async def resolve_sender(self, _session: Any, _sender: str) -> Any:
                return principal

        monkeypatch.setattr(commands, "tenant_session", _tenant_session)
        monkeypatch.setattr(commands, "AddressingResolver", _Resolver)

        async def _resolve_room_meta(_room_id: str) -> SimpleNamespace:
            return SimpleNamespace(room_id="room-1", name="Feature room")

        async def _reply_command(_room_id, body, **kw):  # type: ignore[no-untyped-def]
            self.posted.append(body)
            self.types.append(kw.get("message_type", AdminMessageType.COMMAND_RESULT))

        async def _get_agent(_session, agent_id):  # type: ignore[no-untyped-def]
            return agents.get(agent_id)

        async def _get_agent_ids(_session, _room_id):  # type: ignore[no-untyped-def]
            return list(room_agent_ids)

        async def _get_agent_id_by_alias(_session, _room_id, token):  # type: ignore[no-untyped-def]
            return (aliases or {}).get(token)

        async def _administers_on_record(_session, _factory, _users, user, **_kw):  # type: ignore[no-untyped-def]
            return user.id in admins or user.id in operators

        monkeypatch.setattr(commands, "administers_on_record", _administers_on_record)

        async def _remove_agents_from_room(room_id, agent_ids, **_kw):  # type: ignore[no-untyped-def]
            self.removed.append((room_id, list(agent_ids)))
            return len(agent_ids) if removes else 0

        async def _admin_room_ids(*_a: object, **_kw: object) -> set[str]:
            return set()

        self.client = SimpleNamespace(
            session_factory=None,
            tenant_id="tenant-1",
            client_store=None,
            _resolve_room_meta=_resolve_room_meta,
            reply_command=_reply_command,
            _agent_store=SimpleNamespace(get=_get_agent),
            _room_store=SimpleNamespace(
                get_agent_ids=_get_agent_ids,
                get_agent_id_by_alias=_get_agent_id_by_alias,
                admin_room_ids=_admin_room_ids,
            ),
            _room_role_store=None,
            _external_user_store=None,
            _connections=SimpleNamespace(live_connection_ids=lambda: set()),
            _user_store=None,
            _room_service=SimpleNamespace(
                remove_agents_from_room=_remove_agents_from_room
            ),
        )

    async def run(self, args: str) -> None:
        event = SimpleNamespace(
            command="remove-agent",
            args=args,
            thread_id=None,
            user_id="@sender:x",
            user_name="sender",
        )
        await _cmd_remove_agent(
            self.client,  # type: ignore[arg-type]
            SimpleNamespace(room_id="!m:x"),  # type: ignore[arg-type]
            event,  # type: ignore[arg-type]
            False,
        )


def _person(*user_ids: str) -> SenderPrincipal:
    return SenderPrincipal("user", "ext-1", list(user_ids), None)


def _agent_sender(agent: SimpleNamespace) -> SenderPrincipal:
    return SenderPrincipal("agent", agent.id, [], agent.owner_id)


class TestRemoveAgentCommand:
    def test_is_registered_as_an_admin_command_with_a_required_target(self) -> None:
        cmd = COMMANDS_BY_NAME["remove-agent"]
        assert cmd.admin_owned
        assert [arg.required for arg in cmd.args_spec] == [True]

    async def test_the_agents_owner_removes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
        )
        await h.run("@Alice-Agent")
        assert h.removed == [("room-1", ["a1"])]
        assert h.posted == ["Removed **alice-agent (AI agent)** from this room."]

    async def test_alias_names_the_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            aliases={"coder": "a1"},
        )
        await h.run("@coder")
        assert h.removed == [("room-1", ["a1"])]

    async def test_the_rooms_owner_removes_anyones_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_CAROL),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]

    async def test_being_allowed_to_address_it_is_not_enough(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_BOB),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == []
        assert h.posted == [
            "Only the room's owner or a room admin, or the agent's own owner "
            "for their agent, can remove agents or people from this room. "
            "Nothing was changed."
        ]

    async def test_the_operator_removes_an_agent_they_may_not_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_BOB),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            operators={_BOB},
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]

    async def test_a_workspace_admin_is_refused_like_anyone_in_the_room(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_BOB),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            admins={_BOB},
        )
        await h.run("@alice-agent")
        assert h.removed == []

    async def test_unclaimed_person_is_not_an_admin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            admins={_BOB},
        )
        await h.run("@alice-agent")
        assert h.removed == []
        assert "link this chat account" in h.posted[0]

    async def test_an_agent_its_owners_agent_does_not_take_requests_from_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buddy = _agent("b1", "alice-buddy", owner_id=_ALICE)
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_agent_sender(buddy),
            agents={"a1": _TARGET, "b1": buddy},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == []

    async def test_an_agent_that_manages_agents_removes_its_owners_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buddy = _agent("b1", "alice-buddy", owner_id=_ALICE, can_manage_agents=True)
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_agent_sender(buddy),
            agents={"a1": _TARGET, "b1": buddy},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]

    async def test_an_agent_removes_its_owners_agent_that_takes_its_requests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buddy = _agent("b1", "alice-buddy", owner_id=_ALICE)
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_agent_sender(buddy),
            agents={"a1": _TARGET, "b1": buddy},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]

    async def test_an_agent_of_another_owner_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buddy = _agent("b1", "bob-buddy", owner_id=_BOB, can_manage_agents=True)
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_agent_sender(buddy),
            agents={"a1": _TARGET, "b1": buddy},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == []

    async def test_agent_not_in_the_room_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=[],
        )
        await h.run("@alice-agent")
        assert h.removed == []
        assert "No agent named `alice-agent` in this room" in h.posted[0]

    async def test_missing_target_shows_usage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_ALICE),
            agents={},
            room_agent_ids=[],
        )
        await h.run("")
        assert h.removed == []
        assert "Usage" in h.posted[0]


class TestInsideADirectOrGroupConversation:
    """The command is posted in the conversation, so the platform fixing its
    members doesn't stop it."""

    @pytest.mark.parametrize("channel_type", ["direct", "group"])
    async def test_the_agents_owner_removes_it(
        self, monkeypatch: pytest.MonkeyPatch, channel_type: str
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            channel_type=channel_type,
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]

    async def test_the_rooms_owner_removes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_CAROL),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            channel_type="group",
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]


class TestAnAgentOpenToOthers:
    async def test_does_not_use_its_owners_room_owner_rights(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The room owner's agent takes requests from anyone, so whoever asked
        it could otherwise remove other people's agents with her rights."""
        helper = _agent("h1", "carol-helper", owner_id=_CAROL, open_to_anyone=True)
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_agent_sender(helper),
            agents={"a1": _TARGET, "h1": helper},
            room_agent_ids=["a1", "h1"],
        )
        await h.run("@alice-agent")
        assert h.removed == []
        assert "takes requests from people other than its owner" in h.posted[0]

    async def test_the_owners_closed_agent_still_does(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = _agent("h1", "carol-helper", owner_id=_CAROL)
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_agent_sender(helper),
            agents={"a1": _TARGET, "h1": helper},
            room_agent_ids=["a1", "h1"],
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]


class TestRemoveAgentMarksTheRoomChange:
    """A platform that answered the command privately (Teams' `/` menu) tells
    the room who made a change, so the result says whether it made one."""

    async def test_an_agent_removed_is_a_room_change(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.types == [AdminMessageType.ROOM_CHANGE]

    async def test_an_agent_a_concurrent_removal_took_out_first_is_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=False,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
            removes=False,
        )
        await h.run("@alice-agent")
        assert h.removed == [("room-1", ["a1"])]
        assert h.posted == ["**alice-agent (AI agent)** had left this room already."]
        assert h.types == [AdminMessageType.COMMAND_RESULT]

    async def test_a_refusal_is_an_ordinary_command_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_BOB),
            agents={"a1": _TARGET},
            room_agent_ids=["a1"],
        )
        await h.run("@alice-agent")
        assert h.removed == []
        assert h.types == [AdminMessageType.COMMAND_RESULT]

    @pytest.mark.parametrize("args", ["@alice-agent", ""])
    async def test_nobody_to_remove_is_an_ordinary_command_result(
        self, monkeypatch: pytest.MonkeyPatch, args: str
    ) -> None:
        h = _Harness(
            monkeypatch,
            allowed=True,
            principal=_person(_ALICE),
            agents={"a1": _TARGET},
            room_agent_ids=[],
        )
        await h.run(args)
        assert h.removed == []
        assert h.types == [AdminMessageType.COMMAND_RESULT]
