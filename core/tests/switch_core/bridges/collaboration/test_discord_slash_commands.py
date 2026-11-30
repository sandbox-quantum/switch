from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import discord
import pytest

from switch_core.bridges.agent import commands
from switch_core.bridges.agent.commands import (
    COMMANDS,
    COMMANDS_BY_NAME,
    Command,
    CommandArg,
)
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.discord.slash import (
    MAX_DESCRIPTION,
    SlashArgError,
    build_app_commands,
    reassemble_args,
    summarise_description,
    truncate_description,
    validate_args_spec,
)
from switch_core.bridges.collaboration.models import InboundCommand
from switch_core.feature_flags import DECISION_ROUTING

GUILD_ID = 900
CHANNEL_ID = 100
BOT_USER_ID = 42


def _adapter() -> DiscordAdapter:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    adapter._connection._bot_user_id = BOT_USER_ID
    return adapter


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeRole:
    pass


class _FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD_ID
        self.default_role = _FakeRole()


class _FakeOverwrite:
    def __init__(self, view_channel: bool | None) -> None:
        self.view_channel = view_channel


class _FakeChannel:
    def __init__(
        self,
        channel_id: int = CHANNEL_ID,
        *,
        name: str | None = "general",
        everyone_can_view: bool | None = True,
    ) -> None:
        self.id = channel_id
        self.guild = _FakeGuild()
        self.name = name
        self._everyone_can_view = everyone_can_view

    def overwrites_for(self, role: Any) -> _FakeOverwrite:
        return _FakeOverwrite(self._everyone_can_view)


class _FakeThread:
    def __init__(self, parent: _FakeChannel, thread_id: int) -> None:
        self.id = thread_id
        self.parent = parent
        self.parent_id = parent.id
        self.guild = parent.guild
        self.name = "a thread"


class _FakeUser:
    def __init__(self, user_id: int = 7, name: str = "doe.jane") -> None:
        self.id = user_id
        self.name = name


class _FakeOriginalMessage:
    def __init__(self, channel: Any, message_id: int) -> None:
        self.channel = channel
        self.id = message_id


class _FakeInteractionResponse:
    def __init__(self, interaction: _FakeInteraction) -> None:
        self._interaction = interaction

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self._interaction.responses.append({"content": content, "ephemeral": ephemeral})

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self._interaction.defers.append({"ephemeral": ephemeral, "thinking": thinking})


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.error: Exception | None = None

    async def send(self, content: str, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append({"content": content, **kwargs})


class _FakeInteraction:
    """Enough of discord.Interaction for the slash path.

    Records what was sent and when, so a test can assert the acknowledgement
    goes out BEFORE any Switch work — the ~3s interaction deadline depends on
    that ordering, not on how fast the dispatch happens to be.
    """

    def __init__(self, channel: Any, *, original_id: int = 999) -> None:
        self.id = 123456
        self.channel = channel
        self.user = _FakeUser()
        self.responses: list[dict[str, Any]] = []
        self.defers: list[dict[str, Any]] = []
        self.edits: list[str] = []
        self.response = _FakeInteractionResponse(self)
        self.followup = _FakeFollowup()
        self._original_id = original_id

    async def original_response(self) -> _FakeOriginalMessage:
        return _FakeOriginalMessage(self.channel, self._original_id)

    async def edit_original_response(self, *, content: str) -> None:
        self.edits.append(content)


def _capture_commands(adapter: DiscordAdapter) -> list[InboundCommand]:
    captured: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        captured.append(cmd)

    adapter._on_command = on_command
    return captured


def _invoke(
    adapter: DiscordAdapter, interaction: Any, name: str, **values: Any
) -> None:
    _run(adapter._handle_slash_command(interaction, COMMANDS_BY_NAME[name], values))


# ── Registration ─────────────────────────────────────────────────────────────


# Every flag that adds a command, so every command is there to check.
ALL_ON = {DECISION_ROUTING: True}


async def _noop(interaction: Any, command: Any, values: Any) -> None:
    return None


def test_every_visible_registry_command_is_registered() -> None:
    built = {c.name for c in build_app_commands(_noop, ALL_ON)}
    expected = {
        c.name
        for c in COMMANDS
        if not c.hidden and c.handler is not None and c.description
    }
    # The registry is the single source of truth — a command added there must
    # appear as a slash command without anyone editing a second list.
    assert built == expected


def test_registry_command_names_are_valid_discord_names() -> None:
    # Discord command names share the option-name rules. A registry command
    # that breaks them would only fail when a Discord bridge starts.
    for command in COMMANDS:
        if command.hidden:
            continue
        assert re.match(r"^[-_a-z0-9]{1,32}$", command.name), command.name


def test_every_registry_args_spec_is_declarable() -> None:
    # Guards the whole registry, not just the 7 commands that have arguments
    # today: an 8th added with a bad name or a required-after-optional order
    # fails here rather than inside discord.py at bridge startup.
    for command in COMMANDS:
        validate_args_spec(command)


def test_bad_option_name_is_rejected_with_a_useful_message() -> None:
    bad = Command("x", "d", args_spec=(CommandArg("Agent Name", "d", required=True),))
    with pytest.raises(ValueError, match="Agent Name"):
        validate_args_spec(bad)


def test_required_after_optional_is_rejected() -> None:
    # Reassembly is positional, so this ordering cannot round-trip.
    bad = Command(
        "x",
        "d",
        args_spec=(
            CommandArg("first", "d", required=False),
            CommandArg("second", "d", required=True),
        ),
    )
    with pytest.raises(ValueError, match="second"):
        validate_args_spec(bad)


def test_hidden_and_handlerless_commands_are_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A hidden command is absent from `!help` for a reason, and one with no
    # handler would answer nothing.
    async def _handler(*_args: Any) -> None:
        return None

    monkeypatch.setattr(
        commands,
        "COMMANDS",
        [
            *COMMANDS,
            Command("kept-quiet", "Hidden.", handler=_handler, hidden=True),
            Command("does-nothing", "Says it does something."),
        ],
    )

    built = {c.name for c in build_app_commands(_noop, ALL_ON)}
    assert "kept-quiet" not in built
    assert "does-nothing" not in built
    assert "admin" not in built


def test_every_registered_command_has_a_handler() -> None:
    for command in build_app_commands(_noop, ALL_ON):
        assert COMMANDS_BY_NAME[command.name].handler is not None, command.name


def test_registered_descriptions_fit_discord_cap() -> None:
    for command in build_app_commands(_noop, ALL_ON):
        assert 1 <= len(command.description) <= MAX_DESCRIPTION, command.name
        for param in command.parameters:
            assert 1 <= len(param.description) <= MAX_DESCRIPTION, param.name


def test_declared_options_match_the_registry_spec() -> None:
    built = {c.name: c for c in build_app_commands(_noop, ALL_ON)}
    for command in COMMANDS:
        if command.hidden or not command.description:
            continue
        params = built[command.name].parameters
        assert [p.name for p in params] == [a.name for a in command.args_spec]
        assert [p.required for p in params] == [a.required for a in command.args_spec]


def test_long_description_truncated_on_word_boundary() -> None:
    long = COMMANDS_BY_NAME["reset"].description
    assert len(long) > MAX_DESCRIPTION
    out = truncate_description(long)
    assert len(out) <= MAX_DESCRIPTION
    assert out.endswith("…")
    # Cut at a word boundary, not mid-word.
    assert not out[:-1].endswith(" ")
    assert long.startswith(out[:-1].rstrip(" .,;:—-"))


def test_short_description_left_alone() -> None:
    assert truncate_description("Short one.") == "Short one."


def test_registered_descriptions_never_teach_the_bang_form() -> None:
    # These render in Discord's command picker. Registry descriptions are
    # written for `!help` and end in a `Usage:` clause naming the `!` form —
    # telling someone who just typed `/reset` to type `!reset` instead.
    for command in build_app_commands(_noop, ALL_ON):
        assert "!" not in command.description, command.name
        assert "Usage:" not in command.description, command.name


def test_usage_clause_dropped_from_registered_description() -> None:
    full = COMMANDS_BY_NAME["set-alias"].description
    assert "Usage:" in full  # the registry still carries it for `!help`
    assert summarise_description(full) == (
        "Give an agent a room alias: the room's owner or an admin, or the "
        "agent's own owner."
    )


def test_summarise_falls_back_rather_than_registering_nothing() -> None:
    # Discord rejects an empty description, so a pathological all-usage entry
    # keeps its text instead of being silently registered blank.
    assert summarise_description("Usage: `!x`") == "Usage: `!x`"


# ── Argument reassembly ──────────────────────────────────────────────────────


def test_declared_options_reassembled_into_positional_args() -> None:
    spec = COMMANDS_BY_NAME["set-alias"].args_spec
    # The handlers read positionally out of the args string, so declared,
    # named options must come back out in spec order.
    assert reassemble_args(spec, {"agent": "worker", "alias": "w"}) == "@worker @w"


def test_at_prefix_is_optional_and_never_doubled() -> None:
    spec = COMMANDS_BY_NAME["set-alias"].args_spec
    expected = "@worker @w"
    assert reassemble_args(spec, {"agent": "@worker", "alias": "@w"}) == expected
    assert reassemble_args(spec, {"agent": "worker", "alias": "w"}) == expected
    assert reassemble_args(spec, {"agent": " @worker ", "alias": "w "}) == expected


_TWO_OPTIONAL = (
    CommandArg("agent", "An agent", required=False),
    CommandArg("role", "A role for that agent", required=False),
)


def test_omitted_trailing_optional_is_dropped() -> None:
    spec = _TWO_OPTIONAL
    assert reassemble_args(spec, {"agent": "worker", "role": None}) == "@worker"
    assert reassemble_args(spec, {"agent": None, "role": None}) == ""


def test_value_after_omitted_optional_is_rejected() -> None:
    # Discord submits options by name and allows role-without-agent, but the
    # positional form cannot express it: `@manager` would land in the agent
    # slot and the command would act on the wrong target.
    spec = _TWO_OPTIONAL
    with pytest.raises(SlashArgError) as excinfo:
        reassemble_args(spec, {"agent": None, "role": "manager"})
    assert "agent" in str(excinfo.value)


def test_missing_required_value_is_rejected() -> None:
    spec = COMMANDS_BY_NAME["set-alias"].args_spec
    with pytest.raises(SlashArgError):
        reassemble_args(spec, {"agent": "worker", "alias": ""})


@pytest.mark.parametrize("bad", ["two words", "@a@b", "we!rd", ""])
def test_non_token_value_is_rejected_not_silently_truncated(bad: str) -> None:
    # A value with a space would lose everything after it once tokenised —
    # silently running a different command than the user asked for.
    spec = COMMANDS_BY_NAME["invite-agent"].args_spec
    with pytest.raises(SlashArgError):
        reassemble_args(spec, {"agent": bad})


# ── Dispatch ─────────────────────────────────────────────────────────────────


def test_slash_command_maps_to_in_room_command() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    channel = _FakeChannel()
    interaction = _FakeInteraction(channel)

    _invoke(adapter, interaction, "reset", target="@worker")

    assert len(commands) == 1
    cmd = commands[0]
    # The slash name IS the in-room command name, so it reaches the same
    # dispatcher a typed `!reset @worker` reaches.
    assert cmd.command == "reset"
    assert cmd.args == "@worker"
    assert cmd.channel_id == str(CHANNEL_ID)
    assert cmd.channel_type == "channel_public"
    assert cmd.sender_name == "doe.jane"
    assert cmd.root_id is None
    # A visible acknowledgement is posted, and it is the command's own post:
    # what a typed `!reset @worker` would have been.
    assert len(interaction.responses) == 1
    assert interaction.responses[0]["ephemeral"] is False
    assert "/reset @worker" in interaction.responses[0]["content"]
    assert cmd.message_ref == f"{CHANNEL_ID}:999"


def test_the_acknowledgement_promises_no_thread_and_finishes_once_handed_on() -> None:
    adapter = _adapter()
    _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "reset", target="worker")

    # The result lands in the channel beside it, so the ack names no thread,
    # and once the command is in the room it is left as the invocation alone:
    # the result says how it went.
    assert interaction.responses[0]["content"] == "⚙️ Running `/reset worker`…"
    assert "thread" not in interaction.responses[0]["content"]
    assert interaction.edits == ["⚙️ `/reset worker`"]


def test_an_acknowledgement_discord_will_not_finish_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    async def refused(*, content: str) -> None:
        raise discord.HTTPException(_HttpResponse(), "token expired")  # type: ignore[arg-type]

    interaction.edit_original_response = refused  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        _invoke(adapter, interaction, "list-agents")

    assert "still says the command is running" in caplog.text


def test_slash_command_acknowledges_before_dispatching() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    interaction = _FakeInteraction(channel)
    acked_first: list[bool] = []

    async def on_command(cmd: InboundCommand) -> None:
        acked_first.append(bool(interaction.responses))

    adapter._on_command = on_command
    _invoke(adapter, interaction, "list-agents")

    # The ~3s interaction deadline is met by ordering, not by speed: nothing
    # touching Switch may run before the acknowledgement.
    assert acked_first == [True]


def test_zero_argument_command_sends_empty_args() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    _invoke(adapter, _FakeInteraction(_FakeChannel()), "list-agents")

    assert commands[0].command == "list-agents"
    assert commands[0].args == ""


def test_declared_options_reach_dispatch_as_positional_args() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)

    _invoke(
        adapter,
        _FakeInteraction(_FakeChannel()),
        "set-alias",
        agent="worker",
        alias="w",
    )

    assert commands[0].command == "set-alias"
    assert commands[0].args == "@worker @w"


def test_slash_command_in_thread_bridges_into_parent_channel() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    parent = _FakeChannel()
    thread = _FakeThread(parent=parent, thread_id=3000)
    interaction = _FakeInteraction(thread, original_id=3001)

    _invoke(adapter, interaction, "invite-agent", agent="helper")

    cmd = commands[0]
    # Same shape as a typed command inside a thread: bridged into the parent
    # channel's room, with the thread itself as the result's root.
    assert cmd.channel_id == str(CHANNEL_ID)
    assert cmd.root_id == f"{CHANNEL_ID}:3000"
    assert cmd.message_ref == "3000:3001"


def test_private_channel_type_resolved() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    channel = _FakeChannel(everyone_can_view=False)

    _invoke(adapter, _FakeInteraction(channel), "roles")

    assert commands[0].channel_type == "channel_private"


# ── Failure is always visible ────────────────────────────────────────────────


def test_bad_arguments_rejected_ephemerally_without_dispatch() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "set-alias", agent="worker", alias=None)

    # Refused before anything is dispatched, and privately: it is the
    # invoker's typo, not something the whole channel needs to watch fail.
    assert commands == []
    assert len(interaction.responses) == 1
    assert interaction.responses[0]["ephemeral"] is True
    assert "Could not run" in interaction.responses[0]["content"]
    assert interaction.edits == []


def test_dispatch_failure_rewrites_running_message_visibly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    interaction = _FakeInteraction(_FakeChannel())

    async def on_command(cmd: InboundCommand) -> None:
        raise RuntimeError("room row is gone")

    adapter._on_command = on_command
    with caplog.at_level(logging.ERROR):
        _invoke(adapter, interaction, "reset", target="worker")

    # A slash command that appears to do nothing is worse than one that errors.
    # The channel is told in plain words; the exception goes to the log.
    assert interaction.edits == [
        "⚠️ Something went wrong on Switch's side while running `/reset worker`, "
        "so it may not have gone through. Try again in a moment, and if it keeps "
        "happening, tell whoever runs Switch here."
    ]
    assert "room row is gone" in caplog.text


def test_dispatch_failure_when_adapter_not_started_is_reported() -> None:
    adapter = _adapter()
    interaction = _FakeInteraction(_FakeChannel())
    # _on_command is None until start() runs — must surface, not pass silently.
    _invoke(adapter, interaction, "list-agents")

    assert len(interaction.edits) == 1
    assert "Something went wrong" in interaction.edits[0]
    assert "not started" not in interaction.edits[0]


# ── Account commands ─────────────────────────────────────────────────────────
#
# `link-account` and `unlink-account` are answered by the bridge itself, to the
# person who ran them alone. A "Running" notice would show the channel a code.


class _HttpResponse:
    status = 404
    reason = "Not Found"
    headers: dict[str, str] = {}


def _answering_with(adapter: DiscordAdapter, text: str) -> list[InboundCommand]:
    """Stand in for the bridge: take each command and answer it with `text`."""
    captured: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        captured.append(cmd)
        await adapter.answer_command(cmd, text)

    adapter._on_command = on_command
    return captured


def _posted_in_channel(adapter: DiscordAdapter) -> list[tuple[str, str, str | None]]:
    posted: list[tuple[str, str, str | None]] = []

    async def admin_message(
        channel_id: str, content: str, thread_root_id: str | None = None, **_: Any
    ) -> str:
        posted.append((channel_id, content, thread_root_id))
        return f"{channel_id}:1"

    adapter.admin_message = admin_message  # type: ignore[method-assign]
    return posted


def test_an_account_command_is_acknowledged_privately_and_posts_nothing() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "link-account", code="ABCD-1234")

    assert interaction.responses == []
    assert interaction.defers == [{"ephemeral": True, "thinking": True}]
    assert len(commands) == 1
    cmd = commands[0]
    assert cmd.command == "link-account"
    assert cmd.args == "ABCD-1234"
    assert cmd.sender_id == "7"
    assert cmd.channel_id == str(CHANNEL_ID)
    assert cmd.reply_ref == str(interaction.id)
    # A private ack is no message for a result to thread under.
    assert cmd.message_ref is None


def test_the_answer_is_a_private_follow_up_to_the_command() -> None:
    adapter = _adapter()
    posted = _posted_in_channel(adapter)
    _answering_with(adapter, "This account is linked to:\n- **Jane**")
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "unlink-account", user=None)

    assert len(interaction.followup.sent) == 1
    sent = interaction.followup.sent[0]
    assert sent["content"] == adapter.translate_outbound(
        "This account is linked to:\n- **Jane**"
    )
    assert sent["ephemeral"] is True
    assert posted == []


def test_the_command_is_held_only_while_it_is_dispatched() -> None:
    adapter = _adapter()
    interaction = _FakeInteraction(_FakeChannel())
    held: list[dict[str, Any]] = []

    async def on_command(cmd: InboundCommand) -> None:
        held.append(dict(adapter._held_commands))

    adapter._on_command = on_command
    _invoke(adapter, interaction, "link-account", code="ABCD-1234")

    assert held == [{str(interaction.id): interaction}]
    assert adapter._held_commands == {}


def test_a_dispatch_that_raises_lets_go_and_says_so_privately() -> None:
    adapter = _adapter()
    interaction = _FakeInteraction(_FakeChannel())

    async def on_command(cmd: InboundCommand) -> None:
        raise RuntimeError("database is down")

    adapter._on_command = on_command
    _invoke(adapter, interaction, "link-account", code="ABCD-1234")

    assert adapter._held_commands == {}
    # The edit lands on the private ack; nothing was posted in the open.
    assert interaction.responses == []
    assert len(interaction.edits) == 1
    assert "Something went wrong" in interaction.edits[0]
    assert "database is down" not in interaction.edits[0]


def test_a_follow_up_discord_refuses_is_answered_in_the_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    posted = _posted_in_channel(adapter)
    _answering_with(adapter, "Unlinked.")
    interaction = _FakeInteraction(_FakeChannel())
    interaction.followup.error = discord.HTTPException(_HttpResponse(), "expired")  # type: ignore[arg-type]

    with caplog.at_level(logging.WARNING):
        _invoke(adapter, interaction, "unlink-account", user="Jane")

    assert posted == [(str(CHANNEL_ID), "Unlinked.", None)]
    assert "answered in the channel" in caplog.text


class _ThreadClient:
    """Knows the threads it is given; any other channel is unknown to Discord."""

    def __init__(self, threads: dict[int, Any]) -> None:
        self._threads = threads

    def get_channel(self, channel_id: int) -> Any | None:
        return self._threads.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        raise discord.NotFound(_HttpResponse(), "unknown channel")  # type: ignore[arg-type]


def _typed_account_command(root_id: str | None = None) -> InboundCommand:
    return InboundCommand(
        channel_id=str(CHANNEL_ID),
        channel_type="channel_public",
        sender_id="7",
        sender_name="doe.jane",
        command="link-account",
        args="ABCD-1234",
        message_ref=f"{CHANNEL_ID}:55",
        root_id=root_id,
    )


def test_a_typed_account_command_is_answered_in_the_channel() -> None:
    adapter = _adapter()
    adapter._connection._client = _ThreadClient({})  # type: ignore[assignment]
    posted = _posted_in_channel(adapter)

    _run(adapter.answer_command(_typed_account_command(), "Linked."))

    # Beside the command, with no thread opened under it for the answer.
    assert posted == [(str(CHANNEL_ID), "Linked.", None)]


def test_a_typed_account_command_in_a_thread_is_answered_in_that_thread() -> None:
    adapter = _adapter()
    parent = _FakeChannel()
    adapter._connection._client = _ThreadClient({3000: _FakeThread(parent, 3000)})  # type: ignore[assignment]
    posted = _posted_in_channel(adapter)

    _run(
        adapter.answer_command(
            _typed_account_command(root_id=f"{CHANNEL_ID}:3000"), "Linked."
        )
    )

    assert posted == [(str(CHANNEL_ID), "Linked.", f"{CHANNEL_ID}:3000")]


def test_a_room_command_is_still_run_in_the_open() -> None:
    adapter = _adapter()
    commands = _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "reset", target="worker")

    assert interaction.defers == []
    assert "Running" in interaction.responses[0]["content"]
    assert commands[0].reply_ref is None
    assert commands[0].message_ref == f"{CHANNEL_ID}:999"
    assert adapter._held_commands == {}


# ── Mentions picked from the `@` menu ────────────────────────────────────────
#
# A slash option is a text field, and Discord offers its `@` autocomplete inside
# one. Now that each agent has a role of its own, picking it there is the
# obvious thing to do — and it submits `<@&123>` markup, not the name it renders
# as. Left untranslated the command is refused as "not a single name", naming a
# string the invoker never typed.


class _FakeNamed:
    def __init__(self, name: str) -> None:
        self.name = name


class _RoleGuild:
    def __init__(self, roles: dict[int, str], members: dict[int, str]) -> None:
        self.id = GUILD_ID
        self._roles = roles
        self._members = members

    def get_role(self, role_id: int) -> Any | None:
        name = self._roles.get(role_id)
        return _FakeNamed(name) if name else None

    def get_member(self, user_id: int) -> Any | None:
        name = self._members.get(user_id)
        return _FakeNamed(name) if name else None


class _RoleClient:
    def __init__(self, guild: _RoleGuild) -> None:
        self._guild = guild

    def get_guild(self, guild_id: int) -> Any | None:
        return self._guild if guild_id == self._guild.id else None


def _adapter_with_roles(
    roles: dict[int, str] | None = None, members: dict[int, str] | None = None
) -> DiscordAdapter:
    adapter = _adapter()
    adapter._connection._client = _RoleClient(_RoleGuild(roles or {}, members or {}))  # type: ignore[assignment]
    return adapter


def test_an_agent_picked_from_the_menu_reaches_dispatch_as_its_name() -> None:
    adapter = _adapter_with_roles({1540343032090599435: "switch-expert-v1"})
    commands = _capture_commands(adapter)

    _invoke(
        adapter,
        _FakeInteraction(_FakeChannel()),
        "invite-agent",
        agent="<@&1540343032090599435>",
    )

    assert commands[0].args == "@switch-expert-v1"


def test_the_running_notice_shows_the_name_not_the_markup() -> None:
    adapter = _adapter_with_roles({7: "switch-expert-v1"})
    _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "invite-agent", agent="<@&7>")

    assert "switch-expert-v1" in interaction.responses[0]["content"]
    assert "<@&7>" not in interaction.responses[0]["content"]


def test_a_person_picked_from_the_menu_resolves_without_having_posted() -> None:
    # The username cache only knows people who have said something. Someone
    # picked from the `@` menu may not have.
    adapter = _adapter_with_roles(members={55: "louis212"})
    commands = _capture_commands(adapter)

    _invoke(adapter, _FakeInteraction(_FakeChannel()), "reset", target="<@55>")

    assert commands[0].args == "@louis212"


def test_a_typed_name_is_still_taken_verbatim() -> None:
    adapter = _adapter_with_roles({7: "switch-expert-v1"})
    commands = _capture_commands(adapter)

    _invoke(adapter, _FakeInteraction(_FakeChannel()), "invite-agent", agent="helper")

    assert commands[0].args == "@helper"


def test_a_mention_of_something_gone_is_still_refused_clearly() -> None:
    # Nothing to resolve it to, so it stays markup and hits the existing
    # "must be a single name" refusal — which is now accurate rather than
    # misleading.
    adapter = _adapter_with_roles()
    commands = _capture_commands(adapter)
    interaction = _FakeInteraction(_FakeChannel())

    _invoke(adapter, interaction, "invite-agent", agent="<@&7>")

    assert commands == []
    assert interaction.responses[0]["ephemeral"] is True


def test_free_text_goes_in_as_written() -> None:
    """`/rename-agent` takes a display name with spaces, which a name token
    would refuse."""
    spec = COMMANDS_BY_NAME["rename-agent"].args_spec
    assert (
        reassemble_args(
            spec,
            {
                "agent": "notes-taker",
                "new_name": "meeting-scribe",
                "display_name": "Meeting Scribe",
            },
        )
        == "@notes-taker @meeting-scribe Meeting Scribe"
    )


def test_free_text_may_be_left_out() -> None:
    spec = COMMANDS_BY_NAME["rename-agent"].args_spec
    assert (
        reassemble_args(spec, {"agent": "notes-taker", "new_name": "meeting-scribe"})
        == "@notes-taker @meeting-scribe"
    )


def test_free_text_must_come_last() -> None:
    bad = Command(
        "x",
        "d",
        args_spec=(
            CommandArg("text", "d", required=True, free_text=True),
            CommandArg("after", "d", required=True),
        ),
    )
    with pytest.raises(ValueError, match="only come last"):
        validate_args_spec(bad)


def test_a_command_whose_flag_is_off_is_not_registered() -> None:
    """A server without auto-route registers no `/auto-route` with Discord."""
    off = {c.name for c in build_app_commands(_noop, {})}

    assert "auto-route" not in off
    assert {"help", "follow-ups", "assign-agent"} <= off
    assert "auto-route" in {c.name for c in build_app_commands(_noop, ALL_ON)}
