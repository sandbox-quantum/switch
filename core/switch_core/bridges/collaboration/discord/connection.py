from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any

import discord
from discord import app_commands

from switch_core.bridges.collaboration.adapter import DirectorySearchBusy
from switch_core.bridges.collaboration.discord.members import (
    GuildMemberChange,
    MemberReadQueue,
    RoleChangeFilter,
)

logger = logging.getLogger(__name__)

_READY_TIMEOUT = 30.0

# The client's default, for a post that does not say who it may ping: nobody.
# Discord decides who a message pings from the raw content it receives, so
# escaping the text is not enough on its own. Every post that carries a
# message's text lists who it may ping instead (`DiscordAdapter.
# _mentions_allowed`): the people and agent roles the bridge itself wrote a
# mention of, and `@everyone` only for a message marked room-wide.
NO_MENTIONS = discord.AllowedMentions.none()

# A member search is a Gateway send, and discord.py holds every send past 110 a
# minute on one socket until the minute is up. On the shared connection that
# budget is every organisation's at once, so searches get about half of it and
# the rest is left for everything else the socket sends.
_MEMBER_SEARCHES_PER_WINDOW = 60
_MEMBER_SEARCH_WINDOW = 60.0
_clock = time.monotonic


@dataclass(frozen=True)
class _TakebackHandlers:
    message_delete: Callable[[discord.RawMessageDeleteEvent], Awaitable[None]]
    bulk_message_delete: Callable[[discord.RawBulkMessageDeleteEvent], Awaitable[None]]
    message_edit: Callable[[discord.RawMessageUpdateEvent], Awaitable[None]]
    channel_delete: Callable[[discord.abc.GuildChannel], Awaitable[None]]
    thread_delete: Callable[[discord.RawThreadDeleteEvent], Awaitable[None]]


class DiscordConnection:
    """Owns the Discord Gateway socket, separate from per-guild message handling.

    A `DiscordConnection` holds the `discord.Client`, the application command
    tree, the connect task and the bot's own user id, and it owns the socket
    lifecycle: login, the readiness race, slash-command sync and shutdown.
    `DiscordAdapter` composes one and reads its client through here rather than
    holding the socket itself.

    Splitting the socket out of the adapter is the first step toward a single
    shared, multi-tenant connection: the adapter is per guild, but the socket is
    per bot token, so the two have genuinely different lifetimes. Intents are
    supplied by the caller — the seam a shared connection uses to request a
    different set (e.g. dropping DM intents, gating message content) without the
    socket owner deciding them.

    `command_guild_id` scopes slash-command registration. When set, commands are
    published guild-scoped (immediate, and confined to that guild); when None,
    they are registered globally (per application, across every guild).
    """

    def __init__(
        self,
        *,
        bot_token: str,
        intents: discord.Intents,
        command_guild_id: int | None,
        cache_members: bool = True,
    ) -> None:
        self._bot_token = bot_token
        self._intents = intents
        # With the members intent, discord.py would otherwise ask for every
        # guild's whole member list at start and keep it all in memory. A
        # connection shared by every tenant's guild turns that off and reads a
        # guild's members only when a room needs lining up (`member_reads`).
        self._client_options: dict[str, Any] = (
            {}
            if cache_members
            else {
                "member_cache_flags": discord.MemberCacheFlags.none(),
                "chunk_guilds_at_startup": False,
            }
        )
        self._command_guild_id = command_guild_id
        self._client: discord.Client | None = None
        self._tree: app_commands.CommandTree[Any] | None = None
        self._connect_task: asyncio.Task[None] | None = None
        self._bot_user_id: int = 0
        self._generation: int = 0
        self._member_searches: deque[float] = deque()
        # Background member reads (lining rooms up with their channels) wait
        # their turn here, within the search budget above.
        self.member_reads = MemberReadQueue(
            budget_left=self.member_searches_left, spend=self._spend_member_search
        )
        # Someone joined or left a guild, or their roles changed. Called
        # synchronously from the Gateway's parser, so it must only note the
        # change; unset (or no members intent) means the change is dropped.
        self._member_change_handler: Callable[[GuildMemberChange], None] | None = None
        # Member updates that changed no roles are dropped before the handler.
        self._role_filter = RoleChangeFilter()
        # What someone can see changed for reasons other than their own
        # membership: a channel's permission overwrites (the channels given) or
        # a role's permissions (None: every channel in the guild).
        self._permission_change_handler: (
            Callable[[int, list[int] | None], None] | None
        ) = None
        # Inbound message routing. A guild's messages go to the handler
        # registered for its id; a direct message (no guild) goes to the DM
        # handler if one is set, and is dropped otherwise. The self-registered
        # adapter registers one guild handler plus the DM handler; a shared
        # multi-tenant connection registers a handler per installed guild and
        # leaves the DM slot empty, so DMs — which carry no guild to attribute
        # them to a tenant — are dropped.
        self._message_handlers: dict[
            int, Callable[[discord.Message], Awaitable[None]]
        ] = {}
        # A single handler for *every* guild's messages, used by the shared
        # multi-tenant connection: it routes each event by resolving the guild
        # to its tenant fresh, rather than keeping a per-guild registry that
        # would cache which tenant a guild belongs to on the connection. When
        # set it takes precedence over the per-guild registry (a connection is
        # only ever one shape or the other).
        self._guild_message_handler: (
            Callable[[discord.Message], Awaitable[None]] | None
        ) = None
        self._dm_handler: Callable[[discord.Message], Awaitable[None]] | None = None
        # A press on a card's button (a component interaction). One handler for
        # the whole socket: the self-registered adapter sets its own; a shared
        # connection sets a router that resolves the interaction's guild to a
        # bridge. Unset means presses are dropped.
        self._interaction_handler: (
            Callable[[discord.Interaction], Awaitable[None]] | None
        ) = None
        # The bot being removed from / added to a guild. Only the shared
        # connection wires these; the self-registered adapter serves the one
        # guild it was configured with.
        self._guild_remove_handler: (
            Callable[[discord.Guild], Awaitable[None]] | None
        ) = None
        self._guild_join_handler: Callable[[discord.Guild], Awaitable[None]] | None = (
            None
        )
        # A guild channel's settings changed (its name, say). One handler for
        # the whole socket, as for presses; unset means the change is dropped.
        self._channel_update_handler: (
            Callable[
                [discord.abc.GuildChannel, discord.abc.GuildChannel], Awaitable[None]
            ]
            | None
        ) = None
        self._channel_create_handler: (
            Callable[[discord.abc.GuildChannel], Awaitable[None]] | None
        ) = None
        self._takeback_handlers: _TakebackHandlers | None = None
        self._reaction_handler: (
            Callable[[discord.RawReactionActionEvent, bool], Awaitable[None]] | None
        ) = None

    def set_interaction_handler(
        self, handler: Callable[[discord.Interaction], Awaitable[None]] | None
    ) -> None:
        self._interaction_handler = handler

    def set_takeback_handlers(
        self,
        *,
        on_message_delete: Callable[[discord.RawMessageDeleteEvent], Awaitable[None]],
        on_bulk_message_delete: Callable[
            [discord.RawBulkMessageDeleteEvent], Awaitable[None]
        ],
        on_message_edit: Callable[[discord.RawMessageUpdateEvent], Awaitable[None]],
        on_channel_delete: Callable[[discord.abc.GuildChannel], Awaitable[None]],
        on_thread_delete: Callable[[discord.RawThreadDeleteEvent], Awaitable[None]],
    ) -> None:
        """Handlers for what is taken back on Discord: a message deleted (one
        or in bulk) or edited, a channel or thread deleted. One each for the
        whole socket, as for presses; unset means the event is dropped."""
        self._takeback_handlers = _TakebackHandlers(
            message_delete=on_message_delete,
            bulk_message_delete=on_bulk_message_delete,
            message_edit=on_message_edit,
            channel_delete=on_channel_delete,
            thread_delete=on_thread_delete,
        )

    def set_reaction_handler(
        self,
        handler: Callable[[discord.RawReactionActionEvent, bool], Awaitable[None]]
        | None,
    ) -> None:
        """One handler for every reaction added (`True`) or taken off
        (`False`) on the socket. Unset means the event is dropped."""
        self._reaction_handler = handler

    def set_channel_update_handler(
        self,
        handler: Callable[
            [discord.abc.GuildChannel, discord.abc.GuildChannel], Awaitable[None]
        ]
        | None,
    ) -> None:
        self._channel_update_handler = handler

    def set_channel_create_handler(
        self,
        handler: Callable[[discord.abc.GuildChannel], Awaitable[None]] | None,
    ) -> None:
        """One handler for every guild channel created on the socket. Unset
        means the event is dropped."""
        self._channel_create_handler = handler

    def set_member_change_handler(
        self, handler: Callable[[GuildMemberChange], None] | None
    ) -> None:
        self._member_change_handler = handler

    def set_permission_change_handler(
        self, handler: Callable[[int, list[int] | None], None] | None
    ) -> None:
        self._permission_change_handler = handler

    @property
    def has_members_intent(self) -> bool:
        """Whether this connection asks Discord for the server-members
        intent, which live member events and whole member lists need."""
        return bool(self._intents.members)

    @property
    def has_message_content_intent(self) -> bool:
        """Whether this connection asks Discord for the message-content
        intent. Without it Discord sends the text of a server message only
        when the message mentions the bot or replies to one of the bot's own
        posts, and a slash command is the one other way in."""
        return bool(self._intents.message_content)

    def register_message_handler(
        self, guild_id: int, handler: Callable[[discord.Message], Awaitable[None]]
    ) -> None:
        self._message_handlers[guild_id] = handler

    def unregister_message_handler(self, guild_id: int) -> None:
        self._message_handlers.pop(guild_id, None)

    def set_guild_message_handler(
        self, handler: Callable[[discord.Message], Awaitable[None]] | None
    ) -> None:
        self._guild_message_handler = handler

    def set_guild_lifecycle_handlers(
        self,
        *,
        on_remove: Callable[[discord.Guild], Awaitable[None]],
        on_join: Callable[[discord.Guild], Awaitable[None]],
    ) -> None:
        """Handlers for the bot being removed from / added to a guild.

        Used by the shared connection to end an install when its guild removes
        the bot, and to note an out-of-band join. Set before `connect`; the
        self-registered adapter, which serves one guild it was configured with,
        leaves them unset.
        """
        self._guild_remove_handler = on_remove
        self._guild_join_handler = on_join

    def set_dm_handler(
        self, handler: Callable[[discord.Message], Awaitable[None]] | None
    ) -> None:
        self._dm_handler = handler

    @property
    def client(self) -> discord.Client:
        if self._client is None:
            raise RuntimeError("Discord client not connected")
        return self._client

    @property
    def client_or_none(self) -> discord.Client | None:
        return self._client

    @property
    def bot_user_id(self) -> int:
        return self._bot_user_id

    @property
    def generation(self) -> int:
        return self._generation

    def take_member_search(self) -> None:
        """Spend one of this socket's member searches, or refuse at once.

        Refused rather than left to discord.py, which would hold the search
        until its minute is up — long enough for the person waiting on it to
        see a timeout instead of being told to try again.
        """
        left, wait = self.member_searches_left()
        if left <= 0:
            raise DirectorySearchBusy(wait)
        self._spend_member_search()

    def member_searches_left(self) -> tuple[int, float]:
        """How many member searches this socket has left in the current
        window, and how long until the oldest one spent frees up."""
        now = _clock()
        while (
            self._member_searches
            and now - self._member_searches[0] >= _MEMBER_SEARCH_WINDOW
        ):
            self._member_searches.popleft()
        left = _MEMBER_SEARCHES_PER_WINDOW - len(self._member_searches)
        wait = (
            _MEMBER_SEARCH_WINDOW - (now - self._member_searches[0])
            if self._member_searches
            else 0.0
        )
        return left, wait

    def _spend_member_search(self) -> None:
        self._member_searches.append(_clock())

    async def login(self) -> None:
        """Log in for Discord's API alone, opening no Gateway socket.

        For a switch-core process that serves requests touching Discord (post,
        make a channel, search members by API) while another process holds the
        socket: Discord delivers events to each socket opened, so only one
        process opens it. No handler is called and no command is synced here.
        `close` ends it as it ends a connection.
        """
        client = discord.Client(
            intents=self._intents,
            allowed_mentions=NO_MENTIONS,
            **self._client_options,
        )
        self._client = client
        await client.login(self._bot_token)
        assert client.user is not None
        self._bot_user_id = client.user.id
        self._generation += 1

    async def connect(
        self,
        *,
        commands: Sequence[
            app_commands.Command[Any, ..., Any] | app_commands.ContextMenu
        ],
    ) -> None:
        """Open the Gateway connection and block until it is ready.

        Message handlers are registered separately (before or after this call)
        via `register_message_handler` / `set_dm_handler`, and are looked up
        live per message — so a shared connection can register a guild's handler
        the moment its install resolves, after the socket is already open.

        Raises if the connection fails or does not become ready within
        `_READY_TIMEOUT`. On timeout the half-open client is torn down; on a
        connect-task failure it is left as-is for the caller's `close()`.
        """
        client = discord.Client(
            intents=self._intents,
            allowed_mentions=NO_MENTIONS,
            **self._client_options,
        )
        client.event(self._make_on_message())
        # Presses on a card's buttons. Registered alongside the command tree
        # rather than through it: the tree is handed application-command
        # interactions only, and a component interaction is dispatched as the
        # plain `interaction` event whether or not anything is listening. Routed
        # through the handler set via `set_interaction_handler`, or dropped when
        # none is set.
        client.event(self._make_on_interaction())
        client.event(self._make_on_guild_channel_update())
        client.event(self._make_on_guild_channel_create())
        client.event(self._make_on_guild_role_update())
        client.event(self._make_on_guild_role_delete())
        if self._intents.members:
            client.event(self._make_on_member_join())
            client.event(self._make_on_raw_member_remove())
            self._hook_member_updates(client)
        for takeback_event in self._make_takeback_events():
            client.event(takeback_event)
        for reaction_event in self._make_reaction_events():
            client.event(reaction_event)
        if self._guild_remove_handler is not None:
            client.event(self._make_on_guild_remove())
        if self._guild_join_handler is not None:
            client.event(self._make_on_guild_join())
        self._tree = app_commands.CommandTree(client)
        guild = (
            discord.Object(id=self._command_guild_id)
            if self._command_guild_id is not None
            else None
        )
        for command in commands:
            # Bound to the guild when scoped — see _sync_slash_commands. Adding
            # them globally when a guild sync follows would leave that sync with
            # an empty payload, registering nothing at all.
            if guild is not None:
                self._tree.add_command(command, guild=guild)
            else:
                self._tree.add_command(command)
        self._client = client

        await client.login(self._bot_token)
        self._connect_task = asyncio.create_task(
            client.connect(), name=f"discord-gateway-{self._command_guild_id}"
        )
        ready = asyncio.ensure_future(client.wait_until_ready())
        done, _ = await asyncio.wait(
            {ready, self._connect_task},
            timeout=_READY_TIMEOUT,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if self._connect_task in done:
            ready.cancel()
            exc = self._connect_task.exception()
            raise RuntimeError("Discord gateway connection failed") from exc
        if ready not in done:
            ready.cancel()
            await self.close()
            raise RuntimeError(f"Discord gateway not ready after {_READY_TIMEOUT:.0f}s")

        assert client.user is not None
        self._bot_user_id = client.user.id
        logger.info(
            "Discord gateway connected as %s (guild %s)",
            client.user,
            self._command_guild_id,
        )
        await self._sync_slash_commands()
        self._generation += 1

    async def _sync_slash_commands(self) -> None:
        """Publish the in-room command set as application commands.

        Guild-scoped when `command_guild_id` is set — which the self-registered
        adapter always is, since it serves one guild. Guild commands apply
        immediately, where global ones propagate for up to an hour, and global
        registration is per-application — so on an instance running several
        single-guild Discord bridges it would leak each bridge's commands into
        the others' guilds, where they could only fail. Syncing is a bulk
        overwrite, so re-running it on every start reconciles renames and
        removals rather than accumulating them.

        Any sync failure is logged and left non-fatal — hence the broad catch:
        the bridge still works over `!`-commands and messages, and dropping the
        whole bridge over a missing `applications.commands` scope is a worse
        outcome than running without the slash surface. The degradation is
        visible in the logs rather than silent.
        """
        if self._tree is None:
            return
        try:
            if self._command_guild_id is not None:
                synced = await self._tree.sync(
                    guild=discord.Object(id=self._command_guild_id)
                )
            else:
                synced = await self._tree.sync()
        except Exception:
            logger.exception(
                "Failed to sync Discord slash commands for guild %s — the bridge "
                "will run without them (check the bot's applications.commands scope)",
                self._command_guild_id,
            )
            return
        logger.info(
            "Synced %d Discord slash commands to guild %s",
            len(synced),
            self._command_guild_id,
        )

    def _make_on_message(
        self,
    ) -> Callable[[discord.Message], Coroutine[Any, Any, None]]:
        # client.event registers by function __name__, so hand it a closure
        # named exactly like the gateway event.
        async def on_message(message: discord.Message) -> None:
            # Route to the handler registered for this message's guild, or the
            # DM handler for a guild-less message. Look up live per message so
            # handlers registered after connect() still receive events. An event
            # for a guild (or a DM) with no registered handler is dropped.
            guild = message.guild
            if guild is None:
                handler = self._dm_handler
            elif self._guild_message_handler is not None:
                handler = self._guild_message_handler
            else:
                handler = self._message_handlers.get(guild.id)
            if handler is None:
                return
            try:
                await handler(message)
            except Exception:
                logger.exception("Failed to handle inbound Discord message")

        return on_message

    def _make_on_interaction(
        self,
    ) -> Callable[[discord.Interaction], Coroutine[Any, Any, None]]:
        async def on_interaction(interaction: discord.Interaction) -> None:
            # Look up live so a handler set after connect() still receives
            # presses; a press with no handler set is dropped.
            handler = self._interaction_handler
            if handler is None:
                return
            try:
                await handler(interaction)
            except Exception:
                logger.exception("Failed to handle a press on a Discord card")

        return on_interaction

    def _make_on_guild_remove(
        self,
    ) -> Callable[[discord.Guild], Coroutine[Any, Any, None]]:
        async def on_guild_remove(guild: discord.Guild) -> None:
            handler = self._guild_remove_handler
            if handler is None:
                return
            try:
                await handler(guild)
            except Exception:
                logger.exception("Failed to handle Discord guild removal")

        return on_guild_remove

    def _make_on_guild_channel_update(
        self,
    ) -> Callable[
        [discord.abc.GuildChannel, discord.abc.GuildChannel],
        Coroutine[Any, Any, None],
    ]:
        async def on_guild_channel_update(
            before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
        ) -> None:
            self._note_overwrite_change(before, after)
            handler = self._channel_update_handler
            if handler is None:
                return
            try:
                await handler(before, after)
            except Exception:
                logger.exception("Failed to handle a Discord channel update")

        return on_guild_channel_update

    def _make_on_guild_channel_create(
        self,
    ) -> Callable[[discord.abc.GuildChannel], Coroutine[Any, Any, None]]:
        async def on_guild_channel_create(channel: discord.abc.GuildChannel) -> None:
            handler = self._channel_create_handler
            if handler is None:
                return
            try:
                await handler(channel)
            except Exception:
                logger.exception("Failed to handle a Discord channel's creation")

        return on_guild_channel_create

    def _note_overwrite_change(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        """Report a channel whose permission overwrites changed, and for a
        category the channels in it, which may follow its overwrites."""
        handler = self._permission_change_handler
        if handler is None:
            return
        try:
            if before.overwrites == after.overwrites and getattr(
                before, "category_id", None
            ) == getattr(after, "category_id", None):
                return
            channel_ids = [after.id]
            if isinstance(after, discord.CategoryChannel):
                channel_ids += [child.id for child in after.channels]
            handler(after.guild.id, channel_ids)
        except Exception:
            logger.exception("Failed to note a Discord channel's permission change")

    def _make_on_guild_role_update(
        self,
    ) -> Callable[[discord.Role, discord.Role], Coroutine[Any, Any, None]]:
        async def on_guild_role_update(
            before: discord.Role, after: discord.Role
        ) -> None:
            # A role's name or colour changes nothing anyone can see.
            if before.permissions == after.permissions:
                return
            handler = self._permission_change_handler
            if handler is not None:
                handler(after.guild.id, None)

        return on_guild_role_update

    def _make_on_guild_role_delete(
        self,
    ) -> Callable[[discord.Role], Coroutine[Any, Any, None]]:
        async def on_guild_role_delete(role: discord.Role) -> None:
            handler = self._permission_change_handler
            if handler is not None:
                handler(role.guild.id, None)

        return on_guild_role_delete

    def _make_on_member_join(
        self,
    ) -> Callable[[discord.Member], Coroutine[Any, Any, None]]:
        async def on_member_join(member: discord.Member) -> None:
            handler = self._member_change_handler
            if handler is None or member.bot:
                return
            self._role_filter.changed(
                member.guild.id, member.id, frozenset(r.id for r in member.roles)
            )
            handler(
                GuildMemberChange(
                    kind="join",
                    guild_id=member.guild.id,
                    user_id=member.id,
                    username=str(member.name),
                    member=member,
                )
            )

        return on_member_join

    def _make_on_raw_member_remove(
        self,
    ) -> Callable[[discord.RawMemberRemoveEvent], Coroutine[Any, Any, None]]:
        async def on_raw_member_remove(payload: discord.RawMemberRemoveEvent) -> None:
            handler = self._member_change_handler
            user = payload.user
            if handler is None or getattr(user, "bot", False):
                return
            self._role_filter.forget(payload.guild_id, user.id)
            handler(
                GuildMemberChange(
                    kind="leave",
                    guild_id=payload.guild_id,
                    user_id=user.id,
                    username=str(user.name),
                )
            )

        return on_raw_member_remove

    def _hook_member_updates(self, client: discord.Client) -> None:
        """Hear every member update, not just those of cached members.

        discord.py reports a member update only for a member it has cached,
        and a shared connection caches none. So the Gateway parser for the
        event is wrapped: discord.py's own handling runs first, unchanged,
        then the update is passed on if it changed the person's roles.
        """
        state = getattr(client, "_connection", None)
        parsers = getattr(state, "parsers", None)
        original = (
            parsers.get("GUILD_MEMBER_UPDATE") if isinstance(parsers, dict) else None
        )
        if parsers is None or original is None:
            logger.warning(
                "discord.py has no member-update parser to hook; role changes "
                "will not move people in or out of rooms until the next sync"
            )
            return

        def parse_guild_member_update(data: Any) -> None:
            original(data)
            try:
                self._on_raw_member_update(state, data)
            except Exception:
                logger.exception("Failed to note a Discord member update")

        parsers["GUILD_MEMBER_UPDATE"] = parse_guild_member_update

    def _on_raw_member_update(self, state: Any, data: dict[str, Any]) -> None:
        handler = self._member_change_handler
        if handler is None:
            return
        user = data.get("user") or {}
        if user.get("bot"):
            return
        guild_id = int(data["guild_id"])
        user_id = int(user["id"])
        roles = frozenset(int(role_id) for role_id in data.get("roles") or ())
        if not self._role_filter.changed(guild_id, user_id, roles):
            return
        guild = state._get_guild(guild_id)
        if guild is None:
            return
        member = discord.Member(data=data, guild=guild, state=state)  # type: ignore[arg-type]
        handler(
            GuildMemberChange(
                kind="update",
                guild_id=guild_id,
                user_id=user_id,
                username=str(member.name),
                member=member,
            )
        )

    def _make_takeback_events(self) -> list[Callable[..., Coroutine[Any, Any, None]]]:
        """The raw delete and edit events, and channel and thread deletion,
        each routed to its handler from `set_takeback_handlers`, looked up
        live. The raw events are delivered whether or not discord.py still
        holds the message in its cache."""

        async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
            handlers = self._takeback_handlers
            if handlers is None:
                return
            try:
                await handlers.message_delete(payload)
            except Exception:
                logger.exception("Failed to handle a Discord message deletion")

        async def on_raw_bulk_message_delete(
            payload: discord.RawBulkMessageDeleteEvent,
        ) -> None:
            handlers = self._takeback_handlers
            if handlers is None:
                return
            try:
                await handlers.bulk_message_delete(payload)
            except Exception:
                logger.exception("Failed to handle a bulk Discord message deletion")

        async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
            handlers = self._takeback_handlers
            if handlers is None:
                return
            try:
                await handlers.message_edit(payload)
            except Exception:
                logger.exception("Failed to handle a Discord message edit")

        async def on_guild_channel_delete(channel: discord.abc.GuildChannel) -> None:
            handlers = self._takeback_handlers
            if handlers is None:
                return
            try:
                await handlers.channel_delete(channel)
            except Exception:
                logger.exception("Failed to handle a Discord channel deletion")

        async def on_raw_thread_delete(payload: discord.RawThreadDeleteEvent) -> None:
            handlers = self._takeback_handlers
            if handlers is None:
                return
            try:
                await handlers.thread_delete(payload)
            except Exception:
                logger.exception("Failed to handle a Discord thread deletion")

        return [
            on_raw_message_delete,
            on_raw_bulk_message_delete,
            on_raw_message_edit,
            on_guild_channel_delete,
            on_raw_thread_delete,
        ]

    def _make_reaction_events(self) -> list[Callable[..., Coroutine[Any, Any, None]]]:
        """The raw reaction events, routed to the handler from
        `set_reaction_handler`, looked up live. Raw, so a reaction on a
        message discord.py no longer holds is delivered too."""

        async def _route(payload: discord.RawReactionActionEvent, added: bool) -> None:
            handler = self._reaction_handler
            if handler is None:
                return
            try:
                await handler(payload, added)
            except Exception:
                logger.exception("Failed to handle a Discord reaction")

        async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
            await _route(payload, True)

        async def on_raw_reaction_remove(
            payload: discord.RawReactionActionEvent,
        ) -> None:
            await _route(payload, False)

        return [on_raw_reaction_add, on_raw_reaction_remove]

    def _make_on_guild_join(
        self,
    ) -> Callable[[discord.Guild], Coroutine[Any, Any, None]]:
        async def on_guild_join(guild: discord.Guild) -> None:
            handler = self._guild_join_handler
            if handler is None:
                return
            try:
                await handler(guild)
            except Exception:
                logger.exception("Failed to handle Discord guild join")

        return on_guild_join

    async def close(self) -> None:
        if self._client:
            try:
                await self._client.close()
            except Exception:
                pass
        task = self._connect_task
        self._connect_task = None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._client = None
        self._tree = None
        logger.info("Discord connection closed")
