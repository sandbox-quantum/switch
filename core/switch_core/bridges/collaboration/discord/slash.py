"""Native Discord application commands, built from the shared command registry.

Discord registers commands with a declared signature: each argument is named,
typed and marked required up front, unlike the free-text tail a typed
`!command` carries. This module is the translation layer between the two.

It does NOT implement any command. Every declared argument is turned straight
back into the positional `@token` string that `bridges.agent.commands` already
parses, so a slash invocation reaches the identical handler a typed `!command`
reaches — one implementation, two entry points. The argument surface itself is
declared once, in that registry's `Command.args_spec`, rather than restated
here where it could drift from the handlers.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import Any

import discord
from discord import app_commands

from switch_core.bridges.agent.commands import (
    COMMANDS_BY_NAME,
    Command,
    CommandArg,
    commands_for,
)
from switch_core.clients.mentions import NAME_CHAR

logger = logging.getLogger(__name__)

# Discord's hard caps on an application command's declared text.
MAX_DESCRIPTION = 100

# A declared argument is a mention token, with or without the `@` the user may
# have typed out of habit. Anchored: a value with a space or a stray character
# would silently lose part of itself once reassembled into the args string.
_TOKEN = re.compile(rf"^@?({NAME_CHAR}+)$")

# What Discord accepts as an option name.
_OPTION_NAME = re.compile(r"^[-_a-z0-9]{1,32}$")

SlashInvoke = Callable[[discord.Interaction, Command, dict[str, Any]], Awaitable[None]]
"""(interaction, command, option_values) -> None.

Handed the raw option values rather than a finished args string: reassembly can
fail on input Discord itself considers valid (see `reassemble_args`), and the
adapter is what owns replying to the user, so it does the conversion where it
can turn a failure into a visible message.
"""

SlashSuggest = Callable[
    [discord.Interaction, str], Awaitable[list[app_commands.Choice[str]]]
]
"""(interaction, what has been typed so far) -> the agents to offer.

Asked as someone fills in an argument that names an agent (`names_agent`).
Discord shows at most 25 and takes whatever is typed regardless.
"""

MessageInvoke = Callable[
    [discord.Interaction, discord.Message], Coroutine[Any, Any, None]
]
"""(interaction, the message it was used on) -> None, for a message command."""

# The message command that opens a turn's activity from the message that asked
# for it: right-click (or long-press) a message → Apps → this.
VIEW_ACTIVITY_COMMAND = "View activity"

# Discord's limits on one autocomplete answer: how many suggestions, and how
# long the text shown for one and the value it fills in may each be.
MAX_SUGGESTIONS = 25
MAX_CHOICE_TEXT = 100

# A command shown typed in inline code, as `!help` and the bridge's notices
# spell one: `!name`, and whatever follows it inside the backticks.
_TYPED_IN_CODE = re.compile(r"`!([a-z][a-z0-9-]*)(\s[^`]*)?`")

# What a member needs to find a `managers_only` command in their menu. A room
# is a channel, so the people who run one are the people Discord lets manage
# channels. A server's admins can grant the command to anyone else in Server
# Settings → Integrations; Switch's own check of who may run it is unchanged.
MANAGER_PERMISSIONS = discord.Permissions(manage_channels=True)

# Every command acts on the room of the channel it is run in. Offered in a
# direct message with the bot, it could only answer that it works in a server.
_SERVER_ONLY = app_commands.AppCommandContext(guild=True)


class SlashArgError(ValueError):
    """A declared argument cannot be expressed as a positional `!command` arg.

    Carries user-facing text: it is shown back in the channel rather than only
    logged, so an invocation never appears to do nothing.
    """


def truncate_description(text: str, limit: int = MAX_DESCRIPTION) -> str:
    """Fit a registry description into Discord's cap, breaking on a word.

    Registry descriptions are written for `!help`, where they carry full usage
    prose and run well past Discord's 100 characters. The full text stays
    available there; this is only what the Discord command picker shows.
    """
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" .,;:—-") + "…"


def summarise_description(text: str) -> str:
    """The part of a registry description worth showing in Discord's picker.

    Registry descriptions are written for `!help`, so they end in a `Usage:`
    clause spelling out the `!`-prefixed form and its arguments. Registering
    that verbatim is worse than redundant: it tells someone who has just typed
    `/reset` to type `!reset` instead, and Discord already renders the
    arguments itself as named fields marked required or optional. What the
    clause adds beyond that ("a target is required", "use `!reset-all-agents`
    for everyone") is likewise already in the UI — as a required field, and as
    the sibling `/reset-all-agents` in the same picker.

    So only the leading summary is registered. The full text, `!` forms and
    all, still shows in `!help`, which is where it is accurate.
    """
    summary = text.split("Usage:", 1)[0].strip()
    return truncate_description(summary or text)


def slash_form(name: str, argument: str) -> str:
    """Command `name` with `argument` as it is run from Discord's menu: each
    word fills the next declared option, by name, the way the client shows
    one being filled in. `!set-alias @bot @rev` is `/set-alias agent:bot
    alias:rev`; a free-text option takes the rest of the words. Words past
    the declared options are kept as written rather than dropped."""
    words = argument.split()
    parts = [f"/{name}"]
    taken = 0
    for arg in COMMANDS_BY_NAME[name].args_spec:
        if taken == len(words):
            break
        if arg.free_text:
            parts.append(f"{arg.name}:{' '.join(words[taken:])}")
            taken = len(words)
            break
        parts.append(f"{arg.name}:{words[taken].removeprefix('@')}")
        taken += 1
    parts.extend(words[taken:])
    return " ".join(parts)


def slash_forms_in(text: str) -> str:
    """`text` with each command it shows typed in inline code (`!reset
    @agent-name`) shown as the slash command instead (`/reset
    target:agent-name`), for a server where a typed command never reaches
    Switch. Inline code that is not a command registered with Discord is
    left alone."""

    def _replace(match: re.Match[str]) -> str:
        command = COMMANDS_BY_NAME.get(match.group(1))
        if command is None or command.hidden:
            return match.group(0)
        return f"`{slash_form(command.name, match.group(2) or '')}`"

    return _TYPED_IN_CODE.sub(_replace, text)


def agent_choices(
    agents: Mapping[str, str], typed: str
) -> list[app_commands.Choice[str]]:
    """The agents to suggest for what has been typed so far, from `agents`
    (name -> the name people see): those whose name or display name holds
    it, the ones that start with it first. Each is shown as people see it,
    with the name it fills in beside it when the two differ, so the agent a
    webhook post calls "Code Reviewer" is found under that too."""
    wanted = typed.strip().removeprefix("@").casefold()
    found = sorted(
        (
            (name, label)
            for name, label in agents.items()
            if len(name) <= MAX_CHOICE_TEXT
            and (wanted in name.casefold() or wanted in label.casefold())
        ),
        key=lambda agent: (
            not any(text.casefold().startswith(wanted) for text in agent),
            agent[0],
        ),
    )
    return [
        app_commands.Choice(
            name=truncate_description(
                f"@{name}" if label == name else f"{label} (@{name})",
                MAX_CHOICE_TEXT,
            ),
            value=name,
        )
        for name, label in found[:MAX_SUGGESTIONS]
    ]


def reassemble_args(spec: tuple[CommandArg, ...], values: dict[str, Any]) -> str:
    """Turn declared, named option values back into a positional args string.

    The handlers read their arguments by *position* out of the mention tokens in
    `args`, so the declared values are re-emitted in `spec` order, each with
    exactly one leading `@` — whether or not the user typed one. A trailing
    free-text argument goes in as written.

    Raises SlashArgError when a value is supplied after an earlier optional one
    was left out. Discord submits options by name and happily allows that, but
    the positional form cannot express it: the later value would slide into the
    earlier one's slot and the command would do something plausible and wrong.
    """
    parts: list[str] = []
    skipped: str | None = None

    for arg in spec:
        raw = values.get(arg.name)
        if raw is None or not str(raw).strip():
            if arg.required:
                raise SlashArgError(f"`{arg.name}` is required.")
            if skipped is None:
                skipped = arg.name
            continue

        if skipped is not None:
            raise SlashArgError(
                f"`{arg.name}` can only be given together with `{skipped}` — "
                f"the command reads its arguments in order, so `{skipped}` "
                f"cannot be left out while `{arg.name}` is set."
            )

        token = str(raw).strip()
        if arg.free_text:
            parts.append(token)
            continue
        match = _TOKEN.match(token)
        if match is None:
            raise SlashArgError(
                f"`{arg.name}` must be a single name (letters, digits, `.`, `-`, "
                f"`_`), optionally written with a leading `@` — got `{token}`."
            )
        parts.append(f"@{match.group(1)}")

    return " ".join(parts)


def validate_args_spec(command: Command) -> None:
    """Reject an `args_spec` that cannot be declared or cannot round-trip.

    Both failures below would otherwise surface as a `ValueError` from deep
    inside `inspect.Signature` or discord.py's option machinery, naming neither
    the command nor the argument at fault, and would take the whole bridge's
    startup with them.
    """
    seen_optional: str | None = None
    for arg in command.args_spec:
        if not _OPTION_NAME.match(arg.name):
            raise ValueError(
                f"Command '{command.name}' declares argument '{arg.name}', which "
                "Discord cannot accept as an option name (lowercase letters, "
                "digits, `-` and `_` only, at most 32 characters)."
            )
        if arg.required and seen_optional is not None:
            raise ValueError(
                f"Command '{command.name}' declares required argument "
                f"'{arg.name}' after optional '{seen_optional}'. Arguments are "
                "reassembled positionally, so an optional one can only be "
                "followed by other optional ones."
            )
        if not arg.required:
            seen_optional = arg.name
        if arg.free_text and arg is not command.args_spec[-1]:
            raise ValueError(
                f"Command '{command.name}' declares free-text argument "
                f"'{arg.name}' before another argument. Free text takes the rest "
                "of the line, so it can only come last."
            )


def _make_callback(command: Command, invoke: SlashInvoke) -> Any:
    """Build a callback whose signature declares `command`'s arguments.

    discord.py derives a command's options from its callback signature, so the
    signature has to carry the real argument names — they are what Discord
    renders as field labels. A fresh closure is built per command so the
    `describe` decorator below never mutates a shared function.
    """

    async def callback(interaction: discord.Interaction, **values: Any) -> None:
        await invoke(interaction, command, values)

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        )
    ]
    for arg in command.args_spec:
        params.append(
            inspect.Parameter(
                arg.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=str,
                default=inspect.Parameter.empty if arg.required else None,
            )
        )
    callback.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    callback.__annotations__ = {"interaction": discord.Interaction} | {
        arg.name: str for arg in command.args_spec
    }

    if command.args_spec:
        callback = app_commands.describe(
            **{
                arg.name: truncate_description(arg.description)
                for arg in command.args_spec
            }
        )(callback)
    return callback


def _make_suggester(suggest: SlashSuggest) -> Any:
    """A fresh autocomplete callback per argument: discord.py marks the
    function it is given, so one shared between arguments would be marked
    for each."""

    async def suggest_agents(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return (await suggest(interaction, current))[:MAX_SUGGESTIONS]

    return suggest_agents


def build_app_commands(
    invoke: SlashInvoke, suggest: SlashSuggest, flags: Mapping[str, bool]
) -> list[app_commands.Command[Any, ..., Any]]:
    """Build one Discord application command per registered in-room command.

    Hidden commands are skipped: they are absent from `!help` for a reason, and
    Discord rejects the empty description they carry anyway. So is a command
    with no handler, which would answer nothing.

    A `managers_only` command is kept out of the menus of members without
    `MANAGER_PERMISSIONS`, every command is offered in servers only, and an
    argument that names an agent suggests the agents as it is typed.
    """
    built: list[app_commands.Command[Any, ..., Any]] = []
    for command in commands_for(flags):
        if command.hidden or command.handler is None:
            continue
        if not command.description:
            logger.warning(
                "Skipping Discord registration for '%s': no description to declare",
                command.name,
            )
            continue
        validate_args_spec(command)
        app_command: app_commands.Command[Any, ..., Any] = app_commands.Command(
            name=command.name,
            description=summarise_description(command.description),
            callback=_make_callback(command, invoke),
            allowed_contexts=_SERVER_ONLY,
        )
        app_command.guild_only = True
        if command.managers_only:
            app_command.default_permissions = MANAGER_PERMISSIONS
        for arg in command.args_spec:
            if arg.names_agent:
                app_command.autocomplete(arg.name)(_make_suggester(suggest))
        built.append(app_command)
    return built


def build_message_commands(
    view_activity: MessageInvoke,
) -> list[app_commands.ContextMenu]:
    """The commands offered on a message itself, in its Apps menu.

    One: the activity behind the message, which is the turn it asked an agent
    for, or the turn a status message of ours is showing. It is where a
    finished turn's activity lives once its status has come down, and where a
    quick turn's lives when it never had one, so it is offered on every
    message and answers privately either way.
    """
    menu = app_commands.ContextMenu(
        name=VIEW_ACTIVITY_COMMAND,
        callback=view_activity,
        type=discord.AppCommandType.message,
        allowed_contexts=_SERVER_ONLY,
    )
    menu.guild_only = True
    return [menu]
