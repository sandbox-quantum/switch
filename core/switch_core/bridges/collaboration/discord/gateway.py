"""The one deployment-level Discord Gateway connection.

The distributed Discord app authenticates to every tenant's guild with a single
application bot token, and one token means one Gateway connection (see
`DISCORD_DISTRIBUTED_APP.md`). This client owns that connection: it holds the
bot token, opens the socket, and **binds no tenant** — each event is routed to a
guild's inert bridge, and every tenant binding happens below, per room.

It is not a bridge and does not go through the collaboration lifecycle. It is a
single deployment-level object in every switch-core process, and the socket is
owned work (`ownership.py`, kind `DISCORD_GATEWAY`): Discord delivers every
event to every socket the bot opens, so one process opens it. Every
shared-delivery bridge is held beside it (`DiscordAdapter.held_with`), since
the events it receives reach a bridge in-process. Every other process logs the
same connection in for Discord's API alone, so the quiet copies of the bridges
there can still serve the requests that reach them. The connection object is
the same one throughout, whichever it is doing, so a bridge attached to it
stays attached when this process takes the socket over or hands it on.

It opens the shared socket with the right intents, routes each guild message,
each global slash invocation and each press on a card's button to the bridge its
guild resolves to (fresh per event, no tenant cached — guards G1/G3), and
registers the command set globally once for the application. Member and
permission changes are gathered per guild and routed the same way (`members.py`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from switch_core.bridges.agent.commands import Command as InRoomCommand
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.discord.adapter import (
    ALLOWED_MESSAGE_TYPES,
    DISCORD_GATEWAY,
    DISCORD_GATEWAY_KEY,
    DiscordAdapter,
    bot_can_post,
    edit_author_id,
    opened_to_bot,
    prompt_guild,
)
from switch_core.bridges.collaboration.discord.connection import DiscordConnection
from switch_core.bridges.collaboration.discord.members import (
    GuildChangeBatcher,
    GuildMemberChange,
    PermissionChangeBatcher,
)
from switch_core.bridges.collaboration.discord.slash import (
    build_app_commands,
    build_message_commands,
)
from switch_core.bridges.collaboration.install_service import (
    MessagingInstallService,
    WebhookBridgeUnavailable,
    WebhookWorkspaceUnknown,
)
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from switch_core.ownership import Fence, OwnedKind, Ownership

logger = logging.getLogger(__name__)

_PLATFORM = "discord"

# Backoff for the initial connect: the socket is not up yet and nothing routes
# until it is, so keep retrying rather than leaving Discord dark for the process
# life. Transient drops after the first connect are discord.py's own to reconnect.
_INITIAL_RETRY_DELAY = 5.0
_MAX_RETRY_DELAY = 300.0

# Reactions only feed product telemetry, and in a busy guild there can be many
# more of them than messages, in guilds that never installed Switch too. So the
# bridge a guild resolves to is kept this long for reactions, rather than read
# for each one. Messages and everything else are still resolved every time.
_REACTION_ROUTE_TTL_SECONDS = 60.0
_REACTION_ROUTES_MAX = 10_000


class DiscordGatewayClient:
    def __init__(
        self,
        *,
        bot_token: str,
        message_content: bool,
        members: bool,
        install_service: MessagingInstallService,
        on_connected: Callable[[DiscordConnection], Awaitable[None]],
        feature_flags: Mapping[str, bool],
    ) -> None:
        self._message_content = message_content
        # The deployment's: which commands are registered with Discord.
        self._feature_flags = feature_flags
        self._members = members
        self._install_service = install_service
        # Fired once, after the first successful connect: boot walks the running
        # bridges and attaches the ones on a shared connection (see main.py).
        self._on_connected = on_connected
        # Whether the connection is up, as the socket or for the API alone.
        # Cleared while this process switches between the two; a socket that
        # drops is discord.py's to reconnect, on the same connection object.
        self._live = False
        # The connect, or the log-in for the API alone, under way in the
        # background, retried until it succeeds.
        self._task: asyncio.Task[None] | None = None
        # The socket as owned work, once `own` has registered it.
        self._owned: OwnedKind | None = None
        # Channels whose update has been routed since this process started.
        self._channel_names_seen: set[int] = set()
        # Each guild's bridge for reactions, or None for a guild with none, and
        # when that was read (`_REACTION_ROUTE_TTL_SECONDS`).
        self._reaction_routes: OrderedDict[int, tuple[float, DiscordAdapter | None]] = (
            OrderedDict()
        )
        # command_guild_id=None → commands register globally, once for the
        # application across every guild (decision #7); guild-scoped registration
        # is the self-registered adapter's, which serves one guild.
        self._connection = DiscordConnection(
            bot_token=bot_token,
            intents=self._build_intents(message_content, members),
            command_guild_id=None,
            # Every tenant's guild is on this socket: no guild's member list
            # is fetched at start or kept in memory.
            cache_members=False,
        )
        # A guild's member changes, and its permission changes, are gathered
        # for a moment and resolved to its bridge once per burst, rather than
        # once per event.
        self._member_changes = GuildChangeBatcher(self._route_member_changes)
        self._permission_changes = PermissionChangeBatcher(
            self._route_permission_changes
        )

    @staticmethod
    def _build_intents(message_content: bool, members: bool) -> discord.Intents:
        """The least intents a multi-tenant shared connection needs.

        No `dm_messages`: a DM carries no guild, so it cannot be attributed to a
        tenant, and the connection leaves its DM handler unset so any that
        arrive are dropped (guard G4).

        `message_content` and `members` are both *privileged* and default off:
        requesting one the application is not allowed (not toggled on in the
        Developer Portal, or not granted after Discord's review) closes the
        connection with 4014. Off, the connection still opens — the bot sees
        messages that mention it and its own, and member lookups fall back to
        API fetches; each is turned on independently once the application has
        it.
        """
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        # Not privileged. Reactions are only counted (`message_reaction`).
        intents.guild_reactions = True
        intents.message_content = message_content
        intents.members = members
        return intents

    @property
    def connection(self) -> DiscordConnection:
        return self._connection

    def attach_if_live(self, adapter: PlatformAdapter) -> None:
        """Hand a starting Discord bridge the shared connection, if it is up.

        Called as each bridge starts, before anything in it runs, so a new
        install can post and search straight away rather than after the first
        message in its guild. Not before the connection is up: the bridge would
        run its start-time provisioning against a client that is not there,
        and the attach on connect would then be a no-op that never re-runs it.
        Those bridges are attached when the connection first comes up instead.
        """
        if self._live and isinstance(adapter, DiscordAdapter):
            adapter.attach_shared_connection(self._connection)

    async def start(self) -> None:
        # One handler for every guild's messages, and one for every press on a
        # card's button: each event resolves its guild to a tenant fresh, so
        # nothing about which tenant a guild belongs to is cached on the
        # connection (guard G1). The DM handler is deliberately left unset
        # (guard G4).
        self._connection.set_guild_message_handler(self._on_guild_message)
        self._connection.set_interaction_handler(self._on_interaction)
        self._connection.set_channel_update_handler(self._on_channel_update)
        self._connection.set_channel_create_handler(self._on_channel_create)
        self._connection.set_member_change_handler(self._member_changes.add)
        self._connection.set_permission_change_handler(self._permission_changes.add)
        self._connection.set_takeback_handlers(
            on_message_delete=self._on_message_delete,
            on_bulk_message_delete=self._on_bulk_message_delete,
            on_message_edit=self._on_message_edit,
            on_channel_delete=self._on_channel_delete,
            on_thread_delete=self._on_thread_delete,
        )
        self._connection.set_reaction_handler(self._on_reaction)
        self._connection.set_guild_lifecycle_handlers(
            on_remove=self._on_guild_remove,
            on_join=self._on_guild_join,
        )
        # Commands register globally, once for the application, and each
        # invocation is routed to a bridge by the guild it carries (decision #7).
        await self._connection.connect(
            commands=[
                *build_app_commands(
                    self._on_slash, self._on_suggest, self._feature_flags
                ),
                *build_message_commands(self._on_view_activity),
            ]
        )
        logger.info(
            "Discord shared Gateway connection started (message_content=%s, "
            "members=%s)",
            self._message_content,
            self._members,
        )

    async def start_with_retry(self) -> None:
        """Connect, retrying the initial connect with backoff, then attach."""
        await self._bring_up(listen=True)

    async def _bring_up(self, *, listen: bool) -> None:
        """Open the socket, or log in for the API alone, and attach the
        bridges, retrying the whole with backoff until it succeeds.

        Run in the background so a configured-but-unreachable Discord app
        never blocks or fails boot, or a take-over. Only the *initial* connect
        is retried here — once it is up, discord.py reconnects transient drops
        on its own (the same connection object, so attached bridges keep
        working). Once connected, `on_connected` walks the running bridges and
        attaches the ones on a shared connection. A walk that raises is a
        failed bring-up like a connect that does: the connection is closed and
        the whole is tried again. Otherwise a process holding the socket would
        keep it open with no bridge attached, and Discord would go silent
        everywhere until the socket next moved.
        """
        delay = _INITIAL_RETRY_DELAY
        while True:
            try:
                if listen:
                    await self.start()
                else:
                    await self._connection.login()
                # Before the walk, with no await between: a bridge starting
                # from here on is attached as it starts, and every one started
                # before is in the walk, so none falls between the two.
                self._live = True
                await self._on_connected(self._connection)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Discord shared %s failed to start; Discord installs are "
                    "inert until it does. Retrying in %.0fs",
                    "Gateway connection" if listen else "API log-in",
                    delay,
                )
                self._live = False
                await self._connection.close()
                await asyncio.sleep(delay)
                delay = min(delay * 2, _MAX_RETRY_DELAY)

    def own(self, ownership: Ownership) -> None:
        """Make the socket owned work: opened in the one process that holds
        it, and by the next once that one stops or dies. Before the
        ownership's first balance, so a process that holds it at boot opens
        it there and then."""
        self._owned = ownership.kind(
            DISCORD_GATEWAY, start=self._take_over, stop=self._hand_over
        )
        self._owned.want(DISCORD_GATEWAY_KEY)

    def start_quietly(self) -> None:
        """After the ownership's first balance: unless this process holds the
        socket, log the connection in for the API alone."""
        if self._task is None and (self._owned is None or not self._owned.held()):
            self._task = asyncio.create_task(
                self._bring_up(listen=False), name="discord-api-login"
            )

    async def _take_over(self, key: str, fence: Fence) -> None:
        """This process now holds the socket: open it in place of the log-in
        for the API alone. In the background, as at boot."""
        logger.info("Taking over the Discord shared Gateway connection")
        await self._close()
        self._task = asyncio.create_task(
            self._bring_up(listen=True), name="discord-gateway-start"
        )

    async def _hand_over(self, key: str) -> None:
        """This process no longer holds the socket: close it, so it delivers
        nothing more here before the next holder opens its own, then log in
        again for the API alone, unless the process is shutting down."""
        logger.info("Handing the Discord shared Gateway connection over")
        await self._close()
        if self._owned is not None and not self._owned.stopping:
            self._task = asyncio.create_task(
                self._bring_up(listen=False), name="discord-api-login"
            )

    async def _close(self) -> None:
        """Stop whatever is being brought up, and close the connection.

        Closed even when stopping the bring-up raises: the ownership logs a
        hand-over that raises and releases the socket's lease all the same,
        and the next holder opens a socket of its own.
        """
        task, self._task = self._task, None
        try:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        finally:
            self._live = False
            await self._connection.close()

    async def stop(self) -> None:
        self._member_changes.close()
        self._permission_changes.close()
        await self._close()

    async def _guild_adapter(self, guild_id: int) -> DiscordAdapter | None:
        """The bridge a guild resolves to, attached, or None. Fresh and with
        no tenant bound, as for a message (G1/G3)."""
        try:
            target = await self._install_service.resolve_by_workspace(
                platform=_PLATFORM, workspace_id=str(guild_id)
            )
        except (WebhookWorkspaceUnknown, WebhookBridgeUnavailable):
            return None
        adapter = target.adapter
        if not isinstance(adapter, DiscordAdapter):
            return None
        adapter.attach_shared_connection(self._connection)
        return adapter

    async def _route_member_changes(
        self, guild_id: int, changes: list[GuildMemberChange]
    ) -> None:
        """Hand one guild's gathered member changes to its bridge: one
        tenant lookup for the burst. A guild with no install is dropped."""
        with no_tenant():
            adapter = await self._guild_adapter(guild_id)
            if adapter is not None:
                await adapter.dispatch_member_changes(changes)

    async def _route_permission_changes(
        self, guild_id: int, channel_ids: set[int] | None
    ) -> None:
        """Hand one guild's permission changes to its bridge, which re-checks
        the rooms of the channels affected."""
        with no_tenant():
            adapter = await self._guild_adapter(guild_id)
            if adapter is not None:
                adapter.dispatch_permission_change(channel_ids)

    async def _on_guild_message(self, message: discord.Message) -> None:
        """Route one guild message to the bridge its guild resolves to.

        Runs with **no tenant bound** and resolves the guild fresh on every
        event (G1): the shared connection is multi-tenant and long-lived, so a
        tenant is never cached on it and each event is scoped from scratch.
        A guild with no active install resolves to nothing and is dropped, never
        routed to a default or first tenant (G3) — the system fails closed.
        Each handler below binds the tenant of the room it acts on, matching the
        socket and webhook delivery paths.
        """
        guild = message.guild
        if guild is None:
            # The connection only routes guild messages here, so this is
            # defensive; a DM would have gone to the (unset) DM handler.
            return
        # Drop the events that need no tenant and no DB before resolving one:
        # the bot's own posts (loop prevention) and non-post message types
        # (pins, joins, boosts, …). The adapter drops the same set again on its
        # own path, plus the webhook-echo drop it alone can make; this only
        # spares the shared, multi-tenant socket a resolution per skipped event.
        if message.author.id == self._connection.bot_user_id:
            return
        if message.type not in ALLOWED_MESSAGE_TYPES:
            return
        with no_tenant():
            try:
                target = await self._install_service.resolve_by_workspace(
                    platform=_PLATFORM, workspace_id=str(guild.id)
                )
            except (WebhookWorkspaceUnknown, WebhookBridgeUnavailable) as exc:
                logger.info("Dropping Discord message for guild %s: %s", guild.id, exc)
                return

            adapter = target.adapter
            if not isinstance(adapter, DiscordAdapter):
                logger.error(
                    "Bridge %s for Discord guild %s is not a Discord adapter (%s); "
                    "dropping the message",
                    target.bridge_id,
                    guild.id,
                    type(adapter).__name__,
                )
                return

            # Inert until now: hand it the shared connection so its inbound
            # handling and outbound posting run against the one socket.
            adapter.attach_shared_connection(self._connection)
            await adapter.dispatch_inbound(message)

    async def _on_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        """Route a guild channel's change to the bridge its guild resolves to,
        fresh and with no tenant bound, as a message is (G1). A guild with no
        install is dropped. Only a rename, or a channel's first update since
        this process started, is resolved, or a change that let the bot into
        the channel (`opened_to_bot`); the adapter makes the same cut."""
        if (
            before.name == after.name
            and after.id in self._channel_names_seen
            and not opened_to_bot(before, after)
        ):
            return
        self._channel_names_seen.add(after.id)
        with no_tenant():
            try:
                target = await self._install_service.resolve_by_workspace(
                    platform=_PLATFORM, workspace_id=str(after.guild.id)
                )
            except (WebhookWorkspaceUnknown, WebhookBridgeUnavailable):
                return
            adapter = target.adapter
            if not isinstance(adapter, DiscordAdapter):
                return
            adapter.attach_shared_connection(self._connection)
            await adapter.dispatch_channel_update(before, after)

    async def _on_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        """Route a channel the bot can post in from its creation to the bridge
        its guild resolves to, as a change is (`DiscordAdapter.dispatch_channel_create`).
        One it cannot post in is no one adding Switch, and is not resolved."""
        if not bot_can_post(channel):
            return
        with no_tenant():
            try:
                target = await self._install_service.resolve_by_workspace(
                    platform=_PLATFORM, workspace_id=str(channel.guild.id)
                )
            except (WebhookWorkspaceUnknown, WebhookBridgeUnavailable):
                return
            adapter = target.adapter
            if not isinstance(adapter, DiscordAdapter):
                return
            adapter.attach_shared_connection(self._connection)
            await adapter.dispatch_channel_create(channel)

    async def _on_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Route a deleted message to its guild's bridge. The bot deleting its
        own post, when discord.py still holds it, needs no resolution."""
        if payload.guild_id is None:
            return
        cached = payload.cached_message
        if (
            cached is not None
            and getattr(getattr(cached, "author", None), "id", None)
            == self._connection.bot_user_id
        ):
            return
        with no_tenant():
            adapter = await self._guild_adapter(payload.guild_id)
            if adapter is not None:
                await adapter.dispatch_message_delete(payload)

    async def _on_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        if payload.guild_id is None:
            return
        with no_tenant():
            adapter = await self._guild_adapter(payload.guild_id)
            if adapter is not None:
                await adapter.dispatch_bulk_message_delete(payload)

    async def _on_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id is None:
            return
        if edit_author_id(payload) == self._connection.bot_user_id:
            return
        with no_tenant():
            adapter = await self._guild_adapter(payload.guild_id)
            if adapter is not None:
                await adapter.dispatch_message_edit(payload)

    async def _on_reaction(
        self, payload: discord.RawReactionActionEvent, added: bool
    ) -> None:
        """Route a reaction to its guild's bridge, leaving out the bot's own."""
        if payload.guild_id is None:
            return
        if payload.user_id == self._connection.bot_user_id:
            return
        with no_tenant():
            adapter = await self._reaction_adapter(payload.guild_id)
            if adapter is not None:
                await adapter.dispatch_reaction(payload, added=added)

    async def _reaction_adapter(self, guild_id: int) -> DiscordAdapter | None:
        """`_guild_adapter` for a reaction, read at most once a minute per
        guild."""
        now = time.monotonic()
        cached = self._reaction_routes.get(guild_id)
        if cached is not None and now - cached[0] < _REACTION_ROUTE_TTL_SECONDS:
            return cached[1]
        adapter = await self._guild_adapter(guild_id)
        self._reaction_routes.pop(guild_id, None)
        self._reaction_routes[guild_id] = (now, adapter)
        while len(self._reaction_routes) > _REACTION_ROUTES_MAX:
            self._reaction_routes.popitem(last=False)
        return adapter

    async def _on_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        with no_tenant():
            adapter = await self._guild_adapter(channel.guild.id)
            if adapter is not None:
                await adapter.dispatch_channel_delete(channel)

    async def _on_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        with no_tenant():
            adapter = await self._guild_adapter(payload.guild_id)
            if adapter is not None:
                await adapter.dispatch_thread_delete(payload)

    async def _on_slash(
        self,
        interaction: discord.Interaction,
        command: InRoomCommand,
        values: dict[str, Any],
    ) -> None:
        """Route one global slash invocation to the bridge its guild resolves to.

        Global commands appear in every guild the bot is in, including ones with
        no Switch install, so those are refused rather than dropped.
        """
        with no_tenant():
            adapter = await self._interaction_adapter(
                interaction,
                interaction.guild_id,
                outside_a_server="This command only works inside a server.",
            )
            if adapter is not None:
                await adapter.dispatch_slash(interaction, command, values)

    async def _on_view_activity(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Route one use of the Apps menu's View activity to the bridge its
        guild resolves to, as a slash command is."""
        with no_tenant():
            adapter = await self._interaction_adapter(
                interaction,
                interaction.guild_id,
                outside_a_server="This only works inside a server.",
            )
            if adapter is not None:
                await adapter.view_activity_of(interaction, message)

    async def _on_suggest(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The agents to offer for an argument being typed, from the bridge
        the interaction's guild resolves to, fresh and with no tenant bound
        (G1). A guild with no install is offered none; Discord shows an empty
        list rather than a failure for that."""
        if interaction.guild_id is None:
            return []
        with no_tenant():
            adapter = await self._guild_adapter(interaction.guild_id)
            if adapter is None:
                return []
            return await adapter.suggest_agents(interaction, current)

    async def _on_interaction(self, interaction: discord.Interaction) -> None:
        """Route one press on a card's button to the bridge its guild resolves to.

        The connection hands every interaction here, slash invocations
        included; those reach `_on_slash` through the command tree instead, so
        only presses and secret form submissions are taken. A press from a
        guild no longer installed (a card left behind after a disconnect) is
        refused like a slash command.

        A press on a link prompt arrives from a direct message, with no guild,
        and is routed by the guild its button names (`prompt_guild`) instead.
        That is only which bridge is asked: the bridge resolves the prompt in
        its own tenant, from the account Discord says pressed it.
        """
        if interaction.type not in (
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        ):
            return
        guild_id = interaction.guild_id
        if guild_id is None:
            data: dict[str, Any] = dict(interaction.data or {})
            guild_id = prompt_guild(str(data.get("custom_id") or ""))
        with no_tenant():
            adapter = await self._interaction_adapter(
                interaction,
                guild_id,
                outside_a_server="This button only works inside a server.",
            )
            if adapter is not None:
                await adapter.dispatch_interaction(interaction)

    async def _interaction_adapter(
        self,
        interaction: discord.Interaction,
        guild_id: int | None,
        *,
        outside_a_server: str,
    ) -> DiscordAdapter | None:
        """The bridge `guild_id` resolves to, attached, or None.

        Resolved fresh per event, and called with no tenant bound, like the
        message path (G1). An interaction that resolves to no bridge is
        answered with an ephemeral refusal rather than dropped: Discord shows
        "interaction failed" for one left unacknowledged.
        """
        if guild_id is None:
            await self._refuse(interaction, outside_a_server)
            return None
        try:
            target = await self._install_service.resolve_by_workspace(
                platform=_PLATFORM, workspace_id=str(guild_id)
            )
        except (WebhookWorkspaceUnknown, WebhookBridgeUnavailable) as exc:
            logger.info(
                "Refusing a Discord interaction from guild %s: %s", guild_id, exc
            )
            await self._refuse(interaction, "Switch is not connected to this server.")
            return None

        adapter = target.adapter
        if not isinstance(adapter, DiscordAdapter):
            logger.error(
                "Bridge %s for Discord guild %s is not a Discord adapter (%s); "
                "refusing the interaction",
                target.bridge_id,
                guild_id,
                type(adapter).__name__,
            )
            await self._refuse(interaction, "Switch is not connected to this server.")
            return None

        adapter.attach_shared_connection(self._connection)
        return adapter

    @staticmethod
    async def _refuse(interaction: discord.Interaction, message: str) -> None:
        try:
            await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logger.exception("Failed to refuse a Discord interaction")

    async def _on_guild_remove(self, guild: discord.Guild) -> None:
        """The bot was removed from a guild: end that guild's install.

        Routed through the platform-initiated end path — the same one a Slack
        `app_uninstalled` takes — which marks the install inactive and detaches
        its bridge but revokes nothing (decision #8; there is no per-install
        token to revoke). A guild no tenant has installed resolves to nobody and
        is a no-op there, so a removal we were never serving is harmless.
        """
        await self._install_service.revoked(
            platform=_PLATFORM,
            workspace_id=str(guild.id),
            reason="the bot was removed from the Discord server",
        )

    async def _on_guild_join(self, guild: discord.Guild) -> None:
        """The bot was added to a guild.

        Nothing is provisioned here: only a recorded install (via the OAuth
        flow) makes a guild's events route anywhere, and a guild with none is
        ignored — its messages resolve to nobody and are dropped (G3). A guild
        added outside the install flow therefore does nothing but this line,
        which is what makes an out-of-band join visible rather than silent.
        """
        logger.info(
            "The Discord bot was added to guild %s (%s); it serves Switch only "
            "once an install has been recorded for it",
            guild.id,
            getattr(guild, "name", "?"),
        )
