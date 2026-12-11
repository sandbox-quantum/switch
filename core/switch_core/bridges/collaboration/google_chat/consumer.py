from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from switch_core.bridges.collaboration.google_chat.cards import (
    FORM_ACTION,
    options_input,
)
from switch_core.bridges.collaboration.google_chat.client import GoogleChatClient
from switch_core.bridges.collaboration.google_chat.formatting import (
    ThreadsSeen,
    bot_mention_annotations,
    is_app_user,
    slash_command_annotation,
    slash_command_args,
    space_of_message,
    strip_bot_mention,
)
from switch_core.bridges.collaboration.google_chat.subscriptions import (
    WorkspaceEventsManager,
)
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    ChannelType,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
)
from switch_core.bridges.collaboration.session.refusal import Refused
from switch_core.bridges.collaboration.session.renderers import PICKS_ACTION
from switch_core.bridges.collaboration.session.text import parse_text_answer
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

# How long the in-memory dedupe (used only without a database) remembers a key.
DEDUPE_TTL_SECONDS = 600
# Every pulled message has its deadline pushed out to this as soon as the batch
# arrives, and again every ACK_EXTENSION_INTERVAL while it waits or is handled,
# so the subscription's own ack deadline (10s by default) never decides it.
ACK_DEADLINE_EXTENSION_SECONDS = 60
ACK_EXTENSION_INTERVAL = 20
# How many people's names, and how many messages' words, are remembered.
NAMES_REMEMBERED = 5000
WORDS_REMEMBERED = 2000
# How long a person a space would not name is not asked about again, so a
# space that refuses the lookup costs one call and not one per message.
NAME_RETRY_SECONDS = 300
# How many times one event's handler may fail before the event is given up
# on, so an event that can never be handled does not come back forever, and
# how many failing events are counted at once.
MAX_HANDLER_ATTEMPTS = 5
FAILING_EVENTS_REMEMBERED = 10_000
# How old another consumer's unfinished claim is before its owner is taken to
# have stopped. Well past the ack deadline a working consumer keeps extending.
CLAIM_TAKEOVER_SECONDS = 180

# What a named space is filed as when Google does not say who can find it:
# never as one the whole organisation can see.
UNSAID_SPACE_TYPE: ChannelType = "channel_private"

_CHAT_EVENT_PREFIX = "google.workspace.chat."
# An RFC 3339 time's fraction beyond microseconds, which `datetime` cannot read.
_BEYOND_MICROSECONDS = re.compile(r"(\.\d{6})\d+")


def cloud_event_of(
    payload: dict[str, Any], attributes: dict[str, str]
) -> tuple[str, str, dict[str, Any]] | None:
    """The type, id and data of the CloudEvent a Pub/Sub message carries, or
    None when it carries something else (a Chat app interaction event).

    Workspace Events publishes in CloudEvents' binary mode: the event's
    attributes are the Pub/Sub message's `ce-` attributes and its body is the
    event data itself. The structured mode, with the attributes and `data`
    together in the body, is read as well.
    """
    if "ce-type" in attributes:
        return str(attributes["ce-type"]), str(attributes.get("ce-id") or ""), payload
    kind = payload.get("type")
    if isinstance(kind, str) and (
        payload.get("specversion") or kind.startswith("google.workspace.")
    ):
        data = payload.get("data")
        return (
            kind,
            str(payload.get("id") or ""),
            data if isinstance(data, dict) else {},
        )
    return None


def _update_time(message: dict[str, Any]) -> datetime | None:
    """When a person last edited `message`, or None when nothing readable
    says."""
    raw = message.get("lastUpdateTime")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(
            _BEYOND_MICROSECONDS.sub(r"\1", raw).replace("Z", "+00:00")
        )
    except ValueError:
        return None


def channel_type_of_space(space: dict[str, Any]) -> ChannelType | None:
    """The bridge's channel type for a Chat API space, or None when the payload
    does not say: it names no kind of space, or it is a named space and
    carries no access settings.

    A direct chat is `direct` and an unnamed chat between several people is
    `group`. A named space anyone in the organisation can find and join is
    `channel_public`; one only its members can see is `channel_private`.
    """
    if space.get("singleUserBotDm"):
        return "direct"
    kind = space.get("spaceType") or space.get("type")
    if kind in ("DIRECT_MESSAGE", "DM"):
        return "direct"
    if kind == "GROUP_CHAT":
        return "group"
    if kind not in ("SPACE", "ROOM"):
        return None
    access = (space.get("accessSettings") or {}).get("accessState")
    if access == "DISCOVERABLE":
        return "channel_public"
    if access == "PRIVATE":
        return "channel_private"
    return None


_FORM_INPUT = re.compile(r"^q([1-9]\d?)_(options|text)$")
# A written answer is quoted, and ends at the first closing mark of its pair.
_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))


def _form_inputs(payload: dict[str, Any]) -> dict[str, Any]:
    """What was entered in a card's inputs when one of its buttons was
    pressed (`common.formInputs`)."""
    inputs = (payload.get("common") or {}).get("formInputs")
    return inputs if isinstance(inputs, dict) else {}


def _input_values(payload: dict[str, Any], name: str) -> list[str]:
    """The values of one input: the items ticked, or the one text typed."""
    entered = _form_inputs(payload).get(name)
    values = (entered or {}).get("stringInputs", {}).get("value") or []
    return [str(value) for value in values]


def _quoted(text: str) -> str:
    """`text` as a written answer: inside the first pair of quotation marks
    whose closing mark it does not use, so none of it reads as grammar."""
    for opener, closer in _QUOTE_PAIRS:
        if closer not in text:
            return f"{opener}{text}{closer}"
    return "“" + text.replace("”", '"') + "”"


def typed_answer(handle: str, payload: dict[str, Any]) -> str | None:
    """A card's submitted inputs as the answer typed in words, one part per
    question that was given anything, or None when nothing was."""
    given: dict[int, list[str]] = {}
    for name in sorted(_form_inputs(payload)):
        found = _FORM_INPUT.match(name)
        if found is None:
            continue
        position = int(found.group(1))
        values = _input_values(payload, name)
        if found.group(2) == "options":
            items = [value for value in values if value.isascii() and value.isdecimal()]
        else:
            items = [_quoted(text) for value in values if (text := value.strip())]
        if items:
            given.setdefault(position, []).extend(items)
    if not handle or not given:
        return None
    parts = [f"q{position}={','.join(given[position])}" for position in sorted(given)]
    return f"{handle} {'; '.join(parts)}"


# The interaction a Workspace add-on's event carries, by the key of `chat`
# that holds it, and the Chat app event type it is handled as.
_ADD_ON_PAYLOADS = (
    ("messagePayload", "MESSAGE"),
    ("addedToSpacePayload", "ADDED_TO_SPACE"),
    ("removedFromSpacePayload", "REMOVED_FROM_SPACE"),
    ("buttonClickedPayload", "CARD_CLICKED"),
    ("appCommandPayload", "APP_COMMAND"),
)


def chat_app_event(payload: dict[str, Any]) -> dict[str, Any]:
    """An interaction event in the shape a Chat app is sent, whichever of
    Google's two formats it arrived in.

    A Chat app built as a Workspace add-on, which is how the Configuration
    page creates one unless a box is cleared, is sent the same interactions
    wrapped: who acted under `chat.user`, the interaction under one of
    `chat`'s payload keys, and a pressed button's parameters and the card's
    inputs under `commonEventObject`. An event already in the Chat app's
    shape is returned as it is, and so is a wrapped one whose interaction
    is none of these, which is then handled as an event of no known type.

    A slash command arrives wrapped as an app command that carries the typed
    message, and is handled as that message, as the Chat app's own format
    delivers it.
    """
    chat = payload.get("chat")
    if not isinstance(chat, dict) or "type" in payload:
        return payload
    for key, event_type in _ADD_ON_PAYLOADS:
        if isinstance(chat.get(key), dict):
            body: dict[str, Any] = chat[key]
            break
    else:
        return payload
    common = payload.get("commonEventObject")
    common = common if isinstance(common, dict) else {}
    event: dict[str, Any] = {
        "type": event_type,
        "user": chat.get("user") or {},
        "space": body.get("space") or chat.get("space") or {},
    }
    if chat.get("eventTime"):
        event["eventTime"] = chat["eventTime"]
    message = body.get("message")
    if isinstance(message, dict):
        event["message"] = message
    if event_type == "CARD_CLICKED":
        event["action"] = {
            "actionMethodName": common.get("invokedFunction"),
            "parameters": [
                {"key": key, "value": value}
                for key, value in (common.get("parameters") or {}).items()
            ],
        }
        event["common"] = {"formInputs": common.get("formInputs") or {}}
    elif event_type == "APP_COMMAND":
        metadata = body.get("appCommandMetadata") or {}
        if metadata.get("appCommandType") == "SLASH_COMMAND" and "message" in event:
            event["type"] = "MESSAGE"
            event["message"] = {
                "slashCommand": {"commandId": metadata.get("appCommandId")},
                **event["message"],
            }
        else:
            event["appCommandMetadata"] = metadata
    return event


class InboundConsumer:
    """Consumes and dispatches Google Chat interaction events and Workspace CloudEvents from Pub/Sub."""

    def __init__(
        self,
        project_id: str,
        subscription_id: str,
        client: GoogleChatClient,
        workspace_events_mgr: WorkspaceEventsManager,
        *,
        slash_command_map: dict[str, str] | None = None,
        max_attachment_bytes: int = 20 * 1024 * 1024,
        channel_types: dict[str, ChannelType],
        threads: ThreadsSeen,
    ) -> None:
        self.project_id = project_id
        self.subscription_id = subscription_id
        self.client = client
        self.workspace_events_mgr = workspace_events_mgr
        self.slash_command_map = slash_command_map or {}
        self.max_attachment_bytes = max_attachment_bytes
        # What kind of space each one is, kept by the adapter and filled in
        # here from the events that say and from Google when none does.
        self.channel_types = channel_types
        # Which thread each message sits in and which message started each
        # thread, shared with the adapter and filled in from every message.
        self.threads = threads
        self._space_display_names: dict[str, str] = {}
        # The name Chat shows each person by, by their `users/…` name, and
        # when a person nobody could name may be asked about again.
        self._names: OrderedDict[str, str] = OrderedDict()
        self._name_retry_at: dict[str, float] = {}
        # The words each message was last relayed or reported with, which is
        # what tells an edit from an update that changed nothing a reader sees.
        self._words: OrderedDict[str, str] = OrderedDict()
        # When each message was last edited, as far as has been reported.
        # Pub/Sub promises no order, so an edit older than this one is stale.
        self._edit_times: OrderedDict[str, datetime] = OrderedDict()
        # How many times each event's handler has failed, by claim key.
        self._failed_attempts: OrderedDict[str, int] = OrderedDict()
        # Receipts whose handler failed in this process, which it may run
        # again at once, and receipts handled here whose completion write
        # failed, which it must not run again.
        self._failed_here: OrderedDict[str, bool] = OrderedDict()
        self._handled_unmarked: OrderedDict[str, bool] = OrderedDict()

        # Callbacks registered by adapter
        self.on_message: Callable[[InboundMessage], Awaitable[None]] | None = None
        self.on_command: Callable[[InboundCommand], Awaitable[None]] | None = None
        self.on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]] | None = (
            None
        )
        self.on_user_joined: Callable[[InboundUserJoin], Awaitable[None]] | None = None
        self.on_app_joined: Callable[[InboundAppJoin], Awaitable[None]] | None = None
        self.on_interaction: Callable[[InboundInteraction], Awaitable[None]] | None = (
            None
        )
        self.on_user_left: Callable[[InboundUserLeave], Awaitable[None]] | None = None
        # Called with (space, message name, new words) and (space, message name).
        self.on_message_edited: Callable[[str, str, str], Awaitable[None]] | None = None
        self.on_message_deleted: Callable[[str, str], Awaitable[None]] | None = None
        self.on_space_deleted: Callable[[str], Awaitable[None]] | None = None
        # Called with (space, person's id, their name, thread, words) to say
        # something to one person about what they just did.
        self.on_tell: (
            Callable[[str, str, str, str | None, str], Awaitable[None]] | None
        ) = None

        self._running = False
        self._pull_task: asyncio.Task[None] | None = None
        self._extender_task: asyncio.Task[None] | None = None
        self._inflight_ack_ids: set[str] = set()

        # Deduplication cache: key -> timestamp (used as fallback when no session_factory)
        self._seen_events: dict[str, float] = {}

        # Database event receipt store for horizontal multi-pod deduplication
        self.receipt_store = MessagingEventReceiptStore()
        self.session_factory: async_sessionmaker[AsyncSession] | None = None
        self.tenant_id: str | None = None
        self.bridge_id: str | None = None

    def set_callbacks(
        self,
        *,
        on_message: Callable[[InboundMessage], Awaitable[None]] | None = None,
        on_command: Callable[[InboundCommand], Awaitable[None]] | None = None,
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]] | None = None,
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]] | None = None,
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]] | None = None,
        on_interaction: Callable[[InboundInteraction], Awaitable[None]] | None = None,
        on_user_left: Callable[[InboundUserLeave], Awaitable[None]] | None = None,
        on_message_edited: Callable[[str, str, str], Awaitable[None]] | None = None,
        on_message_deleted: Callable[[str, str], Awaitable[None]] | None = None,
        on_space_deleted: Callable[[str], Awaitable[None]] | None = None,
        on_tell: (
            Callable[[str, str, str, str | None, str], Awaitable[None]] | None
        ) = None,
    ) -> None:
        self.on_message = on_message
        self.on_command = on_command
        self.on_agent_joined = on_agent_joined
        self.on_user_joined = on_user_joined
        self.on_app_joined = on_app_joined
        self.on_interaction = on_interaction
        self.on_user_left = on_user_left
        self.on_message_edited = on_message_edited
        self.on_message_deleted = on_message_deleted
        self.on_space_deleted = on_space_deleted
        self.on_tell = on_tell

    # ── People and spaces ────────────────────────────────────────────────────

    async def _name_of(self, user: dict[str, Any], space_name: str) -> str | None:
        """The name Chat shows a person by, or None when nothing says.

        An event read on a person's behalf, as every Workspace Events payload
        is, often carries only the person's id. Their membership of the space
        carries the name, so it is asked for once and remembered. A lookup
        that fails is warned about and never costs the event it was for.
        """
        user_name = str(user.get("name") or "")
        given = user.get("displayName")
        if given:
            if user_name:
                self._remember(self._names, user_name, str(given), NAMES_REMEMBERED)
            return str(given)
        if not user_name:
            return None
        known = self._names.get(user_name)
        if known:
            return known
        now = time.monotonic()
        if now < self._name_retry_at.get(user_name, 0.0):
            return None
        if len(self._name_retry_at) > NAMES_REMEMBERED:
            self._name_retry_at.clear()
        self._name_retry_at[user_name] = now + NAME_RETRY_SECONDS
        try:
            member = await self.client.get_member(space_name, user_name)
        except Exception as exc:
            logger.warning(
                "Could not read the name of %s from %s, so they are filed "
                "under their id until it can be read: %s",
                user_name,
                space_name,
                exc,
            )
            return None
        found = member.get("member", {}).get("displayName")
        if not found:
            logger.warning(
                "Google Chat gave no name for %s in %s, so they are filed "
                "under their id.",
                user_name,
                space_name,
            )
            return None
        self._remember(self._names, user_name, str(found), NAMES_REMEMBERED)
        return str(found)

    async def _sender_name(self, user: dict[str, Any], space_name: str) -> str:
        """What to file a person under: their name, else their id, which the
        adapter recognises as a stand-in and replaces once a name arrives."""
        return (
            await self._name_of(user, space_name)
            or str(user.get("name") or "")
            or "User"
        )

    @staticmethod
    def _remember[V](
        memory: OrderedDict[str, V], key: str, value: V, limit: int
    ) -> None:
        memory[key] = value
        memory.move_to_end(key)
        while len(memory) > limit:
            memory.popitem(last=False)

    def _learn_space(self, space: dict[str, Any]) -> ChannelType | None:
        """Keep what a space payload says about its kind and its name."""
        name = space.get("name")
        kind = channel_type_of_space(space)
        if name and kind is not None:
            self.channel_types[name] = kind
        if name and space.get("displayName"):
            self._space_display_names[name] = space["displayName"]
        return kind

    async def _channel_type_of(self, space_name: str) -> ChannelType:
        """What kind of space this is, asked of Google once."""
        known = self.channel_types.get(space_name)
        if known is not None:
            return known
        space = await self.client.get_space(space_name)
        kind = self._learn_space(space) or UNSAID_SPACE_TYPE
        self.channel_types[space_name] = kind
        return kind

    async def _kind_of_event_space(
        self, space: dict[str, Any], space_name: str
    ) -> ChannelType:
        """What kind of space an event came from: what the event says, else
        what Google says when asked. A lookup that fails is warned about and
        never costs the event, which is then filed as coming from a space only
        its members see, and asked about again next time."""
        kind = self._learn_space(space)
        if kind is not None:
            return kind
        try:
            return await self._channel_type_of(space_name)
        except Exception as exc:
            logger.warning(
                "Could not read what kind of space %s is, so what happened "
                "there is filed as in a private space: %s",
                space_name,
                exc,
            )
            return UNSAID_SPACE_TYPE

    async def person_name(self, user_name: str, space_name: str) -> str | None:
        """The name Chat shows `user_name` by in `space_name`, or None when
        nothing says."""
        return await self._name_of({"name": user_name}, space_name)

    def start(self) -> None:
        """Start the background pull loop and ack extension."""
        self._running = True
        self._pull_task = asyncio.create_task(
            self._pull_loop(), name="google-chat-pubsub-pull"
        )
        self._extender_task = asyncio.create_task(
            self._ack_extender_loop(),
            name="google-chat-pubsub-ack-extender",
        )

    async def stop(self) -> None:
        """Stop consumer loop. In-flight uncommitted deliveries are left unacked."""
        self._running = False
        if self._pull_task:
            self._pull_task.cancel()
            try:
                await self._pull_task
            except asyncio.CancelledError:
                pass
            self._pull_task = None

        if self._extender_task:
            self._extender_task.cancel()
            try:
                await self._extender_task
            except asyncio.CancelledError:
                pass
            self._extender_task = None

        self._inflight_ack_ids.clear()

    def _is_duplicate_and_mark(self, dedupe_key: str) -> bool:
        """Check if dedupe_key was already processed; mark it if new."""
        now = time.time()
        # Clean expired entries periodically
        if len(self._seen_events) > 5000:
            expired = [
                k
                for k, ts in self._seen_events.items()
                if now - ts > DEDUPE_TTL_SECONDS
            ]
            for k in expired:
                self._seen_events.pop(k, None)

        if dedupe_key in self._seen_events:
            if now - self._seen_events[dedupe_key] <= DEDUPE_TTL_SECONDS:
                return True

        self._seen_events[dedupe_key] = now
        return False

    async def _claim_event(self, dedupe_key: str) -> tuple[str, str | None]:
        """Whether to handle an event now, and the receipt it is handled under.

        "new" for an event nobody has taken, "retry" for one to handle again,
        "busy" for one another consumer is likely still handling, "unmarked"
        for one handled here whose completion was not written, and "done" for
        one seen all the way through.

        The receipt key carries the bridge id: the receipts' unique index is per
        tenant and platform, and two Google Chat bridges in one tenant can both
        see the same message. Without a database (unit tests) an in-memory set
        stands in. A database error propagates, so the Pub/Sub message is left
        unacked and redelivered.
        """
        if self.session_factory is None or self.tenant_id is None:
            return ("done" if self._is_duplicate_and_mark(dedupe_key) else "new"), None
        if self.bridge_id is None:
            raise RuntimeError(
                "Google Chat consumer has a database but no bridge id to scope its receipts."
            )
        source = f"{self.bridge_id}:{dedupe_key}"
        async with tenant_session(self.session_factory, self.tenant_id) as session:
            receipt = await self.receipt_store.claim(
                session, platform="google_chat", external_event_id=source
            )
            if receipt is not None:
                receipt_id = receipt.id
                await session.commit()
                return "new", receipt_id
            taken = await self.receipt_store.find(
                session, platform="google_chat", external_event_id=source
            )
        if taken is None:
            raise RuntimeError(
                f"The receipt for Google Chat event {dedupe_key} was taken and is "
                "gone before it could be read."
            )
        if taken.handled_at is not None:
            return "done", None
        if taken.id in self._handled_unmarked:
            return "unmarked", taken.id
        if taken.id in self._failed_here:
            return "retry", taken.id
        # Someone else's unfinished claim. A consumer keeps a delivery it is
        # handling out of redelivery, so one that comes round this soon after
        # the claim has an owner still at work, and is left for later. Past
        # that, the owner stopped part way and the event is handled again.
        age = (datetime.now(UTC) - taken.received_at).total_seconds()
        if age < CLAIM_TAKEOVER_SECONDS:
            return "busy", None
        return "retry", taken.id

    async def _mark_handled(self, receipt_id: str | None) -> bool:
        """Write that a claimed event was seen through. False when the write
        failed, so the caller does not treat the event as finished."""
        if not (receipt_id and self.session_factory and self.tenant_id):
            return True
        try:
            async with tenant_session(self.session_factory, self.tenant_id) as session:
                await self.receipt_store.mark_handled(session, receipt_id=receipt_id)
                await session.commit()
        except Exception as exc:
            logger.warning("Failed to mark receipt %s handled: %s", receipt_id, exc)
            return False
        self._handled_unmarked.pop(receipt_id, None)
        self._failed_here.pop(receipt_id, None)
        try:
            async with tenant_session(self.session_factory, self.tenant_id) as session:
                await self.receipt_store.prune(session)
                await session.commit()
        except Exception as exc:
            logger.warning("Failed to prune Google Chat event receipts: %s", exc)
        return True

    async def _handle_claimed(
        self, dedupe_key: str, work: Callable[[], Awaitable[None]]
    ) -> bool:
        """Claim `dedupe_key`, then run `work`. True when the Pub/Sub message
        that carried the event is done with and can be acked.

        Only an event handled all the way through is a duplicate the next time
        it arrives. A handler that fails leaves the claim unfinished and the
        message unacked, so Pub/Sub delivers it again and it is handled again;
        so does a pod that stops part way, once its claim has aged. An event
        handled whose completion could not be written is not handled twice by
        this process: the write alone is tried again. After
        `MAX_HANDLER_ATTEMPTS` failures here the event is given up on, and
        its receipt is marked so that no later delivery runs it.
        """
        state, receipt_id = await self._claim_event(dedupe_key)
        if state == "done":
            logger.debug("Duplicate Google Chat event %s dropped.", dedupe_key)
            return True
        if state == "busy":
            logger.debug(
                "Google Chat event %s is being handled elsewhere; left for redelivery.",
                dedupe_key,
            )
            return False
        if state == "unmarked":
            return await self._mark_handled(receipt_id)
        try:
            await work()
        except Exception:
            attempts = self._failed_attempts.get(dedupe_key, 0) + 1
            self._remember(
                self._failed_attempts, dedupe_key, attempts, FAILING_EVENTS_REMEMBERED
            )
            if receipt_id is not None:
                self._remember(
                    self._failed_here, receipt_id, True, FAILING_EVENTS_REMEMBERED
                )
            if attempts >= MAX_HANDLER_ATTEMPTS:
                logger.error(
                    "Google Chat event %s failed %d times; giving up on it. It "
                    "will not be retried.",
                    dedupe_key,
                    attempts,
                    exc_info=True,
                )
                return await self._mark_handled(receipt_id)
            self._seen_events.pop(dedupe_key, None)
            logger.warning(
                "Google Chat event %s failed (attempt %d of %d); leaving it for "
                "redelivery.",
                dedupe_key,
                attempts,
                MAX_HANDLER_ATTEMPTS,
                exc_info=True,
            )
            return False
        self._failed_attempts.pop(dedupe_key, None)
        if await self._mark_handled(receipt_id):
            return True
        if receipt_id is not None:
            self._remember(
                self._handled_unmarked, receipt_id, True, FAILING_EVENTS_REMEMBERED
            )
        return False

    async def _ack_extender_loop(self) -> None:
        """Periodically extend ack deadline for in-flight slow turn messages."""
        while self._running:
            try:
                await asyncio.sleep(ACK_EXTENSION_INTERVAL)
                ack_ids = list(self._inflight_ack_ids)
                if ack_ids:
                    await self.client.modify_ack_deadline(
                        self.project_id,
                        self.subscription_id,
                        ack_ids,
                        ack_deadline_seconds=ACK_DEADLINE_EXTENSION_SECONDS,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error extending Pub/Sub ack deadlines: %s", exc)

    async def _pull_loop(self) -> None:
        """Background pull loop."""
        while self._running:
            try:
                messages = await self.client.pull_pubsub_messages(
                    self.project_id,
                    self.subscription_id,
                    max_messages=10,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error pulling messages from Pub/Sub: %s", exc)
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    break
                continue

            if not messages:
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    break
                continue

            batch = [m for m in messages if m.get("ackId")]
            batch_ack_ids = [m["ackId"] for m in batch]
            self._inflight_ack_ids.update(batch_ack_ids)
            try:
                await self.client.modify_ack_deadline(
                    self.project_id,
                    self.subscription_id,
                    batch_ack_ids,
                    ack_deadline_seconds=ACK_DEADLINE_EXTENSION_SECONDS,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(
                    "Could not extend the ack deadline of a pulled batch; some "
                    "messages may be redelivered: %s",
                    exc,
                )

            for msg_item in batch:
                ack_id = msg_item["ackId"]
                try:
                    await self._process_single_pubsub_message(
                        ack_id, msg_item.get("message", {})
                    )
                except asyncio.CancelledError:
                    # Inflight uncommitted deliveries remain unacked on shutdown/lease loss
                    raise
                except Exception as exc:
                    logger.error(
                        "Failed processing Pub/Sub message %s: %s", ack_id, exc
                    )
                finally:
                    self._inflight_ack_ids.discard(ack_id)

    async def _process_single_pubsub_message(
        self, ack_id: str, message_data: dict[str, Any]
    ) -> None:
        """Process one Pub/Sub envelope; ack it unless it should be redelivered."""
        raw_b64 = message_data.get("data", "")
        attributes = message_data.get("attributes", {})
        message_id = message_data.get("messageId", "")

        try:
            raw_bytes = base64.b64decode(raw_b64)
            payload = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("the data is not a JSON object")
        except Exception as exc:
            logger.warning(
                "Pub/Sub message data is not valid JSON (%s): %s", message_id, exc
            )
            # Malformed data cannot be processed, ack it so it does not block the queue
            await self.client.acknowledge_pubsub_messages(
                self.project_id, self.subscription_id, [ack_id]
            )
            return

        cloud_event = cloud_event_of(payload, attributes)

        success = False
        try:
            if cloud_event is not None:
                ce_type, ce_id, data = cloud_event
                success = await self._handle_cloud_event(
                    ce_type, ce_id or message_id, data
                )
            else:
                success = await self._handle_interaction_event(payload, message_id)
        except Exception as exc:
            logger.error("Error dispatching Pub/Sub event: %s", exc, exc_info=True)
            success = False

        if success:
            await self.client.acknowledge_pubsub_messages(
                self.project_id, self.subscription_id, [ack_id]
            )

    # ── Chat App Interaction Events ──────────────────────────────────────────────

    async def _handle_interaction_event(
        self, payload: dict[str, Any], event_id: str
    ) -> bool:
        payload = chat_app_event(payload)
        event_type = payload.get("type")
        space = payload.get("space", {})
        space_name = space.get("name", "")
        if not space_name:
            return True

        space_display_name = space.get("displayName")

        if event_type == "REMOVED_FROM_SPACE":
            logger.info("Chat app removed from space: %s", space_name)
            return True

        if event_type == "CARD_CLICKED":
            self._learn_space(space)
            return await self._handle_card_clicked(payload, space_name, event_id)

        channel_type = await self._kind_of_event_space(space, space_name)

        if event_type == "ADDED_TO_SPACE":
            return await self._handle_claimed(
                f"added:{event_id}",
                lambda: self._app_added(
                    space_name,
                    channel_type,
                    space_display_name,
                    payload.get("user", {}).get("name") or None,
                ),
            )

        if event_type == "MESSAGE":
            return await self._handle_chat_message_event(
                payload,
                space_name,
                channel_type,
                space_display_name,
                event_id,
            )

        # A quick command, picked from the app's menu with nothing typed.
        if event_type == "APP_COMMAND" or "appCommandMetadata" in payload:
            return await self._handle_claimed(
                f"command:{event_id}",
                lambda: self._dispatch_quick_command(
                    payload, space_name, channel_type, space_display_name
                ),
            )

        logger.debug("Unhandled interaction event type: %s", event_type)
        return True

    async def _app_added(
        self,
        space_name: str,
        channel_type: ChannelType,
        space_display_name: str | None,
        added_by: str | None,
    ) -> None:
        logger.info("Chat app added to space: %s (%s)", space_name, space_display_name)
        # Without its Workspace Events subscription a space delivers only what
        # mentions the app.
        await self.workspace_events_mgr.ensure_space_subscription(space_name)
        if self.on_app_joined:
            await self.on_app_joined(
                InboundAppJoin(
                    channel_id=space_name,
                    channel_type=channel_type,
                    channel_name=space_display_name,
                    added_by_external_user_id=added_by,
                )
            )

    async def _handle_card_clicked(
        self, payload: dict[str, Any], space_name: str, event_id: str
    ) -> bool:
        """Hand a button press to core.

        Core decides what the press means and whether it counts, and redraws
        the card through `update_rich` when it does. Nothing is settled here:
        a refused press, or the turn's Stop button, must leave the card as it
        is. The claim is on the Pub/Sub message, so only a redelivery of the
        same press is dropped.
        """
        logger.info(
            "Google Chat card press in %s on %s by %s",
            space_name,
            payload.get("message", {}).get("name"),
            payload.get("user", {}).get("name"),
        )
        action = payload.get("action", {})
        params = {p.get("key"): p.get("value") for p in action.get("parameters", [])}

        token = params.get("token") or ""
        action_id = params.get("action_id") or ""
        user = payload.get("user", {})

        if not action_id or not token:
            logger.warning("CARD_CLICKED event missing action_id or token: %r", params)
            return True
        if action_id == FORM_ACTION:
            return await self._handle_claimed(
                f"click:{event_id}",
                lambda: self._hand_in_form(
                    payload, space_name, str(params.get("handle") or ""), event_id
                ),
            )
        if self.on_interaction is None:
            logger.warning(
                "A press on a Switch card in %s has nowhere to go: this bridge "
                "handles no interactions.",
                space_name,
            )
            return True
        on_interaction = self.on_interaction
        display_name = await self._sender_name(user, space_name)
        interaction = InboundInteraction(
            channel_id=space_name,
            sender_id=user.get("name", ""),
            sender_name=display_name,
            sender_display_name=display_name,
            action_id=action_id,
            value=token,
            picked=(
                _input_values(payload, options_input(1))
                if action_id == PICKS_ACTION
                else []
            ),
            message_ref=payload.get("message", {}).get("name"),
        )
        return await self._handle_claimed(
            f"click:{event_id}", lambda: on_interaction(interaction)
        )

    async def _hand_in_form(
        self, payload: dict[str, Any], space_name: str, handle: str, event_id: str
    ) -> None:
        """Hand a card's submitted inputs to core as the answer typed in words.

        Core takes a press for one option or one list of ticks. A written
        answer, or answers to several questions, it reads only from a message
        in its own grammar (`A3 q1=2; q2="use staging"`), so the inputs are
        written out that way and handed on as a message from whoever pressed
        Submit, in the card's thread. Core checks it like any typed answer and
        tells the person when it does not land. Inputs that come to no answer
        core could read are never sent on as chat: the person is told instead.
        """
        user = payload.get("user", {})
        card = payload.get("message", {})
        card_name = str(card.get("name") or "")
        self.threads.note(card)
        thread_root = self.threads.root_of(self.threads.thread_of(card_name))
        sender_name = await self._sender_name(user, space_name)
        answer = typed_answer(handle, payload)
        if answer is None or parse_text_answer(answer) is None:
            reason = (
                "nothing was filled in"
                if answer is None
                else "it is too long to send from the card, so reply in the "
                "thread instead"
            )
            if self.on_tell:
                await self.on_tell(
                    space_name,
                    str(user.get("name") or ""),
                    sender_name,
                    thread_root or card_name or None,
                    Refused(reason=reason, handle=handle or None).told(),
                )
            return
        if self.on_message:
            await self.on_message(
                InboundMessage(
                    channel_id=space_name,
                    channel_type=await self._kind_of_event_space(
                        payload.get("space", {}), space_name
                    ),
                    sender_id=user.get("name", ""),
                    sender_name=sender_name,
                    content=answer,
                    # No Chat message carries a submitted card, so the answer
                    # is filed under a name of its own beside the card's.
                    message_ref=f"{card_name}-answer-{event_id}",
                    root_id=thread_root,
                    channel_name=self._space_display_names.get(space_name),
                )
            )

    def _command_name(self, command_id: object, typed: object = None) -> str:
        """The Switch command a Chat command id runs.

        Chat identifies a command by the number it was registered under. The
        connection's `slash_command_map` says which command that is; without an
        entry, the name the person typed is used, since the setup guide has the
        commands registered under their Switch names.
        """
        key = str(command_id or "")
        name = self.slash_command_map.get(key) or str(typed or "") or f"command_{key}"
        return name.lstrip("/")

    async def _dispatch_quick_command(
        self,
        payload: dict[str, Any],
        space_name: str,
        channel_type: ChannelType,
        channel_name: str | None,
    ) -> None:
        metadata = payload.get("appCommandMetadata") or {}
        user = payload.get("user", {})
        if self.on_command:
            await self.on_command(
                InboundCommand(
                    channel_id=space_name,
                    channel_type=channel_type,
                    sender_id=user.get("name", ""),
                    sender_name=await self._sender_name(user, space_name),
                    command=self._command_name(metadata.get("appCommandId")),
                    args="",
                    channel_name=channel_name,
                )
            )

    async def _handle_chat_message_event(
        self,
        payload: dict[str, Any],
        space_name: str,
        channel_type: ChannelType,
        space_display_name: str | None,
        event_id: str,
    ) -> bool:
        message = payload.get("message", {})
        message_name = message.get("name", "")
        if not message_name:
            return True
        # Keyed by message name, shared with `message.v1.created`: an @mention
        # arrives both ways, and whichever is claimed first is the one handled.
        return await self._handle_claimed(
            message_name,
            lambda: self._dispatch_message(
                message, space_name, channel_type, space_display_name
            ),
        )

    async def _dispatch_message(
        self,
        message: dict[str, Any],
        space_name: str,
        channel_type: ChannelType,
        space_display_name: str | None,
    ) -> None:
        """Turn a Chat API message into a command or an inbound message.

        Both the interaction path and the Workspace Events path come through
        here, so a message is read the same way whichever delivery wins.
        """
        message_name = message.get("name", "")
        sender = message.get("sender", {})
        if is_app_user(sender):
            return

        sender_name = await self._sender_name(sender, space_name)
        raw_text = message.get("text", "")
        annotations = message.get("annotations", [])
        self.threads.note(message)
        root_id = self.threads.reply_root(message)

        # A slash command is a message like any other on the wire, marked by
        # `slashCommand`. It runs the command; it is not something said to the
        # room's agents. Chat shows it to whoever ran it and nobody else, and
        # a reply under it starts a thread of its own, so it carries no
        # `message_ref` to thread under and names its sender to answer alone.
        slash = message.get("slashCommand")
        if slash:
            typed = (slash_command_annotation(annotations) or {}).get(
                "slashCommand", {}
            )
            if self.on_command:
                await self.on_command(
                    InboundCommand(
                        channel_id=space_name,
                        channel_type=channel_type,
                        sender_id=sender.get("name", ""),
                        sender_name=sender_name,
                        command=self._command_name(
                            slash.get("commandId"), typed.get("commandName")
                        ),
                        args=slash_command_args(
                            raw_text, message.get("argumentText"), annotations
                        ),
                        root_id=root_id,
                        channel_name=space_display_name,
                        reply_ref=sender.get("name") or None,
                    )
                )
            return

        self_mentioned = bool(bot_mention_annotations(annotations))
        clean_text = strip_bot_mention(
            raw_text, message.get("argumentText"), annotations
        )

        if clean_text.startswith("!"):
            parts = clean_text[1:].split(maxsplit=1)
            if self.on_command and parts:
                await self.on_command(
                    InboundCommand(
                        channel_id=space_name,
                        channel_type=channel_type,
                        sender_id=sender.get("name", ""),
                        sender_name=sender_name,
                        command=parts[0],
                        args=parts[1] if len(parts) > 1 else "",
                        message_ref=message_name,
                        root_id=root_id,
                        channel_name=space_display_name,
                    )
                )
            return

        self._remember(self._words, message_name, clean_text, WORDS_REMEMBERED)
        inbound_attachments: list[Attachment] = []
        attachment_failures: list[AttachmentFailure] = []

        for att in message.get("attachment", []):
            content_name = att.get("contentName", "attachment")
            content_type = att.get("contentType", "application/octet-stream")

            data_ref = att.get("attachmentDataRef", {})
            drive_ref = att.get("driveDataRef", {})

            if data_ref.get("resourceName"):
                try:
                    file_bytes = await self.client.download_media(
                        data_ref["resourceName"],
                        max_bytes=self.max_attachment_bytes,
                    )
                    inbound_attachments.append(
                        Attachment(
                            filename=content_name,
                            mimetype=content_type,
                            data=file_bytes,
                        )
                    )
                except ValueError as val_err:
                    attachment_failures.append(
                        AttachmentFailure(filename=content_name, reason=str(val_err))
                    )
                except Exception as exc:
                    attachment_failures.append(
                        AttachmentFailure(
                            filename=content_name,
                            reason=f"Download failed: {exc}",
                        )
                    )
            elif drive_ref.get("driveFileId"):
                drive_id = drive_ref["driveFileId"]
                drive_link = f"https://drive.google.com/open?id={drive_id}"
                clean_text += (
                    f"\n[Google Drive attachment: {content_name} (<{drive_link}>)]"
                )

        if self.on_message:
            await self.on_message(
                InboundMessage(
                    channel_id=space_name,
                    channel_type=channel_type,
                    sender_id=sender.get("name", ""),
                    sender_name=sender_name,
                    content=clean_text,
                    message_ref=message_name,
                    root_id=root_id,
                    channel_name=space_display_name,
                    attachments=inbound_attachments,
                    attachment_failures=attachment_failures,
                    self_mention_token="bot" if self_mentioned else None,
                )
            )

    # ── Google Workspace Events (CloudEvents) ────────────────────────────────────

    async def _handle_cloud_event(
        self, ce_type: str, ce_id: str, data: dict[str, Any]
    ) -> bool:
        """Hand a Workspace Events CloudEvent to what handles its type.

        Google delivers one event per change, or several changes of one kind
        together as a batch (`message.v1.batchCreated`, whose data lists them
        under `messages`). Each change in a batch is handled as the single
        event would be, and claimed on its own, so a batch delivered again
        repeats none of them. False, leaving the Pub/Sub message unacked, when
        any change in it has to be delivered again.
        """
        resource, _, action = ce_type.removeprefix(_CHAT_EVENT_PREFIX).partition(".v1.")
        batch = action.startswith("batch")
        if batch:
            action = action.removeprefix("batch").lower()
        handler = {
            ("message", "created"): self._handle_workspace_message_created,
            ("message", "updated"): self._handle_workspace_message_updated,
            ("message", "deleted"): self._handle_workspace_message_deleted,
            ("membership", "created"): self._handle_workspace_membership_created,
            ("membership", "deleted"): self._handle_workspace_membership_deleted,
            ("space", "deleted"): self._handle_workspace_space_deleted,
        }.get((resource, action))
        if not ce_type.startswith(_CHAT_EVENT_PREFIX) or handler is None:
            logger.debug("Unhandled Workspace CloudEvent: %s", ce_type)
            return True

        if not batch:
            return await handler(data, f"ce:{ce_id}")
        handled = True
        for index, item in enumerate(data.get(f"{resource}s", [])):
            if not await handler(item, f"ce:{ce_id}:{index}"):
                handled = False
        return handled

    async def _handle_workspace_message_created(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        """Relay a new message, claimed by its name and not by `event_key`:
        a message that mentions the app arrives as an interaction event too."""
        message = data.get("message", {})
        message_name = message.get("name", "")

        # A resource-name-only notification carries no message body.
        if not message.get("text") and message_name:
            try:
                message = await self.client.get_message(message_name)
            except Exception as exc:
                logger.warning(
                    "Failed to fetch message for CloudEvent (%s), leaving it for "
                    "redelivery: %s",
                    message_name,
                    exc,
                )
                return False

        if not message_name:
            message_name = message.get("name", "")
        if not message_name:
            return True

        space = data.get("space") or message.get("space") or {}
        space_name = space.get("name")
        if not space_name and "/" in message_name:
            space_name = "/".join(message_name.split("/")[:2])
        if not space_name:
            return True

        resolved_type = await self._kind_of_event_space(space, space_name)
        space_display_name = space.get("displayName") or self._space_display_names.get(
            space_name
        )

        return await self._handle_claimed(
            message_name,
            lambda: self._dispatch_message(
                message, space_name, resolved_type, space_display_name
            ),
        )

    async def _handle_workspace_message_updated(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        message = data.get("message", {})
        message_name = message.get("name", "")
        if not message_name:
            return True
        # A resource-name-only notification carries no message body.
        if not message.get("sender"):
            try:
                message = await self.client.get_message(message_name)
            except Exception as exc:
                logger.warning(
                    "Failed to fetch the edited message %s, leaving it for "
                    "redelivery: %s",
                    message_name,
                    exc,
                )
                return False
        return await self._handle_claimed(
            event_key, lambda: self._report_edit(message_name, message)
        )

    async def _report_edit(self, message_name: str, message: dict[str, Any]) -> None:
        """Report an update that changed a person's words, and no other.

        Chat updates a message when a link preview arrives or a card is
        redrawn too. Only an edit by a person sets `lastUpdateTime`, and the
        words are compared with the ones last relayed where those are still
        remembered. Pub/Sub may deliver two edits in either order, so one no
        newer than the last reported is dropped. What was reported is kept in
        memory only: it is forgotten on a restart.
        """
        if is_app_user(message.get("sender", {})) or message.get("slashCommand"):
            return
        if not message.get("lastUpdateTime") or "text" not in message:
            return
        edited_at = _update_time(message)
        newest = self._edit_times.get(message_name)
        if edited_at is not None and newest is not None and edited_at <= newest:
            logger.info(
                "An edit of %s made at %s arrived after a newer one; dropped.",
                message_name,
                message["lastUpdateTime"],
            )
            return
        content = strip_bot_mention(
            message["text"], message.get("argumentText"), message.get("annotations", [])
        )
        space_name = space_of_message(message_name)
        if space_name is None:
            return
        if self._words.get(message_name) != content and self.on_message_edited:
            await self.on_message_edited(space_name, message_name, content)
        self._remember(self._words, message_name, content, WORDS_REMEMBERED)
        if edited_at is not None:
            self._remember(self._edit_times, message_name, edited_at, WORDS_REMEMBERED)

    async def _handle_workspace_message_deleted(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        message_name = data.get("message", {}).get("name", "")
        space_name = space_of_message(message_name)
        if space_name is None:
            return True
        return await self._handle_claimed(
            event_key, lambda: self._report_deleted(space_name, message_name)
        )

    async def _report_deleted(self, space_name: str, message_name: str) -> None:
        self._words.pop(message_name, None)
        self._edit_times.pop(message_name, None)
        if self.on_message_deleted:
            await self.on_message_deleted(space_name, message_name)

    @staticmethod
    def _membership_of(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """The space and the member a membership event is about.

        A membership is named `spaces/S/members/M`, where `M` is the id in
        the member's `users/M`, so an event that carries only the name still
        says both.
        """
        membership = data.get("membership", {})
        member = dict(membership.get("member") or {})
        parts = str(membership.get("name") or "").split("/")
        if len(parts) == 4 and parts[0] == "spaces" and parts[2] == "members":
            member.setdefault("name", f"users/{parts[3]}")
            return f"spaces/{parts[1]}", member
        return data.get("space", {}).get("name", ""), member

    async def _handle_workspace_membership_created(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        space_name, member = self._membership_of(data)
        if not space_name or not member.get("name"):
            return True
        return await self._handle_claimed(
            event_key, lambda: self._report_joined(space_name, member)
        )

    async def _report_joined(self, space_name: str, member: dict[str, Any]) -> None:
        """Report the Switch app or a person joining. Another app joining is
        nobody the room needs to know."""
        try:
            channel_type = await self._channel_type_of(space_name)
        except Exception as exc:
            logger.warning(
                "Could not read what kind of space %s is, so a join there is "
                "reported as one to a private space: %s",
                space_name,
                exc,
            )
            channel_type = UNSAID_SPACE_TYPE
        channel_name = self._space_display_names.get(space_name)
        if member.get("name") == "users/app":
            if self.on_app_joined:
                await self.on_app_joined(
                    InboundAppJoin(
                        channel_id=space_name,
                        channel_type=channel_type,
                        channel_name=channel_name,
                    )
                )
        elif is_app_user(member):
            return
        elif self.on_user_joined:
            await self.on_user_joined(
                InboundUserJoin(
                    channel_id=space_name,
                    channel_type=channel_type,
                    external_user_id=member["name"],
                    external_username=await self._sender_name(member, space_name),
                    channel_name=channel_name,
                )
            )

    async def _handle_workspace_membership_deleted(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        space_name, member = self._membership_of(data)
        if not space_name or not member.get("name") or is_app_user(member):
            return True
        return await self._handle_claimed(
            event_key, lambda: self._report_left(space_name, member)
        )

    async def _report_left(self, space_name: str, member: dict[str, Any]) -> None:
        """Report a person leaving, under the name they were last seen with:
        a space no longer names someone who has left it."""
        if self.on_user_left:
            await self.on_user_left(
                InboundUserLeave(
                    channel_id=space_name,
                    external_user_id=member["name"],
                    external_username=member.get("displayName")
                    or self._names.get(member["name"]),
                )
            )

    async def _handle_workspace_space_deleted(
        self, data: dict[str, Any], event_key: str
    ) -> bool:
        space_name = data.get("space", {}).get("name", "")
        if not space_name:
            return True
        return await self._handle_claimed(
            event_key, lambda: self._report_space_deleted(space_name)
        )

    async def _report_space_deleted(self, space_name: str) -> None:
        self.workspace_events_mgr.forget_space(space_name)
        self.channel_types.pop(space_name, None)
        self._space_display_names.pop(space_name, None)
        if self.on_space_deleted:
            await self.on_space_deleted(space_name)
