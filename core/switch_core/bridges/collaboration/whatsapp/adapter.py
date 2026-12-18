from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import mimetypes
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, TypeVar
from urllib.parse import urlsplit

import httpx
from pydantic import (
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from switch_core.bridges.collaboration.adapter import (
    UNSENT_HTTPX_ERRORS,
    ActivityMark,
    ActivityMarkRefused,
    AgentIdentity,
    CardRejectedError,
    ChannelNotBindable,
    MessagePartlySent,
    PlatformAdapter,
    PrivateNoticeRefused,
    RefusalKind,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.agent_marks import agent_marker
from switch_core.bridges.collaboration.inbound_files import too_large
from switch_core.bridges.collaboration.install import (
    InboundWebhook,
    WebhookAuthenticityError,
    WebhookPayloadError,
    WebhookRequest,
)
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeErrorKind,
    BridgeOperationError,
    ChannelMembers,
    ChannelType,
    CreatedChannel,
    DirectMessageUnavailable,
    DirectPrompt,
    FailureReason,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundInteraction,
    InboundJoinRequest,
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
    KnownUserLabel,
    PendingFile,
    PrivateNoticeDelivery,
    RetireOutcome,
)
from switch_core.bridges.collaboration.session.renderers import (
    Control,
    Drawn,
    Markup,
    numbered_label,
    offered_controls,
    option_press_id,
    parse_option_press_id,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    render_request,
    turn_status,
)
from switch_core.bridges.collaboration.whatsapp.chunking import (
    MAX_CAPTION,
    MAX_MESSAGE,
    chunk_message,
)
from switch_core.bridges.collaboration.whatsapp.client import (
    WhatsAppGraphClient,
    WhatsAppGraphError,
)
from switch_core.bridges.collaboration.whatsapp.errors import (
    LEGACY_CHAT,
    TOKEN_CODES,
    FailureKind,
    SendFailure,
    WhatsAppRefused,
    WhatsAppStillBusy,
    delivery_failure_reason,
    first_error_reason,
    group_failure_reason,
    send_failure,
)
from switch_core.bridges.collaboration.whatsapp.formatting import (
    to_markdown,
    to_whatsapp,
)
from switch_core.bridges.collaboration.whatsapp.interactive import (
    MAX_BODY,
    MAX_ROWS,
    Choice,
    choices_message,
    link_message,
    tapped,
    title_limit,
)
from switch_core.bridges.collaboration.whatsapp.memory import PhoneBook, remember
from switch_core.outbound import OutboundPolicy
from switch_core.room_wide_mention import (
    CODE_AND_URLS,
    defuse_mass_mention_words_in_prose,
)
from switch_core.ui_spec import (
    UI_POSITION_PREFIX,
    UISpec,
    button_press_id,
    card_buttons,
    card_link_buttons,
    parse_button_press_id,
    to_text,
)

if TYPE_CHECKING:
    from switch_core.bridges.collaboration.whatsapp.shared_app import (
        WhatsAppSharedApp,
    )

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "x-hub-signature-256"

_T = TypeVar("_T")

#: How long one send waits out a short throttle or WhatsApp's own outage, in
#: all, before it is handed back to be sent later (`WhatsAppStillBusy`). Long
#: enough for a burst to pass, short enough not to hold the room's other
#: messages behind it for long.
_SEND_WAIT = 30.0
_FIRST_RETRY_DELAY = 1.0
_MAX_RETRY_DELAY = 15.0
#: How long a message handed back waits before it is sent again: a rate limit
#: on the whole account is measured in minutes, a throttle or an outage that
#: outlasted `_SEND_WAIT` in less.
_SEND_AGAIN_AFTER: Mapping[FailureKind, float] = {
    "defer": 60.0,
    "wait": 30.0,
    "outage": 30.0,
}
#: How many split messages' later parts are kept for the bridge to map
#: (`take_further_refs`), and how many sends no room message stands for are
#: remembered (`_remember_unrelayed`). Bounded, since a ref nobody asks about
#: is never taken.
_REFS_KEPT = 256
#: How many people's names and phone numbers are kept: those heard from most
#: recently. Bounded, since anyone may write to the number.
_PEOPLE_KEPT = 10_000

# The tap being handled, while it is: a link prompt is answered with a reply
# in the chat it was tapped in, and `settle_direct_prompt` is given only the
# prompt's id.
_PRESS: ContextVar[InboundInteraction | None] = ContextVar(
    "switch_whatsapp_press", default=None
)
# What the button that opens a list says, on a request card and a link prompt.
_CARD_OPENER = "Choose an answer"
_PROMPT_OPENER = "Choose your number"
# Said when WhatsApp Web delivers a tap on one of Switch's buttons with
# nothing in it, which it is known to do, ahead of what to type instead.
_EMPTY_TAP = "WhatsApp didn't pass on what you tapped."

# The Cloud API's media limits, by the message type a file is sent as. A type
# WhatsApp does not play inline is sent as a document, which carries any file.
_IMAGE_TYPES = frozenset({"image/jpeg", "image/png"})
_AUDIO_TYPES = frozenset(
    {"audio/aac", "audio/amr", "audio/mpeg", "audio/mp4", "audio/ogg"}
)
_VIDEO_TYPES = frozenset({"video/mp4", "video/3gpp"})
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MAX_VIDEO_BYTES = 16 * 1024 * 1024
MAX_DOCUMENT_BYTES = 100 * 1024 * 1024

_MEDIA_TYPES = ("image", "video", "audio", "document", "sticker")

# Marks the message an agent is working on, as Slack and Telegram do.
_WORKING_REACTION = "\U0001f440"

# A business-scoped user id: the country code, a dot, then letters or digits.
_USER_ID = re.compile(r"[A-Z]{2}\.\w+")

# A command: `!`, a name starting with a letter, and its arguments. Anything
# else that starts with `!` (`!!!`, `! look`) is an ordinary message.
_COMMAND = re.compile(r"^!([A-Za-z][\w-]*)(?:\s+(.*))?$", re.DOTALL)

# Stands in for a star in an agent's name, which would end its bold early.
_ASTERISK_OPERATOR = "\u2217"

#: The id a room's WhatsApp group goes by while WhatsApp is making it: this,
#: then the id of the request. The group's own id arrives in a webhook once it
#: is made, and the room moves onto it (`_group_made`).
PENDING_GROUP_PREFIX = "wa-pending:"
#: How many people a WhatsApp group holds, the business not counted.
GROUP_SIZE = 8
#: The webhook fields groups need the Meta app subscribed to.
GROUP_FIELDS = frozenset(
    {
        "group_lifecycle_update",
        "group_participants_update",
        "group_settings_update",
        "group_status_update",
    }
)
#: The Official Business Account status WhatsApp's Groups API needs.
GROUPS_ELIGIBLE = "APPROVED"
#: How often the process holding the bridge asks again whether the number may
#: make groups, and lines up the groups' rooms, which also lapses invitations
#: left unused.
_GROUPS_RECHECK_SECONDS = 3600.0
#: How soon a round that failed is tried again, doubling each time up to
#: `_GROUPS_RECHECK_SECONDS`: an answer WhatsApp did not give at start is
#: what makes a room on this number wait.
_GROUPS_RETRY_SECONDS = 60.0
#: How long a group WhatsApp has made waits for its room to be found on the
#: request's id: the room is bound to it as soon as the call that asked for
#: the group returns, which can be after WhatsApp's webhook arrives.
_GROUP_ROOM_WAIT = 120.0
_GROUP_ROOM_STEP = 2.0
#: What a group's removal of someone Switch asked for is put down to in the
#: room's history, on a process that did not ask: only Switch can remove
#: anyone from a group the business made.
_GROUP_REMOVER = "Switch"

_GROUPS_UNCHECKED = (
    "Switch hasn't yet asked WhatsApp whether this number may make groups; it "
    "asks when the connection starts. Try again in a minute."
)


class InviteNotSent(Exception):
    """WhatsApp did not take a group's invite for one person."""


def is_group(channel_id: str) -> bool:
    """Whether a WhatsApp channel id names a group: neither a person's
    business-scoped id (`US.1234…`), nor a phone number from an earlier
    release, nor a group still being made."""
    return (
        "." not in channel_id
        and not channel_id.isdigit()
        and not channel_id.startswith(PENDING_GROUP_PREFIX)
    )


def is_pending_group(channel_id: str) -> bool:
    return channel_id.startswith(PENDING_GROUP_PREFIX)


def groups_blocker(oba_status: object) -> str | None:
    """Why a number cannot make WhatsApp groups, from its Official Business
    Account status; None when it can."""
    if oba_status == GROUPS_ELIGIBLE:
        return None
    if oba_status is None:
        return _GROUPS_UNCHECKED
    return (
        "WhatsApp only lets a number with its blue tick (an Official Business "
        "Account) make groups, and WhatsApp says this number's request is "
        f"{str(oba_status).replace('_', ' ').lower()}. Request the blue tick "
        "in WhatsApp Manager; Switch notices within the hour once it is "
        "approved."
    )


# Where Graph's media URLs point. The access token goes with a download, so it
# is sent nowhere else.
_MEDIA_HOST_DOMAIN = "fbsbx.com"


def _media_kind(mimetype: str) -> tuple[str, int]:
    """The message type a file goes out as, and WhatsApp's size limit for it."""
    if mimetype in _IMAGE_TYPES:
        return "image", MAX_IMAGE_BYTES
    if mimetype in _AUDIO_TYPES:
        return "audio", MAX_AUDIO_BYTES
    if mimetype in _VIDEO_TYPES:
        return "video", MAX_VIDEO_BYTES
    return "document", MAX_DOCUMENT_BYTES


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def sign(app_secret: str, body: bytes) -> str:
    """What Meta puts in `SIGNATURE_HEADER` for a webhook body."""
    digest = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class _WhatsAppMarkup(Markup):
    """WhatsApp's spelling of the marks a card makes: one star for bold, and a
    code span that cannot be fenced longer, so a literal holding a backtick
    goes out as plain text."""

    def bold(self, text: str) -> str:
        return f"*{text}*"

    def code(self, text: str) -> str:
        return text if "`" in text else f"`{text}`"


WHATSAPP_MARKUP = _WhatsAppMarkup()


#: What the registration form asks for. It only ever creates a connection on
#: the operator's own Meta app, so it asks for all five; the model lets the
#: app's three be absent, because a connection to the official app carries
#: none (the app is the deployment's) and the validator below decides.
_FORM_REQUIRED = (
    "access_token",
    "app_id",
    "phone_number_id",
    "app_secret",
    "verify_token",
)


class WhatsAppConnectionConfig(BridgeConnectionConfig):
    model_config = ConfigDict(json_schema_extra={"required": list(_FORM_REQUIRED)})

    access_token: str = Field(
        title="Access token",
        description=(
            "A permanent token for a system user of your Meta business, with "
            "the whatsapp_business_messaging and whatsapp_business_management "
            "permissions. Business settings → Users → System users: add an "
            "Admin system user, assign it the app, then Generate token with "
            "expiry Never. The temporary token on the app's API Setup page "
            "also works, but expires within hours."
        ),
    )
    app_id: str | None = Field(
        default=None,
        title="App ID",
        description=(
            "The numeric ID of your Meta app. App dashboard → App settings → "
            "Basic → App ID."
        ),
    )
    phone_number_id: str = Field(
        title="Phone number ID",
        description=(
            "The numeric ID of the business phone number, not the number "
            "itself. App dashboard → Use cases → Connect with customers "
            "through WhatsApp → Customize → API Setup, under the 'From' "
            "number."
        ),
    )
    app_secret: str | None = Field(
        default=None,
        title="App secret",
        description=(
            "Meta signs every webhook with it, and Switch refuses a webhook "
            "that is not signed with it. App dashboard → App settings → Basic "
            "→ App secret."
        ),
    )
    verify_token: str | None = Field(
        default=None,
        title="Verify token",
        description=(
            "Any string you choose. Enter the same string as the Verify token "
            "in the webhook settings of the app's WhatsApp use case "
            "(Customize → Configuration); Meta sends it back when it checks "
            "the webhook address."
        ),
    )
    #: Which Meta app the number is connected through. `own_app` is the
    #: operator's own, whose id, secret and verify token are above, and whose
    #: webhook is this connection's own address. `shared` is Switch's official
    #: app, connected through Meta's Embedded Signup: its id and secret are
    #: the deployment's (`WhatsAppSharedApp`), and its webhook is the one
    #: address every connection to it shares. Hidden from the form, which only
    #: creates the first; the install flow writes the second.
    event_delivery: SkipJsonSchema[Literal["own_app", "shared"]] = "own_app"
    #: The WhatsApp Business account the number is in, on a connection to the
    #: official app: the install is the account's, and its events are routed
    #: by it.
    waba_id: SkipJsonSchema[str | None] = None
    #: The two-step verification PIN Switch registered the number with, which
    #: registering it again needs. Only on a connection to the official app
    #: whose number Switch registered; one already registered keeps the PIN
    #: its business set.
    two_step_pin: SkipJsonSchema[str | None] = None

    group_invite_template: str | None = Field(
        default=None,
        title="Group invite template",
        description=(
            "Optional. The name you gave WhatsApp's group invite template when "
            "you added it from the Template Library (Group invite link → Group "
            "invite upon request), unchanged. Switch sends it to someone added "
            "to a group room who hasn't written to the number in the last 24 "
            "hours; without it, the room is given the invite link to pass on."
        ),
    )
    group_invite_template_language: str = Field(
        default="en",
        title="Group invite template language",
        description="The language code of that template, such as en or en_US.",
    )
    # Learned from Graph by the process holding the bridge
    # (`_check_groups_eligibility`), never typed.
    groups_eligibility: SkipJsonSchema[str | None] = None

    @field_validator(
        "access_token", "app_id", "phone_number_id", "app_secret", "verify_token"
    )
    @classmethod
    def _not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{info.field_name} is empty.")
        return stripped

    @field_validator("phone_number_id")
    @classmethod
    def _numeric_id(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError(
                "phone_number_id is the numeric ID shown under the 'From' "
                "number on the app's WhatsApp API Setup page, not the phone "
                "number itself."
            )
        return value

    @field_validator("app_id")
    @classmethod
    def _numeric_app_id(cls, value: str | None) -> str | None:
        if value is not None and not value.isdigit():
            raise ValueError(
                "app_id is the numeric App ID on the app's App settings → Basic page."
            )
        return value

    @model_validator(mode="after")
    def _app_matches_delivery(self) -> WhatsAppConnectionConfig:
        """Refuse the half-states that look configured and cannot work: a
        connection on the operator's own app without that app's id, secret or
        verify token, and a connection to the official app carrying an app of
        its own, or no WhatsApp Business account to be routed by."""
        own_app = {
            "app_id": self.app_id,
            "app_secret": self.app_secret,
            "verify_token": self.verify_token,
        }
        if self.event_delivery == "own_app":
            missing = [name for name, value in own_app.items() if not value]
            if missing:
                raise ValueError(f"{', '.join(missing)} is required.")
            return self
        carried = [name for name, value in own_app.items() if value]
        if carried:
            raise ValueError(
                f"{', '.join(carried)} must be empty on a connection to the "
                "official WhatsApp app, whose app is the deployment's."
            )
        if not self.waba_id or not self.waba_id.isdigit():
            raise ValueError(
                "A connection to the official WhatsApp app needs the numeric id "
                "of its WhatsApp Business account."
            )
        return self


class WhatsAppAdapter(PlatformAdapter):
    """WhatsApp collaboration bridge adapter, on the WhatsApp Business Cloud API.

    One business phone number, on the operator's own Meta app or connected to
    Switch's official one through Embedded Signup (`event_delivery`). A chat with
    the number is one person writing to it, and WhatsApp gives a business no
    way to start one, so every such chat is the lobby, as a direct chat with
    the bot is on Telegram: a person whose WhatsApp account is linked to
    Switch gets a room with their switch-buddy on their first message, and
    anyone else is told how to link and gets no room.

    A room made from Switch is a WhatsApp group (the Groups API), on a number
    with WhatsApp's blue tick. Nobody can be put in a group: each person added
    to the room is sent its invite link, asks to join, and the bridge lets in
    only people it invited whose accounts are linked to the workspace
    (`adds_people_by_invitation`). WhatsApp makes a group after the call that
    asks for it returns, so a new room starts on a placeholder id and moves
    onto the group when WhatsApp's webhook says it exists. A group holds 8
    people besides the business, and takes no buttons, edits or deletes.

    Single identity: every agent posts as the business number, which WhatsApp
    shows under the business profile's name, so the agent's name is written at
    the head of each message as Telegram's adapter does.

    Inbound arrives by webhook, proved by an HMAC of the body under the app
    secret: on this connection's own address, which Meta first checks with a
    GET carrying the verify token, or, for the official app, on its one
    address, which hands each change to the connection for its account.
    Outbound goes through the Graph API.

    What WhatsApp cannot do, and what happens instead:

    - No threads. A reply sent under a thread quotes the message it answers,
      and a person's quote-reply arrives with the quoted message as its root.
    - No edits or deletes of a sent message (`edits_messages` False), so a
      turn is not drawn as a message at all: the person sees a 👀 reaction
      and the typing indicator on their message while the agent works, then
      the agent's reply. Each new problem gets a message of its own, and a
      request card, which cannot be redrawn as answered, gets one reply under
      it saying how it was settled.
    - Free-form replies only within 24 hours of the person's last message.
      Outside it WhatsApp refuses the send, and the refusal says why.
    """

    display_name: ClassVar[str] = "WhatsApp"
    docs_slug: ClassVar[str | None] = None
    receives_webhooks: ClassVar[bool] = True
    # A new room's channel is a WhatsApp group, which is invite-only whether
    # the room is public or private in Switch.
    supports_channel_creation: ClassVar[bool] = True
    supports_private_channels: ClassVar[bool] = True
    adds_people_by_invitation: ClassVar[bool] = True
    channel_member_limit: ClassVar[int | None] = GROUP_SIZE
    # A group reaches Switch only as the room it was made for; a chat with
    # the number makes its room in the lobby.
    makes_rooms_for_unknown_channels: ClassVar[bool] = False
    # Opens nothing: every event arrives by webhook, at whichever process
    # Meta reaches.
    keeps_quiet_unless_listening: ClassVar[bool] = True
    #: Every chat is the person's own with the business number.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "direct_message"
    # The business only knows the people who have written to it.
    supports_directory_search: ClassVar[bool] = False
    # WhatsApp links only a bare http(s) URL.
    renders_custom_url_schemes: ClassVar[bool] = False

    draws_session_activity: ClassVar[bool] = True

    #: Nothing sent on WhatsApp can be edited or deleted, so the core never
    #: asks this adapter to.
    edits_messages: ClassVar[bool] = False
    direct_chats_are_buddy_chats: ClassVar[bool] = True

    #: A problem somebody has to act on gets its own message, because no
    #: message here can be edited to say so.
    separate_attention_slot: ClassVar[bool] = True

    #: Every chat is one person and the business, and every message notifies.
    notifies_only_by_mention: ClassVar[bool] = False
    every_message_notifies_members: ClassVar[bool] = True

    supports_activity_reactions: ClassVar[bool] = True

    #: Every agent reacts as the one business number.
    activity_reactions_per_agent: ClassVar[bool] = False

    def __init__(self, *, config: WhatsAppConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._http = httpx.AsyncClient(timeout=30)
        # A connection to the official app is handed the deployment's app
        # secret as it starts (`attach_shared_app`), and has no client until
        # then.
        self._graph: WhatsAppGraphClient | None = None
        self._app_id = config.app_id
        if config.app_secret is not None:
            self._graph = WhatsAppGraphClient(
                http=self._http,
                token=config.access_token,
                app_secret=config.app_secret,
                phone_number_id=config.phone_number_id,
            )
        # The business number's digits, for its `wa.me` link: from the
        # webhook's metadata, or asked of Graph the first time it is needed.
        self._business_number: str | None = None
        # The later parts of each split message, by its first part's id,
        # until the bridge takes them to map (`take_further_refs`).
        self._further_refs: OrderedDict[str, list[str]] = OrderedDict()
        # How each person is shown where an `@handle` names them, since
        # WhatsApp has no mentions (`to_whatsapp`): by handle. Someone
        # forgotten is shown by the handle without its id.
        self._people: OrderedDict[str, str] = OrderedDict()
        # Each person's phone number, as their messages carry it. Replies go
        # to the number when it is known: a test number's list of allowed
        # recipients matches phone numbers only, and refuses a user id with
        # 131030 even for someone on it. In memory, so until a person writes
        # again after a restart, replies go by user id.
        self._phone_book = PhoneBook(_PEOPLE_KEPT)
        # Sends no room message stands for (the working reaction, a private
        # notice, the note that a message was cut short), so a late failure
        # of one is logged rather than looked for in a room.
        self._unrelayed_refs: OrderedDict[str, None] = OrderedDict()
        # What to type or do instead of tapping, by the id of each message
        # this bridge drew buttons on, for a tap WhatsApp delivers empty.
        self._tap_hints: OrderedDict[str, str] = OrderedDict()
        # The number's Official Business Account status as last stored, which
        # decides whether it may make groups (`channel_creation_blocker`).
        self._groups_eligibility = config.groups_eligibility
        # On the process holding the bridge: the eligibility check, and the
        # hourly line-up of the groups' rooms.
        self._groups_task: asyncio.Task[None] | None = None

    # ── Declarations ─────────────────────────────────────────────────────────

    @classmethod
    def channel_creation_blocker(
        cls, connection_config: Mapping[str, object]
    ) -> str | None:
        """A new room's channel is a WhatsApp group, which only a number with
        the blue tick may make. Read from what the process holding the bridge
        last learned from Graph (`groups_eligibility`), so every process
        answers alike."""
        return groups_blocker(connection_config.get("groups_eligibility"))

    def channel_moved_notice(self) -> str | None:
        """Nothing: a room moves only from its placeholder onto the group
        WhatsApp just made for it, which nobody has joined yet."""
        return None

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        """One Meta app is connected at most once. Its webhook address is set
        per app, not per number, so a second bridge on the same app (even for
        another of its numbers) would take the callback from the first. Read
        through the config model, so the key is the value `verify_credentials`
        checked and not its raw spelling.

        The official app is the exception: every connection to it shares the
        one app and its one webhook, which routes each event by the account
        it is for. Such a connection claims its phone number."""
        config = WhatsAppConnectionConfig.model_validate(connection_config)
        if config.event_delivery == "shared":
            return f"WhatsApp phone number {config.phone_number_id}"
        return f"WhatsApp Meta app {config.app_id}"

    @classmethod
    def receives_own_webhooks(cls, connection_config: Mapping[str, object]) -> bool:
        """Not a connection to the official app, whose events arrive at the
        app's one address."""
        return connection_config.get("event_delivery") != "shared"

    @classmethod
    def editable_config_keys(
        cls, connection_config: Mapping[str, object]
    ) -> frozenset[str] | None:
        """On a connection to the official app, only the group invite
        template is the admin's to change: its token, number and account are
        what Embedded Signup granted, and connecting another number is
        signing up again."""
        if connection_config.get("event_delivery") == "shared":
            return frozenset(
                {"group_invite_template", "group_invite_template_language"}
            )
        return None

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """Check the token belongs to the app and reaches the phone number.

        `app_id` is what an app is claimed by, so it has to be the token's
        app and not merely a value someone typed. The token is described with
        the app's own id and secret, which proves the secret is that app's;
        then the phone number is read back with the token. The verify token is
        checked by Meta itself, when the address is saved.

        A connection to the official app has no app of its own to check: its
        token was checked against the deployment's app as it was installed.
        """
        config = WhatsAppConnectionConfig.model_validate(connection_config)
        if config.event_delivery == "shared":
            return
        assert config.app_id is not None and config.app_secret is not None
        async with httpx.AsyncClient(timeout=30) as http:
            client = WhatsAppGraphClient(
                http=http,
                token=config.access_token,
                app_secret=config.app_secret,
                phone_number_id=config.phone_number_id,
            )
            try:
                token = await client.token_info(app_id=config.app_id)
                if not token.get("is_valid"):
                    error = token.get("error")
                    reason = error.get("message") if isinstance(error, dict) else None
                    raise BridgeCredentialError(
                        "WhatsApp says the access token is not valid"
                        + (f": {reason}" if reason else "")
                        + ". Generate a new one for the system user."
                    )
                if str(token.get("app_id")) != config.app_id:
                    raise BridgeCredentialError(
                        f"The access token was issued for Meta app "
                        f"{token.get('app_id')}, not app {config.app_id}. Use "
                        "the App ID and app secret of the app the token "
                        "belongs to."
                    )
                if "whatsapp_business_messaging" not in (token.get("scopes") or []):
                    raise BridgeCredentialError(
                        "The access token lacks the whatsapp_business_messaging "
                        "permission, so Switch could not send messages. Generate "
                        "a new system user token with whatsapp_business_messaging "
                        "and whatsapp_business_management."
                    )
                await client.phone_number()
            except WhatsAppGraphError as exc:
                raise BridgeCredentialError(
                    f"WhatsApp refused these credentials: {exc}. Check the "
                    "access token, the App ID, the phone number ID and the app "
                    "secret against your Meta app."
                ) from exc
            except httpx.RequestError as exc:
                raise BridgeCredentialError(
                    "Could not reach the WhatsApp Graph API to check the "
                    f"credentials: {exc!r}. Try again."
                ) from exc

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, WhatsAppGraphError):
            if exc.code in TOKEN_CODES or exc.status == 401:
                return "auth_failed"
            return "platform_error"
        if isinstance(exc, httpx.RequestError):
            return "network"
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        """Read Meta's code, which says more than its status: nearly every
        refusal is a 400. A refusal that shuts the chat (a closed window, a
        blocked person, the account's billing) is `forbidden`, as Telegram's
        blocked bot is; one of a single message is left to the shared rules."""
        if isinstance(exc, WhatsAppStillBusy):
            return "platform_error" if exc.kind == "outage" else "rate_limited"
        if isinstance(exc, WhatsAppRefused):
            if exc.code in TOKEN_CODES or exc.status == 401:
                return "auth"
            return None if exc.channel_reachable else "forbidden"
        if isinstance(exc, WhatsAppGraphError):
            if exc.code in TOKEN_CODES or exc.status == 401:
                return "auth"
            kind = send_failure(exc).kind
            if kind == "chat":
                return "forbidden"
            if kind in ("wait", "defer"):
                return "rate_limited"
            if kind == "outage":
                return "platform_error"
        return None

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """Read WhatsApp's refusal out of the chain. A refusal of the chat
        can clear on its own (the person writes again, an admin fixes the
        account), so it is "bounded"; a refusal of the message itself is
        "permanent"; a throttle, an outage or a lost answer is "transient"."""
        seen: BaseException | None = exc
        while seen is not None:
            if isinstance(seen, RichContentThrottled | WhatsAppStillBusy):
                return "transient"
            if isinstance(seen, WhatsAppRefused):
                return "bounded" if not seen.channel_reachable else "permanent"
            seen = seen.__cause__
        return "transient"

    def is_placeholder_username(self, username: str) -> bool:
        """A business-scoped id stands in for a person who wrote with no
        profile name, and an all-digit name is a phone number recorded before
        people were known by their business-scoped id. Either is repaired the
        next time they write with a name."""
        return _is_user_id(username) or username.isdigit()

    def known_user_label(
        self, external_user_id: str, external_username: str
    ) -> KnownUserLabel:
        """A person is shown by what their handle was made from, their
        WhatsApp username or profile name, without the id Switch appended to
        it. Never by a phone number or an id: the account search is seen by
        the whole workspace. Every handle here is one Switch made up
        (`_handle`), so none is shown as the person's own."""
        stem = external_username.removesuffix(f"_{external_user_id}")
        if self.is_placeholder_username(stem):
            return KnownUserLabel(
                display_name="WhatsApp user (no profile name)", has_handle=False
            )
        return KnownUserLabel(display_name=stem, has_handle=False)

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("link-account", code, connection_config)
        return (
            f"Send `{command}` from that WhatsApp account to this connection's "
            "WhatsApp Business number, in your chat with it."
        )

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("unlink-account", name, connection_config)
        return f"send `{command}` from this account in your WhatsApp chat with Switch"

    def lobby_notice(self, command: str) -> str:
        """What a command that runs in no room is answered with, the hello
        for a person opening the chat (`start`) included.

        The chat is where the person's switch-buddy answers, so the hello
        says so rather than pointing at a group. It cannot tell a linked
        person from a stranger, so it covers both."""
        settings = (
            f"[link it in Switch]({self.gateway_public_url.rstrip('/')}"
            "/settings/messaging-apps)"
            if self.gateway_public_url
            else "link it in Switch, under Settings → Messaging apps"
        )
        return (
            "👋 Hi, I'm Switch. Write here and your switch-buddy answers. If "
            f"this WhatsApp account isn't linked to your Switch account yet, "
            f"{settings} first."
        )

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        """Opens nothing: WhatsApp delivers every event to the webhook address."""
        if self.serves_shared_app and self._graph is None:
            raise BridgeOperationError(
                "This connection is to Switch's official WhatsApp app, which "
                "this deployment has not configured (WHATSAPP_APP_*), so it "
                "cannot reach WhatsApp."
            )
        if self.webhook_url is None:
            raise BridgeOperationError(
                "This deployment has no public https address "
                "(MESSAGING_PUBLIC_URL), so Meta has nowhere to deliver "
                "WhatsApp messages and none could ever arrive. Set it, then "
                "start the connection again."
            )
        self._on_message = on_message
        self._on_command = on_command
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined
        # Only where this process holds the bridge, and can tell whether it
        # still does (`set_hold_check`): the checks store what every process
        # reads, and line up every group's room.
        if self._listening and self._holds is not None:
            self._groups_task = asyncio.create_task(
                self._keep_groups_checked(), name="whatsapp-groups"
            )

    async def stop(self) -> None:
        try:
            if self._groups_task is not None:
                self._groups_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._groups_task
        finally:
            self._groups_task = None
            await self._http.aclose()

    @property
    def serves_shared_app(self) -> bool:
        return self._config.event_delivery == "shared"

    def attach_shared_app(self, app: WhatsAppSharedApp) -> None:
        """Be handed the official app's secret, before starting.

        Only a connection to the official app takes one. Every Graph call
        carries the app's `appsecret_proof`, so the secret is what the client
        is built with.
        """
        if not self.serves_shared_app:
            raise ValueError(
                "a WhatsApp connection on the operator's own Meta app carries "
                "its own app and cannot be attached to the official one"
            )
        self._graph = WhatsAppGraphClient(
            http=self._http,
            token=self._config.access_token,
            app_secret=app.app_secret,
            phone_number_id=self._config.phone_number_id,
        )
        self._app_id = app.app_id

    @property
    def _client(self) -> WhatsAppGraphClient:
        if self._graph is None:
            raise BridgeOperationError(
                "This WhatsApp connection is to the official app and has not "
                "been handed it, so it cannot reach WhatsApp."
            )
        return self._graph

    # ── Webhooks ─────────────────────────────────────────────────────────────

    async def verify_webhook(self, request: WebhookRequest) -> None:
        if self._config.app_secret is None or self._config.verify_token is None:
            raise WebhookAuthenticityError(
                "This connection is to the official WhatsApp app, whose events "
                "arrive at the app's own address, not this connection's"
            )
        if request.method == "GET":
            mode = request.query.get("hub.mode", "")
            token = request.query.get("hub.verify_token", "")
            if mode != "subscribe" or not hmac.compare_digest(
                token.encode(), self._config.verify_token.encode()
            ):
                raise WebhookAuthenticityError(
                    "The address check did not carry this connection's verify token"
                )
            return
        if request.method != "POST":
            raise WebhookAuthenticityError(
                f"WhatsApp delivers by GET and POST, not {request.method}"
            )
        given = request.headers.get(SIGNATURE_HEADER, "")
        if not given.startswith("sha256="):
            raise WebhookAuthenticityError("The request carries no sha256 signature")
        expected = sign(self._config.app_secret, request.body)
        if not hmac.compare_digest(given.encode(), expected.encode()):
            raise WebhookAuthenticityError(
                "The signature does not match this connection's app secret"
            )

    @staticmethod
    def parse_webhook(request: WebhookRequest) -> InboundWebhook:
        """Static, because the official app's one address reads each change
        with it before knowing which connection it is for
        (`WhatsAppAppInstaller.parse_webhook`)."""
        if request.method == "GET":
            challenge = request.query.get("hub.challenge")
            if not challenge:
                raise WebhookPayloadError("The address check carries no hub.challenge")
            return InboundWebhook(
                envelope_type="address_check",
                payload={},
                handshake=challenge,
                external_event_id=None,
                delivery_attempt=0,
                answers_inline=False,
            )
        try:
            payload = json.loads(request.body)
        except ValueError as exc:
            raise WebhookPayloadError("The webhook body is not JSON") from exc
        values = _change_values(payload)
        messages = [m for v in values for m in v.get("messages") or []]
        statuses = [s for v in values for s in v.get("statuses") or []]
        errors = [e for v in values for e in v.get("errors") or []]
        groups = [g for v in values for g in v.get("groups") or []]
        # Only a body carrying messages or group events is kept as a receipt.
        # A status is sent for every message going out, delivered and read,
        # and a repeat of one changes nothing; a failed one is told once by
        # the bridge, which keeps its own receipt per room message.
        event_id = (
            _batch_id(messages)
            if messages
            else _groups_event_id(groups)
            if groups
            else None
        )
        if messages:
            envelope_type = "message"
        elif groups:
            envelope_type = "group"
        elif statuses:
            envelope_type = "status"
        elif errors:
            envelope_type = "error"
        else:
            envelope_type = "unhandled"
        return InboundWebhook(
            envelope_type=envelope_type,
            payload=payload,
            handshake=None,
            external_event_id=event_id,
            delivery_attempt=0,
            answers_inline=False,
        )

    async def dispatch_event(
        self, *, envelope_type: str, payload: dict[str, Any]
    ) -> None:
        """Relay the messages a webhook carries, tell the room of each send
        WhatsApp has since failed, and log its errors.

        Messages go first: telling the room of a failure can wait for the
        send to be recorded (`report_post_refused`), and a message in the
        same body should not wait behind it. Meta has had its answer by now
        (the route hands a webhook on after replying), so neither holds it.

        A webhook for a field this bridge does not read is answered and
        ignored with a warning rather than refused: Meta retries a refused
        delivery for days, and the retries would say nothing new.
        """
        if envelope_type == "unhandled":
            if self.serves_shared_app:
                logger.info(
                    "Ignoring a WhatsApp webhook for fields this connection does "
                    "not read (%s); Switch's official app is subscribed to more "
                    "than any one connection needs.",
                    ", ".join(_change_fields(payload)),
                )
                return
            logger.warning(
                "Ignoring a WhatsApp webhook with no messages, statuses, group "
                "events or errors (fields: %s). Switch reads the 'messages' "
                "webhook field and the group fields (%s); unsubscribe the Meta "
                "app from any other.",
                ", ".join(_change_fields(payload)),
                ", ".join(sorted(GROUP_FIELDS)),
            )
            return
        for value in _change_values(payload):
            metadata = value.get("metadata") or {}
            if str(metadata.get("phone_number_id")) != self._config.phone_number_id:
                if self.serves_shared_app:
                    logger.warning(
                        "Ignoring a WhatsApp event for phone number %s on the "
                        "connection for %s: only one number in WhatsApp "
                        "Business account %s is connected to Switch.",
                        metadata.get("phone_number_id"),
                        self._config.phone_number_id,
                        self._config.waba_id,
                    )
                    continue
                logger.warning(
                    "Ignoring a WhatsApp event for phone number %s on the "
                    "connection for %s. The Meta app delivers several numbers' "
                    "events to this address; connect each on its own app.",
                    metadata.get("phone_number_id"),
                    self._config.phone_number_id,
                )
                continue
            for error in value.get("errors") or []:
                logger.error("WhatsApp reported an error: %s", _describe_error(error))
            business_number = _digits(str(metadata.get("display_phone_number", "")))
            if business_number:
                self._business_number = business_number
            contacts = value.get("contacts") or []
            # The body is taken once, as a whole: a message that fails is not
            # delivered again, so it must not take the rest of the batch with it.
            for message in value.get("messages") or []:
                try:
                    await self._dispatch_message(message, contacts, business_number)
                except Exception:
                    logger.exception(
                        "Failed to relay WhatsApp message %s; it is not retried",
                        message.get("id"),
                    )
            for status in value.get("statuses") or []:
                try:
                    await self._report_status(status)
                except Exception:
                    logger.exception(
                        "Failed to tell the room WhatsApp gave up on message %s",
                        status.get("id"),
                    )
            for group in value.get("groups") or []:
                if not isinstance(group, dict):
                    continue
                try:
                    await self._dispatch_group(group, value)
                except Exception:
                    logger.exception(
                        "Failed to handle WhatsApp group event %s for group %s; "
                        "it is not retried",
                        group.get("type"),
                        group.get("group_id"),
                    )

    async def _report_status(self, status: dict[str, Any]) -> None:
        """Tell the room when WhatsApp gives up on a message it accepted.

        WhatsApp often takes a send and fails it afterwards, in a status
        update: a closed 24-hour window, a person who can't receive it. The
        bridge finds the room message the send carried, or the one a later
        part of it belongs to, and tells the room once. A send no room message
        stands for is only logged. Sent, delivered and read are not news.
        """
        if status.get("status") != "failed":
            logger.debug(
                "WhatsApp message %s is %s", status.get("id"), status.get("status")
            )
            return
        message_ref = _required_str(status, "id", "status")
        errors = [e for e in status.get("errors") or [] if isinstance(e, dict)]
        reason = delivery_failure_reason(errors[0] if errors else {})
        for error in errors[1:]:
            logger.error(
                "WhatsApp also gave for message %s: %s",
                message_ref,
                _describe_error(error),
            )
        # The chat when the status names it; else the bridge goes by its
        # record of the post, since the phone number a status may name
        # instead is known only to the process that heard the person.
        if status.get("recipient_type") == "group":
            named = status.get("recipient_id")
        else:
            named = status.get("recipient_user_id") or self._user_id_of(
                status.get("recipient_id")
            )
        channel_id = named if isinstance(named, str) else None
        if message_ref in self._unrelayed_refs:
            logger.error(
                "WhatsApp gave up on message %s to %s, which no room message "
                "stands for: %s",
                message_ref,
                channel_id or "a person it named by number",
                reason,
            )
            return
        await self.report_post_refused(channel_id, message_ref, reason=reason)

    async def _dispatch_message(
        self,
        message: dict[str, Any],
        contacts: list[dict[str, Any]],
        business_number: str,
    ) -> None:
        wamid = message.get("id")
        kind = str(message.get("type", ""))
        if not wamid:
            logger.warning("Ignoring a WhatsApp %s message with no id", kind)
            return
        if kind == "system":
            _log_system_message(message)
            return
        group_id = message.get("group_id")
        if business_number and _digits(str(message.get("from", ""))) == (
            business_number
        ):
            return
        sender_id = message.get("from_user_id")
        if not sender_id:
            logger.error(
                "Not relaying WhatsApp message %s: it carries no business-scoped "
                "user id (from_user_id), which is how Switch tells people "
                "apart. WhatsApp sends one with every message, so the webhook "
                "is not from the WhatsApp Business Cloud API as Switch expects.",
                wamid,
            )
            return
        sender = str(sender_id)
        # A group's messages are its room's; a person's own chat is the lobby.
        channel = str(group_id) if group_id else sender
        channel_type: ChannelType = "channel_private" if group_id else "lobby"
        self._note_phone_number(sender, message, contacts)
        if kind == "reaction":
            await self._report_reaction(channel, sender, message)
            return
        if kind == "edit":
            await self._report_edit(channel, message)
            return
        if kind == "revoke":
            await self._report_revoke(channel, message)
            return

        profile = _profile(contacts, sender)
        profile_name = profile.name or profile.username
        sender_name = _handle(profile, sender)
        remember(
            self._people,
            sender_name,
            f"@{profile.username}"
            if profile.username
            else profile.name or "WhatsApp user",
            _PEOPLE_KEPT,
        )
        if kind == "request_welcome" and not group_id:
            await self._welcome(sender, sender_name, profile_name)
            return
        if (
            kind == "interactive"
            and not group_id
            and await self._dispatch_tap(message, sender, sender_name, profile_name)
        ):
            return
        if (
            kind in ("interactive", "unsupported")
            and not group_id
            and tapped(message) is None
            and await self._answer_empty_tap(message, sender)
        ):
            return
        context = message.get("context") or {}
        root_id = context.get("id")
        text = self._text_of(message, kind)

        if kind == "text":
            parsed = _parse_command(text.strip())
            if parsed is not None and self._on_command is not None:
                name, args = parsed
                await self._on_command(
                    InboundCommand(
                        channel_id=channel,
                        channel_type=channel_type,
                        sender_id=sender,
                        sender_name=sender_name,
                        command=name,
                        args=args,
                        message_ref=str(wamid),
                        root_id=str(root_id) if root_id else None,
                        channel_name=None if group_id else profile_name,
                    )
                )
                return

        if self._on_message is None:
            logger.error(
                "WhatsApp message %s arrived before the bridge started; it is "
                "not relayed.",
                wamid,
            )
            return
        pending, failures = _pending_files(message, kind)
        await self._on_message(
            InboundMessage(
                channel_id=channel,
                channel_type=channel_type,
                sender_id=sender,
                sender_name=sender_name,
                content=text,
                message_ref=str(wamid),
                root_id=str(root_id) if root_id else None,
                channel_name=None if group_id else profile_name,
                pending_files=pending,
                attachment_failures=failures,
                replies_to_app=bool(business_number)
                and _digits(str(context.get("from", ""))) == business_number,
            )
        )

    async def _dispatch_tap(
        self,
        message: dict[str, Any],
        sender: str,
        sender_name: str,
        profile_name: str | None,
    ) -> bool:
        """Hand a tap on one of this bridge's buttons to the bridge core as a
        press, as a Telegram button press is handed on, and True; False for a
        tap on anything else, which is relayed as what it says.

        Who tapped is who WhatsApp says sent the message; the button says only
        which card and which option, which the core checks against its record.
        The press names the message the button was on, the one the tap quotes.
        """
        choice = tapped(message)
        action = _press_action(choice.reply_id) if choice is not None else None
        if action is None:
            return False
        wamid = str(message["id"])
        card_ref = (message.get("context") or {}).get("id")
        if not isinstance(card_ref, str):
            logger.warning(
                "WhatsApp tap %s names no message it was on, so it can't be "
                "matched to a card",
                wamid,
            )
            await self._reply_quietly(
                sender,
                "WhatsApp didn't say which message you tapped, so your answer "
                "wasn't taken. Please type it instead.",
                None,
            )
            return True
        if self._on_interaction is None:
            logger.error(
                "WhatsApp tap %s arrived before the bridge started; it is not "
                "answered.",
                wamid,
            )
            return True
        action_id, value = action
        interaction = InboundInteraction(
            channel_id=sender,
            sender_id=sender,
            sender_name=sender_name,
            sender_display_name=profile_name or sender_name,
            action_id=action_id,
            value=value,
            message_ref=card_ref,
            thread_ref=card_ref,
            interaction_id=wamid,
        )
        held = _PRESS.set(interaction)
        try:
            await self._on_interaction(interaction)
        finally:
            _PRESS.reset(held)
        await self._mark_read(wamid, typing=False)
        return True

    async def _answer_empty_tap(self, message: dict[str, Any], sender: str) -> bool:
        """WhatsApp Web can deliver a tap on a button with nothing in it,
        as an unsupported message or as an interactive one carrying only an
        error. When it quotes a message this bridge drew buttons on, tell the
        person what to do instead, and True; otherwise False, and it is
        relayed as any such message is."""
        card_ref = (message.get("context") or {}).get("id")
        hint = self._tap_hints.get(card_ref) if isinstance(card_ref, str) else None
        if hint is None:
            return False
        logger.warning(
            "WhatsApp delivered tap %s on %s with nothing in it; telling the "
            "person what to type instead",
            message.get("id"),
            card_ref,
        )
        await self._reply_quietly(sender, f"{_EMPTY_TAP} {hint}", card_ref)
        return True

    async def _welcome(
        self, sender: str, sender_name: str, profile_name: str | None
    ) -> None:
        """Answer a person opening the chat for the first time, as Telegram's
        Start is answered: the bridge core says hello and comes to know them.
        The event is no message the person sees, so the hello quotes nothing."""
        if self._on_command is None:
            logger.error(
                "A WhatsApp chat was opened before the bridge started; it is "
                "not answered."
            )
            return
        await self._on_command(
            InboundCommand(
                channel_id=sender,
                channel_type="lobby",
                sender_id=sender,
                sender_name=sender_name,
                command="start",
                args="",
                message_ref=None,
                root_id=None,
                channel_name=profile_name,
            )
        )

    def _text_of(self, message: dict[str, Any], kind: str) -> str:
        """What a message says, in WhatsApp's markup as the person wrote it;
        the bridge core reads it as Markdown with `translate_inbound`.

        A kind with no text of its own is described in words rather than
        dropped, so the room always sees that the person sent something.
        """
        if kind == "text":
            return str((message.get("text") or {}).get("body", ""))
        if kind in _MEDIA_TYPES:
            return str((message.get(kind) or {}).get("caption", ""))
        if kind == "location":
            location = message.get("location") or {}
            place = ", ".join(
                str(part)
                for part in (location.get("name"), location.get("address"))
                if part
            )
            coordinates = f"{location.get('latitude')},{location.get('longitude')}"
            # Outside the italics: a place name may hold `_` or `*`, and a
            # closing `_` against the URL would be read as part of it.
            return (
                f"_shared a location:_ {place + ' ' if place else ''}"
                f"https://maps.google.com/?q={coordinates}"
            )
        if kind == "contacts":
            names = [
                str((card.get("name") or {}).get("formatted_name", "a contact"))
                for card in message.get("contacts") or []
            ]
            return f"_shared contact cards: {', '.join(names) or 'none readable'}_"
        if kind == "interactive":
            interactive = message.get("interactive") or {}
            reply = interactive.get("button_reply") or interactive.get("list_reply")
            if isinstance(reply, dict) and reply.get("title"):
                return str(reply["title"])
        if kind == "button":
            button = message.get("button") or {}
            if button.get("text"):
                return str(button["text"])
        if kind == "unsupported":
            reason = "; ".join(
                _describe_error(error) for error in message.get("errors") or []
            )
            return (
                "_sent a message WhatsApp does not deliver to businesses"
                f"{': ' + reason if reason else ''}_"
            )
        logger.warning(
            "WhatsApp message %s is a %r message, which this bridge cannot read",
            message.get("id"),
            kind,
        )
        return f"_sent a WhatsApp {kind or 'unknown'} message that Switch cannot show_"

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        """Fetch a received file in the Cloud API's two steps.

        The media id gives a URL that expires after about five minutes, so it
        is asked for now, once the message is admitted, rather than when it
        arrived; the URL gives the bytes, read no further than the size
        limit. The URL is read out of Graph's answer, so it is checked to be
        Meta's media host before the access token is sent with it."""
        info = await self._client.media_info(file.source)
        cap = self._max_attachment_bytes
        size = _int_or_none(info.get("file_size"))
        if size is not None and size > cap:
            raise too_large(size, cap)
        url = str(info.get("url") or "")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not (
            host == _MEDIA_HOST_DOMAIN or host.endswith(f".{_MEDIA_HOST_DOMAIN}")
        ):
            raise ValueError(
                f"Graph gave {url!r} for WhatsApp media {file.source}, which is "
                "not Meta's media host, so the access token is not sent to it"
            )
        data = await self._client.download(url, max_bytes=cap)
        return Attachment(filename=file.filename, mimetype=file.mimetype, data=data)

    async def _report_reaction(
        self, channel: str, sender: str, message: dict[str, Any]
    ) -> None:
        """Report a reaction for usage telemetry. WhatsApp names the emoji
        put on, but a reaction taken off arrives with none, so a removal is
        not reported: there is nothing to say which reaction it was."""
        reaction = message.get("reaction") or {}
        target = reaction.get("message_id")
        emoji = str(reaction.get("emoji") or "")
        if not target or not emoji:
            logger.debug(
                "Not reporting WhatsApp reaction %s: it names no message or emoji",
                message.get("id"),
            )
            return
        await self.report_reaction(
            channel,
            str(target),
            sender_id=sender,
            reaction=emoji,
            custom=False,
            added=True,
        )

    async def _report_edit(self, channel: str, message: dict[str, Any]) -> None:
        """A person changed a message they sent. WhatsApp tells a business
        only on a number it shares with the WhatsApp Business app."""
        edit = message.get("edit") or {}
        original = edit.get("original_message_id")
        edited = edit.get("message")
        if not original or not isinstance(edited, dict) or not edited:
            logger.warning(
                "Not relaying WhatsApp edit %s: it names no original message or "
                "new content",
                message.get("id"),
            )
            return
        content = self._text_of(edited, str(edited.get("type", "")))
        await self.report_message_edited(channel, str(original), content)

    async def _report_revoke(self, channel: str, message: dict[str, Any]) -> None:
        """A person deleted a message they sent, which WhatsApp tells a
        business only on a number it shares with the WhatsApp Business app."""
        original = (message.get("revoke") or {}).get("original_message_id")
        if not original:
            logger.warning(
                "Not relaying WhatsApp deletion %s: it names no original message",
                message.get("id"),
            )
            return
        await self.report_message_deleted(channel, str(original))

    async def _mark_read(self, message_id: str, *, typing: bool) -> None:
        """Best effort: a read receipt that fails costs the person a blue tick,
        not the message, so it is logged and the turn goes on."""
        try:
            await self._client.mark_read(message_id, typing=typing)
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not mark WhatsApp message %s read: %s", message_id, exc
            )

    # ── Messaging ────────────────────────────────────────────────────────────

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        """Post as the business number with the agent's name at the head.

        WhatsApp shows the business profile's name on every message, and has
        no per-message identity, so the agent's name is part of the body. A
        body over WhatsApp's limit is sent as several messages in order; the
        first one's id is returned, and is the one a quote-reply threads to.
        """
        agent = await self.agent_rendering(sender_name)
        return await self._send_text(
            channel_id,
            _attribute(sender_name, agent.body_label, content),
            thread_root_id,
            relayed=True,
        )

    async def _send_text(
        self,
        channel_id: str,
        body: str,
        thread_root_id: str | None,
        *,
        relayed: bool,
    ) -> str:
        """Send `body` in as many messages as it takes, returning the first's id.

        The first part's failure is raised as `_send` raises it, and nothing
        is in the chat. Once it is out the message is never handed back to be
        sent later, which would send it twice: a later part is waited for in
        place, and one that still fails leaves what went out, a note in the
        chat saying the rest is missing, and `MessagePartlySent`.

        `relayed` is whether a room message stands for this one. Its later
        parts are then kept for the bridge to map (`take_further_refs`), so a
        quote of part two threads and a late failure of it is told; otherwise
        every part is remembered as standing for nothing.
        """
        chunks = chunk_message(body)
        first = await self._send(channel_id, _text(chunks[0]), thread_root_id)
        if not relayed:
            self._remember_unrelayed(first)
        further: list[str] = []
        for index, chunk in enumerate(chunks[1:], start=1):
            try:
                ref = await self._send(channel_id, _text(chunk), None)
            except (WhatsAppRefused, WhatsAppStillBusy, httpx.TransportError) as exc:
                logger.error(
                    "Failed to send part %d of %d to WhatsApp chat %s: %s",
                    index + 1,
                    len(chunks),
                    channel_id,
                    exc,
                )
                await self._note_truncation(channel_id, index, len(chunks))
                raise MessagePartlySent(
                    platform="WhatsApp",
                    first_ref=first,
                    delivered=index,
                    total=len(chunks),
                ) from exc
            if relayed:
                further.append(ref)
                self._keep_further_refs(first, further)
            else:
                self._remember_unrelayed(ref)
        return first

    async def _note_truncation(
        self, channel_id: str, delivered: int, total: int
    ) -> None:
        try:
            ref = await self._send(
                channel_id,
                _text(
                    f"⚠️ Only {delivered} of {total} parts of this message "
                    "reached WhatsApp. The whole message is in Switch."
                ),
                None,
            )
        except (WhatsAppRefused, WhatsAppStillBusy, httpx.TransportError):
            logger.exception(
                "Failed to post the WhatsApp notice that a message is missing its "
                "last %d parts; nothing in chat %s says it is cut short",
                total - delivered,
                channel_id,
            )
            return
        self._remember_unrelayed(ref)

    def _keep_further_refs(self, first_ref: str, further: list[str]) -> None:
        remember(self._further_refs, first_ref, list(further), _REFS_KEPT)

    def take_further_refs(self, message_ref: str) -> list[str]:
        """Every message after the first of one sent in parts, or of a file
        sent after its own caption, so a quote of any of them threads and a
        late failure of any is told about the message."""
        return self._further_refs.pop(message_ref, [])

    def _remember_unrelayed(self, message_ref: str) -> None:
        remember(self._unrelayed_refs, message_ref, None, _REFS_KEPT)

    def _remember_hint(self, message_ref: str, hint: str) -> None:
        remember(self._tap_hints, message_ref, hint, _REFS_KEPT)

    async def _reply_quietly(
        self, channel_id: str, text: str, quoting: str | None
    ) -> None:
        """Send `text`, already in WhatsApp's markup, as Switch, quoting
        `quoting`. A failure is logged, not raised: this answers something
        the person did, which has been dealt with either way."""
        try:
            await self._send_text(channel_id, text, quoting, relayed=False)
        except (
            WhatsAppRefused,
            WhatsAppStillBusy,
            MessagePartlySent,
            httpx.HTTPError,
        ) as exc:
            logger.warning(
                "Could not reply in WhatsApp chat %s: %s. The reply was: %s",
                channel_id,
                exc,
                text,
            )

    def _user_id_of(self, number: Any) -> str | None:
        """The user id of the person with phone number `number`, if known."""
        return self._phone_book.user_id_of(number) if isinstance(number, str) else None

    def _note_phone_number(
        self,
        user_id: str,
        message: dict[str, Any],
        contacts: list[dict[str, Any]],
    ) -> None:
        """Remember the phone number `message` or its contact gives for
        `user_id`. WhatsApp leaves it out for someone who has a username, and
        only ever digits count, never a user id in its place."""
        candidates = [message.get("from")] + [
            contact.get("wa_id")
            for contact in contacts
            if contact.get("user_id") == user_id
        ]
        for number in candidates:
            if isinstance(number, str) and number.isdigit():
                self._phone_book.note(user_id, number)
                return

    def _addressed(
        self, channel_id: str, payload: dict[str, Any], thread_root_id: str | None
    ) -> dict[str, Any]:
        """`payload` addressed to the chat, quoting `thread_root_id` when it is
        a WhatsApp message."""
        addressed = {**self._address(channel_id), **payload}
        if thread_root_id and thread_root_id.startswith("wamid."):
            addressed["context"] = {"message_id": thread_root_id}
        return addressed

    def _address(self, channel_id: str) -> dict[str, str]:
        """Who a message goes to: the person's phone number when it is known,
        else their business-scoped user id. The API takes the two in
        different fields.

        A chat is named by the person's user id. One named by a phone number
        was linked to its room by an earlier release, and is refused rather
        than written to: its person now reaches Switch on a chat of their
        own, which their next message makes.

        A group gets the message as a group; one still being made gets
        nothing, as there is nowhere yet to send it."""
        if is_pending_group(channel_id):
            raise WhatsAppRefused(
                f"WhatsApp group {channel_id} is still being made",
                SendFailure(
                    "chat",
                    "WhatsApp hasn't finished making this room's group yet. If "
                    "this lasts more than a few minutes, the Meta app isn't "
                    "subscribed to the group webhook fields, and the group "
                    "will never be connected.",
                ),
                code=None,
                status=None,
            )
        if is_group(channel_id):
            return {"recipient_type": "group", "to": channel_id}
        if channel_id.isdigit():
            raise WhatsAppRefused(
                f"WhatsApp chat {channel_id} is named by a phone number",
                SendFailure("chat", LEGACY_CHAT),
                code=None,
                status=None,
            )
        number = self._phone_book.number_of(channel_id)
        if number:
            return {"recipient_type": "individual", "to": number}
        return {"recipient_type": "individual", "recipient": channel_id}

    async def _send(
        self,
        channel_id: str,
        payload: dict[str, Any],
        thread_root_id: str | None,
    ) -> str:
        """Send one message to a chat, quoting `thread_root_id` when it is a
        WhatsApp message, and return its id. Fails as `_waiting_out` says."""
        addressed = self._addressed(channel_id, payload, thread_root_id)
        return await self._waiting_out(
            channel_id, "a message", lambda: self._client.send(addressed)
        )

    async def _waiting_out(
        self, channel_id: str, what: str, call: Callable[[], Awaitable[_T]]
    ) -> _T:
        """`call`, waiting out a short throttle or WhatsApp's own outage, or
        a request that never reached Meta, for up to `_SEND_WAIT` in all.

        Raises `WhatsAppRefused` where WhatsApp said no, for the reason
        `send_failure` gives; `WhatsAppStillBusy` where it would have to wait
        longer, or for a rate limit too long to wait out at all, so the
        message is sent later; and the transport error itself where the
        request went and no answer came, since the message may exist.
        """
        waited = 0.0
        delay = _FIRST_RETRY_DELAY
        while True:
            busy: Exception
            try:
                return await call()
            except WhatsAppGraphError as error:
                failure = send_failure(error)
                if failure.kind in ("chat", "post"):
                    raise WhatsAppRefused.from_graph(error, failure) from error
                busy = error
            except UNSENT_HTTPX_ERRORS as error:
                failure = SendFailure("outage", "WhatsApp couldn't be reached.")
                busy = error
            if failure.kind == "defer" or waited + delay > _SEND_WAIT:
                raise WhatsAppStillBusy(
                    f"{failure.reason} Sending {what} to WhatsApp chat "
                    f"{channel_id} later: {busy}",
                    kind=failure.kind,
                    retry_after=_SEND_AGAIN_AFTER[failure.kind],
                ) from busy
            logger.warning(
                "%s Trying %s to WhatsApp chat %s again in %.0fs: %s",
                failure.reason,
                what,
                channel_id,
                delay,
                busy,
            )
            await asyncio.sleep(delay)
            waited += delay
            delay = min(delay * 2, _MAX_RETRY_DELAY)

    async def send_attachment(
        self,
        channel_id: str,
        sender_name: str,
        filename: str,
        mimetype: str,
        data: bytes,
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """Upload a file and send it as WhatsApp's own media message.

        A file over WhatsApp's limit for its kind, or one WhatsApp refuses on
        its own account, is replaced by a message in the chat saying which
        file and why, so it is never dropped silently. A caption WhatsApp
        cannot carry (over its limit, or on audio, which takes none) is sent
        as a message of its own just before the file, and the file's id is
        kept as a later part of it.

        A refusal of the chat (a closed window) or a throttle fails the send
        as a text reply's would, so the room is told or the file is sent
        later. Once the caption is out, the file can no longer be sent later
        without sending the caption twice, so it is `MessagePartlySent`; and
        so is a file sent after a caption that was itself cut short, which
        counts the caption's parts and the file as the parts of one message.
        """
        kind, limit = _media_kind(mimetype)
        if len(data) > limit:
            logger.warning(
                "Not sending %s to WhatsApp chat %s: %d bytes is over WhatsApp's "
                "%d byte limit for %s files",
                filename,
                channel_id,
                len(data),
                limit,
                kind,
            )
            return await self._refuse_attachment(
                channel_id,
                sender_name,
                filename,
                caption,
                thread_root_id,
                f"{_megabytes(len(data))} is over WhatsApp's {_megabytes(limit)} "
                f"limit for {kind} files",
            )

        agent = await self.agent_rendering(sender_name)
        attributed = _attribute(
            sender_name, agent.body_label, self.translate_outbound(caption or "")
        )
        overflow_ref: str | None = None
        # Of the caption sent on its own: how many of its parts went out, of
        # how many.
        caption_parts = (0, 0)
        if kind == "audio" or len(attributed) > MAX_CAPTION:
            try:
                overflow_ref = await self._send_text(
                    channel_id, attributed, thread_root_id, relayed=True
                )
                sent = 1 + len(self._further_refs.get(overflow_ref, []))
                caption_parts = (sent, sent)
            except MessagePartlySent as partial:
                # The chat already says the caption is cut short; the file
                # still goes, rather than being lost with the caption's tail.
                overflow_ref = partial.first_ref
                caption_parts = (partial.delivered, partial.total)
            attributed = ""
        try:
            media_id = await self._waiting_out(
                channel_id,
                f"the upload of {filename}",
                lambda: self._client.upload_media(
                    filename=filename, mimetype=mimetype, data=data
                ),
            )
            media: dict[str, Any] = {"id": media_id}
            if attributed:
                media["caption"] = attributed
            if kind == "document":
                media["filename"] = filename
            ref = await self._send(
                channel_id,
                {"type": kind, kind: media},
                None if overflow_ref else thread_root_id,
            )
        except WhatsAppRefused as refused:
            logger.error(
                "WhatsApp refused attachment %s for chat %s: %s",
                filename,
                channel_id,
                refused,
            )
            if not refused.channel_reachable:
                self._raise_if_caption_sent(overflow_ref, caption_parts, refused)
                raise
            reason = refused.reason.rstrip(".")
            if overflow_ref is None:
                return await self._refuse_attachment(
                    channel_id, sender_name, filename, caption, thread_root_id, reason
                )
            ref = await self._refuse_after_caption(
                channel_id, sender_name, filename, reason, overflow_ref, caption_parts
            )
        except (WhatsAppStillBusy, httpx.TransportError) as failed:
            self._raise_if_caption_sent(overflow_ref, caption_parts, failed)
            raise
        if overflow_ref is None:
            return ref
        self._keep_further_refs(
            overflow_ref,
            [
                *self._further_refs.get(overflow_ref, []),
                ref,
                *self._further_refs.pop(ref, []),
            ],
        )
        delivered, total = caption_parts
        if delivered < total:
            raise MessagePartlySent(
                platform="WhatsApp",
                first_ref=overflow_ref,
                delivered=delivered + 1,
                total=total + 1,
            )
        return overflow_ref

    @staticmethod
    def _raise_if_caption_sent(
        overflow_ref: str | None, caption_parts: tuple[int, int], failure: Exception
    ) -> None:
        """Raise `MessagePartlySent` for a file that failed after its caption
        went out on its own, so the caption is not sent again with it."""
        if overflow_ref is not None:
            delivered, total = caption_parts
            raise MessagePartlySent(
                platform="WhatsApp",
                first_ref=overflow_ref,
                delivered=delivered,
                total=total + 1,
            ) from failure

    async def _refuse_after_caption(
        self,
        channel_id: str,
        sender_name: str,
        filename: str,
        reason: str,
        overflow_ref: str,
        caption_parts: tuple[int, int],
    ) -> str:
        """`_refuse_attachment` for a file whose caption already went out on
        its own: the note follows the caption, unquoted, as a later part of
        the same message, and a note that doesn't go out leaves the caption
        as what reached WhatsApp (`MessagePartlySent`)."""
        try:
            note = await self._refuse_attachment(
                channel_id, sender_name, filename, None, None, reason
            )
        except (
            WhatsAppRefused,
            WhatsAppStillBusy,
            MessagePartlySent,
            httpx.TransportError,
        ) as failed:
            self._raise_if_caption_sent(overflow_ref, caption_parts, failed)
            raise
        if note is None:
            raise MessagePartlySent(
                platform="WhatsApp",
                first_ref=overflow_ref,
                delivered=caption_parts[0],
                total=caption_parts[1] + 1,
            )
        return note

    async def _refuse_attachment(
        self,
        channel_id: str,
        sender_name: str,
        filename: str,
        caption: str | None,
        thread_root_id: str | None,
        reason: str,
    ) -> str | None:
        """Post the caption with a note naming the file that did not go out
        and why. The filename is the sender's and the reason partly Meta's,
        so both are defused like a label and kept out of the italics, where
        an underscore in either would end them."""
        note = (
            "_sent an attachment that couldn't be relayed:_ "
            f"{self.escape_label_for_body(filename)} "
            f"({self.escape_label_for_body(reason)})"
        )
        body = f"{caption}\n{note}" if caption else note
        return await self.send_message(
            channel_id, sender_name, self.translate_outbound(body), thread_root_id
        )

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
        drawn: str | None = None,
    ) -> str | None:
        """Post a notice unattributed, as Telegram's adapter does, so it reads
        as Switch speaking rather than as one of the agents. WhatsApp shows
        the business profile's name over it.

        A group nobody has joined yet, or one still being made, takes no
        message; a notice there is for its room, which shows it, so it is not
        sent rather than failed."""
        if is_pending_group(channel_id):
            logger.debug(
                "Not sending a notice to WhatsApp group %s: it is still being made",
                channel_id,
            )
            return None
        try:
            return await self._send_text(
                channel_id,
                self._admin_body(self.translate_outbound(content), drawn),
                thread_root_id,
                relayed=True,
            )
        except WhatsAppRefused as refused:
            if refused.code != 131020:
                raise
            logger.debug(
                "Not sending a notice to WhatsApp group %s: nobody has joined it",
                channel_id,
            )
            return None

    def defuse_mass_mentions(self, text: str) -> str:
        """Defuse the words as prose only: WhatsApp has no channel-wide
        mention, and every chat is one person, so leaving code and links
        exact matters more."""
        return defuse_mass_mention_words_in_prose(text, keep=CODE_AND_URLS)

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        """A message in the person's chat with the business number, quoting
        theirs. Every chat here is that private chat, so it needs no word of
        where the message was.

        WhatsApp's refusal to reach them, such as the 24-hour window having
        closed, is raised as `PrivateNoticeRefused`. A notice that got only
        part of the way is left as it is: the chat says the rest is missing,
        and the bridge's fallback, posting it in the chat, would send it to
        the same chat again."""
        try:
            await self._send_text(
                user_id,
                self._admin_body(self.translate_outbound(content), None),
                thread_root_id,
                relayed=False,
            )
        except WhatsAppRefused as refused:
            raise PrivateNoticeRefused(refused.reason) from refused
        except MessagePartlySent as partial:
            logger.error(
                "A notice to WhatsApp chat %s was sent in part: %s", user_id, partial
            )

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        """Never called: the Cloud API cannot edit a sent message, and the
        core asks no platform that says so (`edits_messages`)."""
        raise NotImplementedError(
            f"WhatsApp cannot edit message {message_ref} in {channel_id}: "
            "nothing it has sent can be edited (edits_messages is False)"
        )

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        """Never called: the Cloud API cannot delete a sent message, and the
        core asks no platform that says so (`edits_messages`)."""
        raise NotImplementedError(
            f"WhatsApp cannot delete message {message_ref} in {channel_id}: "
            "nothing it has sent can be deleted (edits_messages is False)"
        )

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        """Nothing: WhatsApp ties its typing indicator to the received message
        being answered, which this call does not name. The indicator is shown
        with the working mark instead (`mark_activity`)."""

    async def mark_activity(
        self,
        channel_id: str,
        message_ref: str,
        *,
        agent_name: str,
        mark: ActivityMark,
        on: bool,
        force: bool = False,
    ) -> None:
        """React 👀 to the message being worked on, and take it off after.

        Putting it on also marks the message read and shows the typing
        indicator, which WhatsApp clears by itself on the reply or after 25
        seconds.
        """
        if not message_ref.startswith("wamid."):
            raise ActivityMarkRefused(
                f"Cannot mark {message_ref} as being worked on: it is not a "
                "WhatsApp message id"
            )
        # Sent once, not waited out: a mark is worth less than holding the
        # turn's other updates behind it, and the publisher tries again.
        try:
            ref = await self._client.send(
                self._addressed(
                    channel_id,
                    {
                        "type": "reaction",
                        "reaction": {
                            "message_id": message_ref,
                            "emoji": _WORKING_REACTION if on else "",
                        },
                    },
                    None,
                )
            )
        except WhatsAppGraphError as exc:
            if send_failure(exc).kind not in ("chat", "post"):
                raise
            raise ActivityMarkRefused(
                f"WhatsApp will not {'add' if on else 'remove'} the working "
                f"reaction on {message_ref}: {exc}"
            ) from exc
        self._remember_unrelayed(ref)
        if on:
            # A group's typing indicator is not part of the Groups API.
            await self._mark_read(message_ref, typing=not is_group(channel_id))

    # ── Session activity ─────────────────────────────────────────────────────

    def rich_markup(self) -> Markup:
        return WHATSAPP_MARKUP

    def rich_fallback_limit(self) -> int:
        return MAX_MESSAGE

    def rich_fallback_text(self, content: RichContent) -> str:
        """The base text, except that a problem somebody has to act on says
        what the problem is. The base draws a turn as its state alone, and an
        agent host gone offline mid-turn would be announced as "Working…"."""
        if isinstance(content, TurnActivity) and content.error_summary:
            return turn_status(
                content.items,
                content.turn,
                escape=self._rich_escape,
                limit=self.rich_fallback_limit(),
                markup=self.rich_markup(),
                error_summary=content.error_summary,
                tool_detail=False,
            )
        return super().rich_fallback_text(content)

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """Post a request card or an attention message.

        A card that can be answered with one tap gets a button for each
        option (`_post_card`); any other goes as text, answered by typing.
        A refusal is `RichContentFailed`, a throttle or outage outlasting
        `_SEND_WAIT` is `RichContentThrottled`, and a request whose answer
        never came is raised as itself, so the card is never posted twice.
        A turn's own message is never asked for: it would be redrawn as the
        turn moves, and nothing sent on WhatsApp can be (`edits_messages`).
        Its working state is the reaction and typing indicator on the asking
        message (`mark_activity`).

        No room message stands for a card, so a later failure of one is
        logged rather than looked for in a room."""
        if isinstance(content, TurnActivity) and not content.status_only:
            raise ValueError(
                f"WhatsApp draws no message for turn {content.turn.turn_id}: it "
                "cannot edit one as the turn moves (edits_messages is False)"
            )
        agent = await self.agent_rendering(agent_name)
        if isinstance(content, RequestCard) and self._on_interaction is not None:
            controls = offered_controls(content.request)
            if 0 < len(controls) <= MAX_ROWS:
                posted = await self._post_card(
                    channel_id,
                    agent_name,
                    agent.body_label,
                    content,
                    controls,
                    thread_root_id,
                )
                if posted is not None:
                    return posted
        text = self.rich_fallback_text(content)
        return await self._post_rich_text(
            channel_id,
            _attribute(agent_name, agent.body_label, text),
            thread_root_id,
            fallback=text,
        )

    async def _post_rich_text(
        self,
        channel_id: str,
        body: str,
        thread_root_id: str | None,
        *,
        fallback: str,
    ) -> str:
        """Send a publication's text, failing as `post_rich` says; `fallback`
        is the text a failure carries."""
        try:
            return await self._send_text(
                channel_id, body, thread_root_id, relayed=False
            )
        except MessagePartlySent as partial:
            # Settled, not failed: a failure is posted again, and the parts
            # already in the chat would show twice.
            logger.error(
                "A card in WhatsApp chat %s was sent in part: %s", channel_id, partial
            )
            return partial.first_ref
        except WhatsAppRefused as refused:
            raise RichContentFailed(
                f"WhatsApp refused the message in chat {channel_id}: {refused}",
                text=fallback,
            ) from refused
        except WhatsAppStillBusy as busy:
            # A lost answer (a transport error) is left to raise as itself:
            # the card may be in the chat, and failing it would post it again.
            raise RichContentThrottled(
                retry_after=busy.retry_after, text=fallback
            ) from busy

    async def _post_card(
        self,
        channel_id: str,
        agent_name: str,
        label: str,
        card: RequestCard,
        controls: list[Control],
        thread_root_id: str | None,
    ) -> str | None:
        """Post a request card with a button for each of its options: reply
        buttons for up to three, a list for up to ten, each numbered as the
        body numbers them, so typing the number still answers it. None where
        it is to go as text instead: a drawing that can't be answered where
        it shows, or buttons WhatsApp refused before anything was sent.

        A tap names the message its button was on, and the core matches that
        against the card's post, so the message with the buttons is the one
        returned. WhatsApp takes at most `MAX_BODY` characters above buttons:
        a longer card goes out as text first, every option numbered in it,
        and the buttons follow under a line naming the card. Should they then
        fail, the text is the card, answered by typing."""
        limit = title_limit(len(controls)) - len(f"{len(controls)}. ")
        token, handle = card.reference.token, card.reference.handle
        choices = [
            Choice(option_press_id(token, c.position), numbered_label(c, limit))
            for c in controls
        ]
        markup = self.rich_markup()
        hint = (
            f"Type {markup.code(handle)} and the option's number instead, e.g. "
            f"{markup.code(f'{handle} 1')}."
        )
        drawn = self._draw_card(card, agent_name, label, label_limit=limit)
        if not drawn.answerable:
            return None
        if len(drawn.text) <= MAX_BODY:
            try:
                return await self._send_choices(
                    channel_id,
                    drawn.text,
                    choices,
                    thread_root_id,
                    opener=_CARD_OPENER,
                    hint=hint,
                )
            except WhatsAppRefused as refused:
                if not refused.channel_reachable:
                    raise RichContentFailed(
                        f"WhatsApp refused card {handle} in chat {channel_id}: "
                        f"{refused}",
                        text=self.rich_fallback_text(card),
                    ) from refused
                logger.warning(
                    "WhatsApp refused the buttons on card %s in chat %s, so it "
                    "goes as text: %s",
                    handle,
                    channel_id,
                    refused,
                )
                return None
            except WhatsAppStillBusy as busy:
                raise RichContentThrottled(
                    retry_after=busy.retry_after, text=self.rich_fallback_text(card)
                ) from busy
            except ValueError as unfit:
                logger.warning(
                    "The buttons on card %s don't fit a WhatsApp message, so it "
                    "goes as text: %s",
                    handle,
                    unfit,
                )
                return None
        whole = self._draw_card(card, agent_name, label, label_limit=None)
        if not whole.answerable:
            return None
        first = await self._post_rich_text(
            channel_id,
            whole.text,
            thread_root_id,
            fallback=self.rich_fallback_text(card),
        )
        try:
            return await self._send_choices(
                channel_id,
                f"Answer {markup.code(handle)}:",
                choices,
                None,
                opener=_CARD_OPENER,
                hint=hint,
            )
        except (
            WhatsAppRefused,
            WhatsAppStillBusy,
            httpx.TransportError,
            ValueError,
        ) as exc:
            logger.error(
                "The buttons for card %s didn't reach WhatsApp chat %s, so it is "
                "answered by typing: %s",
                handle,
                channel_id,
                exc,
            )
            return first

    def _draw_card(
        self,
        card: RequestCard,
        agent_name: str,
        label: str,
        *,
        label_limit: int | None,
    ) -> Drawn:
        """The card under its agent's name, in one message's worth. An option
        a button shows whole (its label within `label_limit`) is left to the
        button; None draws every option in the text."""
        name = _attribute(agent_name, label, "")
        drawn = render_request(
            card.request,
            card.reference,
            escape=self._rich_escape,
            limit=max(1, MAX_MESSAGE - len(name) - 2),
            markup=self.rich_markup(),
            responder=None,
            unavailable_reason=card.unavailable_reason,
            control_label_limit=label_limit,
            tick_menu=False,
        )
        return Drawn(
            text=_attribute(agent_name, label, drawn.text),
            answerable=drawn.answerable,
        )

    async def _send_choices(
        self,
        channel_id: str,
        body: str,
        choices: list[Choice],
        thread_root_id: str | None,
        *,
        opener: str,
        hint: str,
    ) -> str:
        """Send `body` with `choices` to tap (`choices_message`), and keep
        `hint`, what to do instead, for a tap on them that arrives empty. A
        group takes no buttons, which is a `ValueError` as for buttons that
        don't fit, so the caller sends text instead."""
        if is_group(channel_id):
            raise ValueError("WhatsApp groups take no buttons")
        ref = await self._send(
            channel_id,
            choices_message(body, choices, opener=opener),
            thread_root_id,
        )
        self._remember_unrelayed(ref)
        self._remember_hint(ref, hint)
        return ref

    async def send_ui_message(
        self,
        channel_id: str,
        sender_name: str,
        spec: UISpec,
        fallback_text: str,
        thread_root_id: str | None,
        *,
        room_wide_mention: bool,
    ) -> str | None:
        """The card as text with its controls under it: a reply button for
        each of up to three buttons, a list for up to ten, or a link button
        where its one control is a link. Any other links are written into the
        text. A tap names its button by position on the card
        (`card_buttons`), as on Telegram, and the core reads the button off
        the card.

        WhatsApp takes at most `MAX_BODY` characters above controls. A longer
        card goes as text, and its controls follow in a message of their own,
        which is the card's post, since a tap names the message it was on;
        the text is kept as its further parts. If they then fail, the text is
        what reached WhatsApp (`MessagePartlySent`). More than ten buttons,
        or a card WhatsApp refuses before anything is sent, is
        `CardRejectedError`, so the core sends `fallback_text`; but a refusal
        of the chat itself, such as a closed 24-hour window, is raised as it
        is, since the text would be refused too."""
        buttons = card_buttons(spec)
        links = card_link_buttons(spec)
        if len(buttons) > MAX_ROWS:
            raise CardRejectedError(
                f"The card has {len(buttons)} buttons, and WhatsApp draws at most "
                f"{MAX_ROWS} on a message"
            )
        if buttons and is_group(channel_id):
            raise CardRejectedError("WhatsApp groups take no buttons")
        link = (
            links[0]
            if not buttons and len(links) == 1 and not is_group(channel_id)
            else None
        )
        written = [f"[{b.label}]({b.url})" for b in links if b is not link]
        agent = await self.agent_rendering(sender_name)
        card = "\n".join([to_text(spec, with_buttons=False), *written])
        text = _attribute(
            sender_name,
            agent.body_label,
            self.defuse_mass_mentions(self.translate_outbound(card)),
        )
        if not buttons and link is None:
            return await self._send_text(channel_id, text, thread_root_id, relayed=True)

        def controls(body: str) -> dict[str, Any]:
            if link is not None:
                return link_message(body, link.label, link.url)
            return choices_message(
                body,
                [
                    Choice(f"{UI_POSITION_PREFIX}{position}", button.label)
                    for position, button in enumerate(buttons, start=1)
                ],
                opener="Choose an option",
            )

        if len(text) <= MAX_BODY:
            try:
                ref = await self._send(channel_id, controls(text), thread_root_id)
            except WhatsAppRefused as refused:
                if not refused.channel_reachable:
                    raise
                raise CardRejectedError(str(refused)) from refused
            except ValueError as invalid:
                raise CardRejectedError(str(invalid)) from invalid
        else:
            try:
                under_text = controls("Choose an option:")
            except ValueError as invalid:
                raise CardRejectedError(str(invalid)) from invalid
            first = await self._send_text(
                channel_id, text, thread_root_id, relayed=True
            )
            try:
                ref = await self._send(channel_id, under_text, None)
            except (WhatsAppRefused, WhatsAppStillBusy, httpx.TransportError) as exc:
                sent = 1 + len(self._further_refs.get(first, []))
                logger.error(
                    "The buttons of a card didn't reach WhatsApp chat %s after "
                    "its text: %s",
                    channel_id,
                    exc,
                )
                await self._note_truncation(channel_id, sent, sent + 1)
                raise MessagePartlySent(
                    platform="WhatsApp",
                    first_ref=first,
                    delivered=sent,
                    total=sent + 1,
                ) from exc
            self._keep_further_refs(ref, [first, *self._further_refs.pop(first, [])])
        if buttons:
            self._remember_hint(
                ref, "Reply to the card with what you'd have tapped instead."
            )
        return ref

    async def settle_card_press(
        self,
        interaction: InboundInteraction,
        label: str,
        *,
        author: str,
        spec: UISpec,
        body: str,
    ) -> None:
        """Reply to the card with what was chosen. WhatsApp can't take its
        buttons off, so the reply is what says the card was answered."""
        bold = self.rich_markup().bold(self._rich_escape(label))
        await self._reply_quietly(
            interaction.channel_id, f"✅ You chose {bold}", interaction.message_ref
        )

    def draws_admin_cards(self) -> bool:
        return True

    async def admin_card(
        self,
        channel_id: str,
        content: str,
        spec: UISpec,
        thread_root_id: str | None,
        *,
        fallback: str,
        expires_at: datetime | None,
    ) -> str | None:
        """The notice with its buttons (Approve and Drop) under it. Each
        carries its whole action and value, which is how the core matches a
        press on a notice. WhatsApp can't take them off or count down to the
        expiry, so the notice says how long they last from now, and the
        message the core posts once it is answered says what happened.
        Where they don't fit, or WhatsApp refuses them, it is `fallback`,
        which says what to type."""
        if is_group(channel_id) or is_pending_group(channel_id):
            return await self.admin_message(channel_id, fallback, thread_root_id)
        body = self.translate_outbound(content) + _expiry(expires_at)
        choices = [Choice(button_press_id(b), b.label) for b in card_buttons(spec)]
        try:
            payload = choices_message(body, choices, opener="Choose an answer")
        except ValueError as unfit:
            logger.warning(
                "The buttons on a notice in WhatsApp chat %s don't fit a "
                "message (%s); sending what to type instead",
                channel_id,
                unfit,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        try:
            ref = await self._send(channel_id, payload, thread_root_id)
        except WhatsAppRefused as refused:
            if not refused.channel_reachable:
                raise
            logger.warning(
                "WhatsApp refused the buttons on a notice in chat %s (%s); "
                "sending what to type instead",
                channel_id,
                refused,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        self._remember_hint(ref, self.translate_outbound(fallback))
        return ref

    def direct_prompt_unavailable(self) -> str | None:
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """A list in the person's chat with the business number: the numbers
        to tap, then the one that declines. A list because a prompt offers
        four choices and WhatsApp draws at most three buttons.

        WhatsApp lets the number write to someone only within 24 hours of
        their last message to it; its refusal, and any other, is
        `DirectMessageUnavailable`, so the person is shown the code."""
        choices = [
            Choice(option_press_id(prompt.token, position), label)
            for position, label in enumerate(prompt.labels, start=1)
        ]
        try:
            return await self._send_choices(
                external_user_id,
                self.translate_outbound(prompt.text),
                choices,
                None,
                opener=_PROMPT_OPENER,
                hint="Send the code Switch showed you instead.",
            )
        except WhatsAppRefused as refused:
            raise DirectMessageUnavailable(
                f"Switch couldn't message that WhatsApp account: {refused.reason} "
                "Use the code instead."
            ) from refused

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """The chat with the business number, once a webhook has named it.
        WhatsApp has no link to one message."""
        if self._business_number is None:
            return None
        return f"https://wa.me/{self._business_number}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        """Reply to the prompt with what became of it, since WhatsApp can't
        take its list away. Asked only while the tap on it is handled, which
        says the chat to reply in."""
        press = _PRESS.get()
        if press is None or press.message_ref != message_ref:
            logger.warning(
                "Cannot reply to WhatsApp prompt %s: it was not answered by a "
                "tap here. It was answered: %s",
                message_ref,
                text,
            )
            return
        await self._reply_quietly(
            press.channel_id, self.translate_outbound(text), message_ref
        )

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Reply in the person's chat, quoting the card they answered: their
        own chat with the number is theirs alone already, so the notice needs
        no name on it. In a group it goes to their own chat instead, or,
        where WhatsApp won't send it there, to the group under their name."""
        if not is_group(channel_id):
            await self._reply_quietly(channel_id, self._rich_escape(text), thread_ref)
            return
        try:
            await self._send_text(
                actor_ref, self._rich_escape(text), None, relayed=False
            )
            return
        except MessagePartlySent:
            return
        except (WhatsAppRefused, WhatsAppStillBusy, httpx.HTTPError) as exc:
            logger.info(
                "Telling %s in WhatsApp group %s, as their own chat won't take it: %s",
                actor_ref,
                channel_id,
                exc,
            )
        await self._reply_quietly(
            channel_id, self._rich_escape(f"{actor_name}: {text}"), thread_ref
        )

    def responder_label(self, channel_id: str, external_user_id: str) -> str | None:
        """ "you" for the person whose chat it is. Every chat here is one person
        and the business number, so they are the only one who can answer a
        card in it from WhatsApp."""
        return "you" if external_user_id == channel_id else None

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Never called: nothing sent on WhatsApp can be redrawn, and the core
        asks no platform that says so (`edits_messages`). A settled request
        card gets a reply under it instead (`post_request_outcome`)."""
        raise NotImplementedError(
            f"WhatsApp cannot redraw message {message_ref} in {channel_id}: "
            "nothing it has sent can be edited (edits_messages is False)"
        )

    # ── Channels and identity ────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        """Ask WhatsApp for a group that lets people in only once approved,
        and return a placeholder for it: WhatsApp makes the group afterwards
        and names it in a webhook, and the room then moves onto it
        (`_group_made`). Public or private, the group is invite-only; the
        room's type says only who in Switch can see it.

        WhatsApp's subject is 128 characters at most and its description
        2048, so longer ones are cut."""
        subject = " ".join(name.split())[:128] or "Switch room"
        try:
            request_id = await self._client.create_group(
                subject=subject, description=topic[:2048]
            )
        except WhatsAppGraphError as error:
            raise BridgeOperationError(
                "WhatsApp wouldn't make the group: "
                f"{group_failure_reason(error.code, error.details or error.message)}"
            ) from error
        except httpx.HTTPError as error:
            raise BridgeOperationError(
                f"WhatsApp couldn't be reached to make the group: {error}"
            ) from error
        return CreatedChannel(
            id=f"{PENDING_GROUP_PREFIX}{request_id}",
            name=subject,
            setup_note=(
                "WhatsApp makes the group in the background, usually within "
                "seconds, and then sends everyone in the room its invite link. "
                "If nobody gets one within a few minutes, the Meta app isn't "
                "subscribed to WhatsApp's group webhook fields "
                f"({', '.join(sorted(GROUP_FIELDS))})."
            ),
        )

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        if is_group(channel_id) or is_pending_group(channel_id):
            return "channel_private"
        return "lobby"

    async def home_deeplink(self) -> str | None:
        """`https://wa.me/<number>`, which opens a chat with the business
        number: the way to a person's switch-buddy here. The number is the
        one the last webhook named, or read from Graph when none has arrived
        yet; None, with a warning, when Graph cannot say."""
        if self._business_number is None:
            try:
                info = await self._client.phone_number()
            except (WhatsAppGraphError, httpx.HTTPError) as exc:
                logger.warning(
                    "No wa.me link for WhatsApp phone number %s: Graph would "
                    "not give its display number (%s)",
                    self._config.phone_number_id,
                    exc,
                )
                return None
            number = _digits(str(info.get("display_phone_number", "")))
            if not number:
                logger.warning(
                    "No wa.me link for WhatsApp phone number %s: Graph gave no "
                    "display number for it",
                    self._config.phone_number_id,
                )
                return None
            self._business_number = number
        return f"https://wa.me/{self._business_number}"

    def channel_ids_refused(self) -> str | None:
        """Every id: a WhatsApp chat reaches Switch only by a person writing
        to the business number, and its room is theirs with their
        switch-buddy. Bound to some other room by hand, a stranger would be
        handed that room's agents. A group is made for its room, and only
        that room may have it."""
        return (
            "A WhatsApp chat gets its room when the person writes to the "
            "business number: a room with their switch-buddy, once their "
            "WhatsApp account is linked to Switch. A WhatsApp group is made "
            "for its room by Switch. A chat or a group cannot be linked to a "
            "room by its id."
        )

    async def require_bindable_channel(self, channel_id: str) -> None:
        refusal = self.channel_ids_refused()
        if refusal is not None:
            raise ChannelNotBindable(refusal)

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        """Nothing: every agent speaks as the one business number."""

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        """Send each person the group's invite link, in their own chat with
        the number: nobody can be put in a WhatsApp group. Returns those it
        could not be sent to.

        With a group invite template set up, the template is sent, which
        WhatsApp delivers whenever the person last wrote. Without one it is an
        ordinary message, which WhatsApp delivers only within 24 hours of
        their last message to the number and fails afterwards, after the
        send has returned; so the room is given the link to pass on as well.

        A person's own chat is one person and the business, so nobody can be
        added to it. A group still being made sends nothing yet and fails
        nobody: everyone invited is sent the link once it is made."""
        if is_pending_group(channel_id) or not user_external_ids:
            return []
        if not is_group(channel_id):
            return list(user_external_ids)
        shown = ", ".join(
            self._shown_name(name, person)
            for name, person in zip(user_names, user_external_ids, strict=True)
        )
        try:
            link = await self._client.invite_link(channel_id)
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.error(
                "Could not read WhatsApp group %s's invite link to invite %d "
                "people: %s",
                channel_id,
                len(user_external_ids),
                exc,
            )
            reason = (
                group_failure_reason(exc.code, exc.details or exc.message)
                if isinstance(exc, WhatsAppGraphError)
                else "WhatsApp couldn't be reached"
            )
            await self.report_channel_notice(
                channel_id,
                f"Couldn't send {shown} the invite to this room's WhatsApp group: "
                f"{reason}. Add them to the room again to retry.",
            )
            return list(user_external_ids)
        subject = await self._group_subject(channel_id)
        names = dict(zip(user_external_ids, user_names, strict=True))
        sent: list[str] = []
        unsent: list[str] = []
        for person in user_external_ids:
            try:
                await self._send_invite(person, channel_id, subject, link)
            except InviteNotSent as exc:
                logger.warning(
                    "Could not send %s the invite to WhatsApp group %s: %s",
                    person,
                    channel_id,
                    exc,
                )
                unsent.append(person)
            else:
                sent.append(person)
        if sent and self._config.group_invite_template is None:
            reached = ", ".join(self._shown_name(names[p], p) for p in sent)
            await self.report_channel_notice(
                channel_id,
                f"Sent {reached} the invite to this room's WhatsApp group. "
                "WhatsApp delivers it only if they've written to the number in "
                f"the last 24 hours; if it didn't reach them, send them {link} "
                "yourself. They ask to join with it, and Switch lets them in.",
            )
        if unsent:
            missed = ", ".join(self._shown_name(names[p], p) for p in unsent)
            await self.report_channel_notice(
                channel_id,
                f"Couldn't send {missed} the invite to this room's WhatsApp "
                f"group. Send them {link} yourself: they ask to join with it, "
                "and Switch lets them in.",
            )
        return unsent

    async def _send_invite(
        self, person: str, group_id: str, subject: str | None, link: str
    ) -> None:
        """Send one person a group's invite: the template when one is set up,
        else a message with the link. Raises `InviteNotSent` when WhatsApp
        did not take it."""
        template = self._config.group_invite_template
        try:
            if template is not None:
                ref = await self._send(
                    person,
                    {
                        "type": "template",
                        "template": {
                            "name": template,
                            "language": {
                                "code": self._config.group_invite_template_language
                            },
                            "components": [
                                {
                                    "type": "body",
                                    "parameters": [
                                        {"type": "group_id", "group_id": group_id}
                                    ],
                                }
                            ],
                        },
                    },
                    None,
                )
                self._remember_unrelayed(ref)
            else:
                room = f"the Switch room “{subject}”" if subject else "a Switch room"
                await self._send_text(
                    person,
                    f"📨 You've been added to {room}, which is a WhatsApp group. "
                    f"Open {link} and ask to join; Switch lets you in.",
                    None,
                    relayed=False,
                )
        except MessagePartlySent:
            return
        except (WhatsAppRefused, WhatsAppStillBusy, httpx.HTTPError) as exc:
            raise InviteNotSent(str(exc)) from exc

    async def _group_subject(self, group_id: str) -> str | None:
        """A group's subject, for naming it in an invite; None, logged, when
        Graph won't say."""
        try:
            info = await self._client.group_info(group_id, fields="subject")
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not read WhatsApp group %s's subject: %s", group_id, exc
            )
            return None
        subject = info.get("subject")
        return subject if isinstance(subject, str) and subject else None

    async def remove_users_from_channel(
        self, channel_id: str, user_external_ids: list[str]
    ) -> list[str]:
        """Ask WhatsApp to take these people out of a group, and return the
        ids it refused outright. Only those in the group are asked for:
        someone only invited has nothing to be taken out of. WhatsApp takes
        them out afterwards, and says in a webhook who it would not take
        out (`_group_left`), which the room is told.

        A person's own chat with the number has nobody else to remove."""
        if is_pending_group(channel_id) or not user_external_ids:
            return []
        if not is_group(channel_id):
            return list(user_external_ids)
        try:
            present = set(await self._participants(channel_id))
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not read who is in WhatsApp group %s before removing "
                "people; asking for each of them: %s",
                channel_id,
                exc,
            )
            present = set(user_external_ids)
        leaving = [person for person in user_external_ids if person in present]
        refused: list[str] = []
        for start in range(0, len(leaving), GROUP_SIZE):
            batch = leaving[start : start + GROUP_SIZE]
            try:
                await self._client.remove_participants(channel_id, batch)
            except (WhatsAppGraphError, httpx.HTTPError) as exc:
                logger.warning(
                    "WhatsApp would not take %d people out of group %s: %s",
                    len(batch),
                    channel_id,
                    exc,
                )
                refused.extend(batch)
        return refused

    async def _participants(self, group_id: str) -> dict[str, dict[str, Any]]:
        """Each person in a group, by user id, as Graph lists them. Raises
        what Graph raises."""
        info = await self._client.group_info(
            group_id, fields="participants,total_participant_count"
        )
        found: dict[str, dict[str, Any]] = {}
        for participant in info.get("participants") or []:
            if not isinstance(participant, dict):
                continue
            user_id = participant.get("user_id")
            if isinstance(user_id, str) and user_id:
                found[user_id] = participant
        total = info.get("total_participant_count")
        if isinstance(total, int) and total > len(found):
            raise WhatsAppGraphError(
                status=200,
                code=None,
                error_type=None,
                message=(
                    f"Graph counts {total} people in group {group_id} but names "
                    f"{len(found)} by user id"
                ),
                details=None,
            )
        return found

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """Who is in a group, by user id; None for a person's own chat with
        the number, which has nobody to line up. Graph lists no profile name,
        so a person Switch knows is listed with none, and anyone else by
        their username or user id, which their first message replaces. A
        group still being made, or one Graph won't list, is an empty listing
        cut short, so nobody is taken for gone."""
        if is_pending_group(channel_id):
            return ChannelMembers(members={}, complete=False)
        if not is_group(channel_id):
            return None
        try:
            participants = await self._participants(channel_id)
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not list who is in WhatsApp group %s: %s", channel_id, exc
            )
            return ChannelMembers(members={}, complete=False)
        known = set(known_people)
        members: dict[str, str] = {}
        for user_id, participant in participants.items():
            if user_id in known:
                members[user_id] = ""
                continue
            username = str(participant.get("username") or "").strip().lstrip("@")
            members[user_id] = _handle(
                _Profile(name=None, username=username or None), user_id
            )
        return ChannelMembers(members=members, complete=True)

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        return is_group(channel_id) or is_pending_group(channel_id)

    async def pending_join_requests(self, channel_id: str) -> list[InboundJoinRequest]:
        """The requests waiting to join a group. Raises what Graph raises."""
        if not is_group(channel_id):
            return []
        requests: list[InboundJoinRequest] = []
        for item in await self._client.join_requests(channel_id):
            user_id = item.get("user_id")
            request_id = item.get("join_request_id")
            if not isinstance(user_id, str) or not isinstance(request_id, str):
                continue
            username = item.get("username")
            requests.append(
                InboundJoinRequest(
                    channel_id=channel_id,
                    external_user_id=user_id,
                    external_username=username if isinstance(username, str) else None,
                    request_ref=request_id,
                )
            )
        return requests

    async def answer_join_requests(
        self, channel_id: str, *, approve: list[str], reject: list[str]
    ) -> dict[str, str]:
        """Approve and reject requests to join a group; returns, for each
        request WhatsApp would not settle, why. A request no longer open
        (withdrawn, or settled already) is not a failure to reject."""
        failed: dict[str, str] = {}
        for approving, refs in ((True, approve), (False, reject)):
            if not refs:
                continue
            if not is_group(channel_id):
                failed.update(dict.fromkeys(refs, "the group isn't made yet"))
                continue
            try:
                answer = await self._client.answer_join_requests(
                    channel_id, refs, approve=approving
                )
            except WhatsAppGraphError as error:
                failed.update(
                    dict.fromkeys(
                        refs,
                        group_failure_reason(
                            error.code, error.details or error.message
                        ),
                    )
                )
                continue
            except httpx.HTTPError as error:
                failed.update(
                    dict.fromkeys(refs, f"WhatsApp couldn't be reached ({error})")
                )
                continue
            for item in answer.get("failed_join_requests") or []:
                if not isinstance(item, dict):
                    continue
                errors = item.get("errors")
                first = errors[0] if isinstance(errors, list) and errors else {}
                if (
                    not approving
                    and isinstance(first, dict)
                    and first.get("code") == 131213
                ):
                    continue
                failed[str(item.get("join_request_id"))] = first_error_reason(errors)
        return failed

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        """Delete a deleted room's group, which takes everyone out of it. A
        group still being made is deleted when WhatsApp makes it, as no room
        is waiting for it then (`_group_made`); a person's own chat stays."""
        if not is_group(external_channel_id):
            return RetireOutcome(outcome="kept")
        try:
            await self._client.delete_group(external_channel_id)
        except WhatsAppGraphError as error:
            if error.code == 131041:
                return RetireOutcome(outcome="deleted")
            return RetireOutcome.failed(
                "WhatsApp wouldn't delete the group: "
                f"{group_failure_reason(error.code, error.details or error.message)}"
            )
        except httpx.HTTPError as error:
            return RetireOutcome.failed(
                f"WhatsApp couldn't be reached to delete the group: {error}"
            )
        return RetireOutcome(outcome="deleted")

    # ── Group events ─────────────────────────────────────────────────────────

    async def _dispatch_group(
        self, group: dict[str, Any], value: dict[str, Any]
    ) -> None:
        """Hand on what one group event says: a group made, someone joining,
        asking to join or leaving, a suspension."""
        kind = group.get("type")
        if kind == "group_create":
            await self._group_made(group)
            return
        group_id = group.get("group_id")
        if not isinstance(group_id, str) or not group_id:
            logger.warning("Ignoring a WhatsApp %s event that names no group", kind)
            return
        if kind == "group_participants_add":
            for participant in group.get("added_participants") or []:
                if isinstance(participant, dict):
                    await self._group_joined(group_id, participant)
        elif kind == "group_join_request_created":
            await self._group_join_requested(group_id, group)
        elif kind == "group_join_request_revoked":
            logger.info(
                "%s withdrew their request to join WhatsApp group %s",
                group.get("user_id"),
                group_id,
            )
        elif kind == "group_participants_remove":
            await self._group_left(group_id, group, value)
        elif kind == "group_suspend":
            await self.report_channel_notice(
                group_id,
                "WhatsApp has suspended this room's group for breaking its "
                "policies: nothing reaches the group until WhatsApp lifts the "
                "suspension.",
            )
        elif kind == "group_suspend_cleared":
            await self.report_channel_notice(
                group_id,
                "WhatsApp has lifted the suspension on this room's group, and "
                "messages reach it again.",
            )
        elif kind == "group_delete":
            if group.get("errors"):
                logger.error(
                    "WhatsApp would not delete group %s: %s",
                    group_id,
                    first_error_reason(group.get("errors")),
                )
            else:
                logger.info("WhatsApp deleted group %s", group_id)
        elif kind == "group_settings_update":
            logger.info("WhatsApp changed group %s's settings: %s", group_id, group)
        else:
            logger.warning(
                "Ignoring a WhatsApp group event of a type Switch doesn't know: %s",
                kind,
            )

    async def _group_made(self, group: dict[str, Any]) -> None:
        """WhatsApp made a group Switch asked for, or could not: move the
        room on its placeholder onto it, or tell the room why not.

        The room is bound to the placeholder once the call that asked for
        the group returns, which can be after this webhook arrives, so the
        move, or telling the room, is tried again for `_GROUP_ROOM_WAIT`. A group no room is
        waiting for by then (the room was deleted, or never made) is deleted,
        as nobody could reach it."""
        request_id = group.get("request_id")
        group_id = group.get("group_id")
        placeholder = f"{PENDING_GROUP_PREFIX}{request_id}"
        if not isinstance(request_id, str) or not request_id:
            logger.error("WhatsApp reported a group made for no request: %s", group)
            return
        errors = group.get("errors")
        if errors or not isinstance(group_id, str) or not group_id:
            reason = first_error_reason(errors) if errors else "it named no group"
            logger.error(
                "WhatsApp couldn't make the group for request %s: %s",
                request_id,
                reason,
            )
            waited = 0.0
            while not await self.tell_room_of_channel(
                placeholder,
                f"WhatsApp couldn't make this room's group: {reason}. Nothing "
                "in the room reaches WhatsApp; make a new room to try again.",
            ):
                if waited >= _GROUP_ROOM_WAIT:
                    logger.error(
                        "No room was told WhatsApp couldn't make the group for "
                        "request %s: none was waiting for it after %.0fs",
                        request_id,
                        waited,
                    )
                    return
                await asyncio.sleep(_GROUP_ROOM_STEP)
                waited += _GROUP_ROOM_STEP
            return
        if self._on_channel_migrated is None:
            logger.error(
                "WhatsApp made group %s for request %s before the bridge "
                "started; its room stays on the placeholder",
                group_id,
                request_id,
            )
            return
        waited = 0.0
        while not await self._on_channel_migrated(placeholder, group_id):
            if waited >= _GROUP_ROOM_WAIT:
                logger.error(
                    "WhatsApp made group %s for request %s, but no room is "
                    "waiting for it after %.0fs; deleting it, as nobody can "
                    "reach it",
                    group_id,
                    request_id,
                    waited,
                )
                await self._delete_unwanted_group(group_id)
                return
            await asyncio.sleep(_GROUP_ROOM_STEP)
            waited += _GROUP_ROOM_STEP

    async def _delete_unwanted_group(self, group_id: str) -> None:
        try:
            await self._client.delete_group(group_id)
        except (WhatsAppGraphError, httpx.HTTPError) as exc:
            logger.error(
                "Could not delete WhatsApp group %s, which no room uses; it "
                "stays until deleted through the Groups API: %s",
                group_id,
                exc,
            )

    async def _group_joined(self, group_id: str, participant: dict[str, Any]) -> None:
        user_id = participant.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            logger.warning(
                "Someone joined WhatsApp group %s whom WhatsApp names by no user id",
                group_id,
            )
            return
        if self._on_user_joined is None:
            logger.error(
                "%s joined WhatsApp group %s before the bridge started; the "
                "room's next line-up adds them",
                user_id,
                group_id,
            )
            return
        username = str(participant.get("username") or "").strip().lstrip("@")
        await self._on_user_joined(
            InboundUserJoin(
                channel_id=group_id,
                channel_type="channel_private",
                external_user_id=user_id,
                external_username=_handle(
                    _Profile(name=None, username=username or None), user_id
                ),
            )
        )

    async def _group_join_requested(self, group_id: str, group: dict[str, Any]) -> None:
        user_id = group.get("user_id")
        request_id = group.get("join_request_id")
        if not isinstance(user_id, str) or not isinstance(request_id, str):
            logger.warning(
                "Ignoring a request to join WhatsApp group %s that names no "
                "person or request: %s",
                group_id,
                group,
            )
            return
        username = group.get("username")
        await self.report_join_request(
            InboundJoinRequest(
                channel_id=group_id,
                external_user_id=user_id,
                external_username=username if isinstance(username, str) else None,
                request_ref=request_id,
            )
        )

    async def _group_left(
        self, group_id: str, group: dict[str, Any], value: dict[str, Any]
    ) -> None:
        """People left a group, or were taken out of it: they leave its room
        too. Taken out by the business means by Switch, which is the only
        way a business removes anyone; WhatsApp then never lets them back in
        by link. Anyone WhatsApp would not take out is told to the room,
        except someone who was not in the group to begin with."""
        initiated_by = group.get("initiated_by") or value.get("initiated_by")
        by_business = initiated_by == "business" or (
            initiated_by is None and bool(group.get("request_id"))
        )
        for participant in group.get("removed_participants") or []:
            user_id = (
                participant.get("user_id") if isinstance(participant, dict) else None
            )
            if not isinstance(user_id, str) or not user_id:
                continue
            await self._user_left(
                InboundUserLeave(
                    channel_id=group_id,
                    external_user_id=user_id,
                    removed_by_name=_GROUP_REMOVER if by_business else None,
                )
            )
        stayed: list[str] = []
        for participant in group.get("failed_participants") or []:
            if not isinstance(participant, dict):
                continue
            errors = participant.get("errors") or group.get("errors")
            first = errors[0] if isinstance(errors, list) and errors else {}
            if isinstance(first, dict) and first.get("code") == 131212:
                continue
            stayed.append(first_error_reason(errors))
        if stayed:
            count = len(stayed)
            who = "1 person" if count == 1 else f"{count} people"
            await self.report_channel_notice(
                group_id,
                f"{who} taken out of this room {'is' if count == 1 else 'are'} "
                f"still in its WhatsApp group: WhatsApp wouldn't remove them "
                f"({stayed[0]}). While they're in the group they're back in the "
                "room.",
            )

    # ── Groups upkeep ────────────────────────────────────────────────────────

    async def _keep_groups_checked(self) -> None:
        """On the process holding the bridge: ask WhatsApp now and every hour
        whether the number may make groups, storing the answer every process
        reads (`channel_creation_blocker`); and, while it may, line up each
        group's room, which also takes out people whose invitations lapsed.
        The first time it may, check the Meta app delivers the group webhook
        fields. A failed round, whatever failed, is logged and tried again
        soon, then less often (`_GROUPS_RETRY_SECONDS`), so one bad answer
        does not end the upkeep."""
        subscriptions_checked = False
        retry = _GROUPS_RETRY_SECONDS
        while True:
            pause = _GROUPS_RECHECK_SECONDS
            if self.still_holds():
                try:
                    await self._check_groups_eligibility()
                    if self._groups_eligibility == GROUPS_ELIGIBLE:
                        if not subscriptions_checked:
                            await self._check_group_subscriptions()
                            subscriptions_checked = True
                        self._resync_members(
                            sorted(
                                c for c in self._bridged_channel_ids() if is_group(c)
                            )
                        )
                    retry = _GROUPS_RETRY_SECONDS
                except Exception:
                    pause = retry
                    retry = min(retry * 2, _GROUPS_RECHECK_SECONDS)
                    logger.exception(
                        "Could not check WhatsApp groups for phone number %s; "
                        "trying again in %.0fs",
                        self._config.phone_number_id,
                        pause,
                    )
            await asyncio.sleep(pause)

    async def _check_groups_eligibility(self) -> None:
        """Ask WhatsApp for the number's Official Business Account status and
        store it when it changed."""
        standing = await self._client.official_business_account()
        status = str(standing.get("oba_status") or "NOT_STARTED")
        if status == self._groups_eligibility:
            return
        if self._persist_learned_config is None:
            logger.error(
                "WhatsApp number %s's blue tick status is %s, but there is "
                "nowhere to store it; rooms can't be made from Switch",
                self._config.phone_number_id,
                status,
            )
            return
        await self._persist_learned_config("groups_eligibility", status)
        self._groups_eligibility = status
        if status == GROUPS_ELIGIBLE:
            logger.info(
                "WhatsApp number %s has its blue tick: rooms can be made as groups",
                self._config.phone_number_id,
            )
        else:
            logger.info(
                "WhatsApp number %s has no blue tick (status %s): rooms can't "
                "be made from Switch",
                self._config.phone_number_id,
                status,
            )

    async def _check_group_subscriptions(self) -> None:
        """Say, loudly, when the Meta app is not subscribed to the group
        webhook fields: a group Switch makes then never reaches its room,
        and nobody can join one."""
        client = self._client
        if self._app_id is None:
            raise BridgeOperationError(
                "This WhatsApp connection has a client but no Meta app id, so "
                "its group webhook fields cannot be checked."
            )
        subscriptions = await client.app_subscriptions(app_id=self._app_id)
        fields = {
            field.get("name")
            for subscription in subscriptions
            if subscription.get("object") == "whatsapp_business_account"
            for field in subscription.get("fields") or []
            if isinstance(field, dict)
        }
        missing = GROUP_FIELDS - fields
        if missing:
            logger.error(
                "The Meta app %s isn't subscribed to WhatsApp's %s webhook "
                "field(s), so a group Switch makes never reaches its room and "
                "nobody can join it. Subscribe them in the app's WhatsApp use "
                "case → Configuration → Webhook fields.",
                self._app_id,
                ", ".join(sorted(missing)),
            )

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """Nothing: agents have no identity of their own on WhatsApp."""

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Nothing: agents have no identity of their own on WhatsApp."""

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    # ── Markup ───────────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        return to_whatsapp(content, self._people)

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        """Learn how to show each known person when an `@handle` names them.
        A name seen on a message they sent (`_dispatch_message`) is kept over
        the one rebuilt here from the handle, which has lost its spaces."""
        for handle, user_id in targets.items():
            if handle not in self._people:
                remember(
                    self._people,
                    handle,
                    self._shown_name(handle, user_id),
                    _PEOPLE_KEPT,
                )

    def _shown_name(self, handle: str, user_id: str) -> str:
        if self.is_placeholder_username(handle):
            return "WhatsApp user"
        return self.known_user_label(user_id, handle).display_name

    def translate_inbound(self, raw_message: str) -> str:
        return to_markdown(raw_message)


def _attribute(sender_name: str, label: str, content: str) -> str:
    """Put the agent's mark and name at the head of the body, as Telegram's
    adapter does: one number posts for every agent, so without them a reader
    cannot tell agents apart. The mark comes from `sender_name`, the
    identifier, which a display name cannot imitate (`agent_marker`).

    `label` is the escaped body label. A star in it would close the bold
    early and leave the rest of the name, and a stray star, in the text, so
    it is drawn as the asterisk operator instead, which looks the same and
    is not WhatsApp markup."""
    name = f"{agent_marker(sender_name)} *{label.replace('*', _ASTERISK_OPERATOR)}*"
    if not content:
        return name
    return f"{name}\n{content}" if "\n" in content else f"{name}: {content}"


def _press_action(reply_id: str) -> tuple[str, str] | None:
    """The Switch action a tap carries and what it names, or None if the
    button was not one of this bridge's: an agent card's button by its
    position on the card, a notice's button by its action and value, or a
    request card's option or a link prompt's number by its token and
    position, which the core tells apart by the token."""
    if reply_id.startswith(UI_POSITION_PREFIX):
        return reply_id, ""
    button = parse_button_press_id(reply_id)
    if button is not None:
        return button
    option = parse_option_press_id(reply_id)
    if option is None:
        return None
    token, position = option
    return position_action(position), token


def _expiry(expires_at: datetime | None) -> str:
    """How long a notice's buttons last, counted from now, as it is sent."""
    if expires_at is None:
        return ""
    minutes = max(1, math.ceil((expires_at - datetime.now(UTC)).total_seconds() / 60))
    return f" · expires in {minutes} minute{'' if minutes == 1 else 's'}"


def _text(body: str) -> dict[str, Any]:
    return {"type": "text", "text": {"body": body, "preview_url": False}}


def _change_values(payload: Any) -> list[dict[str, Any]]:
    """Every `entry[].changes[].value` of a webhook body, or
    `WebhookPayloadError` if it is not a WhatsApp Business Account webhook."""
    if not isinstance(payload, dict) or payload.get("object") != (
        "whatsapp_business_account"
    ):
        raise WebhookPayloadError("Not a WhatsApp Business Account webhook")
    entries = payload.get("entry")
    if not isinstance(entries, list) or not entries:
        raise WebhookPayloadError("The webhook carries no entry")
    values: list[dict[str, Any]] = []
    for entry in entries:
        changes = entry.get("changes") if isinstance(entry, dict) else None
        if not isinstance(changes, list) or not changes:
            raise WebhookPayloadError("A webhook entry carries no changes")
        for change in changes:
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                raise WebhookPayloadError("A webhook change carries no value")
            values.append(value)
    return values


def _change_fields(payload: dict[str, Any]) -> list[str]:
    """The webhook field each change of a body read by `_change_values` is for."""
    return [
        str(change.get("field"))
        for entry in payload["entry"]
        for change in entry["changes"]
    ]


def _batch_id(messages: list[Any]) -> str:
    """The receipt key for one webhook body: every message it carries, not
    just the first, so a body holding a message already seen alongside a new
    one is not taken for a repeat."""
    parts = sorted(_required_str(m, "id", "message") for m in messages)
    if len(parts) == 1:
        return parts[0]
    return "batch:" + hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _groups_event_id(groups: list[Any]) -> str:
    """The receipt key for a body of group events: all of what it says, since
    group events carry no id of their own, so a repeat delivery of the same
    body is known and a different event about the same group is not."""
    encoded = json.dumps(groups, sort_keys=True, separators=(",", ":"))
    return "groups:" + hashlib.sha256(encoded.encode()).hexdigest()


def _required_str(item: Any, key: str, what: str) -> str:
    value = item.get(key) if isinstance(item, dict) else None
    if not value:
        raise WebhookPayloadError(f"A WhatsApp {what} carries no {key}")
    return str(value)


def _describe_error(error: dict[str, Any]) -> str:
    details = (error.get("error_data") or {}).get("details")
    words = error.get("message") or error.get("title") or "no reason given"
    return f"{words} (code {error.get('code')})" + (f": {details}" if details else "")


def _digits(text: str) -> str:
    return "".join(c for c in text if c.isdigit())


class _Profile(NamedTuple):
    #: The name the person gave their WhatsApp profile: free text, not unique.
    name: str | None
    #: The WhatsApp username they chose, unique on WhatsApp, when they have one.
    username: str | None


def _profile(contacts: list[dict[str, Any]], user_id: str) -> _Profile:
    """What WhatsApp says about the person with business-scoped id `user_id`."""
    for contact in contacts:
        if contact.get("user_id") != user_id:
            continue
        profile = contact.get("profile") or {}
        name = str(profile.get("name") or "").strip()
        username = str(profile.get("username") or "").strip().lstrip("@")
        return _Profile(name=name or None, username=username or None)
    return _Profile(name=None, username=None)


def _handle(profile: _Profile, user_id: str) -> str:
    """The handle Switch addresses this person by: their WhatsApp username,
    or else their profile name joined up to survive being written as `@name`,
    with their id appended either way.

    The id keeps two people with the same profile name apart, and keeps a
    username from being an agent's name, which Switch would take for that
    agent and refuse. It is the business-scoped id, never the phone number,
    which would otherwise be shown wherever the handle is.
    """
    stem = profile.username or "".join((profile.name or "").split())
    return f"{stem}_{user_id}" if stem else user_id


def _is_user_id(text: str) -> bool:
    """Whether `text` is a business-scoped user id (`US.13491208655302741918`)."""
    return _USER_ID.fullmatch(text) is not None


def _log_system_message(message: dict[str, Any]) -> None:
    """Say that a person's WhatsApp identity changed.

    A number change gives the person a new business-scoped id, so their next
    message arrives as someone Switch has not met: it is told to link its
    account, and linking again is how they carry on. Nothing is sent from
    here. The system message's own text names both phone numbers, so it is
    not logged."""
    system = message.get("system") or {}
    logger.warning(
        "WhatsApp reports %s for user %s (previously %s). Their next message "
        "is from a new WhatsApp id, so they have to link their Switch account "
        "again.",
        system.get("type") or "an identity change",
        system.get("user_id") or "unknown",
        system.get("previous_user_id") or "unknown",
    )


def _parse_command(text: str) -> tuple[str, str] | None:
    """Split a `!command args` message, or None for one that is not a command
    (`_COMMAND`)."""
    command = _COMMAND.match(text)
    if command is None:
        return None
    return command.group(1), (command.group(2) or "").strip()


def _pending_files(
    message: dict[str, Any], kind: str
) -> tuple[list[PendingFile], list[AttachmentFailure]]:
    """The file a message carries, to download once it is admitted
    (`download_inbound_file`), or why it cannot be."""
    if kind not in _MEDIA_TYPES:
        return [], []
    media = message.get(kind) or {}
    media_id = media.get("id")
    mimetype = str(media.get("mime_type") or "application/octet-stream")
    filename = str(
        media.get("filename")
        or f"{kind}_{media_id}{mimetypes.guess_extension(mimetype.split(';')[0]) or ''}"
    )
    if not media_id:
        return [], [
            AttachmentFailure(filename=filename, reason="WhatsApp sent no media id")
        ]
    return [
        PendingFile(
            filename=filename, mimetype=mimetype, size=None, source=str(media_id)
        )
    ], []


def _int_or_none(value: Any) -> int | None:
    """A size Graph gave as a number or as a string of digits."""
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
