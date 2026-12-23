"""The mentionable Discord role that makes an agent's name autocomplete.

An agent is not a Discord member — one bot serves all of them — so nothing
Discord knows about carries an agent's name, and `@` in the composer never
offers one. A role is the one handle a bot can mint that does appear there. It
is left empty and permissionless: it exists to be completable, and mentioning
it notifies nobody.

The awkward part is that a Discord role carries no metadata, so there is
nowhere to record that a role is ours. These pin down what follows from that.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord
import pytest

from switch_core.bridges.collaboration.adapter import AgentIdentity
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)

GUILD_ID = 900


def _agent(name: str, description: str = "") -> AgentIdentity:
    return AgentIdentity(
        agent_id=f"id-{name}", name=name, description=description, display_name=None
    )


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeResponse:
    status = 403
    reason = "Forbidden"


class _FakeRole:
    def __init__(
        self,
        role_id: int,
        name: str,
        *,
        members: list[object] | None = None,
        guild: _FakeGuild | None = None,
    ) -> None:
        self.id = role_id
        self.name = name
        self.members = members or []
        self._guild = guild

    async def edit(self, *, name: str, reason: str | None = None) -> None:
        assert self._guild is not None
        self._guild.edited.append((self.id, name))
        self.name = name

    async def delete(self, *, reason: str | None = None) -> None:
        assert self._guild is not None
        if self._guild.delete_error is not None:
            raise self._guild.delete_error
        self._guild.roles.remove(self)
        self._guild.deleted.append(self.id)


class _FakeGuild:
    def __init__(self, roles: list[_FakeRole] | None = None) -> None:
        self.id = GUILD_ID
        self.roles = roles or []
        for role in self.roles:
            role._guild = self
        self.created: list[dict[str, Any]] = []
        self.deleted: list[int] = []
        self.edited: list[tuple[int, str]] = []
        self.create_error: Exception | None = None
        self.delete_error: Exception | None = None
        self._next_id = 1000

    def get_role(self, role_id: int) -> _FakeRole | None:
        return next((r for r in self.roles if r.id == role_id), None)

    async def create_role(self, **kwargs: Any) -> _FakeRole:
        if self.create_error is not None:
            raise self.create_error
        self.created.append(kwargs)
        self._next_id += 1
        role = _FakeRole(self._next_id, kwargs["name"], guild=self)
        self.roles.append(role)
        return role


class _FakeClient:
    def __init__(self, guild: _FakeGuild) -> None:
        self._guild = guild
        self.user = object()

    def get_guild(self, guild_id: int) -> _FakeGuild | None:
        return self._guild if guild_id == self._guild.id else None


def _adapter(guild: _FakeGuild, *, agent_roles: bool = True) -> DiscordAdapter:
    made = DiscordAdapter(
        config=DiscordConnectionConfig(
            bot_token="token", guild_id=str(GUILD_ID), agent_roles=agent_roles
        )
    )
    made._connection._client = _FakeClient(guild)  # type: ignore[assignment]
    return made


def _http(code: int) -> discord.HTTPException:
    error = discord.HTTPException(_FakeResponse(), "no")
    error.code = code
    return error


# ── Provisioning ─────────────────────────────────────────────────────────────


def test_an_agent_gets_a_mentionable_role_of_its_own() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert len(guild.created) == 1
    made = guild.created[0]
    assert made["name"] == "flint-tracker"
    assert made["mentionable"] is True


def test_the_role_carries_no_permissions_and_is_not_hoisted() -> None:
    # It exists to be completable. Anything else it granted would be a
    # privilege nobody asked for, attached to a name people will mention.
    guild = _FakeGuild()
    adapter = _adapter(guild)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    made = guild.created[0]
    assert made["permissions"] == discord.Permissions.none()
    assert made["hoist"] is False


def test_provisioning_the_same_agent_twice_makes_one_role() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))
    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert len(guild.created) == 1


def test_nothing_is_created_when_the_setting_is_off() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild, agent_roles=False)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert guild.created == []


# ── Roles made by hand ───────────────────────────────────────────────────────


def test_a_role_already_named_for_the_agent_is_adopted() -> None:
    """Where the bot may not manage roles, making one by hand is the only way
    to use this — so a role whose name is exactly an agent's is taken to be
    that agent's rather than duplicated."""
    guild = _FakeGuild([_FakeRole(7, "flint-tracker")])
    adapter = _adapter(guild)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert guild.created == []
    assert adapter._agent_role_ids["flint-tracker"] == 7


def test_a_similarly_named_role_is_not_captured() -> None:
    # The match has to be exact: a server's own role must never be taken over
    # by an agent that happens to be named nearby.
    guild = _FakeGuild([_FakeRole(7, "Flint Trackers")])
    adapter = _adapter(guild)

    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert len(guild.created) == 1


# ── Retiring an agent ────────────────────────────────────────────────────────


def test_the_role_goes_when_the_agent_does() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)
    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    _run(adapter.remove_agent_identity(_agent("flint-tracker")))

    assert guild.deleted == [1001]


def test_a_role_people_are_wearing_is_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A role carries no metadata, so an agent's is recognised by name alone.

    That is fine for mentioning — the worst case is a stale pill — but deleting
    on a name match could take out somebody's real role. An agent's own role
    never has members, so one that does is not ours.
    """
    guild = _FakeGuild([_FakeRole(7, "flint-tracker", members=[object()])])
    adapter = _adapter(guild)

    with caplog.at_level(logging.WARNING):
        _run(adapter.remove_agent_identity(_agent("flint-tracker")))

    assert guild.deleted == []
    assert "not ours to delete" in caplog.text


def test_removing_an_agent_that_never_had_a_role_is_quiet() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)

    _run(adapter.remove_agent_identity(_agent("flint-tracker")))

    assert guild.deleted == []


# ── Renaming an agent ────────────────────────────────────────────────────────


def test_a_rename_renames_the_same_role() -> None:
    """Editing the role in place keeps its id, so a pill already posted for
    the agent still resolves, and no second role is minted."""
    guild = _FakeGuild()
    adapter = _adapter(guild)
    _run(adapter.create_agent_identity(_agent("notes-taker")))

    _run(adapter.rename_agent_identity("notes-taker", _agent("meeting-scribe")))

    assert guild.edited == [(1001, "meeting-scribe")]
    assert len(guild.created) == 1
    assert adapter._agent_role_ids == {"meeting-scribe": 1001}
    assert adapter.translate_outbound("ask @meeting-scribe") == "ask <@&1001>"
    assert adapter.translate_outbound("ask @notes-taker") == "ask @notes-taker"
    assert adapter.translate_inbound("hey <@&1001>") == "hey @meeting-scribe"


def test_a_rename_finds_a_role_made_by_hand_by_its_old_name() -> None:
    guild = _FakeGuild([_FakeRole(7, "notes-taker")])
    adapter = _adapter(guild)

    _run(adapter.rename_agent_identity("notes-taker", _agent("meeting-scribe")))

    assert guild.edited == [(7, "meeting-scribe")]
    assert guild.created == []
    assert adapter._agent_role_ids == {"meeting-scribe": 7}


def test_a_rename_with_no_role_to_rename_makes_one() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)

    _run(adapter.rename_agent_identity("notes-taker", _agent("meeting-scribe")))

    assert guild.edited == []
    assert [made["name"] for made in guild.created] == ["meeting-scribe"]
    assert adapter._agent_role_ids == {"meeting-scribe": 1001}


def test_a_rename_does_nothing_when_the_setting_is_off() -> None:
    guild = _FakeGuild([_FakeRole(7, "notes-taker")])
    adapter = _adapter(guild, agent_roles=False)

    _run(adapter.rename_agent_identity("notes-taker", _agent("meeting-scribe")))

    assert guild.edited == []
    assert guild.created == []


# ── A server that cannot host them ───────────────────────────────────────────


def test_a_missing_manage_roles_permission_is_named_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild = _FakeGuild()
    guild.create_error = discord.Forbidden(_FakeResponse(), "missing perms")
    adapter = _adapter(guild)

    with caplog.at_level(logging.WARNING):
        _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))
        _run(adapter.create_agent_identity(_agent("chalk-tracker", "Tracks chalk")))

    complaints = [
        r for r in caplog.records if "agent roles are unavailable" in r.getMessage()
    ]
    assert len(complaints) == 1
    assert "Manage Roles" in complaints[0].getMessage()


def test_a_server_out_of_roles_says_so_rather_than_retrying(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Discord caps a server at 250 roles, hard. Nothing about that gets better
    # by asking again, so it stops and names the cap.
    guild = _FakeGuild()
    guild.create_error = _http(30005)
    adapter = _adapter(guild)

    with caplog.at_level(logging.WARNING):
        _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))
        _run(adapter.create_agent_identity(_agent("chalk-tracker", "Tracks chalk")))

    assert guild.created == []
    assert "250 roles" in caplog.text


def test_an_unrecognised_refusal_is_not_swallowed() -> None:
    # Latching on anything at all would turn a transient Discord outage into a
    # bridge that quietly never provisions again.
    guild = _FakeGuild()
    guild.create_error = _http(50035)
    adapter = _adapter(guild)

    with pytest.raises(discord.HTTPException):
        _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))


# ── Translation ──────────────────────────────────────────────────────────────


def test_a_role_mention_arrives_as_the_agents_name() -> None:
    """Picking the agent from the `@` menu sends `<@&id>`, not the typed name.

    Resolving it back is what lets the rest of Switch treat it as an ordinary
    mention — the addressing layer matches on the name and knows nothing about
    Discord.
    """
    guild = _FakeGuild([_FakeRole(7, "flint-tracker")])
    adapter = _adapter(guild)

    assert adapter.translate_inbound("hey <@&7> look") == "hey @flint-tracker look"


def test_a_mention_of_a_role_we_know_nothing_about_still_reads_as_a_name() -> None:
    guild = _FakeGuild([_FakeRole(7, "moderators")])
    adapter = _adapter(guild)

    assert adapter.translate_inbound("<@&7> please") == "@moderators please"


def test_a_mention_of_a_role_that_is_gone_is_left_as_it_came() -> None:
    adapter = _adapter(_FakeGuild())

    assert adapter.translate_inbound("<@&7> please") == "<@&7> please"


def test_an_agent_name_goes_out_as_its_role_pill() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)
    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert adapter.translate_outbound("ask @flint-tracker") == "ask <@&1001>"


def test_inline_code_agent_mention_stays_literal() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)
    _run(adapter.create_agent_identity(_agent("flint-tracker", "Tracks flint")))

    assert (
        adapter.translate_outbound("ask @flint-tracker, e.g. `@flint-tracker status`")
        == "ask <@&1001>, e.g. `@flint-tracker status`"
    )


def test_a_name_that_is_not_an_agents_is_not_turned_into_a_ping() -> None:
    """Only roles this bridge minted or adopted for an agent become pills.

    Anything wider and a passing "@moderators" in an agent's message becomes a
    real ping of somebody's real role.
    """
    guild = _FakeGuild([_FakeRole(7, "moderators")])
    adapter = _adapter(guild)

    assert adapter.translate_outbound("ask @moderators") == "ask @moderators"


def test_connect_form_names_the_guild_a_server_as_discord_does() -> None:
    schema = DiscordConnectionConfig.model_json_schema()
    assert schema["properties"]["guild_id"]["title"] == "Server ID"
    assert "guild_id" in schema["required"]


# ── Batched sync and reconnect ───────────────────────────────────────────────


def test_sync_agent_identities_fetches_the_guild_once() -> None:
    guild = _FakeGuild()
    adapter = _adapter(guild)
    fetches = 0

    class _UncachedClient:
        user = object()

        def get_guild(self, _guild_id: int) -> None:
            return None

        async def fetch_guild(self, guild_id: int) -> _FakeGuild:
            nonlocal fetches
            fetches += 1
            assert guild_id == GUILD_ID
            return guild

    adapter._connection._client = _UncachedClient()  # type: ignore[union-attr,assignment]
    agents = [_agent(f"agent-{i}") for i in range(12)]

    failures = _run(adapter.sync_agent_identities(agents))

    assert failures == []
    assert fetches == 1
    assert len(guild.created) == 12


def test_sync_agent_identities_reports_all_pending_when_fetch_guild_fails() -> None:
    adapter = _adapter(_FakeGuild())

    class _FailingClient:
        user = object()

        def get_guild(self, _guild_id: int) -> None:
            return None

        async def fetch_guild(self, _guild_id: int) -> _FakeGuild:
            raise RuntimeError("Session is closed")

    adapter._connection._client = _FailingClient()  # type: ignore[union-attr,assignment]
    agents = [
        AgentIdentity(
            agent_id=f"id-{i}",
            name=f"agent-{i}",
            description="",
            display_name=f"Agent {i}",
        )
        for i in range(3)
    ]

    failures = _run(adapter.sync_agent_identities(agents))

    assert [name for name, _ in failures] == ["agent-0", "agent-1", "agent-2"]
    assert adapter._agent_labels == {
        "agent-0": "Agent 0",
        "agent-1": "Agent 1",
        "agent-2": "Agent 2",
    }


def test_attach_shared_connection_refires_only_when_generation_advances() -> None:
    class _Conn:
        def __init__(self) -> None:
            self.generation = 1

    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(guild_id=str(GUILD_ID), event_delivery="shared")
    )
    attached = 0

    def _on_attached() -> None:
        nonlocal attached
        attached += 1

    adapter.set_on_attached(_on_attached)
    conn = _Conn()

    adapter.attach_shared_connection(conn)  # type: ignore[arg-type]
    adapter.attach_shared_connection(conn)  # type: ignore[arg-type]
    assert attached == 1

    conn.generation = 2
    adapter.attach_shared_connection(conn)  # type: ignore[arg-type]
    adapter.attach_shared_connection(conn)  # type: ignore[arg-type]
    assert attached == 2
