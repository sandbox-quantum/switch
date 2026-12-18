"""The deployment's own Telegram bot, shared by every tenant.

The distributed Telegram app (`docs/old/bridges/TELEGRAM_DISTRIBUTED_APP.md`)
is one bot per deployment. Its token is deployment config, never stored against
an install, and everything that is per bot rather than per tenant lives here:
who the bot is (`getMe`), where Telegram delivers its updates (`setWebhook`),
the command menu (`setMyCommands`), and the rate-limit cooldown.

**The cooldown is one for the deployment, not one per tenant.** Telegram meters
the bot, and one bot serves every tenant here, so a 429 earned in one tenant's
chat is a 429 for all of them. Each tenant's adapter holds back against this
one rather than a cooldown of its own that would not know.

A bot has exactly one delivery channel. Setting a webhook makes `getUpdates`
fail, so this bot is never polled — not by this process and not by a
self-registered bridge someone pasted the same token into.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping

import telegram
from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter

from switch_core.bridges.collaboration.cooldown import Cooldown
from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.telegram.commands import command_menu

logger = logging.getLogger(__name__)

#: The updates Telegram is asked to deliver. The same set the self-registered
#: adapter polls for; a test holds the two together.
ALLOWED_UPDATES: tuple[str, ...] = (
    "message",
    "channel_post",
    "edited_message",
    "edited_channel_post",
    "my_chat_member",
    "callback_query",
    # Telegram sends these only to a bot that is an administrator of the
    # group; elsewhere asking for them is harmless and nothing comes.
    "message_reaction",
)

_INITIAL_RETRY_DELAY = 5.0
_MAX_RETRY_DELAY = 300.0

#: How often Telegram is asked how delivery to the webhook is going.
_DELIVERY_CHECK_INTERVAL = 300.0
#: Updates Telegram may hold for us before a growing queue is worth saying.
_PENDING_WORTH_REPORTING = 50
#: Delivery checks in a row Telegram may fail to answer before it is an error.
_UNANSWERED_CHECKS_WORTH_AN_ERROR = 5


class TelegramAppNotReady(MessagingInstallError):
    """The shared bot has not yet told us who it is.

    Its username comes from `getMe`, which runs in the background at boot so an
    unreachable Telegram cannot hold up a deployment serving other platforms.
    Until it answers there is no link to hand out and no way to tell a command
    addressed to this bot from one addressed to another bot in the same chat.
    """


def bot_id_of(token: str) -> str:
    """The bot's numeric id, which is the part of its token before the colon.

    Read from the token rather than `getMe` because it is needed where no call
    can be made — comparing a token someone pasted into a self-registered
    bridge against this one.
    """
    bot_id, separator, _ = token.partition(":")
    if not separator or not bot_id.isdigit():
        raise ValueError("a Telegram bot token is shaped <bot id>:<secret>")
    return bot_id


async def initialize_bot(initialize: Awaitable[None]) -> None:
    """Await a bot's `initialize`, refusing a bad token without repeating it.

    python-telegram-bot reports a token Telegram turned down as an
    `InvalidToken` whose message quotes the token, and the bridge's start logs
    that with its traceback. The replacement keeps the type, so it is still
    classified as an authentication failure, and is raised outside the handler
    so the original is not attached to it as context either.
    """
    try:
        await initialize
        return
    except InvalidToken:
        pass
    raise InvalidToken(
        "Telegram rejected the bot token. Copy it again from BotFather "
        "(/mybots -> the bot -> API Token)."
    )


def bot_resource(bot_id: str) -> str:
    """The exclusive resource a Telegram bot is, as bridges and the app name it.

    One place, so the self-registered bridge's claim on a bot and the app's
    reservation of its own cannot drift into two spellings that never collide.
    """
    return f"Telegram bot {bot_id}"


def _unanswered(error: Exception) -> bool:
    # `BadRequest` is a `NetworkError` in python-telegram-bot, but Telegram answered.
    return isinstance(error, (NetworkError, RetryAfter)) and not isinstance(
        error, BadRequest
    )


class TelegramAppClient:
    def __init__(
        self,
        *,
        bot: telegram.Bot,
        webhook_url: str,
        webhook_secret: str,
        on_connected: Callable[[TelegramAppClient], Awaitable[None]],
        feature_flags: Mapping[str, bool],
    ) -> None:
        self._bot = bot
        # The deployment's: which commands the `/` menu offers.
        self._feature_flags = feature_flags
        self._on_connected = on_connected
        self._webhook_url = webhook_url
        self._webhook_secret = webhook_secret
        self._username: str | None = None
        self._delivery_seen: telegram.WebhookInfo | None = None
        self._unanswered_checks = 0
        self.bot_id = bot_id_of(bot.token)
        self.privacy_mode_disabled = False
        self.can_join_groups = True
        self.cooldown = Cooldown(
            "Telegram",
            "message updates",
            "bot",
            "Every card it draws is frozen until then, in every chat of every "
            "organisation it serves.",
        )

    @property
    def bot(self) -> telegram.Bot:
        return self._bot

    @property
    def bot_username(self) -> str:
        self.require_ready()
        assert self._username is not None
        return self._username

    @property
    def is_live(self) -> bool:
        """Whether `start` has succeeded, which is what a bridge needs of it.

        Set as the last step of `start`, with no await between it and the
        walk `on_connected` makes over the running bridges.
        """
        return self._username is not None

    def require_ready(self) -> None:
        if self._username is None:
            raise TelegramAppNotReady(
                "the Switch Telegram bot has not connected yet, so there is no "
                "link to offer. Try again shortly; Switch's log says why if "
                "it keeps failing."
            )

    async def start(self) -> None:
        """Learn who the bot is, then point Telegram's delivery at us.

        `setWebhook` runs on every start rather than once at registration, so
        the URL, the secret and the update types always match this build's
        config — rotating the secret is a redeploy, not a manual call.
        """
        await initialize_bot(self._bot.initialize())
        me = await self._bot.get_me()
        if not me.username:
            raise MessagingInstallError(
                f"Telegram reports no username for bot {me.id}, and every link "
                "to it is built from one"
            )
        await self._bot.set_webhook(
            url=self._webhook_url,
            secret_token=self._webhook_secret,
            allowed_updates=list(ALLOWED_UPDATES),
        )
        self.privacy_mode_disabled = bool(me.can_read_all_group_messages)
        self.can_join_groups = bool(me.can_join_groups)
        if not self.privacy_mode_disabled:
            logger.error(
                "Group Privacy is on for the Telegram app @%s, so it sees only "
                "commands and mentions in every chat it joins from now on. Turn "
                "it off in BotFather (/mybots -> Bot Settings -> Group Privacy); "
                "chats joined before the change keep the old setting until the "
                "bot is removed and added back",
                me.username,
            )
        await self._publish_command_menu()
        self._username = me.username
        logger.info(
            "Telegram app @%s is receiving updates at %s",
            self._username,
            self._webhook_url,
        )

    async def _publish_command_menu(self) -> None:
        """Publish the `/` menu, once for the bot rather than once per tenant.

        Non-fatal like the self-registered bridge's: commands work typed in
        full without it, and a missing menu is a far better outcome than an app
        that offers no links because a cosmetic call failed.
        """
        menu = command_menu(self._feature_flags)
        try:
            await self._bot.set_my_commands(menu)
        except Exception:
            logger.exception(
                "Could not publish the Telegram app's command menu; commands "
                "still work when typed, but are not suggested"
            )
            return
        logger.info("Published %d Telegram commands", len(menu))

    async def start_with_retry(self) -> None:
        """`start`, retried with backoff, as a supervised background task.

        A configured-but-unreachable Telegram must never block or fail a boot
        that serves every other platform. Until this succeeds the app offers no
        links, and updates Telegram already holds for us wait on its side. On
        success `on_connected` hands the bot to the bridges already running.
        """
        delay = _INITIAL_RETRY_DELAY
        while True:
            try:
                await self.start()
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "The Telegram app failed to start; it offers no links until "
                    "it does. Retrying in %.0fs",
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _MAX_RETRY_DELAY)
        await self._on_connected(self)

    async def check_delivery(
        self, previous: telegram.WebhookInfo | None
    ) -> telegram.WebhookInfo:
        """Ask Telegram how its deliveries to us are going, and say if badly.

        The only view there is of what Telegram has given up on. Our own route
        logs every refusal it makes, but not a delivery that never arrived, and
        not the retries Telegram is still holding: a new delivery error, or a
        queue growing past a handful, is Telegram telling us events are late
        or will be lost.
        """
        info = await self._bot.get_webhook_info()
        if info.last_error_date and (
            previous is None or info.last_error_date != previous.last_error_date
        ):
            logger.warning(
                "Telegram reports failing to deliver to the webhook: %s",
                info.last_error_message,
            )
        if info.pending_update_count >= _PENDING_WORTH_REPORTING and (
            previous is None
            or info.pending_update_count > previous.pending_update_count
        ):
            logger.warning(
                "Telegram is holding %d updates it has not yet delivered to the "
                "webhook; replies are late, and updates it gives up on are lost",
                info.pending_update_count,
            )
        return info

    async def watch_delivery(self) -> None:
        """`poll_delivery` for the life of the process, after a start."""
        while True:
            await asyncio.sleep(_DELIVERY_CHECK_INTERVAL)
            await self.poll_delivery()

    async def poll_delivery(self) -> None:
        """One `check_delivery`, an error only once Telegram keeps not answering."""
        try:
            self._delivery_seen = await self.check_delivery(self._delivery_seen)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not _unanswered(error):
                logger.exception("Could not ask Telegram how webhook delivery is going")
                return
            self._unanswered_checks += 1
            logger.log(
                logging.ERROR
                if self._unanswered_checks >= _UNANSWERED_CHECKS_WORTH_AN_ERROR
                else logging.WARNING,
                "Could not ask Telegram how webhook delivery is going "
                "(%d times in a row): %s",
                self._unanswered_checks,
                error,
            )
        else:
            self._unanswered_checks = 0

    async def stop(self) -> None:
        """Release the HTTP client. The webhook stays set on purpose.

        Deleting it would make Telegram discard what it would otherwise hold
        and retry while this process restarts.
        """
        await self._bot.shutdown()
