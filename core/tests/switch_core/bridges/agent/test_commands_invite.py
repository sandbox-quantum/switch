from __future__ import annotations

import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import COMMANDS_BY_NAME, _cmd_invite
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.delivery.addressing import (
    ADDRESSING_DENIED_MESSAGE,
    ADDRESSING_UNCLAIMED_MESSAGE,
    AddressingDecision,
)

# Matches a live `@<handle>` mention token (same char class Switch re-parses).
_MENTION = re.compile(r"@[A-Za-z0-9._-]+")


class _Room(SimpleNamespace):
    pass


class _Resolver:
    """Answers `permitted` with a fixed decision and records who asked."""

    def __init__(self, decision: AddressingDecision) -> None:
        self.decision = decision
        self.asked: list[tuple[str, str]] = []

    async def permitted(self, _session, *, agent, room_id, sender):  # type: ignore[no-untyped-def]
        self.asked.append((agent.name, sender))
        return self.decision


def _use_resolver(
    monkeypatch: pytest.MonkeyPatch, decision: AddressingDecision
) -> _Resolver:
    resolver = _Resolver(decision)
    monkeypatch.setattr(commands, "_command_resolver", lambda _host: resolver)
    return resolver


@pytest.fixture(autouse=True)
def _poster_may_address(monkeypatch: pytest.MonkeyPatch) -> _Resolver:
    """Unless a test says otherwise, the poster may address every agent."""
    return _use_resolver(monkeypatch, AddressingDecision(allowed=True, refusal=""))


def _build_client(
    *, registry: dict[str, Any], room_agent_ids: list[str], inserts: bool = True
) -> tuple[SimpleNamespace, list[str], list[tuple[str, list[str]]]]:
    """A fake admin client capturing replies and add_agents_to_room calls.

    `registry` maps a lowercased agent name to its agent record (mirrors the
    case-insensitive `get_by_name_insensitive` lookup). `inserts=False` is a
    concurrent add that put the agent in first, so this one adds nobody.
    `client.steps` is the order replies and the add's own steps happened in.
    """
    posted: list[str] = []
    added: list[tuple[str, list[str]]] = []
    steps: list[str] = []

    @asynccontextmanager
    async def _session_factory():  # type: ignore[no-untyped-def]
        yield SimpleNamespace()

    async def _resolve_room_meta(_room_id: str) -> SimpleNamespace:
        return SimpleNamespace(room_id="room-1", name="Feature room")

    async def _reply_command(_room_id, body, **_kw):  # type: ignore[no-untyped-def]
        posted.append(body)
        steps.append(f"reply: {body}")

    async def _get_by_name_insensitive(_session, name):  # type: ignore[no-untyped-def]
        return registry.get(name.lower())

    async def _get_agent_ids(_session, _room_id):  # type: ignore[no-untyped-def]
        return list(room_agent_ids)

    async def _add_agents_to_room(  # type: ignore[no-untyped-def]
        room_id, agent_names, once_recorded
    ):
        added.append((room_id, list(agent_names)))
        if inserts:
            steps.append("recorded")
            await once_recorded()
        steps.append("membership")
        return len(agent_names) if inserts else 0

    client = SimpleNamespace(
        session_factory=_session_factory,
        _resolve_room_meta=_resolve_room_meta,
        reply_command=_reply_command,
        _agent_store=SimpleNamespace(get_by_name_insensitive=_get_by_name_insensitive),
        _room_store=SimpleNamespace(get_agent_ids=_get_agent_ids),
        _room_service=SimpleNamespace(add_agents_to_room=_add_agents_to_room),
        steps=steps,
    )
    return client, posted, added


def _event(args: str) -> SimpleNamespace:
    return SimpleNamespace(
        command="invite-agent", args=args, thread_id=None, user_id="@poster:x"
    )


def _agent(
    agent_id: str, name: str, display_name: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(id=agent_id, name=name, display_name=display_name)


_ALICE = _agent("a1", "claude-code.alice")


class TestInviteCommand:
    async def test_invites_agent_not_in_room(self) -> None:
        client, posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=["a2"]
        )
        # Case-insensitive token resolves to the canonical name.
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@Claude-Code.Alice"), False
        )
        assert added == [("room-1", ["claude-code.alice"])]
        assert len(posted) == 1
        assert "claude-code.alice" in posted[0]
        assert "Added" in posted[0]

    async def test_added_is_said_before_the_agent_joins(self) -> None:
        """The agent's greeting follows its membership row, so "Added" comes
        first wherever the two land in one stream."""
        client, _posted, _added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert client.steps == [
            "recorded",
            "reply: Added **claude-code.alice (AI agent)** to this room.",
            "membership",
        ]

    async def test_an_add_that_put_nobody_in_says_already_in_the_room(self) -> None:
        client, posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[], inserts=False
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert added == [("room-1", ["claude-code.alice"])]
        assert posted == ["**claude-code.alice (AI agent)** is already in this room."]

    async def test_unknown_agent_is_reported(self) -> None:
        client, posted, added = _build_client(registry={}, room_agent_ids=[])
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@nobody"), False)
        assert added == []
        assert "No agent named" in posted[0]

    async def test_agent_already_in_room(self) -> None:
        client, posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=["a1"]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert added == []
        assert "already in this room" in posted[0]

    async def test_missing_target_shows_usage(self) -> None:
        client, posted, added = _build_client(registry={}, room_agent_ids=[])
        await _cmd_invite(client, _Room(room_id="!m:x"), _event(""), False)
        assert added == []
        assert "Usage" in posted[0]


class TestInviteCommandMarksTheRoomChange:
    """A platform that answered the command privately (Teams' `/` menu) tells
    the room who made a change, so the result says whether it made one."""

    async def _types(self, registry: dict[str, Any], args: str) -> list[object]:
        client, _posted, _added = _build_client(registry=registry, room_agent_ids=[])
        types: list[object] = []

        async def _reply_command(_room_id, _body, **kw):  # type: ignore[no-untyped-def]
            types.append(kw.get("message_type"))

        client.reply_command = _reply_command
        await _cmd_invite(client, _Room(room_id="!m:x"), _event(args), False)
        return types

    async def test_an_agent_added_is_a_room_change(self) -> None:
        types = await self._types({"claude-code.alice": _ALICE}, "@claude-code.alice")
        assert types == [AdminMessageType.ROOM_CHANGE]

    async def test_a_refusal_is_an_ordinary_command_result(self) -> None:
        assert await self._types({}, "@nobody") == [None]


class TestInviteCommandAddressing:
    """The shared invite rule: the poster is in the room, so the agent's own
    "who can address me" setting decides."""

    async def test_asks_whether_the_poster_may_address_the_agent(
        self, _poster_may_address: _Resolver
    ) -> None:
        client, _posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert _poster_may_address.asked == [("claude-code.alice", "@poster:x")]
        assert added == [("room-1", ["claude-code.alice"])]

    async def test_refuses_an_agent_the_poster_may_not_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _use_resolver(
            monkeypatch,
            AddressingDecision(allowed=False, refusal=ADDRESSING_DENIED_MESSAGE),
        )
        client, posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert added == []
        assert posted == [
            "You can't invite claude-code.alice (AI agent): it doesn't take requests from "
            "you, so you can't bring it into a room either. Ask its owner to "
            "invite it, or to let you address it."
        ]
        assert _MENTION.search(posted[0]) is None

    async def test_tells_an_unlinked_poster_to_link_their_account(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _use_resolver(
            monkeypatch,
            AddressingDecision(allowed=False, refusal=ADDRESSING_UNCLAIMED_MESSAGE),
        )
        client, posted, added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert added == []
        assert "doesn't take requests from you" in posted[0]
        assert "link it in Switch Console" in posted[0]

    async def test_an_agent_already_in_the_room_is_reported_before_asking(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolver = _use_resolver(
            monkeypatch,
            AddressingDecision(allowed=False, refusal=ADDRESSING_DENIED_MESSAGE),
        )
        client, posted, _added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=["a1"]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert resolver.asked == []
        assert "already in this room" in posted[0]


class TestInviteCommandDisplayNames:
    async def test_added_notice_names_the_agent_and_keeps_its_identifier(self) -> None:
        agent = _agent("a1", "switchdev", "Switch Dev")
        client, posted, added = _build_client(
            registry={"switchdev": agent}, room_agent_ids=[]
        )
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@switchdev"), False)
        # Routing still goes by the identifier, whatever it is displayed as.
        assert added == [("room-1", ["switchdev"])]
        assert (
            "Added **Switch Dev (AI agent) (`switchdev`)** to this room." == posted[0]
        )

    async def test_already_present_notice_names_the_agent(self) -> None:
        agent = _agent("a1", "switchdev", "Switch Dev")
        client, posted, _added = _build_client(
            registry={"switchdev": agent}, room_agent_ids=["a1"]
        )
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@switchdev"), False)
        assert (
            "**Switch Dev (AI agent) (`switchdev`)** is already in this room."
            == posted[0]
        )

    async def test_no_display_name_names_the_identifier_once(self) -> None:
        client, posted, _added = _build_client(
            registry={"claude-code.alice": _ALICE}, room_agent_ids=[]
        )
        await _cmd_invite(
            client, _Room(room_id="!m:x"), _event("@claude-code.alice"), False
        )
        assert "Added **claude-code.alice (AI agent)** to this room." == posted[0]
        assert "(`claude-code.alice`)" not in posted[0]

    async def test_display_name_cannot_ping_the_channel(self) -> None:
        agent = _agent("a1", "switchdev", "@everyone")
        client, posted, _added = _build_client(
            registry={"switchdev": agent}, room_agent_ids=[]
        )
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@switchdev"), False)
        assert _MENTION.search(posted[0]) is None
        assert "switchdev" in posted[0]

    async def test_display_name_cannot_forge_a_link(self) -> None:
        agent = _agent("a1", "switchdev", "[here](https://example.invalid)")
        client, posted, _added = _build_client(
            registry={"switchdev": agent}, room_agent_ids=["a1"]
        )
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@switchdev"), False)
        assert "](https://example.invalid)" not in posted[0]

    async def test_unknown_token_is_echoed_verbatim(self) -> None:
        agent = _agent("a1", "switchdev", "Switch Dev")
        client, posted, _added = _build_client(
            registry={"switchdev": agent}, room_agent_ids=[]
        )
        await _cmd_invite(client, _Room(room_id="!m:x"), _event("@switchdevv"), False)
        assert "No agent named `switchdevv`" in posted[0]
        assert "Switch Dev" not in posted[0]


class TestInviteCommandRegistration:
    def test_invite_is_admin_owned(self) -> None:
        # The always-present admin client owns and executes `!invite-agent`;
        # agents never run it (only the admin client holds a room_service
        # reference).
        cmd = COMMANDS_BY_NAME["invite-agent"]
        assert cmd.admin_owned is True
